"""Hàm định tuyến rẽ nhánh có điều kiện thuần túy và chặn dừng (`T-1`, `T-2`) cho đồ thị 12-node `P06-E04`.

1. File này giải quyết vấn đề gì?
   Điều phối toàn bộ các nhánh chuyển tiếp giữa 12 node của `StateGraph(AgentState)` theo đúng
   7 mức ưu tiên phân loại lỗi (`E04FailureClassifier`), bảo đảm không tồn tại vòng lặp vô hạn
   (`GBI-T06-07`) và tổng số lần thăm node luôn bị chặn bởi `5 + 4*M + R + 2*T`.
2. Trách nhiệm chính của module là gì?
   - Khai báo 12 hằng số tên node chuẩn tắc (`NODE_*` và `E04_CANONICAL_NODES`).
   - Cung cấp `compute_e04_node_bound(cfg)` (`5 + 4*M + R + 2*T`) và `compute_e04_recursion_limit(cfg)`.
   - Cung cấp các hàm định tuyến `route_after_*` thuần tất định thực thi đồng thời `T-1`
     (kiểm tra `check_call_admission` / `check_pre_backoff_admission` trước khi đi vào node gọi LLM
     hoặc node backoff) và `T-2` (mọi nhánh từ chối/quá hạn đều đi thẳng vào đuôi DAG không chu trình).
3. Module này liên kết với các thành phần nào?
   Đọc `AgentState` (`p06.schemas.state`), `CandidateVerificationStatus` (`p06.schemas.candidate`),
   `TurnBudgetConfig` / `CallRole` (`p06.schemas.resilience`), `RepetitionAction` (`p06.memory.repetition_detector`),
   `ReplanDecisionKind` (`p06.planning.bounded_replanner`), `E04FailurePriority` (`p06.agent.e04.failure_routing`),
   và `E04GraphRuntimeDeps` / `E04TurnExecutionContext` (`p06.agent.e04.deps`).
4. Input và output chính là gì?
   Input là `(state: AgentState, ctx: E04TurnExecutionContext, deps: Optional[E04GraphRuntimeDeps] = None)`;
   Output là tên node đích (`NODE_*`) kế tiếp trong đồ thị 12-node.
5. Có những constraints hoặc invariants quan trọng nào?
   - `T-1`: Không bao giờ rẽ vào `draft_chunk`, `bounded_rewrite`, `transient_retry`, hoặc `tactical_replan`
     khi ngân sách vai trò, `M`, `R`, `T`, quota phiên hoặc dual deadlines không cho phép.
   - `T-2`: Mọi đường thoát từ chối (`E04ExecutionRejectedError`, `BACKOFF_DEADLINE_EXHAUSTED`,
     `POST_BACKOFF_DEADLINE_EXHAUSTED`, L2 escalation, P1/P2/P3) chỉ đi một chiều vào đuôi DAG
     `emit_advisory_proposal -> safe_fallback -> finalize_candidate -> END`.
   - Tổng số lượt thăm node trên mọi đường đi khả đạt luôn `<= 5 + 4*M + R + 2*T` (gồm tối đa `T` lần lặp pre-entry P5).
"""

from __future__ import annotations

import math
from typing import Final, Optional

from p06.agent.e04.deps import E04GraphRuntimeDeps, E04TurnExecutionContext
from p06.agent.e04.failure_routing import E04ClassifiedFailure, E04FailurePriority
from p06.memory.repetition_detector import RepetitionAction
from p06.planning.bounded_replanner import ReplanDecisionKind
from p06.schemas.candidate import CandidateVerificationStatus
from p06.schemas.resilience import CallRole, TurnBudgetConfig
from p06.schemas.state import AgentState

NODE_LOAD_CONTEXT: Final[str] = "load_context"
NODE_PLAN_CHUNK: Final[str] = "plan_chunk"
NODE_DRAFT_CHUNK: Final[str] = "draft_chunk"
NODE_CHECK_REPETITION: Final[str] = "check_repetition"
NODE_CHECK_GUARDRAILS: Final[str] = "check_guardrails"
NODE_VERIFY_P05: Final[str] = "verify_p05"
NODE_BOUNDED_REWRITE: Final[str] = "bounded_rewrite"
NODE_TRANSIENT_RETRY: Final[str] = "transient_retry"
NODE_TACTICAL_REPLAN: Final[str] = "tactical_replan"
NODE_EMIT_ADVISORY_PROPOSAL: Final[str] = "emit_advisory_proposal"
NODE_SAFE_FALLBACK: Final[str] = "safe_fallback"
NODE_FINALIZE_CANDIDATE: Final[str] = "finalize_candidate"

E04_CANONICAL_NODES: Final[tuple[str, ...]] = (
    NODE_LOAD_CONTEXT,
    NODE_PLAN_CHUNK,
    NODE_DRAFT_CHUNK,
    NODE_CHECK_REPETITION,
    NODE_CHECK_GUARDRAILS,
    NODE_VERIFY_P05,
    NODE_BOUNDED_REWRITE,
    NODE_TRANSIENT_RETRY,
    NODE_TACTICAL_REPLAN,
    NODE_EMIT_ADVISORY_PROPOSAL,
    NODE_SAFE_FALLBACK,
    NODE_FINALIZE_CANDIDATE,
)


def compute_e04_node_bound(cfg: TurnBudgetConfig) -> int:
    """Tính cận trên số node thăm tối đa cho một lượt đồ thị 12-node (`5 + 4*M + R + 2*T`)."""
    return 5 + 4 * cfg.max_logical_calls + cfg.max_replans + 2 * cfg.max_transient_retries


def compute_e04_recursion_limit(cfg: TurnBudgetConfig) -> int:
    """Tính `recursion_limit` truyền cho `StateGraph.invoke()` (`max(25, 5*M + R + 2*T + 10)`)."""
    return max(
        25,
        5 * cfg.max_logical_calls + cfg.max_replans + 2 * cfg.max_transient_retries + 10,
    )


def _provider_admission_params(
    deps: Optional[E04GraphRuntimeDeps],
) -> tuple[bool, float, Optional[float]]:
    """Trích xuất an toàn `(requires_http, projected_pacing_sec, provider_timeout_sec)` phục vụ `T-1`."""
    if deps is None:
        return False, 0.0, None
    requires_http = False
    try:
        caps = deps.llm_provider.provider_capabilities()
        requires_http = bool(caps.uses_http)
    except Exception:
        requires_http = False

    projected_pacing = 0.0
    try:
        raw_pacing = deps.llm_provider.estimate_projected_pacing_sec()
        if (
            raw_pacing is not None
            and not isinstance(raw_pacing, bool)
            and math.isfinite(float(raw_pacing))
            and float(raw_pacing) >= 0.0
        ):
            projected_pacing = float(raw_pacing)
    except Exception:
        projected_pacing = 0.0

    return requires_http, projected_pacing, deps.provider_timeout_sec


def _can_admit_call(
    ctx: E04TurnExecutionContext,
    deps: Optional[E04GraphRuntimeDeps],
    call_role: CallRole,
) -> bool:
    """Kiểm tra chỉ-đọc `T-1` trước khi rẽ vào node thực thi gọi LLM."""
    requires_http, projected_pacing, provider_timeout = _provider_admission_params(deps)
    decision = ctx.budget_manager.check_call_admission(
        call_role,
        requires_http=requires_http,
        projected_pacing_sec=projected_pacing,
        provider_timeout_sec=provider_timeout,
    )
    return bool(decision.admitted)


def _can_admit_pre_backoff(
    ctx: E04TurnExecutionContext,
    deps: Optional[E04GraphRuntimeDeps],
) -> bool:
    """Kiểm tra chỉ-đọc `T-1` trước khi rẽ vào node `transient_retry` (kể cả lỗi P5 pre-entry)."""
    snap = ctx.budget_manager.snapshot()
    if (
        snap.state.transient_retries_used + ctx.pre_entry_p5_retries_used
    ) >= snap.state.max_transient_retries:
        return False
    requires_http, projected_pacing, provider_timeout = _provider_admission_params(deps)
    decision = ctx.budget_manager.check_pre_backoff_admission(
        requires_http=requires_http,
        projected_pacing_sec=projected_pacing,
        provider_timeout_sec=provider_timeout,
    )
    return bool(decision.admitted)


def _can_enter_tactical_replan(
    ctx: E04TurnExecutionContext,
    deps: Optional[E04GraphRuntimeDeps],
) -> bool:
    """Kiểm tra điều kiện chặt trước khi rẽ vào `tactical_replan` (giữ chặt số lần thăm `<= R`)."""
    snap = ctx.budget_manager.snapshot()
    if snap.has_unresolved_hung_call:
        return False
    if snap.state.replans_used >= snap.effective_max_replans:
        return False
    if snap.state.remaining_logical_calls <= 0:
        return False
    requires_http, projected_pacing, _ = _provider_admission_params(deps)
    if ctx.budget_manager.session_coordinator is not None:
        if not ctx.budget_manager.session_coordinator.check_admission(requires_http).admitted:
            return False
    _, _, rem_for_llm = (
        snap.remaining_compute_sec,
        snap.remaining_wall_sec,
        snap.remaining_for_llm_sec,
    )
    if rem_for_llm - projected_pacing < snap.state.min_call_timeout_sec:
        return False
    return True


def _should_route_to_advisory(
    ctx: E04TurnExecutionContext,
    failure: Optional[E04ClassifiedFailure] = None,
) -> bool:
    """Xác định có cần đi qua `emit_advisory_proposal` trước `safe_fallback`/`finalize_candidate` hay không."""
    dec = ctx.pending_advisory_decision
    if dec is not None and (dec.new_proposal is not None or bool(dec.degradation_signals)):
        return True
    if ctx.infra_abort_threshold_reached:
        return True
    eff_failure = failure if failure is not None else ctx.last_failure
    if eff_failure is not None and (
        eff_failure.triggers_advisory_proposal or eff_failure.preserves_confirmed_governance_fact
    ):
        return True
    return False


def _terminal_recovery_target(
    ctx: E04TurnExecutionContext,
    failure: Optional[E04ClassifiedFailure] = None,
) -> str:
    """Chọn điểm vào thuộc đuôi DAG không chu trình (`emit_advisory_proposal` hoặc `safe_fallback`)."""
    if _should_route_to_advisory(ctx, failure=failure):
        return NODE_EMIT_ADVISORY_PROPOSAL
    return NODE_SAFE_FALLBACK


def route_after_load_context(
    state: AgentState,
    ctx: E04TurnExecutionContext,
    deps: Optional[E04GraphRuntimeDeps] = None,
) -> str:
    """Định tuyến sau `load_context`: đi tiếp `plan_chunk` hoặc thoát thẳng sang đuôi an toàn."""
    _ = (state, deps)
    if ctx.non_retryable_failure is not None or ctx.last_failure is not None or ctx.should_terminate:
        if ctx.clean_exhausted:
            return NODE_FINALIZE_CANDIDATE
        return _terminal_recovery_target(ctx)
    return NODE_PLAN_CHUNK


def route_after_plan_chunk(
    state: AgentState,
    ctx: E04TurnExecutionContext,
    deps: Optional[E04GraphRuntimeDeps] = None,
) -> str:
    """Định tuyến sau `plan_chunk`: kiểm `T-1` trước khi vào `draft_chunk`, ngược lại thoát DAG."""
    if ctx.clean_exhausted:
        return NODE_FINALIZE_CANDIDATE

    dec = ctx.pending_advisory_decision
    if dec is not None:
        if dec.decision_kind == ReplanDecisionKind.CLEAN_SKU_EXHAUSTED:
            return NODE_FINALIZE_CANDIDATE
        if dec.new_proposal is not None or dec.degradation_signals:
            return NODE_EMIT_ADVISORY_PROPOSAL
        return NODE_SAFE_FALLBACK

    if ctx.non_retryable_failure is not None or ctx.last_failure is not None or ctx.should_terminate:
        return _terminal_recovery_target(ctx)

    if state.selected_topic_id is None or ctx.selected_topic is None:
        return NODE_SAFE_FALLBACK

    expected_role = CallRole.REPLAN_DRAFT if ctx.is_replan_draft else CallRole.INITIAL_DRAFT
    if not _can_admit_call(ctx, deps, expected_role):
        return _terminal_recovery_target(ctx)
    return NODE_DRAFT_CHUNK


def _route_after_generation_attempt(
    state: AgentState,
    ctx: E04TurnExecutionContext,
    deps: Optional[E04GraphRuntimeDeps],
) -> str:
    """Định tuyến chung sau `draft_chunk` và `bounded_rewrite` tuân thủ 7 mức ưu tiên và `T-1`/`T-2`."""
    if (
        ctx.non_retryable_failure is None
        and state.draft_candidate is not None
        and state.draft_candidate.verification_status == CandidateVerificationStatus.DRAFT
    ):
        return NODE_CHECK_REPETITION

    failure = ctx.last_failure
    if ctx.non_retryable_failure is not None:
        return _terminal_recovery_target(ctx, failure=failure)

    if failure is not None:
        if failure.priority <= E04FailurePriority.P3_BUDGET_OR_DEADLINE_EXHAUSTED:
            return _terminal_recovery_target(ctx, failure=failure)
        if failure.priority == E04FailurePriority.P5_TRANSIENT_PROVIDER:
            if (
                failure.is_retryable_transient
                and ctx.pending_retry_request is not None
                and _can_admit_pre_backoff(ctx, deps)
            ):
                return NODE_TRANSIENT_RETRY
            return _terminal_recovery_target(ctx, failure=failure)
        if failure.priority == E04FailurePriority.P4_CONFLICT_OR_PROHIBITED_POLICY:
            return _terminal_recovery_target(ctx, failure=failure)
        if failure.is_retryable_rewrite:
            if state.rewrite_budget.can_retry and _can_admit_call(ctx, deps, CallRole.BOUNDED_REWRITE):
                return NODE_BOUNDED_REWRITE
            return _terminal_recovery_target(ctx, failure=failure)
        return _terminal_recovery_target(ctx, failure=failure)

    if state.rewrite_budget.can_retry and _can_admit_call(ctx, deps, CallRole.BOUNDED_REWRITE):
        return NODE_BOUNDED_REWRITE
    return _terminal_recovery_target(ctx)


def route_after_draft_chunk(
    state: AgentState,
    ctx: E04TurnExecutionContext,
    deps: Optional[E04GraphRuntimeDeps] = None,
) -> str:
    """Định tuyến sau `draft_chunk`: qua `check_repetition`, `transient_retry`, `bounded_rewrite`, hoặc thoát DAG."""
    return _route_after_generation_attempt(state, ctx, deps)


def route_after_bounded_rewrite(
    state: AgentState,
    ctx: E04TurnExecutionContext,
    deps: Optional[E04GraphRuntimeDeps] = None,
) -> str:
    """Định tuyến sau `bounded_rewrite`: qua `check_repetition`, `transient_retry`, `bounded_rewrite`, hoặc thoát DAG."""
    return _route_after_generation_attempt(state, ctx, deps)


def route_after_check_repetition(
    state: AgentState,
    ctx: E04TurnExecutionContext,
    deps: Optional[E04GraphRuntimeDeps] = None,
) -> str:
    """Định tuyến sau `check_repetition`: `check_guardrails`, `bounded_rewrite`, `tactical_replan` hoặc thoát DAG."""
    if ctx.non_retryable_failure is not None:
        return _terminal_recovery_target(ctx)

    rep = ctx.last_repetition_result
    if rep is None or not rep.is_repetitive or rep.recommended_action == RepetitionAction.ALLOW:
        if (
            state.draft_candidate is not None
            and state.draft_candidate.verification_status == CandidateVerificationStatus.DRAFT
        ):
            return NODE_CHECK_GUARDRAILS
        return _terminal_recovery_target(ctx)

    if rep.recommended_action == RepetitionAction.SWITCH_TOPIC:
        if _can_enter_tactical_replan(ctx, deps):
            return NODE_TACTICAL_REPLAN
        return _terminal_recovery_target(ctx)

    if state.rewrite_budget.can_retry and _can_admit_call(ctx, deps, CallRole.BOUNDED_REWRITE):
        return NODE_BOUNDED_REWRITE
    return _terminal_recovery_target(ctx)


def route_after_check_guardrails(
    state: AgentState,
    ctx: E04TurnExecutionContext,
    deps: Optional[E04GraphRuntimeDeps] = None,
) -> str:
    """Định tuyến sau `check_guardrails`: qua `verify_p05`, `bounded_rewrite`, `tactical_replan` hoặc thoát DAG."""
    bundle = ctx.last_guardrail_bundle
    failure = ctx.last_failure if ctx.last_failure is not None else (bundle.failure if bundle else None)

    if (
        ctx.non_retryable_failure is None
        and ctx.last_failure is None
        and bundle is not None
        and bundle.passed
        and state.draft_candidate is not None
        and state.draft_candidate.verification_status == CandidateVerificationStatus.DRAFT
    ):
        return NODE_VERIFY_P05

    if ctx.non_retryable_failure is not None:
        return _terminal_recovery_target(ctx, failure=failure)

    if failure is not None:
        if failure.priority <= E04FailurePriority.P3_BUDGET_OR_DEADLINE_EXHAUSTED:
            return _terminal_recovery_target(ctx, failure=failure)
        if failure.triggers_tactical_replan:
            if _can_enter_tactical_replan(ctx, deps):
                return NODE_TACTICAL_REPLAN
            return _terminal_recovery_target(ctx, failure=failure)
        if failure.priority == E04FailurePriority.P4_CONFLICT_OR_PROHIBITED_POLICY:
            return _terminal_recovery_target(ctx, failure=failure)
        if failure.is_retryable_rewrite:
            if state.rewrite_budget.can_retry and _can_admit_call(ctx, deps, CallRole.BOUNDED_REWRITE):
                return NODE_BOUNDED_REWRITE
            return _terminal_recovery_target(ctx, failure=failure)

    return _terminal_recovery_target(ctx, failure=failure)


def route_after_verify_p05(
    state: AgentState,
    ctx: E04TurnExecutionContext,
    deps: Optional[E04GraphRuntimeDeps] = None,
) -> str:
    """Định tuyến sau `verify_p05`: chốt `finalize_candidate` nếu `VERIFIED`, hoặc rewrite/thoát DAG."""
    if (
        state.verified_candidate is not None
        and state.verified_candidate.verification_status == CandidateVerificationStatus.VERIFIED
        and state.verified_candidate.is_ready_for_tts()
    ):
        return NODE_FINALIZE_CANDIDATE

    outcome = ctx.last_p05_outcome
    failure = ctx.last_failure if ctx.last_failure is not None else (outcome.failure if outcome else None)

    if ctx.non_retryable_failure is not None:
        return _terminal_recovery_target(ctx, failure=failure)

    if failure is not None and failure.priority <= E04FailurePriority.P4_CONFLICT_OR_PROHIBITED_POLICY:
        if failure.triggers_tactical_replan and _can_enter_tactical_replan(ctx, deps):
            return NODE_TACTICAL_REPLAN
        return _terminal_recovery_target(ctx, failure=failure)

    if (failure is None or failure.is_retryable_rewrite) and state.rewrite_budget.can_retry:
        if _can_admit_call(ctx, deps, CallRole.BOUNDED_REWRITE):
            return NODE_BOUNDED_REWRITE

    return _terminal_recovery_target(ctx, failure=failure)


def route_after_transient_retry(
    state: AgentState,
    ctx: E04TurnExecutionContext,
    deps: Optional[E04GraphRuntimeDeps] = None,
) -> str:
    """Định tuyến sau `transient_retry` (`T-2`): trả về caller gốc nếu admitted, ngược lại thoát DAG."""
    _ = (state, deps)
    pending = ctx.pending_retry_request
    if (
        ctx.transient_retry_active
        and pending is not None
        and ctx.non_retryable_failure is None
    ):
        if pending.caller_node == NODE_BOUNDED_REWRITE:
            return NODE_BOUNDED_REWRITE
        return NODE_DRAFT_CHUNK
    return _terminal_recovery_target(ctx)


def route_after_tactical_replan(
    state: AgentState,
    ctx: E04TurnExecutionContext,
    deps: Optional[E04GraphRuntimeDeps] = None,
) -> str:
    """Định tuyến sau `tactical_replan`: sang `draft_chunk` khi `T-1` đạt, ngược lại thoát DAG (`T-2`)."""
    if (
        ctx.non_retryable_failure is None
        and not ctx.should_terminate
        and ctx.is_replan_draft
        and state.selected_topic_id is not None
        and ctx.selected_topic is not None
        and _can_admit_call(ctx, deps, CallRole.REPLAN_DRAFT)
    ):
        return NODE_DRAFT_CHUNK

    dec = ctx.pending_advisory_decision
    if dec is not None and (dec.new_proposal is not None or dec.degradation_signals):
        return NODE_EMIT_ADVISORY_PROPOSAL
    return _terminal_recovery_target(ctx)


def route_after_emit_advisory_proposal(
    state: AgentState,
    ctx: E04TurnExecutionContext,
    deps: Optional[E04GraphRuntimeDeps] = None,
) -> str:
    """Định tuyến sau `emit_advisory_proposal`: đi tiếp `safe_fallback` hoặc chốt thẳng `finalize_candidate`."""
    _ = (state, deps)
    if ctx.clean_exhausted:
        return NODE_FINALIZE_CANDIDATE
    dec = ctx.pending_advisory_decision
    if dec is not None and dec.decision_kind in {
        ReplanDecisionKind.INFRA_ABORT_ADVISORY,
        ReplanDecisionKind.FAIL_CLOSED_UNCERTAIN,
    }:
        return NODE_FINALIZE_CANDIDATE
    return NODE_SAFE_FALLBACK


__all__ = [
    "E04_CANONICAL_NODES",
    "NODE_BOUNDED_REWRITE",
    "NODE_CHECK_GUARDRAILS",
    "NODE_CHECK_REPETITION",
    "NODE_DRAFT_CHUNK",
    "NODE_EMIT_ADVISORY_PROPOSAL",
    "NODE_FINALIZE_CANDIDATE",
    "NODE_LOAD_CONTEXT",
    "NODE_PLAN_CHUNK",
    "NODE_SAFE_FALLBACK",
    "NODE_TACTICAL_REPLAN",
    "NODE_TRANSIENT_RETRY",
    "NODE_VERIFY_P05",
    "compute_e04_node_bound",
    "compute_e04_recursion_limit",
    "route_after_bounded_rewrite",
    "route_after_check_guardrails",
    "route_after_check_repetition",
    "route_after_draft_chunk",
    "route_after_emit_advisory_proposal",
    "route_after_load_context",
    "route_after_plan_chunk",
    "route_after_tactical_replan",
    "route_after_transient_retry",
    "route_after_verify_p05",
]
