"""Kiểm thử đơn vị cho hợp đồng conflict, qualifier, advisory `StoryReplanProposal` và `DegradationSignal` (`E04-T02`).

1. File này giải quyết vấn đề gì?
   Xác minh các bất biến dữ liệu cho `EvidenceConflictFinding`, `EvidenceConflictReport`,
   `QualifierCheckResult`, `StoryReplanProposal` và `DegradationSignal`.
2. Trách nhiệm chính của module là gì?
   - Kiểm tra khóa `approval_status ∈ {DRAFT, REVIEW_REQUIRED}` và `auto_activate_permitted is False` (`StrictFalse`).
   - Kiểm tra `DegradationSignal.is_authoritative_command is False` (`StrictFalse`), quy tắc chống lặp
     `suppressed_duplicate_proposal=True -> existing_proposal_id`, và phân loại `is_infra_fault`.
   - Kiểm tra tính nhất quán scope/status của `EvidenceConflict*` và `QualifierCheckResult`.
3. Module này liên kết với các thành phần nào?
   Kiểm thử trực tiếp `p06.schemas.resilience`.
4. Input và output chính là gì?
   Input là các DTO hợp lệ và biến thể cố tình leo thang quyền/sai scope; Output là kết quả pytest tất định.
5. Có những constraints hoặc invariants quan trọng nào?
   Không triển khai `EvidenceConflictDetector` hay `QualifierPreservationGuard` (thuộc T03/T04).
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from p06.schemas import (
    CONTRACT_VERSION,
    RESEARCH_MOCK_CONTRACT_MATURITY,
    ConflictSeverity,
    ConflictStatus,
    DegradationSignal,
    DegradationType,
    EvidenceConflictFinding,
    EvidenceConflictGroup,
    EvidenceConflictReport,
    QualifierCategory,
    QualifierCheckResult,
    QualifierCheckStatus,
    ReplanTier,
    StoryPlanApprovalStatus,
    StoryReplanProposal,
    TopicBlockReason,
)

_VALID_SIG = "b" * 64


def _make_finding(
    *,
    finding_id: str = "find-01",
    tenant_id: str = "tenant-01",
    session_id: str = "session-01",
    plan_id: str = "plan-01",
    sku_id: str = "SKU-HONEY-01",
    topic_id: str | None = "topic-01",
    severity: ConflictSeverity = ConflictSeverity.TOPIC_LEVEL,
    status: ConflictStatus = ConflictStatus.CONFIRMED_CONFLICT,
) -> EvidenceConflictFinding:
    """Tạo nhanh một `EvidenceConflictFinding` hợp lệ."""
    return EvidenceConflictFinding(
        finding_id=finding_id,
        tenant_id=tenant_id,
        session_id=session_id,
        plan_id=plan_id,
        sku_id=sku_id,
        topic_id=topic_id,
        group=EvidenceConflictGroup.PRICE,
        severity=severity,
        status=status,
        source_a="ProductFact.price_vnd",
        source_b="EvidenceChunk[ev-02]",
        normalized_a="159000",
        normalized_b="179000",
        explanation="Lệch giá giữa ProductFact và EvidenceChunk.",
    )


def _make_proposal(**overrides: object) -> StoryReplanProposal:
    """Tạo nhanh một `StoryReplanProposal` hợp lệ ở trạng thái `REVIEW_REQUIRED`."""
    payload: dict[str, object] = {
        "proposal_id": "prop-01",
        "proposal_signature": _VALID_SIG,
        "tenant_id": "tenant-01",
        "session_id": "session-01",
        "plan_id": "plan-01",
        "base_plan_revision": 1,
        "active_sku_id": "SKU-HONEY-01",
        "affected_mandatory_topic_ids": ("topic-01",),
        "blocking_reason_items": (("topic-01", TopicBlockReason.POLICY_PROHIBITED),),
        "conflict_finding_ids": ("find-01",),
        "suggested_owner_actions": ("Cập nhật lại chủ đề hoặc duyệt revision mới.",),
        "created_at": datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc),
    }
    payload.update(overrides)
    return StoryReplanProposal.model_validate(payload)


def _make_signal(**overrides: object) -> DegradationSignal:
    """Tạo nhanh một `DegradationSignal` hợp lệ."""
    payload: dict[str, object] = {
        "signal_id": "sig-01",
        "tenant_id": "tenant-01",
        "plan_id": "plan-01",
        "turn_id": "turn-01",
        "session_id": "session-01",
        "active_sku_id": "SKU-HONEY-01",
        "degradation_type": DegradationType.REPLAN_L2_ESCALATED,
        "is_infra_fault": False,
        "recommended_action": "REVIEW_PROPOSAL",
        "details": "Chuyển L2 vì chủ đề bắt buộc bị chặn.",
        "created_at": datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc),
    }
    payload.update(overrides)
    return DegradationSignal.model_validate(payload)


class TestConflictAndQualifierContracts:
    """Kiểm định bất biến cho `EvidenceConflictFinding`, `EvidenceConflictReport` và `QualifierCheckResult`."""

    def test_conflict_finding_and_report_scope_and_status_consistency(self) -> None:
        """Report kiểm tra trùng `finding_id`, đồng nhất scope và tổng hợp `overall_status`."""
        f1 = _make_finding(finding_id="find-01", status=ConflictStatus.CONFIRMED_CONFLICT)
        f2 = _make_finding(finding_id="find-02", status=ConflictStatus.UNCERTAIN_AMBIGUOUS)
        report = EvidenceConflictReport(
            report_id="rep-01",
            tenant_id="tenant-01",
            session_id="session-01",
            plan_id="plan-01",
            sku_id="SKU-HONEY-01",
            topic_id="topic-01",
            overall_status=ConflictStatus.CONFIRMED_CONFLICT,
            findings=(f1, f2),
        )
        assert EvidenceConflictReport.model_validate_json(report.model_dump_json()) == report

        with pytest.raises(ValidationError):
            _make_finding(severity=ConflictSeverity.TOPIC_LEVEL, topic_id=None)

        with pytest.raises(ValidationError):
            EvidenceConflictReport(
                report_id="rep-bad-dup",
                tenant_id="tenant-01",
                session_id="session-01",
                plan_id="plan-01",
                sku_id="SKU-HONEY-01",
                overall_status=ConflictStatus.CONFIRMED_CONFLICT,
                findings=(f1, f1),
            )

        with pytest.raises(ValidationError):
            EvidenceConflictReport(
                report_id="rep-bad-tenant",
                tenant_id="tenant-01",
                session_id="session-01",
                plan_id="plan-01",
                sku_id="SKU-HONEY-01",
                overall_status=ConflictStatus.CONFIRMED_CONFLICT,
                findings=(_make_finding(tenant_id="tenant-other"),),
            )

        with pytest.raises(ValidationError):
            EvidenceConflictReport(
                report_id="rep-bad-status",
                tenant_id="tenant-01",
                session_id="session-01",
                plan_id="plan-01",
                sku_id="SKU-HONEY-01",
                overall_status=ConflictStatus.NO_CONFLICT,
                findings=(f1,),
            )

    def test_qualifier_check_result_fail_closed_invariants(self) -> None:
        """`FAIL` và `UNCERTAIN` không bao giờ được mang `passed=True`."""
        ok = QualifierCheckResult(passed=True, status=QualifierCheckStatus.PASS)
        assert ok.passed is True

        fail = QualifierCheckResult(
            passed=False,
            status=QualifierCheckStatus.FAIL,
            missing_or_violated=("CRITICAL_SAFETY_QUALIFIER_MISSING",),
            category_items=((QualifierCategory.CRITICAL_SAFETY, "không ăn gói hút ẩm"),),
        )
        assert QualifierCheckResult.model_validate_json(fail.model_dump_json()) == fail

        uncertain = QualifierCheckResult(
            passed=False,
            status=QualifierCheckStatus.UNCERTAIN,
            uncertain_notes=("Cần đối chiếu thêm cực tính phủ định.",),
        )
        assert uncertain.passed is False

        with pytest.raises(ValidationError):
            QualifierCheckResult(
                passed=True,
                status=QualifierCheckStatus.FAIL,
                missing_or_violated=("MISSING",),
            )
        with pytest.raises(ValidationError):
            QualifierCheckResult(
                passed=True,
                status=QualifierCheckStatus.UNCERTAIN,
                uncertain_notes=("Ambiguous",),
            )
        with pytest.raises(ValidationError):
            QualifierCheckResult(passed=False, status=QualifierCheckStatus.PASS)


class TestAdvisoryAndDegradationContracts:
    """Kiểm định chặt quyền hạn bất biến và chống leo thang trên DTO cố vấn/suy giảm."""

    def test_story_replan_proposal_authorization_and_signature_locks(self) -> None:
        """Chỉ cho phép `DRAFT`/`REVIEW_REQUIRED`, `auto_activate_permitted=False`, SHA-256 hợp lệ."""
        prop = _make_proposal()
        assert prop.contract_version == CONTRACT_VERSION
        assert prop.contract_maturity == RESEARCH_MOCK_CONTRACT_MATURITY
        assert prop.replan_tier == ReplanTier.ADVISORY_PLAN_REVISION_PROPOSAL
        assert prop.auto_activate_permitted is False
        assert prop.blocking_reasons_mapping()["topic-01"] == TopicBlockReason.POLICY_PROHIBITED

        draft_prop = _make_proposal(approval_status=StoryPlanApprovalStatus.DRAFT)
        assert draft_prop.approval_status == "DRAFT"

        restored = StoryReplanProposal.model_validate_json(prop.model_dump_json())
        assert restored == prop

        for bad_status in ("APPROVED", "ACTIVE", "INVALIDATED", "SUPERSEDED", StoryPlanApprovalStatus.APPROVED):
            with pytest.raises(ValidationError):
                _make_proposal(approval_status=bad_status)

        for bad_false in (True, 0, "false"):
            with pytest.raises(ValidationError):
                _make_proposal(auto_activate_permitted=bad_false)

        for bad_tier in (ReplanTier.NONE, ReplanTier.TACTICAL_IN_PLAN_REPLAN):
            with pytest.raises(ValidationError):
                _make_proposal(replan_tier=bad_tier)

        with pytest.raises(ValidationError):
            _make_proposal(proposal_signature="invalid-sha")

        with pytest.raises(ValidationError):
            _make_proposal(
                affected_mandatory_topic_ids=(),
                blocking_reason_items=(),
                conflict_finding_ids=(),
                suggested_owner_actions=(),
            )

    def test_degradation_signal_non_authoritative_and_dedup_invariants(self) -> None:
        """`is_authoritative_command` bắt buộc là `False`; dedup phải kèm `existing_proposal_id`."""
        sig = _make_signal()
        assert sig.contract_version == CONTRACT_VERSION
        assert sig.contract_maturity == RESEARCH_MOCK_CONTRACT_MATURITY
        assert sig.is_authoritative_command is False

        dedup_sig = _make_signal(
            suppressed_duplicate_proposal=True,
            existing_proposal_id="prop-01",
        )
        assert DegradationSignal.model_validate_json(dedup_sig.model_dump_json()) == dedup_sig

        for bad_cmd in (True, 0, "false"):
            with pytest.raises(ValidationError):
                _make_signal(is_authoritative_command=bad_cmd)

        with pytest.raises(ValidationError):
            _make_signal(suppressed_duplicate_proposal=True, existing_proposal_id=None)

        with pytest.raises(ValidationError):
            _make_signal(degradation_type=DegradationType.INFRA_SAFE_ABORT, is_infra_fault=False)

        with pytest.raises(ValidationError):
            _make_signal(degradation_type=DegradationType.LOGIC_SAFE_ABORT, is_infra_fault=True)
