"""Node `bounded_rewrite` trong đồ thị 12-node `P06-E04`: viết lại có giới hạn `K` và `M`.

1. File này giải quyết vấn đề gì?
   Chỉnh sửa bản nháp bị `check_repetition`, `check_guardrails`, `verify_p05` hoặc quá thời lượng
   từ chối bằng phản hồi chi tiết (`failure_reasons`), đồng thời hỗ trợ phát lại nguyên trạng qua
   `transient_retry` mà tuyệt đối không trừ trùng ngân sách `K`.
2. Trách nhiệm chính của module là gì?
   - Nếu `ctx.transient_retry_active=True`: sử dụng vai trò `TRANSIENT_RETRY` và phát lại đúng
     `PendingRetryRequest` đã lưu (không tăng `rewrite_budget.retries_used` lần nữa).
   - Nếu là lượt viết lại mới: kiểm tra `state.rewrite_budget.can_retry`, tăng `retries_used += 1`,
     dựng prompt `rewrite.txt` kèm `previous_draft_text` và `failure_reasons`, lưu `PendingRetryRequest`
     và gọi `execute_e04_chunk_generation()`.
3. Module này liên kết với các thành phần nào?
   Sử dụng `execute_e04_chunk_generation`, `build_base_prompt_variables`, `validate_e04_node_updates`
   (`p06.agent.e04.nodes._common`) và `NODE_BOUNDED_REWRITE` (`p06.agent.e04.routing`).
4. Input và output chính là gì?
   Input là `AgentState`, `E04GraphRuntimeDeps`, `E04TurnExecutionContext`;
   Output là cập nhật `draft_chunk`, `draft_candidate` (`DRAFT`), `rewrite_budget`, `node_trace`.
5. Có những constraints hoặc invariants quan trọng nào?
   - Không bao giờ trừ trùng `K` khi `transient_retry` quay lại `bounded_rewrite`.
   - Không bao giờ vượt quá `max_rewrite_retries` (`K`) hoặc `max_logical_calls` (`M`).
"""

from __future__ import annotations

from typing import Any

from p06.agent.e04.deps import E04GraphRuntimeDeps, E04TurnExecutionContext
from p06.agent.e04.failure_routing import E04ClassifiedFailure, E04FailurePriority
from p06.agent.e04.nodes._common import (
    build_base_prompt_variables,
    execute_e04_chunk_generation,
    validate_e04_node_updates,
)
from p06.agent.e04.routing import NODE_BOUNDED_REWRITE
from p06.schemas.state import AgentState


def run_bounded_rewrite(
    state: AgentState,
    deps: E04GraphRuntimeDeps,
    ctx: E04TurnExecutionContext,
) -> dict[str, Any]:
    """Thực hiện viết lại lời thoại trong ngân sách `K`/`M` hoặc phát lại khi `transient_retry`."""
    if ctx.current_snapshot is None or ctx.selected_topic is None or state.selected_arc_id is None:
        ctx.transient_retry_active = False
        ctx.non_retryable_failure = "MISSING_CONTEXT_FOR_BOUNDED_REWRITE"
        ctx.last_failure = E04ClassifiedFailure(
            priority=E04FailurePriority.P1_SECURITY_PLAN_RIGHTS,
            code="MISSING_CONTEXT_FOR_BOUNDED_REWRITE",
            reason_codes=("MISSING_CONTEXT_FOR_BOUNDED_REWRITE",),
            source_stage=NODE_BOUNDED_REWRITE,
            details="Thiếu snapshot, selected_topic hoặc selected_arc_id khi bước vào bounded_rewrite.",
        )
        return validate_e04_node_updates(state, NODE_BOUNDED_REWRITE, ctx, deps)

    arc = next(
        (item for item in state.story_plan.arcs if item.arc_id == state.selected_arc_id),
        None,
    )
    if arc is None:
        ctx.transient_retry_active = False
        ctx.non_retryable_failure = f"ARC_NOT_FOUND_ON_REWRITE: {state.selected_arc_id}"
        ctx.last_failure = E04ClassifiedFailure(
            priority=E04FailurePriority.P1_SECURITY_PLAN_RIGHTS,
            code="ARC_NOT_FOUND_ON_REWRITE",
            reason_codes=("ARC_NOT_FOUND_ON_REWRITE",),
            source_stage=NODE_BOUNDED_REWRITE,
            details=f"Không tìm thấy arc_id='{state.selected_arc_id}' trong StoryPlan.",
        )
        return validate_e04_node_updates(state, NODE_BOUNDED_REWRITE, ctx, deps)

    if ctx.transient_retry_active:
        effective_attempt = (
            ctx.pending_retry_request.rewrite_attempt
            if ctx.pending_retry_request is not None
            else state.rewrite_budget.retries_used
        )
        return execute_e04_chunk_generation(
            state=state,
            deps=deps,
            ctx=ctx,
            node_name=NODE_BOUNDED_REWRITE,
            template_name="rewrite.txt",
            variables=None,
            arc_id=arc.arc_id,
            topic=ctx.selected_topic,
            rewrite_attempt=effective_attempt,
        )

    if not state.rewrite_budget.can_retry:
        ctx.non_retryable_failure = "REWRITE_BUDGET_EXHAUSTED"
        ctx.last_failure = E04ClassifiedFailure(
            priority=E04FailurePriority.P3_BUDGET_OR_DEADLINE_EXHAUSTED,
            code="REWRITE_BUDGET_EXHAUSTED",
            reason_codes=("REWRITE_BUDGET_EXHAUSTED",),
            source_stage=NODE_BOUNDED_REWRITE,
            details="Đã sử dụng hết ngân sách rewrite K cho phép trong lượt.",
        )
        return validate_e04_node_updates(state, NODE_BOUNDED_REWRITE, ctx, deps)

    new_retries_used = state.rewrite_budget.retries_used + 1
    previous_text = ctx.last_failed_draft_text or (
        state.draft_candidate.text
        if state.draft_candidate is not None
        else "(không có bản nháp trước)"
    )
    failure_reasons = "; ".join(state.rewrite_budget.last_failure_reasons) or "(không rõ lý do)"

    variables = build_base_prompt_variables(
        state=state,
        evidence=ctx.current_snapshot.view,
        arc_title=arc.title,
        topic=ctx.selected_topic,
        max_duration_sec=deps.max_chunk_duration_sec,
    )
    variables["previous_draft_text"] = previous_text
    variables["failure_reasons"] = failure_reasons
    variables["retry_attempt"] = str(new_retries_used)
    variables["max_retries"] = str(state.rewrite_budget.max_retries)

    return execute_e04_chunk_generation(
        state=state,
        deps=deps,
        ctx=ctx,
        node_name=NODE_BOUNDED_REWRITE,
        template_name="rewrite.txt",
        variables=variables,
        arc_id=arc.arc_id,
        topic=ctx.selected_topic,
        rewrite_attempt=new_retries_used,
    )
