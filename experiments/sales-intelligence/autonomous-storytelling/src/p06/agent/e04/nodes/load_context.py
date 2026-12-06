"""Node `load_context` trong đồ thị 12-node `P06-E04`: xác thực thẩm quyền plan, chụp tri thức đồng bộ và kiểm định T03/T04 cấp SKU.

1. File này giải quyết vấn đề gì?
   Ngăn chặn TOCTOU, rách dữ liệu tri thức, sửa đổi kế hoạch sau duyệt, SKU mất điều kiện
   hoặc mâu thuẫn bằng chứng cấp SKU trước khi tiêu tốn ngân sách gọi LLM.
2. Trách nhiệm chính của module là gì?
   - Kiểm tra `StoryPlan.approval_status == APPROVED`, `compute_full_e04_story_plan_sha256`
     và sự đồng nhất với `E04RecoveryStateManager` (nếu có).
   - Thu nhận `CoherentRuntimeEvidenceSnapshot` qua `P05TrustedEvidenceBridge` kèm
     `verify_coherent_snapshot_trust(..., require_process_seal=True)`.
   - Kiểm tra `view.is_eligible`, chạy `EvidenceConflictDetector` (T03) và
     `ProhibitedTopicGuard.prepare_policy_context` (T04) ở cấp SKU/ngữ cảnh.
   - Phân loại mọi sự cố bằng `E04FailureClassifier` để điều hướng sạch sang `emit_advisory_proposal`
     hoặc `safe_fallback` -> `finalize_candidate`.
3. Module này liên kết với các thành phần nào?
   Sử dụng `P05TrustedEvidenceBridge`, `verify_coherent_snapshot_trust`, `EvidenceConflictDetector`,
   `ProhibitedTopicGuard`, `E04RecoveryStateManager`, `E04FailureClassifier`, và `validate_e04_node_updates`.
4. Input và output chính là gì?
   Input là `AgentState`, `E04GraphRuntimeDeps`, `E04TurnExecutionContext`;
   Output là cập nhật `node_trace` (và `blocked_topics_snapshot`/`turn_budget`) hợp lệ.
5. Có những constraints hoặc invariants quan trọng nào?
   - `I-04`: Tuyệt đối không thay đổi `active_sku_id`.
   - `UNCERTAIN_AMBIGUOUS` fail-closed nhưng tuyệt đối không tạo governance block giả.
"""

from __future__ import annotations

from typing import Any

from p06.adapters.trusted_evidence_bridge import (
    IncoherentEvidenceSnapshotError,
    verify_coherent_snapshot_trust,
)
from p06.agent.e04.deps import E04GraphRuntimeDeps, E04TurnExecutionContext
from p06.agent.e04.failure_routing import (
    E04ClassifiedFailure,
    E04FailureClassifier,
    E04FailurePriority,
)
from p06.agent.e04.nodes._common import validate_e04_node_updates
from p06.agent.e04.recovery_state import compute_full_e04_story_plan_sha256
from p06.agent.e04.routing import NODE_LOAD_CONTEXT
from p06.guardrails.evidence_conflict_detector import (
    ConflictDetectionScope,
    EvidenceConflictDetectionError,
    EvidenceConflictDetector,
)
from p06.guardrails.prohibited_topic_guard import ProhibitedTopicGuard
from p06.planning.blocked_topic_registry import (
    ConflictFindingReference,
    TopicBlockRequest,
)
from p06.schemas.resilience import BlockKey, ConflictStatus, TopicBlockReason
from p06.schemas.state import AgentState
from p06.schemas.story import StoryPlanApprovalStatus


def _sku_topic_ids(state: AgentState) -> list[str]:
    """Lấy danh sách `topic_id` gắn tường minh với `state.active_sku_id`."""
    topics: list[str] = []
    for arc in state.story_plan.arcs:
        for topic in arc.topics:
            if topic.sku_id is not None:
                if topic.sku_id == state.active_sku_id:
                    topics.append(topic.topic_id)
            elif arc.sku_id == state.active_sku_id:
                topics.append(topic.topic_id)
    return topics


def run_load_context(
    state: AgentState,
    deps: E04GraphRuntimeDeps,
    ctx: E04TurnExecutionContext,
) -> dict[str, Any]:
    """Nạp và kiểm định ngữ cảnh kế hoạch + tri thức đồng bộ ở đầu lượt đồ thị 12-node."""
    if state.story_plan.approval_status != StoryPlanApprovalStatus.APPROVED:
        failure = E04ClassifiedFailure(
            priority=E04FailurePriority.P1_SECURITY_PLAN_RIGHTS,
            code="UNAPPROVED_STORY_PLAN",
            reason_codes=("UNAPPROVED_STORY_PLAN",),
            source_stage=NODE_LOAD_CONTEXT,
            details=f"StoryPlan chưa APPROVED: status={state.story_plan.approval_status.value}.",
        )
        ctx.last_failure = failure
        ctx.non_retryable_failure = f"{failure.code}: {failure.details}"
        return validate_e04_node_updates(state, NODE_LOAD_CONTEXT, ctx, deps)

    plan_sha = compute_full_e04_story_plan_sha256(state.story_plan)
    if ctx.approved_plan_sha256 and ctx.approved_plan_sha256 != plan_sha:
        failure = E04ClassifiedFailure(
            priority=E04FailurePriority.P1_SECURITY_PLAN_RIGHTS,
            code="APPROVED_PLAN_SHA256_MISMATCH",
            reason_codes=("APPROVED_PLAN_SHA256_MISMATCH",),
            source_stage=NODE_LOAD_CONTEXT,
            details="Mã SHA-256 StoryPlan không khớp với ngữ cảnh đã duyệt ban đầu.",
        )
        ctx.last_failure = failure
        ctx.non_retryable_failure = f"{failure.code}: {failure.details}"
        return validate_e04_node_updates(state, NODE_LOAD_CONTEXT, ctx, deps)
    ctx.approved_plan_sha256 = plan_sha

    if deps.recovery_manager is not None:
        mgr = deps.recovery_manager
        if (
            mgr.tenant_id != state.tenant_id
            or mgr.session_id != state.session_id
            or mgr.session_epoch != state.session_epoch
            or mgr.plan_id != state.story_plan.plan_id
            or mgr.plan_revision != state.story_plan.plan_revision
            or mgr.approved_plan_sha256 != plan_sha
            or mgr.active_sku_id != state.active_sku_id
        ):
            failure = E04ClassifiedFailure(
                priority=E04FailurePriority.P1_SECURITY_PLAN_RIGHTS,
                code="RECOVERY_MANAGER_SCOPE_OR_SHA_MISMATCH",
                reason_codes=("RECOVERY_MANAGER_SCOPE_OR_SHA_MISMATCH",),
                source_stage=NODE_LOAD_CONTEXT,
                details="E04RecoveryStateManager lệch scope, plan_revision, active_sku_id hoặc plan SHA.",
            )
            ctx.last_failure = failure
            ctx.non_retryable_failure = f"{failure.code}: {failure.details}"
            return validate_e04_node_updates(state, NODE_LOAD_CONTEXT, ctx, deps)

    eval_time = deps.clock.now()
    catalog_skus = deps.catalog_sku_ids or (state.active_sku_id,)
    try:
        raw_snap = deps.evidence_bridge.acquire_coherent_sku_snapshot(
            state.tenant_id,
            state.active_sku_id,
            at_time=eval_time,
            catalog_sku_ids=catalog_skus,
        )
        verified_snap = verify_coherent_snapshot_trust(raw_snap, require_process_seal=True)
    except (IncoherentEvidenceSnapshotError, PermissionError, KeyError, ValueError) as exc:
        classified = E04FailureClassifier.classify_exception(
            exc,
            source_stage=NODE_LOAD_CONTEXT,
            remaining_transient_retries=0,
        )
        ctx.last_failure = classified
        ctx.non_retryable_failure = f"{classified.code}: {classified.details}"
        return validate_e04_node_updates(state, NODE_LOAD_CONTEXT, ctx, deps)

    ctx.current_snapshot = verified_snap

    if not verified_snap.view.is_eligible:
        reasons = verified_snap.view.ineligible_reasons or ("SKU_INELIGIBLE",)
        classified = E04FailureClassifier.classify_p05_rejection(
            reasons,
            source_stage=NODE_LOAD_CONTEXT,
        ).model_copy(
            update={
                "triggers_advisory_proposal": True,
                "affects_entire_sku": True,
            }
        )
        ctx.last_failure = classified
        ctx.non_retryable_failure = f"SKU_INELIGIBLE: {', '.join(reasons)}"
        ctx.should_terminate = True
        ctx.blocked_incomplete = True
        ctx.termination_reason = ctx.non_retryable_failure
        return validate_e04_node_updates(state, NODE_LOAD_CONTEXT, ctx, deps)

    detector = deps.conflict_detector or EvidenceConflictDetector()
    scope = ConflictDetectionScope(
        tenant_id=state.tenant_id,
        session_id=state.session_id,
        plan_id=state.story_plan.plan_id,
        sku_id=state.active_sku_id,
        plan_revision=state.story_plan.plan_revision,
        session_epoch=state.session_epoch,
    )
    current_ctx = verified_snap.to_current_evidence_context(
        evaluation_time=eval_time,
        plan_revision=state.story_plan.plan_revision,
        session_epoch=state.session_epoch,
    )

    try:
        if deps.recovery_manager is not None:
            reval = deps.recovery_manager.revalidate_conflict_with_trusted_evidence(
                detector=detector,
                snapshot=verified_snap,
                scope=scope,
                current_context=current_ctx,
                completed_topic_ids=state.completed_topic_ids,
                attempted_turn_index=ctx.sequence_index,
            )
            if reval.canonical_delta.added_entries or reval.canonical_delta.unblocked_keys:
                ctx.blocked_topic_deltas.append(reval.canonical_delta)

        prepared = detector.prepare_evidence(
            verified_snap.conflict_input,
            evaluation_time=eval_time,
            catalog_entities=verified_snap.catalog_entities,
        )
        conflict_outcome = detector.detect_with_diagnostics(
            prepared,
            scope=scope,
            current_context=current_ctx,
        )
    except (EvidenceConflictDetectionError, ValueError) as exc:
        classified = E04FailureClassifier.classify_exception(
            exc,
            source_stage=NODE_LOAD_CONTEXT,
            remaining_transient_retries=0,
        )
        ctx.last_failure = classified
        ctx.non_retryable_failure = f"{classified.code}: {classified.details}"
        return validate_e04_node_updates(state, NODE_LOAD_CONTEXT, ctx, deps)

    conflict_failure = E04FailureClassifier.classify_t03_conflict_report(
        conflict_outcome.report,
        source_stage=NODE_LOAD_CONTEXT,
    )
    if conflict_failure is not None:
        if conflict_outcome.report.overall_status == ConflictStatus.UNCERTAIN_AMBIGUOUS:
            ctx.last_failure = conflict_failure
            ctx.non_retryable_failure = f"{conflict_failure.code}: {conflict_failure.details}"
            ctx.should_terminate = True
            ctx.blocked_incomplete = True
            ctx.termination_reason = conflict_failure.details
            return validate_e04_node_updates(state, NODE_LOAD_CONTEXT, ctx, deps)

        # CONFIRMED_CONFLICT: phân biệt cấp SKU vs cấp Topic cụ thể.
        findings = conflict_outcome.report.findings
        sku_wide = conflict_failure.affects_entire_sku or any(f.topic_id is None for f in findings)
        finding_refs = tuple(
            ConflictFindingReference(
                finding_id=f.finding_id,
                snapshot_versions=verified_snap.snapshot_versions,
                severity=f.severity,
            )
            for f in findings
        )
        if sku_wide:
            if deps.recovery_manager is not None:
                for tid in _sku_topic_ids(state):
                    if tid in state.completed_topic_ids:
                        continue
                    try:
                        mut = deps.recovery_manager.register_topic_block(
                            TopicBlockRequest(
                                block_key=BlockKey(
                                    tenant_id=state.tenant_id,
                                    session_id=state.session_id,
                                    plan_id=state.story_plan.plan_id,
                                    sku_id=state.active_sku_id,
                                    plan_revision=state.story_plan.plan_revision,
                                    topic_id=tid,
                                ),
                                reason=TopicBlockReason.CONTRADICTORY_EVIDENCE,
                                blocked_at_turn_index=ctx.sequence_index,
                                blocking_turn_ids=(ctx.turn_id,),
                                snapshot_versions=verified_snap.snapshot_versions,
                                conflict_findings=finding_refs,
                                details=conflict_failure.details,
                            ),
                            completed_topic_ids=state.completed_topic_ids,
                        )
                        if mut.applied and (mut.canonical_delta.added_entries or mut.canonical_delta.unblocked_keys):
                            ctx.blocked_topic_deltas.append(mut.canonical_delta)
                    except ValueError:
                        pass
            sku_failure = conflict_failure.model_copy(
                update={"triggers_advisory_proposal": True, "affects_entire_sku": True}
            )
            ctx.last_failure = sku_failure
            ctx.non_retryable_failure = f"{sku_failure.code}: {sku_failure.details}"
            ctx.should_terminate = True
            ctx.blocked_incomplete = True
            ctx.termination_reason = sku_failure.details
            return validate_e04_node_updates(state, NODE_LOAD_CONTEXT, ctx, deps)

        # Mâu thuẫn chỉ khu trú ở các topic cụ thể -> ghi block cho topic đó để plan_chunk né/chuyển.
        for f in findings:
            if f.topic_id is None or f.topic_id in state.completed_topic_ids:
                continue
            if deps.recovery_manager is not None:
                try:
                    mut = deps.recovery_manager.register_topic_block(
                        TopicBlockRequest(
                            block_key=BlockKey(
                                tenant_id=state.tenant_id,
                                session_id=state.session_id,
                                plan_id=state.story_plan.plan_id,
                                sku_id=state.active_sku_id,
                                plan_revision=state.story_plan.plan_revision,
                                topic_id=f.topic_id,
                            ),
                            reason=TopicBlockReason.CONTRADICTORY_EVIDENCE,
                            blocked_at_turn_index=ctx.sequence_index,
                            blocking_turn_ids=(ctx.turn_id,),
                            snapshot_versions=verified_snap.snapshot_versions,
                            conflict_findings=(
                                ConflictFindingReference(
                                    finding_id=f.finding_id,
                                    snapshot_versions=verified_snap.snapshot_versions,
                                    severity=f.severity,
                                ),
                            ),
                            details=f.explanation,
                        ),
                        completed_topic_ids=state.completed_topic_ids,
                    )
                    if mut.applied and (mut.canonical_delta.added_entries or mut.canonical_delta.unblocked_keys):
                        ctx.blocked_topic_deltas.append(mut.canonical_delta)
                except ValueError:
                    ctx.excluded_topic_ids.add(f.topic_id)
            else:
                ctx.excluded_topic_ids.add(f.topic_id)

    # Kiểm tra T04 prepare_policy_context ở cấp SKU/ngữ cảnh.
    guard = deps.prohibited_guard or ProhibitedTopicGuard()
    try:
        guard.prepare_policy_context(
            story_plan=state.story_plan,
            sku_evidence_inputs=(verified_snap.conflict_input,),
            evaluation_time=eval_time,
            catalog_entities=verified_snap.catalog_entities,
            session_epoch=state.session_epoch,
        )
    except (EvidenceConflictDetectionError, ValueError) as exc:
        classified = E04FailureClassifier.classify_exception(
            exc,
            source_stage=NODE_LOAD_CONTEXT,
            remaining_transient_retries=0,
        )
        ctx.last_failure = classified
        ctx.non_retryable_failure = f"{classified.code}: {classified.details}"
        return validate_e04_node_updates(state, NODE_LOAD_CONTEXT, ctx, deps)

    return validate_e04_node_updates(state, NODE_LOAD_CONTEXT, ctx, deps)
