"""Node `transient_retry` trong đồ thị 12-node `P06-E04`: backoff có kiểm soát và xác thực `PendingRetryRequest`.

1. File này giải quyết vấn đề gì?
   Thực hiện độ trễ chờ có giới hạn (`b = min(1.0, 0.25 * 2**t)`) bên ngoài mọi khóa khi gặp
   lỗi hạ tầng nhất thời (503 / timeout / transport), tái kiểm định dual deadlines trước và sau
   khi ngủ, và bảo đảm phát lại đúng `PendingRetryRequest` cũ.
2. Trách nhiệm chính của module là gì?
   - Xác thực `ctx.pending_retry_request` còn khớp plan SHA, epoch, active SKU, snapshot versions
     và evidence fingerprint hiện hành.
   - Gọi `ctx.budget_manager.execute_bounded_backoff(...)`.
   - Nếu bị từ chối trước hoặc sau backoff (`BACKOFF_DEADLINE_EXHAUSTED`,
     `POST_BACKOFF_DEADLINE_EXHAUSTED`, `SESSION_RATE_LIMITED_429`, ...): ghi lỗi và chuyển `T-2`
     sang đuôi DAG thoát an toàn mà KHÔNG gọi provider.
   - Nếu được phép: đặt `ctx.transient_retry_active = True` để quay về đúng `caller_node` gốc
     (`draft_chunk` hoặc `bounded_rewrite`) mà KHÔNG tự đụng bộ đếm `budget_manager` tại đây.
3. Module này liên kết với các thành phần nào?
   Sử dụng `TurnBudgetManager.execute_bounded_backoff()`, `validate_pending_retry_request()`,
   `resolve_provider_admission_params()`, và `validate_e04_node_updates()`.
4. Input và output chính là gì?
   Input là `AgentState`, `E04GraphRuntimeDeps`, `E04TurnExecutionContext` (kèm `pending_retry_request`);
   Output là cập nhật `node_trace` / `turn_budget` và trạng thái `ctx.transient_retry_active`.
5. Có những constraints hoặc invariants quan trọng nào?
   - Tuyệt đối không giữ khóa trong lúc ngủ (`execute_bounded_backoff` giải phóng lock trước `sleep_fn`).
   - Tuyệt đối không tăng `transient_retries_used` hay `logical_calls_used` trong node này;
     chỉ `E04ProviderCallExecutor` + `TurnBudgetManager.commit_logical_call` mới chốt tiêu thụ `T`/`M`.
"""

from __future__ import annotations

from typing import Any

from p06.agent.e04.deps import E04GraphRuntimeDeps, E04TurnExecutionContext
from p06.agent.e04.failure_routing import E04ClassifiedFailure, E04FailurePriority
from p06.agent.e04.nodes._common import (
    MS_PER_SECOND_FLOAT,
    resolve_provider_admission_params,
    validate_e04_node_updates,
    validate_pending_retry_request,
)
from p06.agent.e04.routing import NODE_TRANSIENT_RETRY
from p06.schemas.state import AgentState


def run_transient_retry(
    state: AgentState,
    deps: E04GraphRuntimeDeps,
    ctx: E04TurnExecutionContext,
) -> dict[str, Any]:
    """Thực thi backoff có giới hạn và xác thực tính toàn vẹn trước khi trả về `caller_node`."""
    pending = ctx.pending_retry_request
    if pending is None:
        ctx.transient_retry_active = False
        failure = E04ClassifiedFailure(
            priority=E04FailurePriority.P1_SECURITY_PLAN_RIGHTS,
            code="MISSING_PENDING_RETRY_REQUEST",
            reason_codes=("MISSING_PENDING_RETRY_REQUEST",),
            source_stage=NODE_TRANSIENT_RETRY,
            details="Không có PendingRetryRequest khi bước vào transient_retry.",
        )
        ctx.last_failure = failure
        ctx.non_retryable_failure = failure.code
        return validate_e04_node_updates(state, NODE_TRANSIENT_RETRY, ctx, deps)

    stale_err = validate_pending_retry_request(pending, state, ctx)
    if stale_err is not None:
        ctx.transient_retry_active = False
        ctx.pending_retry_request = None
        failure = E04ClassifiedFailure(
            priority=E04FailurePriority.P1_SECURITY_PLAN_RIGHTS,
            code="STALE_PENDING_RETRY_REQUEST",
            reason_codes=("STALE_PENDING_RETRY_REQUEST",),
            source_stage=NODE_TRANSIENT_RETRY,
            details=stale_err,
        )
        ctx.last_failure = failure
        ctx.non_retryable_failure = f"{failure.code}: {failure.details}"
        return validate_e04_node_updates(state, NODE_TRANSIENT_RETRY, ctx, deps)

    requires_http, projected_pacing, provider_timeout = resolve_provider_admission_params(deps)
    t_start = float(deps.monotonic_clock())
    decision = ctx.budget_manager.execute_bounded_backoff(
        requires_http=requires_http,
        projected_pacing_sec=projected_pacing,
        provider_timeout_sec=provider_timeout,
    )
    t_end = float(deps.monotonic_clock())
    ctx.retry_rewrite_replan_overhead_ms += max(0.0, (t_end - t_start) * MS_PER_SECOND_FLOAT)

    if not decision.admitted:
        ctx.transient_retry_active = False
        is_session_or_rate = decision.reason_code.startswith("SESSION_")
        prio = (
            E04FailurePriority.P2_AUTH_CONFIG_RATE_OR_SESSION_QUOTA
            if is_session_or_rate
            else E04FailurePriority.P3_BUDGET_OR_DEADLINE_EXHAUSTED
        )
        failure = E04ClassifiedFailure(
            priority=prio,
            code=decision.reason_code,
            reason_codes=(decision.reason_code,),
            source_stage=NODE_TRANSIENT_RETRY,
            details=decision.details,
            is_infra_fault=(decision.reason_code == "SESSION_RATE_LIMITED_429"),
        )
        ctx.last_failure = failure
        ctx.non_retryable_failure = f"{failure.code}: {failure.details}"
        return validate_e04_node_updates(state, NODE_TRANSIENT_RETRY, ctx, deps)

    ctx.last_p5_was_pre_entry = False
    ctx.transient_retry_active = True
    return validate_e04_node_updates(state, NODE_TRANSIENT_RETRY, ctx, deps)
