"""Node `check_guardrails` trong đồ thị 12-node `P06-E04`: chạy kiểm định nội dung T03 + T04 + hygiene + R02.

1. File này giải quyết vấn đề gì?
   Thực thi tầng kiểm soát nội dung tập trung trước khi gửi ứng viên sang `verify_p05`,
   bảo đảm mọi bản nháp chủ động (`DRAFT`) đều vượt qua T03 `EvidenceConflictDetector`,
   T04 `ProhibitedTopicGuard` (tách biệt Case A/B/C), T04 `QualifierPreservationGuard`
   (`topic_independent_turn_authorized=False`), `check_spoken_text_hygiene`, và
   `validate_draft_evidence_attribution(..., strict_claim_ids=True)`.
2. Trách nhiệm chính của module là gì?
   Đọc `state.draft_candidate`, `ctx.selected_topic`, `ctx.current_snapshot`, gọi
   `E04VerificationPipeline.run_guardrails(...)`, lưu `ctx.last_guardrail_bundle` /
   `ctx.last_failure` / `ctx.confirmed_governance_reasons`, và cập nhật
   `state.rewrite_budget.last_failure_reasons` khi thất bại.
3. Module này liên kết với các thành phần nào?
   Sử dụng `E04VerificationPipeline`, `_validate_node_updates`, `_make_p1_failure`,
   `_record_confirmed_governance_facts` từ `p06.agent.e04.verification_pipeline`,
   và các hợp đồng `p06.agent.e04.deps`, `p06.agent.e04.failure_routing`, `p06.schemas`.
4. Input và output chính là gì?
   Input là `(state: AgentState, deps: E04GraphRuntimeDeps, ctx: E04TurnExecutionContext)`;
   Output là `dict[str, Any]` chứa cập nhật `AgentState` đã qua `validated_update()`.
5. Có những constraints hoặc invariants quan trọng nào?
   - Sử dụng chuỗi tên node literal `"check_guardrails"`, không nhập `nodes._common` hay `routing`.
   - Không bao giờ tự cấp `VERIFIED` hoặc bật `topic_independent_turn_authorized=True` cho luồng chủ động.
   - Bảo toàn sự thật quản trị (`ctx.confirmed_governance_reasons`) khi T03 conflict hoặc T04 Case A/B xảy ra.
"""

from __future__ import annotations

from typing import Any

from p06.agent.e04.deps import E04GraphRuntimeDeps, E04TurnExecutionContext
from p06.agent.e04.failure_routing import E04FailurePriority
from p06.agent.e04.verification_pipeline import (
    E04VerificationPipeline,
    _make_p1_failure,
    _record_confirmed_governance_facts,
    _validate_node_updates,
)
from p06.schemas.state import AgentState, RewriteBudgetState
from p06.schemas.story import StoryChunkRole


def run_check_guardrails(
    state: AgentState,
    deps: E04GraphRuntimeDeps,
    ctx: E04TurnExecutionContext,
) -> dict[str, Any]:
    """Chạy `E04VerificationPipeline.run_guardrails(...)` cho `state.draft_candidate` tại `check_guardrails`."""
    candidate = state.draft_candidate
    if candidate is None:
        failure = _make_p1_failure(
            "MISSING_DRAFT_CANDIDATE",
            "Thiếu state.draft_candidate khi bước vào check_guardrails.",
            source_stage="check_guardrails",
        )
        ctx.last_guardrail_bundle = None
        ctx.last_failure = failure
        ctx.non_retryable_failure = failure.code
        return _validate_node_updates(
            state,
            ctx,
            "check_guardrails",
            verified_candidate=None,
            rewrite_budget=RewriteBudgetState(
                max_retries=state.rewrite_budget.max_retries,
                retries_used=state.rewrite_budget.retries_used,
                last_failure_reasons=[failure.code],
            ),
        )

    selected_topic = ctx.selected_topic
    if selected_topic is None:
        failure = _make_p1_failure(
            "MISSING_SELECTED_TOPIC",
            "Thiếu ctx.selected_topic khi bước vào check_guardrails.",
            source_stage="check_guardrails",
        )
        ctx.last_guardrail_bundle = None
        ctx.last_failure = failure
        ctx.non_retryable_failure = failure.code
        return _validate_node_updates(
            state,
            ctx,
            "check_guardrails",
            verified_candidate=None,
            rewrite_budget=RewriteBudgetState(
                max_retries=state.rewrite_budget.max_retries,
                retries_used=state.rewrite_budget.retries_used,
                last_failure_reasons=[failure.code],
            ),
        )

    if state.selected_topic_id is not None and selected_topic.topic_id != state.selected_topic_id:
        failure = _make_p1_failure(
            "SELECTED_TOPIC_MISMATCH",
            f"ctx.selected_topic.topic_id='{selected_topic.topic_id}' không khớp state.selected_topic_id='{state.selected_topic_id}'.",
            source_stage="check_guardrails",
        )
        ctx.last_guardrail_bundle = None
        ctx.last_failure = failure
        ctx.non_retryable_failure = failure.code
        return _validate_node_updates(
            state,
            ctx,
            "check_guardrails",
            verified_candidate=None,
            rewrite_budget=RewriteBudgetState(
                max_retries=state.rewrite_budget.max_retries,
                retries_used=state.rewrite_budget.retries_used,
                last_failure_reasons=[failure.code],
            ),
        )

    current_snapshot = ctx.current_snapshot
    if current_snapshot is None:
        failure = _make_p1_failure(
            "MISSING_CURRENT_SNAPSHOT",
            "Thiếu ctx.current_snapshot khi bước vào check_guardrails.",
            source_stage="check_guardrails",
        )
        ctx.last_guardrail_bundle = None
        ctx.last_failure = failure
        ctx.non_retryable_failure = failure.code
        return _validate_node_updates(
            state,
            ctx,
            "check_guardrails",
            verified_candidate=None,
            rewrite_budget=RewriteBudgetState(
                max_retries=state.rewrite_budget.max_retries,
                retries_used=state.rewrite_budget.retries_used,
                last_failure_reasons=[failure.code],
            ),
        )

    pipeline = E04VerificationPipeline.from_deps(deps)
    draft_role = (
        state.draft_chunk.role
        if state.draft_chunk is not None
        else StoryChunkRole.PRODUCT_STORY
    )
    orig_cand = ctx.original_draft_candidate if state.rewrite_budget.retries_used > 0 else None
    bundle = pipeline.run_guardrails(
        candidate=candidate,
        story_plan=state.story_plan,
        snapshot=current_snapshot,
        active_sku_id=state.active_sku_id,
        session_epoch=state.session_epoch,
        topic=selected_topic,
        draft_role=draft_role,
        covered_claim_ids=ctx.covered_claim_ids,
        evaluation_time=deps.clock.now(),
        original_candidate=orig_cand,
        state=state,
        require_draft_status=True,
        topic_independent_turn_authorized=False,
    )
    ctx.last_guardrail_bundle = bundle

    if bundle.passed:
        ctx.last_failure = None
        return _validate_node_updates(
            state,
            ctx,
            "check_guardrails",
            rewrite_budget=RewriteBudgetState(
                max_retries=state.rewrite_budget.max_retries,
                retries_used=state.rewrite_budget.retries_used,
                last_failure_reasons=[],
            ),
        )

    failure = bundle.failure or _make_p1_failure(
        "GUARDRAILS_FAILED",
        "check_guardrails từ chối ứng viên không rõ lý do.",
        source_stage="check_guardrails",
        reason_codes=bundle.reason_codes,
    )
    ctx.last_failure = failure
    ctx.last_failed_draft_text = candidate.text
    _record_confirmed_governance_facts(ctx, failure)
    if failure.priority == E04FailurePriority.P1_SECURITY_PLAN_RIGHTS:
        ctx.non_retryable_failure = f"{failure.code}: {', '.join(failure.reason_codes)}"

    failure_reasons = list(
        dict.fromkeys(bundle.reason_codes or failure.reason_codes or (failure.code,))
    )
    return _validate_node_updates(
        state,
        ctx,
        "check_guardrails",
        verified_candidate=None,
        rewrite_budget=RewriteBudgetState(
            max_retries=state.rewrite_budget.max_retries,
            retries_used=state.rewrite_budget.retries_used,
            last_failure_reasons=failure_reasons,
        ),
    )


__all__ = ["run_check_guardrails"]
