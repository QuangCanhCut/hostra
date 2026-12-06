"""Pipeline kiểm chứng dùng chung cho các node đồ thị `B3/B4` và ranh giới pre-dispatch `B5` (`E04-T06`).

1. File này giải quyết vấn đề gì?
   Hợp nhất toàn bộ chuỗi kiểm định an toàn (`check_guardrails`, `Checkpoint 2: verify_p05`,
   `Checkpoint 3: pre_dispatch`) vào một cài đặt runtime duy nhất (`E04VerificationPipeline`) để
   ngăn chặn lệch logic giữa LangGraph và ranh giới phát sóng B5, đồng thời bịt mọi lỗ hổng TOCTOU.
2. Trách nhiệm chính của module là gì?
   - `run_guardrails(...)`: Xác thực ảnh chụp qua `verify_coherent_snapshot_trust(..., require_process_seal=True)`,
     kiểm tra quyền kế hoạch/SKU/scope/epoch/trạng thái nháp, chạy đồng bộ T03 `EvidenceConflictDetector`,
     T04 `ProhibitedTopicGuard` (bảo toàn phân biệt Case A/B/C), T04 `QualifierPreservationGuard`
     (`topic_independent_turn_authorized=False` cho luồng chủ động), `check_spoken_text_hygiene`,
     `validate_draft_evidence_attribution(..., strict_claim_ids=True)`, và khóa `candidate_content_hash`.
   - `run_checkpoint2_verify_p05(...)`: Tái thu nhận snapshot tin cậy từ `evidence_bridge`, kiểm tra
     đột biến ứng viên vs trôi snapshot, từ chối áp dụng ngoại lệ `PREAPPROVED_FALLBACK` cho ứng viên
     `PROACTIVE_STORY`, gọi `KnowledgeVerifierPort.verify_candidate()`, kiểm chứng chặt `T06-REQ-06`
     (`checked_*_version`, hash, `is_ready_for_tts()`, `gate_decision_id`), và dựng `VerificationProvenanceRecord`.
   - `run_checkpoint3_pre_dispatch(...)`: Tái thu nhận snapshot mới nhất trước lúc phát, kiểm tra chặt
     `topic_independent_turn_authorized` (mặc định `False`, cấm `RESUME_BRIDGE`), chặn stale trước phát
     cho `PROACTIVE_STORY` (`STALE_BEFORE_DISPATCH`), và ủy quyền có giới hạn cho `FallbackRefreshService`
     khi là `PREAPPROVED_FALLBACK` (`is_playback_completed=False`).
3. Module này liên kết với các thành phần nào?
   Nhập các DTO chia sẻ từ `p06.agent.e04.deps`, `E04FailureClassifier` từ `p06.agent.e04.failure_routing`,
   `P05TrustedEvidenceBridge` / `verify_coherent_snapshot_trust` (`p06.adapters.trusted_evidence_bridge`),
   các guardrails T03/T04/hygiene/attribution/fallback_refresh (`p06.guardrails`), và `p06.schemas`.
4. Input và output chính là gì?
   Input là `SpeechCandidate`, `StoryPlan`, `CoherentRuntimeEvidenceSnapshot` / `TrustedRuntimeEvidencePort`,
   `KnowledgeVerifierPort`, `FallbackRefreshService`;
   Output là `E04GuardrailCheckBundle`, `E04P05VerificationOutcome`, `E04PreDispatchOutcome`.
5. Có những constraints hoặc invariants quan trọng nào?
   - `GBI-T06-05`: Luôn gọi `verify_coherent_snapshot_trust(..., require_process_seal=True)` tại mọi đường
     kiểm chứng runtime; tuyệt đối không đặt `require_process_seal=False`.
   - Không bao giờ tự duyệt `StoryPlan`, tự đóng dấu `VERIFIED`, hoặc cho phép `PROACTIVE_STORY` /
     `RESUME_BRIDGE` hưởng ngoại lệ làm mới phiên bản của `PREAPPROVED_FALLBACK`.
   - Không nhập `p06.agent.e04.nodes._common` hoặc `p06.agent.e04.routing`.
"""

from __future__ import annotations

import copy
import hashlib
from collections.abc import Collection, Sequence
from datetime import datetime, timezone
from typing import Any, Optional

from p06.adapters.interfaces import CandidateVerificationResult, KnowledgeVerifierPort
from p06.adapters.trusted_evidence_bridge import (
    CoherentRuntimeEvidenceSnapshot,
    IncoherentEvidenceSnapshotError,
    TrustedRuntimeEvidencePort,
    verify_coherent_snapshot_trust,
)
from p06.agent.e04.deps import (
    E04GraphRuntimeDeps,
    E04GuardrailCheckBundle,
    E04P05VerificationOutcome,
    E04PreDispatchOutcome,
    E04TurnExecutionContext,
)
from p06.agent.e04.failure_routing import (
    E04ClassifiedFailure,
    E04FailureClassifier,
    E04FailurePriority,
)
from p06.guardrails.evidence_attribution import validate_draft_evidence_attribution
from p06.guardrails.evidence_conflict_detector import (
    ConflictDetectionScope,
    EvidenceConflictDetectionError,
    EvidenceConflictDetector,
    EvidenceScopeMismatchError,
)
from p06.guardrails.fallback_refresh import (
    BoundFallbackCandidate,
    FallbackRefreshService,
    FallbackSelectionOutcome,
    verify_fallback_baseline_seal,
)
from p06.guardrails.prohibited_topic_guard import (
    CurrentPolicyContext,
    ProhibitedTopicGuard,
    compute_candidate_content_hash,
)
from p06.guardrails.qualifier_preservation_guard import (
    CurrentQualifierContext,
    QualifierPreservationGuard,
)
from p06.guardrails.spoken_text_hygiene import check_spoken_text_hygiene
from p06.schemas.candidate import (
    CandidateOrigin,
    CandidateVerificationStatus,
    SpeechCandidate,
    TargetScopeMode,
)
from p06.schemas.resilience import (
    ConflictStatus,
    EvidenceConflictReport,
    QualifierCheckResult,
    SnapshotVersions,
    TopicBlockReason,
    VerificationProvenanceRecord,
)
from p06.schemas.state import AgentState
from p06.schemas.story import (
    StoryChunkRole,
    StoryPlan,
    StoryPlanApprovalStatus,
    StoryTopic,
)


def _ensure_utc_aware(dt: datetime) -> datetime:
    """Chuẩn hóa `datetime` về UTC có múi giờ tường minh."""
    if dt.tzinfo is None or dt.utcoffset() is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _reset_candidate_to_draft(candidate: SpeechCandidate) -> SpeechCandidate:
    """Đưa bản sao `SpeechCandidate` về trạng thái `DRAFT` sạch dấu vết kiểm định cũ."""
    if candidate.verification_status == CandidateVerificationStatus.DRAFT:
        return candidate
    payload = copy.deepcopy(candidate.model_dump())
    payload["verification_status"] = CandidateVerificationStatus.DRAFT
    payload["verified_by_gate_decision_id"] = None
    payload["verified_at"] = None
    payload["rejection_reasons"] = []
    return SpeechCandidate.model_validate(payload)


def _find_topic_in_plan(story_plan: StoryPlan, topic_id: str) -> Optional[StoryTopic]:
    """Tra cứu `StoryTopic` theo `topic_id` trong `StoryPlan`."""
    for arc in story_plan.arcs:
        for topic in arc.topics:
            if topic.topic_id == topic_id:
                return topic
    return None


def _text_bytes_sha256(text: str) -> str:
    """Tính SHA-256 theo từng byte UTF-8 của lời thoại."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _validate_node_updates(
    state: AgentState,
    ctx: E04TurnExecutionContext,
    node_name: str,
    **changes: Any,
) -> dict[str, Any]:
    """Ghi nhận lượt bước vào node và xác thực mọi cập nhật `AgentState` qua `validated_update()`."""
    ctx.record_node_visit(node_name)
    next_trace = [*state.node_trace, node_name]
    updates: dict[str, Any] = {"node_trace": next_trace, **changes}
    state.validated_update(**updates)
    return updates


def _record_confirmed_governance_facts(
    ctx: E04TurnExecutionContext,
    failure: Optional[E04ClassifiedFailure],
) -> None:
    """Bảo toàn sự thật quản trị đã xác nhận (T03/T04 Case A/B) vào `ctx.confirmed_governance_reasons`."""
    if failure is None or not failure.preserves_confirmed_governance_fact:
        return
    reasons = failure.confirmed_governance_reasons or failure.reason_codes
    for reason in reasons:
        if reason not in ctx.confirmed_governance_reasons:
            ctx.confirmed_governance_reasons.append(reason)


def _extract_ineligible_reason_codes(
    snapshot: CoherentRuntimeEvidenceSnapshot,
) -> tuple[str, ...]:
    """Chuẩn hóa mã lý do mất eligibility từ `SkuEvidenceView` sang mã chuẩn cho `E04FailureClassifier`."""
    codes: list[str] = []
    rights = snapshot.view.rights_status.strip().upper()
    if rights == "REVOKED":
        codes.append("RIGHTS_REVOKED")
    elif rights == "EXPIRED":
        codes.append("RIGHTS_EXPIRED")
    elif rights != "ACTIVE":
        codes.append("RIGHTS_INACTIVE")

    if snapshot.view.ocop_status.strip().upper() != "VERIFIED":
        codes.append("OCOP_UNVERIFIED")
    if not snapshot.view.food_safety_verified:
        codes.append("FOOD_SAFETY_UNVERIFIED")
    codes.append("SKU_INELIGIBLE")
    codes.extend(snapshot.view.ineligible_reasons)
    return tuple(dict.fromkeys(codes))


def _make_p1_failure(
    code: str,
    details: str,
    *,
    source_stage: str,
    reason_codes: Sequence[str] = (),
    affects_entire_sku: bool = False,
) -> E04ClassifiedFailure:
    """Khởi tạo nhanh `E04ClassifiedFailure` mức 1 (`P1_SECURITY_PLAN_RIGHTS`)."""
    codes = tuple(dict.fromkeys(r for r in reason_codes if r.strip())) or (code,)
    return E04ClassifiedFailure(
        priority=E04FailurePriority.P1_SECURITY_PLAN_RIGHTS,
        code=code,
        reason_codes=codes,
        source_stage=source_stage,
        details=details,
        is_infra_fault=False,
        affects_entire_sku=affects_entire_sku,
    )


def _validate_topic_independent_authorization(
    candidate: SpeechCandidate,
    *,
    topic_independent_turn_authorized: bool,
    previous_provenance: Optional[VerificationProvenanceRecord],
    require_provenance: bool,
    source_stage: str,
) -> Optional[E04ClassifiedFailure]:
    """Kiểm định chặt điều kiện cho phép `topic_independent_turn_authorized=True` (`GA-T06-05`)."""
    if not topic_independent_turn_authorized:
        return None
    cov = candidate.proposed_coverage
    if candidate.origin != CandidateOrigin.PREAPPROVED_FALLBACK:
        return _make_p1_failure(
            "TOPIC_INDEPENDENT_TURN_UNAUTHORIZED",
            f"Cấm topic_independent_turn_authorized=True cho origin='{candidate.origin.value}'.",
            source_stage=source_stage,
        )
    if bool(cov.covered_topic_ids) or cov.is_authoritative is not False:
        return _make_p1_failure(
            "TOPIC_INDEPENDENT_TURN_UNAUTHORIZED",
            "topic_independent_turn_authorized=True yêu cầu covered_topic_ids rỗng và is_authoritative=False.",
            source_stage=source_stage,
        )
    if require_provenance:
        if (
            previous_provenance is None
            or previous_provenance.p05_gate_decision_id is None
            or previous_provenance.candidate_id != candidate.candidate_id
            or previous_provenance.candidate_content_hash != compute_candidate_content_hash(candidate)
        ):
            return _make_p1_failure(
                "TOPIC_INDEPENDENT_TURN_UNAUTHORIZED",
                "topic_independent_turn_authorized=True ở Checkpoint 3 yêu cầu VerificationProvenanceRecord hợp lệ.",
                source_stage=source_stage,
            )
    return None


class E04VerificationPipeline:
    """Pipeline kiểm chứng an toàn hợp nhất cho B3/B4 nodes và ranh giới pre-dispatch B5 (`§16`)."""

    def __init__(
        self,
        *,
        conflict_detector: Optional[EvidenceConflictDetector] = None,
        prohibited_guard: Optional[ProhibitedTopicGuard] = None,
        qualifier_guard: Optional[QualifierPreservationGuard] = None,
    ) -> None:
        self._conflict_detector: EvidenceConflictDetector = (
            conflict_detector if conflict_detector is not None else EvidenceConflictDetector()
        )
        self._prohibited_guard: ProhibitedTopicGuard = (
            prohibited_guard if prohibited_guard is not None else ProhibitedTopicGuard()
        )
        self._qualifier_guard: QualifierPreservationGuard = (
            qualifier_guard if qualifier_guard is not None else QualifierPreservationGuard()
        )

    @classmethod
    def from_deps(cls, deps: E04GraphRuntimeDeps) -> E04VerificationPipeline:
        """Khởi tạo `E04VerificationPipeline` từ `E04GraphRuntimeDeps` hiện hành."""
        return cls(
            conflict_detector=deps.conflict_detector,
            prohibited_guard=deps.prohibited_guard,
            qualifier_guard=deps.qualifier_guard,
        )

    def _validate_candidate_and_plan_authority(
        self,
        *,
        candidate: SpeechCandidate,
        story_plan: StoryPlan,
        active_sku_id: str,
        snapshot: CoherentRuntimeEvidenceSnapshot,
        session_epoch: Optional[int],
        state: Optional[AgentState],
        topic: Optional[StoryTopic],
        require_draft_status: bool,
        source_stage: str,
    ) -> Optional[E04ClassifiedFailure]:
        """Xác thực thẩm quyền `StoryPlan`, ghim SKU, đồng bộ tenant/session/epoch/scope và trạng thái nháp."""
        if story_plan.approval_status != StoryPlanApprovalStatus.APPROVED:
            return _make_p1_failure(
                "PLAN_NOT_APPROVED",
                f"StoryPlan '{story_plan.plan_id}' không ở trạng thái APPROVED ({story_plan.approval_status.value}).",
                source_stage=source_stage,
            )
        if story_plan.approved_by is None or story_plan.approved_at is None:
            return _make_p1_failure(
                "PLAN_MISSING_APPROVAL_PROVENANCE",
                "StoryPlan APPROVED thiếu approved_by hoặc approved_at.",
                source_stage=source_stage,
            )

        clean_sku = active_sku_id.strip() if isinstance(active_sku_id, str) else ""
        if not clean_sku or clean_sku not in story_plan.pinned_sku_ids:
            return _make_p1_failure(
                "ACTIVE_SKU_NOT_PINNED",
                f"active_sku_id='{active_sku_id}' không nằm trong StoryPlan.pinned_sku_ids.",
                source_stage=source_stage,
                affects_entire_sku=True,
            )
        if snapshot.sku_id != clean_sku:
            return _make_p1_failure(
                "SNAPSHOT_SKU_MISMATCH",
                f"Snapshot sku_id='{snapshot.sku_id}' không khớp active_sku_id='{clean_sku}'.",
                source_stage=source_stage,
            )

        if (
            candidate.tenant_id != story_plan.tenant_id
            or snapshot.tenant_id != story_plan.tenant_id
            or candidate.session_id != story_plan.session_id
        ):
            return _make_p1_failure(
                "TENANT_OR_SESSION_MISMATCH",
                "Lệch tenant_id hoặc session_id giữa candidate, story_plan và snapshot.",
                source_stage=source_stage,
            )

        effective_epoch = state.session_epoch if state is not None else session_epoch
        if effective_epoch is not None and candidate.session_epoch != effective_epoch:
            return _make_p1_failure(
                "SESSION_EPOCH_MISMATCH",
                f"candidate.session_epoch={candidate.session_epoch} không khớp session_epoch={effective_epoch}.",
                source_stage=source_stage,
            )

        if state is not None:
            if (
                state.tenant_id != story_plan.tenant_id
                or state.session_id != story_plan.session_id
                or state.active_sku_id != clean_sku
                or state.story_plan.plan_id != story_plan.plan_id
                or state.story_plan.plan_revision != story_plan.plan_revision
            ):
                return _make_p1_failure(
                    "STATE_PLAN_SCOPE_MISMATCH",
                    "AgentState lệch scope hoặc plan_revision với tham số kiểm chứng.",
                    source_stage=source_stage,
                )

        if topic is not None and topic.sku_id is not None and topic.sku_id != clean_sku:
            return _make_p1_failure(
                "TOPIC_SKU_MISMATCH",
                f"StoryTopic '{topic.topic_id}' gắn SKU '{topic.sku_id}' không khớp active_sku_id='{clean_sku}'.",
                source_stage=source_stage,
            )

        if require_draft_status and candidate.verification_status != CandidateVerificationStatus.DRAFT:
            return _make_p1_failure(
                "DRAFT_STATUS_VIOLATION",
                f"check_guardrails chỉ chấp nhận candidate ở trạng thái DRAFT, nhận được '{candidate.verification_status.value}'.",
                source_stage=source_stage,
            )

        if candidate.scope_mode != TargetScopeMode.SINGLE_SKU or candidate.sku_refs != [clean_sku]:
            return _make_p1_failure(
                "CANDIDATE_SCOPE_OR_SKU_MISMATCH",
                f"Candidate có scope_mode='{candidate.scope_mode.value}', sku_refs={candidate.sku_refs} không khớp SINGLE_SKU '{clean_sku}'.",
                source_stage=source_stage,
            )
        if len(candidate.sku_bindings) != 1 or candidate.sku_bindings[0].sku_id != clean_sku:
            return _make_p1_failure(
                "CANDIDATE_BINDING_MISMATCH",
                f"Candidate thiếu SkuVersionBinding khớp '{clean_sku}'.",
                source_stage=source_stage,
            )

        return None

    def run_guardrails(
        self,
        *,
        candidate: SpeechCandidate,
        story_plan: StoryPlan,
        snapshot: CoherentRuntimeEvidenceSnapshot,
        active_sku_id: Optional[str] = None,
        session_epoch: Optional[int] = None,
        topic: Optional[StoryTopic] = None,
        draft_role: Optional[StoryChunkRole] = None,
        covered_claim_ids: Sequence[str] = (),
        evaluation_time: Optional[datetime] = None,
        original_candidate: Optional[SpeechCandidate] = None,
        state: Optional[AgentState] = None,
        require_draft_status: bool = True,
        topic_independent_turn_authorized: bool = False,
    ) -> E04GuardrailCheckBundle:
        """Chạy trọn bộ kiểm định nội dung T03 + T04 (PTG + QPG) + hygiene + attribution (`check_guardrails`)."""
        eval_ts = _ensure_utc_aware(
            evaluation_time if evaluation_time is not None else snapshot.acquired_at
        )
        cand_hash = compute_candidate_content_hash(candidate)
        eff_sku = (
            active_sku_id
            if active_sku_id is not None
            else (state.active_sku_id if state is not None else snapshot.sku_id)
        )
        eff_epoch = (
            session_epoch
            if session_epoch is not None
            else (state.session_epoch if state is not None else candidate.session_epoch)
        )

        # 1. Bắt buộc kiểm tra chữ ký HMAC nội bộ tiến trình & tính toàn vẹn snapshot (`GBI-T06-05`).
        try:
            trusted_snap = verify_coherent_snapshot_trust(snapshot, require_process_seal=True)
        except IncoherentEvidenceSnapshotError as exc:
            classified = E04FailureClassifier.classify_exception(exc, source_stage="check_guardrails")
            return E04GuardrailCheckBundle(
                passed=False,
                candidate_id=candidate.candidate_id,
                candidate_content_hash=cand_hash,
                snapshot_versions=snapshot.snapshot_versions,
                evidence_fingerprint=snapshot.evidence_fingerprint,
                evaluation_time=eval_ts,
                guardrail_decision_ids=(),
                failure=classified,
                reason_codes=classified.reason_codes,
            )

        # 2. Kiểm tra ủy quyền topic-independent (mặc định False cho luồng chủ động).
        auth_err = _validate_topic_independent_authorization(
            candidate,
            topic_independent_turn_authorized=topic_independent_turn_authorized,
            previous_provenance=None,
            require_provenance=False,
            source_stage="check_guardrails",
        )
        if auth_err is not None:
            return E04GuardrailCheckBundle(
                passed=False,
                candidate_id=candidate.candidate_id,
                candidate_content_hash=cand_hash,
                snapshot_versions=trusted_snap.snapshot_versions,
                evidence_fingerprint=trusted_snap.evidence_fingerprint,
                evaluation_time=eval_ts,
                guardrail_decision_ids=(),
                failure=auth_err,
                reason_codes=auth_err.reason_codes,
            )

        eff_topic = topic
        if eff_topic is None and candidate.proposed_coverage.covered_topic_ids:
            eff_topic = _find_topic_in_plan(
                story_plan,
                candidate.proposed_coverage.covered_topic_ids[0],
            )

        # 3. Kiểm tra thẩm quyền StoryPlan, ghim SKU, scope, tenant/session/epoch và trạng thái DRAFT.
        authority_err = self._validate_candidate_and_plan_authority(
            candidate=candidate,
            story_plan=story_plan,
            active_sku_id=eff_sku,
            snapshot=trusted_snap,
            session_epoch=eff_epoch,
            state=state,
            topic=eff_topic,
            require_draft_status=require_draft_status,
            source_stage="check_guardrails",
        )
        if authority_err is not None:
            return E04GuardrailCheckBundle(
                passed=False,
                candidate_id=candidate.candidate_id,
                candidate_content_hash=cand_hash,
                snapshot_versions=trusted_snap.snapshot_versions,
                evidence_fingerprint=trusted_snap.evidence_fingerprint,
                evaluation_time=eval_ts,
                guardrail_decision_ids=(),
                failure=authority_err,
                reason_codes=authority_err.reason_codes,
            )

        # Dùng bản sao DRAFT sạch nếu checkpoint 3 tái kiểm định ứng viên đã VERIFIED.
        eval_candidate = candidate if require_draft_status else _reset_candidate_to_draft(candidate)

        decision_ids: list[str] = []
        failures: list[E04ClassifiedFailure] = []
        conflict_report: Optional[EvidenceConflictReport] = None
        qualifier_result: Optional[QualifierCheckResult] = None

        # 4. T03 EvidenceConflictDetector.
        try:
            prepared_ev = self._conflict_detector.prepare_evidence(
                trusted_snap.conflict_input,
                evaluation_time=eval_ts,
                catalog_entities=trusted_snap.catalog_entities,
            )
            scope = ConflictDetectionScope(
                tenant_id=story_plan.tenant_id,
                session_id=story_plan.session_id,
                plan_id=story_plan.plan_id,
                sku_id=trusted_snap.sku_id,
                plan_revision=story_plan.plan_revision,
                session_epoch=eff_epoch,
                topic_id=eff_topic.topic_id if eff_topic is not None else None,
            )
            cur_ev_ctx = trusted_snap.to_current_evidence_context(
                evaluation_time=eval_ts,
                plan_revision=story_plan.plan_revision,
                session_epoch=eff_epoch,
            )
            t03_outcome = self._conflict_detector.detect_with_diagnostics(
                prepared_ev,
                scope=scope,
                current_context=cur_ev_ctx,
                topic=eff_topic,
                candidate=eval_candidate,
            )
            conflict_report = t03_outcome.report
            decision_ids.append(f"t03:{conflict_report.report_id}")
            t03_failure = E04FailureClassifier.classify_t03_conflict_report(
                conflict_report,
                source_stage="check_guardrails",
            )
            if t03_failure is not None:
                failures.append(t03_failure)
            if not t03_outcome.diagnostics.all_referenced_skus_checked:
                failures.append(
                    _make_p1_failure(
                        "T03_INCOMPLETE_SKU_COVERAGE",
                        "EvidenceConflictDetector chưa kiểm tra đủ toàn bộ SKU tham chiếu.",
                        source_stage="check_guardrails",
                    )
                )
        except (EvidenceConflictDetectionError, PermissionError) as exc:
            partial_out = getattr(exc, "partial_outcome", None)
            if partial_out is not None and getattr(partial_out, "report", None) is not None:
                conflict_report = partial_out.report
                decision_ids.append(f"t03:{conflict_report.report_id}")
                partial_fail = E04FailureClassifier.classify_t03_conflict_report(
                    conflict_report,
                    source_stage="check_guardrails",
                )
                if partial_fail is not None:
                    failures.append(partial_fail)
            failures.append(
                E04FailureClassifier.classify_exception(exc, source_stage="check_guardrails")
            )

        # 5. T04 ProhibitedTopicGuard (Topic Layer nếu có topic -> Case A vs Candidate Layer -> Case B/C).
        try:
            policy_ctx = self._prohibited_guard.prepare_policy_context(
                story_plan=story_plan,
                sku_evidence_inputs=[trusted_snap.conflict_input],
                evaluation_time=eval_ts,
                catalog_entities=trusted_snap.catalog_entities,
                session_epoch=eff_epoch,
            )
            cur_policy_ctx = CurrentPolicyContext.from_sources(
                story_plan=story_plan,
                sku_evidence_inputs=[trusted_snap.conflict_input],
                evaluation_time=eval_ts,
                catalog_entities=trusted_snap.catalog_entities,
                session_epoch=eff_epoch,
            )
            if eff_topic is not None:
                topic_ptg_res = self._prohibited_guard.check_topic(
                    eff_topic,
                    policy_context=policy_ctx,
                    current_context=cur_policy_ctx,
                )
                decision_ids.append(topic_ptg_res.decision_id)
                topic_ptg_fail = E04FailureClassifier.classify_prohibited_result(
                    topic_ptg_res,
                    source_stage="check_guardrails",
                )
                if topic_ptg_fail is not None:
                    failures.append(topic_ptg_fail)

            cand_ptg_res = self._prohibited_guard.check_candidate(
                eval_candidate,
                policy_context=policy_ctx,
                current_context=cur_policy_ctx,
                topic=eff_topic,
            )
            decision_ids.append(cand_ptg_res.decision_id)
            cand_ptg_fail = E04FailureClassifier.classify_prohibited_result(
                cand_ptg_res,
                source_stage="check_guardrails",
            )
            if cand_ptg_fail is not None:
                failures.append(cand_ptg_fail)
        except (EvidenceConflictDetectionError, PermissionError, ValueError) as exc:
            failures.append(
                E04FailureClassifier.classify_exception(exc, source_stage="check_guardrails")
            )

        # 6. T04 QualifierPreservationGuard (luôn đặt topic_independent_turn_authorized=False cho proactive).
        try:
            prep_req = self._qualifier_guard.prepare_requirements(
                story_plan=story_plan,
                sku_evidence_inputs=[trusted_snap.conflict_input],
                evaluation_time=eval_ts,
                catalog_entities=trusted_snap.catalog_entities,
                session_epoch=eff_epoch,
            )
            cur_qpg_ctx = CurrentQualifierContext.from_sources(
                story_plan=story_plan,
                sku_evidence_inputs=[trusted_snap.conflict_input],
                evaluation_time=eval_ts,
                catalog_entities=trusted_snap.catalog_entities,
                session_epoch=eff_epoch,
                topic_independent_turn_authorized=topic_independent_turn_authorized,
            )
            if hasattr(self._qualifier_guard, "check_candidate_with_diagnostics"):
                qpg_outcome = self._qualifier_guard.check_candidate_with_diagnostics(
                    eval_candidate,
                    prepared=prep_req,
                    current_context=cur_qpg_ctx,
                    topic=eff_topic,
                    original_candidate=original_candidate,
                )
                qualifier_result = qpg_outcome.result
                decision_ids.append(qpg_outcome.diagnostics.decision_id)
            else:
                qualifier_result = self._qualifier_guard.check_candidate(
                    eval_candidate,
                    prepared=prep_req,
                    current_context=cur_qpg_ctx,
                    topic=eff_topic,
                    original_candidate=original_candidate,
                )
                decision_ids.append(
                    f"qpg:{cand_hash[:12]}:{qualifier_result.status.value.lower()}"
                )

            qpg_fail = E04FailureClassifier.classify_qualifier_result(
                qualifier_result,
                source_stage="check_guardrails",
            )
            if qpg_fail is not None:
                failures.append(qpg_fail)
        except (EvidenceConflictDetectionError, PermissionError, ValueError) as exc:
            failures.append(
                E04FailureClassifier.classify_exception(exc, source_stage="check_guardrails")
            )

        # 7. Spoken text hygiene (R01).
        hygiene_res = check_spoken_text_hygiene(eval_candidate.text)
        decision_ids.append(
            f"hygiene:{cand_hash[:12]}:{'pass' if hygiene_res.passed else 'fail'}"
        )
        if not hygiene_res.passed:
            failures.append(
                E04ClassifiedFailure(
                    priority=E04FailurePriority.P7_RETRYABLE_CONTENT_OR_VERIFICATION,
                    code="SPOKEN_TEXT_HYGIENE_FAILED",
                    reason_codes=tuple(hygiene_res.violations) or ("INTERNAL_METADATA_LEAK",),
                    source_stage="check_guardrails",
                    details="; ".join(hygiene_res.violations),
                    is_infra_fault=False,
                    is_retryable_rewrite=True,
                )
            )

        # 8. Evidence attribution (R02 với strict_claim_ids=True).
        binding = eval_candidate.sku_bindings[0]
        eff_role = (
            draft_role
            if draft_role is not None
            else (
                state.draft_chunk.role
                if state is not None and state.draft_chunk is not None
                else StoryChunkRole.PRODUCT_STORY
            )
        )
        attr_topic = eff_topic
        if attr_topic is None:
            attr_topic = StoryTopic(
                topic_id="guardrail-attribution-topic",
                title="Guardrail Attribution Check",
                sku_id=trusted_snap.sku_id,
                is_mandatory=False,
                fact_refs=list(binding.cited_evidence_ids),
                allowed_claim_ids=list(covered_claim_ids),
            )
        attr_res = validate_draft_evidence_attribution(
            text=eval_candidate.text,
            role=eff_role,
            cited_evidence_ids=binding.cited_evidence_ids,
            covered_claim_ids=tuple(covered_claim_ids),
            evidence=trusted_snap.view,
            topic=attr_topic,
            stated_price_vnd=binding.stated_price_vnd,
            mentions_ocop=binding.mentions_ocop,
            allow_non_factual_without_citation=(eff_topic is not None),
            strict_claim_ids=True,
        )
        decision_ids.append(
            f"attribution:{cand_hash[:12]}:{'pass' if attr_res.passed else 'fail'}"
        )
        if not attr_res.passed:
            failures.append(
                E04ClassifiedFailure(
                    priority=E04FailurePriority.P7_RETRYABLE_CONTENT_OR_VERIFICATION,
                    code="EVIDENCE_ATTRIBUTION_FAILED",
                    reason_codes=tuple(attr_res.failure_reasons) or ("EVIDENCE_ATTRIBUTION_FAILED",),
                    source_stage="check_guardrails",
                    details="; ".join(attr_res.failure_reasons),
                    is_infra_fault=False,
                    is_retryable_rewrite=True,
                )
            )

        unique_decision_ids = tuple(dict.fromkeys(decision_ids))
        if not failures:
            return E04GuardrailCheckBundle(
                passed=True,
                candidate_id=eval_candidate.candidate_id,
                candidate_content_hash=cand_hash,
                snapshot_versions=trusted_snap.snapshot_versions,
                evidence_fingerprint=trusted_snap.evidence_fingerprint,
                evaluation_time=eval_ts,
                guardrail_decision_ids=unique_decision_ids,
                conflict_report=conflict_report,
                qualifier_result=qualifier_result,
                failure=None,
                reason_codes=(),
            )

        winning_failure = E04FailureClassifier.select_highest_priority_preserving_facts(failures)
        all_reasons = tuple(
            dict.fromkeys(r for fail in failures for r in fail.reason_codes)
        ) or winning_failure.reason_codes
        return E04GuardrailCheckBundle(
            passed=False,
            candidate_id=eval_candidate.candidate_id,
            candidate_content_hash=cand_hash,
            snapshot_versions=trusted_snap.snapshot_versions,
            evidence_fingerprint=trusted_snap.evidence_fingerprint,
            evaluation_time=eval_ts,
            guardrail_decision_ids=unique_decision_ids,
            conflict_report=conflict_report,
            qualifier_result=qualifier_result,
            failure=winning_failure,
            reason_codes=all_reasons,
        )

    def _validate_p05_result_fail_closed(
        self,
        *,
        p05_res: CandidateVerificationResult,
        expected_hash: str,
        expected_text: str,
        active_sku_id: str,
        fresh_versions: SnapshotVersions,
        source_stage: str,
    ) -> tuple[Optional[E04ClassifiedFailure], Optional[SnapshotVersions], bool]:
        """Kiểm định chặt kết quả trả về từ `KnowledgeVerifierPort.verify_candidate()` (`T06-REQ-06`)."""
        sku_dec = p05_res.per_sku_decisions.get(active_sku_id)
        checked_versions: Optional[SnapshotVersions] = None
        if sku_dec is not None:
            ck = sku_dec.get("checked_knowledge_version")
            co = sku_dec.get("checked_ocop_version")
            cr = sku_dec.get("checked_rights_version")
            if (
                isinstance(ck, int)
                and not isinstance(ck, bool)
                and ck >= 1
                and isinstance(co, int)
                and not isinstance(co, bool)
                and co >= 1
                and isinstance(cr, int)
                and not isinstance(cr, bool)
                and cr >= 1
            ):
                checked_versions = SnapshotVersions(
                    knowledge_version=ck,
                    ocop_version=co,
                    rights_version=cr,
                )

        if p05_res.status != CandidateVerificationStatus.VERIFIED:
            failure = E04FailureClassifier.classify_p05_rejection(
                p05_res.reasons,
                source_stage=source_stage,
            )
            drifted = any(
                r.upper().startswith(("STALE_", "VERSION_MISMATCH"))
                for r in failure.reason_codes
            )
            return failure, checked_versions, drifted

        if not p05_res.candidate.is_ready_for_tts() or p05_res.gate_decision_id is None:
            return (
                _make_p1_failure(
                    "P05_INVALID_VERIFIED_CONTRACT",
                    "P05 trả VERIFIED nhưng thiếu gate_decision_id hoặc chưa sẵn sàng TTS.",
                    source_stage=source_stage,
                ),
                checked_versions,
                False,
            )

        if p05_res.candidate.verified_by_gate_decision_id != p05_res.gate_decision_id:
            return (
                _make_p1_failure(
                    "P05_GATE_DECISION_ID_MISMATCH",
                    "candidate.verified_by_gate_decision_id không khớp p05_res.gate_decision_id.",
                    source_stage=source_stage,
                ),
                checked_versions,
                False,
            )

        if (
            p05_res.candidate.text != expected_text
            or compute_candidate_content_hash(p05_res.candidate) != expected_hash
        ):
            return (
                _make_p1_failure(
                    "P05_CANDIDATE_CONTENT_MUTATED",
                    "P05 verifier đã làm thay đổi nội dung hoặc hash của SpeechCandidate.",
                    source_stage=source_stage,
                ),
                checked_versions,
                False,
            )

        if checked_versions is None:
            return (
                _make_p1_failure(
                    "P05_MISSING_CHECKED_SKU_VERSIONS",
                    f"P05 per_sku_decisions thiếu checked_*_version hợp lệ cho '{active_sku_id}'.",
                    source_stage=source_stage,
                ),
                None,
                False,
            )

        if checked_versions != fresh_versions:
            return (
                E04ClassifiedFailure(
                    priority=E04FailurePriority.P4_CONFLICT_OR_PROHIBITED_POLICY,
                    code="P05_CHECKED_VERSIONS_DRIFTED",
                    reason_codes=("STALE_SNAPSHOT_VERSION", "P05_CHECKED_VERSIONS_DRIFTED"),
                    source_stage=source_stage,
                    details=(
                        f"checked_versions {checked_versions.model_dump()} lệch fresh_snapshot "
                        f"{fresh_versions.model_dump()}."
                    ),
                    is_infra_fault=False,
                    is_retryable_rewrite=False,
                    affects_entire_sku=True,
                ),
                checked_versions,
                True,
            )

        return None, checked_versions, False

    def run_checkpoint2_verify_p05(
        self,
        *,
        candidate: SpeechCandidate,
        story_plan: StoryPlan,
        active_sku_id: str,
        evidence_bridge: TrustedRuntimeEvidencePort,
        knowledge_verifier: KnowledgeVerifierPort,
        guardrail_bundle: E04GuardrailCheckBundle,
        expected_snapshot: Optional[CoherentRuntimeEvidenceSnapshot] = None,
        session_epoch: Optional[int] = None,
        topic: Optional[StoryTopic] = None,
        draft_role: Optional[StoryChunkRole] = None,
        covered_claim_ids: Sequence[str] = (),
        evaluation_time: Optional[datetime] = None,
        catalog_sku_ids: Sequence[str] = (),
        original_candidate: Optional[SpeechCandidate] = None,
        state: Optional[AgentState] = None,
        require_draft_status: bool = True,
    ) -> E04P05VerificationOutcome:
        """Thực thi Checkpoint 2 (`verify_p05`): tái kiểm snapshot, chặn đột biến/trôi và xác thực P05 (`T06-REQ-06`)."""
        eval_ts = _ensure_utc_aware(
            evaluation_time if evaluation_time is not None else guardrail_bundle.evaluation_time
        )
        cand_hash = compute_candidate_content_hash(candidate)
        eff_epoch = (
            session_epoch
            if session_epoch is not None
            else (state.session_epoch if state is not None else candidate.session_epoch)
        )

        # 1. Xác thực candidate không bị biến đổi sau `check_guardrails`.
        if (
            cand_hash != guardrail_bundle.candidate_content_hash
            or candidate.candidate_id != guardrail_bundle.candidate_id
        ):
            fail = _make_p1_failure(
                "CANDIDATE_MUTATED_AFTER_GUARDRAILS",
                "SpeechCandidate đã bị thay đổi nội dung/binding sau bước check_guardrails.",
                source_stage="verify_p05",
            )
            return E04P05VerificationOutcome(
                passed=False,
                verified_candidate=None,
                candidate_content_hash=cand_hash,
                snapshot_versions=guardrail_bundle.snapshot_versions,
                evidence_fingerprint=guardrail_bundle.evidence_fingerprint,
                failure=fail,
                reason_codes=fail.reason_codes,
                drifted_snapshot=False,
            )

        if not guardrail_bundle.passed:
            fail = guardrail_bundle.failure or _make_p1_failure(
                "GUARDRAIL_BUNDLE_NOT_PASSED",
                "Không thể vào Checkpoint 2 khi E04GuardrailCheckBundle chưa PASS.",
                source_stage="verify_p05",
                reason_codes=guardrail_bundle.reason_codes,
            )
            return E04P05VerificationOutcome(
                passed=False,
                verified_candidate=None,
                candidate_content_hash=cand_hash,
                snapshot_versions=guardrail_bundle.snapshot_versions,
                evidence_fingerprint=guardrail_bundle.evidence_fingerprint,
                failure=fail,
                reason_codes=fail.reason_codes,
                drifted_snapshot=False,
            )

        # 2. Tái thu nhận snapshot mới nhất từ `evidence_bridge` + xác thực HMAC tiến trình (`GBI-T06-05`).
        eff_catalog_skus = tuple(catalog_sku_ids) or (
            tuple(ent.sku_id for ent in expected_snapshot.catalog_entities)
            if expected_snapshot is not None
            else ()
        )
        try:
            raw_fresh = evidence_bridge.acquire_coherent_sku_snapshot(
                story_plan.tenant_id,
                active_sku_id,
                at_time=eval_ts,
                catalog_sku_ids=eff_catalog_skus,
            )
            fresh_snap = verify_coherent_snapshot_trust(raw_fresh, require_process_seal=True)
        except (IncoherentEvidenceSnapshotError, PermissionError, KeyError, ValueError) as exc:
            fail = E04FailureClassifier.classify_exception(exc, source_stage="verify_p05")
            return E04P05VerificationOutcome(
                passed=False,
                verified_candidate=None,
                candidate_content_hash=cand_hash,
                snapshot_versions=guardrail_bundle.snapshot_versions,
                evidence_fingerprint=guardrail_bundle.evidence_fingerprint,
                failure=fail,
                reason_codes=fail.reason_codes,
                drifted_snapshot=isinstance(exc, IncoherentEvidenceSnapshotError),
            )

        # 3. Kiểm tra trôi phiên bản / fingerprint so với `guardrail_bundle` và `expected_snapshot`.
        versions_drifted = fresh_snap.snapshot_versions != guardrail_bundle.snapshot_versions or (
            expected_snapshot is not None
            and fresh_snap.snapshot_versions != expected_snapshot.snapshot_versions
        )
        fp_drifted = fresh_snap.evidence_fingerprint != guardrail_bundle.evidence_fingerprint or (
            expected_snapshot is not None
            and fresh_snap.evidence_fingerprint != expected_snapshot.evidence_fingerprint
        )
        snapshot_drifted = versions_drifted or fp_drifted

        # Nếu eligibility vừa mất (revoked rights / ATTP / OCOP) -> Level 1 ưu tiên cao nhất.
        if not fresh_snap.view.is_eligible:
            fail = E04FailureClassifier.classify_p05_rejection(
                _extract_ineligible_reason_codes(fresh_snap),
                source_stage="verify_p05",
            )
            return E04P05VerificationOutcome(
                passed=False,
                verified_candidate=None,
                candidate_content_hash=cand_hash,
                snapshot_versions=fresh_snap.snapshot_versions,
                evidence_fingerprint=fresh_snap.evidence_fingerprint,
                failure=fail,
                reason_codes=fail.reason_codes,
                drifted_snapshot=snapshot_drifted,
            )

        effective_bundle = guardrail_bundle
        if snapshot_drifted:
            binding = next((b for b in candidate.sku_bindings if b.sku_id == active_sku_id), None)
            cand_sv = (
                SnapshotVersions(
                    knowledge_version=binding.knowledge_version,
                    ocop_version=binding.ocop_version,
                    rights_version=binding.rights_version,
                )
                if binding is not None
                else None
            )
            # Tuyệt đối không áp dụng ngoại lệ refresh của PREAPPROVED_FALLBACK cho PROACTIVE_STORY / RESUME_BRIDGE.
            if cand_sv != fresh_snap.snapshot_versions:
                fail = E04ClassifiedFailure(
                    priority=E04FailurePriority.P4_CONFLICT_OR_PROHIBITED_POLICY,
                    code="TOCTOU_SNAPSHOT_VERSION_DRIFT",
                    reason_codes=("STALE_SNAPSHOT_VERSION", "TOCTOU_SNAPSHOT_VERSION_DRIFT"),
                    source_stage="verify_p05",
                    details=(
                        "Snapshot tri thức đã trôi phiên bản giữa check_guardrails và verify_p05; "
                        "chặn fail-closed (không áp dụng ngoại lệ refresh cho ứng viên không phải fallback)."
                    ),
                    is_infra_fault=False,
                    is_retryable_rewrite=False,
                    affects_entire_sku=True,
                )
                return E04P05VerificationOutcome(
                    passed=False,
                    verified_candidate=None,
                    candidate_content_hash=cand_hash,
                    snapshot_versions=fresh_snap.snapshot_versions,
                    evidence_fingerprint=fresh_snap.evidence_fingerprint,
                    failure=fail,
                    reason_codes=fail.reason_codes,
                    drifted_snapshot=True,
                )

            # Nếu version binding vẫn khớp nhưng fingerprint trôi: chạy lại toàn bộ guardrails trên `fresh_snap`.
            effective_bundle = self.run_guardrails(
                candidate=candidate,
                story_plan=story_plan,
                snapshot=fresh_snap,
                active_sku_id=active_sku_id,
                session_epoch=eff_epoch,
                topic=topic,
                draft_role=draft_role,
                covered_claim_ids=covered_claim_ids,
                evaluation_time=eval_ts,
                original_candidate=original_candidate,
                state=state,
                require_draft_status=require_draft_status,
                topic_independent_turn_authorized=False,
            )
            if not effective_bundle.passed:
                fail = effective_bundle.failure or _make_p1_failure(
                    "RECHECK_GUARDRAILS_FAILED_AFTER_DRIFT",
                    "Tái kiểm guardrails trên snapshot mới nhất thất bại.",
                    source_stage="verify_p05",
                    reason_codes=effective_bundle.reason_codes,
                )
                return E04P05VerificationOutcome(
                    passed=False,
                    verified_candidate=None,
                    candidate_content_hash=cand_hash,
                    snapshot_versions=fresh_snap.snapshot_versions,
                    evidence_fingerprint=fresh_snap.evidence_fingerprint,
                    failure=fail,
                    reason_codes=fail.reason_codes,
                    drifted_snapshot=True,
                )

        # 4. Gọi `KnowledgeVerifierPort.verify_candidate()` và kiểm chứng fail-closed `T06-REQ-06`.
        try:
            p05_res = knowledge_verifier.verify_candidate(candidate, verified_at=eval_ts)
        except Exception as exc:
            fail = E04FailureClassifier.classify_exception(exc, source_stage="verify_p05")
            return E04P05VerificationOutcome(
                passed=False,
                verified_candidate=None,
                candidate_content_hash=cand_hash,
                snapshot_versions=fresh_snap.snapshot_versions,
                evidence_fingerprint=fresh_snap.evidence_fingerprint,
                failure=fail,
                reason_codes=fail.reason_codes,
                drifted_snapshot=snapshot_drifted,
            )

        p05_fail, checked_versions, p05_drifted = self._validate_p05_result_fail_closed(
            p05_res=p05_res,
            expected_hash=cand_hash,
            expected_text=candidate.text,
            active_sku_id=active_sku_id,
            fresh_versions=fresh_snap.snapshot_versions,
            source_stage="verify_p05",
        )
        if p05_fail is not None:
            return E04P05VerificationOutcome(
                passed=False,
                verified_candidate=None,
                candidate_content_hash=cand_hash,
                snapshot_versions=fresh_snap.snapshot_versions,
                evidence_fingerprint=fresh_snap.evidence_fingerprint,
                p05_gate_decision_id=None,
                checked_sku_versions=checked_versions,
                provenance=None,
                failure=p05_fail,
                reason_codes=p05_fail.reason_codes,
                drifted_snapshot=snapshot_drifted or p05_drifted,
            )

        provenance = VerificationProvenanceRecord(
            candidate_id=p05_res.candidate.candidate_id,
            candidate_content_hash=cand_hash,
            tenant_id=story_plan.tenant_id,
            session_id=story_plan.session_id,
            session_epoch=eff_epoch,
            plan_id=story_plan.plan_id,
            plan_revision=story_plan.plan_revision,
            sku_id=active_sku_id,
            snapshot_versions=fresh_snap.snapshot_versions,
            guardrail_decision_ids=effective_bundle.guardrail_decision_ids,
            p05_gate_decision_id=p05_res.gate_decision_id,
        )
        return E04P05VerificationOutcome(
            passed=True,
            verified_candidate=p05_res.candidate,
            candidate_content_hash=cand_hash,
            snapshot_versions=fresh_snap.snapshot_versions,
            evidence_fingerprint=fresh_snap.evidence_fingerprint,
            p05_gate_decision_id=p05_res.gate_decision_id,
            checked_sku_versions=checked_versions,
            provenance=provenance,
            failure=None,
            reason_codes=(),
            drifted_snapshot=snapshot_drifted,
        )

    def run_checkpoint3_pre_dispatch(
        self,
        *,
        candidate: SpeechCandidate,
        story_plan: StoryPlan,
        active_sku_id: str,
        evidence_bridge: Optional[TrustedRuntimeEvidencePort] = None,
        knowledge_verifier: Optional[KnowledgeVerifierPort] = None,
        fallback_service: Optional[FallbackRefreshService] = None,
        bound_fallback_candidates: Optional[Sequence[BoundFallbackCandidate]] = None,
        deps: Optional[E04GraphRuntimeDeps] = None,
        previous_provenance: Optional[VerificationProvenanceRecord] = None,
        session_epoch: Optional[int] = None,
        topic: Optional[StoryTopic] = None,
        draft_role: Optional[StoryChunkRole] = None,
        covered_claim_ids: Sequence[str] = (),
        evaluation_time: Optional[datetime] = None,
        catalog_sku_ids: Sequence[str] = (),
        is_fallback_candidate: Optional[bool] = None,
        topic_independent_turn_authorized: bool = False,
        max_refresh_attempts: Optional[int] = None,
        excluded_normalized_texts: Collection[str] = (),
    ) -> E04PreDispatchOutcome:
        """Thực thi Checkpoint 3 trước khi B5 gửi ứng viên tới playback harness/bus (`§16`, `§19`)."""
        eff_bridge = evidence_bridge if evidence_bridge is not None else (deps.evidence_bridge if deps else None)
        eff_verifier = knowledge_verifier if knowledge_verifier is not None else (deps.knowledge_verifier if deps else None)
        eff_fb_svc = fallback_service if fallback_service is not None else (deps.fallback_service if deps else None)
        eff_bounds = (
            tuple(bound_fallback_candidates)
            if bound_fallback_candidates is not None
            else (tuple(deps.bound_fallback_candidates) if deps else ())
        )
        eff_catalog = tuple(catalog_sku_ids) or (tuple(deps.catalog_sku_ids) if deps else ())
        eff_max_refresh = (
            max_refresh_attempts
            if max_refresh_attempts is not None
            else (deps.max_fallback_refreshes_per_boundary if deps else 1)
        )
        if isinstance(eff_max_refresh, bool) or eff_max_refresh < 0:
            raise ValueError("max_refresh_attempts phải là số nguyên >= 0.")
        if eff_bridge is None or eff_verifier is None:
            raise ValueError("Checkpoint 3 yêu cầu đủ evidence_bridge và knowledge_verifier.")

        eval_ts = _ensure_utc_aware(
            evaluation_time
            if evaluation_time is not None
            else (deps.clock.now() if deps is not None else datetime.now(timezone.utc))
        )
        cand_hash = compute_candidate_content_hash(candidate)
        eff_epoch = session_epoch if session_epoch is not None else candidate.session_epoch

        def _reject(
            failure: E04ClassifiedFailure,
            *,
            snapshot_versions: Optional[SnapshotVersions] = None,
            evidence_fingerprint: Optional[str] = None,
            fallback_outcome: Optional[FallbackSelectionOutcome] = None,
            refresh_attempts_used: int = 0,
            reason_codes: Optional[Sequence[str]] = None,
        ) -> E04PreDispatchOutcome:
            codes = tuple(dict.fromkeys(reason_codes or failure.reason_codes)) or (failure.code,)
            return E04PreDispatchOutcome(
                admitted=False,
                candidate=None,
                candidate_content_hash=cand_hash,
                snapshot_versions=snapshot_versions,
                evidence_fingerprint=evidence_fingerprint,
                p05_gate_decision_id=None,
                pre_commit_reverification_id=None,
                provenance=None,
                fallback_outcome=fallback_outcome,
                failure=failure,
                reason_codes=codes,
                refresh_attempts_used=refresh_attempts_used,
                is_playback_completed=False,
            )

        # 1. Chặn tuyệt đối RESUME_BRIDGE hưởng ngoại lệ fallback refresh (`§19`).
        if candidate.origin == CandidateOrigin.RESUME_BRIDGE and is_fallback_candidate is True:
            return _reject(
                _make_p1_failure(
                    "RESUME_BRIDGE_FALLBACK_REFRESH_FORBIDDEN",
                    "CandidateOrigin.RESUME_BRIDGE tuyệt đối không được hưởng ngoại lệ static fallback refresh.",
                    source_stage="pre_dispatch",
                )
            )

        eff_is_fallback = (
            candidate.origin == CandidateOrigin.PREAPPROVED_FALLBACK
            if is_fallback_candidate is None
            else bool(is_fallback_candidate)
        )
        if eff_is_fallback and candidate.origin != CandidateOrigin.PREAPPROVED_FALLBACK:
            return _reject(
                _make_p1_failure(
                    "INVALID_FALLBACK_CANDIDATE_ORIGIN",
                    f"is_fallback_candidate=True chỉ chấp nhận PREAPPROVED_FALLBACK, nhận được '{candidate.origin.value}'.",
                    source_stage="pre_dispatch",
                )
            )

        # 2. Kiểm tra nghiêm ngặt `topic_independent_turn_authorized` (mặc định False).
        auth_err = _validate_topic_independent_authorization(
            candidate,
            topic_independent_turn_authorized=topic_independent_turn_authorized,
            previous_provenance=previous_provenance,
            require_provenance=True,
            source_stage="pre_dispatch",
        )
        if auth_err is not None:
            return _reject(auth_err)

        # 3. Xác thực `previous_provenance` nếu được cung cấp.
        if previous_provenance is not None:
            if (
                previous_provenance.candidate_id != candidate.candidate_id
                or previous_provenance.candidate_content_hash != cand_hash
                or previous_provenance.tenant_id != story_plan.tenant_id
                or previous_provenance.session_id != story_plan.session_id
                or previous_provenance.session_epoch != eff_epoch
                or previous_provenance.plan_id != story_plan.plan_id
                or previous_provenance.plan_revision != story_plan.plan_revision
                or previous_provenance.sku_id != active_sku_id
                or previous_provenance.p05_gate_decision_id is None
            ):
                return _reject(
                    _make_p1_failure(
                        "PREVIOUS_PROVENANCE_MISMATCH",
                        "VerificationProvenanceRecord trước khi phát không khớp candidate, hash hoặc scope hiện tại.",
                        source_stage="pre_dispatch",
                    )
                )

        # 4. Xác thực candidate đã VERIFIED/TTS-ready và thẩm quyền plan/SKU/epoch/scope.
        if (
            candidate.verification_status != CandidateVerificationStatus.VERIFIED
            or not candidate.is_ready_for_tts()
            or candidate.verified_by_gate_decision_id is None
        ):
            return _reject(
                _make_p1_failure(
                    "CANDIDATE_NOT_VERIFIED_BEFORE_DISPATCH",
                    "Checkpoint 3 chỉ tiếp nhận SpeechCandidate đã VERIFIED và sẵn sàng TTS.",
                    source_stage="pre_dispatch",
                )
            )

        # 5. Tái thu nhận snapshot mới nhất từ `evidence_bridge` + xác thực HMAC tiến trình (`GBI-T06-05`).
        try:
            raw_latest = eff_bridge.acquire_coherent_sku_snapshot(
                story_plan.tenant_id,
                active_sku_id,
                at_time=eval_ts,
                catalog_sku_ids=eff_catalog,
            )
            latest_snap = verify_coherent_snapshot_trust(raw_latest, require_process_seal=True)
        except (IncoherentEvidenceSnapshotError, PermissionError, KeyError, ValueError) as exc:
            return _reject(
                E04FailureClassifier.classify_exception(exc, source_stage="pre_dispatch")
            )

        authority_err = self._validate_candidate_and_plan_authority(
            candidate=candidate,
            story_plan=story_plan,
            active_sku_id=active_sku_id,
            snapshot=latest_snap,
            session_epoch=eff_epoch,
            state=None,
            topic=topic,
            require_draft_status=False,
            source_stage="pre_dispatch",
        )
        if authority_err is not None:
            return _reject(
                authority_err,
                snapshot_versions=latest_snap.snapshot_versions,
                evidence_fingerprint=latest_snap.evidence_fingerprint,
            )

        if not latest_snap.view.is_eligible:
            inelig_fail = E04FailureClassifier.classify_p05_rejection(
                _extract_ineligible_reason_codes(latest_snap),
                source_stage="pre_dispatch",
            )
            return _reject(
                inelig_fail,
                snapshot_versions=latest_snap.snapshot_versions,
                evidence_fingerprint=latest_snap.evidence_fingerprint,
            )

        binding = candidate.sku_bindings[0]
        cand_sv = SnapshotVersions(
            knowledge_version=binding.knowledge_version,
            ocop_version=binding.ocop_version,
            rights_version=binding.rights_version,
        )

        # 6A. Nhánh không phải fallback (`PROACTIVE_STORY`, `COMMENT_REPLY`, `RESUME_BRIDGE`):
        #     tuyệt đối không có ngoại lệ fallback refresh khi lệch phiên bản.
        if not eff_is_fallback:
            if cand_sv != latest_snap.snapshot_versions:
                stale_fail = E04ClassifiedFailure(
                    priority=E04FailurePriority.P4_CONFLICT_OR_PROHIBITED_POLICY,
                    code="STALE_BEFORE_DISPATCH",
                    reason_codes=("STALE_BEFORE_DISPATCH", "STALE_SNAPSHOT_VERSION"),
                    source_stage="pre_dispatch",
                    details=(
                        f"Phiên bản trên ứng viên {cand_sv.model_dump()} đã cũ so với snapshot mới nhất "
                        f"{latest_snap.snapshot_versions.model_dump()} trước khi phát; từ chối STALE_BEFORE_DISPATCH."
                    ),
                    is_infra_fault=False,
                    is_retryable_rewrite=False,
                    affects_entire_sku=True,
                )
                return _reject(
                    stale_fail,
                    snapshot_versions=latest_snap.snapshot_versions,
                    evidence_fingerprint=latest_snap.evidence_fingerprint,
                )

            draft_probe = _reset_candidate_to_draft(candidate)
            recheck_bundle = self.run_guardrails(
                candidate=draft_probe,
                story_plan=story_plan,
                snapshot=latest_snap,
                active_sku_id=active_sku_id,
                session_epoch=eff_epoch,
                topic=topic,
                draft_role=draft_role,
                covered_claim_ids=covered_claim_ids,
                evaluation_time=eval_ts,
                require_draft_status=True,
                topic_independent_turn_authorized=False,
            )
            if not recheck_bundle.passed:
                fail = recheck_bundle.failure or _make_p1_failure(
                    "PRE_DISPATCH_GUARDRAILS_FAILED",
                    "Tái kiểm guardrails trước lúc phát thất bại.",
                    source_stage="pre_dispatch",
                    reason_codes=recheck_bundle.reason_codes,
                )
                return _reject(
                    fail,
                    snapshot_versions=latest_snap.snapshot_versions,
                    evidence_fingerprint=latest_snap.evidence_fingerprint,
                )

            p05_outcome = self.run_checkpoint2_verify_p05(
                candidate=draft_probe,
                story_plan=story_plan,
                active_sku_id=active_sku_id,
                evidence_bridge=eff_bridge,
                knowledge_verifier=eff_verifier,
                guardrail_bundle=recheck_bundle,
                expected_snapshot=latest_snap,
                session_epoch=eff_epoch,
                topic=topic,
                draft_role=draft_role,
                covered_claim_ids=covered_claim_ids,
                evaluation_time=eval_ts,
                catalog_sku_ids=eff_catalog,
                require_draft_status=True,
            )
            if not p05_outcome.passed:
                fail = p05_outcome.failure or _make_p1_failure(
                    "PRE_DISPATCH_P05_FAILED",
                    "Tái kiểm P05 trước lúc phát thất bại.",
                    source_stage="pre_dispatch",
                    reason_codes=p05_outcome.reason_codes,
                )
                return _reject(
                    fail,
                    snapshot_versions=p05_outcome.snapshot_versions,
                    evidence_fingerprint=p05_outcome.evidence_fingerprint,
                )

            verified_cand = p05_outcome.assert_valid_verified()
            sv = p05_outcome.snapshot_versions
            pre_commit_id = (
                f"pre-commit-reverify-{cand_hash[:12]}-"
                f"{sv.knowledge_version}-{sv.ocop_version}-{sv.rights_version}"
            )
            merged_guardrail_ids = tuple(
                dict.fromkeys(
                    (
                        *(previous_provenance.guardrail_decision_ids if previous_provenance is not None else ()),
                        *recheck_bundle.guardrail_decision_ids,
                    )
                )
            )
            provenance = VerificationProvenanceRecord(
                candidate_id=verified_cand.candidate_id,
                candidate_content_hash=cand_hash,
                tenant_id=story_plan.tenant_id,
                session_id=story_plan.session_id,
                session_epoch=eff_epoch,
                plan_id=story_plan.plan_id,
                plan_revision=story_plan.plan_revision,
                sku_id=active_sku_id,
                snapshot_versions=sv,
                guardrail_decision_ids=merged_guardrail_ids,
                p05_gate_decision_id=p05_outcome.p05_gate_decision_id,
                pre_commit_reverification_id=pre_commit_id,
            )
            return E04PreDispatchOutcome(
                admitted=True,
                candidate=verified_cand,
                candidate_content_hash=cand_hash,
                snapshot_versions=sv,
                evidence_fingerprint=p05_outcome.evidence_fingerprint,
                p05_gate_decision_id=p05_outcome.p05_gate_decision_id,
                pre_commit_reverification_id=pre_commit_id,
                provenance=provenance,
                fallback_outcome=None,
                failure=None,
                reason_codes=(),
                refresh_attempts_used=0,
                is_playback_completed=False,
            )

        # 6B. Nhánh `PREAPPROVED_FALLBACK`: ủy quyền hoàn toàn cho `FallbackRefreshService` có chặn giới hạn.
        if eff_fb_svc is None:
            raise ValueError("Checkpoint 3 với PREAPPROVED_FALLBACK bắt buộc phải có fallback_service.")

        cand_text_sha = _text_bytes_sha256(candidate.text)
        matching_bounds = tuple(
            b
            for b in eff_bounds
            if (
                b.candidate.candidate_id == candidate.candidate_id
                and b.baseline.sku_id == active_sku_id
                and b.baseline.original_spoken_text_sha256 == cand_text_sha
            )
        )
        if not matching_bounds:
            return _reject(
                _make_p1_failure(
                    "MISSING_BOUND_FALLBACK_BASELINE",
                    f"Không tìm thấy BoundFallbackCandidate khớp '{candidate.candidate_id}' cho SKU '{active_sku_id}'.",
                    source_stage="pre_dispatch",
                ),
                snapshot_versions=latest_snap.snapshot_versions,
                evidence_fingerprint=latest_snap.evidence_fingerprint,
            )

        for bound in matching_bounds:
            if not verify_fallback_baseline_seal(bound.baseline):
                return _reject(
                    _make_p1_failure(
                        "UNTRUSTED_BASELINE_SEAL",
                        "FallbackMaterialBaseline thiếu hoặc sai integrity_seal nội bộ tiến trình.",
                        source_stage="pre_dispatch",
                    ),
                    snapshot_versions=latest_snap.snapshot_versions,
                    evidence_fingerprint=latest_snap.evidence_fingerprint,
                )

        cand_already_at_fresh = cand_sv == latest_snap.snapshot_versions
        if eff_max_refresh == 0 and not cand_already_at_fresh:
            return _reject(
                E04ClassifiedFailure(
                    priority=E04FailurePriority.P4_CONFLICT_OR_PROHIBITED_POLICY,
                    code="FALLBACK_REFRESH_LIMIT_EXCEEDED",
                    reason_codes=("FALLBACK_REFRESH_LIMIT_EXCEEDED",),
                    source_stage="pre_dispatch",
                    details="max_refresh_attempts=0 không cho phép làm mới fallback tại Checkpoint 3.",
                    is_infra_fault=False,
                ),
                snapshot_versions=latest_snap.snapshot_versions,
                evidence_fingerprint=latest_snap.evidence_fingerprint,
                refresh_attempts_used=0,
            )

        attempts_used = 0
        fb_outcome: Optional[FallbackSelectionOutcome] = None
        current_snap = latest_snap

        if cand_already_at_fresh and cand_sv != matching_bounds[0].baseline.original_snapshot_versions:
            fb_outcome = eff_fb_svc.verify_already_refreshed_candidate(
                candidate=candidate,
                bound=matching_bounds[0],
                fresh_snapshot=current_snap,
                story_plan=story_plan,
                verifier=eff_verifier,
                evaluation_time=eval_ts,
                topic_independent_turn_authorized=topic_independent_turn_authorized,
                excluded_normalized_texts=excluded_normalized_texts,
            )
        else:
            max_loop = max(1, eff_max_refresh)
            for _ in range(max_loop):
                remaining_refreshes = max(0, eff_max_refresh - attempts_used)
                fb_outcome = eff_fb_svc.select_or_refresh_fallback(
                    matching_bounds,
                    fresh_snapshot=current_snap,
                    story_plan=story_plan,
                    verifier=eff_verifier,
                    evaluation_time=eval_ts,
                    evidence_bridge=eff_bridge,
                    topic_independent_turn_authorized=topic_independent_turn_authorized,
                    excluded_normalized_texts=excluded_normalized_texts,
                    max_refresh_attempts=remaining_refreshes,
                )
                if fb_outcome.refresh_attempted:
                    if eff_max_refresh == 0:
                        return _reject(
                            E04ClassifiedFailure(
                                priority=E04FailurePriority.P4_CONFLICT_OR_PROHIBITED_POLICY,
                                code="FALLBACK_REFRESH_LIMIT_EXCEEDED",
                                reason_codes=("FALLBACK_REFRESH_LIMIT_EXCEEDED",),
                                source_stage="pre_dispatch",
                                details="max_refresh_attempts=0 nghiêm cấm làm mới fallback khi có trôi phiên bản đồng thời.",
                                is_infra_fault=False,
                            ),
                            snapshot_versions=current_snap.snapshot_versions,
                            evidence_fingerprint=current_snap.evidence_fingerprint,
                            fallback_outcome=fb_outcome,
                            refresh_attempts_used=0,
                        )
                    attempts_used += 1
                if fb_outcome.status in ("VERIFIED_DIRECT", "REFRESHED_AND_VERIFIED"):
                    break
                if (
                    "REFRESH_CONCURRENT_VERSION_DRIFT" in fb_outcome.failure_reasons
                    and attempts_used < eff_max_refresh
                ):
                    try:
                        raw_retry = eff_bridge.acquire_coherent_sku_snapshot(
                            story_plan.tenant_id,
                            active_sku_id,
                            at_time=eval_ts,
                            catalog_sku_ids=eff_catalog,
                        )
                        current_snap = verify_coherent_snapshot_trust(
                            raw_retry,
                            require_process_seal=True,
                        )
                        continue
                    except (IncoherentEvidenceSnapshotError, PermissionError, KeyError, ValueError):
                        break
                break

        assert fb_outcome is not None
        if (
            fb_outcome.status not in ("VERIFIED_DIRECT", "REFRESHED_AND_VERIFIED")
            or fb_outcome.candidate is None
            or fb_outcome.gate_decision_id is None
            or fb_outcome.snapshot_versions is None
            or fb_outcome.is_playback_completed is not False
        ):
            reasons = fb_outcome.failure_reasons or ("FALLBACK_PRE_DISPATCH_REJECTED",)
            upper_reasons = {r.upper() for r in reasons}
            if any(
                r.startswith(("MATERIAL_FACT_DELTA_", "T03_", "T04_", "STEP2_PTG_"))
                for r in upper_reasons
            ):
                fail = E04ClassifiedFailure(
                    priority=E04FailurePriority.P4_CONFLICT_OR_PROHIBITED_POLICY,
                    code=reasons[0],
                    reason_codes=tuple(reasons),
                    source_stage="pre_dispatch",
                    details=f"Fallback pre-dispatch bị từ chối do thay đổi sự thật hoặc guardrail: {list(reasons)}.",
                    is_infra_fault=False,
                    is_retryable_rewrite=False,
                    affects_entire_sku=True,
                )
            else:
                fail = E04FailureClassifier.classify_p05_rejection(
                    reasons,
                    source_stage="pre_dispatch",
                )
            return _reject(
                fail,
                snapshot_versions=current_snap.snapshot_versions,
                evidence_fingerprint=current_snap.evidence_fingerprint,
                fallback_outcome=fb_outcome,
                refresh_attempts_used=attempts_used,
                reason_codes=reasons,
            )

        final_cand = fb_outcome.candidate
        final_hash = compute_candidate_content_hash(final_cand)
        if (
            final_cand.text != candidate.text
            or not final_cand.is_ready_for_tts()
            or fb_outcome.final_candidate_content_hash != final_hash
            or fb_outcome.snapshot_versions != current_snap.snapshot_versions
        ):
            fail = _make_p1_failure(
                "FALLBACK_PRE_DISPATCH_INVARIANT_VIOLATION",
                "Kết quả làm mới fallback vi phạm khớp hash, text bất biến hoặc phiên bản snapshot hiện hành.",
                source_stage="pre_dispatch",
            )
            return _reject(
                fail,
                snapshot_versions=current_snap.snapshot_versions,
                evidence_fingerprint=current_snap.evidence_fingerprint,
                fallback_outcome=fb_outcome,
                refresh_attempts_used=attempts_used,
            )

        sv = fb_outcome.snapshot_versions
        pre_commit_id = (
            f"pre-commit-fb-{final_hash[:12]}-"
            f"{sv.knowledge_version}-{sv.ocop_version}-{sv.rights_version}"
        )
        merged_guardrail_ids = tuple(
            dict.fromkeys(
                (
                    *(previous_provenance.guardrail_decision_ids if previous_provenance is not None else ()),
                    f"fallback_refresh:{fb_outcome.status}:{final_hash[:12]}",
                )
            )
        )
        provenance = VerificationProvenanceRecord(
            candidate_id=final_cand.candidate_id,
            candidate_content_hash=final_hash,
            tenant_id=story_plan.tenant_id,
            session_id=story_plan.session_id,
            session_epoch=eff_epoch,
            plan_id=story_plan.plan_id,
            plan_revision=story_plan.plan_revision,
            sku_id=active_sku_id,
            snapshot_versions=sv,
            guardrail_decision_ids=merged_guardrail_ids,
            p05_gate_decision_id=fb_outcome.gate_decision_id,
            pre_commit_reverification_id=pre_commit_id,
        )
        return E04PreDispatchOutcome(
            admitted=True,
            candidate=final_cand,
            candidate_content_hash=final_hash,
            snapshot_versions=sv,
            evidence_fingerprint=current_snap.evidence_fingerprint,
            p05_gate_decision_id=fb_outcome.gate_decision_id,
            pre_commit_reverification_id=pre_commit_id,
            provenance=provenance,
            fallback_outcome=fb_outcome,
            failure=None,
            reason_codes=(),
            refresh_attempts_used=attempts_used,
            is_playback_completed=False,
        )


__all__ = ["E04VerificationPipeline"]
