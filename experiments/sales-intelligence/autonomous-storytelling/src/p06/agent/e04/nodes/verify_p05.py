"""Node `verify_p05` (Checkpoint 2) trong đồ thị 12-node `P06-E04`: xác thực P05 & chống TOCTOU.

1. File này giải quyết vấn đề gì?
   Thực thi ranh giới Checkpoint 2 (`T06-REQ-06`): tái thu nhận snapshot tri thức tin cậy,
   phát hiện đột biến ứng viên hoặc trôi snapshot sau `check_guardrails`, gọi cổng P05
   `KnowledgeVerifierPort.verify_candidate()`, kiểm tra `checked_*_version` + hash + deadline,
   và tạo `VerificationProvenanceRecord`.
2. Trách nhiệm chính của module là gì?
   Ủy quyền cho `E04VerificationPipeline.run_checkpoint2_verify_p05(...)`, ghi `P05AttemptTrace`
   vào `ctx.p05_decisions`, kiểm tra deadline còn hiệu lực trên `ctx.budget_manager`, và cập nhật
   `AgentState` (`verified_candidate`, `turn_budget`, `turn_outcome=VERIFIED_READY`) khi đạt.
3. Module này liên kết với các thành phần nào?
   Sử dụng `E04VerificationPipeline`, `_validate_node_updates`, `_make_p1_failure`,
   `_record_confirmed_governance_facts` từ `p06.agent.e04.verification_pipeline`,
   `P05AttemptTrace` (`p06.agent.deps`), `E04FailurePriority`/`E04ClassifiedFailure`, và `p06.schemas`.
4. Input và output chính là gì?
   Input là `(state: AgentState, deps: E04GraphRuntimeDeps, ctx: E04TurnExecutionContext)`;
   Output là `dict[str, Any]` cập nhật `AgentState` đã kiểm định toàn vẹn.
5. Có những constraints hoặc invariants quan trọng nào?
   - Sử dụng chuỗi tên node literal `"verify_p05"`, không nhập `nodes._common` hay `routing`.
   - Tuyệt đối không cho `PROACTIVE_STORY` hưởng ngoại lệ làm mới phiên bản của fallback.
   - Khi PASS nhưng deadline (`compute` hoặc `wall_clock`) đã hết, phải fail-closed ở Level 3.
"""

from __future__ import annotations

from typing import Any

from p06.agent.deps import P05AttemptTrace
from p06.agent.e04.deps import E04GraphRuntimeDeps, E04TurnExecutionContext
from p06.agent.e04.failure_routing import (
    E04ClassifiedFailure,
    E04FailureClassifier,
    E04FailurePriority,
)
from p06.agent.e04.verification_pipeline import (
    E04VerificationPipeline,
    _make_p1_failure,
    _record_confirmed_governance_facts,
    _validate_node_updates,
)
from p06.schemas.candidate import CandidateVerificationStatus
from p06.schemas.state import AgentState, AgentTurnOutcome, RewriteBudgetState
from p06.schemas.story import StoryChunkRole


def run_verify_p05(
    state: AgentState,
    deps: E04GraphRuntimeDeps,
    ctx: E04TurnExecutionContext,
) -> dict[str, Any]:
    """Chạy Checkpoint 2 (`verify_p05`) qua `E04VerificationPipeline.run_checkpoint2_verify_p05(...)`."""
    candidate = state.draft_candidate
    if candidate is None:
        failure = _make_p1_failure(
            "MISSING_DRAFT_CANDIDATE_FOR_P05",
            "Thiếu state.draft_candidate khi bước vào verify_p05.",
            source_stage="verify_p05",
        )
        ctx.last_failure = failure
        ctx.last_p05_outcome = None
        ctx.verification_provenance = None
        ctx.non_retryable_failure = failure.code
        return _validate_node_updates(
            state,
            ctx,
            "verify_p05",
            verified_candidate=None,
            turn_budget=ctx.budget_manager.snapshot().state,
        )

    bundle = ctx.last_guardrail_bundle
    if bundle is None:
        failure = _make_p1_failure(
            "MISSING_GUARDRAIL_BUNDLE_FOR_P05",
            "Thiếu ctx.last_guardrail_bundle trước verify_p05 (cấm bỏ qua check_guardrails).",
            source_stage="verify_p05",
        )
        ctx.last_failure = failure
        ctx.last_p05_outcome = None
        ctx.verification_provenance = None
        ctx.non_retryable_failure = failure.code
        return _validate_node_updates(
            state,
            ctx,
            "verify_p05",
            verified_candidate=None,
            turn_budget=ctx.budget_manager.snapshot().state,
        )

    pipeline = E04VerificationPipeline.from_deps(deps)
    draft_role = (
        state.draft_chunk.role
        if state.draft_chunk is not None
        else StoryChunkRole.PRODUCT_STORY
    )
    orig_cand = ctx.original_draft_candidate if state.rewrite_budget.retries_used > 0 else None
    outcome = pipeline.run_checkpoint2_verify_p05(
        candidate=candidate,
        story_plan=state.story_plan,
        active_sku_id=state.active_sku_id,
        evidence_bridge=deps.evidence_bridge,
        knowledge_verifier=deps.knowledge_verifier,
        guardrail_bundle=bundle,
        expected_snapshot=ctx.current_snapshot,
        session_epoch=state.session_epoch,
        topic=ctx.selected_topic,
        draft_role=draft_role,
        covered_claim_ids=ctx.covered_claim_ids,
        evaluation_time=deps.clock.now(),
        original_candidate=orig_cand,
        catalog_sku_ids=deps.catalog_sku_ids,
        state=state,
        require_draft_status=True,
    )
    ctx.last_p05_outcome = outcome

    budget_snap = ctx.budget_manager.snapshot()

    if outcome.passed:
        if budget_snap.remaining_compute_sec <= 0.0 or budget_snap.remaining_wall_sec <= 0.0:
            deadline_fail = E04ClassifiedFailure(
                priority=E04FailurePriority.P3_BUDGET_OR_DEADLINE_EXHAUSTED,
                code="DEADLINE_EXPIRED_AT_VERIFY_P05",
                reason_codes=("DEADLINE_EXPIRED_AT_VERIFY_P05",),
                source_stage="verify_p05",
                details="Compute hoặc hard wall-clock deadline đã hết tại thời điểm verify_p05.",
                is_infra_fault=False,
                is_retryable_rewrite=False,
            )
            ctx.last_failure = deadline_fail
            ctx.verification_provenance = None
            ctx.p05_decisions.append(
                P05AttemptTrace(
                    attempt=state.rewrite_budget.retries_used,
                    candidate_id=candidate.candidate_id,
                    status="REJECTED",
                    gate_decision_id=None,
                    reasons=("DEADLINE_EXPIRED_AT_VERIFY_P05",),
                    is_non_retryable=True,
                )
            )
            return _validate_node_updates(
                state,
                ctx,
                "verify_p05",
                verified_candidate=None,
                turn_budget=budget_snap.state,
            )

        verified_cand = outcome.assert_valid_verified()
        ctx.last_failure = None
        ctx.verification_provenance = outcome.provenance
        ctx.p05_decisions.append(
            P05AttemptTrace(
                attempt=state.rewrite_budget.retries_used,
                candidate_id=candidate.candidate_id,
                status=CandidateVerificationStatus.VERIFIED.value,
                gate_decision_id=outcome.p05_gate_decision_id,
                reasons=(),
                is_non_retryable=False,
            )
        )
        return _validate_node_updates(
            state,
            ctx,
            "verify_p05",
            verified_candidate=verified_cand,
            draft_candidate=None,
            turn_budget=budget_snap.state,
            turn_outcome=AgentTurnOutcome.VERIFIED_READY,
            rewrite_budget=RewriteBudgetState(
                max_retries=state.rewrite_budget.max_retries,
                retries_used=state.rewrite_budget.retries_used,
                last_failure_reasons=[],
            ),
        )

    failure = outcome.failure or E04FailureClassifier.classify_p05_rejection(
        outcome.reason_codes,
        source_stage="verify_p05",
    )
    ctx.last_failure = failure
    ctx.last_failed_draft_text = candidate.text
    ctx.verification_provenance = None
    _record_confirmed_governance_facts(ctx, failure)

    is_non_retryable = not failure.is_retryable_rewrite
    if is_non_retryable and failure.priority == E04FailurePriority.P1_SECURITY_PLAN_RIGHTS:
        ctx.non_retryable_failure = f"{failure.code}: {', '.join(failure.reason_codes)}"

    reasons = tuple(
        dict.fromkeys(outcome.reason_codes or failure.reason_codes or (failure.code,))
    )
    ctx.p05_decisions.append(
        P05AttemptTrace(
            attempt=state.rewrite_budget.retries_used,
            candidate_id=candidate.candidate_id,
            status="REJECTED",
            gate_decision_id=None,
            reasons=reasons,
            is_non_retryable=is_non_retryable,
        )
    )
    updated_draft = (
        candidate.mark_rejected(list(reasons))
        if candidate.verification_status == CandidateVerificationStatus.DRAFT
        else candidate
    )
    return _validate_node_updates(
        state,
        ctx,
        "verify_p05",
        draft_candidate=updated_draft,
        verified_candidate=None,
        turn_budget=budget_snap.state,
        rewrite_budget=RewriteBudgetState(
            max_retries=state.rewrite_budget.max_retries,
            retries_used=state.rewrite_budget.retries_used,
            last_failure_reasons=list(reasons),
        ),
    )


__all__ = ["run_verify_p05"]
