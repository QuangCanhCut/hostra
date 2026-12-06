"""Gói các bộ bảo vệ (Guardrails) của module P06 theo nguyên tắc fail-closed (Hard Gate G4).

1. File này giải quyết vấn đề gì?
   Cung cấp điểm nhập thống nhất cho toàn bộ lớp bảo vệ phát ngôn và bằng chứng của P06:
   `ProhibitedEchoGuard`, `SafeFallbackSelector`, `evidence_attribution`, `spoken_text_hygiene`,
   `EvidenceConflictDetector` (`E04-T03`), `ProhibitedTopicGuard` và `QualifierPreservationGuard` (`E04-T04`).
2. Trách nhiệm chính của module là gì?
   Tái xuất các lớp, DTO bất biến và hàm trợ giúp công khai của tầng `guardrails` qua `__all__`.
3. Module này liên kết với các thành phần nào?
   Nhập từ các module con trong `p06/guardrails/`; được dùng bởi `adapters/`,
   `agent/nodes/`, và các bộ kiểm thử đơn vị/tích hợp.
4. Input và output chính là gì?
   Không xử lý dữ liệu runtime; xuất khẩu các lớp guardrail công khai của P06.
5. Có những constraints hoặc invariants quan trọng nào?
   Tất cả guardrails đều hoạt động theo nguyên tắc fail-closed, deny-by-default và không thay thế
   thẩm quyền kiểm duyệt cuối cùng của `PublicationGate` (P05).
"""

from __future__ import annotations

import importlib
from typing import Any, Final

from p06.guardrails.evidence_attribution import (
    EvidenceAttributionResult,
    TopicObjectiveCheckResult,
    check_topic_objective_alignment,
    validate_draft_evidence_attribution,
)
from p06.guardrails.evidence_conflict_detector import (
    ApprovalMetadataKind,
    ClaimRecord,
    ConflictDetectionOutcome,
    ConflictDetectionScope,
    ConflictDiagnostics,
    ConflictOrigin,
    CurrentEvidenceContext,
    EligibilityRecord,
    EvidenceConflictDetectionError,
    EvidenceConflictDetector,
    EvidenceConflictInput,
    EvidenceRecord,
    EvidenceScopeMismatchError,
    EvidenceSourceKind,
    ExcludedEvidenceRecord,
    ExclusionReason,
    FactRecord,
    FindingDiagnostic,
    MetadataProjectionMode,
    NormalizedFact,
    PreparedEvidence,
    SourceRole,
    StalePreparedEvidenceError,
    TrustedViewMetadata,
    UnverifiableEvidenceContextError,
    ValidityBoundKind,
    compute_catalog_fingerprint,
    compute_evidence_fingerprint,
    compute_sku_evidence_view_sha256,
)
from p06.guardrails.evidence_normalization import (
    AmbiguousPayload,
    CatalogEntityMetadata,
    ComparisonOp,
    EntityBindingStatus,
    ExpiryAnchor,
    ExpiryPayload,
    ExtractedAssertion,
    MeasurementDimension,
    MeasurementPayload,
    MeasurementRole,
    NormalizedPayload,
    OcopAssertionStance,
    OcopPayload,
    PriceKind,
    PricePayload,
    SafetyPayload,
    SafetySlotKind,
    SafetyStance,
)
from p06.guardrails.fallback_selector import SafeFallbackSelector
from p06.guardrails.prohibited_echo_guard import (
    ProhibitedEchoGuard,
    ProhibitedEchoResult,
)
from p06.guardrails.prohibited_topic_guard import (
    SYSTEM_DEFAULT_PROHIBITED_PHRASES,
    CurrentPolicyContext,
    DraftPolicyValidationResult,
    DraftTopicPolicyReport,
    PolicyFailureClassification,
    PolicyRuleScope,
    PolicySourceStatus,
    ProhibitedCheckStatus,
    ProhibitedPolicyContext,
    ProhibitedPolicyRule,
    ProhibitedTopicCheckResult,
    ProhibitedTopicGuard,
    ProhibitedViolation,
    ProhibitedViolationKind,
    SkuPolicySlice,
    compute_candidate_content_hash,
    compute_draft_plan_binding_digest,
    compute_story_plan_fingerprint,
    compute_topic_content_fingerprint,
    verify_draft_policy_validation_seal,
)
from p06.guardrails.qualifier_preservation_guard import (
    ConditionLogicOp,
    CurrentQualifierContext,
    PreparedQualifierRequirements,
    QualifierApplicability,
    QualifierCheckDiagnostics,
    QualifierCheckOutcome,
    QualifierPreservationGuard,
    QualifierRequirement,
    QualifierRequirementEvaluation,
    QualifierRequirementKind,
    QualifierSemanticSpec,
    RequirementModality,
    RequirementPolarity,
    SkuQualifierSlice,
    StructuredConditionGroup,
    StructuredQuantity,
)
from p06.guardrails.spoken_text_hygiene import (
    SpokenTextHygieneResult,
    check_spoken_text_hygiene,
)

__all__ = [
    "AmbiguousPayload",
    "ApprovalMetadataKind",
    "BoundFallbackCandidate",
    "CatalogEntityMetadata",
    "ClaimRecord",
    "ComparisonOp",
    "ConditionLogicOp",
    "ConflictDetectionOutcome",
    "ConflictDetectionScope",
    "ConflictDiagnostics",
    "ConflictOrigin",
    "CurrentEvidenceContext",
    "CurrentPolicyContext",
    "CurrentQualifierContext",
    "DraftPolicyValidationResult",
    "DraftTopicPolicyReport",
    "EligibilityRecord",
    "EntityBindingStatus",
    "EvidenceAttributionResult",
    "EvidenceConflictDetectionError",
    "EvidenceConflictDetector",
    "EvidenceConflictInput",
    "EvidenceRecord",
    "EvidenceScopeMismatchError",
    "EvidenceSourceKind",
    "ExcludedEvidenceRecord",
    "ExclusionReason",
    "ExpiryAnchor",
    "ExpiryPayload",
    "ExtractedAssertion",
    "FactRecord",
    "FallbackMaterialBaseline",
    "FallbackRefreshAudit",
    "FallbackRefreshService",
    "FallbackRefreshStageRecord",
    "FallbackSelectionOutcome",
    "FindingDiagnostic",
    "MeasurementDimension",
    "MeasurementPayload",
    "MeasurementRole",
    "MetadataProjectionMode",
    "NormalizedFact",
    "NormalizedPayload",
    "OcopAssertionStance",
    "OcopPayload",
    "PolicyFailureClassification",
    "PolicyRuleScope",
    "PolicySourceStatus",
    "PreparedEvidence",
    "PreparedQualifierRequirements",
    "PriceKind",
    "PricePayload",
    "ProhibitedCheckStatus",
    "ProhibitedEchoGuard",
    "ProhibitedEchoResult",
    "ProhibitedPolicyContext",
    "ProhibitedPolicyRule",
    "ProhibitedTopicCheckResult",
    "ProhibitedTopicGuard",
    "ProhibitedViolation",
    "ProhibitedViolationKind",
    "QualifierApplicability",
    "QualifierCheckDiagnostics",
    "QualifierCheckOutcome",
    "QualifierPreservationGuard",
    "QualifierRequirement",
    "QualifierRequirementEvaluation",
    "QualifierRequirementKind",
    "QualifierSemanticSpec",
    "RequirementModality",
    "RequirementPolarity",
    "SYSTEM_DEFAULT_PROHIBITED_PHRASES",
    "SafeFallbackSelector",
    "SafetyPayload",
    "SafetySlotKind",
    "SafetyStance",
    "SkuPolicySlice",
    "SkuQualifierSlice",
    "SourceRole",
    "SpokenTextHygieneResult",
    "StalePreparedEvidenceError",
    "StructuredConditionGroup",
    "StructuredQuantity",
    "TopicObjectiveCheckResult",
    "TrustedViewMetadata",
    "UnverifiableEvidenceContextError",
    "ValidityBoundKind",
    "check_spoken_text_hygiene",
    "check_topic_objective_alignment",
    "compute_candidate_content_hash",
    "compute_catalog_fingerprint",
    "compute_draft_plan_binding_digest",
    "compute_evidence_fingerprint",
    "compute_sku_evidence_view_sha256",
    "compute_story_plan_fingerprint",
    "compute_topic_content_fingerprint",
    "validate_draft_evidence_attribution",
    "verify_draft_policy_validation_seal",
    "verify_fallback_baseline_seal",
]

# Nạp lười (PEP 562) các biểu tượng của `fallback_refresh` để ngăn vòng phụ thuộc import khi
# `adapters/trusted_evidence_bridge.py` nhập trước `p06.guardrails.evidence_conflict_detector`.
_FALLBACK_REFRESH_EXPORTS: Final[frozenset[str]] = frozenset(
    {
        "BoundFallbackCandidate",
        "FallbackMaterialBaseline",
        "FallbackRefreshAudit",
        "FallbackRefreshService",
        "FallbackRefreshStageRecord",
        "FallbackSelectionOutcome",
        "verify_fallback_baseline_seal",
    }
)


def __getattr__(name: str) -> Any:
    """Nạp lười các biểu tượng từ `fallback_refresh` khi truy cập từ gốc gói `p06.guardrails`."""
    if name in _FALLBACK_REFRESH_EXPORTS:
        refresh_mod = importlib.import_module("p06.guardrails.fallback_refresh")
        value = getattr(refresh_mod, name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    """Liệt kê đầy đủ các biểu tượng công khai của `p06.guardrails` kể cả biểu tượng nạp lười."""
    return sorted(set(globals()) | set(__all__))
