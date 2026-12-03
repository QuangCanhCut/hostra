"""Bộ phát hiện mâu thuẫn bằng chứng tất định hai giai đoạn (`EvidenceConflictDetector`, `E04-T03`).

1. File này giải quyết vấn đề gì?
   Phát hiện mâu thuẫn nội dung sản phẩm, gán sai sản phẩm/biến thể, khẳng định OCOP trái
   eligibility hiện hành và xung đột an toàn/cách dùng hoàn toàn tất định (không dùng LLM)
   trước khi lời thoại đi qua cổng P05 và chuẩn bị kiến trúc cache-ready (`PreparedEvidence`).
2. Trách nhiệm chính của module là gì?
   - `prepare_evidence()` (Stage 1): xác thực adapter projection (`FULL_RECORDS` vs `LOSSY_VIEW` với
     `TrustedViewMetadata` gắn chặt tenant/SKU/version/digest), lọc theo tenant/SKU/approval/version/
     cửa sổ hiệu lực, tính canonical SHA-256 fingerprint và trích xuất `NormalizedFact`.
   - `detect()` / `detect_with_diagnostics()` / `detect_raw()` (Stage 2): kiểm tra scope,
     plan_revision, session_epoch, freshness, version drift, fingerprint drift, binding của
     `StoryTopic` và `SpeechCandidate`, bảo vệ phủ đa SKU (`C-REV-01` fail-closed trên `detect`/
     `detect_raw` khi còn SKU chưa kiểm), bảo toàn confirmed findings khi gặp single-source ambiguity
     (`C-REV-03`), và xuất canonical `EvidenceConflictReport` (`T02`).
3. Module này liên kết với các thành phần nào?
   Tái sử dụng `EvidenceConflictFinding`, `EvidenceConflictReport`, `EvidenceConflictGroup`,
   `ConflictSeverity`, `ConflictStatus`, `SnapshotVersions` từ `p06.schemas.resilience`;
   `SpeechCandidate`/`TargetScopeMode` từ `p06.schemas.candidate`; `StoryTopic` từ `p06.schemas.story`;
   `SkuEvidenceView` từ `p06.adapters.interfaces`; và bộ chuẩn hóa từ `evidence_normalization.py`.
4. Input và output chính là gì?
   Input Stage 1 là `EvidenceConflictInput` (`from_p05_records` hoặc `from_sku_evidence_view` kèm
   `TrustedViewMetadata`); Output là `PreparedEvidence` bất biến.
   Input Stage 2 là `PreparedEvidence`, `ConflictDetectionScope`, `CurrentEvidenceContext` và tùy
   chọn `StoryTopic`/`SpeechCandidate`; Output là `EvidenceConflictReport` (hoặc `ConflictDetectionOutcome`).
5. Có những constraints hoặc invariants quan trọng nào?
   - Không sửa đổi `T02` canonical contracts hay `P05` schemas.
   - Không có chế độ `strict_context=False` hoặc tự sao chép fingerprint từ `PreparedEvidence` cũ.
   - Không để foreign-tenant identifiers hoặc nội dung thô rò rỉ trong diagnostics/exceptions.
   - Single-source ambiguity không được bịa `source_b` hay trả `NO_CONFLICT`: phải raise typed failure
     kèm `partial_findings` nếu đã phát hiện mâu thuẫn khác trong cùng lượt.
   - `MULTI_SKU_COMPARE` qua detector đơn-SKU luôn báo `all_referenced_skus_checked=False` và
     không thể vượt qua report-only `detect()`/`detect_raw()` như thể đã kiểm đủ mọi SKU.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Any, Final, Literal, Optional, Sequence

from pydantic import BaseModel, ConfigDict, StrictBool, model_validator

from p06.adapters.interfaces import SkuEvidenceView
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
    build_entity_matchers,
    extract_assertions_from_text,
    normalize_unicode_clean,
)
from p06.schemas.candidate import SpeechCandidate, TargetScopeMode
from p06.schemas.primitives import (
    NonBlankStr,
    OptionalNonBlankStr,
    Sha256HexStr,
    StrictAwareDatetime,
    StrictNonNegInt,
    StrictPositiveInt,
)
from p06.schemas.resilience import (
    ConflictSeverity,
    ConflictStatus,
    EvidenceConflictFinding,
    EvidenceConflictGroup,
    EvidenceConflictReport,
    SnapshotVersions,
)
from p06.schemas.story import StoryTopic


# ---------------------------------------------------------------------------
# Typed Exceptions (D2 — Fail-Closed With Preserved Partial Findings)
# ---------------------------------------------------------------------------


class EvidenceConflictDetectionError(RuntimeError):
    """Ngoại lệ cơ sở khi kiểm tra mâu thuẫn bằng chứng không thể hoàn tất an toàn."""

    def __init__(
        self,
        message: str,
        *,
        code: str,
        details: tuple[str, ...] = (),
        partial_findings: tuple[EvidenceConflictFinding, ...] = (),
        partial_outcome: Optional[Any] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.details = details
        self.partial_findings = partial_findings
        self.partial_outcome = partial_outcome


class EvidenceScopeMismatchError(EvidenceConflictDetectionError):
    """Sai phạm vi tenant, SKU, session, plan revision, epoch, topic, citation hoặc phủ đa SKU chưa đủ."""


class StalePreparedEvidenceError(EvidenceConflictDetectionError):
    """`PreparedEvidence` đã lỗi thời do version, fingerprint, rule version hoặc cửa sổ hiệu lực."""


class UnverifiableEvidenceContextError(EvidenceConflictDetectionError):
    """Thiếu metadata tin cậy, context không đủ kiểm chứng hoặc mơ hồ đơn nguồn không thể lập finding."""


# ---------------------------------------------------------------------------
# Input / Output Enums & Deeply Immutable Support DTOs (D1, FIX-A01..A06)
# ---------------------------------------------------------------------------


class MetadataProjectionMode(str, Enum):
    """Phân loại độ đầy đủ metadata đầu vào từ adapter (`D1`)."""

    FULL_RECORDS = "FULL_RECORDS"
    LOSSY_VIEW = "LOSSY_VIEW"


class ValidityBoundKind(str, Enum):
    """Phân biệt rõ thiếu metadata cửa sổ hiệu lực vs vô hạn tường minh theo P05 contract (`D1`)."""

    EXPLICIT_BOUNDED = "EXPLICIT_BOUNDED"
    EXPLICIT_UNBOUNDED_END = "EXPLICIT_UNBOUNDED_END"
    NOT_APPLICABLE_BY_CONTRACT = "NOT_APPLICABLE_BY_CONTRACT"
    UNKNOWN_DROPPED_BY_PROJECTION = "UNKNOWN_DROPPED_BY_PROJECTION"


class ApprovalMetadataKind(str, Enum):
    """Phân biệt approval status tường minh vs bị rơi mất do projection."""

    EXPLICIT = "EXPLICIT"
    UNKNOWN_DROPPED_BY_PROJECTION = "UNKNOWN_DROPPED_BY_PROJECTION"


class SourceRole(str, Enum):
    """Tách biệt vai trò bằng chứng tri thức vs đối tượng đang được kiểm tra (`FIX-A06`)."""

    KNOWLEDGE_ASSERTION = "KNOWLEDGE_ASSERTION"
    TOPIC_UNDER_REVIEW = "TOPIC_UNDER_REVIEW"
    CANDIDATE_UNDER_REVIEW = "CANDIDATE_UNDER_REVIEW"


class EvidenceSourceKind(str, Enum):
    """Loại nguồn vật lý của một `NormalizedFact` phục vụ truy vết provenance."""

    PRODUCT_FACT = "PRODUCT_FACT"
    ELIGIBILITY_SNAPSHOT = "ELIGIBILITY_SNAPSHOT"
    EVIDENCE_CHUNK = "EVIDENCE_CHUNK"
    CLAIM_REGISTRY = "CLAIM_REGISTRY"
    STORY_TOPIC = "STORY_TOPIC"
    SPEECH_CANDIDATE_TEXT = "SPEECH_CANDIDATE_TEXT"
    SPEECH_CANDIDATE_BINDING = "SPEECH_CANDIDATE_BINDING"


class ConflictOrigin(str, Enum):
    """Phân loại nguồn gốc mâu thuẫn trong diagnostics (`FIX-A06`)."""

    PERSISTENT_CORPUS_CONFLICT = "PERSISTENT_CORPUS_CONFLICT"
    TOPIC_CONTENT_CONTRADICTION = "TOPIC_CONTENT_CONTRADICTION"
    CANDIDATE_ONLY_CONTRADICTION = "CANDIDATE_ONLY_CONTRADICTION"
    AMBIGUOUS_ATTRIBUTION = "AMBIGUOUS_ATTRIBUTION"


class ExclusionReason(str, Enum):
    """Lý do lọc loại bỏ một bản ghi cùng tenant tại Stage 1."""

    CROSS_SKU = "CROSS_SKU"
    UNAPPROVED_DRAFT = "UNAPPROVED_DRAFT"
    REJECTED = "REJECTED"
    SUPERSEDED = "SUPERSEDED"
    FUTURE_KNOWLEDGE_VERSION = "FUTURE_KNOWLEDGE_VERSION"
    REVOKED = "REVOKED"
    EXPIRED = "EXPIRED"
    NOT_YET_VALID = "NOT_YET_VALID"


def _canonical_json_sha256(obj: Any) -> str:
    encoded = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def compute_sku_evidence_view_sha256(view: SkuEvidenceView) -> str:
    """Tính mã băm SHA-256 bất biến cho toàn bộ nội dung của `SkuEvidenceView` (`F-02`, `C-REV-06`)."""
    chunks = sorted(
        (dict(item) for item in view.approved_chunks),
        key=lambda c: _canonical_json_sha256(c),
    )
    claims = sorted(
        (dict(item) for item in view.allowed_claims),
        key=lambda cl: _canonical_json_sha256(cl),
    )
    payload = {
        "tenant_id": view.tenant_id,
        "sku_id": view.sku_id,
        "sku_name": view.sku_name,
        "price_vnd": view.price_vnd,
        "weight_display": view.weight_display,
        "expiry_display": view.expiry_display,
        "origin": view.origin,
        "ingredients": list(view.ingredients),
        "storage_instructions": view.storage_instructions,
        "knowledge_version": view.knowledge_version,
        "ocop_status": view.ocop_status,
        "ocop_version": view.ocop_version,
        "ocop_code": view.ocop_code,
        "food_safety_verified": view.food_safety_verified,
        "rights_status": view.rights_status,
        "rights_version": view.rights_version,
        "is_eligible": view.is_eligible,
        "approved_chunks": chunks,
        "allowed_claims": claims,
        "prohibited_claims": sorted(view.prohibited_claims),
    }
    return _canonical_json_sha256(payload)


def _validate_record_validity_window(
    validity_kind: ValidityBoundKind,
    valid_from: Optional[datetime],
    valid_until: Optional[datetime],
    *,
    label: str,
) -> None:
    if validity_kind == ValidityBoundKind.EXPLICIT_BOUNDED:
        if valid_from is None or valid_until is None:
            raise ValueError(f"{label} với EXPLICIT_BOUNDED phải cung cấp cả valid_from và valid_until.")
        if valid_until < valid_from:
            raise ValueError(f"{label}: valid_until không được nhỏ hơn valid_from.")
    elif validity_kind == ValidityBoundKind.EXPLICIT_UNBOUNDED_END:
        if valid_from is None or valid_until is not None:
            raise ValueError(f"{label} với EXPLICIT_UNBOUNDED_END phải có valid_from và valid_until=None.")
    elif validity_kind == ValidityBoundKind.NOT_APPLICABLE_BY_CONTRACT:
        if valid_from is not None or valid_until is not None:
            raise ValueError(f"{label} với NOT_APPLICABLE_BY_CONTRACT không được gán valid_from/valid_until.")


class TrustedViewMetadata(BaseModel):
    """Chứng thực metadata bổ sung gắn chặt `(tenant_id, sku_id, snapshot_versions, view_content_sha256)` (`F-02`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    tenant_id: NonBlankStr
    sku_id: NonBlankStr
    snapshot_versions: SnapshotVersions
    view_content_sha256: Sha256HexStr
    fact_approval_status: NonBlankStr
    fact_valid_from: StrictAwareDatetime
    fact_valid_until: Optional[StrictAwareDatetime] = None
    fact_validity_kind: Literal[
        ValidityBoundKind.EXPLICIT_BOUNDED,
        ValidityBoundKind.EXPLICIT_UNBOUNDED_END,
    ]
    chunks_certified_approved: StrictBool
    claims_certified_approved: StrictBool
    chunks_validity_not_applicable_certified: StrictBool = True

    @model_validator(mode="after")
    def validate_trusted_window(self) -> TrustedViewMetadata:
        _validate_record_validity_window(
            self.fact_validity_kind,
            self.fact_valid_from,
            self.fact_valid_until,
            label="TrustedViewMetadata",
        )
        return self


class FactRecord(BaseModel):
    """Bản sao bất biến có đầy đủ trạng thái metadata của P05 `ProductFact`."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    tenant_id: OptionalNonBlankStr = None
    sku_id: NonBlankStr
    sku_name: NonBlankStr
    price_vnd: StrictPositiveInt
    weight_display: NonBlankStr
    expiry_display: NonBlankStr
    origin: NonBlankStr
    ingredients: tuple[NonBlankStr, ...] = ()
    storage_instructions: NonBlankStr
    knowledge_version: StrictPositiveInt
    approval_kind: ApprovalMetadataKind
    approval_status: OptionalNonBlankStr = None
    validity_kind: ValidityBoundKind
    valid_from: Optional[StrictAwareDatetime] = None
    valid_until: Optional[StrictAwareDatetime] = None

    @model_validator(mode="after")
    def validate_fact_window(self) -> FactRecord:
        _validate_record_validity_window(
            self.validity_kind,
            self.valid_from,
            self.valid_until,
            label="FactRecord",
        )
        return self


class EligibilityRecord(BaseModel):
    """Bản sao bất biến của P05 `EligibilitySnapshot` (không suy diễn số sao từ mã OCOP)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    tenant_id: OptionalNonBlankStr = None
    sku_id: NonBlankStr
    ocop_status: NonBlankStr
    ocop_version: StrictPositiveInt
    ocop_code: OptionalNonBlankStr = None
    food_safety_verified: StrictBool
    rights_status: NonBlankStr
    rights_version: StrictPositiveInt


class EvidenceRecord(BaseModel):
    """Bản sao bất biến của một `EvidenceChunk` giữ trung thực trạng thái metadata (`F-15`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    evidence_id: NonBlankStr
    tenant_id: OptionalNonBlankStr = None
    sku_id: OptionalNonBlankStr = None
    section: NonBlankStr
    content: NonBlankStr
    knowledge_version: Optional[StrictPositiveInt] = None
    approval_kind: ApprovalMetadataKind
    approval_status: OptionalNonBlankStr = None
    validity_kind: ValidityBoundKind = ValidityBoundKind.NOT_APPLICABLE_BY_CONTRACT
    valid_from: Optional[StrictAwareDatetime] = None
    valid_until: Optional[StrictAwareDatetime] = None
    topic_id: OptionalNonBlankStr = None

    @model_validator(mode="after")
    def validate_evidence_window(self) -> EvidenceRecord:
        _validate_record_validity_window(
            self.validity_kind,
            self.valid_from,
            self.valid_until,
            label=f"EvidenceRecord({self.evidence_id})",
        )
        return self


class ClaimRecord(BaseModel):
    """Bản sao bất biến của một `ClaimRegistryEntry` giữ trung thực trạng thái metadata (`F-15`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    claim_id: NonBlankStr
    tenant_id: OptionalNonBlankStr = None
    sku_id: OptionalNonBlankStr = None
    claim_text: NonBlankStr
    category: NonBlankStr
    evidence_ids: tuple[NonBlankStr, ...] = ()
    requires_ocop_verified: StrictBool = False
    knowledge_version: Optional[StrictPositiveInt] = None
    approval_kind: ApprovalMetadataKind
    approval_status: OptionalNonBlankStr = None
    validity_kind: ValidityBoundKind = ValidityBoundKind.NOT_APPLICABLE_BY_CONTRACT
    valid_from: Optional[StrictAwareDatetime] = None
    valid_until: Optional[StrictAwareDatetime] = None
    topic_id: OptionalNonBlankStr = None

    @model_validator(mode="after")
    def validate_claim_window(self) -> ClaimRecord:
        _validate_record_validity_window(
            self.validity_kind,
            self.valid_from,
            self.valid_until,
            label=f"ClaimRecord({self.claim_id})",
        )
        return self


def _enum_or_str(val: Any) -> str:
    return str(val.value if isinstance(val, Enum) else val)


def _validate_trusted_binding_to_view(view: SkuEvidenceView, tm: TrustedViewMetadata) -> None:
    if tm.tenant_id != view.tenant_id:
        raise EvidenceScopeMismatchError(
            "TrustedViewMetadata không khớp tenant_id của SkuEvidenceView.",
            code="TRUSTED_METADATA_TENANT_MISMATCH",
        )
    if tm.sku_id != view.sku_id:
        raise EvidenceScopeMismatchError(
            "TrustedViewMetadata không khớp sku_id của SkuEvidenceView.",
            code="TRUSTED_METADATA_SKU_MISMATCH",
        )
    expected_versions = SnapshotVersions(
        knowledge_version=view.knowledge_version,
        ocop_version=view.ocop_version,
        rights_version=view.rights_version,
    )
    if tm.snapshot_versions != expected_versions:
        raise StalePreparedEvidenceError(
            "TrustedViewMetadata không khớp snapshot_versions của SkuEvidenceView.",
            code="TRUSTED_METADATA_VERSION_MISMATCH",
        )
    actual_digest = compute_sku_evidence_view_sha256(view)
    if tm.view_content_sha256 != actual_digest:
        raise StalePreparedEvidenceError(
            "TrustedViewMetadata.view_content_sha256 không khớp nội dung hiện tại của SkuEvidenceView.",
            code="TRUSTED_METADATA_VIEW_DIGEST_MISMATCH",
        )


class EvidenceConflictInput(BaseModel):
    """Adapter đầu vào chuẩn hóa cho `EvidenceConflictDetector` (`D1`, bất biến sâu)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    target_tenant_id: NonBlankStr
    target_sku_id: NonBlankStr
    projection_mode: MetadataProjectionMode
    snapshot_versions: SnapshotVersions
    fact: FactRecord
    eligibility: EligibilityRecord
    chunks: tuple[EvidenceRecord, ...] = ()
    claims: tuple[ClaimRecord, ...] = ()
    trusted_view_metadata: Optional[TrustedViewMetadata] = None

    @classmethod
    def from_p05_records(
        cls,
        *,
        fact: Any,
        eligibility: Any,
        chunks: Sequence[Any],
        claims: Sequence[Any],
        target_tenant_id: str,
        target_sku_id: str,
    ) -> EvidenceConflictInput:
        """Khởi tạo từ bộ bản ghi đầy đủ P05 (`FULL_RECORDS`) mà không sửa contract P05."""
        fact_valid_until = getattr(fact, "valid_until", None)
        fact_validity_kind = (
            ValidityBoundKind.EXPLICIT_BOUNDED
            if fact_valid_until is not None
            else ValidityBoundKind.EXPLICIT_UNBOUNDED_END
        )
        fact_record = FactRecord(
            tenant_id=fact.tenant_id,
            sku_id=fact.sku_id,
            sku_name=fact.sku_name,
            price_vnd=fact.price_vnd,
            weight_display=fact.weight_display,
            expiry_display=fact.expiry_display,
            origin=fact.origin,
            ingredients=tuple(fact.ingredients),
            storage_instructions=fact.storage_instructions,
            knowledge_version=fact.knowledge_version,
            approval_kind=ApprovalMetadataKind.EXPLICIT,
            approval_status=_enum_or_str(fact.approval_status),
            validity_kind=fact_validity_kind,
            valid_from=fact.valid_from,
            valid_until=fact_valid_until,
        )
        elig_record = EligibilityRecord(
            tenant_id=eligibility.tenant_id,
            sku_id=eligibility.sku_id,
            ocop_status=_enum_or_str(eligibility.ocop_status),
            ocop_version=eligibility.ocop_version,
            ocop_code=eligibility.ocop_code,
            food_safety_verified=bool(eligibility.food_safety_verified),
            rights_status=_enum_or_str(eligibility.rights_status),
            rights_version=eligibility.rights_version,
        )

        chunk_records: list[EvidenceRecord] = []
        for ch in chunks:
            ch_vf = getattr(ch, "valid_from", None)
            ch_vu = getattr(ch, "valid_until", None)
            if ch_vf is not None or ch_vu is not None:
                ch_vk = (
                    ValidityBoundKind.EXPLICIT_BOUNDED
                    if ch_vu is not None
                    else ValidityBoundKind.EXPLICIT_UNBOUNDED_END
                )
            else:
                ch_vk = ValidityBoundKind.NOT_APPLICABLE_BY_CONTRACT
            chunk_records.append(
                EvidenceRecord(
                    evidence_id=ch.evidence_id,
                    tenant_id=ch.tenant_id,
                    sku_id=ch.sku_id,
                    section=ch.section,
                    content=ch.content,
                    knowledge_version=ch.knowledge_version,
                    approval_kind=ApprovalMetadataKind.EXPLICIT,
                    approval_status=_enum_or_str(ch.approval_status),
                    validity_kind=ch_vk,
                    valid_from=ch_vf,
                    valid_until=ch_vu,
                    topic_id=getattr(ch, "topic_id", None),
                )
            )

        claim_records: list[ClaimRecord] = []
        for cl in claims:
            cl_vf = getattr(cl, "valid_from", None)
            cl_vu = getattr(cl, "valid_until", None)
            if cl_vf is not None or cl_vu is not None:
                cl_vk = (
                    ValidityBoundKind.EXPLICIT_BOUNDED
                    if cl_vu is not None
                    else ValidityBoundKind.EXPLICIT_UNBOUNDED_END
                )
            else:
                cl_vk = ValidityBoundKind.NOT_APPLICABLE_BY_CONTRACT
            claim_records.append(
                ClaimRecord(
                    claim_id=cl.claim_id,
                    tenant_id=cl.tenant_id,
                    sku_id=cl.sku_id,
                    claim_text=cl.claim_text,
                    category=_enum_or_str(cl.category),
                    evidence_ids=tuple(cl.evidence_ids),
                    requires_ocop_verified=bool(cl.requires_ocop_verified),
                    knowledge_version=cl.knowledge_version,
                    approval_kind=ApprovalMetadataKind.EXPLICIT,
                    approval_status=_enum_or_str(cl.approval_status),
                    validity_kind=cl_vk,
                    valid_from=cl_vf,
                    valid_until=cl_vu,
                    topic_id=getattr(cl, "topic_id", None),
                )
            )

        return cls(
            target_tenant_id=target_tenant_id,
            target_sku_id=target_sku_id,
            projection_mode=MetadataProjectionMode.FULL_RECORDS,
            snapshot_versions=SnapshotVersions(
                knowledge_version=fact.knowledge_version,
                ocop_version=eligibility.ocop_version,
                rights_version=eligibility.rights_version,
            ),
            fact=fact_record,
            eligibility=elig_record,
            chunks=tuple(chunk_records),
            claims=tuple(claim_records),
            trusted_view_metadata=None,
        )

    @classmethod
    def from_sku_evidence_view(
        cls,
        view: SkuEvidenceView,
        *,
        trusted_metadata: Optional[TrustedViewMetadata] = None,
    ) -> EvidenceConflictInput:
        """Khởi tạo từ `SkuEvidenceView` (`LOSSY_VIEW`); xác thực gắn kết chặt khi có `trusted_metadata`."""
        if trusted_metadata is None:
            fact_approval_kind = ApprovalMetadataKind.UNKNOWN_DROPPED_BY_PROJECTION
            fact_approval_status: Optional[str] = None
            fact_validity_kind = ValidityBoundKind.UNKNOWN_DROPPED_BY_PROJECTION
            fact_vf = None
            fact_vu = None
            chunk_approval_kind = ApprovalMetadataKind.UNKNOWN_DROPPED_BY_PROJECTION
            chunk_approval_status: Optional[str] = None
            chunk_validity_kind = ValidityBoundKind.UNKNOWN_DROPPED_BY_PROJECTION
            claim_approval_kind = ApprovalMetadataKind.UNKNOWN_DROPPED_BY_PROJECTION
            claim_approval_status: Optional[str] = None
            claim_validity_kind = ValidityBoundKind.UNKNOWN_DROPPED_BY_PROJECTION
        else:
            _validate_trusted_binding_to_view(view, trusted_metadata)
            fact_approval_kind = ApprovalMetadataKind.EXPLICIT
            fact_approval_status = trusted_metadata.fact_approval_status
            fact_validity_kind = trusted_metadata.fact_validity_kind
            fact_vf = trusted_metadata.fact_valid_from
            fact_vu = trusted_metadata.fact_valid_until
            if trusted_metadata.chunks_certified_approved:
                chunk_approval_kind = ApprovalMetadataKind.EXPLICIT
                chunk_approval_status = "APPROVED"
            else:
                chunk_approval_kind = ApprovalMetadataKind.UNKNOWN_DROPPED_BY_PROJECTION
                chunk_approval_status = None
            chunk_validity_kind = (
                ValidityBoundKind.NOT_APPLICABLE_BY_CONTRACT
                if trusted_metadata.chunks_validity_not_applicable_certified
                else ValidityBoundKind.UNKNOWN_DROPPED_BY_PROJECTION
            )
            if trusted_metadata.claims_certified_approved:
                claim_approval_kind = ApprovalMetadataKind.EXPLICIT
                claim_approval_status = "APPROVED"
            else:
                claim_approval_kind = ApprovalMetadataKind.UNKNOWN_DROPPED_BY_PROJECTION
                claim_approval_status = None
            claim_validity_kind = (
                ValidityBoundKind.NOT_APPLICABLE_BY_CONTRACT
                if trusted_metadata.chunks_validity_not_applicable_certified
                else ValidityBoundKind.UNKNOWN_DROPPED_BY_PROJECTION
            )

        fact_record = FactRecord(
            tenant_id=view.tenant_id,
            sku_id=view.sku_id,
            sku_name=view.sku_name,
            price_vnd=view.price_vnd,
            weight_display=view.weight_display,
            expiry_display=view.expiry_display,
            origin=view.origin,
            ingredients=tuple(view.ingredients),
            storage_instructions=view.storage_instructions,
            knowledge_version=view.knowledge_version,
            approval_kind=fact_approval_kind,
            approval_status=fact_approval_status,
            validity_kind=fact_validity_kind,
            valid_from=fact_vf,
            valid_until=fact_vu,
        )
        elig_record = EligibilityRecord(
            tenant_id=view.tenant_id,
            sku_id=view.sku_id,
            ocop_status=view.ocop_status,
            ocop_version=view.ocop_version,
            ocop_code=view.ocop_code,
            food_safety_verified=view.food_safety_verified,
            rights_status=view.rights_status,
            rights_version=view.rights_version,
        )

        chunk_records = tuple(
            EvidenceRecord(
                evidence_id=ch["evidence_id"],
                tenant_id=view.tenant_id if trusted_metadata is not None else None,
                sku_id=view.sku_id if trusted_metadata is not None else None,
                section=ch["section"],
                content=ch["content"],
                knowledge_version=(
                    view.knowledge_version
                    if trusted_metadata is not None and trusted_metadata.chunks_certified_approved
                    else None
                ),
                approval_kind=chunk_approval_kind,
                approval_status=chunk_approval_status,
                validity_kind=chunk_validity_kind,
            )
            for ch in view.approved_chunks
        )

        claim_records = tuple(
            ClaimRecord(
                claim_id=cl["claim_id"],
                tenant_id=view.tenant_id if trusted_metadata is not None else None,
                sku_id=view.sku_id if trusted_metadata is not None else None,
                claim_text=cl["claim_text"],
                category=str(cl["category"]),
                evidence_ids=tuple(cl.get("evidence_ids", ())),
                requires_ocop_verified=bool(cl.get("requires_ocop_verified", False)),
                knowledge_version=(
                    view.knowledge_version
                    if trusted_metadata is not None and trusted_metadata.claims_certified_approved
                    else None
                ),
                approval_kind=claim_approval_kind,
                approval_status=claim_approval_status,
                validity_kind=claim_validity_kind,
            )
            for cl in view.allowed_claims
        )

        return cls(
            target_tenant_id=view.tenant_id,
            target_sku_id=view.sku_id,
            projection_mode=MetadataProjectionMode.LOSSY_VIEW,
            snapshot_versions=SnapshotVersions(
                knowledge_version=view.knowledge_version,
                ocop_version=view.ocop_version,
                rights_version=view.rights_version,
            ),
            fact=fact_record,
            eligibility=elig_record,
            chunks=chunk_records,
            claims=claim_records,
            trusted_view_metadata=trusted_metadata,
        )


class NormalizedFact(BaseModel):
    """Fact chuẩn hóa bất biến sâu (`payload` là frozen union, không chứa `dict`/`list`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    fact_id: NonBlankStr
    group: EvidenceConflictGroup
    attribute_key: NonBlankStr
    entity_id: OptionalNonBlankStr = None
    entity_binding_status: EntityBindingStatus
    source_id: NonBlankStr
    source_kind: EvidenceSourceKind
    source_role: SourceRole
    source_span: NonBlankStr
    normalized_value: NonBlankStr
    payload: NormalizedPayload
    knowledge_version: Optional[StrictPositiveInt] = None
    topic_id: OptionalNonBlankStr = None


class ExcludedEvidenceRecord(BaseModel):
    """Bản ghi bằng chứng cùng tenant bị loại tại Stage 1 (tuyệt đối không chứa foreign-tenant data)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    source_id: NonBlankStr
    source_kind: EvidenceSourceKind
    reason: ExclusionReason


class CrossSkuChunkMismatch(BaseModel):
    """Ghi nhận chunk gắn metadata SKU mục tiêu nhưng nội dung chỉ nêu assertions của SKU khác (`F-17`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    chunk_source_id: NonBlankStr
    evidence_id: NonBlankStr
    topic_id: OptionalNonBlankStr = None
    other_sku_ids: tuple[NonBlankStr, ...]
    primary_group: EvidenceConflictGroup = EvidenceConflictGroup.PRICE


class PreparedEvidence(BaseModel):
    """Gói bằng chứng đã lọc và chuẩn hóa cho một SKU (`Cache-Ready Value Object`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    prepared_id: NonBlankStr
    rule_version: NonBlankStr
    tenant_id: NonBlankStr
    sku_id: NonBlankStr
    sku_name: NonBlankStr
    snapshot_versions: SnapshotVersions
    source_fingerprint: Sha256HexStr
    catalog_fingerprint: Sha256HexStr
    prepared_at: StrictAwareDatetime
    validity_intersection_start: Optional[StrictAwareDatetime] = None
    validity_intersection_end: Optional[StrictAwareDatetime] = None
    next_future_activation_at: Optional[StrictAwareDatetime] = None
    active_source_ids: tuple[NonBlankStr, ...]
    active_chunk_ids: tuple[NonBlankStr, ...]
    excluded_sources: tuple[ExcludedEvidenceRecord, ...] = ()
    redacted_foreign_tenant_count: StrictNonNegInt = 0
    normalized_facts: tuple[NormalizedFact, ...] = ()
    catalog_entities: tuple[CatalogEntityMetadata, ...] = ()
    cross_sku_mismatched_chunk_ids: tuple[NonBlankStr, ...] = ()
    cross_sku_chunk_mismatches: tuple[CrossSkuChunkMismatch, ...] = ()


class ConflictDetectionScope(BaseModel):
    """Phạm vi định danh phiên/kế hoạch/SKU/topic dùng ở Stage 2 (`FIX-A02`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    tenant_id: NonBlankStr
    session_id: NonBlankStr
    plan_id: NonBlankStr
    sku_id: NonBlankStr
    plan_revision: Optional[StrictPositiveInt] = None
    session_epoch: Optional[StrictPositiveInt] = None
    topic_id: OptionalNonBlankStr = None


class CurrentEvidenceContext(BaseModel):
    """Bằng chứng trạng thái hiện hành bắt buộc tại Stage 2 (không có shortcut bypass freshness)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    tenant_id: NonBlankStr
    sku_id: NonBlankStr
    snapshot_versions: SnapshotVersions
    evaluation_time: StrictAwareDatetime
    current_source_fingerprint: Sha256HexStr
    current_catalog_fingerprint: Sha256HexStr
    plan_revision: Optional[StrictPositiveInt] = None
    session_epoch: Optional[StrictPositiveInt] = None

    @classmethod
    def from_evidence_input(
        cls,
        evidence_input: EvidenceConflictInput,
        *,
        evaluation_time: StrictAwareDatetime,
        catalog_entities: tuple[CatalogEntityMetadata, ...] = (),
        plan_revision: Optional[int] = None,
        session_epoch: Optional[int] = None,
    ) -> CurrentEvidenceContext:
        """Tính tất định ngữ cảnh hiện hành trực tiếp từ tập bản ghi thực tại thời điểm kiểm tra."""
        source_fp = compute_evidence_fingerprint(
            evidence_input,
            catalog_entities=catalog_entities,
            rule_version=EvidenceConflictDetector.RULE_VERSION,
        )
        catalog_fp = compute_catalog_fingerprint(
            catalog_entities,
            tenant_id=evidence_input.target_tenant_id,
        )
        return cls(
            tenant_id=evidence_input.target_tenant_id,
            sku_id=evidence_input.target_sku_id,
            snapshot_versions=evidence_input.snapshot_versions,
            evaluation_time=evaluation_time,
            current_source_fingerprint=source_fp,
            current_catalog_fingerprint=catalog_fp,
            plan_revision=plan_revision,
            session_epoch=session_epoch,
        )


class FindingDiagnostic(BaseModel):
    """Phân loại nguồn gốc của từng `EvidenceConflictFinding` trong companion diagnostics."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    finding_id: NonBlankStr
    origin: ConflictOrigin


class ConflictDiagnostics(BaseModel):
    """Thông tin chẩn đoán bổ trợ trả qua `detect_with_diagnostics()` (`C-REV-01` tên trung lập)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    rule_version: NonBlankStr
    evaluated_at: StrictAwareDatetime
    excluded_sources: tuple[ExcludedEvidenceRecord, ...] = ()
    redacted_foreign_tenant_count: StrictNonNegInt = 0
    finding_origins: tuple[FindingDiagnostic, ...] = ()
    corpus_has_conflict: StrictBool = False
    checked_sku_ids: tuple[NonBlankStr, ...] = ()
    unchecked_referenced_sku_ids: tuple[NonBlankStr, ...] = ()
    mentioned_other_sku_ids: tuple[NonBlankStr, ...] = ()
    cross_sku_mismatched_chunk_ids: tuple[NonBlankStr, ...] = ()
    all_referenced_skus_checked: StrictBool = True


class ConflictDetectionOutcome(BaseModel):
    """Kết quả tổng hợp gồm canonical `EvidenceConflictReport` và `ConflictDiagnostics`."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    report: EvidenceConflictReport
    diagnostics: ConflictDiagnostics


# ---------------------------------------------------------------------------
# Canonical Fingerprinting Helpers (FIX-A01, F-12 — UTC + Full Sort)
# ---------------------------------------------------------------------------


def _dt_canonical(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).isoformat()


def compute_catalog_fingerprint(
    catalog_entities: Sequence[CatalogEntityMetadata],
    *,
    tenant_id: str,
) -> str:
    """Tính SHA-256 bất biến cho danh mục SKU trong đúng `tenant_id` (từ chối trùng `sku_id`)."""
    seen_skus: set[str] = set()
    tenant_items: list[dict[str, Any]] = []
    for ent in catalog_entities:
        if ent.tenant_id != tenant_id:
            continue
        if ent.sku_id in seen_skus:
            raise EvidenceScopeMismatchError(
                f"Danh mục chứa sku_id trùng lặp '{ent.sku_id}' trong cùng tenant.",
                code="DUPLICATE_CATALOG_SKU",
            )
        seen_skus.add(ent.sku_id)
        tenant_items.append(
            {
                "sku_id": ent.sku_id,
                "sku_name": normalize_unicode_clean(ent.sku_name),
                "approved_aliases": sorted(normalize_unicode_clean(a) for a in ent.approved_aliases),
                "variant_labels": sorted(normalize_unicode_clean(v) for v in ent.variant_labels),
            }
        )
    tenant_items.sort(key=lambda item: item["sku_id"])
    return _canonical_json_sha256({"tenant_id": tenant_id, "catalog": tenant_items})


def compute_evidence_fingerprint(
    evidence_input: EvidenceConflictInput,
    *,
    catalog_entities: Sequence[CatalogEntityMetadata] = (),
    rule_version: str = "e04-t03-v1",
) -> str:
    """Tính SHA-256 canonical cho toàn bộ phụ thuộc tri thức của SKU (cả active lẫn inactive cùng tenant)."""
    tenant_id = evidence_input.target_tenant_id
    catalog_fp = compute_catalog_fingerprint(catalog_entities, tenant_id=tenant_id)

    same_tenant_chunks = [
        {
            "evidence_id": ch.evidence_id,
            "sku_id": ch.sku_id,
            "section": ch.section,
            "content": ch.content,
            "knowledge_version": ch.knowledge_version,
            "approval_kind": ch.approval_kind.value,
            "approval_status": ch.approval_status,
            "validity_kind": ch.validity_kind.value,
            "valid_from": _dt_canonical(ch.valid_from),
            "valid_until": _dt_canonical(ch.valid_until),
            "topic_id": ch.topic_id,
        }
        for ch in evidence_input.chunks
        if ch.tenant_id is None or ch.tenant_id == tenant_id
    ]
    same_tenant_chunks.sort(key=lambda item: _canonical_json_sha256(item))

    same_tenant_claims = [
        {
            "claim_id": cl.claim_id,
            "sku_id": cl.sku_id,
            "claim_text": cl.claim_text,
            "category": cl.category,
            "evidence_ids": list(cl.evidence_ids),
            "requires_ocop_verified": cl.requires_ocop_verified,
            "knowledge_version": cl.knowledge_version,
            "approval_kind": cl.approval_kind.value,
            "approval_status": cl.approval_status,
            "validity_kind": cl.validity_kind.value,
            "valid_from": _dt_canonical(cl.valid_from),
            "valid_until": _dt_canonical(cl.valid_until),
            "topic_id": cl.topic_id,
        }
        for cl in evidence_input.claims
        if cl.tenant_id is None or cl.tenant_id == tenant_id
    ]
    same_tenant_claims.sort(key=lambda item: _canonical_json_sha256(item))

    trusted_obj = None
    if evidence_input.trusted_view_metadata is not None:
        tm = evidence_input.trusted_view_metadata
        trusted_obj = {
            "tenant_id": tm.tenant_id,
            "sku_id": tm.sku_id,
            "snapshot_versions": {
                "knowledge_version": tm.snapshot_versions.knowledge_version,
                "ocop_version": tm.snapshot_versions.ocop_version,
                "rights_version": tm.snapshot_versions.rights_version,
            },
            "view_content_sha256": tm.view_content_sha256,
            "fact_approval_status": tm.fact_approval_status,
            "fact_valid_from": _dt_canonical(tm.fact_valid_from),
            "fact_valid_until": _dt_canonical(tm.fact_valid_until),
            "fact_validity_kind": tm.fact_validity_kind.value,
            "chunks_certified_approved": tm.chunks_certified_approved,
            "claims_certified_approved": tm.claims_certified_approved,
            "chunks_validity_not_applicable_certified": tm.chunks_validity_not_applicable_certified,
        }

    fact = evidence_input.fact
    elig = evidence_input.eligibility
    payload = {
        "rule_version": rule_version,
        "target_tenant_id": evidence_input.target_tenant_id,
        "target_sku_id": evidence_input.target_sku_id,
        "projection_mode": evidence_input.projection_mode.value,
        "snapshot_versions": {
            "knowledge_version": evidence_input.snapshot_versions.knowledge_version,
            "ocop_version": evidence_input.snapshot_versions.ocop_version,
            "rights_version": evidence_input.snapshot_versions.rights_version,
        },
        "trusted_view_metadata": trusted_obj,
        "fact": {
            "tenant_id": fact.tenant_id,
            "sku_id": fact.sku_id,
            "sku_name": fact.sku_name,
            "price_vnd": fact.price_vnd,
            "weight_display": fact.weight_display,
            "expiry_display": fact.expiry_display,
            "origin": fact.origin,
            "ingredients": list(fact.ingredients),
            "storage_instructions": fact.storage_instructions,
            "knowledge_version": fact.knowledge_version,
            "approval_kind": fact.approval_kind.value,
            "approval_status": fact.approval_status,
            "validity_kind": fact.validity_kind.value,
            "valid_from": _dt_canonical(fact.valid_from),
            "valid_until": _dt_canonical(fact.valid_until),
        },
        "eligibility": {
            "tenant_id": elig.tenant_id,
            "sku_id": elig.sku_id,
            "ocop_status": elig.ocop_status,
            "ocop_version": elig.ocop_version,
            "ocop_code": elig.ocop_code,
            "food_safety_verified": elig.food_safety_verified,
            "rights_status": elig.rights_status,
            "rights_version": elig.rights_version,
        },
        "chunks": same_tenant_chunks,
        "claims": same_tenant_claims,
        "catalog_fingerprint": catalog_fp,
    }
    return _canonical_json_sha256(payload)


# ---------------------------------------------------------------------------
# Internal Comparability Engine & Severity Mapping (F-04..F-14)
# ---------------------------------------------------------------------------

_CRITICAL_SAFETY_SLOTS: Final[frozenset[SafetySlotKind]] = frozenset(
    {
        SafetySlotKind.AGE_RESTRICTION,
        SafetySlotKind.ALLERGEN_RESTRICTION,
        SafetySlotKind.BROAD_SAFETY_CLAIM,
        SafetySlotKind.PREGNANCY_WARNING,
        SafetySlotKind.DESICCANT_INGESTION,
    }
)


class _PairVerdict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    status: ConflictStatus
    explanation: NonBlankStr


def _bounds_from_comparator(
    comp: ComparisonOp,
    num_min: Optional[float],
    num_max: Optional[float],
    *,
    upper_default: float = 1e15,
) -> tuple[float, float]:
    if comp == ComparisonOp.EQ and num_min is not None:
        return (num_min, num_min)
    if comp == ComparisonOp.RANGE and num_min is not None and num_max is not None:
        return (min(num_min, num_max), max(num_min, num_max))
    if comp == ComparisonOp.LT and num_max is not None:
        return (0.0, num_max - 1e-6)
    if comp == ComparisonOp.LE and num_max is not None:
        return (0.0, num_max)
    if comp == ComparisonOp.GT and num_min is not None:
        return (num_min + 1e-6, upper_default)
    if comp == ComparisonOp.GE and num_min is not None:
        return (num_min, upper_default)
    return (0.0, upper_default)


def _price_bounds(p: PricePayload) -> tuple[int, float]:
    if p.comparator == ComparisonOp.RANGE and p.amount_max_vnd is not None:
        return (p.amount_vnd, float(p.amount_max_vnd))
    if p.comparator == ComparisonOp.LT:
        return (1, float(p.amount_vnd - 1))
    if p.comparator == ComparisonOp.LE:
        return (1, float(p.amount_vnd))
    if p.comparator == ComparisonOp.GT:
        return (p.amount_vnd + 1, float("inf"))
    if p.comparator == ComparisonOp.GE:
        return (p.amount_vnd, float("inf"))
    return (p.amount_vnd, float(p.amount_vnd))


def _parse_flash_hours(scope_str: str) -> Optional[tuple[int, int]]:
    """Chuyển `FLASH_WINDOW:HH:MM-HH:MM` (hoặc `HH-HH`) về khoảng phút `[start, end]` trong ngày."""
    if not scope_str.startswith("FLASH_WINDOW:"):
        return None
    raw = scope_str.split(":", 1)[1]
    parts = raw.split("-")
    if len(parts) != 2:
        return None
    parsed: list[int] = []
    for part in parts:
        if ":" in part:
            hm = part.split(":")
            if len(hm) != 2 or not (hm[0].isdigit() and hm[1].isdigit()):
                return None
            parsed.append(int(hm[0]) * 60 + int(hm[1]))
        elif part.isdigit():
            parsed.append(int(part) * 60)
        else:
            return None
    return parsed[0], parsed[1]


@dataclass(frozen=True)
class _SemanticVariantSpec:
    """Định danh ngữ nghĩa bất biến cho biến thể/quy cách chính (`FINAL-02`)."""

    dimension: Optional[MeasurementDimension] = None
    value: Optional[int] = None
    pack_count: Optional[int] = None
    container_type: Optional[str] = None
    fallback_token: Optional[str] = None


def _variant_spec_from_measurement(payload: MeasurementPayload) -> _SemanticVariantSpec:
    return _SemanticVariantSpec(
        dimension=payload.dimension,
        value=payload.value,
        pack_count=payload.pack_count,
        container_type=payload.container_type.lower() if payload.container_type else None,
        fallback_token=payload.variant_label.lower() if payload.variant_label else None,
    )


def _variant_spec_from_label(label: str, *, sku_id: str) -> _SemanticVariantSpec:
    cleaned = normalize_unicode_clean(label).lower()
    assertions = extract_assertions_from_text(
        cleaned,
        target_sku_id=sku_id,
        matchers=(),
        allow_single_sku_default=True,
    )
    meas_payloads = [
        a.payload
        for a in assertions
        if isinstance(a.payload, MeasurementPayload)
        and a.payload.role in (MeasurementRole.NET_PRODUCT_SPEC, MeasurementRole.PACK_QUANTITY)
    ]
    if meas_payloads:
        preferred = next(
            (m for m in meas_payloads if m.role == MeasurementRole.NET_PRODUCT_SPEC),
            meas_payloads[0],
        )
        return _SemanticVariantSpec(
            dimension=preferred.dimension,
            value=preferred.value,
            pack_count=preferred.pack_count,
            container_type=preferred.container_type.lower() if preferred.container_type else None,
            fallback_token=cleaned,
        )
    return _SemanticVariantSpec(fallback_token=cleaned)


def _variant_specs_equivalent(a: _SemanticVariantSpec, b: _SemanticVariantSpec) -> bool:
    """So khớp quy cách/biến thể theo chiều đo, giá trị chuẩn, số gói và vật liệu (`FINAL-02`)."""
    if a.dimension is not None and b.dimension is not None:
        if a.dimension != b.dimension or a.value != b.value:
            return False
        if a.pack_count != b.pack_count:
            if (a.pack_count is not None and b.pack_count is not None) or (
                (a.pack_count is not None and a.pack_count > 1)
                or (b.pack_count is not None and b.pack_count > 1)
            ):
                return False
        if a.container_type and b.container_type and not _containers_compatible(a.container_type, b.container_type):
            return False
        return True
    if (a.dimension is None) != (b.dimension is None):
        return False
    return a.fallback_token is not None and a.fallback_token == b.fallback_token


def _resolve_variant_identity(
    label: Optional[str],
    *,
    sku_id: str,
    valid_variants: tuple[_SemanticVariantSpec, ...],
    primary_variants: tuple[_SemanticVariantSpec, ...],
) -> tuple[Optional[_SemanticVariantSpec], bool]:
    if not label:
        return None, False
    spec = _variant_spec_from_label(label, sku_id=sku_id)
    if any(_variant_specs_equivalent(spec, pv) for pv in primary_variants):
        return None, False
    is_valid = any(_variant_specs_equivalent(spec, vv) for vv in valid_variants)
    return spec, is_valid


def _compare_price_payloads(
    a: PricePayload,
    b: PricePayload,
    *,
    sku_id: str = "",
    valid_variants: tuple[_SemanticVariantSpec, ...] = (),
    primary_variants: tuple[_SemanticVariantSpec, ...] = (),
) -> Optional[_PairVerdict]:
    if a.price_kind == PriceKind.DISCOUNT_AMOUNT or b.price_kind == PriceKind.DISCOUNT_AMOUNT:
        return None

    # Chuẩn hóa: biến thể khớp ngữ nghĩa với quy cách chính của ProductFact được coi là cùng bản chính (`FINAL-02`).
    var_a, valid_a = _resolve_variant_identity(
        a.variant_label, sku_id=sku_id, valid_variants=valid_variants, primary_variants=primary_variants
    )
    var_b, valid_b = _resolve_variant_identity(
        b.variant_label, sku_id=sku_id, valid_variants=valid_variants, primary_variants=primary_variants
    )

    # Phân biệt variant hợp lệ: chỉ cho phép NON_COMPARABLE nếu biến thể khác bản chính nằm trong valid_variants hoặc 2 chunk tự tách variant.
    if var_a is not None and var_b is not None:
        if not _variant_specs_equivalent(var_a, var_b):
            return None
    elif var_a is not None and valid_a and var_b is None:
        return None
    elif var_b is not None and valid_b and var_a is None:
        return None

    if a.price_kind == PriceKind.COMBO_PRICE or b.price_kind == PriceKind.COMBO_PRICE:
        if a.price_kind != b.price_kind or a.pack_quantity != b.pack_quantity:
            return None
        if a.amount_vnd != b.amount_vnd:
            return _PairVerdict(
                status=ConflictStatus.CONFIRMED_CONFLICT,
                explanation=f"Mâu thuẫn giá combo cùng quy cách: {a.amount_vnd:,}đ vs {b.amount_vnd:,}đ.",
            )
        return None

    if a.price_kind == PriceKind.WHOLESALE_PRICE or b.price_kind == PriceKind.WHOLESALE_PRICE:
        if a.price_kind != b.price_kind:
            return None
        if a.amount_vnd != b.amount_vnd:
            return _PairVerdict(
                status=ConflictStatus.CONFIRMED_CONFLICT,
                explanation=f"Mâu thuẫn giá sỉ: {a.amount_vnd:,}đ vs {b.amount_vnd:,}đ.",
            )
        return None

    if (a.price_kind == PriceKind.REGULAR_PRICE) != (b.price_kind == PriceKind.REGULAR_PRICE):
        return None
    if a.price_kind == PriceKind.REGULAR_PRICE and b.price_kind == PriceKind.REGULAR_PRICE:
        if a.amount_vnd != b.amount_vnd:
            return _PairVerdict(
                status=ConflictStatus.CONFIRMED_CONFLICT,
                explanation=f"Mâu thuẫn giá gốc niêm yết: {a.amount_vnd:,}đ vs {b.amount_vnd:,}đ.",
            )
        return None

    # Khuyến mãi có điều kiện ràng buộc (`condition_scope`) vs giá bán chuẩn không điều kiện -> NON_COMPARABLE.
    if (a.condition_scope is None) != (b.condition_scope is None):
        return None

    if a.condition_scope is not None and b.condition_scope is not None and a.condition_scope != b.condition_scope:
        fa = _parse_flash_hours(a.condition_scope)
        fb = _parse_flash_hours(b.condition_scope)
        if fa is not None and fb is not None:
            # Hai khung giờ flash sale tách rời (12h-13h vs 20h-21h) -> NON_COMPARABLE.
            if max(fa[0], fb[0]) >= min(fa[1], fb[1]):
                return None
            # Hai khung giờ có phần giao xác định, cùng giao dịch & điều kiện nhưng giá không tương thích -> CONFIRMED_CONFLICT (`FINAL-04`).
            low_a, high_a = _price_bounds(a)
            low_b, high_b = _price_bounds(b)
            if max(low_a, low_b) > min(high_a, high_b):
                overlap_s, overlap_e = max(fa[0], fb[0]), min(fa[1], fb[1])
                return _PairVerdict(
                    status=ConflictStatus.CONFIRMED_CONFLICT,
                    explanation=(
                        f"Hai khung giờ flash sale có vùng giao xác định {overlap_s // 60:02d}h{overlap_s % 60:02d}-"
                        f"{overlap_e // 60:02d}h{overlap_e % 60:02d} "
                        f"({a.condition_scope} vs {b.condition_scope}) với mức giá mâu thuẫn ({a.amount_vnd:,}đ vs {b.amount_vnd:,}đ)."
                    ),
                )
            return None

        if "POTENTIAL_OVERLAP" in a.condition_scope or "POTENTIAL_OVERLAP" in b.condition_scope:
            low_a, high_a = _price_bounds(a)
            low_b, high_b = _price_bounds(b)
            if max(low_a, low_b) > min(high_a, high_b):
                return _PairVerdict(
                    status=ConflictStatus.UNCERTAIN_AMBIGUOUS,
                    explanation=(
                        f"Điều kiện khuyến mãi có thể chồng lấn ({a.condition_scope} vs {b.condition_scope}) "
                        f"với hai mức giá khác nhau ({a.amount_vnd:,}đ vs {b.amount_vnd:,}đ)."
                    ),
                )
        return None

    # So sánh bằng khoảng/toán tử (`F-04`: Exact 159k vs <160k -> ok; 160k vs <160k -> conflict; 159k vs 150-170k -> ok).
    low_a, high_a = _price_bounds(a)
    low_b, high_b = _price_bounds(b)
    if max(low_a, low_b) > min(high_a, high_b):
        return _PairVerdict(
            status=ConflictStatus.CONFIRMED_CONFLICT,
            explanation=(
                f"Mâu thuẫn giá áp dụng: {a.comparator.value} {a.amount_vnd:,}đ ({a.price_kind.value}) "
                f"vs {b.comparator.value} {b.amount_vnd:,}đ ({b.price_kind.value})."
            ),
        )
    return None


_OUTER_BOX_CONTAINERS: Final[frozenset[str]] = frozenset(
    {"hop", "hộp", "hop_giay", "hop_carton", "hop_thiec"}
)
_INNER_BAG_CONTAINERS: Final[frozenset[str]] = frozenset(
    {"tui", "túi", "tui_zip", "tui_giay", "tui_hut_chan_khong", "tui_bac", "gói", "goi"}
)
_PAPER_BOX_CONTAINERS: Final[frozenset[str]] = frozenset({"hop", "hộp", "hop_giay", "hop_carton"})


def _containers_compatible(c1: Optional[str], c2: Optional[str]) -> bool:
    if c1 is None or c2 is None:
        return True
    s1, s2 = c1.lower(), c2.lower()
    if s1 == s2:
        return True
    if s1 in _PAPER_BOX_CONTAINERS and s2 in _PAPER_BOX_CONTAINERS:
        return True
    if (s1 in _OUTER_BOX_CONTAINERS and s2 in _INNER_BAG_CONTAINERS) or (
        s2 in _OUTER_BOX_CONTAINERS and s1 in _INNER_BAG_CONTAINERS
    ):
        # Hộp ngoài và túi bên trong là hai lớp bao bì cộng tồn hợp lệ (`FINAL-04`).
        return True
    if s1 in ("hop", "hộp") and s2.startswith("hop_"):
        return True
    if s2 in ("hop", "hộp") and s1.startswith("hop_"):
        return True
    if s1 in ("chai", "lọ") and (s2.startswith("chai_") or s2.startswith("lo_")):
        return True
    if s2 in ("chai", "lọ") and (s1.startswith("chai_") or s1.startswith("lo_")):
        return True
    if s1 in ("tui", "túi") and s2.startswith("tui_"):
        return True
    if s2 in ("tui", "túi") and s1.startswith("tui_"):
        return True
    return False


def _compare_measurement_payloads(
    a: MeasurementPayload,
    b: MeasurementPayload,
    *,
    sku_id: str = "",
    valid_variants: tuple[_SemanticVariantSpec, ...] = (),
    primary_variants: tuple[_SemanticVariantSpec, ...] = (),
) -> Optional[_PairVerdict]:
    if a.dimension != b.dimension or a.role != b.role:
        return None
    var_a, valid_a = _resolve_variant_identity(
        a.variant_label, sku_id=sku_id, valid_variants=valid_variants, primary_variants=primary_variants
    )
    var_b, valid_b = _resolve_variant_identity(
        b.variant_label, sku_id=sku_id, valid_variants=valid_variants, primary_variants=primary_variants
    )
    if var_a is not None and var_b is not None:
        if not _variant_specs_equivalent(var_a, var_b):
            return None
    elif var_a is not None and valid_a and var_b is None:
        return None
    elif var_b is not None and valid_b and var_a is None:
        return None

    if a.value != b.value:
        return _PairVerdict(
            status=ConflictStatus.CONFIRMED_CONFLICT,
            explanation=f"Mâu thuẫn định lượng {a.dimension.value} ({a.role.value}): {a.value} vs {b.value}.",
        )
    if a.pack_count is not None and b.pack_count is not None and a.pack_count != b.pack_count:
        return _PairVerdict(
            status=ConflictStatus.CONFIRMED_CONFLICT,
            explanation=(
                f"Cùng tổng định lượng ({a.value}) nhưng mâu thuẫn quy cách số gói/đơn vị đóng gói: "
                f"{a.pack_count} vs {b.pack_count}."
            ),
        )
    if not _containers_compatible(a.container_type, b.container_type):
        return _PairVerdict(
            status=ConflictStatus.CONFIRMED_CONFLICT,
            explanation=f"Mâu thuẫn quy cách bao bì chứa đựng: '{a.container_type}' vs '{b.container_type}'.",
        )
    return None


def _compare_expiry_payloads(a: ExpiryPayload, b: ExpiryPayload) -> Optional[_PairVerdict]:
    if a.batch_id and b.batch_id and a.batch_id != b.batch_id:
        return None
    mixed_batch_specificity = (a.batch_id is None) != (b.batch_id is None)

    if a.anchor == ExpiryAnchor.ABSOLUTE_DATE and b.anchor == ExpiryAnchor.ABSOLUTE_DATE:
        if a.absolute_date_iso != b.absolute_date_iso:
            if mixed_batch_specificity:
                return _PairVerdict(
                    status=ConflictStatus.UNCERTAIN_AMBIGUOUS,
                    explanation=(
                        f"Một nguồn gắn số lô ({a.batch_id or b.batch_id}) và một nguồn không nêu lô "
                        f"({a.absolute_date_iso} vs {b.absolute_date_iso}); không mặc nhiên thuộc cùng lô."
                    ),
                )
            return _PairVerdict(
                status=ConflictStatus.CONFIRMED_CONFLICT,
                explanation=f"Mâu thuẫn hạn sử dụng cố định: {a.absolute_date_iso} vs {b.absolute_date_iso}.",
            )
        return None
    if ExpiryAnchor.ABSOLUTE_DATE in (a.anchor, b.anchor):
        return None

    if (
        a.anchor != ExpiryAnchor.UNSPECIFIED
        and b.anchor != ExpiryAnchor.UNSPECIFIED
        and a.anchor != b.anchor
    ):
        return None

    if a.value_months is not None and b.value_months is not None:
        if a.value_months != b.value_months:
            if mixed_batch_specificity:
                return _PairVerdict(
                    status=ConflictStatus.UNCERTAIN_AMBIGUOUS,
                    explanation=(
                        f"Chênh lệch hạn sử dụng giữa nguồn theo lô ({a.batch_id or b.batch_id}) và nguồn không nêu lô: "
                        f"{a.value_months} tháng vs {b.value_months} tháng."
                    ),
                )
            return _PairVerdict(
                status=ConflictStatus.CONFIRMED_CONFLICT,
                explanation=f"Mâu thuẫn hạn sử dụng: {a.value_months} tháng vs {b.value_months} tháng.",
            )
        return None

    if a.value_days is not None and b.value_days is not None:
        if a.value_days != b.value_days:
            if mixed_batch_specificity:
                return _PairVerdict(
                    status=ConflictStatus.UNCERTAIN_AMBIGUOUS,
                    explanation=(
                        f"Chênh lệch hạn sử dụng giữa nguồn theo lô ({a.batch_id or b.batch_id}) và nguồn không nêu lô: "
                        f"{a.value_days} ngày vs {b.value_days} ngày."
                    ),
                )
            return _PairVerdict(
                status=ConflictStatus.CONFIRMED_CONFLICT,
                explanation=f"Mâu thuẫn hạn sử dụng: {a.value_days} ngày vs {b.value_days} ngày.",
            )
        return None

    days = a.value_days if a.value_days is not None else b.value_days
    months = a.value_months if a.value_months is not None else b.value_months
    if days is not None and months is not None:
        days_dec = Decimal(days)
        low_days = months * Decimal("28")
        high_days = months * Decimal("31")
        if low_days <= days_dec <= high_days:
            return _PairVerdict(
                status=ConflictStatus.UNCERTAIN_AMBIGUOUS,
                explanation=(
                    f"Khác đơn vị ngày/tháng thiếu mốc lịch ({days} ngày vs {months} tháng), "
                    "không mặc nhiên tương đương (cần calendar anchor hoặc quy ước được duyệt)."
                ),
            )
        if mixed_batch_specificity:
            return _PairVerdict(
                status=ConflictStatus.UNCERTAIN_AMBIGUOUS,
                explanation=(
                    f"Chênh lệch hạn sử dụng giữa nguồn theo lô ({a.batch_id or b.batch_id}) và nguồn không nêu lô: "
                    f"{days} ngày vs {months} tháng."
                ),
            )
        return _PairVerdict(
            status=ConflictStatus.CONFIRMED_CONFLICT,
            explanation=f"Mâu thuẫn hạn sử dụng: {days} ngày vs {months} tháng.",
        )
    return None


def _compare_ocop_payloads(a: OcopPayload, b: OcopPayload) -> Optional[_PairVerdict]:
    # 1. Đối chiếu trạng thái và mã chứng nhận chính thức trong EligibilitySnapshot với khẳng định OCOP (`F-10`).
    if a.official_status is not None or b.official_status is not None:
        elig = a if a.official_status is not None else b
        claim = b if elig is a else a
        if claim.official_status is not None:
            return None
        status = (elig.official_status or "").upper()
        if status == "VERIFIED" and claim.stance in (
            OcopAssertionStance.PENDING_OR_UNVERIFIED,
            OcopAssertionStance.DENIED_OR_REVOKED,
        ):
            return _PairVerdict(
                status=ConflictStatus.CONFIRMED_CONFLICT,
                explanation=f"Eligibility đang VERIFIED nhưng nội dung lại khẳng định {claim.stance.value}.",
            )
        if status in ("EXPIRED", "REVOKED", "PENDING", "UNVERIFIED") and claim.stance == OcopAssertionStance.CERTIFIED_CLAIM:
            return _PairVerdict(
                status=ConflictStatus.CONFIRMED_CONFLICT,
                explanation=f"Trạng thái OCOP hiện hành là {status}, trái với khẳng định đã đạt chứng nhận OCOP.",
            )
        if elig.ocop_code and claim.ocop_code and elig.ocop_code.upper() != claim.ocop_code.upper():
            return _PairVerdict(
                status=ConflictStatus.CONFIRMED_CONFLICT,
                explanation=f"Mã chứng nhận OCOP mâu thuẫn với hồ sơ chính thức: '{claim.ocop_code}' vs '{elig.ocop_code}'.",
            )
        if elig.ocop_code and elig.ocop_code.upper().startswith("SYNTH-") and claim.is_synthetic_scope is False:
            return _PairVerdict(
                status=ConflictStatus.CONFIRMED_CONFLICT,
                explanation="Hồ sơ OCOP là mã mô phỏng (SYNTH-*) nhưng nội dung khẳng định chứng nhận thực tế.",
            )
        return None

    # 2. Hai khẳng định cùng stance đối lập, khác số sao, khác mã OCOP hoặc khác cấp độ.
    if a.stance != b.stance:
        if {a.stance, b.stance} & {OcopAssertionStance.CERTIFIED_CLAIM} and {a.stance, b.stance} & {
            OcopAssertionStance.PENDING_OR_UNVERIFIED,
            OcopAssertionStance.DENIED_OR_REVOKED,
        }:
            return _PairVerdict(
                status=ConflictStatus.CONFIRMED_CONFLICT,
                explanation=f"Mâu thuẫn lập trường OCOP giữa các nguồn: {a.stance.value} vs {b.stance.value}.",
            )
    if a.star_rating is not None and b.star_rating is not None and a.star_rating != b.star_rating:
        return _PairVerdict(
            status=ConflictStatus.CONFIRMED_CONFLICT,
            explanation=f"Mâu thuẫn hạng sao OCOP tường minh: {a.star_rating} sao vs {b.star_rating} sao.",
        )
    if a.ocop_code and b.ocop_code and a.ocop_code.upper() != b.ocop_code.upper():
        return _PairVerdict(
            status=ConflictStatus.CONFIRMED_CONFLICT,
            explanation=f"Mâu thuẫn mã chứng nhận OCOP giữa các nguồn: '{a.ocop_code}' vs '{b.ocop_code}'.",
        )
    if a.ocop_level and b.ocop_level and a.ocop_level != b.ocop_level:
        return _PairVerdict(
            status=ConflictStatus.CONFIRMED_CONFLICT,
            explanation=f"Mâu thuẫn cấp chứng nhận OCOP: '{a.ocop_level}' vs '{b.ocop_level}'.",
        )
    return None


def _age_intervals_overlap(a: SafetyPayload, b: SafetyPayload) -> bool:
    a_low, a_high = _bounds_from_comparator(a.comparator, a.numeric_min, a.numeric_max, upper_default=1200.0)
    b_low, b_high = _bounds_from_comparator(b.comparator, b.numeric_min, b.numeric_max, upper_default=1200.0)
    return max(a_low, b_low) <= min(a_high, b_high)


def _compare_safety_payloads(a: SafetyPayload, b: SafetyPayload) -> Optional[_PairVerdict]:
    # Hỗ trợ cross-slot kiểm định Broad Safety Claim vs ràng buộc an toàn nghiêm trọng (`FIX-A04`).
    if a.slot != b.slot:
        broad: Optional[SafetyPayload] = None
        restriction: Optional[SafetyPayload] = None
        if a.slot == SafetySlotKind.BROAD_SAFETY_CLAIM and b.slot in (
            SafetySlotKind.AGE_RESTRICTION,
            SafetySlotKind.ALLERGEN_RESTRICTION,
            SafetySlotKind.PREGNANCY_WARNING,
            SafetySlotKind.DESICCANT_INGESTION,
        ):
            broad, restriction = a, b
        elif b.slot == SafetySlotKind.BROAD_SAFETY_CLAIM and a.slot in (
            SafetySlotKind.AGE_RESTRICTION,
            SafetySlotKind.ALLERGEN_RESTRICTION,
            SafetySlotKind.PREGNANCY_WARNING,
            SafetySlotKind.DESICCANT_INGESTION,
        ):
            broad, restriction = b, a

        if broad is not None and restriction is not None:
            is_restrictive = restriction.stance in (
                SafetyStance.PROHIBITED,
                SafetyStance.CAUTION,
                SafetyStance.CONSULT_DOCTOR,
                SafetyStance.DO_NOT_EAT,
            )
            if is_restrictive:
                if broad.subject == "WHOLE_FAMILY":
                    return _PairVerdict(
                        status=ConflictStatus.UNCERTAIN_AMBIGUOUS,
                        explanation=(
                            f"Tuyên bố rộng '{broad.subject}' có thể gây hiểu nhầm khi sản phẩm có ràng buộc "
                            f"{restriction.slot.value} ({restriction.stance.value})."
                        ),
                    )
                return _PairVerdict(
                    status=ConflictStatus.CONFIRMED_CONFLICT,
                    explanation=(
                        f"Tuyên bố an toàn phổ quát '{broad.subject}' xung đột trực tiếp với ràng buộc "
                        f"{restriction.slot.value} ({restriction.stance.value})."
                    ),
                )
        return None

    # Cùng slot: xử lý theo từng khe an toàn tách biệt (`FIX-A04`, `F-14`, `FINAL-04`).
    def _safety_stance_verdict(slot_label: str) -> Optional[_PairVerdict]:
        stances = {a.stance, b.stance}
        if SafetyStance.ALLOWED in stances and SafetyStance.PROHIBITED in stances:
            # Điều kiện áp dụng khác nhau (vd: khỏe mạnh vs tiểu đường) -> không tự mâu thuẫn.
            if (
                (a.condition_scope or "").startswith("CONDITIONAL")
                or (b.condition_scope or "").startswith("CONDITIONAL")
            ) and a.condition_scope != b.condition_scope:
                return None
            return _PairVerdict(
                status=ConflictStatus.CONFIRMED_CONFLICT,
                explanation=f"Mâu thuẫn {slot_label}: {a.stance.value} vs {b.stance.value}.",
            )
        if SafetyStance.ALLOWED in stances and stances & {
            SafetyStance.CAUTION,
            SafetyStance.CONSULT_DOCTOR,
        }:
            # ALLOWED không tự động mâu thuẫn CAUTION/CONSULT_DOCTOR trừ khi ALLOWED khẳng định không điều kiện/không cần hỏi bác sĩ (`FINAL-04`).
            allowed_item = a if a.stance == SafetyStance.ALLOWED else b
            other_item = b if allowed_item is a else a
            if (
                allowed_item.condition_scope == "UNCONDITIONAL_ALLOWED"
                and not (other_item.condition_scope or "").startswith("CONDITIONAL")
            ):
                return _PairVerdict(
                    status=ConflictStatus.CONFIRMED_CONFLICT,
                    explanation=(
                        f"Khẳng định dùng thoải mái/không điều kiện trái với khuyến cáo "
                        f"{other_item.stance.value} ({slot_label})."
                    ),
                )
            return None
        if stances == {SafetyStance.PROHIBITED, SafetyStance.CONSULT_DOCTOR}:
            return _PairVerdict(
                status=ConflictStatus.UNCERTAIN_AMBIGUOUS,
                explanation=f"Chênh lệch mức độ cảnh báo {slot_label} (không dùng vs tham khảo ý kiến bác sĩ).",
            )
        return None

    if a.slot == SafetySlotKind.AGE_RESTRICTION:
        if not _age_intervals_overlap(a, b):
            return None
        return _safety_stance_verdict("giới hạn độ tuổi")

    if a.slot == SafetySlotKind.INGREDIENT_PRESENCE:
        if a.subject != b.subject:
            return None
        if {a.stance, b.stance} == {SafetyStance.PRESENT, SafetyStance.ABSENT}:
            return _PairVerdict(
                status=ConflictStatus.CONFIRMED_CONFLICT,
                explanation=f"Mâu thuẫn thành phần '{a.subject}': có chứa vs không chứa.",
            )
        return None

    if a.slot == SafetySlotKind.ALLERGEN_RESTRICTION:
        if a.subject != b.subject and "GENERAL" not in (a.subject, b.subject):
            return None
        return _safety_stance_verdict(f"cảnh báo dị ứng '{a.subject}'")

    if a.slot == SafetySlotKind.PREGNANCY_WARNING:
        return _safety_stance_verdict("khuyến cáo thai kỳ/cho con bú")

    if a.slot == SafetySlotKind.DESICCANT_INGESTION:
        if {a.stance, b.stance} == {SafetyStance.DO_NOT_EAT, SafetyStance.EDIBLE}:
            return _PairVerdict(
                status=ConflictStatus.CONFIRMED_CONFLICT,
                explanation="Mâu thuẫn an toàn gói hút ẩm: không được ăn vs ăn được.",
            )
        return None

    if a.slot == SafetySlotKind.STORAGE_TEMPERATURE and a.subject == b.subject:
        if a.subject == "REFRIGERATION":
            if {a.stance, b.stance} == {SafetyStance.FORBIDDEN, SafetyStance.REQUIRED}:
                return _PairVerdict(
                    status=ConflictStatus.CONFIRMED_CONFLICT,
                    explanation="Mâu thuẫn hướng dẫn bảo quản tủ lạnh: không để tủ lạnh vs bảo quản tủ lạnh.",
                )
            return None
        if a.subject == "STORAGE_TEMP_C":
            a_low, a_high = _bounds_from_comparator(a.comparator, a.numeric_min, a.numeric_max, upper_default=200.0)
            b_low, b_high = _bounds_from_comparator(b.comparator, b.numeric_min, b.numeric_max, upper_default=200.0)
            if max(a_low, b_low) > min(a_high, b_high):
                return _PairVerdict(
                    status=ConflictStatus.CONFIRMED_CONFLICT,
                    explanation=f"Mâu thuẫn nhiệt độ bảo quản: [{a_low:g}, {a_high:g}]°C vs [{b_low:g}, {b_high:g}]°C.",
                )
            return None

    if a.slot == SafetySlotKind.BREWING_TEMPERATURE:
        if {a.stance, b.stance} == {SafetyStance.MAX_LIMIT, SafetyStance.RECOMMENDED}:
            lim = a if a.stance == SafetyStance.MAX_LIMIT else b
            rec = b if lim is a else a
            lim_low, lim_high = _bounds_from_comparator(lim.comparator, lim.numeric_min, lim.numeric_max, upper_default=200.0)
            rec_low, rec_high = _bounds_from_comparator(rec.comparator, rec.numeric_min, rec.numeric_max, upper_default=200.0)
            if max(lim_low, rec_low) > min(lim_high, rec_high):
                return _PairVerdict(
                    status=ConflictStatus.CONFIRMED_CONFLICT,
                    explanation=f"Nhiệt độ pha đề xuất ({rec_low:g}-{rec_high:g}°C) vượt ngưỡng giới hạn ({lim.comparator.value} {lim.numeric_max:g}°C).",
                )
            return None
        if a.stance == SafetyStance.RECOMMENDED and b.stance == SafetyStance.RECOMMENDED:
            a_low, a_high = _bounds_from_comparator(a.comparator, a.numeric_min, a.numeric_max, upper_default=200.0)
            b_low, b_high = _bounds_from_comparator(b.comparator, b.numeric_min, b.numeric_max, upper_default=200.0)
            if max(a_low, b_low) > min(a_high, b_high):
                return _PairVerdict(
                    status=ConflictStatus.CONFIRMED_CONFLICT,
                    explanation=f"Nhiệt độ pha khuyến nghị rời nhau: {a_low:g}-{a_high:g}°C vs {b_low:g}-{b_high:g}°C.",
                )
        return None

    if a.slot == SafetySlotKind.DOSAGE:
        if (
            a.unit != b.unit
            or a.period != b.period
            or a.period in (None, "UNSPECIFIED")
            or a.condition_scope != b.condition_scope
        ):
            return None
        a_low, a_high = _bounds_from_comparator(a.comparator, a.numeric_min, a.numeric_max, upper_default=1000.0)
        b_low, b_high = _bounds_from_comparator(b.comparator, b.numeric_min, b.numeric_max, upper_default=1000.0)
        if max(a_low, b_low) > min(a_high, b_high):
            return _PairVerdict(
                status=ConflictStatus.CONFIRMED_CONFLICT,
                explanation=(
                    f"Mâu thuẫn liều lượng ({a.period}): [{a_low:g}-{a_high:g}] {a.unit} "
                    f"vs [{b_low:g}-{b_high:g}] {b.unit}."
                ),
            )
        return None

    if a.slot == SafetySlotKind.USAGE_RESTRICTION and a.subject == b.subject:
        if {a.stance, b.stance} == {SafetyStance.CAUTION, SafetyStance.ALLOWED} or {
            a.stance,
            b.stance,
        } == {SafetyStance.PROHIBITED, SafetyStance.ALLOWED}:
            return _PairVerdict(
                status=ConflictStatus.CONFIRMED_CONFLICT,
                explanation=f"Mâu thuẫn khuyến cáo thời điểm dùng '{a.subject}': {a.stance.value} vs {b.stance.value}.",
            )
        return None

    return None


def _resolve_severity(
    fact_a: NormalizedFact,
    fact_b: NormalizedFact,
    *,
    topic_id: Optional[str],
) -> ConflictSeverity:
    effective_topic_id = topic_id or fact_a.topic_id or fact_b.topic_id
    roles = {fact_a.source_role, fact_b.source_role}

    if fact_a.group == EvidenceConflictGroup.SAFETY_AND_USAGE:
        slots = {
            p.slot
            for p in (fact_a.payload, fact_b.payload)
            if isinstance(p, SafetyPayload)
        }
        if slots & _CRITICAL_SAFETY_SLOTS:
            return ConflictSeverity.SKU_LEVEL
        if isinstance(fact_a.payload, AmbiguousPayload) or isinstance(fact_b.payload, AmbiguousPayload):
            return ConflictSeverity.SKU_LEVEL
        return ConflictSeverity.TOPIC_LEVEL if effective_topic_id else ConflictSeverity.FIELD_LEVEL

    if fact_a.group in (
        EvidenceConflictGroup.PRICE,
        EvidenceConflictGroup.EXPIRY,
        EvidenceConflictGroup.OCOP_CERTIFICATION,
        EvidenceConflictGroup.WEIGHT_SPEC,
    ):
        if SourceRole.TOPIC_UNDER_REVIEW in roles and effective_topic_id:
            return ConflictSeverity.TOPIC_LEVEL
        if (
            fact_a.source_kind == EvidenceSourceKind.PRODUCT_FACT
            or fact_b.source_kind == EvidenceSourceKind.PRODUCT_FACT
            or fact_a.source_kind == EvidenceSourceKind.ELIGIBILITY_SNAPSHOT
            or fact_b.source_kind == EvidenceSourceKind.ELIGIBILITY_SNAPSHOT
            or SourceRole.CANDIDATE_UNDER_REVIEW in roles
        ):
            return ConflictSeverity.SKU_LEVEL
        return ConflictSeverity.TOPIC_LEVEL if effective_topic_id else ConflictSeverity.SKU_LEVEL

    return ConflictSeverity.SKU_LEVEL


# ---------------------------------------------------------------------------
# Main Detector Class (Two-Stage Architecture)
# ---------------------------------------------------------------------------


class EvidenceConflictDetector:
    """Bộ phát hiện mâu thuẫn bằng chứng hai giai đoạn, tất định và fail-closed (`E04-T03`)."""

    RULE_VERSION: Final[str] = "e04-t03-v1"

    def prepare_evidence(
        self,
        evidence_input: EvidenceConflictInput | SkuEvidenceView,
        *,
        evaluation_time: StrictAwareDatetime,
        catalog_entities: tuple[CatalogEntityMetadata, ...] = (),
        trusted_view_metadata: Optional[TrustedViewMetadata] = None,
    ) -> PreparedEvidence:
        """Stage 1: Lọc nguồn hợp lệ theo tenant/SKU/approval/version/validity và chuẩn hóa bất biến."""
        if not isinstance(evaluation_time, datetime) or evaluation_time.tzinfo is None:
            raise UnverifiableEvidenceContextError(
                "evaluation_time bắt buộc phải là datetime có múi giờ (timezone-aware).",
                code="INVALID_EVALUATION_TIME",
            )

        if isinstance(evidence_input, SkuEvidenceView):
            norm_input = EvidenceConflictInput.from_sku_evidence_view(
                evidence_input,
                trusted_metadata=trusted_view_metadata,
            )
        else:
            norm_input = evidence_input

        tenant_id = norm_input.target_tenant_id
        sku_id = norm_input.target_sku_id

        # 1. Xác thực adapter projection (`D1` & `F-02`: kiểm chặt TrustedViewMetadata khi dùng LOSSY_VIEW).
        if norm_input.projection_mode == MetadataProjectionMode.LOSSY_VIEW:
            tm = norm_input.trusted_view_metadata
            if tm is None:
                raise UnverifiableEvidenceContextError(
                    "SkuEvidenceView đã làm mất approval_status và validity window; cần TrustedViewMetadata "
                    "gắn chặt tenant/SKU/digest hoặc bản ghi P05 đầy đủ để kiểm chứng an toàn.",
                    code="LOSSY_PROJECTION_MISSING_METADATA",
                )
            if tm.tenant_id != tenant_id or tm.sku_id != sku_id:
                raise EvidenceScopeMismatchError(
                    "TrustedViewMetadata không khớp tenant_id hoặc sku_id mục tiêu.",
                    code="TRUSTED_METADATA_SCOPE_MISMATCH",
                )
            if tm.snapshot_versions != norm_input.snapshot_versions:
                raise StalePreparedEvidenceError(
                    "TrustedViewMetadata không khớp snapshot_versions hiện tại.",
                    code="TRUSTED_METADATA_VERSION_MISMATCH",
                )
            if norm_input.chunks and not tm.chunks_certified_approved:
                raise UnverifiableEvidenceContextError(
                    "Chunks từ SkuEvidenceView chưa được chứng thực trạng thái APPROVED.",
                    code="LOSSY_PROJECTION_UNVERIFIED_CHUNKS",
                )
            if norm_input.claims and not tm.claims_certified_approved:
                raise UnverifiableEvidenceContextError(
                    "Claims từ SkuEvidenceView chưa được chứng thực trạng thái APPROVED.",
                    code="LOSSY_PROJECTION_UNVERIFIED_CLAIMS",
                )
            if (norm_input.chunks or norm_input.claims) and not tm.chunks_validity_not_applicable_certified:
                raise UnverifiableEvidenceContextError(
                    "Chunks/Claims chưa được chứng thực không có cửa sổ hiệu lực riêng theo contract.",
                    code="LOSSY_PROJECTION_UNVERIFIED_CHUNK_VALIDITY",
                )

        # 2. Xác thực scope của ProductFact và EligibilitySnapshot (tuyệt đối không rò rỉ thông tin tenant lạ).
        fact = norm_input.fact
        elig = norm_input.eligibility
        if fact.tenant_id is None or fact.tenant_id != tenant_id or fact.sku_id != sku_id:
            raise EvidenceScopeMismatchError(
                f"ProductFact không khớp phạm vi SKU mục tiêu '{sku_id}' trong tenant hiện tại.",
                code="FACT_SCOPE_MISMATCH",
            )
        if elig.tenant_id is None or elig.tenant_id != tenant_id or elig.sku_id != sku_id:
            raise EvidenceScopeMismatchError(
                f"EligibilitySnapshot không khớp phạm vi SKU mục tiêu '{sku_id}' trong tenant hiện tại.",
                code="ELIGIBILITY_SCOPE_MISMATCH",
            )
        if fact.approval_kind != ApprovalMetadataKind.EXPLICIT or fact.approval_status != "APPROVED":
            raise UnverifiableEvidenceContextError(
                f"ProductFact của '{sku_id}' chưa ở trạng thái APPROVED hoặc thiếu metadata phê duyệt.",
                code="TARGET_FACT_UNAPPROVED",
            )
        if fact.validity_kind not in (
            ValidityBoundKind.EXPLICIT_BOUNDED,
            ValidityBoundKind.EXPLICIT_UNBOUNDED_END,
        ) or fact.valid_from is None:
            raise UnverifiableEvidenceContextError(
                f"ProductFact của '{sku_id}' thiếu metadata cửa sổ hiệu lực tường minh.",
                code="TARGET_FACT_MISSING_VALIDITY",
            )
        if evaluation_time < fact.valid_from or (fact.valid_until is not None and evaluation_time > fact.valid_until):
            raise UnverifiableEvidenceContextError(
                f"ProductFact của '{sku_id}' ngoài cửa sổ hiệu lực tại {evaluation_time.isoformat()}.",
                code="TARGET_FACT_OUTSIDE_VALIDITY_WINDOW",
            )

        valid_starts: list[datetime] = [fact.valid_from]
        valid_ends: list[datetime] = [fact.valid_until] if fact.valid_until is not None else []
        future_activations: list[datetime] = []

        excluded: list[ExcludedEvidenceRecord] = []
        redacted_foreign_count = 0
        active_chunks: list[EvidenceRecord] = []
        active_claims: list[ClaimRecord] = []
        expected_kv = norm_input.snapshot_versions.knowledge_version

        def _classify_approval(status: Optional[str]) -> Optional[ExclusionReason]:
            upper = (status or "").upper()
            if upper == "APPROVED":
                return None
            if upper == "DRAFT":
                return ExclusionReason.UNAPPROVED_DRAFT
            if upper == "REJECTED":
                return ExclusionReason.REJECTED
            if upper == "SUPERSEDED":
                return ExclusionReason.SUPERSEDED
            if upper in ("REVOKED", "DEPRECATED"):
                return ExclusionReason.REVOKED
            return ExclusionReason.UNAPPROVED_DRAFT

        for ch in norm_input.chunks:
            if ch.tenant_id is None:
                raise UnverifiableEvidenceContextError(
                    "EvidenceRecord thiếu tenant_id tường minh.",
                    code="CHUNK_MISSING_TENANT",
                )
            if ch.tenant_id != tenant_id:
                redacted_foreign_count += 1
                continue
            if ch.sku_id != sku_id:
                excluded.append(
                    ExcludedEvidenceRecord(
                        source_id=f"chunk:{ch.evidence_id}",
                        source_kind=EvidenceSourceKind.EVIDENCE_CHUNK,
                        reason=ExclusionReason.CROSS_SKU,
                    )
                )
                continue
            if ch.approval_kind != ApprovalMetadataKind.EXPLICIT:
                raise UnverifiableEvidenceContextError(
                    f"EvidenceRecord '{ch.evidence_id}' thiếu trạng thái phê duyệt tường minh.",
                    code="CHUNK_MISSING_APPROVAL",
                )
            excl_reason = _classify_approval(ch.approval_status)
            if excl_reason is not None:
                excluded.append(
                    ExcludedEvidenceRecord(
                        source_id=f"chunk:{ch.evidence_id}",
                        source_kind=EvidenceSourceKind.EVIDENCE_CHUNK,
                        reason=excl_reason,
                    )
                )
                continue
            if ch.knowledge_version is None:
                raise UnverifiableEvidenceContextError(
                    f"EvidenceRecord '{ch.evidence_id}' thiếu knowledge_version tường minh.",
                    code="CHUNK_MISSING_VERSION",
                )
            if ch.knowledge_version != expected_kv:
                ver_reason = (
                    ExclusionReason.FUTURE_KNOWLEDGE_VERSION
                    if ch.knowledge_version > expected_kv
                    else ExclusionReason.SUPERSEDED
                )
                excluded.append(
                    ExcludedEvidenceRecord(
                        source_id=f"chunk:{ch.evidence_id}",
                        source_kind=EvidenceSourceKind.EVIDENCE_CHUNK,
                        reason=ver_reason,
                    )
                )
                continue
            if ch.validity_kind == ValidityBoundKind.UNKNOWN_DROPPED_BY_PROJECTION:
                raise UnverifiableEvidenceContextError(
                    f"EvidenceRecord '{ch.evidence_id}' bị rơi metadata cửa sổ hiệu lực.",
                    code="CHUNK_UNKNOWN_VALIDITY",
                )
            if ch.validity_kind in (
                ValidityBoundKind.EXPLICIT_BOUNDED,
                ValidityBoundKind.EXPLICIT_UNBOUNDED_END,
            ):
                if ch.valid_from is not None and evaluation_time < ch.valid_from:
                    future_activations.append(ch.valid_from)
                    excluded.append(
                        ExcludedEvidenceRecord(
                            source_id=f"chunk:{ch.evidence_id}",
                            source_kind=EvidenceSourceKind.EVIDENCE_CHUNK,
                            reason=ExclusionReason.NOT_YET_VALID,
                        )
                    )
                    continue
                if ch.valid_until is not None and evaluation_time > ch.valid_until:
                    excluded.append(
                        ExcludedEvidenceRecord(
                            source_id=f"chunk:{ch.evidence_id}",
                            source_kind=EvidenceSourceKind.EVIDENCE_CHUNK,
                            reason=ExclusionReason.EXPIRED,
                        )
                    )
                    continue
                if ch.valid_from is not None:
                    valid_starts.append(ch.valid_from)
                if ch.valid_until is not None:
                    valid_ends.append(ch.valid_until)
            active_chunks.append(ch)

        for cl in norm_input.claims:
            if cl.tenant_id is None:
                raise UnverifiableEvidenceContextError(
                    "ClaimRecord thiếu tenant_id tường minh.",
                    code="CLAIM_MISSING_TENANT",
                )
            if cl.tenant_id != tenant_id:
                redacted_foreign_count += 1
                continue
            if cl.sku_id != sku_id:
                excluded.append(
                    ExcludedEvidenceRecord(
                        source_id=f"claim:{cl.claim_id}",
                        source_kind=EvidenceSourceKind.CLAIM_REGISTRY,
                        reason=ExclusionReason.CROSS_SKU,
                    )
                )
                continue
            if cl.approval_kind != ApprovalMetadataKind.EXPLICIT:
                raise UnverifiableEvidenceContextError(
                    f"ClaimRecord '{cl.claim_id}' thiếu trạng thái phê duyệt tường minh.",
                    code="CLAIM_MISSING_APPROVAL",
                )
            excl_reason = _classify_approval(cl.approval_status)
            if excl_reason is not None:
                excluded.append(
                    ExcludedEvidenceRecord(
                        source_id=f"claim:{cl.claim_id}",
                        source_kind=EvidenceSourceKind.CLAIM_REGISTRY,
                        reason=excl_reason,
                    )
                )
                continue
            if cl.knowledge_version is None:
                raise UnverifiableEvidenceContextError(
                    f"ClaimRecord '{cl.claim_id}' thiếu knowledge_version tường minh.",
                    code="CLAIM_MISSING_VERSION",
                )
            if cl.knowledge_version != expected_kv:
                ver_reason = (
                    ExclusionReason.FUTURE_KNOWLEDGE_VERSION
                    if cl.knowledge_version > expected_kv
                    else ExclusionReason.SUPERSEDED
                )
                excluded.append(
                    ExcludedEvidenceRecord(
                        source_id=f"claim:{cl.claim_id}",
                        source_kind=EvidenceSourceKind.CLAIM_REGISTRY,
                        reason=ver_reason,
                    )
                )
                continue
            if cl.validity_kind == ValidityBoundKind.UNKNOWN_DROPPED_BY_PROJECTION:
                raise UnverifiableEvidenceContextError(
                    f"ClaimRecord '{cl.claim_id}' bị rơi metadata cửa sổ hiệu lực.",
                    code="CLAIM_UNKNOWN_VALIDITY",
                )
            if cl.validity_kind in (
                ValidityBoundKind.EXPLICIT_BOUNDED,
                ValidityBoundKind.EXPLICIT_UNBOUNDED_END,
            ):
                if cl.valid_from is not None and evaluation_time < cl.valid_from:
                    future_activations.append(cl.valid_from)
                    excluded.append(
                        ExcludedEvidenceRecord(
                            source_id=f"claim:{cl.claim_id}",
                            source_kind=EvidenceSourceKind.CLAIM_REGISTRY,
                            reason=ExclusionReason.NOT_YET_VALID,
                        )
                    )
                    continue
                if cl.valid_until is not None and evaluation_time > cl.valid_until:
                    excluded.append(
                        ExcludedEvidenceRecord(
                            source_id=f"claim:{cl.claim_id}",
                            source_kind=EvidenceSourceKind.CLAIM_REGISTRY,
                            reason=ExclusionReason.EXPIRED,
                        )
                    )
                    continue
                if cl.valid_from is not None:
                    valid_starts.append(cl.valid_from)
                if cl.valid_until is not None:
                    valid_ends.append(cl.valid_until)
            active_claims.append(cl)

        active_chunks.sort(key=lambda c: c.evidence_id)
        active_claims.sort(key=lambda c: c.claim_id)
        excluded.sort(key=lambda item: (item.source_kind.value, item.source_id, item.reason.value))

        # Chỉ giữ catalog thuộc cùng tenant; từ chối catalog trùng sku_id trong cùng tenant.
        tenant_catalog_raw = [ent for ent in catalog_entities if ent.tenant_id == tenant_id]
        seen_cat_skus: set[str] = set()
        for ent in tenant_catalog_raw:
            if ent.sku_id in seen_cat_skus:
                raise EvidenceScopeMismatchError(
                    f"Danh mục chứa sku_id trùng lặp '{ent.sku_id}' trong cùng tenant.",
                    code="DUPLICATE_CATALOG_SKU",
                )
            seen_cat_skus.add(ent.sku_id)

        tenant_catalog = tuple(sorted(tenant_catalog_raw, key=lambda ent: ent.sku_id))
        matchers = build_entity_matchers(
            tenant_id=tenant_id,
            target_sku_id=sku_id,
            target_sku_name=fact.sku_name,
            catalog_entities=tenant_catalog,
        )

        normalized_facts: list[NormalizedFact] = []
        fact_source_id = f"fact:{fact.sku_id}:v{fact.knowledge_version}"
        elig_source_id = f"eligibility:{elig.sku_id}:ov{elig.ocop_version}"

        normalized_facts.append(
            self._build_fact(
                group=EvidenceConflictGroup.PRICE,
                attribute_key="price:current_selling_price",
                entity_id=sku_id,
                entity_binding_status=EntityBindingStatus.EXACT_TARGET,
                source_id=fact_source_id,
                source_kind=EvidenceSourceKind.PRODUCT_FACT,
                source_role=SourceRole.KNOWLEDGE_ASSERTION,
                source_span=f"{fact.price_vnd}đ",
                normalized_value=f"{fact.price_vnd} VND [CURRENT_SELLING_PRICE]",
                payload=PricePayload(
                    amount_vnd=fact.price_vnd,
                    price_kind=PriceKind.CURRENT_SELLING_PRICE,
                ),
                knowledge_version=fact.knowledge_version,
            )
        )
        for assertion in extract_assertions_from_text(
            fact.weight_display,
            target_sku_id=sku_id,
            matchers=matchers,
            allow_single_sku_default=True,
        ):
            if assertion.group == EvidenceConflictGroup.WEIGHT_SPEC:
                normalized_facts.append(
                    self._from_assertion(
                        assertion,
                        source_id=fact_source_id,
                        source_kind=EvidenceSourceKind.PRODUCT_FACT,
                        source_role=SourceRole.KNOWLEDGE_ASSERTION,
                        knowledge_version=fact.knowledge_version,
                    )
                )
        for assertion in extract_assertions_from_text(
            fact.expiry_display,
            target_sku_id=sku_id,
            matchers=matchers,
            allow_single_sku_default=True,
            force_expiry_context=True,
        ):
            if assertion.group == EvidenceConflictGroup.EXPIRY:
                normalized_facts.append(
                    self._from_assertion(
                        assertion,
                        source_id=fact_source_id,
                        source_kind=EvidenceSourceKind.PRODUCT_FACT,
                        source_role=SourceRole.KNOWLEDGE_ASSERTION,
                        knowledge_version=fact.knowledge_version,
                    )
                )
        for fact_text in (fact.storage_instructions, *fact.ingredients):
            for assertion in extract_assertions_from_text(
                fact_text,
                target_sku_id=sku_id,
                matchers=matchers,
                allow_single_sku_default=True,
            ):
                if assertion.group == EvidenceConflictGroup.SAFETY_AND_USAGE:
                    normalized_facts.append(
                        self._from_assertion(
                            assertion,
                            source_id=fact_source_id,
                            source_kind=EvidenceSourceKind.PRODUCT_FACT,
                            source_role=SourceRole.KNOWLEDGE_ASSERTION,
                            knowledge_version=fact.knowledge_version,
                        )
                    )

        elig_stance = (
            OcopAssertionStance.CERTIFIED_CLAIM
            if elig.ocop_status == "VERIFIED"
            else (
                OcopAssertionStance.DENIED_OR_REVOKED
                if elig.ocop_status in ("EXPIRED", "REVOKED")
                else OcopAssertionStance.PENDING_OR_UNVERIFIED
            )
        )
        normalized_facts.append(
            self._build_fact(
                group=EvidenceConflictGroup.OCOP_CERTIFICATION,
                attribute_key="ocop.official_eligibility",
                entity_id=sku_id,
                entity_binding_status=EntityBindingStatus.EXACT_TARGET,
                source_id=elig_source_id,
                source_kind=EvidenceSourceKind.ELIGIBILITY_SNAPSHOT,
                source_role=SourceRole.KNOWLEDGE_ASSERTION,
                source_span=f"ocop_status={elig.ocop_status}",
                normalized_value=f"OCOP_OFFICIAL:{elig.ocop_status}",
                payload=OcopPayload(
                    stance=elig_stance,
                    star_rating=None,
                    official_status=elig.ocop_status,
                    ocop_code=elig.ocop_code,
                ),
                knowledge_version=fact.knowledge_version,
            )
        )

        cross_sku_mismatches: list[CrossSkuChunkMismatch] = []
        for ch in active_chunks:
            chunk_src = f"chunk:{ch.evidence_id}:v{ch.knowledge_version}"
            ch_extracted = extract_assertions_from_text(
                ch.content,
                target_sku_id=sku_id,
                matchers=matchers,
                allow_single_sku_default=True,
            )
            has_target = any(a.entity_binding_status == EntityBindingStatus.EXACT_TARGET for a in ch_extracted)
            other_sku_assertions = [
                a
                for a in ch_extracted
                if a.entity_binding_status == EntityBindingStatus.EXACT_OTHER_SKU and a.entity_id is not None
            ]
            if ch.sku_id == sku_id and other_sku_assertions and not has_target:
                # F-17: Chunk gắn metadata SKU mục tiêu nhưng nội dung chỉ chứa assertions của SKU khác.
                # Tuyệt đối không nâng EXAC_OTHER_SKU thành bằng chứng của SKU mục tiêu, đồng thời ghi nhận mismatch để fail-closed.
                other_skus = tuple(sorted({a.entity_id for a in other_sku_assertions if a.entity_id is not None}))
                cross_sku_mismatches.append(
                    CrossSkuChunkMismatch(
                        chunk_source_id=chunk_src,
                        evidence_id=ch.evidence_id,
                        topic_id=ch.topic_id,
                        other_sku_ids=other_skus,
                        primary_group=other_sku_assertions[0].group,
                    )
                )
            for assertion in ch_extracted:
                normalized_facts.append(
                    self._from_assertion(
                        assertion,
                        source_id=chunk_src,
                        source_kind=EvidenceSourceKind.EVIDENCE_CHUNK,
                        source_role=SourceRole.KNOWLEDGE_ASSERTION,
                        knowledge_version=ch.knowledge_version,
                        topic_id=ch.topic_id,
                    )
                )

        for cl in active_claims:
            if cl.category.upper() == "PROHIBITED":
                continue
            claim_src = f"claim:{cl.claim_id}:v{cl.knowledge_version}"
            extracted = extract_assertions_from_text(
                cl.claim_text,
                target_sku_id=sku_id,
                matchers=matchers,
                allow_single_sku_default=True,
            )
            has_ocop_assertion = any(a.group == EvidenceConflictGroup.OCOP_CERTIFICATION for a in extracted)
            for assertion in extracted:
                normalized_facts.append(
                    self._from_assertion(
                        assertion,
                        source_id=claim_src,
                        source_kind=EvidenceSourceKind.CLAIM_REGISTRY,
                        source_role=SourceRole.KNOWLEDGE_ASSERTION,
                        knowledge_version=cl.knowledge_version,
                        topic_id=cl.topic_id,
                    )
                )
            if cl.requires_ocop_verified and not has_ocop_assertion:
                normalized_facts.append(
                    self._build_fact(
                        group=EvidenceConflictGroup.OCOP_CERTIFICATION,
                        attribute_key="ocop.claim_requires_verified",
                        entity_id=sku_id,
                        entity_binding_status=EntityBindingStatus.EXACT_TARGET,
                        source_id=claim_src,
                        source_kind=EvidenceSourceKind.CLAIM_REGISTRY,
                        source_role=SourceRole.KNOWLEDGE_ASSERTION,
                        source_span="requires_ocop_verified=True",
                        normalized_value="OCOP:CERTIFIED_CLAIM:REQUIRED",
                        payload=OcopPayload(stance=OcopAssertionStance.CERTIFIED_CLAIM),
                        knowledge_version=cl.knowledge_version,
                        topic_id=cl.topic_id,
                    )
                )

        normalized_facts.sort(
            key=lambda nf: (nf.group.value, nf.source_id, nf.attribute_key, nf.normalized_value, nf.fact_id)
        )

        source_fp = compute_evidence_fingerprint(
            norm_input,
            catalog_entities=tenant_catalog,
            rule_version=self.RULE_VERSION,
        )
        catalog_fp = compute_catalog_fingerprint(tenant_catalog, tenant_id=tenant_id)
        active_source_ids = tuple(
            [fact_source_id, elig_source_id]
            + [f"chunk:{c.evidence_id}:v{c.knowledge_version}" for c in active_chunks]
            + [f"claim:{c.claim_id}:v{c.knowledge_version}" for c in active_claims]
        )
        active_chunk_ids = tuple(c.evidence_id for c in active_chunks)
        prepared_id = "prep-" + _canonical_json_sha256(
            {"source_fp": source_fp, "prepared_at": _dt_canonical(evaluation_time)}
        )[:16]

        return PreparedEvidence(
            prepared_id=prepared_id,
            rule_version=self.RULE_VERSION,
            tenant_id=tenant_id,
            sku_id=sku_id,
            sku_name=fact.sku_name,
            snapshot_versions=norm_input.snapshot_versions,
            source_fingerprint=source_fp,
            catalog_fingerprint=catalog_fp,
            prepared_at=evaluation_time,
            validity_intersection_start=max(valid_starts) if valid_starts else None,
            validity_intersection_end=min(valid_ends) if valid_ends else None,
            next_future_activation_at=min(future_activations) if future_activations else None,
            active_source_ids=active_source_ids,
            active_chunk_ids=active_chunk_ids,
            excluded_sources=tuple(excluded),
            redacted_foreign_tenant_count=redacted_foreign_count,
            normalized_facts=tuple(normalized_facts),
            catalog_entities=tenant_catalog,
            cross_sku_mismatched_chunk_ids=tuple(m.evidence_id for m in cross_sku_mismatches),
            cross_sku_chunk_mismatches=tuple(cross_sku_mismatches),
        )

    def detect(
        self,
        prepared: PreparedEvidence,
        *,
        scope: ConflictDetectionScope,
        current_context: CurrentEvidenceContext,
        topic: Optional[StoryTopic] = None,
        candidate: Optional[SpeechCandidate] = None,
    ) -> EvidenceConflictReport:
        """Stage 2 (Report-Only): Từ chối fail-closed nếu còn SKU tham chiếu khác chưa kiểm (`F-01`)."""
        outcome = self.detect_with_diagnostics(
            prepared,
            scope=scope,
            current_context=current_context,
            topic=topic,
            candidate=candidate,
        )
        if outcome.diagnostics.unchecked_referenced_sku_ids:
            raise EvidenceScopeMismatchError(
                "PreparedEvidence đơn-SKU không thể cấp báo cáo đầy đủ cho MULTI_SKU_COMPARE khi còn "
                f"SKU chưa được kiểm tra: {outcome.diagnostics.unchecked_referenced_sku_ids}.",
                code="INCOMPLETE_MULTI_SKU_COVERAGE",
                details=outcome.diagnostics.unchecked_referenced_sku_ids,
                partial_findings=outcome.report.findings,
                partial_outcome=outcome,
            )
        return outcome.report

    def detect_with_diagnostics(
        self,
        prepared: PreparedEvidence,
        *,
        scope: ConflictDetectionScope,
        current_context: CurrentEvidenceContext,
        topic: Optional[StoryTopic] = None,
        candidate: Optional[SpeechCandidate] = None,
    ) -> ConflictDetectionOutcome:
        """Stage 2 kèm companion diagnostics tách bạch nguồn gốc mâu thuẫn và phạm vi đa SKU."""
        self._validate_freshness_and_scope(
            prepared=prepared,
            scope=scope,
            current_context=current_context,
            topic=topic,
            candidate=candidate,
        )

        matchers = build_entity_matchers(
            tenant_id=scope.tenant_id,
            target_sku_id=scope.sku_id,
            target_sku_name=prepared.sku_name,
            catalog_entities=prepared.catalog_entities,
        )
        valid_variants = tuple(
            _variant_spec_from_label(label, sku_id=scope.sku_id)
            for ent in prepared.catalog_entities
            if ent.sku_id == scope.sku_id
            for label in ent.variant_labels
        )
        primary_variants = tuple(
            _variant_spec_from_measurement(f.payload)
            for f in prepared.normalized_facts
            if f.source_kind == EvidenceSourceKind.PRODUCT_FACT
            and f.group == EvidenceConflictGroup.WEIGHT_SPEC
            and isinstance(f.payload, MeasurementPayload)
            and f.payload.role == MeasurementRole.NET_PRODUCT_SPEC
        )

        all_facts: list[NormalizedFact] = list(prepared.normalized_facts)
        checked_skus = (scope.sku_id,)
        unchecked_skus: tuple[str, ...] = ()
        all_referenced_skus_checked = True
        extra_findings_with_origin: list[tuple[EvidenceConflictFinding, ConflictOrigin]] = []

        # F-17: Không âm thầm trả về NO_CONFLICT khi EvidenceChunk gắn metadata SKU mục tiêu nhưng nội dung chỉ nêu SKU khác.
        fact_scope_src = f"fact:{scope.sku_id}:v{prepared.snapshot_versions.knowledge_version}"
        for mismatch in prepared.cross_sku_chunk_mismatches:
            src_a, src_b = sorted((mismatch.chunk_source_id, fact_scope_src))
            eff_topic = scope.topic_id or mismatch.topic_id
            sev = ConflictSeverity.TOPIC_LEVEL if eff_topic else ConflictSeverity.SKU_LEVEL
            norm_chunk = f"CROSS_SKU_CHUNK_CONTENT:{','.join(mismatch.other_sku_ids)}"
            norm_meta = f"CHUNK_METADATA_SKU:{scope.sku_id}"
            norm_a, norm_b = (norm_chunk, norm_meta) if src_a == mismatch.chunk_source_id else (norm_meta, norm_chunk)
            finding = self._make_finding(
                scope=scope,
                topic_id=eff_topic if sev == ConflictSeverity.TOPIC_LEVEL else scope.topic_id,
                group=mismatch.primary_group,
                severity=sev,
                status=ConflictStatus.UNCERTAIN_AMBIGUOUS,
                source_a=src_a,
                source_b=src_b,
                normalized_a=norm_a,
                normalized_b=norm_b,
                explanation=(
                    f"Chunk '{mismatch.evidence_id}' gắn metadata '{scope.sku_id}' nhưng nội dung chỉ chứa khẳng định "
                    f"cho SKU khác ({', '.join(mismatch.other_sku_ids)}); không thể coi là bằng chứng đáng tin cậy của '{scope.sku_id}'."
                ),
            )
            extra_findings_with_origin.append((finding, ConflictOrigin.AMBIGUOUS_ATTRIBUTION))

        if topic is not None:
            topic_src = f"topic:{topic.topic_id}"
            for tp in (topic.title, *topic.talking_points):
                for assertion in extract_assertions_from_text(
                    tp,
                    target_sku_id=scope.sku_id,
                    matchers=matchers,
                    allow_single_sku_default=True,
                ):
                    all_facts.append(
                        self._from_assertion(
                            assertion,
                            source_id=topic_src,
                            source_kind=EvidenceSourceKind.STORY_TOPIC,
                            source_role=SourceRole.TOPIC_UNDER_REVIEW,
                            topic_id=topic.topic_id,
                        )
                    )

        if candidate is not None:
            cand_text_src = f"candidate:{candidate.candidate_id}:text"
            allow_default = candidate.scope_mode == TargetScopeMode.SINGLE_SKU
            cand_assertions = extract_assertions_from_text(
                candidate.text,
                target_sku_id=scope.sku_id,
                matchers=matchers,
                allow_single_sku_default=allow_default,
            )
            for assertion in cand_assertions:
                all_facts.append(
                    self._from_assertion(
                        assertion,
                        source_id=cand_text_src,
                        source_kind=EvidenceSourceKind.SPEECH_CANDIDATE_TEXT,
                        source_role=SourceRole.CANDIDATE_UNDER_REVIEW,
                        topic_id=scope.topic_id,
                    )
                )

            target_binding = next(
                (b for b in candidate.sku_bindings if b.sku_id == scope.sku_id),
                None,
            )
            if target_binding is not None:
                cand_bind_src = f"candidate:{candidate.candidate_id}:binding:{scope.sku_id}"
                if target_binding.stated_price_vnd is not None:
                    all_facts.append(
                        self._build_fact(
                            group=EvidenceConflictGroup.PRICE,
                            attribute_key="price:candidate_stated_price",
                            entity_id=scope.sku_id,
                            entity_binding_status=EntityBindingStatus.EXACT_TARGET,
                            source_id=cand_bind_src,
                            source_kind=EvidenceSourceKind.SPEECH_CANDIDATE_BINDING,
                            source_role=SourceRole.CANDIDATE_UNDER_REVIEW,
                            source_span=f"stated_price_vnd={target_binding.stated_price_vnd}",
                            normalized_value=f"{target_binding.stated_price_vnd} VND [CURRENT_SELLING_PRICE]",
                            payload=PricePayload(
                                amount_vnd=target_binding.stated_price_vnd,
                                price_kind=PriceKind.CURRENT_SELLING_PRICE,
                            ),
                            topic_id=scope.topic_id,
                        )
                    )
                if target_binding.mentions_ocop:
                    all_facts.append(
                        self._build_fact(
                            group=EvidenceConflictGroup.OCOP_CERTIFICATION,
                            attribute_key="ocop.candidate_binding_mention",
                            entity_id=scope.sku_id,
                            entity_binding_status=EntityBindingStatus.EXACT_TARGET,
                            source_id=cand_bind_src,
                            source_kind=EvidenceSourceKind.SPEECH_CANDIDATE_BINDING,
                            source_role=SourceRole.CANDIDATE_UNDER_REVIEW,
                            source_span="mentions_ocop=True",
                            normalized_value="OCOP:CERTIFIED_CLAIM",
                            payload=OcopPayload(stance=OcopAssertionStance.CERTIFIED_CLAIM),
                            topic_id=scope.topic_id,
                        )
                    )
                else:
                    # F-11: Phát hiện mâu thuẫn nội bộ khi mentions_ocop=False nhưng text lại khẳng định OCOP.
                    text_ocop_claims = [
                        a
                        for a in cand_assertions
                        if a.group == EvidenceConflictGroup.OCOP_CERTIFICATION
                        and a.entity_binding_status == EntityBindingStatus.EXACT_TARGET
                        and isinstance(a.payload, OcopPayload)
                        and a.payload.stance == OcopAssertionStance.CERTIFIED_CLAIM
                    ]
                    if text_ocop_claims:
                        finding = self._make_finding(
                            scope=scope,
                            topic_id=scope.topic_id,
                            group=EvidenceConflictGroup.OCOP_CERTIFICATION,
                            severity=ConflictSeverity.SKU_LEVEL,
                            status=ConflictStatus.CONFIRMED_CONFLICT,
                            source_a=cand_bind_src,
                            source_b=cand_text_src,
                            normalized_a="OCOP_BINDING:mentions_ocop=False",
                            normalized_b=text_ocop_claims[0].normalized_value,
                            explanation="Candidate có mentions_ocop=False nhưng lời thoại lại khẳng định chứng nhận OCOP.",
                        )
                        extra_findings_with_origin.append((finding, ConflictOrigin.CANDIDATE_ONLY_CONTRADICTION))

            # F-11 + FINAL-01: Kiểm tra tính tự nhất quán giữa sku_bindings[other_sku].stated_price_vnd và text cho SKU khác,
            # tái sử dụng `_compare_price_payloads` / `_price_bounds` cho comparators & ranges.
            if candidate.scope_mode == TargetScopeMode.MULTI_SKU_COMPARE:
                unchecked_skus = tuple(s for s in candidate.sku_refs if s != scope.sku_id)
                if unchecked_skus:
                    all_referenced_skus_checked = False
                for other_binding in candidate.sku_bindings:
                    if other_binding.sku_id == scope.sku_id or other_binding.stated_price_vnd is None:
                        continue
                    other_bind_src = f"candidate:{candidate.candidate_id}:binding:{other_binding.sku_id}"
                    binding_payload = PricePayload(
                        amount_vnd=other_binding.stated_price_vnd,
                        price_kind=PriceKind.CURRENT_SELLING_PRICE,
                    )
                    other_prices = [
                        a
                        for a in cand_assertions
                        if a.entity_id == other_binding.sku_id
                        and a.entity_binding_status == EntityBindingStatus.EXACT_OTHER_SKU
                        and isinstance(a.payload, PricePayload)
                        and a.payload.price_kind in (PriceKind.CURRENT_SELLING_PRICE, PriceKind.PROMO_PRICE)
                        and a.payload.condition_scope is None
                    ]
                    for op in other_prices:
                        if not isinstance(op.payload, PricePayload):
                            continue
                        verdict = _compare_price_payloads(
                            binding_payload,
                            op.payload,
                            sku_id=other_binding.sku_id,
                        )
                        if verdict is not None:
                            finding = self._make_finding(
                                scope=scope,
                                topic_id=scope.topic_id,
                                group=EvidenceConflictGroup.PRICE,
                                severity=ConflictSeverity.SKU_LEVEL,
                                status=verdict.status,
                                source_a=other_bind_src,
                                source_b=cand_text_src,
                                normalized_a=f"{other_binding.stated_price_vnd} VND [{other_binding.sku_id}]",
                                normalized_b=f"{op.normalized_value} [{other_binding.sku_id}]",
                                explanation=(
                                    f"Lời thoại nêu giá '{other_binding.sku_id}' ({op.normalized_value}) "
                                    f"không tương thích với stated_price_vnd ({other_binding.stated_price_vnd:,}đ) "
                                    f"trong SkuVersionBinding: {verdict.explanation}"
                                ),
                            )
                            extra_findings_with_origin.append((finding, ConflictOrigin.CANDIDATE_ONLY_CONTRADICTION))

                    other_amb_prices = [
                        a
                        for a in cand_assertions
                        if a.entity_id == other_binding.sku_id
                        and a.entity_binding_status == EntityBindingStatus.EXACT_OTHER_SKU
                        and a.group == EvidenceConflictGroup.PRICE
                        and isinstance(a.payload, AmbiguousPayload)
                    ]
                    for oamb in other_amb_prices:
                        finding = self._make_finding(
                            scope=scope,
                            topic_id=scope.topic_id,
                            group=EvidenceConflictGroup.PRICE,
                            severity=ConflictSeverity.SKU_LEVEL,
                            status=ConflictStatus.UNCERTAIN_AMBIGUOUS,
                            source_a=other_bind_src,
                            source_b=cand_text_src,
                            normalized_a=f"{other_binding.stated_price_vnd} VND [{other_binding.sku_id}]",
                            normalized_b=f"{oamb.normalized_value} [{other_binding.sku_id}]",
                            explanation=(
                                f"Lời thoại nêu giá ước lượng/mơ hồ '{oamb.source_span}' cho '{other_binding.sku_id}', "
                                f"chưa thể xác nhận tương đương với stated_price_vnd ({other_binding.stated_price_vnd:,}đ)."
                            ),
                        )
                        extra_findings_with_origin.append((finding, ConflictOrigin.AMBIGUOUS_ATTRIBUTION))

        mentioned_other_skus = tuple(
            sorted(
                {
                    f.entity_id
                    for f in all_facts
                    if f.entity_binding_status == EntityBindingStatus.EXACT_OTHER_SKU and f.entity_id is not None
                }
            )
        )

        findings_with_origin = self._evaluate_all_findings(
            all_facts=all_facts,
            scope=scope,
            valid_variants=valid_variants,
            primary_variants=primary_variants,
            extra_findings=extra_findings_with_origin,
        )

        findings_with_origin.sort(
            key=lambda pair: (
                pair[0].status.value,
                pair[0].severity.value,
                pair[0].group.value,
                pair[0].source_a,
                pair[0].source_b,
                pair[0].finding_id,
            )
        )

        findings = tuple(item[0] for item in findings_with_origin)
        finding_origins = tuple(
            FindingDiagnostic(finding_id=f.finding_id, origin=origin)
            for f, origin in findings_with_origin
        )
        statuses = {f.status for f in findings}
        if ConflictStatus.CONFIRMED_CONFLICT in statuses:
            overall = ConflictStatus.CONFIRMED_CONFLICT
        elif ConflictStatus.UNCERTAIN_AMBIGUOUS in statuses:
            overall = ConflictStatus.UNCERTAIN_AMBIGUOUS
        else:
            overall = ConflictStatus.NO_CONFLICT

        report_id = "ecr-" + _canonical_json_sha256(
            {
                "tenant_id": scope.tenant_id,
                "session_id": scope.session_id,
                "plan_id": scope.plan_id,
                "sku_id": scope.sku_id,
                "topic_id": scope.topic_id,
                "finding_ids": [f.finding_id for f in findings],
                "checked_at": _dt_canonical(current_context.evaluation_time),
            }
        )[:16]

        report = EvidenceConflictReport(
            report_id=report_id,
            tenant_id=scope.tenant_id,
            session_id=scope.session_id,
            plan_id=scope.plan_id,
            sku_id=scope.sku_id,
            topic_id=scope.topic_id,
            overall_status=overall,
            findings=findings,
            checked_at=current_context.evaluation_time,
        )
        diagnostics = ConflictDiagnostics(
            rule_version=self.RULE_VERSION,
            evaluated_at=current_context.evaluation_time,
            excluded_sources=prepared.excluded_sources,
            redacted_foreign_tenant_count=prepared.redacted_foreign_tenant_count,
            finding_origins=finding_origins,
            corpus_has_conflict=any(
                origin == ConflictOrigin.PERSISTENT_CORPUS_CONFLICT
                for _, origin in findings_with_origin
            ),
            checked_sku_ids=checked_skus,
            unchecked_referenced_sku_ids=unchecked_skus,
            mentioned_other_sku_ids=mentioned_other_skus,
            cross_sku_mismatched_chunk_ids=prepared.cross_sku_mismatched_chunk_ids,
            all_referenced_skus_checked=all_referenced_skus_checked,
        )
        return ConflictDetectionOutcome(report=report, diagnostics=diagnostics)

    def detect_raw(
        self,
        evidence_input: EvidenceConflictInput | SkuEvidenceView,
        *,
        scope: ConflictDetectionScope,
        current_context: CurrentEvidenceContext,
        catalog_entities: tuple[CatalogEntityMetadata, ...] = (),
        trusted_view_metadata: Optional[TrustedViewMetadata] = None,
        topic: Optional[StoryTopic] = None,
        candidate: Optional[SpeechCandidate] = None,
    ) -> EvidenceConflictReport:
        """Wrapper tiện lợi tái sử dụng trực tiếp chuỗi `prepare_evidence()` -> `detect()`."""
        prepared = self.prepare_evidence(
            evidence_input,
            evaluation_time=current_context.evaluation_time,
            catalog_entities=catalog_entities,
            trusted_view_metadata=trusted_view_metadata,
        )
        return self.detect(
            prepared,
            scope=scope,
            current_context=current_context,
            topic=topic,
            candidate=candidate,
        )

    def _validate_freshness_and_scope(
        self,
        *,
        prepared: PreparedEvidence,
        scope: ConflictDetectionScope,
        current_context: CurrentEvidenceContext,
        topic: Optional[StoryTopic],
        candidate: Optional[SpeechCandidate],
    ) -> None:
        if prepared.tenant_id != scope.tenant_id or current_context.tenant_id != scope.tenant_id:
            raise EvidenceScopeMismatchError(
                "Tenant scope không khớp giữa PreparedEvidence, CurrentEvidenceContext và ConflictDetectionScope.",
                code="TENANT_SCOPE_MISMATCH",
            )
        if prepared.sku_id != scope.sku_id or current_context.sku_id != scope.sku_id:
            raise EvidenceScopeMismatchError(
                "SKU scope không khớp giữa PreparedEvidence, CurrentEvidenceContext và ConflictDetectionScope.",
                code="SKU_SCOPE_MISMATCH",
            )
        if scope.plan_revision != current_context.plan_revision:
            raise EvidenceScopeMismatchError(
                f"plan_revision lệch hoặc bất đối xứng giữa scope ({scope.plan_revision}) và context ({current_context.plan_revision}).",
                code="PLAN_REVISION_MISMATCH",
            )
        if scope.session_epoch != current_context.session_epoch:
            raise EvidenceScopeMismatchError(
                f"session_epoch lệch hoặc bất đối xứng giữa scope ({scope.session_epoch}) và context ({current_context.session_epoch}).",
                code="SESSION_EPOCH_MISMATCH",
            )

        if prepared.rule_version != self.RULE_VERSION:
            raise StalePreparedEvidenceError(
                f"Rule version drift: prepared='{prepared.rule_version}', detector='{self.RULE_VERSION}'.",
                code="RULE_VERSION_MISMATCH",
            )
        if prepared.snapshot_versions.knowledge_version != current_context.snapshot_versions.knowledge_version:
            raise StalePreparedEvidenceError(
                "knowledge_version đã thay đổi so với PreparedEvidence.",
                code="KNOWLEDGE_VERSION_DRIFT",
            )
        if prepared.snapshot_versions.ocop_version != current_context.snapshot_versions.ocop_version:
            raise StalePreparedEvidenceError(
                "ocop_version đã thay đổi so với PreparedEvidence.",
                code="OCOP_VERSION_DRIFT",
            )
        if prepared.snapshot_versions.rights_version != current_context.snapshot_versions.rights_version:
            raise StalePreparedEvidenceError(
                "rights_version đã thay đổi so với PreparedEvidence.",
                code="RIGHTS_VERSION_DRIFT",
            )
        if prepared.catalog_fingerprint != current_context.current_catalog_fingerprint:
            raise StalePreparedEvidenceError(
                "Catalog/alias fingerprint đã thay đổi so với PreparedEvidence.",
                code="CATALOG_FINGERPRINT_DRIFT",
            )
        if prepared.source_fingerprint != current_context.current_source_fingerprint:
            raise StalePreparedEvidenceError(
                "Source fingerprint đã thay đổi so với PreparedEvidence.",
                code="SOURCE_FINGERPRINT_DRIFT",
            )

        eval_ts = current_context.evaluation_time
        if eval_ts < prepared.prepared_at:
            raise StalePreparedEvidenceError(
                "evaluation_time đứng trước prepared_at của PreparedEvidence (không cho phép dùng ngược thời gian).",
                code="EVALUATION_BEFORE_PREPARATION",
            )
        if prepared.validity_intersection_start is not None and eval_ts < prepared.validity_intersection_start:
            raise StalePreparedEvidenceError(
                "evaluation_time đứng trước giao điểm hiệu lực bắt đầu của bằng chứng.",
                code="BEFORE_VALIDITY_INTERSECTION_START",
            )
        if prepared.validity_intersection_end is not None and eval_ts > prepared.validity_intersection_end:
            raise StalePreparedEvidenceError(
                "PreparedEvidence đã hết hạn hiệu lực tại evaluation_time.",
                code="AFTER_VALIDITY_INTERSECTION_END",
            )
        if prepared.next_future_activation_at is not None and eval_ts >= prepared.next_future_activation_at:
            raise StalePreparedEvidenceError(
                "Có nguồn bằng chứng mới vừa đạt mốc valid_from tại evaluation_time, cần prepare lại.",
                code="FUTURE_EVIDENCE_ACTIVATED",
            )

        if topic is not None:
            if topic.sku_id is not None and topic.sku_id != scope.sku_id:
                raise EvidenceScopeMismatchError(
                    f"StoryTopic '{topic.topic_id}' gắn SKU '{topic.sku_id}' không khớp scope '{scope.sku_id}'.",
                    code="TOPIC_SKU_MISMATCH",
                )
            if scope.topic_id is not None and topic.topic_id != scope.topic_id:
                raise EvidenceScopeMismatchError(
                    f"StoryTopic '{topic.topic_id}' không khớp scope.topic_id='{scope.topic_id}'.",
                    code="TOPIC_ID_MISMATCH",
                )

        if candidate is not None:
            if candidate.tenant_id != scope.tenant_id or candidate.session_id != scope.session_id:
                raise EvidenceScopeMismatchError(
                    "SpeechCandidate không khớp tenant_id hoặc session_id của scope.",
                    code="CANDIDATE_SESSION_OR_TENANT_MISMATCH",
                )
            if (
                (scope.session_epoch is not None and candidate.session_epoch != scope.session_epoch)
                or (
                    current_context.session_epoch is not None
                    and candidate.session_epoch != current_context.session_epoch
                )
            ):
                raise EvidenceScopeMismatchError(
                    f"SpeechCandidate.session_epoch={candidate.session_epoch} lệch với ngữ cảnh phiên.",
                    code="CANDIDATE_SESSION_EPOCH_MISMATCH",
                )
            if candidate.scope_mode not in (TargetScopeMode.SINGLE_SKU, TargetScopeMode.MULTI_SKU_COMPARE):
                raise EvidenceScopeMismatchError(
                    f"Candidate có scope_mode='{candidate.scope_mode.value}' không hợp lệ cho detector đơn-SKU.",
                    code="CANDIDATE_SCOPE_MODE_INCOMPATIBLE",
                )
            if scope.sku_id not in candidate.sku_refs:
                raise EvidenceScopeMismatchError(
                    f"SpeechCandidate không tham chiếu SKU '{scope.sku_id}'.",
                    code="CANDIDATE_SKU_MISMATCH",
                )
            binding = next((b for b in candidate.sku_bindings if b.sku_id == scope.sku_id), None)
            if binding is None:
                raise EvidenceScopeMismatchError(
                    f"SpeechCandidate thiếu SkuVersionBinding cho SKU '{scope.sku_id}'.",
                    code="CANDIDATE_BINDING_MISSING",
                )
            cur_v = current_context.snapshot_versions
            if (
                binding.knowledge_version != cur_v.knowledge_version
                or binding.ocop_version != cur_v.ocop_version
                or binding.rights_version != cur_v.rights_version
            ):
                raise UnverifiableEvidenceContextError(
                    "SkuVersionBinding của SpeechCandidate sử dụng phiên bản cũ so với CurrentEvidenceContext.",
                    code="STALE_CANDIDATE_VERSION_BINDING",
                )
            active_chunks_set = set(prepared.active_chunk_ids)
            unknown_citations = [eid for eid in binding.cited_evidence_ids if eid not in active_chunks_set]
            if unknown_citations:
                raise EvidenceScopeMismatchError(
                    f"SpeechCandidate trích dẫn evidence_id không thuộc tập hợp lệ hiện tại: {unknown_citations}.",
                    code="INCORRECT_OR_STALE_CANDIDATE_CITATION",
                )

    def _evaluate_all_findings(
        self,
        *,
        all_facts: list[NormalizedFact],
        scope: ConflictDetectionScope,
        valid_variants: tuple[_SemanticVariantSpec, ...],
        primary_variants: tuple[_SemanticVariantSpec, ...] = (),
        extra_findings: Sequence[tuple[EvidenceConflictFinding, ConflictOrigin]] = (),
    ) -> list[tuple[EvidenceConflictFinding, ConflictOrigin]]:
        results: list[tuple[EvidenceConflictFinding, ConflictOrigin]] = list(extra_findings)
        seen_keys: set[tuple[str, str, str, str, str]] = {
            (
                f.group.value,
                f.status.value,
                f.source_a,
                f.source_b,
                f"{f.normalized_a}|{f.normalized_b}",
            )
            for f, _ in results
        }

        ambiguous_facts = [
            f
            for f in all_facts
            if f.entity_binding_status == EntityBindingStatus.AMBIGUOUS_ENTITY
            or (
                f.entity_binding_status != EntityBindingStatus.EXACT_OTHER_SKU
                and isinstance(f.payload, AmbiguousPayload)
            )
        ]
        target_facts = [
            f
            for f in all_facts
            if f.entity_binding_status == EntityBindingStatus.EXACT_TARGET
            and not isinstance(f.payload, AmbiguousPayload)
        ]

        # 1. Đánh giá các cặp assertion rõ ràng TRƯỚC để không đánh mất confirmed findings khi gặp mơ hồ đơn nguồn (`F-08`).
        n = len(target_facts)
        for i in range(n):
            fa = target_facts[i]
            for j in range(i + 1, n):
                fb = target_facts[j]
                if fa.group != fb.group:
                    continue
                if fa.source_id == fb.source_id:
                    continue
                if not self._should_compare_roles(fa, fb):
                    continue

                verdict = self._compare_fact_pair(
                    fa,
                    fb,
                    sku_id=scope.sku_id,
                    valid_variants=valid_variants,
                    primary_variants=primary_variants,
                )
                if verdict is None:
                    continue

                src_a, src_b = (fa, fb) if fa.source_id <= fb.source_id else (fb, fa)
                severity = _resolve_severity(src_a, src_b, topic_id=scope.topic_id)
                effective_topic = scope.topic_id or src_a.topic_id or src_b.topic_id
                dedup_key = (
                    src_a.group.value,
                    verdict.status.value,
                    src_a.source_id,
                    src_b.source_id,
                    f"{src_a.normalized_value}|{src_b.normalized_value}",
                )
                if dedup_key in seen_keys:
                    continue
                seen_keys.add(dedup_key)

                origin = self._classify_origin(src_a, src_b)
                finding = self._make_finding(
                    scope=scope,
                    topic_id=effective_topic if severity == ConflictSeverity.TOPIC_LEVEL else scope.topic_id,
                    group=src_a.group,
                    severity=severity,
                    status=verdict.status,
                    source_a=src_a.source_id,
                    source_b=src_b.source_id,
                    normalized_a=src_a.normalized_value,
                    normalized_b=src_b.normalized_value,
                    explanation=verdict.explanation,
                )
                results.append((finding, origin))

        # 2. Xử lý các assertion mơ hồ: ghép với nguồn đối chiếu thật; bảo toàn confirmed findings nếu phải fail-closed (`F-08`).
        unmatched_sources: list[str] = []
        for amb in ambiguous_facts:
            counterpart = self._find_genuine_counterpart(amb, target_facts)
            if counterpart is None:
                unmatched_sources.append(amb.source_id)
                continue
            src_a, src_b = sorted([counterpart, amb], key=lambda item: item.source_id)
            severity = _resolve_severity(src_a, src_b, topic_id=scope.topic_id)
            effective_topic = scope.topic_id or src_a.topic_id or src_b.topic_id
            dedup_key = (
                amb.group.value,
                ConflictStatus.UNCERTAIN_AMBIGUOUS.value,
                src_a.source_id,
                src_b.source_id,
                amb.normalized_value,
            )
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)

            explanation = (
                f"Nội dung tại '{amb.source_id}' không đủ rõ thực thể/cách diễn đạt để xác minh chắc chắn "
                f"với '{counterpart.source_id}': '{amb.source_span}'."
            )
            finding = self._make_finding(
                scope=scope,
                topic_id=effective_topic if severity == ConflictSeverity.TOPIC_LEVEL else scope.topic_id,
                group=amb.group,
                severity=severity,
                status=ConflictStatus.UNCERTAIN_AMBIGUOUS,
                source_a=src_a.source_id,
                source_b=src_b.source_id,
                normalized_a=src_a.normalized_value,
                normalized_b=src_b.normalized_value,
                explanation=explanation,
            )
            results.append((finding, ConflictOrigin.AMBIGUOUS_ATTRIBUTION))

        if unmatched_sources:
            sorted_partial = tuple(
                sorted(
                    (f for f, _ in results),
                    key=lambda item: (
                        item.status.value,
                        item.severity.value,
                        item.group.value,
                        item.source_a,
                        item.source_b,
                        item.finding_id,
                    ),
                )
            )
            raise UnverifiableEvidenceContextError(
                f"Phát hiện mơ hồ đơn nguồn ở {sorted(set(unmatched_sources))} nhưng không có nguồn đối chiếu thứ hai "
                "để lập EvidenceConflictFinding hợp lệ (D2/C-REV-03 fail-closed).",
                code="SINGLE_SOURCE_RELEVANT_AMBIGUITY",
                details=tuple(sorted(set(unmatched_sources))),
                partial_findings=sorted_partial,
            )

        return results

    @staticmethod
    def _find_genuine_counterpart(
        amb: NormalizedFact,
        target_facts: list[NormalizedFact],
    ) -> Optional[NormalizedFact]:
        same_group = [
            f
            for f in target_facts
            if f.group == amb.group
            and f.source_id != amb.source_id
            and f.source_role == SourceRole.KNOWLEDGE_ASSERTION
        ]
        if not same_group:
            return None

        if amb.group == EvidenceConflictGroup.SAFETY_AND_USAGE:
            amb_slot: Optional[SafetySlotKind] = None
            if isinstance(amb.payload, SafetyPayload):
                amb_slot = amb.payload.slot
            elif isinstance(amb.payload, AmbiguousPayload):
                phrase = amb.payload.trigger_phrase.lower()
                if any(k in phrase for k in ("trẻ", "tuổi")):
                    amb_slot = SafetySlotKind.AGE_RESTRICTION
                elif "dị ứng" in phrase:
                    amb_slot = SafetySlotKind.ALLERGEN_RESTRICTION
                elif any(k in phrase for k in ("mang thai", "bà bầu", "con bú")):
                    amb_slot = SafetySlotKind.PREGNANCY_WARNING
                elif "gói hút ẩm" in phrase:
                    amb_slot = SafetySlotKind.DESICCANT_INGESTION
                elif "tủ lạnh" in phrase:
                    amb_slot = SafetySlotKind.STORAGE_TEMPERATURE
                elif any(k in phrase for k in ("mọi lứa tuổi", "ai cũng", "an toàn tuyệt đối")):
                    amb_slot = SafetySlotKind.BROAD_SAFETY_CLAIM
                elif any(k in phrase for k in ("chống chỉ định", "ngộ độc", "quá liều")):
                    # Risk trigger chung chỉ ghép đối chiếu với ràng buộc an toàn nghiêm trọng nếu thực sự có.
                    same_group = [
                        f
                        for f in same_group
                        if isinstance(f.payload, SafetyPayload) and f.payload.slot in _CRITICAL_SAFETY_SLOTS
                    ]
                    amb_slot = None
            if amb_slot is not None:
                same_group = [
                    f
                    for f in same_group
                    if isinstance(f.payload, SafetyPayload)
                    and (
                        f.payload.slot == amb_slot
                        or (
                            amb_slot != SafetySlotKind.BROAD_SAFETY_CLAIM
                            and f.payload.slot == SafetySlotKind.BROAD_SAFETY_CLAIM
                        )
                        or (
                            amb_slot == SafetySlotKind.BROAD_SAFETY_CLAIM
                            and f.payload.slot in _CRITICAL_SAFETY_SLOTS
                        )
                    )
                ]
            elif not any(
                isinstance(amb.payload, AmbiguousPayload)
                and any(k in amb.payload.trigger_phrase.lower() for k in ("chống chỉ định", "ngộ độc", "quá liều"))
                for _ in (0,)
            ):
                same_group = []

        if not same_group:
            return None

        same_group.sort(
            key=lambda f: (
                0
                if f.source_kind in (EvidenceSourceKind.PRODUCT_FACT, EvidenceSourceKind.ELIGIBILITY_SNAPSHOT)
                else 1,
                f.source_id,
            )
        )
        return same_group[0]

    @staticmethod
    def _should_compare_roles(fa: NormalizedFact, fb: NormalizedFact) -> bool:
        roles = {fa.source_role, fb.source_role}
        if SourceRole.KNOWLEDGE_ASSERTION in roles:
            return True
        kinds = {fa.source_kind, fb.source_kind}
        return kinds == {
            EvidenceSourceKind.SPEECH_CANDIDATE_BINDING,
            EvidenceSourceKind.SPEECH_CANDIDATE_TEXT,
        }

    @staticmethod
    def _classify_origin(fa: NormalizedFact, fb: NormalizedFact) -> ConflictOrigin:
        roles = {fa.source_role, fb.source_role}
        if roles == {SourceRole.KNOWLEDGE_ASSERTION}:
            return ConflictOrigin.PERSISTENT_CORPUS_CONFLICT
        if SourceRole.CANDIDATE_UNDER_REVIEW in roles:
            return ConflictOrigin.CANDIDATE_ONLY_CONTRADICTION
        return ConflictOrigin.TOPIC_CONTENT_CONTRADICTION

    @staticmethod
    def _compare_fact_pair(
        fa: NormalizedFact,
        fb: NormalizedFact,
        *,
        sku_id: str = "",
        valid_variants: tuple[_SemanticVariantSpec, ...] = (),
        primary_variants: tuple[_SemanticVariantSpec, ...] = (),
    ) -> Optional[_PairVerdict]:
        pa, pb = fa.payload, fb.payload
        if isinstance(pa, PricePayload) and isinstance(pb, PricePayload):
            return _compare_price_payloads(
                pa,
                pb,
                sku_id=sku_id,
                valid_variants=valid_variants,
                primary_variants=primary_variants,
            )
        if isinstance(pa, MeasurementPayload) and isinstance(pb, MeasurementPayload):
            return _compare_measurement_payloads(
                pa,
                pb,
                sku_id=sku_id,
                valid_variants=valid_variants,
                primary_variants=primary_variants,
            )
        if isinstance(pa, ExpiryPayload) and isinstance(pb, ExpiryPayload):
            return _compare_expiry_payloads(pa, pb)
        if isinstance(pa, OcopPayload) and isinstance(pb, OcopPayload):
            return _compare_ocop_payloads(pa, pb)
        if isinstance(pa, SafetyPayload) and isinstance(pb, SafetyPayload):
            return _compare_safety_payloads(pa, pb)
        return None

    @staticmethod
    def _make_finding(
        *,
        scope: ConflictDetectionScope,
        topic_id: Optional[str],
        group: EvidenceConflictGroup,
        severity: ConflictSeverity,
        status: ConflictStatus,
        source_a: str,
        source_b: str,
        normalized_a: str,
        normalized_b: str,
        explanation: str,
    ) -> EvidenceConflictFinding:
        effective_topic = topic_id
        effective_severity = severity
        if effective_severity == ConflictSeverity.TOPIC_LEVEL and effective_topic is None:
            effective_severity = ConflictSeverity.SKU_LEVEL
        finding_id = "ecf-" + _canonical_json_sha256(
            {
                "tenant_id": scope.tenant_id,
                "session_id": scope.session_id,
                "plan_id": scope.plan_id,
                "sku_id": scope.sku_id,
                "topic_id": effective_topic,
                "group": group.value,
                "severity": effective_severity.value,
                "status": status.value,
                "source_a": source_a,
                "source_b": source_b,
                "normalized_a": normalized_a,
                "normalized_b": normalized_b,
            }
        )[:16]
        return EvidenceConflictFinding(
            finding_id=finding_id,
            tenant_id=scope.tenant_id,
            session_id=scope.session_id,
            plan_id=scope.plan_id,
            sku_id=scope.sku_id,
            topic_id=effective_topic,
            group=group,
            severity=effective_severity,
            status=status,
            source_a=source_a,
            source_b=source_b,
            normalized_a=normalized_a,
            normalized_b=normalized_b,
            explanation=explanation,
        )

    @staticmethod
    def _build_fact(
        *,
        group: EvidenceConflictGroup,
        attribute_key: str,
        entity_id: Optional[str],
        entity_binding_status: EntityBindingStatus,
        source_id: str,
        source_kind: EvidenceSourceKind,
        source_role: SourceRole,
        source_span: str,
        normalized_value: str,
        payload: NormalizedPayload,
        knowledge_version: Optional[int] = None,
        topic_id: Optional[str] = None,
    ) -> NormalizedFact:
        fact_id = "nf-" + _canonical_json_sha256(
            {
                "group": group.value,
                "attribute_key": attribute_key,
                "entity_id": entity_id,
                "binding": entity_binding_status.value,
                "source_id": source_id,
                "source_span": source_span,
                "normalized_value": normalized_value,
            }
        )[:16]
        return NormalizedFact(
            fact_id=fact_id,
            group=group,
            attribute_key=attribute_key,
            entity_id=entity_id,
            entity_binding_status=entity_binding_status,
            source_id=source_id,
            source_kind=source_kind,
            source_role=source_role,
            source_span=source_span,
            normalized_value=normalized_value,
            payload=payload,
            knowledge_version=knowledge_version,
            topic_id=topic_id,
        )

    def _from_assertion(
        self,
        assertion: ExtractedAssertion,
        *,
        source_id: str,
        source_kind: EvidenceSourceKind,
        source_role: SourceRole,
        knowledge_version: Optional[int] = None,
        topic_id: Optional[str] = None,
    ) -> NormalizedFact:
        return self._build_fact(
            group=assertion.group,
            attribute_key=assertion.attribute_key,
            entity_id=assertion.entity_id,
            entity_binding_status=assertion.entity_binding_status,
            source_id=source_id,
            source_kind=source_kind,
            source_role=source_role,
            source_span=assertion.source_span,
            normalized_value=assertion.normalized_value,
            payload=assertion.payload,
            knowledge_version=knowledge_version,
            topic_id=topic_id,
        )


__all__ = [
    "ApprovalMetadataKind",
    "ClaimRecord",
    "ConflictDetectionOutcome",
    "ConflictDetectionScope",
    "ConflictDiagnostics",
    "ConflictOrigin",
    "CurrentEvidenceContext",
    "EligibilityRecord",
    "EvidenceConflictDetectionError",
    "EvidenceConflictDetector",
    "EvidenceConflictInput",
    "EvidenceRecord",
    "EvidenceScopeMismatchError",
    "EvidenceSourceKind",
    "ExclusionReason",
    "ExcludedEvidenceRecord",
    "FactRecord",
    "FindingDiagnostic",
    "MetadataProjectionMode",
    "NormalizedFact",
    "PreparedEvidence",
    "SourceRole",
    "StalePreparedEvidenceError",
    "TrustedViewMetadata",
    "UnverifiableEvidenceContextError",
    "ValidityBoundKind",
    "compute_catalog_fingerprint",
    "compute_evidence_fingerprint",
    "compute_sku_evidence_view_sha256",
]
