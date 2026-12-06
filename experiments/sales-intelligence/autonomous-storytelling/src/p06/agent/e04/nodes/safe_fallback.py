"""Node `safe_fallback` trong đồ thị 12-node `P06-E04`: rút lui an toàn 0-LLM qua `FallbackRefreshService`.

1. File này giải quyết vấn đề gì?
   Khi lượt chính gặp lỗi hoặc cạn ngân sách/deadline, chọn câu dự phòng gắn đường cơ sở vật chất
   (`BoundFallbackCandidate`) cho `state.active_sku_id` và xác thực trực tiếp hoặc làm mới an toàn
   qua quy trình 8 bước `OD-E04-02` (`FallbackRefreshService.select_or_refresh_fallback`), hoặc rút lui
   fail-closed `SAFE_ABORT_NO_CANDIDATE` nếu không có ứng viên hợp lệ.
2. Trách nhiệm chính của module là gì?
   - Tuyệt đối không gọi LLM (`0` LLM calls).
   - Thu nhận/kiểm chứng snapshot tin cậy mới nhất qua `evidence_bridge` + `verify_coherent_snapshot_trust`.
   - Lọc `deps.bound_fallback_candidates` theo `state.active_sku_id`, loại bỏ các câu đã phát trong
     `state.played_history` (`excluded_normalized_texts`), áp chặt `deps.topic_independent_fallback_authorized`.
   - Nếu đạt: dựng `VerificationProvenanceRecord`, đặt `verified_candidate`, `draft_chunk=None`,
     `draft_candidate=None`, `turn_outcome=FALLBACK_PREAPPROVED`, `ctx.used_fallback=True`,
     `ctx.fallback_outcome=outcome`, `ctx.covered_claim_ids=()` (giữ nguyên `completed_topic_ids`).
   - Nếu từ chối / không có baseline: đặt `verified_candidate=None`, `turn_outcome=SAFE_ABORT_NO_CANDIDATE`,
     `ctx.used_fallback=False`, `ctx.fallback_outcome=outcome`.
3. Module này liên kết với các thành phần nào?
   Sử dụng `deps.fallback_service`, `deps.evidence_bridge`, `deps.knowledge_verifier`,
   `verify_coherent_snapshot_trust`, `_validate_node_updates`, và các DTO từ `p06.schemas`.
4. Input và output chính là gì?
   Input là `(state: AgentState, deps: E04GraphRuntimeDeps, ctx: E04TurnExecutionContext)`;
   Output là `dict[str, Any]` cập nhật `AgentState` đã qua `validated_update()`.
5. Có những constraints hoặc invariants quan trọng nào?
   - Sử dụng chuỗi tên node literal `"safe_fallback"`, không nhập `nodes._common` hay `routing`.
   - KHÔNG BAO GIỜ gọi LLM, KHÔNG đặt `is_playback_completed=True`, KHÔNG phát `DegradationType.FALLBACK_USED`
     sớm trước playback ACK ở B5, và KHÔNG quay vòng về `draft_chunk`/`bounded_rewrite`.
"""

from __future__ import annotations

from typing import Any

from p06.adapters.trusted_evidence_bridge import (
    IncoherentEvidenceSnapshotError,
    verify_coherent_snapshot_trust,
)
from p06.agent.e04.deps import E04GraphRuntimeDeps, E04TurnExecutionContext
from p06.agent.e04.failure_routing import E04FailureClassifier
from p06.agent.e04.verification_pipeline import (
    _make_p1_failure,
    _validate_node_updates,
)
from p06.guardrails.fallback_refresh import (
    FallbackRefreshAudit,
    FallbackRefreshStageRecord,
    FallbackSelectionOutcome,
)
from p06.guardrails.prohibited_topic_guard import compute_candidate_content_hash
from p06.schemas.candidate import CandidateOrigin
from p06.schemas.resilience import VerificationProvenanceRecord
from p06.schemas.state import AgentState, AgentTurnOutcome


def run_safe_fallback(
    state: AgentState,
    deps: E04GraphRuntimeDeps,
    ctx: E04TurnExecutionContext,
) -> dict[str, Any]:
    """Chọn hoặc làm mới câu dự phòng an toàn với 0 lần gọi LLM qua `FallbackRefreshService`."""
    ctx.next_topic_id_hint = None
    ctx.next_arc_id_hint = None
    ctx.covered_claim_ids = ()

    eval_ts = deps.clock.now()
    budget_snap = ctx.budget_manager.snapshot()

    try:
        raw_snap = deps.evidence_bridge.acquire_coherent_sku_snapshot(
            state.tenant_id,
            state.active_sku_id,
            at_time=eval_ts,
            catalog_sku_ids=deps.catalog_sku_ids,
        )
        trusted_snap = verify_coherent_snapshot_trust(raw_snap, require_process_seal=True)
        ctx.current_snapshot = trusted_snap
    except (IncoherentEvidenceSnapshotError, PermissionError, KeyError, ValueError) as exc:
        if ctx.last_failure is None:
            ctx.last_failure = E04FailureClassifier.classify_exception(
                exc,
                source_stage="safe_fallback",
            )
        ctx.used_fallback = False
        ctx.fallback_outcome = None
        ctx.verification_provenance = None
        return _validate_node_updates(
            state,
            ctx,
            "safe_fallback",
            verified_candidate=None,
            draft_chunk=None,
            draft_candidate=None,
            turn_outcome=AgentTurnOutcome.SAFE_ABORT_NO_CANDIDATE,
            turn_budget=budget_snap.state,
        )

    matching_bounds = tuple(
        bound
        for bound in deps.bound_fallback_candidates
        if (
            bound.baseline.sku_id == state.active_sku_id
            and bound.baseline.tenant_id == state.tenant_id
            and bound.baseline.session_id == state.session_id
            and bound.baseline.session_epoch == state.session_epoch
        )
    )
    excluded_texts = tuple(
        turn.spoken_text
        for turn in state.played_history
        if isinstance(turn.spoken_text, str) and turn.spoken_text.strip()
    )

    if (
        deps.max_fallback_refreshes_per_boundary == 0
        and matching_bounds
        and all(
            b.baseline.original_snapshot_versions != trusted_snap.snapshot_versions
            for b in matching_bounds
        )
    ):
        rejected_outcome = FallbackSelectionOutcome(
            status="REJECTED",
            refresh_attempted=False,
            refresh_succeeded=False,
            candidate=None,
            final_candidate_content_hash=None,
            snapshot_versions=None,
            gate_decision_id=None,
            failure_reasons=("FALLBACK_REFRESH_LIMIT_EXCEEDED",),
            audit=FallbackRefreshAudit(
                candidate_id=matching_bounds[0].candidate.candidate_id,
                sku_id=state.active_sku_id,
                baseline_versions=matching_bounds[0].baseline.original_snapshot_versions,
                fresh_versions=trusted_snap.snapshot_versions,
                stages=(
                    FallbackRefreshStageRecord(
                        stage_name="refresh_budget_bound_check",
                        passed=False,
                        reason_codes=("FALLBACK_REFRESH_LIMIT_EXCEEDED",),
                        detail="max_fallback_refreshes_per_boundary=0 chặn làm mới binding cũ.",
                    ),
                ),
            ),
            is_playback_completed=False,
        )
        if ctx.last_failure is None:
            ctx.last_failure = E04FailureClassifier.classify_p05_rejection(
                rejected_outcome.failure_reasons,
                source_stage="safe_fallback",
            )
        ctx.used_fallback = False
        ctx.fallback_outcome = rejected_outcome
        ctx.verification_provenance = None
        return _validate_node_updates(
            state,
            ctx,
            "safe_fallback",
            verified_candidate=None,
            draft_chunk=None,
            draft_candidate=None,
            turn_outcome=AgentTurnOutcome.SAFE_ABORT_NO_CANDIDATE,
            turn_budget=budget_snap.state,
        )

    outcome = deps.fallback_service.select_or_refresh_fallback(
        matching_bounds,
        fresh_snapshot=trusted_snap,
        story_plan=state.story_plan,
        verifier=deps.knowledge_verifier,
        evaluation_time=eval_ts,
        evidence_bridge=deps.evidence_bridge,
        topic_independent_turn_authorized=deps.topic_independent_fallback_authorized,
        excluded_normalized_texts=excluded_texts,
        max_refresh_attempts=max(0, deps.max_fallback_refreshes_per_boundary - ctx.fallback_refresh_attempts_used),
    )
    if outcome.refresh_attempted:
        ctx.fallback_refresh_attempts_used += 1

    if (
        outcome.status in ("VERIFIED_DIRECT", "REFRESHED_AND_VERIFIED")
        and outcome.candidate is not None
        and outcome.gate_decision_id is not None
        and outcome.snapshot_versions is not None
        and outcome.is_playback_completed is False
    ):
        cand = outcome.candidate
        if (
            cand.origin != CandidateOrigin.PREAPPROVED_FALLBACK
            or not cand.is_ready_for_tts()
            or bool(cand.proposed_coverage.covered_topic_ids)
            or cand.proposed_coverage.is_authoritative is not False
            or cand.tenant_id != state.tenant_id
            or cand.session_id != state.session_id
            or cand.session_epoch != state.session_epoch
        ):
            fail = _make_p1_failure(
                "FALLBACK_INVARIANT_VIOLATION",
                "Ứng viên dự phòng trả về vi phạm điều kiện origin/coverage/scope.",
                source_stage="safe_fallback",
            )
            if ctx.last_failure is None:
                ctx.last_failure = fail
            ctx.used_fallback = False
            ctx.fallback_outcome = outcome
            ctx.verification_provenance = None
            return _validate_node_updates(
                state,
                ctx,
                "safe_fallback",
                verified_candidate=None,
                draft_chunk=None,
                draft_candidate=None,
                turn_outcome=AgentTurnOutcome.SAFE_ABORT_NO_CANDIDATE,
                turn_budget=budget_snap.state,
            )

        cand_hash = compute_candidate_content_hash(cand)
        provenance = VerificationProvenanceRecord(
            candidate_id=cand.candidate_id,
            candidate_content_hash=cand_hash,
            tenant_id=state.tenant_id,
            session_id=state.session_id,
            session_epoch=state.session_epoch,
            plan_id=state.story_plan.plan_id,
            plan_revision=state.story_plan.plan_revision,
            sku_id=state.active_sku_id,
            snapshot_versions=outcome.snapshot_versions,
            guardrail_decision_ids=(
                f"safe_fallback:{outcome.status}:{cand_hash[:12]}",
            ),
            p05_gate_decision_id=outcome.gate_decision_id,
        )
        ctx.used_fallback = True
        ctx.fallback_outcome = outcome
        ctx.verification_provenance = provenance
        ctx.covered_claim_ids = ()
        return _validate_node_updates(
            state,
            ctx,
            "safe_fallback",
            verified_candidate=cand,
            draft_chunk=None,
            draft_candidate=None,
            turn_outcome=AgentTurnOutcome.FALLBACK_PREAPPROVED,
            turn_budget=budget_snap.state,
        )

    if ctx.last_failure is None:
        ctx.last_failure = E04FailureClassifier.classify_p05_rejection(
            outcome.failure_reasons,
            source_stage="safe_fallback",
        )
    ctx.used_fallback = False
    ctx.fallback_outcome = outcome
    ctx.verification_provenance = None
    ctx.covered_claim_ids = ()
    return _validate_node_updates(
        state,
        ctx,
        "safe_fallback",
        verified_candidate=None,
        draft_chunk=None,
        draft_candidate=None,
        turn_outcome=AgentTurnOutcome.SAFE_ABORT_NO_CANDIDATE,
        turn_budget=budget_snap.state,
    )


__all__ = ["run_safe_fallback"]
