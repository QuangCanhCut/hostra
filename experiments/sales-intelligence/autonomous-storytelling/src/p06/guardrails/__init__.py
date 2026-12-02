"""Gói các bộ bảo vệ (Guardrails) của module P06 theo nguyên tắc fail-closed (Hard Gate G4).

1. File này giải quyết vấn đề gì?
   Cung cấp điểm nhập thống nhất cho các thành phần bảo vệ phát ngôn của P06: bộ lọc phòng thủ
   cụm từ bị cấm (`ProhibitedEchoGuard`) và bộ chọn câu dự phòng an toàn (`SafeFallbackSelector`).
2. Trách nhiệm chính của module là gì?
   Tái xuất các lớp và kết quả công khai của tầng `guardrails` qua `__all__`.
3. Module này liên kết với các thành phần nào?
   Nhập từ `prohibited_echo_guard.py` và `fallback_selector.py`; được dùng bởi `adapters/`,
   `agent/nodes/`, và các bộ kiểm thử đơn vị/tích hợp.
4. Input và output chính là gì?
   Không xử lý dữ liệu runtime; xuất khẩu các lớp guardrail công khai của P06.
5. Có những constraints hoặc invariants quan trọng nào?
   Tất cả guardrails đều hoạt động theo nguyên tắc fail-closed và không thay thế thẩm quyền
   kiểm duyệt của `PublicationGate` (P05).
"""

from __future__ import annotations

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
from p06.guardrails.spoken_text_hygiene import (
    SpokenTextHygieneResult,
    check_spoken_text_hygiene,
)

__all__ = [
    "AmbiguousPayload",
    "ApprovalMetadataKind",
    "CatalogEntityMetadata",
    "ClaimRecord",
    "ComparisonOp",
    "ConflictDetectionOutcome",
    "ConflictDetectionScope",
    "ConflictDiagnostics",
    "ConflictOrigin",
    "CurrentEvidenceContext",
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
    "FindingDiagnostic",
    "MeasurementDimension",
    "MeasurementPayload",
    "MeasurementRole",
    "MetadataProjectionMode",
    "NormalizedFact",
    "NormalizedPayload",
    "OcopAssertionStance",
    "OcopPayload",
    "PreparedEvidence",
    "PriceKind",
    "PricePayload",
    "ProhibitedEchoGuard",
    "ProhibitedEchoResult",
    "SafeFallbackSelector",
    "SafetyPayload",
    "SafetySlotKind",
    "SafetyStance",
    "SourceRole",
    "SpokenTextHygieneResult",
    "StalePreparedEvidenceError",
    "TopicObjectiveCheckResult",
    "TrustedViewMetadata",
    "UnverifiableEvidenceContextError",
    "ValidityBoundKind",
    "check_spoken_text_hygiene",
    "check_topic_objective_alignment",
    "compute_catalog_fingerprint",
    "compute_evidence_fingerprint",
    "compute_sku_evidence_view_sha256",
    "validate_draft_evidence_attribution",
]
