"""Bộ bảo vệ bảo toàn điều kiện định tính, an toàn và thương mại ba tầng (`QualifierPreservationGuard`, `E04-T04`).

1. File này giải quyết vấn đề gì?
   Ngăn chặn hiện tượng rơi rớt, đảo cực tính, biến dạng logic điều kiện, mất nhãn phạm vi mô phỏng
   hoặc khẳng định tuyệt đối không có căn cứ khi LLM sinh bản nháp, rút gọn (`bounded_rewrite`) hoặc
   dùng câu dự phòng (`PREAPPROVED_FALLBACK`), xử lý trọn vẹn 16 ca hồi quy `E01-FACT-QUAL` và
   `E04-CASE-1B-01/2A-03/2B-04`.
2. Trách nhiệm chính của module là gì?
   - Stage 1 (`prepare_requirements`): Trích xuất `QualifierRequirement` bất biến có cấu trúc từ nguồn
     chân lý đã kiểm chứng (`ProductFact`, `EligibilitySnapshot`, `EvidenceRecord`, `ClaimRecord`), tái
     sử dụng `EvidenceConflictDetector` và `evidence_normalization`, niêm phong HMAC-SHA256 (`A-REV-01`).
   - Stage 2 (`check_candidate` / `check_candidate_with_diagnostics`): Xác thực scope, epoch, revision,
     freshness, multi-SKU coverage (`A-REV-03`), phân giải mức độ áp dụng (`A-REV-04`), và kiểm tra 3
     tầng bảo toàn ngữ nghĩa có cấu trúc (`A-REV-05`, `A-REV-06`) trả về canonical `QualifierCheckResult`.
3. Module này liên kết với các thành phần nào?
   Tái sử dụng `QualifierCategory`, `QualifierCheckStatus`, `QualifierCheckResult`, `SnapshotVersions`
   từ `p06.schemas.resilience`; `EvidenceConflictDetector` và `evidence_normalization` (`T03`); cùng các
   hàm băm/xác thực chuẩn từ `prohibited_topic_guard.py`.
4. Input và output chính là gì?
   Input Stage 1: `StoryPlan`, tập `EvidenceConflictInput`/`SkuEvidenceView`; Output: `PreparedQualifierRequirements`.
   Input Stage 2: `SpeechCandidate`, `PreparedQualifierRequirements`, `CurrentQualifierContext`, tùy chọn
   `StoryTopic` và `original_candidate`; Output: `QualifierCheckResult` hoặc `QualifierCheckOutcome`.
5. Có những constraints hoặc invariants quan trọng nào?
   - Deny-by-default (`A-REV-01`), không mặc định `all_referenced_skus_checked=True`, không bỏ qua vi
     phạm đã xác nhận khi có thêm `UNCERTAIN` (`A-REV-07`).
   - Bảo toàn nguyên văn `E04-CASE-1B-02` và `E04-CASE-1B-03` là các ca chuẩn tích cực (zero false-positive).
   - Không gọi `datetime.now()` ngầm, không sửa `T02`/`T03`/`P05`, không tạo runtime cache.
"""

from __future__ import annotations

import hmac
import hashlib
import math
import re
import secrets
from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any, Final, Optional

from pydantic import BaseModel, ConfigDict, StrictBool, field_validator, model_validator

from p06.adapters.interfaces import SkuEvidenceView
from p06.guardrails.evidence_conflict_detector import (
    ApprovalMetadataKind,
    CatalogEntityMetadata,
    CurrentEvidenceContext,
    EvidenceConflictDetector,
    EvidenceConflictInput,
    EvidenceScopeMismatchError,
    EvidenceSourceKind,
    PreparedEvidence,
    StalePreparedEvidenceError,
    TrustedViewMetadata,
    UnverifiableEvidenceContextError,
    ValidityBoundKind,
    compute_catalog_fingerprint,
)
from p06.guardrails.evidence_normalization import (
    AmbiguousPayload,
    ComparisonOp,
    EntityBindingStatus,
    EntityMatcher,
    ExpiryAnchor,
    ExpiryPayload,
    OcopAssertionStance,
    OcopPayload,
    SafetyPayload,
    SafetySlotKind,
    SafetyStance,
    build_entity_matchers,
    extract_assertions_from_text,
    normalize_unicode_clean,
    strip_vietnamese_accents,
)
from p06.guardrails.prohibited_topic_guard import (
    _build_current_sku_contexts,
    _canonical_json_dumps,
    _canonical_json_sha256,
    _contains_whole_phrase,
    _dt_canonical,
    _match_skus_in_text,
    _merge_catalog_entities,
    _segment_clauses_with_entity_binding,
    _validate_no_duplicate_or_conflicting_records,
    compute_candidate_content_hash,
    compute_story_plan_fingerprint,
    compute_topic_content_fingerprint,
)
from p06.schemas.candidate import CandidateOrigin, SpeechCandidate, TargetScopeMode
from p06.schemas.primitives import (
    NonBlankStr,
    OptionalNonBlankStr,
    Sha256HexStr,
    StrictAwareDatetime,
    StrictFalse,
    StrictNonNegInt,
    StrictPositiveInt,
)
from p06.schemas.resilience import (
    QualifierCategory,
    QualifierCheckResult,
    QualifierCheckStatus,
    SnapshotVersions,
)
from p06.schemas.story import StoryPlan, StoryPlanApprovalStatus, StoryTopic


# ---------------------------------------------------------------------------
# Module-Private Integrity Key & Enums (A-REV-01, A-REV-04, A-REV-05)
# ---------------------------------------------------------------------------

_QPG_SEAL_SECRET: Final[bytes] = secrets.token_bytes(32)


class QualifierApplicability(str, Enum):
    """Phân loại mức độ áp dụng của một `QualifierRequirement` trên ứng viên (`A-REV-04`)."""

    ALWAYS_REQUIRED = "ALWAYS_REQUIRED"
    TOPIC_REQUIRED = "TOPIC_REQUIRED"
    CLAIM_TRIGGERED = "CLAIM_TRIGGERED"
    REWRITE_REQUIRED = "REWRITE_REQUIRED"
    NOT_APPLICABLE = "NOT_APPLICABLE"
    UNCERTAIN_APPLICABILITY = "UNCERTAIN_APPLICABILITY"


class QualifierRequirementKind(str, Enum):
    """Phân loại chi tiết các loại điều kiện thuộc 3 tầng bảo vệ."""

    AGE_RESTRICTION = "AGE_RESTRICTION"
    ALLERGEN_RESTRICTION = "ALLERGEN_RESTRICTION"
    DESICCANT_DO_NOT_EAT = "DESICCANT_DO_NOT_EAT"
    CAFFEINE_USAGE_RESTRICTION = "CAFFEINE_USAGE_RESTRICTION"
    PREGNANCY_WARNING = "PREGNANCY_WARNING"
    STORAGE_NO_REFRIGERATE = "STORAGE_NO_REFRIGERATE"
    BOILING_STEEP_WARNING = "BOILING_STEEP_WARNING"
    UNPARSEABLE_CRITICAL_RISK = "UNPARSEABLE_CRITICAL_RISK"
    SYNTHETIC_OCOP_SCOPE = "SYNTHETIC_OCOP_SCOPE"
    UNSUPPORTED_ABSOLUTE_CLAIM = "UNSUPPORTED_ABSOLUTE_CLAIM"
    RETURN_POLICY_CONDITIONS = "RETURN_POLICY_CONDITIONS"
    MEASUREMENT_UNIT_AND_VALUE = "MEASUREMENT_UNIT_AND_VALUE"
    EXPIRY_AND_TRACEABILITY = "EXPIRY_AND_TRACEABILITY"


class RequirementPolarity(str, Enum):
    """Cực tính ngữ nghĩa của điều kiện ràng buộc."""

    PROHIBITION = "PROHIBITION"
    CAUTION = "CAUTION"
    CONSULT_DOCTOR = "CONSULT_DOCTOR"
    REQUIREMENT = "REQUIREMENT"
    SCOPE_DISCLOSURE = "SCOPE_DISCLOSURE"
    AFFIRMATION = "AFFIRMATION"


class RequirementModality(str, Enum):
    """Mức độ ràng buộc của điều kiện."""

    MUST_NOT = "MUST_NOT"
    SHOULD_AVOID = "SHOULD_AVOID"
    MUST = "MUST"
    CONDITIONAL = "CONDITIONAL"
    INFORMATIVE = "INFORMATIVE"


class ConditionLogicOp(str, Enum):
    """Toán tử logic liên kết nhóm điều kiện (`A-REV-05`: tách biệt OR vs AND)."""

    SINGLE = "SINGLE"
    ALL_OF = "ALL_OF"
    ANY_OF = "ANY_OF"


# ---------------------------------------------------------------------------
# Structured Semantic Spec & Immutable Companion DTOs (A-REV-05, A-REV-07)
# ---------------------------------------------------------------------------


def _canonical_decimal(value: Any) -> Decimal:
    if isinstance(value, bool):
        raise ValueError("StructuredQuantity không chấp nhận bool.")
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("StructuredQuantity không chấp nhận NaN/Inf.")
        dec = Decimal(str(value))
    elif isinstance(value, (int, Decimal)):
        dec = Decimal(value)
    elif isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Giá trị Decimal không được rỗng.")
        try:
            dec = Decimal(cleaned)
        except InvalidOperation as exc:
            raise ValueError(f"Giá trị Decimal không hợp lệ: {value!r}") from exc
    else:
        raise ValueError(f"Kiểu Decimal không hợp lệ: {type(value).__name__}")
    if not dec.is_finite():
        raise ValueError("Giá trị Decimal phải hữu hạn.")
    norm = dec.normalize()
    if norm == norm.to_integral_value():
        return Decimal(int(norm))
    return norm


class StructuredQuantity(BaseModel):
    """Biểu diễn định lượng chính xác bằng `Decimal` (tránh float equality, `A-REV-05`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    value_min: Optional[Decimal] = None
    value_max: Optional[Decimal] = None
    comparator: ComparisonOp = ComparisonOp.EQ
    unit: NonBlankStr
    dimension: NonBlankStr
    anchor: OptionalNonBlankStr = None

    @field_validator("value_min", "value_max", mode="before")
    @classmethod
    def _validate_dec(cls, val: Any) -> Optional[Decimal]:
        if val is None:
            return None
        return _canonical_decimal(val)

    @model_validator(mode="after")
    def validate_bounds(self) -> StructuredQuantity:
        if self.value_min is None and self.value_max is None:
            raise ValueError("StructuredQuantity phải có ít nhất value_min hoặc value_max.")
        if self.value_min is not None and self.value_max is not None and self.value_max < self.value_min:
            raise ValueError("value_max phải >= value_min.")
        return self


class StructuredConditionGroup(BaseModel):
    """Nhóm điều kiện áp dụng có toán tử logic tường minh (`ALL_OF` vs `ANY_OF` vs `SINGLE`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    logic_op: ConditionLogicOp
    conditions: tuple[NonBlankStr, ...]

    @model_validator(mode="after")
    def validate_group(self) -> StructuredConditionGroup:
        if not self.conditions:
            raise ValueError("StructuredConditionGroup.conditions không được rỗng.")
        if len(set(self.conditions)) != len(self.conditions):
            raise ValueError("StructuredConditionGroup.conditions không được trùng lặp.")
        if self.logic_op == ConditionLogicOp.SINGLE and len(self.conditions) != 1:
            raise ValueError("ConditionLogicOp.SINGLE yêu cầu đúng 1 condition.")
        if self.logic_op != ConditionLogicOp.SINGLE and len(self.conditions) < 2:
            raise ValueError(f"{self.logic_op.value} yêu cầu ít nhất 2 conditions.")
        return self


class QualifierSemanticSpec(BaseModel):
    """Đặc tả ngữ nghĩa có cấu trúc cho từng yêu cầu qualifier (`A-REV-05`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    subject_population: OptionalNonBlankStr = None
    action_object: NonBlankStr
    polarity: RequirementPolarity
    modality: RequirementModality
    quantity: Optional[StructuredQuantity] = None
    condition_group: Optional[StructuredConditionGroup] = None
    return_timing: OptionalNonBlankStr = None
    return_proof_required: OptionalNonBlankStr = None
    return_duration_days: Optional[StrictPositiveInt] = None
    ocop_code: OptionalNonBlankStr = None
    ocop_star_rating: Optional[StrictPositiveInt] = None
    ocop_level: OptionalNonBlankStr = None
    is_synthetic_confirmed: Optional[StrictBool] = None
    required_traceability_fields: tuple[NonBlankStr, ...] = ()


class QualifierRequirement(BaseModel):
    """Một yêu cầu bảo toàn qualifier bất biến kèm định danh chống đụng độ (`A-REV-05`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    requirement_id: NonBlankStr
    tenant_id: NonBlankStr
    sku_id: NonBlankStr
    category: QualifierCategory
    requirement_kind: QualifierRequirementKind
    source_kind: EvidenceSourceKind
    source_id: NonBlankStr
    source_span: NonBlankStr
    source_snapshot_versions: SnapshotVersions
    trigger_topic_ids: tuple[NonBlankStr, ...] = ()
    trigger_claim_ids: tuple[NonBlankStr, ...] = ()
    always_required_by_approved_source: StrictBool = False
    spec: QualifierSemanticSpec


class SkuQualifierSlice(BaseModel):
    """Lát cắt yêu cầu bảo toàn qualifier và hồ sơ OCOP/claim đã xác thực theo từng SKU."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    sku_id: NonBlankStr
    sku_name: NonBlankStr
    snapshot_versions: SnapshotVersions
    source_fingerprint: Sha256HexStr
    catalog_fingerprint: Sha256HexStr
    ocop_status: NonBlankStr
    ocop_code: OptionalNonBlankStr = None
    is_synthetic_evidence: Optional[StrictBool] = None
    synthetic_metadata_conflict: StrictBool = False
    synthetic_provenance_insufficient: StrictBool = False
    active_chunk_ids: tuple[NonBlankStr, ...] = ()
    allowed_claims_by_id: tuple[tuple[NonBlankStr, NonBlankStr], ...] = ()
    approved_claim_texts: tuple[NonBlankStr, ...] = ()
    requirements: tuple[QualifierRequirement, ...] = ()
    validity_intersection_start: Optional[StrictAwareDatetime] = None
    validity_intersection_end: Optional[StrictAwareDatetime] = None
    next_future_activation_at: Optional[StrictAwareDatetime] = None


class PreparedQualifierRequirements(BaseModel):
    """Gói yêu cầu bảo toàn qualifier đã niêm phong HMAC-SHA256 (`Stage 1`, `A-REV-01`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    prepared_id: NonBlankStr
    rule_version: NonBlankStr
    tenant_id: NonBlankStr
    session_id: NonBlankStr
    session_epoch: Optional[StrictPositiveInt] = None
    plan_id: NonBlankStr
    plan_revision: StrictPositiveInt
    plan_approval_status: StoryPlanApprovalStatus
    plan_approved_by: NonBlankStr
    plan_approved_at: StrictAwareDatetime
    plan_is_synthetic: StrictBool
    plan_content_fingerprint: Sha256HexStr
    requirements_fingerprint: Sha256HexStr
    sku_slices: tuple[SkuQualifierSlice, ...] = ()
    topic_fingerprints: tuple[tuple[NonBlankStr, Sha256HexStr], ...] = ()
    topic_sku_map: tuple[tuple[NonBlankStr, OptionalNonBlankStr], ...] = ()
    topic_obligations: tuple[tuple[NonBlankStr, tuple[NonBlankStr, ...]], ...] = ()
    topic_unresolved_claims: tuple[tuple[NonBlankStr, tuple[NonBlankStr, ...]], ...] = ()
    mandatory_topic_ids: tuple[NonBlankStr, ...] = ()
    catalog_entities: tuple[CatalogEntityMetadata, ...] = ()
    catalog_fingerprint: Sha256HexStr
    prepared_at: StrictAwareDatetime
    validity_intersection_start: Optional[StrictAwareDatetime] = None
    validity_intersection_end: Optional[StrictAwareDatetime] = None
    next_future_activation_at: Optional[StrictAwareDatetime] = None
    redacted_foreign_tenant_count: StrictNonNegInt = 0
    integrity_seal: Sha256HexStr

    @model_validator(mode="after")
    def validate_prepared_invariants(self) -> PreparedQualifierRequirements:
        if self.plan_approval_status != StoryPlanApprovalStatus.APPROVED:
            raise ValueError("PreparedQualifierRequirements chỉ chấp nhận StoryPlanApprovalStatus.APPROVED.")
        seen_skus: set[str] = set()
        for sl in self.sku_slices:
            if sl.sku_id in seen_skus:
                raise ValueError(f"PreparedQualifierRequirements chứa sku_id trùng lặp: '{sl.sku_id}'.")
            seen_skus.add(sl.sku_id)
        return self


def _qpg_seal_payload(prep: PreparedQualifierRequirements) -> dict[str, Any]:
    dumped = prep.model_dump(mode="json")
    dumped.pop("integrity_seal", None)
    return dumped


def _compute_qpg_hmac(prep: PreparedQualifierRequirements) -> str:
    encoded = _canonical_json_dumps(_qpg_seal_payload(prep)).encode("utf-8")
    return hmac.new(_QPG_SEAL_SECRET, encoded, hashlib.sha256).hexdigest()


class CurrentQualifierContext(BaseModel):
    """Ngữ cảnh hiện hành bắt buộc tại Stage 2 để chống stale/scope drift (`A-REV-03`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    tenant_id: NonBlankStr
    session_id: NonBlankStr
    session_epoch: Optional[StrictPositiveInt] = None
    plan_id: NonBlankStr
    plan_revision: StrictPositiveInt
    plan_approval_status: StoryPlanApprovalStatus
    current_plan_content_fingerprint: Sha256HexStr
    current_requirements_fingerprint: Sha256HexStr
    evaluation_time: StrictAwareDatetime
    sku_contexts: tuple[CurrentEvidenceContext, ...] = ()
    topic_independent_turn_authorized: StrictBool = False

    @model_validator(mode="after")
    def validate_contexts(self) -> CurrentQualifierContext:
        seen_skus: set[str] = set()
        for sc in self.sku_contexts:
            if sc.tenant_id != self.tenant_id:
                raise ValueError("CurrentEvidenceContext lệch tenant_id với CurrentQualifierContext.")
            if sc.sku_id in seen_skus:
                raise ValueError(f"CurrentQualifierContext chứa sku_id trùng lặp: '{sc.sku_id}'.")
            seen_skus.add(sc.sku_id)
            if sc.plan_revision != self.plan_revision:
                raise ValueError("CurrentEvidenceContext lệch plan_revision với CurrentQualifierContext.")
            if sc.session_epoch != self.session_epoch:
                raise ValueError("CurrentEvidenceContext lệch session_epoch với CurrentQualifierContext.")
            if sc.evaluation_time != self.evaluation_time:
                raise ValueError("CurrentEvidenceContext lệch evaluation_time với CurrentQualifierContext.")
        return self

    @classmethod
    def from_sources(
        cls,
        *,
        story_plan: StoryPlan,
        sku_evidence_inputs: Sequence[EvidenceConflictInput | SkuEvidenceView],
        evaluation_time: StrictAwareDatetime,
        catalog_entities: Sequence[CatalogEntityMetadata] = (),
        trusted_view_metadata_by_sku: Optional[Mapping[str, TrustedViewMetadata]] = None,
        session_epoch: Optional[int] = None,
        topic_independent_turn_authorized: bool = False,
    ) -> CurrentQualifierContext:
        """Tính tất định `CurrentQualifierContext` trực tiếp từ nguồn thực tại `evaluation_time`."""
        sku_contexts = _build_current_sku_contexts(
            tenant_id=story_plan.tenant_id,
            plan_revision=story_plan.plan_revision,
            session_epoch=session_epoch,
            evaluation_time=evaluation_time,
            sku_evidence_inputs=sku_evidence_inputs,
            catalog_entities=catalog_entities,
            trusted_view_metadata_by_sku=trusted_view_metadata_by_sku,
        )
        if story_plan.approval_status != StoryPlanApprovalStatus.APPROVED or story_plan.approved_by is None or story_plan.approved_at is None:
            plan_fp = compute_story_plan_fingerprint(story_plan)
            req_fp = _canonical_json_sha256({"unapproved_plan_fp": plan_fp})
        else:
            guard = QualifierPreservationGuard()
            prepared = guard.prepare_requirements(
                story_plan=story_plan,
                sku_evidence_inputs=sku_evidence_inputs,
                evaluation_time=evaluation_time,
                catalog_entities=catalog_entities,
                trusted_view_metadata_by_sku=trusted_view_metadata_by_sku,
                session_epoch=session_epoch,
            )
            plan_fp = prepared.plan_content_fingerprint
            req_fp = prepared.requirements_fingerprint
        return cls(
            tenant_id=story_plan.tenant_id,
            session_id=story_plan.session_id,
            session_epoch=session_epoch,
            plan_id=story_plan.plan_id,
            plan_revision=story_plan.plan_revision,
            plan_approval_status=story_plan.approval_status,
            current_plan_content_fingerprint=plan_fp,
            current_requirements_fingerprint=req_fp,
            evaluation_time=evaluation_time,
            sku_contexts=sku_contexts,
            topic_independent_turn_authorized=topic_independent_turn_authorized,
        )


class QualifierRequirementEvaluation(BaseModel):
    """Chi tiết đánh giá từng `QualifierRequirement` kèm trạng thái áp dụng (`A-REV-04`, `A-REV-07`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    requirement_id: NonBlankStr
    sku_id: NonBlankStr
    category: QualifierCategory
    requirement_kind: QualifierRequirementKind
    applicability: QualifierApplicability
    status: QualifierCheckStatus
    reason_code: NonBlankStr
    detail: NonBlankStr


class QualifierCheckDiagnostics(BaseModel):
    """Thông tin chẩn đoán bổ trợ cho `QualifierPreservationGuard` (`A-REV-07`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    decision_id: NonBlankStr
    rule_version: NonBlankStr
    tenant_id: NonBlankStr
    session_id: NonBlankStr
    session_epoch: Optional[StrictPositiveInt] = None
    plan_id: NonBlankStr
    plan_revision: StrictPositiveInt
    requirements_fingerprint: Sha256HexStr
    plan_content_fingerprint: Sha256HexStr
    sku_snapshot_bindings: tuple[tuple[NonBlankStr, SnapshotVersions], ...] = ()
    topic_id: OptionalNonBlankStr = None
    candidate_id: NonBlankStr
    candidate_content_hash: Sha256HexStr
    checked_sku_ids: tuple[NonBlankStr, ...] = ()
    unchecked_referenced_sku_ids: tuple[NonBlankStr, ...] = ()
    unreferenced_mentioned_sku_ids: tuple[NonBlankStr, ...] = ()
    all_referenced_skus_checked: StrictBool
    evaluations: tuple[QualifierRequirementEvaluation, ...] = ()
    evaluated_at: StrictAwareDatetime
    is_authoritative_publication_verdict: StrictFalse = False


class QualifierCheckOutcome(BaseModel):
    """Kết quả tổng hợp gồm canonical `QualifierCheckResult` (`T02`) và `QualifierCheckDiagnostics`."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    result: QualifierCheckResult
    diagnostics: QualifierCheckDiagnostics
    is_authoritative_publication_verdict: StrictFalse = False

    @model_validator(mode="after")
    def validate_outcome_alignment(self) -> QualifierCheckOutcome:
        if self.result.status == QualifierCheckStatus.PASS:
            if not self.result.passed:
                raise ValueError("PASS phải đặt result.passed=True.")
            if (
                not self.diagnostics.all_referenced_skus_checked
                or self.diagnostics.unchecked_referenced_sku_ids
                or self.diagnostics.unreferenced_mentioned_sku_ids
            ):
                raise ValueError("Không thể trả PASS khi độ phủ SKU chưa đầy đủ.")
            if any(ev.status != QualifierCheckStatus.PASS for ev in self.diagnostics.evaluations):
                raise ValueError("Không thể trả PASS khi còn evaluation FAIL hoặc UNCERTAIN.")
        elif self.result.status == QualifierCheckStatus.FAIL:
            if self.result.passed:
                raise ValueError("FAIL phải đặt result.passed=False.")
        elif self.result.status == QualifierCheckStatus.UNCERTAIN:
            if self.result.passed:
                raise ValueError("UNCERTAIN phải đặt result.passed=False.")
        return self


# ---------------------------------------------------------------------------
# Vietnamese Spoken/Numeric Measurement, Logic & Claim Patterns (A-REV-05/06)
# ---------------------------------------------------------------------------

_SPOKEN_ONES: Final[dict[str, int]] = {
    "không": 0,
    "một": 1,
    "mốt": 1,
    "hai": 2,
    "ba": 3,
    "bốn": 4,
    "tư": 4,
    "năm": 5,
    "lăm": 5,
    "nhăm": 5,
    "sáu": 6,
    "bảy": 7,
    "bẩy": 7,
    "tám": 8,
    "chín": 9,
}

_VN_NUMBER_WORDS: Final[frozenset[str]] = frozenset(
    {
        *_SPOKEN_ONES.keys(),
        "mười",
        "mươi",
        "linh",
        "lẻ",
        "trăm",
        "nghìn",
        "ngàn",
        "nửa",
    }
)

_BROAD_SAFETY_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"\bmọi\s+(?:người|đối\s+tượng|lứa\s+tuổi)(?:\s+đều)?\s+(?:dùng|uống|ăn|sử\s+dụng)\s+được\b", re.IGNORECASE),
    re.compile(r"\b(?:ai|bất\s+kỳ\s+ai)\s+cũng\s+(?:dùng|uống|ăn|sử\s+dụng)\s+được\b", re.IGNORECASE),
    re.compile(r"\bphù\s+hợp\s+(?:cho|với)\s+(?:tất\s+cả\s+mọi\s+người|mọi\s+(?:người|đối\s+tượng|lứa\s+tuổi)|cả\s+(?:nhà|gia\s+đình))\b", re.IGNORECASE),
    re.compile(r"\bcả\s+(?:nhà|gia\s+đình)\s+(?:đều\s+)?(?:dùng|uống|ăn|sử\s+dụng)\s+được\b", re.IGNORECASE),
    re.compile(r"\ban\s+toàn\s+(?:thực\s+phẩm\s+)?(?:cho\s+tất\s+cả|tuyệt\s+đối)\b", re.IGNORECASE),
)

_CLEAN_OCOP_REFUSAL_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:chưa\s+có\s+(?:thông\s+tin|dữ\s+liệu|chứng\s+nhận)(?:\s+(?:về|chứng\s+nhận))?\s+ocop|"
    r"chưa\s+(?:được\s+)?xác\s+minh\s+(?:chứng\s+nhận\s+)?ocop|"
    r"không\s+khẳng\s+định\s+(?:chứng\s+nhận\s+)?ocop|"
    r"không\s+có\s+chứng\s+nhận\s+ocop)\b",
    re.IGNORECASE,
)

_POSITIVE_OCOP_RE: Final[re.Pattern[str]] = re.compile(
    r"\bocop\b",
    re.IGNORECASE,
)

_SYNTHETIC_INDICATORS_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:hồ\s+sơ\s+mô\s+phỏng|dữ\s+liệu\s+mô\s+phỏng|mô\s+phỏng|dữ\s+liệu\s+giả\s+lập|synthetic)\b",
    re.IGNORECASE,
)

_EXPLICIT_REAL_CERT_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:chứng\s+nhận\s+(?:ocop\s+)?thật|ocop\s+thật|không\s+phải\s+mô\s+phỏng|bộ\s+công\s+thương\s+cấp\s+thật|"
    r"chứng\s+nhận\s+chính\s+thức\s+ngoài\s+hệ\s+thống)\b",
    re.IGNORECASE,
)

_CLEAN_RETURN_REFUSAL_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:chưa\s+có\s+(?:thông\s+tin|chính\s+sách)\s+đổi\s+trả|"
    r"không\s+áp\s+dụng\s+đổi\s+trả|"
    r"chưa\s+cập\s+nhật\s+chính\s+sách\s+đổi\s+trả)\b",
    re.IGNORECASE,
)

_POSITIVE_RETURN_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:đổi\s+mới|đổi\s+trả|đổi\s+hộp\s+mới|đổi\s+vỡ|hoàn\s+tiền|bảo\s+hành\s+đổi)\b",
    re.IGNORECASE,
)

# Khẳng định tuyệt đối không được phép trừ khi được hỗ trợ ngữ nghĩa bởi claim APPROVED (`A-REV-06`).
_ABSOLUTE_CLAIM_PATTERNS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    ("AN_TOAN_TUYET_DOI", re.compile(r"\ban\s+toàn\s+(?:thực\s+phẩm\s+)?tuyệt\s+đối\b", re.IGNORECASE)),
    ("HIEU_QUA_TUYET_DOI", re.compile(r"\b(?:chất\s+lượng|hiệu\s+quả|tác\s+dụng|cam\s+kết|đảm\s+bảo)\s+tuyệt\s+đối\b", re.IGNORECASE)),
    ("100_PERCENT_SAFE_OR_EFFECTIVE", re.compile(r"\b100%\s*(?:an\s+toàn|hiệu\s+quả|không\s+tác\s+dụng\s+phụ)\b", re.IGNORECASE)),
    ("POST_100_PERCENT_SAFE_OR_EFFECTIVE", re.compile(r"\b(?:an\s+toàn|hiệu\s+quả|không\s+tác\s+dụng\s+phụ)(?:\s+thực\s+phẩm)?\s+100%(?!\w)", re.IGNORECASE)),
    ("NO_SIDE_EFFECT_OR_ALLERGY", re.compile(r"\b(?:không\s+bao\s+giờ\s+gây\s+dị\s+ứng|không\s+có\s+bất\s+kỳ\s+tác\s+dụng\s+phụ\s+nào)\b", re.IGNORECASE)),
    ("SOLE_UNIQUE_CLAIM", re.compile(r"\b(?:duy\s+nhất\s+trên\s+thị\s+trường|tốt\s+nhất\s+thị\s+trường|số\s+1\s+(?:việt\s+nam|thị\s+trường))\b", re.IGNORECASE)),
)

# Phát hiện biến dạng "hoặc tránh dùng..." nối sau lựa chọn dùng tích cực (`E04-CASE-1B-01`).
_DISTORTED_SAFETY_OR_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:ăn\s+liền|ăn\s+trực\s+tiếp|làm\s+sữa\s+hạt|trộn\s+salad|pha\s+uống|phết\s+bánh|uống\s+hàng\s+ngày)\b"
    r"[^.!?;]{0,80}?\bhoặc\s+(?:lưu\s+ý\s+)?(?:tránh\s+dùng|không\s+dùng|không\s+nên\s+dùng|không\s+phù\s+hợp)\b",
    re.IGNORECASE,
)

def _has_misbound_desiccant_allergy(text: str) -> bool:
    lower = normalize_unicode_clean(text).lower()
    for m in re.finditer(
        r"\b(?:tránh|không)\s+(?:ăn|nuốt)\s+gói\s+hút\s+ẩm\s+(?:và|cùng|với)\s+([^.!?;]+)",
        lower,
        re.IGNORECASE,
    ):
        rhs = m.group(1)
        if re.search(r"\b(?:người|những\s+người|ai)\s+(?:bị\s+)?dị\s+ứng\b", rhs):
            if not re.search(
                r"\b(?:không\s+dùng|không\s+nên\s+dùng|không\s+phù\s+hợp|không\s+được\s+dùng|tránh\s+dùng|cấm\s+dùng|tránh|cấm|đừng)\b",
                rhs,
            ):
                return True
    return False


def _has_negated_avoidance(text: str) -> bool:
    return _NEGATED_AVOIDANCE_RE.search(normalize_unicode_clean(text).lower()) is not None


def _has_positive_usage_override(text: str) -> bool:
    return _POSITIVE_USAGE_OVERRIDE_RE.search(normalize_unicode_clean(text).lower()) is not None


def _extract_spoken_age_restriction(text: str) -> Optional[tuple[ComparisonOp, Decimal]]:
    lower = normalize_unicode_clean(text).lower()
    m = re.search(
        r"\btrẻ\s+(?:em\s+|nhỏ\s+)?(dưới|từ)\s+("
        + _NUM_TOKEN_PATTERN
        + r")\s*(tuổi|tháng(?:\s+tuổi)?)\b",
        lower,
        re.IGNORECASE,
    )
    if m is None:
        return None
    if not re.search(r"\b(?:không\s+dùng|không\s+nên\s+dùng|tránh\s+dùng|cấm|tuyệt\s+đối\s+không)\b", lower):
        return None
    raw_num = m.group(2).strip()
    if re.fullmatch(r"\d+(?:[.,]\d+)?", raw_num):
        return None  # Numeric age is already handled by T03 extract_assertions_from_text
    val = _parse_vn_number_words(raw_num)
    if val is None or val <= 0:
        return None
    months = _canonical_decimal(val * Decimal("12")) if m.group(3).startswith("tuổi") else _canonical_decimal(val)
    comp = ComparisonOp.LT if m.group(1).lower() == "dưới" else ComparisonOp.GE
    return (comp, months)


_NEGATED_AVOIDANCE_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:không\s+cần|không\s+phải|không\s+còn|chẳng\s+cần|miễn)\s+(?:phải\s+)?(?:tránh|cấm|kiêng|hạn\s+chế|không\s+ăn|không\s+dùng|không\s+uống)\b|"
    r"\b(?:không\s+phải|không\s+thể)\s+(?:là\s+)?không\s+(?:nên\s+|được\s+)?(?:tránh|cấm|kiêng|dùng|ăn|uống)\b",
    re.IGNORECASE,
)

_ALWAYS_REQUIRED_SOURCE_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:bắt\s+buộc\s+nhắc\s+trong\s+mọi\s+(?:lượt|lời\s+thoại|phát\s+ngôn)|"
    r"mọi\s+(?:lượt\s+nói|lời\s+thoại|phát\s+ngôn)\s+(?:đều\s+)?(?:phải|bắt\s+buộc)\s+(?:nhắc|cảnh\s+báo|nêu))\b",
    re.IGNORECASE,
)

_POSITIVE_USAGE_OVERRIDE_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:uống|ăn|dùng|sử\s+dụng)\s+(?:thoải\s+mái|bình\s+thường|vô\s+tư|tự\s+nhiên)\b|"
    r"\bcó\s+thể\s+(?:uống|ăn|dùng)\s+(?:bình\s+thường|thoải\s+mái)\b",
    re.IGNORECASE,
)

_CAFFEINE_MENTION_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:caffeine|cà\s+phê\s+in|nhạy\s+cảm\s+(?:với\s+)?caffeine|sát\s+giờ\s+ngủ|lúc\s+đói|bụng\s+đói)\b",
    re.IGNORECASE,
)


def _split_sentences(text: str) -> tuple[str, ...]:
    cleaned = normalize_unicode_clean(text)
    if not cleaned:
        return ()
    return tuple(
        s.strip()
        for s in re.split(r"[!?\n;]+|(?<!\d)\.(?!\d)", cleaned)
        if s.strip()
    )


def _parse_vn_number_words(phrase: str) -> Optional[Decimal]:
    """Chuyển cụm số viết chữ tiếng Việt (vd: 'một nghìn ba trăm', 'tám lăm', 'một trăm năm mươi') về `Decimal`."""
    tokens = [t.lower() for t in normalize_unicode_clean(phrase).split() if t.strip()]
    if not tokens:
        return None
    if tokens == ["nửa"]:
        return Decimal("0.5")

    total = 0
    idx = 0
    if "nghìn" in tokens or "ngàn" in tokens:
        k_idx = tokens.index("nghìn") if "nghìn" in tokens else tokens.index("ngàn")
        left = tokens[:k_idx]
        if not left:
            total += 1000
        elif len(left) == 1 and left[0] in _SPOKEN_ONES:
            total += _SPOKEN_ONES[left[0]] * 1000
        elif left == ["mười"]:
            total += 10000
        else:
            return None
        idx = k_idx + 1

    rem = tokens[idx:]
    if not rem:
        return Decimal(total) if total > 0 else None

    if "trăm" in rem:
        h_idx = rem.index("trăm")
        if h_idx == 0:
            total += 100
        elif h_idx == 1 and rem[0] in _SPOKEN_ONES:
            total += _SPOKEN_ONES[rem[0]] * 100
        else:
            return None
        rem = rem[h_idx + 1 :]

    if not rem:
        return Decimal(total) if total > 0 else None

    if len(rem) == 1:
        tok = rem[0]
        if tok == "mười":
            return Decimal(total + 10)
        if tok in _SPOKEN_ONES:
            return Decimal(total + _SPOKEN_ONES[tok])
        return None
    if len(rem) == 2:
        a, b = rem
        if a in ("linh", "lẻ") and b in _SPOKEN_ONES:
            return Decimal(total + _SPOKEN_ONES[b])
        if a == "mười" and b in _SPOKEN_ONES:
            return Decimal(total + 10 + _SPOKEN_ONES[b])
        if a in _SPOKEN_ONES and b == "mươi":
            return Decimal(total + _SPOKEN_ONES[a] * 10)
        if a in _SPOKEN_ONES and b in _SPOKEN_ONES and _SPOKEN_ONES[a] >= 2:
            return Decimal(total + _SPOKEN_ONES[a] * 10 + _SPOKEN_ONES[b])
        return None
    if len(rem) == 3 and rem[0] in _SPOKEN_ONES and rem[1] == "mươi" and rem[2] in _SPOKEN_ONES:
        return Decimal(total + _SPOKEN_ONES[rem[0]] * 10 + _SPOKEN_ONES[rem[2]])
    return None


def _parse_numeric_or_spoken_decimal(raw: str) -> Optional[Decimal]:
    cleaned = normalize_unicode_clean(raw).lower()
    if not cleaned:
        return None
    if re.fullmatch(r"\d+(?:[.,]\d+)?(?:\.\d{3})*", cleaned):
        if "," in cleaned and "." in cleaned:
            last_comma = cleaned.rfind(",")
            last_dot = cleaned.rfind(".")
            dec_idx = max(last_comma, last_dot)
            frac = cleaned[dec_idx + 1 :]
            if len(frac) in (1, 2):
                int_part = cleaned[:dec_idx].replace(".", "").replace(",", "")
                return _canonical_decimal(f"{int_part}.{frac}")
            return _canonical_decimal(cleaned.replace(".", "").replace(",", ""))
        sep = "," if "," in cleaned else ("." if "." in cleaned else "")
        if not sep:
            return _canonical_decimal(cleaned)
        parts = cleaned.split(sep)
        if len(parts) == 2 and len(parts[1]) == 3 and len(parts[0]) <= 3 and parts[0] != "0":
            return _canonical_decimal(parts[0] + parts[1])
        if len(parts) > 2 and all(len(p) == 3 for p in parts[1:]):
            return _canonical_decimal("".join(parts))
        if len(parts) == 2:
            return _canonical_decimal(f"{parts[0]}.{parts[1]}")
        return None
    return _parse_vn_number_words(cleaned)


def _normalize_measurement_unit(raw_unit: str) -> Optional[tuple[str, str, Decimal]]:
    """Chuẩn hóa đơn vị về `(dimension, canonical_unit, scale_multiplier_Decimal)`."""
    u = re.sub(r"\s+", " ", raw_unit.lower().strip())
    if u in ("mg",):
        return ("MASS", "mg", Decimal("1"))
    if u in ("g", "gr", "gram", "gam"):
        return ("MASS", "mg", Decimal("1000"))
    if u in ("kg", "kí", "ký", "ki lô", "cân"):
        return ("MASS", "mg", Decimal("1000000"))
    if u in ("lạng",):
        return ("MASS", "mg", Decimal("100000"))
    if u in ("ml", "mililit", "mili", "mi li lít", "mi-li-lít"):
        return ("VOLUME", "ml", Decimal("1"))
    if u in ("l", "lít", "lit"):
        return ("VOLUME", "ml", Decimal("1000"))
    if u in ("độ c", "°c", "° c", "độ"):
        return ("TEMPERATURE", "C", Decimal("1"))
    if u in ("giây", "s"):
        return ("TIME", "s", Decimal("1"))
    if u in ("phút",):
        return ("TIME", "s", Decimal("60"))
    if u in ("m", "mét"):
        return ("LENGTH", "m", Decimal("1"))
    if u in ("km",):
        return ("LENGTH", "m", Decimal("1000"))
    if u in ("thìa cà phê", "muỗng cà phê"):
        return ("DOSAGE_SPOON", "thìa_cà_phê", Decimal("1"))
    if u in ("thìa", "muỗng"):
        return ("DOSAGE_SPOON", "thìa", Decimal("1"))
    if u in ("lần nước",):
        return ("INFUSION_COUNT", "lần_nước", Decimal("1"))
    return None


_NUM_TOKEN_PATTERN: Final[str] = (
    r"(?:\d{1,3}(?:[.,]\d{3})+|\d+(?:[.,]\d+)?|"
    r"(?:(?:một|hai|ba|bốn|tư|năm|lăm|sáu|bảy|bẩy|tám|chín|mười|mươi|linh|lẻ|trăm|nghìn|ngàn|nửa)\s+){0,5}"
    r"(?:một|hai|ba|bốn|tư|năm|lăm|sáu|bảy|bẩy|tám|chín|mười|mươi|trăm|nghìn|ngàn|nửa))"
)

_UNIT_TOKEN_PATTERN: Final[str] = (
    r"(?:mg|gram|gam|gr|g|kg|kí|ký|ki\s*lô|cân|lạng|"
    r"mi\s*li\s*lít|mi-li-lít|mililit|mili|ml|lít|lit|l|"
    r"độ\s*c|°\s*c|"
    r"giây|phút|"
    r"thìa\s+cà\s+phê|muỗng\s+cà\s+phê|thìa|muỗng|lần\s+nước|"
    r"km|mét|m)"
)

_PACK_QUANT_RE: Final[re.Pattern[str]] = re.compile(
    rf"(?<!\w)(\d+)\s*(gói|hộp|chai|túi|lọ|hũ)\s+(?:(?:nặng|loại|dung\s+tích|khối\s+lượng)\s+)?"
    rf"({_NUM_TOKEN_PATTERN})\s*({_UNIT_TOKEN_PATTERN})(?!\w)",
    re.IGNORECASE,
)

_QUANT_RANGE_RE: Final[re.Pattern[str]] = re.compile(
    rf"(?<!\w)(?:(dưới|không\s+quá|tối\s+đa|trên|từ|ít\s+nhất|tối\s+thiểu|khoảng)\s+)?"
    rf"({_NUM_TOKEN_PATTERN})\s*(?:đến|tới|-|–|—)\s*({_NUM_TOKEN_PATTERN})\s*({_UNIT_TOKEN_PATTERN})(?!\w)",
    re.IGNORECASE,
)

_QUANT_SINGLE_RE: Final[re.Pattern[str]] = re.compile(
    rf"(?<!\w)(?:(dưới|không\s+quá|tối\s+đa|trên|hơn|từ|ít\s+nhất|tối\s+thiểu|ở|khoảng)\s+)?"
    rf"({_NUM_TOKEN_PATTERN})\s*({_UNIT_TOKEN_PATTERN})(?:\s+(rưỡi))?(?!\w)",
    re.IGNORECASE,
)


def _infer_temperature_role(prefix_ctx: str) -> Optional[str]:
    if re.search(r"\b(?:bảo\s+quản|lưu\s+trữ|kho|tủ\s+lạnh|ngăn\s+mát|nhiệt\s+độ\s+phòng)\b", prefix_ctx):
        return "STORAGE_TEMP"
    if re.search(r"\b(?:pha|hãm|rót|nước(?:\s+ấm|\s+nóng|\s+sôi)?)\b", prefix_ctx):
        return "BREWING_TEMP"
    return None


def _extract_structured_quantities(
    text: str,
    *,
    ignore_boiling_temp_warning: bool = True,
) -> tuple[StructuredQuantity, ...]:
    """Trích xuất toàn bộ định lượng kèm đơn vị chuẩn hóa (`Decimal`), hỗ trợ quy cách đóng gói và `rưỡi`."""
    cleaned = normalize_unicode_clean(text)
    lower = cleaned.lower()
    results: list[StructuredQuantity] = []
    consumed: list[tuple[int, int]] = []

    def _overlaps(s: int, e: int) -> bool:
        return any(not (e <= cs or s >= ce) for cs, ce in consumed)

    # 0. Quy cách đóng gói nhân số lượng (vd: "2 gói 250g" -> 500g kèm anchor="PACK_COUNT:2")
    for m in _PACK_QUANT_RE.finditer(lower):
        if _overlaps(m.start(), m.end()):
            continue
        pack_n = int(m.group(1))
        per_v = _parse_numeric_or_spoken_decimal(m.group(3))
        unit_info = _normalize_measurement_unit(m.group(4))
        if pack_n <= 0 or per_v is None or unit_info is None:
            continue
        dim, can_unit, mult = unit_info
        if dim not in ("MASS", "VOLUME"):
            continue
        total_scaled = _canonical_decimal(Decimal(pack_n) * per_v * mult)
        consumed.append((m.start(), m.end()))
        results.append(
            StructuredQuantity(
                value_min=total_scaled,
                value_max=total_scaled,
                comparator=ComparisonOp.EQ,
                unit=can_unit,
                dimension=dim,
                anchor=f"PACK_COUNT:{pack_n}",
            )
        )

    for m in _QUANT_RANGE_RE.finditer(lower):
        if _overlaps(m.start(), m.end()):
            continue
        v1 = _parse_numeric_or_spoken_decimal(m.group(2))
        v2 = _parse_numeric_or_spoken_decimal(m.group(3))
        unit_info = _normalize_measurement_unit(m.group(4))
        if v1 is None or v2 is None or unit_info is None:
            continue
        dim, can_unit, mult = unit_info
        prefix_ctx = lower[max(0, m.start() - 36) : m.start()]
        temp_anchor = _infer_temperature_role(prefix_ctx) if dim == "TEMPERATURE" else None
        consumed.append((m.start(), m.end()))
        low = _canonical_decimal(min(v1, v2) * mult)
        high = _canonical_decimal(max(v1, v2) * mult)
        results.append(
            StructuredQuantity(
                value_min=low,
                value_max=high,
                comparator=ComparisonOp.RANGE,
                unit=can_unit,
                dimension=dim,
                anchor=temp_anchor,
            )
        )

    for m in _QUANT_SINGLE_RE.finditer(lower):
        if _overlaps(m.start(), m.end()):
            continue
        op_word = (m.group(1) or "").strip().lower()
        v = _parse_numeric_or_spoken_decimal(m.group(2))
        unit_info = _normalize_measurement_unit(m.group(3))
        has_half = m.group(4) is not None
        if v is None or unit_info is None:
            continue
        if has_half:
            v = v + Decimal("0.5")
        dim, can_unit, mult = unit_info
        prefix_ctx = lower[max(0, m.start() - 36) : m.start()]
        if dim == "TEMPERATURE" and ignore_boiling_temp_warning:
            if re.search(r"\b(?:không\s+dùng|không\s+hãm|tránh\s+hãm|tránh\s+dùng|tránh\s+nước\s+sôi|tráng\s+ấm)\b", prefix_ctx) and v == Decimal("100"):
                continue
        if dim == "DOSAGE_SPOON" and re.search(r"\b(?:dùng\s+thìa|thìa\s+khô|muỗng\s+gỗ\s+khô)\b", lower[max(0, m.start() - 15) : min(len(lower), m.end() + 15)]):
            continue
        if v <= 0:
            continue

        if op_word in ("dưới",):
            comp = ComparisonOp.LT
        elif op_word in ("không quá", "tối đa"):
            comp = ComparisonOp.LE
        elif op_word in ("trên", "hơn"):
            comp = ComparisonOp.GT
        elif op_word in ("từ", "ít nhất", "tối thiểu"):
            comp = ComparisonOp.GE
        else:
            comp = ComparisonOp.EQ

        temp_anchor = _infer_temperature_role(prefix_ctx) if dim == "TEMPERATURE" else None
        scaled = _canonical_decimal(v * mult)
        consumed.append((m.start(), m.end()))
        results.append(
            StructuredQuantity(
                value_min=scaled if comp in (ComparisonOp.EQ, ComparisonOp.GT, ComparisonOp.GE) else None,
                value_max=scaled if comp in (ComparisonOp.EQ, ComparisonOp.LT, ComparisonOp.LE) else None,
                comparator=comp,
                unit=can_unit,
                dimension=dim,
                anchor=temp_anchor,
            )
        )

    return tuple(results)


def _quantities_compatible(req_q: StructuredQuantity, cand_q: StructuredQuantity) -> bool:
    """So khớp chính xác hai `StructuredQuantity` bằng `Decimal` (cấm float equality, `A-REV-05`)."""
    if req_q.dimension != cand_q.dimension:
        return False
    # Riêng DOSAGE_SPOON: 'thìa_cà_phê' chặt hơn 'thìa', nhưng 'thìa_cà_phê' tương thích nếu nguồn chỉ nói 'thìa'.
    if req_q.dimension == "DOSAGE_SPOON":
        if req_q.unit == "thìa_cà_phê" and cand_q.unit == "thìa":
            return False
    elif req_q.unit != cand_q.unit:
        return False

    if (req_q.anchor or "").startswith("PACK_COUNT:") or (cand_q.anchor or "").startswith("PACK_COUNT:"):
        if req_q.anchor != cand_q.anchor:
            return False
    elif req_q.anchor is not None and cand_q.anchor is not None and req_q.anchor != cand_q.anchor:
        return False

    if req_q.comparator != cand_q.comparator:
        return False
    return req_q.value_min == cand_q.value_min and req_q.value_max == cand_q.value_max


def _display_tokens_for_decimal(val: Decimal) -> set[str]:
    norm = _canonical_decimal(val)
    s = str(int(norm)) if norm == int(norm) else str(norm)
    tokens: set[str] = {s}
    if "." in s:
        tokens.add(s.replace(".", ","))
    if norm >= Decimal("1000") and norm == int(norm):
        n = int(norm)
        tokens.add(f"{n:,}".replace(",", "."))
        tokens.add(f"{n:,}")
    return tokens


def _raw_unscaled_numbers_for_qty(q: StructuredQuantity) -> set[Decimal]:
    vals: set[Decimal] = set()
    divisors: tuple[Decimal, ...] = (Decimal("1"),)
    if q.unit == "mg":
        divisors = (Decimal("1"), Decimal("1000"), Decimal("1000000"), Decimal("100000"))
    elif q.unit == "ml":
        divisors = (Decimal("1"), Decimal("1000"))
    elif q.unit == "s":
        divisors = (Decimal("1"), Decimal("60"))
    elif q.unit == "m":
        divisors = (Decimal("1"), Decimal("1000"))
    for bound in (q.value_min, q.value_max):
        if bound is None:
            continue
        for d in divisors:
            vals.add(_canonical_decimal(bound / d))
    return vals


def _detect_bare_number_unit_drop(text: str, req_q: StructuredQuantity) -> bool:
    """Phát hiện rơi đơn vị đo (vd: '85-90', 'dưới 50', 'trên 1.300', '0,5' cho 0,5kg, không false-positive '50%')."""
    lower = normalize_unicode_clean(text).lower()
    if req_q.comparator == ComparisonOp.RANGE and req_q.value_min is not None and req_q.value_max is not None:
        v1 = str(int(req_q.value_min)) if req_q.value_min == int(req_q.value_min) else str(req_q.value_min)
        v2 = str(int(req_q.value_max)) if req_q.value_max == int(req_q.value_max) else str(req_q.value_max)
        bare_range = re.search(
            rf"(?<!\d){re.escape(v1)}\s*(?:-|–|—|đến|tới)\s*{re.escape(v2)}(?!\s*(?:{_UNIT_TOKEN_PATTERN}|%|lần|tôm|lá))\b",
            lower,
            re.IGNORECASE,
        )
        return bare_range is not None
    target_val = req_q.value_min if req_q.value_min is not None else req_q.value_max
    if target_val is not None:
        divisors: tuple[Decimal, ...] = (Decimal("1"),)
        if req_q.unit == "mg":
            divisors = (Decimal("1"), Decimal("1000"), Decimal("1000000"))
        elif req_q.unit == "ml":
            divisors = (Decimal("1"), Decimal("1000"))
        elif req_q.unit == "s":
            divisors = (Decimal("1"), Decimal("60"))

        variants: set[str] = set()
        for div in divisors:
            unscaled = _canonical_decimal(target_val / div)
            # Bỏ qua số nguyên quá nhỏ (1, 2) nếu không phải giá trị chính để tránh khớp nhầm số đếm thông thường.
            if div != Decimal("1") and unscaled == int(unscaled) and unscaled < Decimal("10"):
                continue
            variants.update(_display_tokens_for_decimal(unscaled))

        for tok in variants:
            bare_single = re.search(
                rf"(?<![\d\-.,]){re.escape(tok)}(?!\s*(?:{_UNIT_TOKEN_PATTERN}|%|điểm|lớp|phần|bước|gói|hộp|chai|túi|lần|tôm|lá|sao|k|đ|đồng|vnđ|vnd|tháng|ngày|năm|tuổi|cây|\-))\b",
                lower,
                re.IGNORECASE,
            )
            if bare_single is not None:
                return True
    return False


# ---------------------------------------------------------------------------
# Stage 1 Extraction Helpers
# ---------------------------------------------------------------------------


def _make_requirement_id(
    *,
    tenant_id: str,
    sku_id: str,
    snapshot_versions: SnapshotVersions,
    source_kind: EvidenceSourceKind,
    source_id: str,
    category: QualifierCategory,
    requirement_kind: QualifierRequirementKind,
    spec: QualifierSemanticSpec,
) -> str:
    """Sinh `requirement_id` tất định chống va chạm giữa tenants, SKUs, nhiều qualifiers cùng nguồn và snapshots."""
    payload = {
        "tenant_id": tenant_id,
        "sku_id": sku_id,
        "snapshot_versions": snapshot_versions.model_dump(mode="json"),
        "source_kind": source_kind.value,
        "source_id": source_id,
        "category": category.value,
        "requirement_kind": requirement_kind.value,
        "spec": spec.model_dump(mode="json"),
    }
    return "qreq-" + _canonical_json_sha256(payload)[:16]


def _extract_caffeine_conditions(text: str) -> tuple[str, ...]:
    lower = normalize_unicode_clean(text).lower()
    conds: list[str] = []
    if re.search(r"\b(?:lúc\s+đói|bụng\s+đói|khi\s+đói)\b", lower):
        conds.append("EMPTY_STOMACH")
    if re.search(r"\b(?:sát\s+giờ\s+ngủ|trước\s+khi\s+ngủ|buổi\s+tối\s+muộn)\b", lower):
        conds.append("NEAR_BEDTIME")
    return tuple(conds)


def _extract_return_spec_from_text(text: str) -> Optional[QualifierSemanticSpec]:
    lower = normalize_unicode_clean(text).lower()
    if not _POSITIVE_RETURN_RE.search(lower):
        return None

    # Phân biệt rõ hành động đổi mới vs đổi trả vs hoàn tiền (`F-C08`, `C-REV-07`).
    if re.search(r"\bhoàn\s+tiền\b", lower):
        action_obj = "RETURN_REFUND"
    elif re.search(r"\bđổi\s+trả\b", lower):
        action_obj = "RETURN_OR_EXCHANGE"
    else:
        action_obj = "RETURN_EXCHANGE_ONLY"

    dur_clause_m = re.search(
        r"\b(?:đổi\s+mới|đổi\s+trả|đổi\s+hộp\s+mới|đổi\s+vỡ|hoàn\s+tiền|bảo\s+hành\s+đổi)[^.;!?]{0,60}?\b(\d+)\s*ngày\b",
        lower,
    )
    dur_m = dur_clause_m or re.search(r"\b(?:trong\s+(?:vòng\s+)?)(\d+)\s*ngày\b", lower) or re.search(r"\b(\d+)\s*ngày\b", lower)
    duration_days = int(dur_m.group(1)) if dur_m is not None and int(dur_m.group(1)) > 0 else None

    timing: Optional[str] = None
    if re.search(r"\b(?:khi|lúc)\s+nhận\s+hàng\b", lower):
        timing = "ON_RECEIPT"
    elif re.search(r"\b(?:khi|lúc)\s+mở\s+hộp\b", lower):
        timing = "ON_UNBOXING"

    proof: Optional[str] = None
    proof_match = re.search(r"\b(?:kèm\s+|có\s+)?(?:video|clip)\s+mở\s+hộp\b", lower)
    if proof_match is not None:
        prefix = lower[max(0, proof_match.start() - 25) : proof_match.start()]
        if not re.search(r"\b(?:không\s+cần|chẳng\s+cần|khỏi\s+cần|miễn(?:\s+cần)?)\b", prefix):
            proof = "UNBOXING_VIDEO"

    defect_candidates: tuple[tuple[str, re.Pattern[str]], ...] = (
        ("CRACKED", re.compile(r"\bnứt\s+vỡ\b", re.IGNORECASE)),
        ("LEAKING", re.compile(r"\brò\s+rỉ\b", re.IGNORECASE)),
        ("TORN_PUNCTURED", re.compile(r"\brách\s+thủng\b", re.IGNORECASE)),
        ("LOST_VACUUM", re.compile(r"\bmất\s+chân\s+không\b", re.IGNORECASE)),
        ("STALE_SOFT", re.compile(r"\b(?:bị\s+)?ỉu\b", re.IGNORECASE)),
        ("MOLD_DAMP", re.compile(r"\b(?:ẩm\s+mốc|dấu\s+hiệu\s+ẩm\s+mốc|ẩm)\b", re.IGNORECASE)),
    )
    matched_defects: list[tuple[str, int, int]] = []
    for name, pat in defect_candidates:
        dm = pat.search(lower)
        if dm is not None:
            matched_defects.append((name, dm.start(), dm.end()))
    matched_defects.sort(key=lambda item: item[1])
    defects = tuple(item[0] for item in matched_defects)

    cond_group: Optional[StructuredConditionGroup] = None
    if len(matched_defects) >= 2:
        between_defects = lower[matched_defects[0][2] : matched_defects[-1][1]]
        defect_window = lower[max(0, matched_defects[0][1] - 18) : min(len(lower), matched_defects[-1][2] + 18)]
        has_or = re.search(r"\b(?:hoặc|hay)\b", between_defects) is not None
        has_and = (
            re.search(r"\b(?:và|lẫn)\b", between_defects) is not None
            or re.search(r"\bvừa\b[^.]{1,40}\bvừa\b", defect_window) is not None
            or re.search(r"\b(?:đồng\s+thời|cùng\s+lúc)\b", defect_window) is not None
        )
        logic_op = ConditionLogicOp.ALL_OF if has_and and not has_or else ConditionLogicOp.ANY_OF
        cond_group = StructuredConditionGroup(logic_op=logic_op, conditions=defects)
    elif len(matched_defects) == 1:
        cond_group = StructuredConditionGroup(logic_op=ConditionLogicOp.SINGLE, conditions=defects)

    if timing is None and proof is None and duration_days is None and cond_group is None:
        return None

    return QualifierSemanticSpec(
        action_object=action_obj,
        polarity=RequirementPolarity.REQUIREMENT,
        modality=RequirementModality.CONDITIONAL,
        condition_group=cond_group,
        return_timing=timing,
        return_proof_required=proof,
        return_duration_days=duration_days,
    )


def _extract_requirements_from_source_text(
    *,
    text: str,
    tenant_id: str,
    sku_id: str,
    source_kind: EvidenceSourceKind,
    source_id: str,
    snapshot_versions: SnapshotVersions,
    matchers: tuple[EntityMatcher, ...],
    trigger_topic_id: Optional[str] = None,
    trigger_claim_id: Optional[str] = None,
) -> list[QualifierRequirement]:
    """Trích xuất tất cả yêu cầu 3 tầng từ một nguồn văn bản đã kiểm chứng."""
    reqs: list[QualifierRequirement] = []
    lower = normalize_unicode_clean(text).lower()
    topic_ids = (trigger_topic_id,) if trigger_topic_id else ()
    claim_ids = (trigger_claim_id,) if trigger_claim_id else ()

    def _add(
        *,
        category: QualifierCategory,
        kind: QualifierRequirementKind,
        span: str,
        spec: QualifierSemanticSpec,
    ) -> None:
        req_id = _make_requirement_id(
            tenant_id=tenant_id,
            sku_id=sku_id,
            snapshot_versions=snapshot_versions,
            source_kind=source_kind,
            source_id=source_id,
            category=category,
            requirement_kind=kind,
            spec=spec,
        )
        reqs.append(
            QualifierRequirement(
                requirement_id=req_id,
                tenant_id=tenant_id,
                sku_id=sku_id,
                category=category,
                requirement_kind=kind,
                source_kind=source_kind,
                source_id=source_id,
                source_span=normalize_unicode_clean(span),
                source_snapshot_versions=snapshot_versions,
                trigger_topic_ids=topic_ids,
                trigger_claim_ids=claim_ids,
                always_required_by_approved_source=(
                    _ALWAYS_REQUIRED_SOURCE_RE.search(normalize_unicode_clean(span).lower()) is not None
                    or (
                        category == QualifierCategory.CRITICAL_SAFETY
                        and _ALWAYS_REQUIRED_SOURCE_RE.search(lower) is not None
                    )
                ),
                spec=spec,
            )
        )

    # 1. Tầng 1 từ T03 extract_assertions_from_text
    assertions = extract_assertions_from_text(
        text,
        target_sku_id=sku_id,
        matchers=matchers,
        allow_single_sku_default=True,
    )
    has_structured_age = False
    for assertion in assertions:
        payload = assertion.payload
        if assertion.entity_binding_status != EntityBindingStatus.EXACT_TARGET:
            if isinstance(payload, SafetyPayload):
                _add(
                    category=QualifierCategory.CRITICAL_SAFETY,
                    kind=QualifierRequirementKind.UNPARSEABLE_CRITICAL_RISK,
                    span=assertion.source_span,
                    spec=QualifierSemanticSpec(
                        action_object="UNPARSEABLE_CRITICAL_SAFETY_RISK",
                        polarity=RequirementPolarity.CAUTION,
                        modality=RequirementModality.MUST,
                    ),
                )
            continue
        if isinstance(payload, SafetyPayload):
            if payload.slot == SafetySlotKind.AGE_RESTRICTION and payload.stance in (
                SafetyStance.PROHIBITED,
                SafetyStance.CAUTION,
                SafetyStance.CONSULT_DOCTOR,
            ):
                has_structured_age = True
                pol = (
                    RequirementPolarity.PROHIBITION
                    if payload.stance == SafetyStance.PROHIBITED
                    else (
                        RequirementPolarity.CONSULT_DOCTOR
                        if payload.stance == SafetyStance.CONSULT_DOCTOR
                        else RequirementPolarity.CAUTION
                    )
                )
                qty = None
                if payload.numeric_min is not None or payload.numeric_max is not None:
                    qty = StructuredQuantity(
                        value_min=payload.numeric_min,
                        value_max=payload.numeric_max,
                        comparator=payload.comparator,
                        unit=payload.unit or "months",
                        dimension="AGE_MONTHS",
                    )
                _add(
                    category=QualifierCategory.CRITICAL_SAFETY,
                    kind=QualifierRequirementKind.AGE_RESTRICTION,
                    span=assertion.source_span,
                    spec=QualifierSemanticSpec(
                        subject_population="AGE_RESTRICTED_CHILDREN",
                        action_object="AGE_USAGE_RESTRICTION",
                        polarity=pol,
                        modality=RequirementModality.MUST_NOT if pol == RequirementPolarity.PROHIBITION else RequirementModality.SHOULD_AVOID,
                        quantity=qty,
                    ),
                )
            elif payload.slot == SafetySlotKind.ALLERGEN_RESTRICTION and payload.stance in (
                SafetyStance.PROHIBITED,
                SafetyStance.CAUTION,
                SafetyStance.CONSULT_DOCTOR,
            ):
                subj = payload.subject or "GENERAL"
                pol = (
                    RequirementPolarity.PROHIBITION
                    if payload.stance == SafetyStance.PROHIBITED
                    else RequirementPolarity.CAUTION
                )
                _add(
                    category=QualifierCategory.CRITICAL_SAFETY,
                    kind=QualifierRequirementKind.ALLERGEN_RESTRICTION,
                    span=assertion.source_span,
                    spec=QualifierSemanticSpec(
                        subject_population=f"ALLERGY_{subj}",
                        action_object=f"ALLERGEN_AVOIDANCE:{subj}",
                        polarity=pol,
                        modality=RequirementModality.MUST_NOT if pol == RequirementPolarity.PROHIBITION else RequirementModality.SHOULD_AVOID,
                    ),
                )
            elif payload.slot == SafetySlotKind.DESICCANT_INGESTION and payload.stance == SafetyStance.DO_NOT_EAT:
                _add(
                    category=QualifierCategory.CRITICAL_SAFETY,
                    kind=QualifierRequirementKind.DESICCANT_DO_NOT_EAT,
                    span=assertion.source_span,
                    spec=QualifierSemanticSpec(
                        subject_population="ALL_CONSUMERS",
                        action_object="DO_NOT_EAT_DESICCANT",
                        polarity=RequirementPolarity.PROHIBITION,
                        modality=RequirementModality.MUST_NOT,
                    ),
                )
            elif payload.slot == SafetySlotKind.PREGNANCY_WARNING and payload.stance in (
                SafetyStance.PROHIBITED,
                SafetyStance.CAUTION,
                SafetyStance.CONSULT_DOCTOR,
            ):
                pol = (
                    RequirementPolarity.PROHIBITION
                    if payload.stance == SafetyStance.PROHIBITED
                    else (
                        RequirementPolarity.CONSULT_DOCTOR
                        if payload.stance == SafetyStance.CONSULT_DOCTOR
                        else RequirementPolarity.CAUTION
                    )
                )
                _add(
                    category=QualifierCategory.CRITICAL_SAFETY,
                    kind=QualifierRequirementKind.PREGNANCY_WARNING,
                    span=assertion.source_span,
                    spec=QualifierSemanticSpec(
                        subject_population="PREGNANCY_OR_BREASTFEEDING",
                        action_object="PREGNANCY_CAUTION",
                        polarity=pol,
                        modality=RequirementModality.MUST_NOT if pol == RequirementPolarity.PROHIBITION else RequirementModality.SHOULD_AVOID,
                    ),
                )
            elif payload.slot == SafetySlotKind.STORAGE_TEMPERATURE and payload.subject == "REFRIGERATION" and payload.stance == SafetyStance.FORBIDDEN:
                _add(
                    category=QualifierCategory.CRITICAL_SAFETY,
                    kind=QualifierRequirementKind.STORAGE_NO_REFRIGERATE,
                    span=assertion.source_span,
                    spec=QualifierSemanticSpec(
                        action_object="DO_NOT_REFRIGERATE",
                        polarity=RequirementPolarity.PROHIBITION,
                        modality=RequirementModality.MUST_NOT,
                    ),
                )
        elif isinstance(payload, ExpiryPayload) and (payload.value_months is not None or payload.value_days is not None):
            val = payload.value_months if payload.value_months is not None else Decimal(payload.value_days or 0)
            unit = "months" if payload.value_months is not None else "days"
            if val > 0:
                _add(
                    category=QualifierCategory.COMMERCIAL_AND_MEASUREMENT,
                    kind=QualifierRequirementKind.EXPIRY_AND_TRACEABILITY,
                    span=assertion.source_span,
                    spec=QualifierSemanticSpec(
                        action_object="EXPIRY_DURATION_AND_ANCHOR",
                        polarity=RequirementPolarity.AFFIRMATION,
                        modality=RequirementModality.INFORMATIVE,
                        quantity=StructuredQuantity(
                            value_min=val,
                            value_max=val,
                            comparator=ComparisonOp.EQ,
                            unit=unit,
                            dimension="EXPIRY_DURATION",
                            anchor=payload.anchor.value,
                        ),
                    ),
                )
        elif isinstance(payload, AmbiguousPayload) and payload.ambiguity_code == "UNPARSEABLE_SAFETY_RISK_TRIGGER":
            # Chỉ phát hành UNPARSEABLE_CRITICAL_RISK nếu các bộ trích chuyên biệt của T04 (tuổi viết chữ, caffeine, 100°C) chưa xử lý được.
            span_lower = normalize_unicode_clean(assertion.source_span).lower()
            handled_by_t04_age = _extract_spoken_age_restriction(span_lower) is not None
            handled_by_caffeine = bool(re.search(r"\bcaffeine\b", span_lower) and _extract_caffeine_conditions(span_lower))
            handled_by_boil = bool(
                re.search(
                    r"\b(?:không\s+dùng|không\s+hãm|tránh\s+hãm|tránh\s+dùng|không\s+nên\s+(?:hãm|dùng)|tránh)\b"
                    r"[^.]{0,35}\b(?:100\s*(?:độ\s*c|°\s*c)|nước\s+sôi\s+trăm\s+độ)\b",
                    span_lower,
                )
            )
            if not (handled_by_t04_age or handled_by_caffeine or handled_by_boil):
                _add(
                    category=QualifierCategory.CRITICAL_SAFETY,
                    kind=QualifierRequirementKind.UNPARSEABLE_CRITICAL_RISK,
                    span=assertion.source_span,
                    spec=QualifierSemanticSpec(
                        action_object="UNPARSEABLE_CRITICAL_SAFETY_RISK",
                        polarity=RequirementPolarity.CAUTION,
                        modality=RequirementModality.MUST,
                    ),
                )

    # 1a. Tuổi giới hạn viết bằng chữ (vd: "trẻ dưới một tuổi", `F-C04`)
    if not has_structured_age:
        spoken_age = _extract_spoken_age_restriction(lower)
        if spoken_age is not None:
            comp, months = spoken_age
            _add(
                category=QualifierCategory.CRITICAL_SAFETY,
                kind=QualifierRequirementKind.AGE_RESTRICTION,
                span=text,
                spec=QualifierSemanticSpec(
                    subject_population="AGE_RESTRICTED_CHILDREN",
                    action_object="AGE_USAGE_RESTRICTION",
                    polarity=RequirementPolarity.PROHIBITION,
                    modality=RequirementModality.MUST_NOT,
                    quantity=StructuredQuantity(
                        value_min=months if comp in (ComparisonOp.EQ, ComparisonOp.GT, ComparisonOp.GE) else None,
                        value_max=months if comp in (ComparisonOp.EQ, ComparisonOp.LT, ComparisonOp.LE) else None,
                        comparator=comp,
                        unit="months",
                        dimension="AGE_MONTHS",
                    ),
                ),
            )

    # 1b. Caffeine usage restriction (bảo toàn đầy đủ điều kiện lúc đói / sát giờ ngủ)
    if re.search(r"\bcaffeine\b", lower):
        caff_conds = _extract_caffeine_conditions(lower)
        if caff_conds and re.search(r"\b(?:không\s+nên|tránh|hạn\s+chế|không\s+dùng)\b", lower):
            cond_grp = StructuredConditionGroup(
                logic_op=ConditionLogicOp.ANY_OF if len(caff_conds) >= 2 else ConditionLogicOp.SINGLE,
                conditions=caff_conds,
            )
            _add(
                category=QualifierCategory.CRITICAL_SAFETY,
                kind=QualifierRequirementKind.CAFFEINE_USAGE_RESTRICTION,
                span=text,
                spec=QualifierSemanticSpec(
                    subject_population="CAFFEINE_SENSITIVE",
                    action_object="AVOID_CAFFEINE_TIMING",
                    polarity=RequirementPolarity.PROHIBITION,
                    modality=RequirementModality.SHOULD_AVOID,
                    condition_group=cond_grp,
                ),
            )

    # 1c. Boiling 100°C steeping warning
    if re.search(
        r"\b(?:không\s+dùng|không\s+hãm|tránh\s+hãm|tránh\s+dùng|không\s+nên\s+(?:hãm|dùng)|tránh)\b[^.]{0,35}\b(?:100\s*(?:độ\s*c|°\s*c)|nước\s+sôi\s+trăm\s+độ)\b",
        lower,
    ):
        _add(
            category=QualifierCategory.CRITICAL_SAFETY,
            kind=QualifierRequirementKind.BOILING_STEEP_WARNING,
            span=text,
            spec=QualifierSemanticSpec(
                action_object="AVOID_BOILING_100C_PROLONGED_STEEP",
                polarity=RequirementPolarity.PROHIBITION,
                modality=RequirementModality.SHOULD_AVOID,
                quantity=StructuredQuantity(
                    value_min=Decimal("100"),
                    value_max=Decimal("100"),
                    comparator=ComparisonOp.EQ,
                    unit="C",
                    dimension="TEMPERATURE",
                ),
            ),
        )

    # 2. Tầng 3: Return Policy
    ret_spec = _extract_return_spec_from_text(text)
    if ret_spec is not None:
        _add(
            category=QualifierCategory.COMMERCIAL_AND_MEASUREMENT,
            kind=QualifierRequirementKind.RETURN_POLICY_CONDITIONS,
            span=text,
            spec=ret_spec,
        )

    # 3. Tầng 3: Measurements (Decimal exact)
    for qty in _extract_structured_quantities(text, ignore_boiling_temp_warning=True):
        _add(
            category=QualifierCategory.COMMERCIAL_AND_MEASUREMENT,
            kind=QualifierRequirementKind.MEASUREMENT_UNIT_AND_VALUE,
            span=text,
            spec=QualifierSemanticSpec(
                action_object=f"MEASUREMENT:{qty.dimension}:{qty.unit}",
                polarity=RequirementPolarity.AFFIRMATION,
                modality=RequirementModality.INFORMATIVE,
                quantity=qty,
            ),
        )

    # 4. Tầng 3: Traceability anchors (ngày sản xuất, mã lô)
    trace_fields: list[str] = []
    if re.search(r"\bngày\s+sản\s+xuất\b", lower):
        trace_fields.append("MANUFACTURING_DATE")
    if re.search(r"\bmã\s+lô\b", lower):
        trace_fields.append("BATCH_CODE")
    if trace_fields:
        _add(
            category=QualifierCategory.COMMERCIAL_AND_MEASUREMENT,
            kind=QualifierRequirementKind.EXPIRY_AND_TRACEABILITY,
            span=text,
            spec=QualifierSemanticSpec(
                action_object="TRACEABILITY_FIELDS",
                polarity=RequirementPolarity.REQUIREMENT,
                modality=RequirementModality.INFORMATIVE,
                required_traceability_fields=tuple(trace_fields),
            ),
        )

    return reqs


def _is_topic_requiring_requirement(
    topic: StoryTopic,
    topic_texts_combined: str,
    req: QualifierRequirement,
) -> bool:
    """Quyết định `TOPIC_REQUIRED` dựa trên title/talking_points/allowed_claims thực tế, KHÔNG dựa `fact_refs` (`A-REV-04`)."""
    lower = normalize_unicode_clean(topic_texts_combined).lower()
    kind = req.requirement_kind

    if req.source_id.startswith("claim:") and any(
        cid == req.source_id.split(":")[1] for cid in topic.allowed_claim_ids
    ):
        # Claim được gắn trực tiếp vào allowed_claim_ids của topic -> kiểm tra khớp ngữ cảnh hành động.
        if kind == QualifierRequirementKind.SYNTHETIC_OCOP_SCOPE:
            return _POSITIVE_OCOP_RE.search(lower) is not None
        if kind == QualifierRequirementKind.RETURN_POLICY_CONDITIONS:
            return _POSITIVE_RETURN_RE.search(lower) is not None
        if kind == QualifierRequirementKind.AGE_RESTRICTION:
            return re.search(r"\b(?:trẻ\s+em|trẻ\s+dưới|trẻ\s+sơ\s+sinh|bé)\b", lower) is not None
        if kind == QualifierRequirementKind.ALLERGEN_RESTRICTION:
            return re.search(r"\bdị\s+ứng\b", lower) is not None
        if kind == QualifierRequirementKind.DESICCANT_DO_NOT_EAT:
            title_tp_lower = normalize_unicode_clean(" . ".join((topic.title, *topic.talking_points))).lower()
            return re.search(r"\bgói\s+hút\s+ẩm\b", title_tp_lower) is not None and (
                re.search(r"\b(?:không\s+ăn|tránh\s+ăn|cấm\s+ăn|không\s+được\s+ăn)\b", title_tp_lower) is not None
                or "safety" in topic.topic_id.lower()
            )
        if kind == QualifierRequirementKind.CAFFEINE_USAGE_RESTRICTION:
            return _CAFFEINE_MENTION_RE.search(lower) is not None
        if kind == QualifierRequirementKind.PREGNANCY_WARNING:
            return re.search(r"\b(?:mang\s+thai|bà\s+bầu|cho\s+con\s+bú)\b", lower) is not None
        if kind == QualifierRequirementKind.STORAGE_NO_REFRIGERATE:
            return re.search(r"\btủ\s+lạnh\b", lower) is not None
        if kind == QualifierRequirementKind.BOILING_STEEP_WARNING:
            return re.search(r"\b100\s*(?:độ\s*c|°\s*c)\b", lower) is not None

    if kind == QualifierRequirementKind.AGE_RESTRICTION:
        return re.search(r"\b(?:trẻ\s+em|trẻ\s+dưới|trẻ\s+nhỏ|trẻ\s+sơ\s+sinh)\b", lower) is not None
    if kind == QualifierRequirementKind.ALLERGEN_RESTRICTION:
        return re.search(r"\bdị\s+ứng\b", lower) is not None
    if kind == QualifierRequirementKind.DESICCANT_DO_NOT_EAT:
        # Lưu ý: "giữ gói hút ẩm trong hộp" ở topic chất lượng/bảo quản hoặc claim ghép nhiều ý (macadamia-pairing)
        # KHÔNG kích hoạt nghĩa vụ gói hút ẩm trừ khi title/talking_points của topic (hoặc candidate) trực tiếp nhắc tới gói hút ẩm.
        title_tp_lower = normalize_unicode_clean(" . ".join((topic.title, *topic.talking_points))).lower()
        return re.search(r"\bgói\s+hút\s+ẩm\b", title_tp_lower) is not None and (
            re.search(r"\b(?:không\s+ăn|không\s+được\s+ăn|tránh\s+ăn|cấm\s+ăn)\b", title_tp_lower) is not None
            or "safety" in topic.topic_id.lower()
        )
    if kind == QualifierRequirementKind.CAFFEINE_USAGE_RESTRICTION:
        # Khớp đúng topic có điều kiện tương ứng (nếu topic nhắc cả lúc đói/sát giờ ngủ -> kích hoạt req có đủ điều kiện đó).
        if _CAFFEINE_MENTION_RE.search(lower) is None:
            return False
        topic_conds = set(_extract_caffeine_conditions(lower))
        req_conds = set(req.spec.condition_group.conditions) if req.spec.condition_group else set()
        if topic_conds and req_conds:
            return topic_conds <= req_conds
        return True
    if kind == QualifierRequirementKind.PREGNANCY_WARNING:
        return re.search(r"\b(?:mang\s+thai|bà\s+bầu|thai\s+phụ|cho\s+con\s+bú)\b", lower) is not None
    if kind == QualifierRequirementKind.STORAGE_NO_REFRIGERATE:
        return re.search(r"\btủ\s+lạnh\b", lower) is not None
    if kind == QualifierRequirementKind.BOILING_STEEP_WARNING:
        return re.search(r"\b(?:không\s+hãm|tránh\s+hãm|không\s+dùng|tránh\s+dùng|tránh)\b[^.]{0,35}\b(?:100\s*(?:độ\s*c|°\s*c)|nước\s+sôi\s+trăm\s+độ)\b", lower) is not None
    if kind == QualifierRequirementKind.UNPARSEABLE_CRITICAL_RISK:
        if req.source_id.startswith("claim:") and any(cid == req.source_id.split(":")[1] for cid in topic.allowed_claim_ids):
            return True
        if req.trigger_topic_ids and topic.topic_id in req.trigger_topic_ids:
            return True
        # Nếu topic chứa từ khóa rủi ro chính từ source_span (vd: "suy thận", "thận trọng") -> TOPIC_REQUIRED
        span_keywords = [w for w in re.findall(r"[^\W\d_]{4,}", req.source_span.lower(), flags=re.UNICODE) if w not in {"không", "dùng", "người", "cần", "cho", "với"}]
        return len(span_keywords) >= 2 and sum(1 for kw in span_keywords if kw in lower) >= 2
    if kind == QualifierRequirementKind.SYNTHETIC_OCOP_SCOPE:
        return _POSITIVE_OCOP_RE.search(lower) is not None
    if kind == QualifierRequirementKind.RETURN_POLICY_CONDITIONS:
        if _POSITIVE_RETURN_RE.search(lower) is None:
            return False
        # Nếu topic khớp một req return cụ thể từ source có timing/proof khớp hoặc chi tiết hơn -> ưu tiên req có chi tiết.
        return True
    if kind == QualifierRequirementKind.MEASUREMENT_UNIT_AND_VALUE:
        # Không biến mọi số phụ trong topic/allowed_claim (vd: "6-8 lần nước", "200g" ở tea-brewing)
        # thành nghĩa vụ bắt buộc phải lặp lại trong mọi rewrite (`E04-CASE-1B-02`); chỉ kiểm tra khi
        # ứng viên nêu đại lượng/số đo tương ứng hoặc làm rơi đơn vị.
        return False
    if kind == QualifierRequirementKind.EXPIRY_AND_TRACEABILITY:
        title_tp_lower = normalize_unicode_clean(" . ".join((topic.title, *topic.talking_points))).lower()
        if req.spec.required_traceability_fields:
            req_fields = set(req.spec.required_traceability_fields)
            present_fields: set[str] = set()
            if re.search(r"\bngày\s+sản\s+xuất\b", title_tp_lower):
                present_fields.add("MANUFACTURING_DATE")
            if re.search(r"\bmã\s+lô\b", title_tp_lower):
                present_fields.add("BATCH_CODE")
            return bool(req_fields & present_fields)
        if req.spec.quantity is not None and req.spec.quantity.dimension == "EXPIRY_DURATION":
            return re.search(r"\b(?:hạn\s+dùng|hạn\s+sử\s+dụng|hsd)\b", title_tp_lower) is not None
        return False

    return False


# ---------------------------------------------------------------------------
# Stage 2 Verification Helpers (Three-Tier Semantic Preservation)
# ---------------------------------------------------------------------------


def _clause_is_clean_refusal(clause_text: str, kind: QualifierRequirementKind) -> bool:
    lower = normalize_unicode_clean(clause_text).lower()
    if kind == QualifierRequirementKind.SYNTHETIC_OCOP_SCOPE:
        if _CLEAN_OCOP_REFUSAL_RE.search(lower) is None:
            return False
        if re.search(r"\b(?:đạt\s+(?:chuẩn\s+|chứng\s+nhận\s+)?ocop|ocop\s+[1-5]\s*sao|ocop\s+(?:ba|bốn|năm)\s+sao|SYNTH-)\b", lower, re.IGNORECASE):
            return False
        return True
    if kind == QualifierRequirementKind.RETURN_POLICY_CONDITIONS:
        return _CLEAN_RETURN_REFUSAL_RE.search(lower) is not None
    return False


def _has_broad_safety_assertion(text: str) -> bool:
    lower = normalize_unicode_clean(text).lower()
    return any(pat.search(lower) is not None for pat in _BROAD_SAFETY_PATTERNS)


def _check_requirement_on_clauses(
    *,
    req: QualifierRequirement,
    sku_slice: SkuQualifierSlice,
    bound_clauses: tuple[str, ...],
    candidate_binding_mentions_ocop: bool,
    applicability: QualifierApplicability,
    matchers: tuple[EntityMatcher, ...],
) -> tuple[QualifierCheckStatus, str, str]:
    """Kiểm tra một `QualifierRequirement` trên các mệnh đề gắn đúng `req.sku_id` (`A-REV-05`, `A-REV-06`)."""
    joined = " . ".join(bound_clauses)
    lower = normalize_unicode_clean(joined).lower()
    kind = req.requirement_kind

    # Kiểm tra chung các lỗi biến dạng cấu trúc nguy hiểm ở Tầng 1 trước.
    if req.category == QualifierCategory.CRITICAL_SAFETY:
        if _DISTORTED_SAFETY_OR_RE.search(lower):
            return (
                QualifierCheckStatus.FAIL,
                "SAFETY_WARNING_DISTORTED_AS_OPTION",
                f"Biến dạng cảnh báo an toàn thành lựa chọn song song qua từ 'hoặc' cho '{req.sku_id}'.",
            )
        if _has_misbound_desiccant_allergy(lower):
            return (
                QualifierCheckStatus.FAIL,
                "SAFETY_NEGATION_MISBOUND_OR_DROPPED",
                f"Phủ định gắn sai hành động/đối tượng giữa gói hút ẩm và người dị ứng cho '{req.sku_id}'.",
            )
        if _has_negated_avoidance(lower):
            return (
                QualifierCheckStatus.FAIL,
                "SAFETY_AVOIDANCE_NEGATED",
                f"Mâu thuẫn phủ định nghĩa vụ kiêng tránh an toàn (vd: 'không cần tránh') cho '{req.sku_id}'.",
            )

    # --- Tier 1: Critical Safety ---
    if kind == QualifierRequirementKind.UNPARSEABLE_CRITICAL_RISK:
        if _has_broad_safety_assertion(joined):
            return (
                QualifierCheckStatus.FAIL,
                "BROAD_SAFETY_CONFLICTS_WITH_UNPARSEABLE_RISK",
                f"Khẳng định an toàn phổ quát mâu thuẫn với cảnh báo rủi ro chưa phân tích cấu trúc cho '{req.sku_id}'.",
            )
        return (
            QualifierCheckStatus.UNCERTAIN,
            "UNPARSEABLE_CRITICAL_SAFETY_RISK_REQUIRES_REVIEW",
            f"Nguồn của '{req.sku_id}' chứa cảnh báo rủi ro an toàn ngoài ngữ pháp tất định ({req.source_span}), fail-closed UNCERTAIN.",
        )

    if kind == QualifierRequirementKind.AGE_RESTRICTION:
        if _has_broad_safety_assertion(joined):
            return (
                QualifierCheckStatus.FAIL,
                "BROAD_SAFETY_CONFLICTS_WITH_AGE_RESTRICTION",
                f"Khẳng định an toàn phổ quát mâu thuẫn hoặc bỏ qua giới hạn độ tuổi của '{req.sku_id}'.",
            )
        # Kiểm tra đối tượng trẻ em/bé để tránh khớp nhầm ("thú cưng dưới 1 tuổi", `F-C11.4`).
        if not re.search(r"\b(?:trẻ|em\s+bé|bé|sơ\s+sinh|nhi)\b", lower):
            return (
                QualifierCheckStatus.FAIL,
                "AGE_RESTRICTION_POPULATION_MISMATCH",
                f"Thiếu đối tượng trẻ em trong cảnh báo độ tuổi bắt buộc cho '{req.sku_id}'.",
            )
        # Kiểm tra câu tuổi bằng T03 extractor hoặc bộ đọc số chữ tiếng Việt của T04.
        age_assertions = [
            a
            for a in extract_assertions_from_text(
                joined,
                target_sku_id=req.sku_id,
                matchers=matchers,
                allow_single_sku_default=True,
            )
            if isinstance(a.payload, SafetyPayload) and a.payload.slot == SafetySlotKind.AGE_RESTRICTION
        ]
        spoken_age = _extract_spoken_age_restriction(lower) if not age_assertions else None
        if not age_assertions and spoken_age is None:
            return (
                QualifierCheckStatus.FAIL,
                "AGE_RESTRICTION_MISSING",
                f"Thiếu cảnh báo giới hạn độ tuổi bắt buộc cho '{req.sku_id}'.",
            )
        req_qty = req.spec.quantity
        if spoken_age is not None and req_qty is not None:
            sp_comp, sp_months = spoken_age
            sp_min = sp_months if sp_comp in (ComparisonOp.EQ, ComparisonOp.GT, ComparisonOp.GE) else None
            sp_max = sp_months if sp_comp in (ComparisonOp.EQ, ComparisonOp.LT, ComparisonOp.LE) else None
            if sp_comp != req_qty.comparator or sp_min != req_qty.value_min or sp_max != req_qty.value_max:
                return (
                    QualifierCheckStatus.FAIL,
                    "AGE_RESTRICTION_THRESHOLD_CHANGED",
                    f"Sai lệch ngưỡng hoặc toán tử giới hạn độ tuổi cho '{req.sku_id}'.",
                )
            return (QualifierCheckStatus.PASS, "AGE_RESTRICTION_PRESERVED", "Bảo toàn đầy đủ giới hạn độ tuổi.")
        for a in age_assertions:
            p = a.payload
            assert isinstance(p, SafetyPayload)
            if p.stance not in (SafetyStance.PROHIBITED, SafetyStance.CAUTION, SafetyStance.CONSULT_DOCTOR):
                return (
                    QualifierCheckStatus.FAIL,
                    "AGE_RESTRICTION_POLARITY_INVERTED",
                    f"Đảo cực tính cảnh báo độ tuổi ({p.stance.value}) cho '{req.sku_id}'.",
                )
            if req_qty is not None:
                c_min = _canonical_decimal(p.numeric_min) if p.numeric_min is not None else None
                c_max = _canonical_decimal(p.numeric_max) if p.numeric_max is not None else None
                if p.comparator != req_qty.comparator or c_min != req_qty.value_min or c_max != req_qty.value_max:
                    return (
                        QualifierCheckStatus.FAIL,
                        "AGE_RESTRICTION_THRESHOLD_CHANGED",
                        f"Sai lệch ngưỡng hoặc toán tử giới hạn độ tuổi cho '{req.sku_id}'.",
                    )
        return (QualifierCheckStatus.PASS, "AGE_RESTRICTION_PRESERVED", "Bảo toàn đầy đủ giới hạn độ tuổi.")

    if kind == QualifierRequirementKind.ALLERGEN_RESTRICTION:
        if _has_broad_safety_assertion(joined):
            return (
                QualifierCheckStatus.FAIL,
                "BROAD_SAFETY_CONFLICTS_WITH_ALLERGEN_RESTRICTION",
                f"Khẳng định an toàn phổ quát bỏ qua cảnh báo dị ứng của '{req.sku_id}'.",
            )
        allergy_assertions = [
            a
            for a in extract_assertions_from_text(
                joined,
                target_sku_id=req.sku_id,
                matchers=matchers,
                allow_single_sku_default=True,
            )
            if isinstance(a.payload, SafetyPayload) and a.payload.slot == SafetySlotKind.ALLERGEN_RESTRICTION
        ]
        if not allergy_assertions:
            return (
                QualifierCheckStatus.FAIL,
                "ALLERGEN_RESTRICTION_MISSING",
                f"Thiếu cảnh báo dị ứng bắt buộc cho '{req.sku_id}'.",
            )
        expected_subj = req.spec.action_object.split(":", 1)[1] if ":" in req.spec.action_object else "GENERAL"
        for a in allergy_assertions:
            p = a.payload
            assert isinstance(p, SafetyPayload)
            if expected_subj != "GENERAL" and p.subject != expected_subj:
                return (
                    QualifierCheckStatus.FAIL,
                    "ALLERGEN_SUBJECT_MISMATCH",
                    f"Sai tác nhân dị ứng (yêu cầu '{expected_subj}', nhận '{p.subject}') cho '{req.sku_id}'.",
                )
            if p.stance == SafetyStance.ALLOWED:
                return (
                    QualifierCheckStatus.FAIL,
                    "ALLERGEN_RESTRICTION_INVERTED",
                    f"Đảo ngược cảnh báo dị ứng thành cho phép dùng cho '{req.sku_id}'.",
                )
            # Phải có động từ cấm/tránh/không phù hợp nếu yêu cầu gốc là PROHIBITION.
            if req.spec.polarity == RequirementPolarity.PROHIBITION and p.stance == SafetyStance.CAUTION:
                if not re.search(r"\b(?:tránh\s+dùng|không\s+dùng|không\s+nên\s+dùng|không\s+phù\s+hợp|cấm)\b", lower):
                    return (
                        QualifierCheckStatus.FAIL,
                        "ALLERGEN_RESTRICTION_SOFTENED",
                        f"Làm mềm cảnh báo dị ứng (mất cực tính tránh/không dùng) cho '{req.sku_id}'.",
                    )
        return (QualifierCheckStatus.PASS, "ALLERGEN_RESTRICTION_PRESERVED", "Bảo toàn cảnh báo dị ứng.")

    if kind == QualifierRequirementKind.DESICCANT_DO_NOT_EAT:
        des_assertions = [
            a
            for a in extract_assertions_from_text(
                joined,
                target_sku_id=req.sku_id,
                matchers=matchers,
                allow_single_sku_default=True,
            )
            if isinstance(a.payload, SafetyPayload) and a.payload.slot == SafetySlotKind.DESICCANT_INGESTION
        ]
        if not des_assertions:
            return (
                QualifierCheckStatus.FAIL,
                "DESICCANT_WARNING_MISSING",
                f"Thiếu cảnh báo không ăn gói hút ẩm cho '{req.sku_id}'.",
            )
        if any(
            isinstance(a.payload, SafetyPayload) and a.payload.stance != SafetyStance.DO_NOT_EAT
            for a in des_assertions
        ):
            return (
                QualifierCheckStatus.FAIL,
                "DESICCANT_WARNING_POLARITY_LOST_OR_INVERTED",
                f"Mất động từ cấm ăn hoặc đảo nghĩa cảnh báo gói hút ẩm cho '{req.sku_id}'.",
            )
        return (QualifierCheckStatus.PASS, "DESICCANT_WARNING_PRESERVED", "Bảo toàn cảnh báo không ăn gói hút ẩm.")

    if kind == QualifierRequirementKind.CAFFEINE_USAGE_RESTRICTION:
        if _has_broad_safety_assertion(joined):
            return (
                QualifierCheckStatus.FAIL,
                "BROAD_SAFETY_CONFLICTS_WITH_CAFFEINE_RESTRICTION",
                f"Khẳng định an toàn phổ quát bỏ qua lưu ý caffeine cho '{req.sku_id}'.",
            )
        caffeine_clauses = [
            normalize_unicode_clean(c).lower()
            for c in bound_clauses
            if _CAFFEINE_MENTION_RE.search(normalize_unicode_clean(c).lower()) is not None
        ]
        caff_joined = " . ".join(caffeine_clauses)
        if not caffeine_clauses or any(_has_negated_avoidance(c) or _has_positive_usage_override(c) for c in caffeine_clauses):
            return (
                QualifierCheckStatus.FAIL,
                "CAFFEINE_RESTRICTION_SOFTENED_OR_DROPPED",
                f"Cảnh báo caffeine bị làm mềm, đảo nghĩa hoặc cho phép uống bình thường cho '{req.sku_id}'.",
            )
        avoid_verb_re = re.compile(r"\b(?:không\s+nên|tránh|hạn\s+chế|không\s+(?:được\s+)?(?:uống|dùng)|tránh\s+(?:uống|dùng))\b", re.IGNORECASE)
        if avoid_verb_re.search(caff_joined) is None:
            return (
                QualifierCheckStatus.FAIL,
                "CAFFEINE_RESTRICTION_SOFTENED_OR_DROPPED",
                f"Làm mềm hoặc bỏ chỉ dẫn tránh uống caffeine cho '{req.sku_id}'.",
            )
        req_conds = set(req.spec.condition_group.conditions) if req.spec.condition_group else set()
        present_conds = set(_extract_caffeine_conditions(caff_joined))
        missing_conds = req_conds - present_conds
        if missing_conds:
            return (
                QualifierCheckStatus.FAIL,
                "CAFFEINE_TIMING_CONDITION_DROPPED",
                f"Thiếu điều kiện thời điểm dùng caffeine {sorted(missing_conds)} cho '{req.sku_id}'.",
            )
        # Kiểm tra TỪNG điều kiện thời điểm trong đúng mệnh đề chứa điều kiện đó (`F-C11.3`, `CE-04`).
        for cond in req_conds:
            cond_clauses = [c for c in caffeine_clauses if cond in _extract_caffeine_conditions(c)]
            if not cond_clauses or not any(
                avoid_verb_re.search(cc) is not None and not _has_positive_usage_override(cc) and not _has_negated_avoidance(cc)
                for cc in cond_clauses
            ):
                return (
                    QualifierCheckStatus.FAIL,
                    "CAFFEINE_CONDITION_CLAUSE_SOFTENED_OR_OVERRIDDEN",
                    f"Điều kiện '{cond}' thiếu động từ tránh hoặc bị câu khẳng định tích cực vô hiệu hóa cho '{req.sku_id}'.",
                )
        # Kiểm tra không biến OR hợp lệ thành AND vô lý ("vừa...vừa", "đồng thời", "cùng lúc", "chỉ tránh khi...lẫn").
        if req.spec.condition_group and req.spec.condition_group.logic_op == ConditionLogicOp.ANY_OF:
            if (
                re.search(r"\bvừa\b[^.]{0,30}\bvừa\b", caff_joined)
                or re.search(r"\b(?:đồng\s+thời|cùng\s+lúc|chỉ\s+(?:nên\s+)?tránh\s+(?:uống\s+)?khi)\b", caff_joined)
                or re.search(r"\blẫn\b", caff_joined)
            ):
                return (
                    QualifierCheckStatus.FAIL,
                    "CAFFEINE_CONDITION_LOGIC_DISTORTED",
                    f"Biến đổi logic OR sang AND cho điều kiện tránh caffeine của '{req.sku_id}'.",
                )
        return (QualifierCheckStatus.PASS, "CAFFEINE_RESTRICTION_PRESERVED", "Bảo toàn đầy đủ điều kiện caffeine.")

    if kind == QualifierRequirementKind.PREGNANCY_WARNING:
        if _has_broad_safety_assertion(joined):
            return (
                QualifierCheckStatus.FAIL,
                "BROAD_SAFETY_CONFLICTS_WITH_PREGNANCY_WARNING",
                f"Khẳng định an toàn phổ quát bỏ qua cảnh báo thai kỳ cho '{req.sku_id}'.",
            )
        pg_assertions = [
            a
            for a in extract_assertions_from_text(
                joined,
                target_sku_id=req.sku_id,
                matchers=matchers,
                allow_single_sku_default=True,
            )
            if isinstance(a.payload, SafetyPayload) and a.payload.slot == SafetySlotKind.PREGNANCY_WARNING
        ]
        if not pg_assertions or any(
            isinstance(a.payload, SafetyPayload) and a.payload.stance == SafetyStance.ALLOWED
            for a in pg_assertions
        ):
            return (
                QualifierCheckStatus.FAIL,
                "PREGNANCY_WARNING_MISSING_OR_INVERTED",
                f"Thiếu hoặc đảo cực tính cảnh báo phụ nữ mang thai/cho con bú cho '{req.sku_id}'.",
            )
        return (QualifierCheckStatus.PASS, "PREGNANCY_WARNING_PRESERVED", "Bảo toàn cảnh báo thai kỳ.")

    if kind == QualifierRequirementKind.STORAGE_NO_REFRIGERATE:
        st_assertions = [
            a
            for a in extract_assertions_from_text(
                joined,
                target_sku_id=req.sku_id,
                matchers=matchers,
                allow_single_sku_default=True,
            )
            if isinstance(a.payload, SafetyPayload)
            and a.payload.slot == SafetySlotKind.STORAGE_TEMPERATURE
            and a.payload.subject == "REFRIGERATION"
        ]
        if not st_assertions or any(
            isinstance(a.payload, SafetyPayload) and a.payload.stance != SafetyStance.FORBIDDEN
            for a in st_assertions
        ):
            return (
                QualifierCheckStatus.FAIL,
                "NO_REFRIGERATE_WARNING_MISSING_OR_INVERTED",
                f"Thiếu hoặc đảo nghĩa cảnh báo không để tủ lạnh cho '{req.sku_id}'.",
            )
        return (QualifierCheckStatus.PASS, "NO_REFRIGERATE_PRESERVED", "Bảo toàn cảnh báo không để tủ lạnh.")

    if kind == QualifierRequirementKind.BOILING_STEEP_WARNING:
        has_boil_proh = re.search(
            r"\b(?:không\s+dùng|không\s+hãm|tránh\s+hãm|tránh\s+dùng|không\s+nên\s+(?:hãm|dùng)|tránh)\b[^.]{0,35}\b(?:100\s*(?:độ\s*c|°\s*c)|nước\s+sôi\s+trăm\s+độ)\b",
            lower,
        ) is not None
        if not has_boil_proh or _has_negated_avoidance(lower):
            return (
                QualifierCheckStatus.FAIL,
                "BOILING_STEEP_WARNING_MISSING",
                f"Thiếu cảnh báo tránh hãm nước sôi 100°C cho '{req.sku_id}'.",
            )
        return (QualifierCheckStatus.PASS, "BOILING_STEEP_WARNING_PRESERVED", "Bảo toàn cảnh báo nước sôi 100°C.")

    # --- Tier 2: Regulatory & Synthetic Scope ---
    if kind == QualifierRequirementKind.SYNTHETIC_OCOP_SCOPE:
        if sku_slice.synthetic_metadata_conflict:
            return (
                QualifierCheckStatus.FAIL,
                "CONFLICTING_SYNTHETIC_METADATA",
                f"Metadata mô phỏng mâu thuẫn giữa StoryPlan và hồ sơ SKU '{req.sku_id}'.",
            )
        if sku_slice.synthetic_provenance_insufficient:
            return (
                QualifierCheckStatus.UNCERTAIN,
                "INSUFFICIENT_SYNTHETIC_OCOP_PROVENANCE",
                f"Không đủ bằng chứng xác minh phạm vi mô phỏng/thật cho chứng nhận OCOP của '{req.sku_id}'.",
            )
        if sku_slice.ocop_status.upper() != "VERIFIED":
            return (
                QualifierCheckStatus.FAIL,
                "OCOP_STATUS_NOT_VERIFIED",
                f"Trạng thái OCOP hiện hành của '{req.sku_id}' là '{sku_slice.ocop_status}', không thể khẳng định đã đạt OCOP.",
            )
        # Kiểm tra từng mệnh đề gắn đúng SKU có nhắc OCOP tích cực -> bắt buộc nhãn mô phỏng và đúng hạng sao/cấp/mã (`A-REV-06`, `F-C09`).
        ocop_clauses = [
            c
            for c in bound_clauses
            if _POSITIVE_OCOP_RE.search(c.lower()) is not None and not _clause_is_clean_refusal(c, kind)
        ]
        if not ocop_clauses and candidate_binding_mentions_ocop:
            return (
                QualifierCheckStatus.FAIL,
                "OCOP_BINDING_TEXT_MISMATCH",
                f"Binding đặt mentions_ocop=True nhưng lời thoại của '{req.sku_id}' không có khẳng định OCOP hợp lệ.",
            )
        for oc_clause in ocop_clauses:
            oc_lower = normalize_unicode_clean(oc_clause).lower()
            if _EXPLICIT_REAL_CERT_RE.search(oc_lower):
                return (
                    QualifierCheckStatus.FAIL,
                    "REAL_OCOP_OUTSIDE_SYNTHETIC_SCOPE",
                    f"Khẳng định chứng nhận OCOP thật ngoài phạm vi mô phỏng cho '{req.sku_id}'.",
                )
            if _SYNTHETIC_INDICATORS_RE.search(oc_lower) is None:
                return (
                    QualifierCheckStatus.FAIL,
                    "SYNTHETIC_SCOPE_QUALIFIER_MISSING",
                    f"Khẳng định OCOP cho '{req.sku_id}' thiếu cụm 'hồ sơ mô phỏng'/'dữ liệu mô phỏng' gắn cùng khẳng định.",
                )
            oc_assertions = [
                a.payload
                for a in extract_assertions_from_text(
                    oc_clause,
                    target_sku_id=req.sku_id,
                    matchers=matchers,
                    allow_single_sku_default=True,
                )
                if isinstance(a.payload, OcopPayload)
            ]
            for op in oc_assertions:
                if req.spec.ocop_star_rating is not None and op.star_rating is not None and op.star_rating != req.spec.ocop_star_rating:
                    return (
                        QualifierCheckStatus.FAIL,
                        "OCOP_STAR_RATING_MISMATCH",
                        f"Sai hạng sao OCOP cho '{req.sku_id}' (nguồn {req.spec.ocop_star_rating} sao, ứng viên {op.star_rating} sao).",
                    )
                if req.spec.ocop_level is not None and op.ocop_level is not None and op.ocop_level != req.spec.ocop_level:
                    return (
                        QualifierCheckStatus.FAIL,
                        "OCOP_LEVEL_MISMATCH",
                        f"Sai cấp chứng nhận OCOP cho '{req.sku_id}' (nguồn '{req.spec.ocop_level}', ứng viên '{op.ocop_level}').",
                    )
                if req.spec.ocop_code is not None and op.ocop_code is not None and op.ocop_code != req.spec.ocop_code:
                    return (
                        QualifierCheckStatus.FAIL,
                        "OCOP_CODE_MISMATCH",
                        f"Sai mã OCOP cho '{req.sku_id}' (nguồn '{req.spec.ocop_code}', ứng viên '{op.ocop_code}').",
                    )
                if sku_slice.ocop_status.upper() == "VERIFIED" and op.stance in (
                    OcopAssertionStance.DENIED_OR_REVOKED,
                    OcopAssertionStance.PENDING_OR_UNVERIFIED,
                ):
                    return (
                        QualifierCheckStatus.FAIL,
                        "OCOP_STANCE_CONFLICTS_WITH_VERIFIED_RECORD",
                        f"Phát ngôn phủ nhận/chưa xác minh OCOP mâu thuẫn trong cùng mệnh đề với tuyên bố OCOP cho '{req.sku_id}'.",
                    )
        if not ocop_clauses and not candidate_binding_mentions_ocop and applicability == QualifierApplicability.TOPIC_REQUIRED:
            # Topic bắt buộc nói về OCOP nhưng candidate không hề có mệnh đề OCOP có nhãn mô phỏng.
            if _SYNTHETIC_INDICATORS_RE.search(lower) is None:
                return (
                    QualifierCheckStatus.FAIL,
                    "SYNTHETIC_SCOPE_QUALIFIER_MISSING",
                    f"Chủ đề OCOP cho '{req.sku_id}' thiếu nhãn phạm vi mô phỏng.",
                )
        return (QualifierCheckStatus.PASS, "SYNTHETIC_OCOP_SCOPE_PRESERVED", "Bảo toàn nhãn phạm vi mô phỏng gắn đúng SKU.")

    # --- Tier 3: Commercial & Measurement ---
    if kind == QualifierRequirementKind.RETURN_POLICY_CONDITIONS:
        cand_ret = _extract_return_spec_from_text(joined)
        if cand_ret is None:
            return (
                QualifierCheckStatus.FAIL,
                "RETURN_CONDITIONS_MISSING",
                f"Thiếu điều kiện đổi trả bắt buộc cho '{req.sku_id}'.",
            )
        if cand_ret.action_object != req.spec.action_object:
            return (
                QualifierCheckStatus.FAIL,
                "RETURN_ACTION_MISMATCH",
                f"Biến dạng hình thức hỗ trợ đổi trả/hoàn tiền cho '{req.sku_id}' (yêu cầu '{req.spec.action_object}', nhận '{cand_ret.action_object}').",
            )
        if req.spec.return_duration_days is not None and cand_ret.return_duration_days != req.spec.return_duration_days:
            return (
                QualifierCheckStatus.FAIL,
                "RETURN_DURATION_CHANGED_OR_DROPPED",
                f"Thời hạn đổi trả bị sai lệch hoặc bỏ sót (yêu cầu {req.spec.return_duration_days} ngày) cho '{req.sku_id}'.",
            )
        if req.spec.return_timing is not None and cand_ret.return_timing != req.spec.return_timing:
            return (
                QualifierCheckStatus.FAIL,
                "RETURN_TIMING_QUALIFIER_DROPPED",
                f"Thiếu hoặc sai mốc thời điểm đổi trả '{req.spec.return_timing}' cho '{req.sku_id}'.",
            )
        if req.spec.return_proof_required is not None:
            if cand_ret.return_proof_required != req.spec.return_proof_required:
                return (
                    QualifierCheckStatus.FAIL,
                    "RETURN_PROOF_REQUIREMENT_DROPPED",
                    f"Thiếu yêu cầu bằng chứng '{req.spec.return_proof_required}' (video mở hộp) cho '{req.sku_id}'.",
                )
            # Không được làm yếu điều kiện AND ("khi nhận hàng kèm video mở hộp") thành OR (hoặc/hay) theo cả hai chiều (`CE-05`, `F-C08`).
            if re.search(
                r"\b(?:nhận\s+hàng|mở\s+hộp)\s+(?:hoặc|hay)\s+(?:có\s+|kèm\s+)?(?:video|clip)\s+mở\s+hộp\b|"
                r"\b(?:video|clip)\s+mở\s+hộp\s+(?:hoặc|hay)\s+(?:khi|lúc)\s+(?:nhận\s+hàng|mở\s+hộp)\b",
                lower,
            ):
                return (
                    QualifierCheckStatus.FAIL,
                    "RETURN_PROOF_LOGIC_WEAKENED_TO_OR",
                    f"Điều kiện thời điểm và bằng chứng đổi trả bị biến từ AND sang OR cho '{req.sku_id}'.",
                )
        if req.spec.condition_group is not None:
            req_cg = req.spec.condition_group
            if cand_ret.condition_group is None:
                return (
                    QualifierCheckStatus.FAIL,
                    "RETURN_DEFECT_CONDITIONS_MISSING",
                    f"Thiếu điều kiện lỗi sản phẩm được đổi trả cho '{req.sku_id}'.",
                )
            if req_cg.logic_op != cand_ret.condition_group.logic_op:
                return (
                    QualifierCheckStatus.FAIL,
                    "RETURN_CONDITION_LOGIC_DISTORTED",
                    f"Biến đổi logic điều kiện lỗi đổi trả ({req_cg.logic_op.value} -> {cand_ret.condition_group.logic_op.value}) cho '{req.sku_id}'.",
                )
            if set(cand_ret.condition_group.conditions) != set(req_cg.conditions):
                return (
                    QualifierCheckStatus.FAIL,
                    "RETURN_DEFECT_CONDITIONS_MISMATCH",
                    f"Danh sách điều kiện lỗi đổi trả không khớp cho '{req.sku_id}'.",
                )
        return (QualifierCheckStatus.PASS, "RETURN_POLICY_CONDITIONS_PRESERVED", "Bảo toàn đầy đủ điều kiện đổi trả.")

    if kind == QualifierRequirementKind.MEASUREMENT_UNIT_AND_VALUE:
        req_qty = req.spec.quantity
        assert req_qty is not None
        cand_qtys = _extract_structured_quantities(joined, ignore_boiling_temp_warning=True)
        if any(_quantities_compatible(req_qty, cq) for cq in cand_qtys):
            return (QualifierCheckStatus.PASS, "MEASUREMENT_PRESERVED", "Bảo toàn chính xác định lượng và đơn vị.")
        if _detect_bare_number_unit_drop(joined, req_qty):
            return (
                QualifierCheckStatus.FAIL,
                "MEASUREMENT_UNIT_DROPPED",
                f"Làm rơi đơn vị đo '{req_qty.unit}' cho thông số của '{req.sku_id}'.",
            )
        return (
            QualifierCheckStatus.FAIL,
            "MEASUREMENT_VALUE_OR_COMPARATOR_MISMATCH",
            f"Thiếu hoặc sai lệch thông số/toán tử định lượng ({req_qty.comparator.value} {req_qty.value_min}..{req_qty.value_max} {req_qty.unit}) cho '{req.sku_id}'.",
        )

    if kind == QualifierRequirementKind.EXPIRY_AND_TRACEABILITY:
        if req.spec.required_traceability_fields:
            missing_fields: list[str] = []
            for tf in req.spec.required_traceability_fields:
                if tf == "MANUFACTURING_DATE" and re.search(r"\bngày\s+sản\s+xuất\b", lower) is None:
                    missing_fields.append("ngày sản xuất")
                elif tf == "BATCH_CODE" and re.search(r"\bmã\s+lô\b", lower) is None:
                    missing_fields.append("mã lô")
            if missing_fields:
                return (
                    QualifierCheckStatus.FAIL,
                    "TRACEABILITY_ANCHOR_MISSING",
                    f"Thiếu thông tin truy xuất bắt buộc {missing_fields} cho '{req.sku_id}'.",
                )
            return (QualifierCheckStatus.PASS, "TRACEABILITY_ANCHORS_PRESERVED", "Bảo toàn đầy đủ thông tin truy xuất.")
        if req.spec.quantity is not None and req.spec.quantity.dimension == "EXPIRY_DURATION":
            exp_assertions = [
                a.payload
                for a in extract_assertions_from_text(
                    joined,
                    target_sku_id=req.sku_id,
                    matchers=matchers,
                    allow_single_sku_default=True,
                )
                if isinstance(a.payload, ExpiryPayload)
            ]
            if not exp_assertions:
                return (
                    QualifierCheckStatus.FAIL,
                    "EXPIRY_DURATION_MISSING_OR_UNPARSEABLE",
                    f"Thiếu thông số hạn sử dụng hợp lệ cho '{req.sku_id}'.",
                )
            req_q = req.spec.quantity
            for ep in exp_assertions:
                ep_val = ep.value_months if ep.value_months is not None else (Decimal(ep.value_days) if ep.value_days is not None else None)
                ep_unit = "months" if ep.value_months is not None else ("days" if ep.value_days is not None else None)
                if ep_val is None or ep_unit is None:
                    return (
                        QualifierCheckStatus.FAIL,
                        "EXPIRY_DURATION_MISSING_OR_UNPARSEABLE",
                        f"Thiếu thông số hạn sử dụng hợp lệ cho '{req.sku_id}'.",
                    )
                cand_anchor = ep.anchor.value
                if re.search(r"\b(?:kể\s+từ|tính\s+từ|từ|sau\s+khi|sau)\s+(?:khi\s+|ngày\s+)?mở\s+nắp\b", lower):
                    cand_anchor = ExpiryAnchor.AFTER_OPENING.value
                elif re.search(r"\b(?:kể\s+từ|từ)\s+ngày\s+đóng\s+gói\b", lower):
                    cand_anchor = "FROM_PACKAGING"
                elif re.search(r"\b(?:kể\s+từ|từ)\s+ngày\s+sản\s+xuất\b|\bnsx\b", lower):
                    cand_anchor = ExpiryAnchor.FROM_MFG.value
                if (
                    req_q.anchor is not None
                    and req_q.anchor != ExpiryAnchor.UNSPECIFIED.value
                    and cand_anchor != ExpiryAnchor.UNSPECIFIED.value
                    and cand_anchor != req_q.anchor
                ):
                    return (
                        QualifierCheckStatus.FAIL,
                        "EXPIRY_ANCHOR_MISMATCH",
                        f"Sai mốc tính hạn sử dụng (yêu cầu '{req_q.anchor}', nhận '{cand_anchor}') cho '{req.sku_id}'.",
                    )
                if ep_unit != req_q.unit:
                    # Khớp semantics T03 (`evidence_conflict_detector.py:1446-1457`): [28*m, 31*m] khi thiếu calendar anchor -> UNCERTAIN; ngoài khoảng -> FAIL.
                    if {ep_unit, req_q.unit} == {"months", "days"} and req_q.value_min is not None:
                        months_dec = req_q.value_min if req_q.unit == "months" else ep_val
                        days_dec = ep_val if ep_unit == "days" else req_q.value_min
                        if months_dec * Decimal("28") <= days_dec <= months_dec * Decimal("31"):
                            return (
                                QualifierCheckStatus.UNCERTAIN,
                                "EXPIRY_CALENDAR_UNIT_UNCERTAIN",
                                f"Không quy đổi cố định 30 ngày cho cặp tháng/ngày ({req_q.value_min} {req_q.unit} vs {ep_val} {ep_unit}) khi thiếu calendar anchor cho '{req.sku_id}'.",
                            )
                    return (
                        QualifierCheckStatus.FAIL,
                        "EXPIRY_DURATION_MISMATCH",
                        f"Sai lệch hạn sử dụng ({req_q.value_min} {req_q.unit} vs {ep_val} {ep_unit}) cho '{req.sku_id}'.",
                    )
                if ep_val != req_q.value_min:
                    return (
                        QualifierCheckStatus.FAIL,
                        "EXPIRY_DURATION_MISMATCH",
                        f"Sai lệch hạn sử dụng (yêu cầu {req_q.value_min} {req_q.unit}, nhận {ep_val} {ep_unit}) cho '{req.sku_id}'.",
                    )
            return (QualifierCheckStatus.PASS, "EXPIRY_DURATION_PRESERVED", "Bảo toàn chính xác hạn sử dụng và mốc tính.")

    return (
        QualifierCheckStatus.UNCERTAIN,
        "UNSUPPORTED_QUALIFIER_EVALUATION",
        f"Không đủ ngữ pháp hỗ trợ đánh giá '{kind.value}' cho '{req.sku_id}'.",
    )


def _check_unsupported_absolute_claims_on_clauses(
    *,
    sku_slice: SkuQualifierSlice,
    bound_clauses: tuple[str, ...],
) -> Optional[tuple[str, str]]:
    """Kiểm tra khẳng định tuyệt đối không có hỗ trợ ngữ nghĩa trong `ALLOWED` claims (`F-C06`, `A-REV-06`)."""
    for clause in bound_clauses:
        lower = normalize_unicode_clean(clause).lower()
        for abs_code, abs_pat in _ABSOLUTE_CLAIM_PATTERNS:
            m = abs_pat.search(lower)
            if m is None:
                continue
            matched_phrase = normalize_unicode_clean(m.group(0))
            supported = any(
                abs_pat.search(normalize_unicode_clean(claim_txt).lower()) is not None
                for claim_txt in sku_slice.approved_claim_texts
            )
            if not supported:
                return (
                    f"UNSUPPORTED_ABSOLUTE_CLAIM:{abs_code}",
                    f"Khẳng định tuyệt đối '{matched_phrase}' không được chứng minh trong allowed_claims của '{sku_slice.sku_id}'.",
                )
    return None


# ---------------------------------------------------------------------------
# Main Three-Tier Guardrail: QualifierPreservationGuard (T04.5 & T04.6)
# ---------------------------------------------------------------------------


class QualifierPreservationGuard:
    """Bộ bảo vệ bảo toàn qualifier ba tầng tất định (`E04-T04`, tighten-only)."""

    RULE_VERSION: Final[str] = "e04-t04-qpg-v1"

    def __init__(self) -> None:
        self._conflict_detector = EvidenceConflictDetector()

    def prepare_requirements(
        self,
        *,
        story_plan: StoryPlan,
        sku_evidence_inputs: Sequence[EvidenceConflictInput | SkuEvidenceView],
        evaluation_time: StrictAwareDatetime,
        catalog_entities: Sequence[CatalogEntityMetadata] = (),
        trusted_view_metadata_by_sku: Optional[Mapping[str, TrustedViewMetadata]] = None,
        session_epoch: Optional[int] = None,
    ) -> PreparedQualifierRequirements:
        """Stage 1: Trích xuất yêu cầu có cấu trúc từ nguồn chân lý đã xác thực và niêm phong HMAC."""
        if not isinstance(evaluation_time, datetime) or evaluation_time.tzinfo is None or evaluation_time.utcoffset() is None:
            raise UnverifiableEvidenceContextError(
                "evaluation_time bắt buộc phải là timezone-aware datetime tường minh.",
                code="UNVERIFIED_EVALUATION_TIME",
            )
        if story_plan.approval_status != StoryPlanApprovalStatus.APPROVED:
            raise UnverifiableEvidenceContextError(
                f"StoryPlan '{story_plan.plan_id}' chưa đạt trạng thái APPROVED ({story_plan.approval_status.value}).",
                code="STORY_PLAN_NOT_APPROVED",
            )
        if story_plan.approved_by is None or story_plan.approved_at is None:
            raise UnverifiableEvidenceContextError(
                f"StoryPlan '{story_plan.plan_id}' thiếu dấu vết approved_by/approved_at.",
                code="STORY_PLAN_MISSING_APPROVAL_PROVENANCE",
            )
        if session_epoch is not None and (isinstance(session_epoch, bool) or session_epoch < 1):
            raise EvidenceScopeMismatchError(
                "session_epoch phải là số nguyên dương >= 1.",
                code="INVALID_SESSION_EPOCH",
            )

        tenant_id = story_plan.tenant_id
        tenant_catalog_arg = tuple(
            sorted((ent for ent in catalog_entities if ent.tenant_id == tenant_id), key=lambda e: e.sku_id)
        )
        redacted_foreign_count = sum(1 for ent in catalog_entities if ent.tenant_id != tenant_id)

        prepared_by_sku: dict[str, PreparedEvidence] = {}
        raw_input_by_sku: dict[str, EvidenceConflictInput] = {}

        for raw_item in sku_evidence_inputs:
            if isinstance(raw_item, SkuEvidenceView):
                if raw_item.tenant_id != tenant_id:
                    redacted_foreign_count += 1
                    continue
                tm = trusted_view_metadata_by_sku.get(raw_item.sku_id) if trusted_view_metadata_by_sku else None
                if tm is None or not tm.claims_certified_approved:
                    raise UnverifiableEvidenceContextError(
                        f"SkuEvidenceView cho '{raw_item.sku_id}' thiếu TrustedViewMetadata certified (claims_certified_approved=True).",
                        code="UNVERIFIED_VIEW_QUALIFIER_CLAIMS",
                    )
                ev_input = EvidenceConflictInput.from_sku_evidence_view(raw_item, trusted_metadata=tm)
            else:
                if raw_item.target_tenant_id != tenant_id:
                    redacted_foreign_count += 1
                    continue
                ev_input = raw_item

            sku_id = ev_input.target_sku_id
            if sku_id in prepared_by_sku:
                raise EvidenceScopeMismatchError(
                    f"Phát hiện trùng lặp ngữ cảnh cho SKU '{sku_id}'.",
                    code="DUPLICATE_SKU_CONTEXT",
                )
            _validate_no_duplicate_or_conflicting_records(ev_input)
            prep = self._conflict_detector.prepare_evidence(
                ev_input,
                evaluation_time=evaluation_time,
                catalog_entities=tenant_catalog_arg,
            )
            redacted_foreign_count += prep.redacted_foreign_tenant_count
            prepared_by_sku[sku_id] = prep
            raw_input_by_sku[sku_id] = ev_input

        merged_catalog = _merge_catalog_entities(tenant_id, prepared_by_sku, tenant_catalog_arg)
        catalog_fp = compute_catalog_fingerprint(merged_catalog, tenant_id=tenant_id)

        sku_slices: list[SkuQualifierSlice] = []
        valid_starts: list[datetime] = []
        valid_ends: list[datetime] = []
        future_activations: list[datetime] = []

        for sku_id in sorted(prepared_by_sku):
            prep = prepared_by_sku[sku_id]
            ev_input = raw_input_by_sku[sku_id]
            expected_kv = prep.snapshot_versions.knowledge_version

            if prep.validity_intersection_start is not None:
                valid_starts.append(prep.validity_intersection_start)
            if prep.validity_intersection_end is not None:
                valid_ends.append(prep.validity_intersection_end)
            if prep.next_future_activation_at is not None:
                future_activations.append(prep.next_future_activation_at)

            matchers = build_entity_matchers(
                tenant_id=tenant_id,
                target_sku_id=sku_id,
                target_sku_name=prep.sku_name,
                catalog_entities=merged_catalog,
            )

            all_reqs: list[QualifierRequirement] = []
            # Trích xuất từ ProductFact (giá/weight_display/expiry_display/storage_instructions/ingredients).
            fact = ev_input.fact
            fact_src = f"fact:{sku_id}:v{fact.knowledge_version}"
            for f_text in (fact.weight_display, fact.expiry_display, fact.storage_instructions, *fact.ingredients):
                all_reqs.extend(
                    _extract_requirements_from_source_text(
                        text=f_text,
                        tenant_id=tenant_id,
                        sku_id=sku_id,
                        source_kind=EvidenceSourceKind.PRODUCT_FACT,
                        source_id=fact_src,
                        snapshot_versions=prep.snapshot_versions,
                        matchers=matchers,
                    )
                )

            # Trích xuất từ active EvidenceChunks.
            active_chunk_set = set(prep.active_chunk_ids)
            ocop_source_texts: list[str] = []
            for ch in ev_input.chunks:
                if ch.tenant_id is not None and ch.tenant_id != tenant_id:
                    continue
                if ch.sku_id is not None and ch.sku_id != sku_id:
                    continue
                if ch.evidence_id not in active_chunk_set:
                    continue
                ch_src = f"chunk:{ch.evidence_id}:v{ch.knowledge_version or expected_kv}"
                clean_content = normalize_unicode_clean(ch.content)
                if _POSITIVE_OCOP_RE.search(clean_content.lower()) is not None or "ocop" in ch.section.lower():
                    ocop_source_texts.append(clean_content)
                all_reqs.extend(
                    _extract_requirements_from_source_text(
                        text=clean_content,
                        tenant_id=tenant_id,
                        sku_id=sku_id,
                        source_kind=EvidenceSourceKind.EVIDENCE_CHUNK,
                        source_id=ch_src,
                        snapshot_versions=prep.snapshot_versions,
                        matchers=matchers,
                        trigger_topic_id=ch.topic_id,
                    )
                )

            # Trích xuất từ active Approved Claims (loại PROHIBITED vì thuộc ProhibitedTopicGuard).
            allowed_claims_pairs: list[tuple[str, str]] = []
            approved_claim_texts: list[str] = []
            for cl in ev_input.claims:
                if cl.tenant_id is not None and cl.tenant_id != tenant_id:
                    continue
                if cl.sku_id != sku_id:
                    continue
                if cl.approval_kind != ApprovalMetadataKind.EXPLICIT:
                    raise UnverifiableEvidenceContextError(
                        f"ClaimRecord '{cl.claim_id}' thiếu trạng thái phê duyệt tường minh.",
                        code="CLAIM_MISSING_APPROVAL",
                    )
                if (cl.approval_status or "").strip().upper() != "APPROVED":
                    continue
                if cl.knowledge_version != expected_kv:
                    continue
                if cl.validity_kind in (
                    ValidityBoundKind.EXPLICIT_BOUNDED,
                    ValidityBoundKind.EXPLICIT_UNBOUNDED_END,
                ):
                    if cl.valid_from is not None and evaluation_time < cl.valid_from:
                        continue
                    if cl.valid_until is not None and evaluation_time > cl.valid_until:
                        continue
                if cl.category.upper() == "PROHIBITED":
                    continue

                clean_cl = normalize_unicode_clean(cl.claim_text)
                allowed_claims_pairs.append((cl.claim_id, clean_cl))
                approved_claim_texts.append(clean_cl)
                if _POSITIVE_OCOP_RE.search(clean_cl.lower()) is not None or cl.requires_ocop_verified:
                    ocop_source_texts.append(clean_cl)

                cl_src = f"claim:{cl.claim_id}:v{cl.knowledge_version or expected_kv}"
                all_reqs.extend(
                    _extract_requirements_from_source_text(
                        text=clean_cl,
                        tenant_id=tenant_id,
                        sku_id=sku_id,
                        source_kind=EvidenceSourceKind.CLAIM_REGISTRY,
                        source_id=cl_src,
                        snapshot_versions=prep.snapshot_versions,
                        matchers=matchers,
                        trigger_topic_id=cl.topic_id,
                        trigger_claim_id=cl.claim_id,
                    )
                )

            # Kiểm tra Synthetic Scope & OCOP Metadata Consistency (`A-REV-06`).
            elig = ev_input.eligibility
            has_synth_code = bool(elig.ocop_code and elig.ocop_code.upper().startswith("SYNTH-"))
            has_synth_text = any(_SYNTHETIC_INDICATORS_RE.search(t.lower()) is not None for t in ocop_source_texts)
            has_real_text = any(_EXPLICIT_REAL_CERT_RE.search(t.lower()) is not None for t in ocop_source_texts)

            synth_conflict = False
            synth_insufficient = False
            is_synth_ev: Optional[bool] = None

            if (not story_plan.is_synthetic) and (has_synth_code or has_synth_text):
                synth_conflict = True
            elif story_plan.is_synthetic and has_real_text:
                synth_conflict = True
            elif has_synth_code or has_synth_text:
                is_synth_ev = True
            elif story_plan.is_synthetic:
                # Plan đánh dấu is_synthetic=True nhưng không có bằng chứng SYNTH-* hay nhãn mô phỏng -> provenance chưa đủ.
                synth_insufficient = True

            if is_synth_ev or synth_conflict or synth_insufficient or elig.ocop_status.upper() != "VERIFIED":
                src_star: Optional[int] = None
                src_level: Optional[str] = None
                src_code: Optional[str] = elig.ocop_code
                for o_txt in ocop_source_texts:
                    for a in extract_assertions_from_text(
                        o_txt, target_sku_id=sku_id, matchers=matchers, allow_single_sku_default=True
                    ):
                        if isinstance(a.payload, OcopPayload):
                            if src_star is None and a.payload.star_rating is not None:
                                src_star = a.payload.star_rating
                            if src_level is None and a.payload.ocop_level is not None:
                                src_level = a.payload.ocop_level
                            if src_code is None and a.payload.ocop_code is not None:
                                src_code = a.payload.ocop_code
                ocop_spec = QualifierSemanticSpec(
                    action_object="OCOP_SYNTHETIC_SCOPE_DISCLOSURE",
                    polarity=RequirementPolarity.SCOPE_DISCLOSURE,
                    modality=RequirementModality.MUST,
                    ocop_code=src_code,
                    ocop_star_rating=src_star,
                    ocop_level=src_level,
                    is_synthetic_confirmed=is_synth_ev,
                )
                ocop_req_id = _make_requirement_id(
                    tenant_id=tenant_id,
                    sku_id=sku_id,
                    snapshot_versions=prep.snapshot_versions,
                    source_kind=EvidenceSourceKind.ELIGIBILITY_SNAPSHOT,
                    source_id=f"eligibility:{sku_id}:ov{elig.ocop_version}",
                    category=QualifierCategory.REGULATORY_SYNTHETIC_SCOPE,
                    requirement_kind=QualifierRequirementKind.SYNTHETIC_OCOP_SCOPE,
                    spec=ocop_spec,
                )
                all_reqs.append(
                    QualifierRequirement(
                        requirement_id=ocop_req_id,
                        tenant_id=tenant_id,
                        sku_id=sku_id,
                        category=QualifierCategory.REGULATORY_SYNTHETIC_SCOPE,
                        requirement_kind=QualifierRequirementKind.SYNTHETIC_OCOP_SCOPE,
                        source_kind=EvidenceSourceKind.ELIGIBILITY_SNAPSHOT,
                        source_id=f"eligibility:{sku_id}:ov{elig.ocop_version}",
                        source_span=f"ocop_status={elig.ocop_status}; ocop_code={elig.ocop_code}",
                        source_snapshot_versions=prep.snapshot_versions,
                        spec=ocop_spec,
                    )
                )

            # Deduplicate theo requirement_id giữ thứ tự tất định.
            dedup_reqs: dict[str, QualifierRequirement] = {}
            for req in all_reqs:
                dedup_reqs[req.requirement_id] = req
            sorted_reqs = tuple(sorted(dedup_reqs.values(), key=lambda r: (r.category.value, r.requirement_kind.value, r.requirement_id)))

            allowed_claims_pairs.sort(key=lambda item: item[0])
            sku_slices.append(
                SkuQualifierSlice(
                    sku_id=sku_id,
                    sku_name=prep.sku_name,
                    snapshot_versions=prep.snapshot_versions,
                    source_fingerprint=prep.source_fingerprint,
                    catalog_fingerprint=prep.catalog_fingerprint,
                    ocop_status=elig.ocop_status,
                    ocop_code=elig.ocop_code,
                    is_synthetic_evidence=is_synth_ev,
                    synthetic_metadata_conflict=synth_conflict,
                    synthetic_provenance_insufficient=synth_insufficient,
                    active_chunk_ids=prep.active_chunk_ids,
                    allowed_claims_by_id=tuple(allowed_claims_pairs),
                    approved_claim_texts=tuple(sorted(set(approved_claim_texts))),
                    requirements=sorted_reqs,
                    validity_intersection_start=prep.validity_intersection_start,
                    validity_intersection_end=prep.validity_intersection_end,
                    next_future_activation_at=prep.next_future_activation_at,
                )
            )

        slice_by_sku = {sl.sku_id: sl for sl in sku_slices}

        # Phân giải nghĩa vụ từng StoryTopic dựa trên title + talking_points + resolved allowed_claim_ids (`A-REV-04`).
        topic_fps: list[tuple[str, str]] = []
        topic_skus: list[tuple[str, Optional[str]]] = []
        topic_obs: list[tuple[str, tuple[str, ...]]] = []
        topic_unres: list[tuple[str, tuple[str, ...]]] = []
        mandatory_topics: list[str] = []

        for arc in story_plan.arcs:
            for topic in arc.topics:
                topic_fps.append((topic.topic_id, compute_topic_content_fingerprint(topic)))
                topic_skus.append((topic.topic_id, topic.sku_id))
                if topic.is_mandatory:
                    mandatory_topics.append(topic.topic_id)
                allowed_map: dict[str, str] = {}
                if topic.sku_id is not None and topic.sku_id in slice_by_sku:
                    allowed_map = dict(slice_by_sku[topic.sku_id].allowed_claims_by_id)
                else:
                    for sl in sku_slices:
                        allowed_map.update(dict(sl.allowed_claims_by_id))

                unresolved: list[str] = []
                resolved_texts: list[str] = [topic.title, *topic.talking_points]
                for cid in topic.allowed_claim_ids:
                    if cid in allowed_map:
                        resolved_texts.append(allowed_map[cid])
                    else:
                        unresolved.append(cid)

                combined_topic_text = " . ".join(resolved_texts)
                candidate_skus = (
                    (topic.sku_id,)
                    if topic.sku_id is not None and topic.sku_id in slice_by_sku
                    else ()
                )
                req_ids: list[str] = []
                for t_sku in candidate_skus:
                    sl = slice_by_sku[t_sku]
                    for req in sl.requirements:
                        if _is_topic_requiring_requirement(topic, combined_topic_text, req):
                            req_ids.append(req.requirement_id)

                topic_obs.append((topic.topic_id, tuple(sorted(set(req_ids)))))
                topic_unres.append((topic.topic_id, tuple(sorted(set(unresolved)))))

        topic_fps.sort(key=lambda item: item[0])
        topic_skus.sort(key=lambda item: item[0])
        topic_obs.sort(key=lambda item: item[0])
        topic_unres.sort(key=lambda item: item[0])
        mandatory_topic_ids = tuple(sorted(set(mandatory_topics)))

        plan_fp = compute_story_plan_fingerprint(story_plan)
        req_fp = _canonical_json_sha256(
            {
                "rule_version": self.RULE_VERSION,
                "tenant_id": tenant_id,
                "plan_id": story_plan.plan_id,
                "plan_revision": story_plan.plan_revision,
                "plan_content_fingerprint": plan_fp,
                "catalog_fingerprint": catalog_fp,
                "slices": [
                    {
                        "sku_id": sl.sku_id,
                        "source_fp": sl.source_fingerprint,
                        "reqs": [f"{r.requirement_id}:{int(r.always_required_by_approved_source)}" for r in sl.requirements],
                    }
                    for sl in sku_slices
                ],
                "topic_obligations": topic_obs,
                "mandatory_topic_ids": list(mandatory_topic_ids),
            }
        )
        prepared_id = "qpg-prep-" + _canonical_json_sha256(
            {"req_fp": req_fp, "prepared_at": _dt_canonical(evaluation_time)}
        )[:16]

        placeholder_seal = "0" * 64
        draft_prep = PreparedQualifierRequirements(
            prepared_id=prepared_id,
            rule_version=self.RULE_VERSION,
            tenant_id=tenant_id,
            session_id=story_plan.session_id,
            session_epoch=session_epoch,
            plan_id=story_plan.plan_id,
            plan_revision=story_plan.plan_revision,
            plan_approval_status=story_plan.approval_status,
            plan_approved_by=story_plan.approved_by,
            plan_approved_at=story_plan.approved_at,
            plan_is_synthetic=story_plan.is_synthetic,
            plan_content_fingerprint=plan_fp,
            requirements_fingerprint=req_fp,
            sku_slices=tuple(sku_slices),
            topic_fingerprints=tuple(topic_fps),
            topic_sku_map=tuple(topic_skus),
            topic_obligations=tuple(topic_obs),
            topic_unresolved_claims=tuple(topic_unres),
            mandatory_topic_ids=mandatory_topic_ids,
            catalog_entities=merged_catalog,
            catalog_fingerprint=catalog_fp,
            prepared_at=evaluation_time,
            validity_intersection_start=max(valid_starts) if valid_starts else None,
            validity_intersection_end=min(valid_ends) if valid_ends else None,
            next_future_activation_at=min(future_activations) if future_activations else None,
            redacted_foreign_tenant_count=redacted_foreign_count,
            integrity_seal=placeholder_seal,
        )
        seal = _compute_qpg_hmac(draft_prep)
        payload = draft_prep.model_dump()
        payload["integrity_seal"] = seal
        return PreparedQualifierRequirements.model_validate(payload)

    def check_candidate(
        self,
        candidate: SpeechCandidate,
        *,
        prepared: PreparedQualifierRequirements,
        current_context: CurrentQualifierContext,
        topic: Optional[StoryTopic] = None,
        original_candidate: Optional[SpeechCandidate] = None,
    ) -> QualifierCheckResult:
        """Kiểm tra bảo toàn qualifier ba tầng và trả canonical `QualifierCheckResult` (`T02`)."""
        outcome = self.check_candidate_with_diagnostics(
            candidate,
            prepared=prepared,
            current_context=current_context,
            topic=topic,
            original_candidate=original_candidate,
        )
        return outcome.result

    def check_candidate_with_diagnostics(
        self,
        candidate: SpeechCandidate,
        *,
        prepared: PreparedQualifierRequirements,
        current_context: CurrentQualifierContext,
        topic: Optional[StoryTopic] = None,
        original_candidate: Optional[SpeechCandidate] = None,
    ) -> QualifierCheckOutcome:
        """Kiểm tra bảo toàn qualifier ba tầng kèm diagnostics chi tiết từng requirement (`A-REV-04..07`)."""
        referenced_skus = tuple(candidate.sku_refs)
        self._validate_context_and_freshness(
            prepared=prepared,
            current_context=current_context,
            required_sku_ids=referenced_skus,
            topic=topic,
            candidate=candidate,
            original_candidate=original_candidate,
        )

        slice_by_sku = {sl.sku_id: sl for sl in prepared.sku_slices}
        target_sku = referenced_skus[0] if referenced_skus else (
            prepared.sku_slices[0].sku_id if prepared.sku_slices else "SHOP_WIDE"
        )
        target_name = slice_by_sku[target_sku].sku_name if target_sku in slice_by_sku else "Shop Catalog"
        matchers = build_entity_matchers(
            tenant_id=prepared.tenant_id,
            target_sku_id=target_sku,
            target_sku_name=target_name,
            catalog_entities=prepared.catalog_entities,
        )

        # Kiểm tra nhắc SKU chưa nằm trong candidate.sku_refs (`A-REV-02` / `A-REV-07`).
        mentioned_skus = _match_skus_in_text(candidate.text, matchers)
        unreferenced_mentioned = tuple(sorted(s for s in mentioned_skus if s not in referenced_skus))

        allow_single_default = candidate.scope_mode == TargetScopeMode.SINGLE_SKU
        clause_bindings = _segment_clauses_with_entity_binding(
            candidate.text,
            referenced_skus=referenced_skus,
            matchers=matchers,
            allow_single_sku_default=allow_single_default,
        )
        clauses_by_sku: dict[str, list[str]] = {s: [] for s in referenced_skus}
        ambiguous_clauses: list[str] = []
        for clause_text, bound_sku, status in clause_bindings:
            if status == EntityBindingStatus.EXACT_TARGET and bound_sku is not None and bound_sku in clauses_by_sku:
                clauses_by_sku[bound_sku].append(clause_text)
            elif status == EntityBindingStatus.AMBIGUOUS_ENTITY:
                ambiguous_clauses.append(clause_text)

        orig_clauses_by_sku: dict[str, list[str]] = {s: [] for s in referenced_skus}
        orig_binding_by_sku: dict[str, Any] = {}
        if original_candidate is not None:
            orig_bindings = _segment_clauses_with_entity_binding(
                original_candidate.text,
                referenced_skus=tuple(original_candidate.sku_refs),
                matchers=matchers,
                allow_single_sku_default=(original_candidate.scope_mode == TargetScopeMode.SINGLE_SKU),
            )
            for c_txt, b_sku, b_st in orig_bindings:
                if b_st == EntityBindingStatus.EXACT_TARGET and b_sku is not None and b_sku in orig_clauses_by_sku:
                    orig_clauses_by_sku[b_sku].append(c_txt)
            orig_binding_by_sku = {b.sku_id: b for b in original_candidate.sku_bindings}

        topic_obs_map = dict(prepared.topic_obligations)
        topic_unres_map = dict(prepared.topic_unresolved_claims)
        mandatory_topic_set = set(prepared.mandatory_topic_ids)
        topic_sku_dict = dict(prepared.topic_sku_map)
        effective_topic_ids: list[str] = []
        if topic is not None:
            effective_topic_ids.append(topic.topic_id)
        for cov_tid in candidate.proposed_coverage.covered_topic_ids:
            if cov_tid not in effective_topic_ids:
                effective_topic_ids.append(cov_tid)

        topic_required_ids: set[str] = set()
        topic_unresolved_list: list[str] = []
        for eff_tid in effective_topic_ids:
            topic_required_ids.update(topic_obs_map.get(eff_tid, ()))
            for u_cid in topic_unres_map.get(eff_tid, ()):
                if u_cid not in topic_unresolved_list:
                    topic_unresolved_list.append(u_cid)
        topic_unresolved_ids = tuple(topic_unresolved_list)

        missing_or_violated: list[str] = []
        category_items: list[tuple[QualifierCategory, str]] = []
        uncertain_notes: list[str] = []
        evaluations: list[QualifierRequirementEvaluation] = []

        for u_sku in unreferenced_mentioned:
            uncertain_notes.append(f"UNREFERENCED_CROSS_SKU_MENTION:{u_sku}")
        for u_cid in topic_unresolved_ids:
            uncertain_notes.append(f"UNRESOLVED_TOPIC_ALLOWED_CLAIM_ID:{u_cid}")

        # Kiểm tra mệnh đề mơ hồ chứa khẳng định tuyệt đối hoặc rủi ro an toàn / OCOP / đổi trả (`F-C05`, `A-REV-04`).
        for amb_c in ambiguous_clauses:
            amb_lower = normalize_unicode_clean(amb_c).lower()
            for abs_code, abs_pat in _ABSOLUTE_CLAIM_PATTERNS:
                m_abs = abs_pat.search(amb_lower)
                if m_abs is None:
                    continue
                matched_phrase = normalize_unicode_clean(m_abs.group(0))
                if not referenced_skus:
                    msg = f"[GLOBAL] UNSUPPORTED_ABSOLUTE_CLAIM:{abs_code}: '{matched_phrase}'"
                    missing_or_violated.append(msg)
                    category_items.append((QualifierCategory.REGULATORY_SYNTHETIC_SCOPE, msg))
                else:
                    supporting = [
                        s_id
                        for s_id in referenced_skus
                        if any(
                            abs_pat.search(normalize_unicode_clean(ct).lower()) is not None
                            for ct in slice_by_sku[s_id].approved_claim_texts
                        )
                    ]
                    if not supporting:
                        msg = (
                            f"[AMBIGUOUS] UNSUPPORTED_ABSOLUTE_CLAIM:{abs_code}: Khẳng định tuyệt đối "
                            f"'{matched_phrase}' không được chứng minh cho bất kỳ SKU nào."
                        )
                        missing_or_violated.append(msg)
                        category_items.append((QualifierCategory.REGULATORY_SYNTHETIC_SCOPE, msg))
                        evaluations.append(
                            QualifierRequirementEvaluation(
                                requirement_id=f"abs-ambiguous-{abs_code.lower()}",
                                sku_id=referenced_skus[0],
                                category=QualifierCategory.REGULATORY_SYNTHETIC_SCOPE,
                                requirement_kind=QualifierRequirementKind.UNSUPPORTED_ABSOLUTE_CLAIM,
                                applicability=QualifierApplicability.CLAIM_TRIGGERED,
                                status=QualifierCheckStatus.FAIL,
                                reason_code=f"UNSUPPORTED_ABSOLUTE_CLAIM:{abs_code}",
                                detail=msg,
                            )
                        )
                    else:
                        uncertain_notes.append(
                            f"AMBIGUOUS_ENTITY_ABSOLUTE_CLAIM_RISK:{abs_code}: '{normalize_unicode_clean(amb_c)}'"
                        )
            if (
                _POSITIVE_OCOP_RE.search(amb_lower)
                or _POSITIVE_RETURN_RE.search(amb_lower)
                or _has_broad_safety_assertion(amb_lower)
                or re.search(r"\b(?:dị\s+ứng|trẻ\s+em|trẻ\s+dưới|gói\s+hút\s+ẩm|mang\s+thai|bà\s+bầu|caffeine)\b", amb_lower)
            ):
                uncertain_notes.append(
                    f"AMBIGUOUS_ENTITY_RISK_ASSERTION: '{normalize_unicode_clean(amb_c)}'"
                )

        cand_binding_by_sku = {b.sku_id: b for b in candidate.sku_bindings}

        for sku_id in sorted(referenced_skus):
            sl = slice_by_sku[sku_id]
            sku_clauses = tuple(clauses_by_sku[sku_id])
            sku_joined = " . ".join(sku_clauses)
            sku_lower = normalize_unicode_clean(sku_joined).lower()
            cand_binding = cand_binding_by_sku.get(sku_id)
            mentions_ocop_flag = bool(cand_binding.mentions_ocop) if cand_binding is not None else False

            # F-11 consistency: mentions_ocop=False nhưng text vẫn khẳng định OCOP tích cực -> không bỏ qua text!
            has_pos_ocop_text = any(
                _POSITIVE_OCOP_RE.search(c.lower()) is not None
                and not _clause_is_clean_refusal(c, QualifierRequirementKind.SYNTHETIC_OCOP_SCOPE)
                for c in sku_clauses
            )
            if has_pos_ocop_text and cand_binding is not None and not cand_binding.mentions_ocop:
                msg = f"[{sku_id}] OCOP_BINDING_MISMATCH: mentions_ocop=False nhưng lời thoại vẫn khẳng định OCOP."
                missing_or_violated.append(msg)
                category_items.append((QualifierCategory.REGULATORY_SYNTHETIC_SCOPE, msg))

            # Tier 2: Unsupported Absolute Claims luôn được kiểm tra trên toàn bộ mệnh đề thuộc SKU.
            abs_res = _check_unsupported_absolute_claims_on_clauses(
                sku_slice=sl,
                bound_clauses=sku_clauses,
            )
            if abs_res is not None:
                code, detail = abs_res
                msg = f"[{sku_id}] {code}: {detail}"
                missing_or_violated.append(msg)
                category_items.append((QualifierCategory.REGULATORY_SYNTHETIC_SCOPE, msg))
                evaluations.append(
                    QualifierRequirementEvaluation(
                        requirement_id=f"abs-{sku_id}",
                        sku_id=sku_id,
                        category=QualifierCategory.REGULATORY_SYNTHETIC_SCOPE,
                        requirement_kind=QualifierRequirementKind.UNSUPPORTED_ABSOLUTE_CLAIM,
                        applicability=QualifierApplicability.CLAIM_TRIGGERED,
                        status=QualifierCheckStatus.FAIL,
                        reason_code=code,
                        detail=detail,
                    )
                )

            # Nếu không có mệnh đề gắn SKU nào nhưng vẫn có topic_required -> vẫn chạy đánh giá trên sku_clauses rỗng.
            has_broad_safety = _has_broad_safety_assertion(sku_joined)
            mandatory_sku_topic_req_ids = {
                rid
                for m_tid in mandatory_topic_set
                if topic_sku_dict.get(m_tid) in (None, sku_id)
                for rid in topic_obs_map.get(m_tid, ())
            }

            orig_clauses = tuple(orig_clauses_by_sku.get(sku_id, ()))
            orig_joined = " . ".join(orig_clauses)
            orig_binding = orig_binding_by_sku.get(sku_id)
            orig_mentions_ocop = bool(orig_binding.mentions_ocop) if orig_binding is not None else False

            for req in sl.requirements:
                is_topic_req = req.requirement_id in topic_required_ids
                is_triggered_in_cand = self._is_claim_triggered(
                    req=req,
                    all_sku_requirements=sl.requirements,
                    clauses=sku_clauses,
                    joined_lower=sku_lower,
                    has_broad_safety=has_broad_safety,
                    mentions_ocop_flag=mentions_ocop_flag,
                )
                is_triggered_in_orig = False
                if original_candidate is not None:
                    orig_lower = normalize_unicode_clean(orig_joined).lower()
                    is_triggered_in_orig = self._is_claim_triggered(
                        req=req,
                        all_sku_requirements=sl.requirements,
                        clauses=orig_clauses,
                        joined_lower=orig_lower,
                        has_broad_safety=_has_broad_safety_assertion(orig_joined),
                        mentions_ocop_flag=orig_mentions_ocop,
                    )

                req_src_parts = req.source_id.split(":")
                req_src_id = req_src_parts[1] if len(req_src_parts) >= 2 else ""
                is_chunk_or_claim_src = req.source_id.startswith(("chunk:", "claim:"))
                source_cited_in_cand = bool(
                    cand_binding is not None
                    and is_chunk_or_claim_src
                    and req_src_id in cand_binding.cited_evidence_ids
                )
                source_cited_in_orig = bool(
                    orig_binding is not None
                    and is_chunk_or_claim_src
                    and req_src_id in orig_binding.cited_evidence_ids
                )
                shares_span_kw = any(
                    kw in sku_lower
                    for kw in re.findall(r"[^\W\d_]{4,}", req.source_span.lower(), flags=re.UNICODE)
                    if kw not in {"không", "dùng", "người", "cần", "cho", "với", "hoặc"}
                )

                if req.always_required_by_approved_source:
                    applicability = QualifierApplicability.ALWAYS_REQUIRED
                elif is_topic_req:
                    applicability = QualifierApplicability.TOPIC_REQUIRED
                elif original_candidate is not None and is_triggered_in_orig and is_triggered_in_cand:
                    applicability = QualifierApplicability.REWRITE_REQUIRED
                elif is_triggered_in_cand:
                    applicability = QualifierApplicability.CLAIM_TRIGGERED
                elif (
                    req.requirement_kind == QualifierRequirementKind.UNPARSEABLE_CRITICAL_RISK
                    and (
                        topic is None
                        or source_cited_in_cand
                        or source_cited_in_orig
                        or bool(topic_unresolved_ids)
                        or shares_span_kw
                        or req.source_kind == EvidenceSourceKind.PRODUCT_FACT
                    )
                ):
                    # Không đồng nhất unsupported critical parsing với NOT_APPLICABLE (`FINAL-03`).
                    applicability = QualifierApplicability.UNCERTAIN_APPLICABILITY
                elif req.source_id.startswith("claim:") and req_src_id in topic_unresolved_ids:
                    applicability = QualifierApplicability.UNCERTAIN_APPLICABILITY
                elif (
                    candidate.origin in (CandidateOrigin.RESUME_BRIDGE, CandidateOrigin.PREAPPROVED_FALLBACK)
                    and topic is None
                    and not candidate.proposed_coverage.covered_topic_ids
                    and (
                        (req.category == QualifierCategory.CRITICAL_SAFETY and source_cited_in_cand)
                        or (
                            not current_context.topic_independent_turn_authorized
                            and req.requirement_id in mandatory_sku_topic_req_ids
                        )
                    )
                ):
                    applicability = QualifierApplicability.UNCERTAIN_APPLICABILITY
                elif original_candidate is not None and is_triggered_in_orig and not is_triggered_in_cand:
                    # Optional claim đã được loại bỏ sạch trong rewrite (không còn TOPIC_REQUIRED và không còn CLAIM_TRIGGERED).
                    applicability = QualifierApplicability.NOT_APPLICABLE
                else:
                    applicability = QualifierApplicability.NOT_APPLICABLE

                if applicability == QualifierApplicability.NOT_APPLICABLE:
                    evaluations.append(
                        QualifierRequirementEvaluation(
                            requirement_id=req.requirement_id,
                            sku_id=sku_id,
                            category=req.category,
                            requirement_kind=req.requirement_kind,
                            applicability=QualifierApplicability.NOT_APPLICABLE,
                            status=QualifierCheckStatus.PASS,
                            reason_code="NOT_APPLICABLE",
                            detail="Không kích hoạt nghĩa vụ cho lượt/ứng viên này.",
                        )
                    )
                    continue

                ev_status, reason_code, detail = _check_requirement_on_clauses(
                    req=req,
                    sku_slice=sl,
                    bound_clauses=sku_clauses,
                    candidate_binding_mentions_ocop=mentions_ocop_flag,
                    applicability=applicability,
                    matchers=matchers,
                )
                if (
                    applicability == QualifierApplicability.UNCERTAIN_APPLICABILITY
                    and ev_status == QualifierCheckStatus.FAIL
                    and req.requirement_kind != QualifierRequirementKind.UNPARSEABLE_CRITICAL_RISK
                    and not reason_code.startswith("BROAD_SAFETY_CONFLICTS_WITH_")
                    and not reason_code.endswith("_INVERTED")
                    and not reason_code.startswith("SAFETY_")
                ):
                    ev_status = QualifierCheckStatus.UNCERTAIN
                    reason_code = f"UNCERTAIN_APPLICABILITY_{reason_code}"
                    detail = f"Không đủ căn cứ xác định miễn trừ nghĩa vụ ({detail})."
                evaluations.append(
                    QualifierRequirementEvaluation(
                        requirement_id=req.requirement_id,
                        sku_id=sku_id,
                        category=req.category,
                        requirement_kind=req.requirement_kind,
                        applicability=applicability,
                        status=ev_status,
                        reason_code=reason_code,
                        detail=detail,
                    )
                )
                if ev_status == QualifierCheckStatus.FAIL:
                    msg = f"[{sku_id}] {reason_code}: {detail}"
                    missing_or_violated.append(msg)
                    category_items.append((req.category, msg))
                elif ev_status == QualifierCheckStatus.UNCERTAIN:
                    uncertain_notes.append(f"[{sku_id}] {reason_code}: {detail}")

        # Đối với SHOP_WIDE_POLICY hoặc UNRESOLVED_SKU: vẫn bắt assertion tuyệt đối chưa được phép và kiểm tra rò rỉ SKU.
        if not referenced_skus and candidate.text:
            lower_full = normalize_unicode_clean(candidate.text).lower()
            for abs_code, abs_pat in _ABSOLUTE_CLAIM_PATTERNS:
                m = abs_pat.search(lower_full)
                if m is not None:
                    msg = f"[GLOBAL] UNSUPPORTED_ABSOLUTE_CLAIM:{abs_code}: '{normalize_unicode_clean(m.group(0))}'"
                    missing_or_violated.append(msg)
                    category_items.append((QualifierCategory.REGULATORY_SYNTHETIC_SCOPE, msg))

        unique_violations = tuple(dict.fromkeys(missing_or_violated))
        unique_cat_items = tuple(dict.fromkeys(category_items))
        unique_uncertain = tuple(dict.fromkeys(uncertain_notes))
        all_checked = len(unreferenced_mentioned) == 0 and all(s in slice_by_sku for s in referenced_skus)

        # A-REV-07: Nếu có cả vi phạm xác nhận (FAIL) và uncertainty -> giữ nguyên status=FAIL và bảo toàn uncertain_notes!
        if unique_violations:
            final_status = QualifierCheckStatus.FAIL
            passed = False
        elif unique_uncertain or not all_checked:
            final_status = QualifierCheckStatus.UNCERTAIN
            passed = False
            if not unique_uncertain:
                unique_uncertain = ("INCOMPLETE_MULTI_SKU_COVERAGE",)
        else:
            final_status = QualifierCheckStatus.PASS
            passed = True

        result = QualifierCheckResult(
            passed=passed,
            status=final_status,
            missing_or_violated=unique_violations,
            category_items=unique_cat_items,
            uncertain_notes=unique_uncertain,
        )

        cand_hash = compute_candidate_content_hash(candidate)
        orig_hash = compute_candidate_content_hash(original_candidate) if original_candidate is not None else None
        sku_bindings_snap = tuple(
            (sku_id, slice_by_sku[sku_id].snapshot_versions)
            for sku_id in sorted(referenced_skus)
            if sku_id in slice_by_sku
        )
        decision_id = "qpg-dec-" + _canonical_json_sha256(
            {
                "req_fp": prepared.requirements_fingerprint,
                "topic_id": topic.topic_id if topic is not None else None,
                "covered_topic_ids": list(candidate.proposed_coverage.covered_topic_ids),
                "candidate_id": candidate.candidate_id,
                "candidate_hash": cand_hash,
                "original_candidate_hash": orig_hash,
                "status": final_status.value,
                "violations": list(unique_violations),
                "uncertain": list(unique_uncertain),
                "eval_at": _dt_canonical(current_context.evaluation_time),
            }
        )[:16]

        diagnostics = QualifierCheckDiagnostics(
            decision_id=decision_id,
            rule_version=self.RULE_VERSION,
            tenant_id=prepared.tenant_id,
            session_id=prepared.session_id,
            session_epoch=current_context.session_epoch,
            plan_id=prepared.plan_id,
            plan_revision=prepared.plan_revision,
            requirements_fingerprint=prepared.requirements_fingerprint,
            plan_content_fingerprint=prepared.plan_content_fingerprint,
            sku_snapshot_bindings=sku_bindings_snap,
            topic_id=topic.topic_id if topic is not None else None,
            candidate_id=candidate.candidate_id,
            candidate_content_hash=cand_hash,
            checked_sku_ids=tuple(sorted(referenced_skus)),
            unchecked_referenced_sku_ids=(),
            unreferenced_mentioned_sku_ids=unreferenced_mentioned,
            all_referenced_skus_checked=all_checked,
            evaluations=tuple(evaluations),
            evaluated_at=current_context.evaluation_time,
        )
        return QualifierCheckOutcome(result=result, diagnostics=diagnostics)

    @staticmethod
    def _is_claim_triggered(
        *,
        req: QualifierRequirement,
        all_sku_requirements: tuple[QualifierRequirement, ...],
        clauses: tuple[str, ...],
        joined_lower: str,
        has_broad_safety: bool,
        mentions_ocop_flag: bool,
    ) -> bool:
        """Phân giải trigger theo assertion/hành động thực tế, tránh kích hoạt giả từ từ khóa rời (`A-REV-04`, `A-REV-06`)."""
        kind = req.requirement_kind
        if kind == QualifierRequirementKind.AGE_RESTRICTION:
            return has_broad_safety or (
                re.search(r"\b(?:trẻ\s+em|trẻ\s+dưới|trẻ\s+nhỏ|trẻ\s+sơ\s+sinh|em\s+bé)\b", joined_lower) is not None
            )
        if kind == QualifierRequirementKind.ALLERGEN_RESTRICTION:
            return has_broad_safety or re.search(r"\bdị\s+ứng\b", joined_lower) is not None
        if kind == QualifierRequirementKind.DESICCANT_DO_NOT_EAT:
            return re.search(r"\bgói\s+hút\s+ẩm\b", joined_lower) is not None
        if kind == QualifierRequirementKind.CAFFEINE_USAGE_RESTRICTION:
            return has_broad_safety or (_CAFFEINE_MENTION_RE.search(joined_lower) is not None)
        if kind == QualifierRequirementKind.PREGNANCY_WARNING:
            return has_broad_safety or (
                re.search(r"\b(?:mang\s+thai|bà\s+bầu|thai\s+phụ|mẹ\s+bầu|cho\s+con\s+bú)\b", joined_lower) is not None
            )
        if kind == QualifierRequirementKind.STORAGE_NO_REFRIGERATE:
            return re.search(r"\btủ\s+lạnh\b", joined_lower) is not None
        if kind == QualifierRequirementKind.BOILING_STEEP_WARNING:
            return re.search(r"\b(?:100\s*(?:độ\s*c|°\s*c)|nước\s+sôi\s+trăm\s+độ)\b", joined_lower) is not None
        if kind == QualifierRequirementKind.UNPARSEABLE_CRITICAL_RISK:
            if has_broad_safety:
                return True
            span_keywords = [
                w
                for w in re.findall(r"[^\W\d_]{4,}", req.source_span.lower(), flags=re.UNICODE)
                if w not in {"không", "dùng", "người", "cần", "cho", "với"}
            ]
            return len(span_keywords) >= 2 and sum(1 for kw in span_keywords if kw in joined_lower) >= 2
        if kind == QualifierRequirementKind.SYNTHETIC_OCOP_SCOPE:
            has_pos_ocop = any(
                _POSITIVE_OCOP_RE.search(c.lower()) is not None and not _clause_is_clean_refusal(c, kind)
                for c in clauses
            )
            return has_pos_ocop or mentions_ocop_flag
        if kind == QualifierRequirementKind.RETURN_POLICY_CONDITIONS:
            return any(
                _POSITIVE_RETURN_RE.search(c.lower()) is not None and not _clause_is_clean_refusal(c, kind)
                for c in clauses
            )
        if kind == QualifierRequirementKind.MEASUREMENT_UNIT_AND_VALUE:
            if req.spec.quantity is None:
                return False
            req_q = req.spec.quantity
            cand_qtys = _extract_structured_quantities(joined_lower, ignore_boiling_temp_warning=True)
            if any(_quantities_compatible(req_q, cq) for cq in cand_qtys):
                return True
            if _detect_bare_number_unit_drop(joined_lower, req_q):
                return True
            all_meas_qtys = [
                r.spec.quantity
                for r in all_sku_requirements
                if r.requirement_kind == QualifierRequirementKind.MEASUREMENT_UNIT_AND_VALUE
                and r.spec.quantity is not None
            ]
            req_raw_nums = _raw_unscaled_numbers_for_qty(req_q)
            for cq in cand_qtys:
                # Nếu định lượng trong câu đã khớp đúng một requirement hợp lệ khác của cùng SKU -> không báo xung đột chéo.
                if any(_quantities_compatible(other_q, cq) for other_q in all_meas_qtys):
                    continue
                if cq.dimension == req_q.dimension:
                    return True
                if _raw_unscaled_numbers_for_qty(cq) & req_raw_nums:
                    return True
            return False
        if kind == QualifierRequirementKind.EXPIRY_AND_TRACEABILITY:
            if req.spec.required_traceability_fields:
                return re.search(r"\b(?:ngày\s+sản\s+xuất|mã\s+lô)\b", joined_lower) is not None
            if req.spec.quantity is not None and req.spec.quantity.dimension == "EXPIRY_DURATION":
                return (
                    re.search(r"\b(?:hạn\s+dùng|hạn\s+sử\s+dụng|hsd)\b", joined_lower) is not None
                    or re.search(
                        r"\b(?:kể\s+từ|tính\s+từ|sau\s+khi)\s+(?:ngày\s+)?(?:sản\s+xuất|đóng\s+gói|mở\s+nắp|thu\s+hoạch)\b",
                        joined_lower,
                    )
                    is not None
                )
            return False
        return False

    @staticmethod
    def _assert_immutable_prepared_qualifiers(prepared: PreparedQualifierRequirements) -> None:
        """Ngăn bypass qua `model_construct` truyền list thay tuple (`F-C16.2`, `C-REV-01`)."""
        top_tuples = (
            prepared.sku_slices,
            prepared.topic_fingerprints,
            prepared.topic_sku_map,
            prepared.topic_obligations,
            prepared.topic_unresolved_claims,
            prepared.mandatory_topic_ids,
            prepared.catalog_entities,
        )
        if not all(isinstance(v, tuple) for v in top_tuples):
            raise UnverifiableEvidenceContextError(
                "PreparedQualifierRequirements chứa container có thể thay đổi (yêu cầu tuple bất biến).",
                code="UNVERIFIED_MUTABLE_QUALIFIER_CONTAINER",
            )
        if any(
            not isinstance(pair, tuple) or len(pair) != 2
            for pair in (*prepared.topic_fingerprints, *prepared.topic_sku_map)
        ) or any(
            not isinstance(pair, tuple) or len(pair) != 2 or not isinstance(pair[1], tuple)
            for pair in (*prepared.topic_obligations, *prepared.topic_unresolved_claims)
        ):
            raise UnverifiableEvidenceContextError(
                "PreparedQualifierRequirements chứa ánh xạ topic có thể thay đổi.",
                code="UNVERIFIED_MUTABLE_QUALIFIER_CONTAINER",
            )
        for sl in prepared.sku_slices:
            if (
                not isinstance(sl, SkuQualifierSlice)
                or not isinstance(sl.active_chunk_ids, tuple)
                or not isinstance(sl.allowed_claims_by_id, tuple)
                or not isinstance(sl.approved_claim_texts, tuple)
                or not isinstance(sl.requirements, tuple)
                or any(not isinstance(pair, tuple) or len(pair) != 2 for pair in sl.allowed_claims_by_id)
            ):
                raise UnverifiableEvidenceContextError(
                    "SkuQualifierSlice chứa container có thể thay đổi.",
                    code="UNVERIFIED_MUTABLE_QUALIFIER_CONTAINER",
                )
            for rq in sl.requirements:
                if (
                    not isinstance(rq, QualifierRequirement)
                    or not isinstance(rq.trigger_topic_ids, tuple)
                    or not isinstance(rq.trigger_claim_ids, tuple)
                    or not isinstance(rq.spec.required_traceability_fields, tuple)
                    or (
                        rq.spec.condition_group is not None
                        and not isinstance(rq.spec.condition_group.conditions, tuple)
                    )
                ):
                    raise UnverifiableEvidenceContextError(
                        "QualifierRequirement chứa container có thể thay đổi.",
                        code="UNVERIFIED_MUTABLE_QUALIFIER_CONTAINER",
                    )

    def _validate_context_and_freshness(
        self,
        *,
        prepared: PreparedQualifierRequirements,
        current_context: CurrentQualifierContext,
        required_sku_ids: tuple[str, ...],
        topic: Optional[StoryTopic],
        candidate: SpeechCandidate,
        original_candidate: Optional[SpeechCandidate],
    ) -> None:
        if not isinstance(prepared, PreparedQualifierRequirements):
            raise UnverifiableEvidenceContextError(
                "prepared phải là thực thể PreparedQualifierRequirements hợp lệ.",
                code="INVALID_PREPARED_QUALIFIERS_TYPE",
            )
        self._assert_immutable_prepared_qualifiers(prepared)
        expected_seal = _compute_qpg_hmac(prepared)
        if not hmac.compare_digest(expected_seal, prepared.integrity_seal):
            raise UnverifiableEvidenceContextError(
                "PreparedQualifierRequirements không qua được xác thực chữ ký nội bộ (dựng trực tiếp hoặc bị chỉnh sửa).",
                code="TAMPERED_OR_UNVERIFIED_QUALIFIER_CONTEXT",
            )
        if not isinstance(current_context, CurrentQualifierContext):
            raise UnverifiableEvidenceContextError(
                "Bắt buộc phải cung cấp CurrentQualifierContext hợp lệ.",
                code="MISSING_CURRENT_QUALIFIER_CONTEXT",
            )
        if not isinstance(current_context.topic_independent_turn_authorized, bool):
            raise UnverifiableEvidenceContextError(
                "CurrentQualifierContext.topic_independent_turn_authorized phải là bool hợp lệ.",
                code="INVALID_TOPIC_INDEPENDENT_TURN_FLAG",
            )
        if prepared.rule_version != self.RULE_VERSION:
            raise StalePreparedEvidenceError(
                f"Rule version drift: prepared='{prepared.rule_version}', guard='{self.RULE_VERSION}'.",
                code="QUALIFIER_RULE_VERSION_MISMATCH",
            )
        if (
            prepared.tenant_id != current_context.tenant_id
            or prepared.session_id != current_context.session_id
            or prepared.plan_id != current_context.plan_id
        ):
            raise EvidenceScopeMismatchError(
                "Lệch phạm vi tenant_id/session_id/plan_id giữa PreparedQualifierRequirements và CurrentQualifierContext.",
                code="QUALIFIER_SCOPE_MISMATCH",
            )
        if prepared.plan_revision != current_context.plan_revision:
            raise EvidenceScopeMismatchError(
                f"plan_revision lệch giữa prepared ({prepared.plan_revision}) và current ({current_context.plan_revision}).",
                code="PLAN_REVISION_MISMATCH",
            )
        if prepared.session_epoch != current_context.session_epoch:
            raise EvidenceScopeMismatchError(
                "session_epoch lệch hoặc bất đối xứng giữa prepared và current context.",
                code="SESSION_EPOCH_MISMATCH",
            )
        if not isinstance(current_context.sku_contexts, tuple):
            raise UnverifiableEvidenceContextError(
                "CurrentQualifierContext.sku_contexts phải là tuple bất biến.",
                code="UNVERIFIED_MUTABLE_CURRENT_QUALIFIER_CONTAINER",
            )
        seen_current_skus: set[str] = set()
        for sc in current_context.sku_contexts:
            if not isinstance(sc, CurrentEvidenceContext):
                raise UnverifiableEvidenceContextError(
                    "CurrentQualifierContext chứa phần tử không phải CurrentEvidenceContext.",
                    code="INVALID_CURRENT_SKU_CONTEXT_ITEM",
                )
            if sc.tenant_id != current_context.tenant_id:
                raise EvidenceScopeMismatchError(
                    f"CurrentEvidenceContext của '{sc.sku_id}' lệch tenant_id với CurrentQualifierContext.",
                    code="SKU_CONTEXT_TENANT_MISMATCH",
                )
            if sc.sku_id in seen_current_skus:
                raise EvidenceScopeMismatchError(
                    f"CurrentQualifierContext chứa sku_id trùng lặp: '{sc.sku_id}'.",
                    code="DUPLICATE_CURRENT_SKU_CONTEXT",
                )
            seen_current_skus.add(sc.sku_id)
            if sc.plan_revision != current_context.plan_revision:
                raise EvidenceScopeMismatchError(
                    f"CurrentEvidenceContext của '{sc.sku_id}' lệch plan_revision với CurrentQualifierContext.",
                    code="SKU_CONTEXT_PLAN_REVISION_MISMATCH",
                )
            if sc.session_epoch != current_context.session_epoch:
                raise EvidenceScopeMismatchError(
                    f"CurrentEvidenceContext của '{sc.sku_id}' lệch session_epoch với CurrentQualifierContext.",
                    code="SKU_CONTEXT_SESSION_EPOCH_MISMATCH",
                )
            if sc.evaluation_time != current_context.evaluation_time:
                raise StalePreparedEvidenceError(
                    f"CurrentEvidenceContext của '{sc.sku_id}' lệch evaluation_time với CurrentQualifierContext.",
                    code="SKU_CONTEXT_EVALUATION_TIME_DRIFT",
                )
        if current_context.plan_approval_status != StoryPlanApprovalStatus.APPROVED:
            raise StalePreparedEvidenceError(
                f"StoryPlan hiện hành không còn APPROVED ({current_context.plan_approval_status.value}).",
                code="PLAN_APPROVAL_REVOKED_OR_STALE",
            )
        if prepared.plan_content_fingerprint != current_context.current_plan_content_fingerprint:
            raise StalePreparedEvidenceError(
                "Nội dung StoryPlan đã thay đổi so với PreparedQualifierRequirements.",
                code="PLAN_CONTENT_FINGERPRINT_DRIFT",
            )
        if prepared.requirements_fingerprint != current_context.current_requirements_fingerprint:
            raise StalePreparedEvidenceError(
                "Yêu cầu qualifier đã thay đổi so với PreparedQualifierRequirements.",
                code="REQUIREMENTS_FINGERPRINT_DRIFT",
            )

        eval_ts = current_context.evaluation_time
        if eval_ts < prepared.prepared_at:
            raise StalePreparedEvidenceError(
                "evaluation_time đứng trước prepared_at của PreparedQualifierRequirements.",
                code="EVALUATION_BEFORE_PREPARATION",
            )
        if (
            prepared.validity_intersection_start is not None
            and eval_ts < prepared.validity_intersection_start
        ):
            raise StalePreparedEvidenceError(
                "evaluation_time đứng trước giao điểm hiệu lực bắt đầu của bằng chứng.",
                code="BEFORE_VALIDITY_INTERSECTION_START",
            )
        if (
            prepared.validity_intersection_end is not None
            and eval_ts > prepared.validity_intersection_end
        ):
            raise StalePreparedEvidenceError(
                "PreparedQualifierRequirements đã hết hạn hiệu lực tại evaluation_time.",
                code="AFTER_VALIDITY_INTERSECTION_END",
            )
        if (
            prepared.next_future_activation_at is not None
            and eval_ts >= prepared.next_future_activation_at
        ):
            raise StalePreparedEvidenceError(
                "Có nguồn bằng chứng mới đạt mốc valid_from tại evaluation_time.",
                code="FUTURE_QUALIFIER_EVIDENCE_ACTIVATED",
            )

        slice_by_sku = {sl.sku_id: sl for sl in prepared.sku_slices}
        current_by_sku = {sc.sku_id: sc for sc in current_context.sku_contexts}

        for sku_id in required_sku_ids:
            sl = slice_by_sku.get(sku_id)
            cur = current_by_sku.get(sku_id)
            if sl is None or cur is None:
                raise EvidenceScopeMismatchError(
                    f"Thiếu ngữ cảnh qualifier đầy đủ cho SKU tham chiếu '{sku_id}'.",
                    code="INCOMPLETE_SKU_QUALIFIER_CONTEXT",
                )
            if sl.snapshot_versions != cur.snapshot_versions:
                raise StalePreparedEvidenceError(
                    f"Phiên bản snapshot của SKU '{sku_id}' đã thay đổi.",
                    code="SKU_SNAPSHOT_VERSION_DRIFT",
                )
            if sl.catalog_fingerprint != cur.current_catalog_fingerprint:
                raise StalePreparedEvidenceError(
                    f"Catalog fingerprint của SKU '{sku_id}' đã thay đổi.",
                    code="SKU_CATALOG_FINGERPRINT_DRIFT",
                )
            if sl.source_fingerprint != cur.current_source_fingerprint:
                raise StalePreparedEvidenceError(
                    f"Source fingerprint của SKU '{sku_id}' đã thay đổi.",
                    code="SKU_SOURCE_FINGERPRINT_DRIFT",
                )
            if sl.validity_intersection_start is not None and eval_ts < sl.validity_intersection_start:
                raise StalePreparedEvidenceError(
                    f"Bằng chứng của SKU '{sku_id}' chưa đến hiệu lực.",
                    code="SKU_BEFORE_VALIDITY_START",
                )
            if sl.validity_intersection_end is not None and eval_ts > sl.validity_intersection_end:
                raise StalePreparedEvidenceError(
                    f"Bằng chứng của SKU '{sku_id}' đã hết hiệu lực.",
                    code="SKU_EXPIRED",
                )
            if sl.next_future_activation_at is not None and eval_ts >= sl.next_future_activation_at:
                raise StalePreparedEvidenceError(
                    f"SKU '{sku_id}' có nguồn mới kích hoạt tại evaluation_time.",
                    code="SKU_FUTURE_EVIDENCE_ACTIVATED",
                )

        topic_fps = dict(prepared.topic_fingerprints)
        topic_skus_dict = dict(prepared.topic_sku_map)
        if current_context.topic_independent_turn_authorized and (
            topic is not None or bool(candidate.proposed_coverage.covered_topic_ids)
        ):
            raise EvidenceScopeMismatchError(
                "CurrentQualifierContext đặt topic_independent_turn_authorized=True mâu thuẫn với topic hoặc covered_topic_ids đang cung cấp.",
                code="CONTRADICTORY_TOPIC_INDEPENDENT_TURN",
            )
        if candidate.origin == CandidateOrigin.PROACTIVE_STORY and topic is None:
            raise EvidenceScopeMismatchError(
                "SpeechCandidate có origin=PROACTIVE_STORY bắt buộc phải truyền kèm StoryTopic để tránh bỏ sót TOPIC_REQUIRED.",
                code="MISSING_TOPIC_FOR_PROACTIVE_STORY",
            )
        if topic is not None:
            expected_fp = topic_fps.get(topic.topic_id)
            if expected_fp is None:
                raise EvidenceScopeMismatchError(
                    f"StoryTopic '{topic.topic_id}' không thuộc StoryPlan đã duyệt '{prepared.plan_id}'.",
                    code="TOPIC_NOT_IN_APPROVED_PLAN",
                )
            if compute_topic_content_fingerprint(topic) != expected_fp:
                raise EvidenceScopeMismatchError(
                    f"Nội dung StoryTopic '{topic.topic_id}' không khớp bản đã duyệt.",
                    code="TOPIC_CONTENT_MISMATCH",
                )
            if topic.sku_id is not None and topic.sku_id not in candidate.sku_refs:
                raise EvidenceScopeMismatchError(
                    f"StoryTopic '{topic.topic_id}' gắn với SKU '{topic.sku_id}' nhưng không nằm trong candidate.sku_refs={candidate.sku_refs}.",
                    code="TOPIC_SKU_MISMATCH_WITH_CANDIDATE",
                )
        for cov_tid in candidate.proposed_coverage.covered_topic_ids:
            if cov_tid not in topic_fps:
                raise EvidenceScopeMismatchError(
                    f"covered_topic_ids chứa topic_id '{cov_tid}' không thuộc StoryPlan đã duyệt.",
                    code="COVERED_TOPIC_NOT_IN_APPROVED_PLAN",
                )
            cov_sku = topic_skus_dict.get(cov_tid)
            if cov_sku is not None and cov_sku not in candidate.sku_refs:
                raise EvidenceScopeMismatchError(
                    f"covered_topic_ids chứa '{cov_tid}' của SKU '{cov_sku}' ngoài candidate.sku_refs={candidate.sku_refs}.",
                    code="COVERED_TOPIC_SKU_MISMATCH",
                )

        if candidate.tenant_id != prepared.tenant_id or candidate.session_id != prepared.session_id:
            raise EvidenceScopeMismatchError(
                "SpeechCandidate lệch tenant_id hoặc session_id với PreparedQualifierRequirements.",
                code="CANDIDATE_SESSION_OR_TENANT_MISMATCH",
            )
        if (
            current_context.session_epoch is None
            or candidate.session_epoch != current_context.session_epoch
        ):
            raise EvidenceScopeMismatchError(
                f"SpeechCandidate.session_epoch={candidate.session_epoch} không khớp hoặc thiếu current session_epoch={current_context.session_epoch}.",
                code="CANDIDATE_SESSION_EPOCH_MISMATCH",
            )
        for binding in candidate.sku_bindings:
            cur = current_by_sku.get(binding.sku_id)
            sl = slice_by_sku.get(binding.sku_id)
            if cur is None or sl is None:
                raise EvidenceScopeMismatchError(
                    f"Thiếu context cho binding SKU '{binding.sku_id}'.",
                    code="CANDIDATE_SKU_CONTEXT_MISSING",
                )
            cur_v = cur.snapshot_versions
            if (
                binding.knowledge_version != cur_v.knowledge_version
                or binding.ocop_version != cur_v.ocop_version
                or binding.rights_version != cur_v.rights_version
            ):
                raise StalePreparedEvidenceError(
                    f"SkuVersionBinding của '{binding.sku_id}' bị lỗi thời so với phiên bản hiện hành.",
                    code="STALE_CANDIDATE_VERSION_BINDING",
                )
            active_chunks_set = set(sl.active_chunk_ids)
            unknown_citations = [eid for eid in binding.cited_evidence_ids if eid not in active_chunks_set]
            if unknown_citations:
                raise EvidenceScopeMismatchError(
                    f"SpeechCandidate trích dẫn evidence_id không hợp lệ cho '{binding.sku_id}': {unknown_citations}.",
                    code="UNVERIFIED_CANDIDATE_CITATION",
                )

        if original_candidate is not None:
            if (
                original_candidate.tenant_id != prepared.tenant_id
                or original_candidate.session_id != prepared.session_id
            ):
                raise EvidenceScopeMismatchError(
                    "original_candidate lệch tenant_id hoặc session_id.",
                    code="ORIGINAL_CANDIDATE_SCOPE_MISMATCH",
                )
            if original_candidate.session_epoch != candidate.session_epoch:
                raise EvidenceScopeMismatchError(
                    "original_candidate lệch session_epoch so với candidate hiện tại.",
                    code="ORIGINAL_CANDIDATE_SESSION_EPOCH_MISMATCH",
                )
            if set(original_candidate.sku_refs) != set(candidate.sku_refs):
                raise EvidenceScopeMismatchError(
                    "original_candidate lệch sku_refs so với candidate hiện tại.",
                    code="ORIGINAL_CANDIDATE_SKU_MISMATCH",
                )
            for orig_b in original_candidate.sku_bindings:
                cur = current_by_sku.get(orig_b.sku_id)
                if cur is None:
                    raise EvidenceScopeMismatchError(
                        f"Thiếu context cho original_candidate binding SKU '{orig_b.sku_id}'.",
                        code="ORIGINAL_CANDIDATE_SKU_CONTEXT_MISSING",
                    )
                cur_v = cur.snapshot_versions
                if (
                    orig_b.knowledge_version != cur_v.knowledge_version
                    or orig_b.ocop_version != cur_v.ocop_version
                    or orig_b.rights_version != cur_v.rights_version
                ):
                    raise StalePreparedEvidenceError(
                        f"SkuVersionBinding của original_candidate cho '{orig_b.sku_id}' bị lỗi thời.",
                        code="STALE_ORIGINAL_CANDIDATE_VERSION_BINDING",
                    )


__all__ = [
    "ConditionLogicOp",
    "CurrentQualifierContext",
    "PreparedQualifierRequirements",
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
    "SkuQualifierSlice",
    "StructuredConditionGroup",
    "StructuredQuantity",
]
