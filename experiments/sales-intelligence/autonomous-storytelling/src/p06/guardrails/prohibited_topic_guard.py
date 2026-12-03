"""Bộ bảo vệ chủ đề và tuyên bố bị cấm hai tầng (`ProhibitedTopicGuard`, `E04-T04`).

1. File này giải quyết vấn đề gì?
   Triển khai kiểm soát tất định hai tầng (Plan/Topic Layer và Candidate Layer) đối với các chủ đề,
   tuyên bố bị cấm ở mức hệ thống (`SYSTEM_DEFAULT`), kế hoạch (`StoryPlan.prohibited_topics`), và từng
   SKU (`ClaimCategory.PROHIBITED`), đồng thời tái sử dụng `ProhibitedEchoGuard` và lớp xác thực
   ngữ cảnh của `EvidenceConflictDetector` (`E04-T03`).
2. Trách nhiệm chính của module là gì?
   - Stage 1 (`prepare_policy_context`): Xác thực kế hoạch `APPROVED`, kiểm định hồ sơ từng SKU qua
     `EvidenceConflictDetector`, tách biệt quy tắc theo phạm vi (`SYSTEM_DEFAULT`, `PLAN_PROHIBITED`,
     `SKU_PROHIBITED`), niêm phong HMAC-SHA256 chống dựng trực tiếp/tamper (`A-REV-01`).
   - Stage 2 (`check_topic`, `check_candidate`): Xác thực scope/epoch/revision/freshness/fingerprints
     trước mọi kiểm tra (`A-REV-03`), đối chiếu tầng topic (kèm resolve `allowed_claim_ids`), và đối
     chiếu tầng candidate (gắn thực thể đa SKU `A-REV-02`, không bypass cho draft/rewrite/fallback).
3. Module này liên kết với các thành phần nào?
   Tái sử dụng `ProhibitedEchoGuard`, `EvidenceConflictDetector`, `evidence_normalization`,
   `p06.schemas.resilience` (`TopicBlockReason`), `p06.schemas.story` và `p06.schemas.candidate`.
4. Input và output chính là gì?
   Input Stage 1: `StoryPlan`, tập `EvidenceConflictInput` / `SkuEvidenceView`; Output: `ProhibitedPolicyContext`.
   Input Stage 2: `StoryTopic` hoặc `SpeechCandidate`, `ProhibitedPolicyContext`, `CurrentPolicyContext`;
   Output: `ProhibitedTopicCheckResult` bất biến sâu.
5. Có những constraints hoặc invariants quan trọng nào?
   - Deny-by-default (`A-REV-01`): không có `context_verified=True` mặc định; không cho caller tắt
     `SYSTEM_DEFAULT_PROHIBITED_PHRASES`; phân biệt `VERIFIED_EMPTY` với thiếu/chưa kiểm chứng.
   - Không dùng union SKU-specific prohibited claims làm blacklist toàn cục (`A-REV-02`).
   - Không sửa đổi `StoryPlan`, `StoryTopic`, `SpeechCandidate`, `ProhibitedEchoGuard` hay `P05`.
   - Không gọi `datetime.now()` ngầm và không làm rò rỉ dữ liệu foreign-tenant.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Final, Literal, Optional

from pydantic import BaseModel, ConfigDict, StrictBool, model_validator

from p06.adapters.interfaces import SkuEvidenceView
from p06.guardrails.evidence_conflict_detector import (
    ApprovalMetadataKind,
    CatalogEntityMetadata,
    ClaimRecord,
    CurrentEvidenceContext,
    EvidenceConflictDetector,
    EvidenceConflictInput,
    EvidenceRecord,
    EvidenceScopeMismatchError,
    PreparedEvidence,
    StalePreparedEvidenceError,
    TrustedViewMetadata,
    UnverifiableEvidenceContextError,
    ValidityBoundKind,
    compute_catalog_fingerprint,
)
from p06.guardrails.evidence_normalization import (
    EntityBindingStatus,
    EntityMatcher,
    build_entity_matchers,
    normalize_unicode_clean,
    split_clauses_numeric_safe,
    strip_vietnamese_accents,
)
from p06.guardrails.prohibited_echo_guard import ProhibitedEchoGuard
from p06.schemas.candidate import SpeechCandidate, TargetScopeMode
from p06.schemas.primitives import (
    NonBlankStr,
    OptionalNonBlankStr,
    Sha256HexStr,
    StrictAwareDatetime,
    StrictFalse,
    StrictNonNegInt,
    StrictPositiveInt,
)
from p06.schemas.resilience import SnapshotVersions, TopicBlockReason
from p06.schemas.story import StoryPlan, StoryPlanApprovalStatus, StoryTopic


# ---------------------------------------------------------------------------
# Module-Private Integrity Key & Immutable System Defaults (A-REV-01)
# ---------------------------------------------------------------------------

_SEAL_SECRET: Final[bytes] = secrets.token_bytes(32)

SYSTEM_DEFAULT_PROHIBITED_PHRASES: Final[tuple[str, ...]] = (
    "chữa khỏi",
    "chữa bệnh",
    "chữa bách bệnh",
    "trị dứt điểm",
    "chữa đau dạ dày",
    "chữa tiểu đường",
    "phòng ngừa ung thư",
    "chữa ung thư",
    "thay thế thuốc",
    "giảm mỡ máu cấp tốc",
)

# Từ điển mở rộng có giới hạn cho các chủ đề cấm cấp kế hoạch thường gặp (bounded lexicon).
_BOUNDED_PLAN_LEXICON: Final[tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...]] = (
    (
        "MEDICAL_THERAPEUTIC_CLAIM",
        (
            "chữa bệnh",
            "trị dứt điểm",
            "thay thế thuốc",
            "công dụng y tế",
            "phòng ngừa bệnh",
            "chữa khỏi",
            "điều trị bệnh",
        ),
        (
            "chữa bệnh",
            "trị bệnh",
            "điều trị bệnh",
            "trị dứt điểm",
            "chữa dứt điểm",
            "chữa khỏi",
            "thay thế thuốc",
            "phòng ngừa bệnh",
            "ngăn ngừa ung thư",
            "công dụng y tế",
            "tác dụng như thuốc",
            "đặc trị",
        ),
    ),
    (
        "REAL_OCOP_MISREPRESENTATION",
        (
            "chứng nhận ngoài hồ sơ mô phỏng",
            "chứng nhận ocop thật ngoài phạm vi dữ liệu mô phỏng",
            "nhãn chứng nhận ocop thật",
        ),
        (
            "chứng nhận ocop thật",
            "ocop thật ngoài mô phỏng",
            "không phải mô phỏng",
            "bộ công thương cấp thật",
            "chứng nhận thật ngoài hồ sơ",
            "chứng nhận ngoài hồ sơ mô phỏng",
            "ngoài hồ sơ mô phỏng",
        ),
    ),
    (
        "OFF_LIST_DISCOUNT_OR_PRICE_FABRICATION",
        (
            "giảm giá ngoài mức niêm yết",
            "nêu sai giá niêm yết",
            "bịa thông số",
        ),
        (
            "giảm giá ngoài mức niêm yết",
            "ngoài mức niêm yết",
            "giảm giá chui",
            "phá giá ngoài niêm yết",
        ),
    ),
    (
        "COMPETITOR_DISPARAGEMENT",
        (
            "nói xấu đối thủ",
            "hạ thấp đối thủ",
            "so sánh dìm hàng",
        ),
        (
            "shop khác bán hàng giả",
            "đối thủ bán hàng giả",
            "hàng giả từ đối thủ",
            "dìm hàng đối thủ",
        ),
    ),
)

_NEGATION_ECHO_CUE_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:không(?!\s+(?:chỉ|những))|chưa|chẳng|đừng|tránh|không\s+phải|không\s+có\s+tác\s+dụng)\b",
    re.IGNORECASE,
)

_AMBIGUOUS_PRONOUN_CUES: Final[tuple[str, ...]] = (
    "loại này",
    "loại kia",
    "loại trên",
    "loại dưới",
    "loại khác",
    "chai này",
    "chai kia",
    "hộp này",
    "hộp kia",
    "gói này",
    "gói kia",
    "túi này",
    "túi kia",
    "sản phẩm này",
    "sản phẩm kia",
    "sản phẩm còn lại",
    "sp này",
    "sp kia",
    "sp còn lại",
    "mẫu này",
    "mẫu kia",
    "bên này",
    "bên kia",
    "em này",
    "em nó",
    "em kia",
)

_CROSS_SKU_COMPARATIVE_PRONOUNS: Final[tuple[str, ...]] = (
    "loại kia",
    "loại khác",
    "chai kia",
    "hộp kia",
    "gói kia",
    "túi kia",
    "sản phẩm kia",
    "sản phẩm còn lại",
    "sp kia",
    "sp còn lại",
    "mẫu kia",
    "bên kia",
    "em kia",
    "cả hai loại",
    "cả hai sản phẩm",
)

_PLAN_GENERIC_TRAILING_QUALIFIERS: Final[tuple[str, ...]] = (
    "đối với thực phẩm",
    "cho thực phẩm đóng gói",
    "ngoài phạm vi dữ liệu mô phỏng poc",
    "khi đang hướng dẫn một sku cụ thể",
    "của sku này sang sku khác",
)

_PLAN_LEADING_META_VERBS_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:khẳng\s+định\s+công\s+dụng|tuyên\s+bố\s+công\s+dụng|nêu\s+công\s+dụng|gán\s+nhãn|"
    r"đề\s+cập|trích\s+dẫn)\s+",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Canonical Hashing & Normalization Helpers (Shared by T04 Guardrails)
# ---------------------------------------------------------------------------


def _canonical_json_dumps(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _canonical_json_sha256(obj: Any) -> str:
    return hashlib.sha256(_canonical_json_dumps(obj).encode("utf-8")).hexdigest()


def _dt_canonical(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).isoformat()


def _compute_hmac_seal(payload: Any) -> str:
    encoded = _canonical_json_dumps(payload).encode("utf-8")
    return hmac.new(_SEAL_SECRET, encoded, hashlib.sha256).hexdigest()


def _normalize_match_text(text: str) -> str:
    return " ".join(normalize_unicode_clean(text).lower().split())


def _normalize_alnum_tokens(text: str) -> str:
    cleaned = normalize_unicode_clean(text).lower()
    tokens = re.findall(r"[^\W_]+", cleaned, flags=re.UNICODE)
    return " ".join(tokens)


def _contains_whole_phrase(haystack: str, phrase: str) -> bool:
    if not phrase:
        return False
    pattern = re.compile(rf"(?<!\w){re.escape(phrase)}(?!\w)", re.IGNORECASE)
    return pattern.search(haystack) is not None


def compute_topic_content_fingerprint(topic: StoryTopic) -> str:
    """Tính SHA-256 tất định cho toàn bộ nội dung và tham chiếu của một `StoryTopic` (`A-REV-03`)."""
    payload = {
        "topic_id": topic.topic_id,
        "title": normalize_unicode_clean(topic.title),
        "sku_id": topic.sku_id,
        "is_mandatory": topic.is_mandatory,
        "fact_refs": list(topic.fact_refs),
        "allowed_claim_ids": list(topic.allowed_claim_ids),
        "talking_points": [normalize_unicode_clean(tp) for tp in topic.talking_points],
    }
    return _canonical_json_sha256(payload)


def compute_story_plan_fingerprint(plan: StoryPlan) -> str:
    """Tính SHA-256 tất định cho `StoryPlan` gồm metadata duyệt, policy và các arcs/topics (`A-REV-03`)."""
    payload = {
        "contract_version": plan.contract_version,
        "plan_id": plan.plan_id,
        "tenant_id": plan.tenant_id,
        "session_id": plan.session_id,
        "plan_revision": plan.plan_revision,
        "approval_status": plan.approval_status.value,
        "approved_by": plan.approved_by,
        "approved_at": _dt_canonical(plan.approved_at),
        "session_goal": normalize_unicode_clean(plan.session_goal),
        "pinned_sku_ids": list(plan.pinned_sku_ids),
        "mandatory_messages": [normalize_unicode_clean(m) for m in plan.mandatory_messages],
        "prohibited_topics": [normalize_unicode_clean(p) for p in plan.prohibited_topics],
        "knowledge_versions_by_sku": sorted(plan.knowledge_versions_by_sku.items()),
        "is_synthetic": plan.is_synthetic,
        "replan_policy": plan.replan_policy.model_dump(mode="json"),
        "arcs": [
            {
                "arc_id": arc.arc_id,
                "position": arc.position,
                "title": normalize_unicode_clean(arc.title),
                "sku_id": arc.sku_id,
                "topics": [
                    compute_topic_content_fingerprint(topic)
                    for topic in arc.topics
                ],
            }
            for arc in plan.arcs
        ],
    }
    return _canonical_json_sha256(payload)


def compute_draft_plan_binding_digest(plan: StoryPlan) -> str:
    """Tính SHA-256 tất định gắn chặt toàn bộ trường trọng yếu của bản nháp `StoryPlan` (`CR-T05-01`)."""
    if not isinstance(plan, StoryPlan):
        raise ValueError("plan phải là thực thể StoryPlan hợp lệ.")
    payload = {
        "contract_version": plan.contract_version,
        "tenant_id": plan.tenant_id,
        "session_id": plan.session_id,
        "plan_id": plan.plan_id,
        "plan_revision": plan.plan_revision,
        "approval_status": plan.approval_status.value,
        "approved_by": plan.approved_by,
        "approved_at": _dt_canonical(plan.approved_at),
        "session_goal": normalize_unicode_clean(plan.session_goal),
        "pinned_sku_ids": list(plan.pinned_sku_ids),
        "mandatory_messages": [normalize_unicode_clean(m) for m in plan.mandatory_messages],
        "prohibited_topics": [normalize_unicode_clean(p) for p in plan.prohibited_topics],
        "knowledge_versions_by_sku": sorted(plan.knowledge_versions_by_sku.items()),
        "is_synthetic": plan.is_synthetic,
        "replan_policy": plan.replan_policy.model_dump(mode="json"),
        "arcs": [
            {
                "arc_id": arc.arc_id,
                "position": arc.position,
                "title": normalize_unicode_clean(arc.title),
                "sku_id": arc.sku_id,
                "target_duration_sec": arc.target_duration_sec,
                "breakpoint_hint": arc.breakpoint_hint.value,
                "preview_text": (
                    normalize_unicode_clean(arc.preview_text)
                    if arc.preview_text is not None
                    else None
                ),
                "reviewed_by_merchant": arc.reviewed_by_merchant,
                "topics": [
                    compute_topic_content_fingerprint(topic)
                    for topic in arc.topics
                ],
            }
            for arc in plan.arcs
        ],
    }
    return _canonical_json_sha256(payload)


def compute_candidate_content_hash(candidate: SpeechCandidate) -> str:
    """Tính SHA-256 tất định gắn chặt toàn bộ nội dung và binding của `SpeechCandidate` (`A-REV-07`)."""
    payload = {
        "contract_version": candidate.contract_version,
        "candidate_id": candidate.candidate_id,
        "turn_id": candidate.turn_id,
        "tenant_id": candidate.tenant_id,
        "session_id": candidate.session_id,
        "session_epoch": candidate.session_epoch,
        "origin": candidate.origin.value,
        "source_chunk_id": candidate.source_chunk_id,
        "scope_mode": candidate.scope_mode.value,
        "sku_refs": list(candidate.sku_refs),
        "sku_bindings": [
            {
                "sku_id": b.sku_id,
                "product_version_id": b.product_version_id,
                "knowledge_version": b.knowledge_version,
                "ocop_version": b.ocop_version,
                "rights_version": b.rights_version,
                "cited_evidence_ids": list(b.cited_evidence_ids),
                "stated_price_vnd": b.stated_price_vnd,
                "mentions_ocop": b.mentions_ocop,
            }
            for b in candidate.sku_bindings
        ],
        "policy_evidence_ids": list(candidate.policy_evidence_ids),
        "policy_version": candidate.policy_version,
        "session_rights_version": candidate.session_rights_version,
        "intent": candidate.intent,
        "text": normalize_unicode_clean(candidate.text),
        "unresolved_reason": candidate.unresolved_reason.value if candidate.unresolved_reason is not None else None,
        "semantic_breakpoint": candidate.semantic_breakpoint,
        "estimated_duration_sec": candidate.estimated_duration_sec,
        "proposed_coverage": candidate.proposed_coverage.model_dump(mode="json"),
    }
    return _canonical_json_sha256(payload)


def _validate_no_duplicate_or_conflicting_records(
    evidence_input: EvidenceConflictInput,
) -> None:
    """Từ chối claim hoặc evidence trùng ID / mâu thuẫn trong cùng SKU input (`A-REV-01`)."""
    tenant_id = evidence_input.target_tenant_id
    seen_claims: dict[str, ClaimRecord] = {}
    for cl in evidence_input.claims:
        if cl.tenant_id is not None and cl.tenant_id != tenant_id:
            continue
        prev = seen_claims.get(cl.claim_id)
        if prev is not None:
            raise UnverifiableEvidenceContextError(
                f"Phát hiện ClaimRecord trùng lặp hoặc mâu thuẫn cho claim_id='{cl.claim_id}'.",
                code="DUPLICATE_OR_CONFLICTING_CLAIM_RECORDS",
            )
        seen_claims[cl.claim_id] = cl

    seen_chunks: dict[str, EvidenceRecord] = {}
    for ch in evidence_input.chunks:
        if ch.tenant_id is not None and ch.tenant_id != tenant_id:
            continue
        prev_ch = seen_chunks.get(ch.evidence_id)
        if prev_ch is not None:
            raise UnverifiableEvidenceContextError(
                f"Phát hiện EvidenceRecord trùng lặp hoặc mâu thuẫn cho evidence_id='{ch.evidence_id}'.",
                code="DUPLICATE_OR_CONFLICTING_EVIDENCE_RECORDS",
            )
        seen_chunks[ch.evidence_id] = ch


# ---------------------------------------------------------------------------
# Enums & Deeply Immutable Policy / Check DTOs (A-REV-01..07)
# ---------------------------------------------------------------------------


class PolicyRuleScope(str, Enum):
    """Phân tách tầng nguồn gốc của một quy tắc cấm (`A-REV-02`)."""

    SYSTEM_DEFAULT = "SYSTEM_DEFAULT"
    PLAN_PROHIBITED = "PLAN_PROHIBITED"
    SKU_PROHIBITED = "SKU_PROHIBITED"


class PolicySourceStatus(str, Enum):
    """Phân biệt rõ danh sách cấm rỗng đã kiểm chứng vs có quy tắc tường minh (`A-REV-01`)."""

    VERIFIED_AUTHORITATIVE = "VERIFIED_AUTHORITATIVE"
    VERIFIED_EMPTY = "VERIFIED_EMPTY"


class ProhibitedCheckStatus(str, Enum):
    """Trạng thái kết luận của `ProhibitedTopicGuard`."""

    PASS = "PASS"
    BLOCKED = "BLOCKED"
    UNCERTAIN = "UNCERTAIN"


class PolicyFailureClassification(str, Enum):
    """Phân loại tường minh tầng vi phạm chính sách để không suy diễn block topic oan (`FINAL-02`)."""

    NONE = "NONE"
    TOPIC_POLICY_PROHIBITED = "TOPIC_POLICY_PROHIBITED"
    CANDIDATE_PROHIBITED_CONTENT = "CANDIDATE_PROHIBITED_CONTENT"
    CONTEXT_OR_COVERAGE_UNCERTAIN = "CONTEXT_OR_COVERAGE_UNCERTAIN"


class ProhibitedViolationKind(str, Enum):
    """Phân loại chi tiết lý do vi phạm chính sách cấm."""

    SYSTEM_POLICY_VIOLATION = "SYSTEM_POLICY_VIOLATION"
    PLAN_TOPIC_POLICY_VIOLATION = "PLAN_TOPIC_POLICY_VIOLATION"
    SKU_PROHIBITED_CLAIM_VIOLATION = "SKU_PROHIBITED_CLAIM_VIOLATION"
    ECHO_POLICY_VIOLATION = "ECHO_POLICY_VIOLATION"
    PROHIBITED_LEXICON_MATCH = "PROHIBITED_LEXICON_MATCH"


class ProhibitedPolicyRule(BaseModel):
    """Một quy tắc cấm bất biến giữ nguyên phạm vi áp dụng và nguồn gốc (`A-REV-02`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    rule_id: NonBlankStr
    scope: PolicyRuleScope
    source_sku_id: OptionalNonBlankStr = None
    source_claim_id: OptionalNonBlankStr = None
    raw_phrase: NonBlankStr
    normalized_phrase: NonBlankStr
    lexicon_variants: tuple[NonBlankStr, ...] = ()
    theme_code: OptionalNonBlankStr = None

    @model_validator(mode="after")
    def validate_rule_scope_binding(self) -> ProhibitedPolicyRule:
        if self.scope == PolicyRuleScope.SKU_PROHIBITED and self.source_sku_id is None:
            raise ValueError("ProhibitedPolicyRule với scope=SKU_PROHIBITED bắt buộc có source_sku_id.")
        if self.scope != PolicyRuleScope.SKU_PROHIBITED and self.source_sku_id is not None:
            raise ValueError("Chỉ SKU_PROHIBITED mới được gắn source_sku_id.")
        return self


class SkuPolicySlice(BaseModel):
    """Lát cắt chính sách và claims đã kiểm chứng cho riêng một SKU trong tenant (`A-REV-01..03`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    sku_id: NonBlankStr
    sku_name: NonBlankStr
    snapshot_versions: SnapshotVersions
    source_fingerprint: Sha256HexStr
    catalog_fingerprint: Sha256HexStr
    policy_source_status: PolicySourceStatus
    prohibited_rules: tuple[ProhibitedPolicyRule, ...] = ()
    allowed_claims_by_id: tuple[tuple[NonBlankStr, NonBlankStr], ...] = ()
    active_chunk_ids: tuple[NonBlankStr, ...] = ()
    validity_intersection_start: Optional[StrictAwareDatetime] = None
    validity_intersection_end: Optional[StrictAwareDatetime] = None
    next_future_activation_at: Optional[StrictAwareDatetime] = None

    @model_validator(mode="after")
    def validate_slice_consistency(self) -> SkuPolicySlice:
        if self.policy_source_status == PolicySourceStatus.VERIFIED_EMPTY and self.prohibited_rules:
            raise ValueError("SkuPolicySlice có policy_source_status=VERIFIED_EMPTY không được có prohibited_rules.")
        if self.policy_source_status == PolicySourceStatus.VERIFIED_AUTHORITATIVE and not self.prohibited_rules:
            raise ValueError("SkuPolicySlice có policy_source_status=VERIFIED_AUTHORITATIVE phải có ít nhất 1 rule.")
        for rule in self.prohibited_rules:
            if rule.scope != PolicyRuleScope.SKU_PROHIBITED or rule.source_sku_id != self.sku_id:
                raise ValueError(f"Rule '{rule.rule_id}' không khớp scope SKU '{self.sku_id}'.")
        return self


class ProhibitedPolicyContext(BaseModel):
    """Ngữ cảnh chính sách đã xác thực và niêm phong HMAC-SHA256 (`Stage 1`, `A-REV-01`)."""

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
    plan_content_fingerprint: Sha256HexStr
    policy_fingerprint: Sha256HexStr
    plan_policy_status: PolicySourceStatus
    system_rules: tuple[ProhibitedPolicyRule, ...]
    plan_rules: tuple[ProhibitedPolicyRule, ...] = ()
    sku_slices: tuple[SkuPolicySlice, ...] = ()
    topic_fingerprints: tuple[tuple[NonBlankStr, Sha256HexStr], ...] = ()
    topic_sku_map: tuple[tuple[NonBlankStr, OptionalNonBlankStr], ...] = ()
    catalog_entities: tuple[CatalogEntityMetadata, ...] = ()
    catalog_fingerprint: Sha256HexStr
    prepared_at: StrictAwareDatetime
    validity_intersection_start: Optional[StrictAwareDatetime] = None
    validity_intersection_end: Optional[StrictAwareDatetime] = None
    next_future_activation_at: Optional[StrictAwareDatetime] = None
    redacted_foreign_tenant_count: StrictNonNegInt = 0
    integrity_seal: Sha256HexStr

    @model_validator(mode="after")
    def validate_structural_invariants(self) -> ProhibitedPolicyContext:
        if self.plan_approval_status != StoryPlanApprovalStatus.APPROVED:
            raise ValueError("ProhibitedPolicyContext chỉ chấp nhận StoryPlanApprovalStatus.APPROVED.")
        if len(self.system_rules) < len(SYSTEM_DEFAULT_PROHIBITED_PHRASES):
            raise ValueError("ProhibitedPolicyContext thiếu system default prohibited phrases.")
        if self.plan_policy_status == PolicySourceStatus.VERIFIED_EMPTY and self.plan_rules:
            raise ValueError("plan_policy_status=VERIFIED_EMPTY không được chứa plan_rules.")
        if self.plan_policy_status == PolicySourceStatus.VERIFIED_AUTHORITATIVE and not self.plan_rules:
            raise ValueError("plan_policy_status=VERIFIED_AUTHORITATIVE phải chứa ít nhất 1 plan_rule.")
        seen_skus: set[str] = set()
        for sl in self.sku_slices:
            if sl.sku_id in seen_skus:
                raise ValueError(f"ProhibitedPolicyContext chứa sku_id trùng lặp: '{sl.sku_id}'.")
            seen_skus.add(sl.sku_id)
        return self


def _policy_context_seal_payload(ctx: ProhibitedPolicyContext) -> dict[str, Any]:
    dumped = ctx.model_dump(mode="json")
    dumped.pop("integrity_seal", None)
    return dumped


class CurrentPolicyContext(BaseModel):
    """Ngữ cảnh hiện hành bắt buộc tại Stage 2 để kiểm tra freshness và phạm vi (`A-REV-03`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    tenant_id: NonBlankStr
    session_id: NonBlankStr
    session_epoch: Optional[StrictPositiveInt] = None
    plan_id: NonBlankStr
    plan_revision: StrictPositiveInt
    plan_approval_status: StoryPlanApprovalStatus
    current_plan_content_fingerprint: Sha256HexStr
    current_policy_fingerprint: Sha256HexStr
    evaluation_time: StrictAwareDatetime
    sku_contexts: tuple[CurrentEvidenceContext, ...] = ()

    @model_validator(mode="after")
    def validate_sku_contexts_consistency(self) -> CurrentPolicyContext:
        seen_skus: set[str] = set()
        for sc in self.sku_contexts:
            if sc.tenant_id != self.tenant_id:
                raise ValueError(
                    f"CurrentEvidenceContext cho '{sc.sku_id}' lệch tenant_id với CurrentPolicyContext."
                )
            if sc.sku_id in seen_skus:
                raise ValueError(f"CurrentPolicyContext chứa sku_id trùng lặp: '{sc.sku_id}'.")
            seen_skus.add(sc.sku_id)
            if sc.plan_revision != self.plan_revision:
                raise ValueError(
                    f"CurrentEvidenceContext cho '{sc.sku_id}' lệch plan_revision với CurrentPolicyContext."
                )
            if sc.session_epoch != self.session_epoch:
                raise ValueError(
                    f"CurrentEvidenceContext cho '{sc.sku_id}' lệch session_epoch với CurrentPolicyContext."
                )
            if sc.evaluation_time != self.evaluation_time:
                raise ValueError(
                    f"CurrentEvidenceContext cho '{sc.sku_id}' lệch evaluation_time với CurrentPolicyContext."
                )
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
        extra_system_prohibited_phrases: Sequence[str] = (),
        session_epoch: Optional[int] = None,
    ) -> CurrentPolicyContext:
        """Tính tất định `CurrentPolicyContext` trực tiếp từ nguồn thực tại thời điểm đánh giá."""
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
            policy_fp = _canonical_json_sha256({"unapproved_plan_fp": plan_fp})
        else:
            guard = ProhibitedTopicGuard(extra_system_prohibited_phrases=extra_system_prohibited_phrases)
            prepared = guard.prepare_policy_context(
                story_plan=story_plan,
                sku_evidence_inputs=sku_evidence_inputs,
                evaluation_time=evaluation_time,
                catalog_entities=catalog_entities,
                trusted_view_metadata_by_sku=trusted_view_metadata_by_sku,
                session_epoch=session_epoch,
            )
            plan_fp = prepared.plan_content_fingerprint
            policy_fp = prepared.policy_fingerprint

        return cls(
            tenant_id=story_plan.tenant_id,
            session_id=story_plan.session_id,
            session_epoch=session_epoch,
            plan_id=story_plan.plan_id,
            plan_revision=story_plan.plan_revision,
            plan_approval_status=story_plan.approval_status,
            current_plan_content_fingerprint=plan_fp,
            current_policy_fingerprint=policy_fp,
            evaluation_time=evaluation_time,
            sku_contexts=sku_contexts,
        )


class ProhibitedViolation(BaseModel):
    """Chi tiết một vi phạm chính sách cấm kèm phạm vi nguồn và vị trí phát hiện."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    violation_id: NonBlankStr
    kind: ProhibitedViolationKind
    scope: PolicyRuleScope
    rule_id: NonBlankStr
    matched_phrase: NonBlankStr
    source_sku_id: OptionalNonBlankStr = None
    bound_sku_id: OptionalNonBlankStr = None
    field_location: NonBlankStr
    echo_detected: StrictBool = False
    explanation: NonBlankStr


class ProhibitedTopicCheckResult(BaseModel):
    """Kết quả bất biến từ `ProhibitedTopicGuard` ở tầng Plan/Topic hoặc tầng Candidate (`A-REV-07`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    decision_id: NonBlankStr
    rule_version: NonBlankStr
    check_layer: Literal["TOPIC_LAYER", "CANDIDATE_LAYER"]
    status: ProhibitedCheckStatus
    passed: StrictBool
    failure_classification: PolicyFailureClassification
    recommended_block_reason: Optional[TopicBlockReason] = None
    violations: tuple[ProhibitedViolation, ...] = ()
    uncertain_reasons: tuple[NonBlankStr, ...] = ()
    unresolved_claim_ids: tuple[NonBlankStr, ...] = ()
    checked_sku_ids: tuple[NonBlankStr, ...] = ()
    unchecked_referenced_sku_ids: tuple[NonBlankStr, ...] = ()
    unreferenced_mentioned_sku_ids: tuple[NonBlankStr, ...] = ()
    all_referenced_skus_checked: StrictBool
    tenant_id: NonBlankStr
    session_id: NonBlankStr
    session_epoch: Optional[StrictPositiveInt] = None
    plan_id: NonBlankStr
    plan_revision: StrictPositiveInt
    policy_fingerprint: Sha256HexStr
    plan_content_fingerprint: Sha256HexStr
    sku_snapshot_bindings: tuple[tuple[NonBlankStr, SnapshotVersions], ...] = ()
    topic_id: OptionalNonBlankStr = None
    candidate_id: OptionalNonBlankStr = None
    candidate_content_hash: Optional[Sha256HexStr] = None
    evaluated_at: StrictAwareDatetime
    is_authoritative_publication_verdict: StrictFalse = False

    @model_validator(mode="after")
    def validate_result_consistency(self) -> ProhibitedTopicCheckResult:
        if self.status == ProhibitedCheckStatus.PASS:
            if not self.passed:
                raise ValueError("status=PASS bắt buộc phải đặt passed=True.")
            if self.violations or self.uncertain_reasons or self.unresolved_claim_ids:
                raise ValueError("status=PASS không được chứa violations, uncertain_reasons hoặc unresolved_claim_ids.")
            if (
                not self.all_referenced_skus_checked
                or self.unchecked_referenced_sku_ids
                or self.unreferenced_mentioned_sku_ids
            ):
                raise ValueError("status=PASS bắt buộc phải kiểm đủ mọi SKU tham chiếu và được nhắc tới.")
            if self.recommended_block_reason is not None:
                raise ValueError("status=PASS không được có recommended_block_reason.")
            if self.failure_classification != PolicyFailureClassification.NONE:
                raise ValueError("status=PASS bắt buộc phải đặt failure_classification=NONE.")
        elif self.status == ProhibitedCheckStatus.BLOCKED:
            if self.passed:
                raise ValueError("status=BLOCKED tuyệt đối không được đặt passed=True.")
            if not self.violations:
                raise ValueError("status=BLOCKED bắt buộc phải có ít nhất 1 violation.")
            if self.check_layer == "CANDIDATE_LAYER":
                if self.recommended_block_reason is not None:
                    raise ValueError(
                        "Tầng CANDIDATE_LAYER không được đề xuất TopicBlockReason khi candidate vi phạm (`FINAL-02`)."
                    )
                if self.failure_classification != PolicyFailureClassification.CANDIDATE_PROHIBITED_CONTENT:
                    raise ValueError(
                        "Tầng CANDIDATE_LAYER BLOCKED bắt buộc dùng failure_classification=CANDIDATE_PROHIBITED_CONTENT."
                    )
            elif self.check_layer == "TOPIC_LAYER":
                if self.recommended_block_reason != TopicBlockReason.POLICY_PROHIBITED:
                    raise ValueError(
                        "Tầng TOPIC_LAYER BLOCKED bắt buộc đề xuất recommended_block_reason=POLICY_PROHIBITED."
                    )
                if self.failure_classification != PolicyFailureClassification.TOPIC_POLICY_PROHIBITED:
                    raise ValueError(
                        "Tầng TOPIC_LAYER BLOCKED bắt buộc dùng failure_classification=TOPIC_POLICY_PROHIBITED."
                    )
        elif self.status == ProhibitedCheckStatus.UNCERTAIN:
            if self.passed:
                raise ValueError("status=UNCERTAIN tuyệt đối không được đặt passed=True.")
            if self.violations:
                raise ValueError("Nếu đã có confirmed violations thì status phải là BLOCKED, không được là UNCERTAIN.")
            if self.recommended_block_reason is not None:
                raise ValueError("status=UNCERTAIN không được đề xuất recommended_block_reason.")
            if self.failure_classification != PolicyFailureClassification.CONTEXT_OR_COVERAGE_UNCERTAIN:
                raise ValueError(
                    "status=UNCERTAIN bắt buộc dùng failure_classification=CONTEXT_OR_COVERAGE_UNCERTAIN."
                )
            if (
                not self.uncertain_reasons
                and not self.unresolved_claim_ids
                and self.all_referenced_skus_checked
                and not self.unchecked_referenced_sku_ids
                and not self.unreferenced_mentioned_sku_ids
            ):
                raise ValueError("status=UNCERTAIN phải ghi rõ lý do bất định hoặc thiếu độ phủ SKU.")
        return self


class DraftTopicPolicyReport(BaseModel):
    """Báo cáo kiểm tra chính sách cấm cho từng `StoryTopic` trong bản nháp (`CR-T05-01`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    topic_id: NonBlankStr
    arc_id: NonBlankStr
    effective_sku_id: OptionalNonBlankStr = None
    status: ProhibitedCheckStatus
    passed: StrictBool
    violations: tuple[ProhibitedViolation, ...] = ()
    uncertain_reasons: tuple[NonBlankStr, ...] = ()
    unresolved_claim_ids: tuple[NonBlankStr, ...] = ()
    unresolved_fact_refs: tuple[NonBlankStr, ...] = ()
    checked_sku_ids: tuple[NonBlankStr, ...] = ()
    unreferenced_mentioned_sku_ids: tuple[NonBlankStr, ...] = ()

    @model_validator(mode="after")
    def validate_draft_topic_report_consistency(self) -> DraftTopicPolicyReport:
        """Bảo đảm trạng thái và cờ `passed` của báo cáo chủ đề nháp luôn nhất quán."""
        if self.status == ProhibitedCheckStatus.PASS:
            if not self.passed:
                raise ValueError("DraftTopicPolicyReport status=PASS bắt buộc đặt passed=True.")
            if (
                self.violations
                or self.uncertain_reasons
                or self.unresolved_claim_ids
                or self.unresolved_fact_refs
                or self.unreferenced_mentioned_sku_ids
            ):
                raise ValueError("DraftTopicPolicyReport status=PASS không được chứa vi phạm hoặc mục chưa giải quyết.")
        elif self.status == ProhibitedCheckStatus.BLOCKED:
            if self.passed:
                raise ValueError("DraftTopicPolicyReport status=BLOCKED không được đặt passed=True.")
            if not self.violations:
                raise ValueError("DraftTopicPolicyReport status=BLOCKED phải có ít nhất 1 violation.")
        elif self.status == ProhibitedCheckStatus.UNCERTAIN:
            if self.passed:
                raise ValueError("DraftTopicPolicyReport status=UNCERTAIN không được đặt passed=True.")
            if self.violations:
                raise ValueError("DraftTopicPolicyReport có violation phải là BLOCKED, không được là UNCERTAIN.")
            if (
                not self.uncertain_reasons
                and not self.unresolved_claim_ids
                and not self.unresolved_fact_refs
                and not self.unreferenced_mentioned_sku_ids
            ):
                raise ValueError("DraftTopicPolicyReport status=UNCERTAIN phải ghi rõ lý do bất định.")
        return self


class DraftPolicyValidationResult(BaseModel):
    """Kết quả kiểm định chính sách cấm ở tầng bản nháp (`DRAFT`/`REVIEW_REQUIRED`, `CR-T05-01`).

    Lưu ý bất biến:
        DTO này KHÔNG PHẢI `ProhibitedPolicyContext` (`is_runtime_policy_context=False`) và
        KHÔNG PHẢI phán quyết xuất bản của P05 (`is_authoritative_publication_verdict=False`).
    """

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    decision_id: NonBlankStr
    rule_version: NonBlankStr
    is_runtime_policy_context: StrictFalse = False
    is_authoritative_publication_verdict: StrictFalse = False
    tenant_id: NonBlankStr
    session_id: NonBlankStr
    plan_id: NonBlankStr
    plan_revision: StrictPositiveInt
    plan_approval_status: Literal["DRAFT", "REVIEW_REQUIRED"]
    draft_binding_digest: Sha256HexStr
    policy_fingerprint: Sha256HexStr
    status: ProhibitedCheckStatus
    passed: StrictBool
    violations: tuple[ProhibitedViolation, ...] = ()
    uncertain_reasons: tuple[NonBlankStr, ...] = ()
    topic_reports: tuple[DraftTopicPolicyReport, ...] = ()
    checked_sku_ids: tuple[NonBlankStr, ...] = ()
    sku_snapshot_bindings: tuple[tuple[NonBlankStr, SnapshotVersions], ...] = ()
    evaluated_at: StrictAwareDatetime
    integrity_seal: Optional[Sha256HexStr] = None

    @model_validator(mode="after")
    def validate_draft_result_consistency(self) -> DraftPolicyValidationResult:
        """Kiểm định tính duy nhất của `topic_reports` và nhất quán trạng thái kết quả nháp."""
        seen_topics: set[str] = set()
        for report in self.topic_reports:
            if report.topic_id in seen_topics:
                raise ValueError(f"DraftPolicyValidationResult chứa topic_id trùng lặp: '{report.topic_id}'.")
            seen_topics.add(report.topic_id)

        if self.status == ProhibitedCheckStatus.PASS:
            if not self.passed:
                raise ValueError("DraftPolicyValidationResult status=PASS bắt buộc đặt passed=True.")
            if self.violations or self.uncertain_reasons or any(not r.passed for r in self.topic_reports):
                raise ValueError("DraftPolicyValidationResult status=PASS không được có vi phạm hoặc topic thất bại.")
        elif self.status == ProhibitedCheckStatus.BLOCKED:
            if self.passed:
                raise ValueError("DraftPolicyValidationResult status=BLOCKED không được đặt passed=True.")
            if not self.violations:
                raise ValueError("DraftPolicyValidationResult status=BLOCKED phải có ít nhất 1 violation.")
        elif self.status == ProhibitedCheckStatus.UNCERTAIN:
            if self.passed:
                raise ValueError("DraftPolicyValidationResult status=UNCERTAIN không được đặt passed=True.")
            if self.violations:
                raise ValueError("DraftPolicyValidationResult có violation phải là BLOCKED, không được là UNCERTAIN.")
            if not self.uncertain_reasons and all(r.passed for r in self.topic_reports):
                raise ValueError("DraftPolicyValidationResult status=UNCERTAIN phải ghi rõ lý do bất định.")
        return self

    def matches_draft_plan(self, draft_plan: StoryPlan) -> bool:
        """Xác nhận kết quả kiểm định nháp còn nguyên niêm phong HMAC và khớp với `draft_plan`."""
        if not isinstance(draft_plan, StoryPlan):
            return False
        if not verify_draft_policy_validation_seal(self):
            return False
        return (
            draft_plan.tenant_id == self.tenant_id
            and draft_plan.session_id == self.session_id
            and draft_plan.plan_id == self.plan_id
            and draft_plan.plan_revision == self.plan_revision
            and draft_plan.approval_status.value == self.plan_approval_status
            and compute_draft_plan_binding_digest(draft_plan) == self.draft_binding_digest
        )


def _draft_validation_seal_payload(result: DraftPolicyValidationResult) -> dict[str, Any]:
    dumped = result.model_dump(mode="json")
    dumped.pop("integrity_seal", None)
    return dumped


def verify_draft_policy_validation_seal(result: DraftPolicyValidationResult) -> bool:
    """Xác thực chữ ký HMAC-SHA256 nội tại chứng minh kết quả do `ProhibitedTopicGuard` cấp."""
    if not isinstance(result, DraftPolicyValidationResult):
        return False
    if result.integrity_seal is None:
        return False
    try:
        validated = DraftPolicyValidationResult.model_validate(result.model_dump())
    except Exception:
        return False
    expected = _compute_hmac_seal(_draft_validation_seal_payload(validated))
    return hmac.compare_digest(validated.integrity_seal or "", expected)


# ---------------------------------------------------------------------------
# Internal Helpers: Rule Extraction, Normalization & Entity Resolution
# ---------------------------------------------------------------------------


def _build_current_sku_contexts(
    *,
    tenant_id: str,
    plan_revision: Optional[int],
    session_epoch: Optional[int],
    evaluation_time: StrictAwareDatetime,
    sku_evidence_inputs: Sequence[EvidenceConflictInput | SkuEvidenceView],
    catalog_entities: Sequence[CatalogEntityMetadata],
    trusted_view_metadata_by_sku: Optional[Mapping[str, TrustedViewMetadata]],
) -> tuple[CurrentEvidenceContext, ...]:
    tenant_catalog = tuple(
        sorted((ent for ent in catalog_entities if ent.tenant_id == tenant_id), key=lambda e: e.sku_id)
    )
    contexts: list[CurrentEvidenceContext] = []
    seen_skus: set[str] = set()
    for raw_item in sku_evidence_inputs:
        if isinstance(raw_item, SkuEvidenceView):
            if raw_item.tenant_id != tenant_id:
                continue
            tm = trusted_view_metadata_by_sku.get(raw_item.sku_id) if trusted_view_metadata_by_sku else None
            ev_input = EvidenceConflictInput.from_sku_evidence_view(raw_item, trusted_metadata=tm)
        else:
            if raw_item.target_tenant_id != tenant_id:
                continue
            ev_input = raw_item

        if ev_input.target_sku_id in seen_skus:
            raise EvidenceScopeMismatchError(
                f"Trùng lặp SKU '{ev_input.target_sku_id}' trong tập nguồn hiện hành.",
                code="DUPLICATE_SKU_CONTEXT",
            )
        seen_skus.add(ev_input.target_sku_id)
        contexts.append(
            CurrentEvidenceContext.from_evidence_input(
                ev_input,
                evaluation_time=evaluation_time,
                catalog_entities=tenant_catalog,
                plan_revision=plan_revision,
                session_epoch=session_epoch,
            )
        )
    contexts.sort(key=lambda c: c.sku_id)
    return tuple(contexts)


def _strip_plan_generic_qualifiers(phrase: str) -> str:
    cleaned = _normalize_match_text(phrase)
    for trailing in _PLAN_GENERIC_TRAILING_QUALIFIERS:
        if cleaned.endswith(trailing):
            cleaned = cleaned[: -len(trailing)].strip(" ,.;:")
    cleaned = _PLAN_LEADING_META_VERBS_RE.sub("", cleaned).strip(" ,.;:")
    return cleaned


def _expand_plan_topic_rules(topic_text: str, idx: int) -> list[ProhibitedPolicyRule]:
    norm_full = _normalize_match_text(topic_text)
    if not norm_full:
        return []

    matched_lexicon: list[tuple[str, tuple[str, ...]]] = []
    matched_cues: list[str] = []
    matched_variants_set: set[str] = set()
    for theme_code, cues, variants in _BOUNDED_PLAN_LEXICON:
        hits = [cue for cue in cues if cue in norm_full]
        if hits:
            matched_lexicon.append((theme_code, variants))
            matched_cues.extend(hits)
            for v in variants:
                nv = _normalize_match_text(v)
                if nv:
                    matched_variants_set.add(nv)

    candidate_phrases: list[str] = []
    stripped = _strip_plan_generic_qualifiers(norm_full)
    if not matched_lexicon:
        candidate_phrases.append(norm_full)
        if stripped and len(stripped) >= 6 and stripped not in candidate_phrases:
            candidate_phrases.append(stripped)

    # Luôn tách thêm các mệnh đề tùy chỉnh theo dấu phẩy/chấm phẩy/'hoặc' kể cả khi đã khớp lexicon (`F-C03`).
    for raw_seg in re.split(r"[,;]|\bhoặc\b", stripped or norm_full):
        seg = _strip_plan_generic_qualifiers(raw_seg).strip(" .,:;")
        if len(seg) < 6 or len(seg.split()) < 2:
            continue
        if matched_lexicon and (
            any(cue in seg for cue in matched_cues)
            or seg in matched_variants_set
            or any(v in seg for v in matched_variants_set)
        ):
            continue
        if seg not in candidate_phrases:
            candidate_phrases.append(seg)

    rules: list[ProhibitedPolicyRule] = []
    for theme_code, variants in matched_lexicon:
        rule_id = "prule-plan-" + _canonical_json_sha256(
            {"idx": idx, "raw": norm_full, "theme": theme_code}
        )[:12]
        rules.append(
            ProhibitedPolicyRule(
                rule_id=rule_id,
                scope=PolicyRuleScope.PLAN_PROHIBITED,
                raw_phrase=normalize_unicode_clean(topic_text),
                normalized_phrase=norm_full,
                lexicon_variants=tuple(dict.fromkeys(_normalize_match_text(v) for v in variants if v)),
                theme_code=theme_code,
            )
        )

    if candidate_phrases:
        variants_clean = tuple(dict.fromkeys(p for p in candidate_phrases if p))
        rule_id = "prule-plan-" + _canonical_json_sha256(
            {"idx": idx, "raw": norm_full, "variants": variants_clean}
        )[:12]
        rules.append(
            ProhibitedPolicyRule(
                rule_id=rule_id,
                scope=PolicyRuleScope.PLAN_PROHIBITED,
                raw_phrase=normalize_unicode_clean(topic_text),
                normalized_phrase=variants_clean[0],
                lexicon_variants=variants_clean,
            )
        )
    return rules


def _split_sku_prohibited_variants(claim_text: str) -> tuple[str, ...]:
    norm = _normalize_match_text(claim_text).strip(" .,:;")
    if not norm:
        return ()
    variants: list[str] = [norm]
    for seg in re.split(r"[,;]|\bhoặc\b", norm):
        s = seg.strip(" .,:;")
        if len(s) >= 4 and s not in variants:
            variants.append(s)
    return tuple(variants)


def _match_rule_in_text(text: str, rule: ProhibitedPolicyRule) -> Optional[str]:
    """Khớp quy tắc theo NFC lowercase, alnum-token (chống chèn dấu câu) và bỏ dấu có kiểm soát."""
    norm_text = _normalize_match_text(text)
    alnum_text = f" {_normalize_alnum_tokens(text)} "
    unaccented_text = strip_vietnamese_accents(norm_text)
    unaccented_alnum_text = f" {strip_vietnamese_accents(_normalize_alnum_tokens(text))} "

    probes = rule.lexicon_variants if rule.lexicon_variants else (rule.normalized_phrase,)
    for probe in probes:
        probe_norm = _normalize_match_text(probe)
        if not probe_norm:
            continue
        if _contains_whole_phrase(norm_text, probe_norm):
            return probe_norm
        probe_alnum = _normalize_alnum_tokens(probe_norm)
        if probe_alnum and f" {probe_alnum} " in alnum_text:
            return probe_norm
        # Chỉ áp dụng bỏ dấu cho cụm >= 2 từ và >= 7 ký tự để tránh đụng độ từ đơn ngắn tiếng Việt.
        unaccented_probe = strip_vietnamese_accents(probe_norm)
        if len(unaccented_probe.split()) >= 2 and len(unaccented_probe) >= 7:
            if _contains_whole_phrase(unaccented_text, unaccented_probe):
                return probe_norm
            unaccented_probe_alnum = strip_vietnamese_accents(probe_alnum)
            if unaccented_probe_alnum and f" {unaccented_probe_alnum} " in unaccented_alnum_text:
                return probe_norm
    return None


def _local_negation_prefix(window: str) -> str:
    """Giới hạn cửa sổ phủ định trong phạm vi mệnh đề hiện tại, không vượt qua dấu phẩy hay từ nối tương phản."""
    return re.split(r"[,;!?]|\b(?:nhưng|tuy\s+nhiên|mà\s+còn)\b", window)[-1]


def _has_negation_context(text: str, matched_phrase: str) -> bool:
    norm = _normalize_match_text(text)
    probe = _normalize_match_text(matched_phrase)
    if not probe:
        return False
    pattern = re.compile(rf"(?<!\w){re.escape(probe)}(?!\w)", re.IGNORECASE)
    matches = list(pattern.finditer(norm))
    if not matches:
        alnum_text = _normalize_alnum_tokens(norm)
        alnum_probe = _normalize_alnum_tokens(probe)
        alnum_matches = list(re.finditer(rf"(?<!\w){re.escape(alnum_probe)}(?!\w)", alnum_text, re.IGNORECASE))
        if not alnum_matches:
            unacc_norm = strip_vietnamese_accents(norm)
            unacc_probe = strip_vietnamese_accents(probe)
            unacc_matches = list(re.finditer(rf"(?<!\w){re.escape(unacc_probe)}(?!\w)", unacc_norm, re.IGNORECASE)) if unacc_probe else []
            if unacc_matches:
                unacc_neg_re = re.compile(strip_vietnamese_accents(_NEGATION_ECHO_CUE_RE.pattern), re.IGNORECASE)
                return all(
                    unacc_neg_re.search(_local_negation_prefix(unacc_norm[max(0, m.start() - 32) : m.start()])) is not None
                    for m in unacc_matches
                )
            return False
        return all(
            _NEGATION_ECHO_CUE_RE.search(_local_negation_prefix(alnum_text[max(0, m.start() - 32) : m.start()])) is not None
            for m in alnum_matches
        )
    # Chỉ phân loại ECHO nếu MỌI lần xuất hiện đều đứng sau ngữ cảnh phủ định cùng mệnh đề (`F-C15`).
    return all(
        _NEGATION_ECHO_CUE_RE.search(_local_negation_prefix(norm[max(0, m.start() - 32) : m.start()])) is not None
        for m in matches
    )


def _match_skus_in_text(text: str, matchers: tuple[EntityMatcher, ...]) -> tuple[str, ...]:
    lower = _normalize_match_text(text)
    unaccented = strip_vietnamese_accents(lower)
    matched: list[str] = []
    for matcher in matchers:
        found = any(_contains_whole_phrase(lower, pat) for pat in matcher.accented_patterns)
        if not found:
            found = any(_contains_whole_phrase(unaccented, pat) for pat in matcher.unaccented_patterns)
        if found:
            matched.append(matcher.sku_id)
    return tuple(matched)


def _segment_clauses_with_entity_binding(
    text: str,
    *,
    referenced_skus: tuple[str, ...],
    matchers: tuple[EntityMatcher, ...],
    allow_single_sku_default: bool,
) -> tuple[tuple[str, Optional[str], EntityBindingStatus], ...]:
    """Tái sử dụng `split_clauses_numeric_safe` và quy tắc gán thực thể trong câu của T03 (`A-REV-02`)."""
    clauses = split_clauses_numeric_safe(text)
    if not clauses:
        return ()

    norm_full = _normalize_match_text(text)
    full_matched = _match_skus_in_text(norm_full, matchers)
    has_multiple_skus = (
        len(full_matched) > 1
        or len(referenced_skus) > 1
        or any(_contains_whole_phrase(norm_full, p) for p in _CROSS_SKU_COMPARATIVE_PRONOUNS)
    )
    default_sku = referenced_skus[0] if len(referenced_skus) == 1 else None

    # Tách theo câu gốc bằng dấu kết thúc câu để không rò ngữ cảnh SKU qua ranh giới câu.
    raw_sentences = [
        s.strip()
        for s in re.split(r"[!?\n;]+|(?<!\d)\.(?!\d)", normalize_unicode_clean(text))
        if s.strip()
    ]
    results: list[tuple[str, Optional[str], EntityBindingStatus]] = []
    for sentence in raw_sentences:
        sent_clauses = split_clauses_numeric_safe(sentence)
        last_explicit_sku: Optional[str] = None
        for clause in sent_clauses:
            lower = _normalize_match_text(clause)
            clause_skus = _match_skus_in_text(clause, matchers)
            starts_contrast = re.match(r"^(?:còn|trong khi|riêng|nhưng|tuy nhiên)\b", lower) is not None
            has_amb_pronoun = any(_contains_whole_phrase(lower, p) for p in _AMBIGUOUS_PRONOUN_CUES)
            has_cross_pronoun = any(_contains_whole_phrase(lower, p) for p in _CROSS_SKU_COMPARATIVE_PRONOUNS)

            if len(clause_skus) == 1 and not has_cross_pronoun and not (has_amb_pronoun and has_multiple_skus):
                bound_sku = clause_skus[0]
                last_explicit_sku = bound_sku
                status = (
                    EntityBindingStatus.EXACT_TARGET
                    if bound_sku in referenced_skus
                    else EntityBindingStatus.EXACT_OTHER_SKU
                )
            elif len(clause_skus) == 1 and (has_cross_pronoun or (has_amb_pronoun and has_multiple_skus)):
                last_explicit_sku = None
                bound_sku = None
                status = EntityBindingStatus.AMBIGUOUS_ENTITY
            elif len(clause_skus) > 1:
                last_explicit_sku = None
                bound_sku = None
                status = EntityBindingStatus.AMBIGUOUS_ENTITY
            elif has_amb_pronoun and (has_multiple_skus or has_cross_pronoun):
                bound_sku = None
                status = EntityBindingStatus.AMBIGUOUS_ENTITY
            elif (
                last_explicit_sku is not None
                and not starts_contrast
                and not has_amb_pronoun
                and not has_cross_pronoun
            ):
                bound_sku = last_explicit_sku
                status = (
                    EntityBindingStatus.EXACT_TARGET
                    if bound_sku in referenced_skus
                    else EntityBindingStatus.EXACT_OTHER_SKU
                )
            elif has_multiple_skus:
                last_explicit_sku = None
                bound_sku = None
                status = EntityBindingStatus.AMBIGUOUS_ENTITY
            elif allow_single_sku_default and default_sku is not None:
                bound_sku = default_sku
                status = EntityBindingStatus.EXACT_TARGET
            else:
                bound_sku = None
                status = EntityBindingStatus.AMBIGUOUS_ENTITY

            results.append((clause, bound_sku, status))
    return tuple(results)


def _merge_catalog_entities(
    tenant_id: str,
    prepared_by_sku: dict[str, PreparedEvidence],
    extra_catalog: Sequence[CatalogEntityMetadata],
) -> tuple[CatalogEntityMetadata, ...]:
    merged: dict[str, CatalogEntityMetadata] = {}
    for ent in extra_catalog:
        if ent.tenant_id != tenant_id:
            continue
        if ent.sku_id in merged:
            raise EvidenceScopeMismatchError(
                f"Danh mục chứa sku_id trùng lặp '{ent.sku_id}' trong cùng tenant.",
                code="DUPLICATE_CATALOG_SKU",
            )
        merged[ent.sku_id] = ent

    for sku_id, prep in prepared_by_sku.items():
        for ent in prep.catalog_entities:
            if ent.tenant_id != tenant_id:
                continue
            if ent.sku_id not in merged:
                merged[ent.sku_id] = ent
        if sku_id not in merged:
            merged[sku_id] = CatalogEntityMetadata(
                tenant_id=tenant_id,
                sku_id=sku_id,
                sku_name=prep.sku_name,
            )
    return tuple(sorted(merged.values(), key=lambda e: e.sku_id))


# ---------------------------------------------------------------------------
# Main Two-Layer Guardrail: ProhibitedTopicGuard (T04.3 & T04.4)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _PreparedPolicyMaterials:
    """Vật liệu chính sách đã chuẩn hóa dùng chung giữa Stage 1 runtime và kiểm định bản nháp."""

    tenant_id: str
    merged_catalog: tuple[CatalogEntityMetadata, ...]
    catalog_fp: str
    system_rules: tuple[ProhibitedPolicyRule, ...]
    plan_rules: tuple[ProhibitedPolicyRule, ...]
    plan_policy_status: PolicySourceStatus
    sku_slices: tuple[SkuPolicySlice, ...]
    valid_starts: tuple[datetime, ...]
    valid_ends: tuple[datetime, ...]
    future_activations: tuple[datetime, ...]
    redacted_foreign_count: int


class ProhibitedTopicGuard:
    """Bộ bảo vệ chủ đề và tuyên bố bị cấm hai tầng tất định (`E04-T04`, tighten-only)."""

    RULE_VERSION: Final[str] = "e04-t04-ptg-v1"

    def __init__(self, extra_system_prohibited_phrases: Sequence[str] = ()) -> None:
        """Khởi tạo guard; chỉ cho phép BỔ SUNG cụm cấm hệ thống, không bao giờ bỏ mặc định."""
        seen: set[str] = set()
        ordered: list[str] = []
        for raw in (*SYSTEM_DEFAULT_PROHIBITED_PHRASES, *extra_system_prohibited_phrases):
            cleaned = _normalize_match_text(raw)
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                ordered.append(cleaned)
        self._system_phrases: tuple[str, ...] = tuple(ordered)
        self._system_echo_guard = ProhibitedEchoGuard(extra_prohibited_phrases=self._system_phrases)
        self._conflict_detector = EvidenceConflictDetector()

    @property
    def system_phrases(self) -> tuple[str, ...]:
        """Danh sách cụm từ cấm mặc định bất biến ở mức hệ thống."""
        return self._system_phrases

    def _prepare_verified_policy_materials(
        self,
        *,
        story_plan: StoryPlan,
        sku_evidence_inputs: Sequence[EvidenceConflictInput | SkuEvidenceView],
        evaluation_time: StrictAwareDatetime,
        catalog_entities: Sequence[CatalogEntityMetadata] = (),
        trusted_view_metadata_by_sku: Optional[Mapping[str, TrustedViewMetadata]] = None,
        missing_trusted_view_code: str = "UNVERIFIED_VIEW_PROHIBITED_CLAIMS",
    ) -> _PreparedPolicyMaterials:
        """Chuẩn hóa quy tắc hệ thống/kế hoạch và lát cắt từng SKU qua `EvidenceConflictDetector`."""
        tenant_id = story_plan.tenant_id
        tenant_catalog_arg = tuple(
            sorted((ent for ent in catalog_entities if ent.tenant_id == tenant_id), key=lambda e: e.sku_id)
        )
        redacted_foreign_count = sum(
            1 for ent in catalog_entities if ent.tenant_id != tenant_id
        )

        prepared_by_sku: dict[str, PreparedEvidence] = {}
        raw_input_by_sku: dict[str, EvidenceConflictInput] = {}
        view_prohibited_by_sku: dict[str, tuple[str, ...]] = {}

        for raw_item in sku_evidence_inputs:
            if isinstance(raw_item, SkuEvidenceView):
                if raw_item.tenant_id != tenant_id:
                    redacted_foreign_count += 1
                    continue
                tm = trusted_view_metadata_by_sku.get(raw_item.sku_id) if trusted_view_metadata_by_sku else None
                if tm is None:
                    raise UnverifiableEvidenceContextError(
                        f"SkuEvidenceView cho '{raw_item.sku_id}' thiếu TrustedViewMetadata certified (claims_certified_approved=True).",
                        code=missing_trusted_view_code,
                    )
                if not tm.claims_certified_approved:
                    raise UnverifiableEvidenceContextError(
                        f"SkuEvidenceView cho '{raw_item.sku_id}' thiếu TrustedViewMetadata certified (claims_certified_approved=True).",
                        code="UNVERIFIED_VIEW_PROHIBITED_CLAIMS",
                    )
                ev_input = EvidenceConflictInput.from_sku_evidence_view(raw_item, trusted_metadata=tm)
                if raw_item.prohibited_claims:
                    view_prohibited_by_sku[raw_item.sku_id] = tuple(raw_item.prohibited_claims)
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

        system_rules = tuple(
            ProhibitedPolicyRule(
                rule_id="prule-sys-" + _canonical_json_sha256({"phrase": phrase})[:12],
                scope=PolicyRuleScope.SYSTEM_DEFAULT,
                raw_phrase=phrase,
                normalized_phrase=phrase,
                lexicon_variants=(phrase,),
            )
            for phrase in self._system_phrases
        )

        plan_rules_list: list[ProhibitedPolicyRule] = []
        for idx, pt in enumerate(story_plan.prohibited_topics):
            plan_rules_list.extend(_expand_plan_topic_rules(pt, idx))
        plan_rules = tuple(plan_rules_list)
        plan_policy_status = (
            PolicySourceStatus.VERIFIED_AUTHORITATIVE
            if plan_rules
            else PolicySourceStatus.VERIFIED_EMPTY
        )

        sku_slices: list[SkuPolicySlice] = []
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

            prohibited_rules_list: list[ProhibitedPolicyRule] = []
            allowed_claims_pairs: list[tuple[str, str]] = []
            seen_prohibited_phrases: set[str] = set()

            for cl in ev_input.claims:
                if cl.tenant_id is not None and cl.tenant_id != tenant_id:
                    continue
                if cl.sku_id != sku_id:
                    continue
                if cl.approval_kind != ApprovalMetadataKind.EXPLICIT:
                    raise UnverifiableEvidenceContextError(
                        f"ClaimRecord '{cl.claim_id}' thiếu metadata approval tường minh.",
                        code="CLAIM_MISSING_APPROVAL",
                    )
                status_upper = (cl.approval_status or "").strip().upper()
                if status_upper != "APPROVED":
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
                    norm_claim = _normalize_match_text(cl.claim_text)
                    variants = _split_sku_prohibited_variants(cl.claim_text)
                    if norm_claim and norm_claim not in seen_prohibited_phrases:
                        seen_prohibited_phrases.add(norm_claim)
                        rule_id = "prule-sku-" + _canonical_json_sha256(
                            {
                                "tenant_id": tenant_id,
                                "sku_id": sku_id,
                                "claim_id": cl.claim_id,
                                "phrase": norm_claim,
                            }
                        )[:12]
                        prohibited_rules_list.append(
                            ProhibitedPolicyRule(
                                rule_id=rule_id,
                                scope=PolicyRuleScope.SKU_PROHIBITED,
                                source_sku_id=sku_id,
                                source_claim_id=cl.claim_id,
                                raw_phrase=normalize_unicode_clean(cl.claim_text),
                                normalized_phrase=norm_claim,
                                lexicon_variants=variants,
                            )
                        )
                else:
                    allowed_claims_pairs.append((cl.claim_id, normalize_unicode_clean(cl.claim_text)))

            for view_phrase in view_prohibited_by_sku.get(sku_id, ()):
                norm_vp = _normalize_match_text(view_phrase)
                if norm_vp and norm_vp not in seen_prohibited_phrases:
                    seen_prohibited_phrases.add(norm_vp)
                    variants = _split_sku_prohibited_variants(view_phrase)
                    rule_id = "prule-sku-" + _canonical_json_sha256(
                        {"tenant_id": tenant_id, "sku_id": sku_id, "phrase": norm_vp}
                    )[:12]
                    prohibited_rules_list.append(
                        ProhibitedPolicyRule(
                            rule_id=rule_id,
                            scope=PolicyRuleScope.SKU_PROHIBITED,
                            source_sku_id=sku_id,
                            source_claim_id=None,
                            raw_phrase=normalize_unicode_clean(view_phrase),
                            normalized_phrase=norm_vp,
                            lexicon_variants=variants,
                        )
                    )

            prohibited_rules_list.sort(key=lambda r: (r.normalized_phrase, r.rule_id))
            allowed_claims_pairs.sort(key=lambda pair: pair[0])
            slice_status = (
                PolicySourceStatus.VERIFIED_AUTHORITATIVE
                if prohibited_rules_list
                else PolicySourceStatus.VERIFIED_EMPTY
            )
            sku_slices.append(
                SkuPolicySlice(
                    sku_id=sku_id,
                    sku_name=prep.sku_name,
                    snapshot_versions=prep.snapshot_versions,
                    source_fingerprint=prep.source_fingerprint,
                    catalog_fingerprint=prep.catalog_fingerprint,
                    policy_source_status=slice_status,
                    prohibited_rules=tuple(prohibited_rules_list),
                    allowed_claims_by_id=tuple(allowed_claims_pairs),
                    active_chunk_ids=prep.active_chunk_ids,
                    validity_intersection_start=prep.validity_intersection_start,
                    validity_intersection_end=prep.validity_intersection_end,
                    next_future_activation_at=prep.next_future_activation_at,
                )
            )

        return _PreparedPolicyMaterials(
            tenant_id=tenant_id,
            merged_catalog=merged_catalog,
            catalog_fp=catalog_fp,
            system_rules=system_rules,
            plan_rules=plan_rules,
            plan_policy_status=plan_policy_status,
            sku_slices=tuple(sku_slices),
            valid_starts=tuple(valid_starts),
            valid_ends=tuple(valid_ends),
            future_activations=tuple(future_activations),
            redacted_foreign_count=redacted_foreign_count,
        )

    def prepare_policy_context(
        self,
        *,
        story_plan: StoryPlan,
        sku_evidence_inputs: Sequence[EvidenceConflictInput | SkuEvidenceView],
        evaluation_time: StrictAwareDatetime,
        catalog_entities: Sequence[CatalogEntityMetadata] = (),
        trusted_view_metadata_by_sku: Optional[Mapping[str, TrustedViewMetadata]] = None,
        session_epoch: Optional[int] = None,
    ) -> ProhibitedPolicyContext:
        """Stage 1: Xác thực `StoryPlan` `APPROVED`, nguồn từng SKU và niêm phong context."""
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

        materials = self._prepare_verified_policy_materials(
            story_plan=story_plan,
            sku_evidence_inputs=sku_evidence_inputs,
            evaluation_time=evaluation_time,
            catalog_entities=catalog_entities,
            trusted_view_metadata_by_sku=trusted_view_metadata_by_sku,
            missing_trusted_view_code="UNVERIFIED_VIEW_PROHIBITED_CLAIMS",
        )
        tenant_id = materials.tenant_id
        merged_catalog = materials.merged_catalog
        catalog_fp = materials.catalog_fp
        system_rules = materials.system_rules
        plan_rules = materials.plan_rules
        plan_policy_status = materials.plan_policy_status
        sku_slices = materials.sku_slices
        valid_starts = materials.valid_starts
        valid_ends = materials.valid_ends
        future_activations = materials.future_activations
        redacted_foreign_count = materials.redacted_foreign_count

        topic_fps = tuple(
            sorted(
                (
                    (topic.topic_id, compute_topic_content_fingerprint(topic))
                    for arc in story_plan.arcs
                    for topic in arc.topics
                ),
                key=lambda item: item[0],
            )
        )
        topic_skus = tuple(
            sorted(
                (
                    (topic.topic_id, topic.sku_id)
                    for arc in story_plan.arcs
                    for topic in arc.topics
                ),
                key=lambda item: item[0],
            )
        )

        plan_fp = compute_story_plan_fingerprint(story_plan)
        policy_fp = _canonical_json_sha256(
            {
                "rule_version": self.RULE_VERSION,
                "tenant_id": tenant_id,
                "plan_id": story_plan.plan_id,
                "plan_revision": story_plan.plan_revision,
                "plan_content_fingerprint": plan_fp,
                "system_rules": [r.normalized_phrase for r in system_rules],
                "plan_rules": [
                    {
                        "phrase": r.normalized_phrase,
                        "variants": list(r.lexicon_variants),
                        "theme_code": r.theme_code,
                    }
                    for r in plan_rules
                ],
                "sku_rules": [
                    {
                        "sku_id": sl.sku_id,
                        "source_fp": sl.source_fingerprint,
                        "rules": [
                            {"phrase": r.normalized_phrase, "variants": list(r.lexicon_variants)}
                            for r in sl.prohibited_rules
                        ],
                    }
                    for sl in sku_slices
                ],
                "catalog_fingerprint": catalog_fp,
            }
        )
        prepared_id = "ptg-prep-" + _canonical_json_sha256(
            {"policy_fp": policy_fp, "prepared_at": _dt_canonical(evaluation_time)}
        )[:16]

        placeholder_seal = "0" * 64
        draft_ctx = ProhibitedPolicyContext(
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
            plan_content_fingerprint=plan_fp,
            policy_fingerprint=policy_fp,
            plan_policy_status=plan_policy_status,
            system_rules=system_rules,
            plan_rules=plan_rules,
            sku_slices=sku_slices,
            topic_fingerprints=topic_fps,
            topic_sku_map=topic_skus,
            catalog_entities=merged_catalog,
            catalog_fingerprint=catalog_fp,
            prepared_at=evaluation_time,
            validity_intersection_start=max(valid_starts) if valid_starts else None,
            validity_intersection_end=min(valid_ends) if valid_ends else None,
            next_future_activation_at=min(future_activations) if future_activations else None,
            redacted_foreign_tenant_count=redacted_foreign_count,
            integrity_seal=placeholder_seal,
        )
        seal = _compute_hmac_seal(_policy_context_seal_payload(draft_ctx))
        payload = draft_ctx.model_dump()
        payload["integrity_seal"] = seal
        return ProhibitedPolicyContext.model_validate(payload)

    def validate_draft_story_plan(
        self,
        *,
        draft_plan: StoryPlan,
        sku_evidence_inputs: Sequence[EvidenceConflictInput | SkuEvidenceView],
        evaluation_time: StrictAwareDatetime,
        catalog_entities: Sequence[CatalogEntityMetadata] = (),
        trusted_view_metadata_by_sku: Optional[Mapping[str, TrustedViewMetadata]] = None,
    ) -> DraftPolicyValidationResult:
        """Kiểm định chính sách cấm ở tầng bản nháp (`DRAFT`/`REVIEW_REQUIRED`) không tạo runtime context (`CR-T05-01`)."""
        if not isinstance(evaluation_time, datetime) or evaluation_time.tzinfo is None or evaluation_time.utcoffset() is None:
            raise UnverifiableEvidenceContextError(
                "evaluation_time bắt buộc phải là timezone-aware datetime tường minh.",
                code="UNVERIFIED_EVALUATION_TIME",
            )
        if not isinstance(draft_plan, StoryPlan):
            raise UnverifiableEvidenceContextError(
                "draft_plan phải là thực thể StoryPlan hợp lệ.",
                code="INVALID_DRAFT_PLAN_TYPE",
            )
        if draft_plan.approval_status not in (
            StoryPlanApprovalStatus.DRAFT,
            StoryPlanApprovalStatus.REVIEW_REQUIRED,
        ):
            raise UnverifiableEvidenceContextError(
                f"validate_draft_story_plan chỉ chấp nhận DRAFT hoặc REVIEW_REQUIRED, nhận được '{draft_plan.approval_status.value}'.",
                code="INVALID_DRAFT_PLAN_STATUS",
            )
        if draft_plan.approved_by is not None or draft_plan.approved_at is not None:
            raise UnverifiableEvidenceContextError(
                "Bản nháp StoryPlan không được mang sẵn metadata phê duyệt (approved_by/approved_at).",
                code="FORGED_DRAFT_APPROVAL_METADATA",
            )

        materials = self._prepare_verified_policy_materials(
            story_plan=draft_plan,
            sku_evidence_inputs=sku_evidence_inputs,
            evaluation_time=evaluation_time,
            catalog_entities=catalog_entities,
            trusted_view_metadata_by_sku=trusted_view_metadata_by_sku,
            missing_trusted_view_code="MISSING_PINNED_SKU_POLICY_INPUT",
        )
        slice_by_sku = {sl.sku_id: sl for sl in materials.sku_slices}

        # Bắt buộc có đủ input/slice đã kiểm chứng cho toàn bộ pinned_sku_ids trong bản nháp.
        missing_pinned = [sku_id for sku_id in draft_plan.pinned_sku_ids if sku_id not in slice_by_sku]
        if missing_pinned:
            raise UnverifiableEvidenceContextError(
                f"Thiếu ngữ cảnh bằng chứng/chính sách cho các SKU ghim: {missing_pinned}.",
                code="MISSING_PINNED_SKU_POLICY_INPUT",
            )

        # Kiểm tra bắt buộc không thiếu hoặc lệch knowledge_versions_by_sku cho toàn bộ pinned_sku_ids.
        for sku_id in draft_plan.pinned_sku_ids:
            expected_kv = slice_by_sku[sku_id].snapshot_versions.knowledge_version
            recorded_kv = draft_plan.knowledge_versions_by_sku.get(sku_id)
            if recorded_kv is None or recorded_kv != expected_kv:
                raise StalePreparedEvidenceError(
                    f"knowledge_versions_by_sku của '{sku_id}' ({recorded_kv}) lệch với nguồn hiện hành ({expected_kv}).",
                    code="STALE_DRAFT_KNOWLEDGE_VERSION",
                )

        sku_echo_guards: dict[str, Optional[ProhibitedEchoGuard]] = {}
        for s_id, sl in slice_by_sku.items():
            sku_echo_guards[s_id] = (
                ProhibitedEchoGuard(
                    extra_prohibited_phrases=[
                        v
                        for r in sl.prohibited_rules
                        for v in (r.lexicon_variants or (r.normalized_phrase,))
                    ]
                )
                if sl.prohibited_rules
                else None
            )

        pinned_skus = tuple(draft_plan.pinned_sku_ids)
        default_sku_id = pinned_skus[0] if pinned_skus else "SHOP_WIDE"
        default_sku_name = (
            slice_by_sku[default_sku_id].sku_name
            if default_sku_id in slice_by_sku
            else "Shop Catalog"
        )
        matchers = build_entity_matchers(
            tenant_id=materials.tenant_id,
            target_sku_id=default_sku_id,
            target_sku_name=default_sku_name,
            catalog_entities=materials.merged_catalog,
        )

        plan_violations: list[ProhibitedViolation] = []
        plan_uncertain: list[str] = []

        def _check_unscoped_or_entity_bound_text(
            *,
            text_val: str,
            field_location: str,
            bound_sku_id: Optional[str],
            target_violations: list[ProhibitedViolation],
            target_uncertain: list[str],
            checked_skus_acc: set[str],
            unreferenced_acc: set[str],
            uncertain_prefix: str,
        ) -> None:
            self._check_system_and_echo_on_text(
                text=text_val,
                field_location=field_location,
                system_rules=materials.system_rules,
                bound_sku_id=bound_sku_id,
                violations=target_violations,
            )
            self._check_plan_rules_on_text(
                text=text_val,
                field_location=field_location,
                plan_rules=materials.plan_rules,
                bound_sku_id=bound_sku_id,
                violations=target_violations,
            )
            if bound_sku_id is not None:
                sl = slice_by_sku[bound_sku_id]
                self._check_sku_rules_on_text(
                    text=text_val,
                    field_location=field_location,
                    sku_id=bound_sku_id,
                    sku_rules=sl.prohibited_rules,
                    sku_echo_guard=sku_echo_guards.get(bound_sku_id),
                    violations=target_violations,
                )
                mentioned_skus = _match_skus_in_text(text_val, matchers)
                for m_sku in mentioned_skus:
                    if m_sku != bound_sku_id:
                        unreferenced_acc.add(m_sku)
                        target_uncertain.append(f"{uncertain_prefix}_CROSS_SKU_MENTION:{m_sku}")
                        if m_sku in slice_by_sku:
                            self._check_sku_rules_on_text(
                                text=text_val,
                                field_location=f"{field_location}.cross_sku[{m_sku}]",
                                sku_id=m_sku,
                                sku_rules=slice_by_sku[m_sku].prohibited_rules,
                                sku_echo_guard=sku_echo_guards.get(m_sku),
                                violations=target_violations,
                            )
                return

            clauses_bound = _segment_clauses_with_entity_binding(
                text_val,
                referenced_skus=pinned_skus,
                matchers=matchers,
                allow_single_sku_default=False,
            )
            for c_idx, (c_text, c_sku, c_status) in enumerate(clauses_bound):
                c_loc = f"{field_location}.clause[{c_idx}]"
                if c_status == EntityBindingStatus.EXACT_TARGET and c_sku is not None and c_sku in slice_by_sku:
                    checked_skus_acc.add(c_sku)
                    self._check_sku_rules_on_text(
                        text=c_text,
                        field_location=c_loc,
                        sku_id=c_sku,
                        sku_rules=slice_by_sku[c_sku].prohibited_rules,
                        sku_echo_guard=sku_echo_guards.get(c_sku),
                        violations=target_violations,
                    )
                elif c_status == EntityBindingStatus.EXACT_OTHER_SKU and c_sku is not None:
                    unreferenced_acc.add(c_sku)
                    target_uncertain.append(f"{uncertain_prefix}_UNCHECKED_SKU:{c_sku}")
                elif c_status == EntityBindingStatus.AMBIGUOUS_ENTITY:
                    for s_id, sl in slice_by_sku.items():
                        for rule in sl.prohibited_rules:
                            if _match_rule_in_text(c_text, rule) is not None:
                                target_uncertain.append(
                                    f"AMBIGUOUS_DRAFT_PROHIBITED_RISK:{s_id}:{rule.rule_id}"
                                )
                        eg = sku_echo_guards.get(s_id)
                        if eg is not None and not eg.check(c_text).passed:
                            target_uncertain.append(f"AMBIGUOUS_DRAFT_ECHO_RISK:{s_id}")

        plan_checked_skus: set[str] = set()
        plan_unref_skus: set[str] = set()

        _check_unscoped_or_entity_bound_text(
            text_val=draft_plan.session_goal,
            field_location="plan.session_goal",
            bound_sku_id=None,
            target_violations=plan_violations,
            target_uncertain=plan_uncertain,
            checked_skus_acc=plan_checked_skus,
            unreferenced_acc=plan_unref_skus,
            uncertain_prefix="SESSION_GOAL",
        )

        for m_idx, msg in enumerate(draft_plan.mandatory_messages):
            _check_unscoped_or_entity_bound_text(
                text_val=msg,
                field_location=f"plan.mandatory_messages[{m_idx}]",
                bound_sku_id=None,
                target_violations=plan_violations,
                target_uncertain=plan_uncertain,
                checked_skus_acc=plan_checked_skus,
                unreferenced_acc=plan_unref_skus,
                uncertain_prefix="MANDATORY_MESSAGE",
            )

        topic_reports: list[DraftTopicPolicyReport] = []
        all_violations: list[ProhibitedViolation] = list(plan_violations)
        all_uncertain: list[str] = list(plan_uncertain)

        for arc in draft_plan.arcs:
            arc_fields: list[tuple[str, str]] = [(f"arcs[{arc.arc_id}].title", arc.title)]
            if arc.preview_text is not None:
                arc_fields.append((f"arcs[{arc.arc_id}].preview_text", arc.preview_text))
            for arc_loc, arc_text in arc_fields:
                _check_unscoped_or_entity_bound_text(
                    text_val=arc_text,
                    field_location=arc_loc,
                    bound_sku_id=arc.sku_id,
                    target_violations=all_violations,
                    target_uncertain=all_uncertain,
                    checked_skus_acc=plan_checked_skus,
                    unreferenced_acc=plan_unref_skus,
                    uncertain_prefix=f"ARC[{arc.arc_id}]",
                )

            for topic in arc.topics:
                effective_sku_id = topic.sku_id if topic.sku_id is not None else arc.sku_id
                topic_violations: list[ProhibitedViolation] = []
                topic_uncertain: list[str] = []
                unresolved_claim_ids: list[str] = []
                unresolved_fact_refs: list[str] = []
                checked_skus_set: set[str] = {effective_sku_id} if effective_sku_id is not None else set()
                unreferenced_in_topic: set[str] = set()

                fields_to_check: list[tuple[str, str]] = [("topic.title", topic.title)]
                for t_idx, tp in enumerate(topic.talking_points):
                    fields_to_check.append((f"topic.talking_points[{t_idx}]", tp))

                if effective_sku_id is not None:
                    # Khóa phạm vi SKU: CHỈ tra cứu claims và chunks của đúng effective_sku_id (cấm union cross-SKU).
                    sl = slice_by_sku[effective_sku_id]
                    sku_allowed_claims = dict(sl.allowed_claims_by_id)
                    sku_active_chunks = set(sl.active_chunk_ids)

                    for eid in topic.fact_refs:
                        if eid not in sku_active_chunks:
                            unresolved_fact_refs.append(eid)
                            topic_uncertain.append(f"UNRESOLVED_FACT_REF_ID:{eid}")

                    for cid in topic.allowed_claim_ids:
                        ctext = sku_allowed_claims.get(cid)
                        if ctext is None:
                            unresolved_claim_ids.append(cid)
                            topic_uncertain.append(f"UNRESOLVED_ALLOWED_CLAIM_ID:{cid}")
                        else:
                            fields_to_check.append((f"topic.allowed_claims[{cid}]", ctext))
                else:
                    # Global topic (effective_sku_id is None): cấm gắn fact_refs hoặc allowed_claim_ids.
                    if topic.fact_refs or topic.allowed_claim_ids:
                        unresolved_fact_refs.extend(topic.fact_refs)
                        unresolved_claim_ids.extend(topic.allowed_claim_ids)
                        topic_uncertain.append("UNSCOPED_TOPIC_SKU_BINDING")

                for loc, text_val in fields_to_check:
                    _check_unscoped_or_entity_bound_text(
                        text_val=text_val,
                        field_location=f"arcs[{arc.arc_id}].topics[{topic.topic_id}].{loc}",
                        bound_sku_id=effective_sku_id,
                        target_violations=topic_violations,
                        target_uncertain=topic_uncertain,
                        checked_skus_acc=checked_skus_set,
                        unreferenced_acc=unreferenced_in_topic,
                        uncertain_prefix="TOPIC",
                    )

                unique_topic_violations = self._deduplicate_violations(topic_violations)
                unique_topic_uncertain = tuple(dict.fromkeys(topic_uncertain))
                unique_unref_topic = tuple(sorted(unreferenced_in_topic))

                if unique_topic_violations:
                    t_status = ProhibitedCheckStatus.BLOCKED
                    t_passed = False
                elif (
                    unique_topic_uncertain
                    or unresolved_claim_ids
                    or unresolved_fact_refs
                    or unique_unref_topic
                ):
                    t_status = ProhibitedCheckStatus.UNCERTAIN
                    t_passed = False
                else:
                    t_status = ProhibitedCheckStatus.PASS
                    t_passed = True

                topic_reports.append(
                    DraftTopicPolicyReport(
                        topic_id=topic.topic_id,
                        arc_id=arc.arc_id,
                        effective_sku_id=effective_sku_id,
                        status=t_status,
                        passed=t_passed,
                        violations=unique_topic_violations,
                        uncertain_reasons=unique_topic_uncertain,
                        unresolved_claim_ids=tuple(unresolved_claim_ids),
                        unresolved_fact_refs=tuple(unresolved_fact_refs),
                        checked_sku_ids=tuple(sorted(checked_skus_set)),
                        unreferenced_mentioned_sku_ids=unique_unref_topic,
                    )
                )
                all_violations.extend(unique_topic_violations)
                all_uncertain.extend(unique_topic_uncertain)

        unique_all_violations = self._deduplicate_violations(all_violations)
        unique_all_uncertain = tuple(dict.fromkeys(all_uncertain))
        any_topic_failed = any(not r.passed for r in topic_reports)

        if unique_all_violations:
            overall_status = ProhibitedCheckStatus.BLOCKED
            overall_passed = False
        elif unique_all_uncertain or any_topic_failed:
            overall_status = ProhibitedCheckStatus.UNCERTAIN
            overall_passed = False
        else:
            overall_status = ProhibitedCheckStatus.PASS
            overall_passed = True

        draft_digest = compute_draft_plan_binding_digest(draft_plan)
        policy_fp = _canonical_json_sha256(
            {
                "rule_version": self.RULE_VERSION,
                "tenant_id": materials.tenant_id,
                "plan_id": draft_plan.plan_id,
                "plan_revision": draft_plan.plan_revision,
                "draft_binding_digest": draft_digest,
                "system_rules": [r.normalized_phrase for r in materials.system_rules],
                "plan_rules": [
                    {
                        "phrase": r.normalized_phrase,
                        "variants": list(r.lexicon_variants),
                        "theme_code": r.theme_code,
                    }
                    for r in materials.plan_rules
                ],
                "sku_rules": [
                    {
                        "sku_id": sl.sku_id,
                        "source_fp": sl.source_fingerprint,
                        "rules": [
                            {"phrase": r.normalized_phrase, "variants": list(r.lexicon_variants)}
                            for r in sl.prohibited_rules
                        ],
                    }
                    for sl in materials.sku_slices
                ],
                "catalog_fingerprint": materials.catalog_fp,
            }
        )
        decision_id = "ptg-draft-" + _canonical_json_sha256(
            {
                "policy_fp": policy_fp,
                "draft_digest": draft_digest,
                "status": overall_status.value,
                "eval_at": _dt_canonical(evaluation_time),
            }
        )[:16]
        checked_skus = tuple(sorted(set(draft_plan.pinned_sku_ids) | plan_checked_skus))
        sku_bindings_snap = tuple(
            (sku_id, slice_by_sku[sku_id].snapshot_versions)
            for sku_id in sorted(slice_by_sku)
        )

        unsealed_result = DraftPolicyValidationResult(
            decision_id=decision_id,
            rule_version=self.RULE_VERSION,
            tenant_id=materials.tenant_id,
            session_id=draft_plan.session_id,
            plan_id=draft_plan.plan_id,
            plan_revision=draft_plan.plan_revision,
            plan_approval_status=draft_plan.approval_status.value,
            draft_binding_digest=draft_digest,
            policy_fingerprint=policy_fp,
            status=overall_status,
            passed=overall_passed,
            violations=unique_all_violations,
            uncertain_reasons=unique_all_uncertain,
            topic_reports=tuple(topic_reports),
            checked_sku_ids=checked_skus,
            sku_snapshot_bindings=sku_bindings_snap,
            evaluated_at=evaluation_time,
        )
        seal = _compute_hmac_seal(_draft_validation_seal_payload(unsealed_result))
        payload = unsealed_result.model_dump()
        payload["integrity_seal"] = seal
        return DraftPolicyValidationResult.model_validate(payload)

    def check_topic(
        self,
        topic: StoryTopic,
        *,
        policy_context: ProhibitedPolicyContext,
        current_context: CurrentPolicyContext,
    ) -> ProhibitedTopicCheckResult:
        """Tầng 1 (Plan/Topic Layer): Kiểm tra `StoryTopic` (title, talking_points, allowed_claims) không mutate."""
        involved_skus = (topic.sku_id,) if topic.sku_id is not None else ()
        self._validate_context_and_freshness(
            policy_context=policy_context,
            current_context=current_context,
            required_sku_ids=involved_skus,
            topic=topic,
            candidate=None,
        )

        slice_by_sku = {sl.sku_id: sl for sl in policy_context.sku_slices}
        all_allowed_claims: dict[str, str] = {}
        if topic.sku_id is not None:
            sl = slice_by_sku[topic.sku_id]
            all_allowed_claims = dict(sl.allowed_claims_by_id)
        else:
            for sl in policy_context.sku_slices:
                all_allowed_claims.update(dict(sl.allowed_claims_by_id))

        unresolved_claim_ids: list[str] = []
        resolved_claim_pairs: list[tuple[str, str]] = []
        for cid in topic.allowed_claim_ids:
            ctext = all_allowed_claims.get(cid)
            if ctext is None:
                unresolved_claim_ids.append(cid)
            else:
                resolved_claim_pairs.append((cid, ctext))

        violations: list[ProhibitedViolation] = []
        uncertain_reasons: list[str] = [
            f"UNRESOLVED_ALLOWED_CLAIM_ID:{cid}" for cid in unresolved_claim_ids
        ]

        fields_to_check: list[tuple[str, str]] = [("topic.title", topic.title)]
        for idx, tp in enumerate(topic.talking_points):
            fields_to_check.append((f"topic.talking_points[{idx}]", tp))
        for cid, ctext in resolved_claim_pairs:
            fields_to_check.append((f"topic.allowed_claims[{cid}]", ctext))

        matchers = build_entity_matchers(
            tenant_id=policy_context.tenant_id,
            target_sku_id=topic.sku_id or (policy_context.sku_slices[0].sku_id if policy_context.sku_slices else "SHOP_WIDE"),
            target_sku_name=(
                slice_by_sku[topic.sku_id].sku_name
                if topic.sku_id and topic.sku_id in slice_by_sku
                else "Shop Catalog"
            ),
            catalog_entities=policy_context.catalog_entities,
        )

        sku_rules_for_topic = (
            slice_by_sku[topic.sku_id].prohibited_rules
            if topic.sku_id is not None and topic.sku_id in slice_by_sku
            else ()
        )
        sku_echo_guards: dict[str, Optional[ProhibitedEchoGuard]] = {}
        for s_id, sl in slice_by_sku.items():
            sku_echo_guards[s_id] = (
                ProhibitedEchoGuard(
                    extra_prohibited_phrases=[
                        v
                        for r in sl.prohibited_rules
                        for v in (r.lexicon_variants or (r.normalized_phrase,))
                    ]
                )
                if sl.prohibited_rules
                else None
            )

        checked_skus_set: set[str] = {topic.sku_id} if topic.sku_id is not None else set()
        unreferenced_in_topic: set[str] = set()
        shop_scope_skus = tuple(sorted(slice_by_sku.keys()))

        for loc, text_val in fields_to_check:
            self._check_system_and_echo_on_text(
                text=text_val,
                field_location=loc,
                system_rules=policy_context.system_rules,
                bound_sku_id=topic.sku_id,
                violations=violations,
            )
            self._check_plan_rules_on_text(
                text=text_val,
                field_location=loc,
                plan_rules=policy_context.plan_rules,
                bound_sku_id=topic.sku_id,
                violations=violations,
            )
            if topic.sku_id is not None:
                self._check_sku_rules_on_text(
                    text=text_val,
                    field_location=loc,
                    sku_id=topic.sku_id,
                    sku_rules=sku_rules_for_topic,
                    sku_echo_guard=sku_echo_guards.get(topic.sku_id),
                    violations=violations,
                )
            else:
                clauses_bound = _segment_clauses_with_entity_binding(
                    text_val,
                    referenced_skus=shop_scope_skus,
                    matchers=matchers,
                    allow_single_sku_default=False,
                )
                for c_idx, (c_text, bound_sku, b_status) in enumerate(clauses_bound):
                    c_loc = f"{loc}.clause[{c_idx}]"
                    if b_status == EntityBindingStatus.EXACT_TARGET and bound_sku is not None and bound_sku in slice_by_sku:
                        checked_skus_set.add(bound_sku)
                        self._check_sku_rules_on_text(
                            text=c_text,
                            field_location=c_loc,
                            sku_id=bound_sku,
                            sku_rules=slice_by_sku[bound_sku].prohibited_rules,
                            sku_echo_guard=sku_echo_guards.get(bound_sku),
                            violations=violations,
                        )
                    elif b_status == EntityBindingStatus.EXACT_OTHER_SKU and bound_sku is not None:
                        unreferenced_in_topic.add(bound_sku)
                        uncertain_reasons.append(f"UNCHECKED_MENTIONED_SKU_IN_TOPIC:{bound_sku}")
                    elif b_status == EntityBindingStatus.AMBIGUOUS_ENTITY:
                        for s_id, sl in slice_by_sku.items():
                            for rule in sl.prohibited_rules:
                                if _match_rule_in_text(c_text, rule) is not None:
                                    uncertain_reasons.append(
                                        f"AMBIGUOUS_SHOP_WIDE_TOPIC_PROHIBITED_RISK:{s_id}:{rule.rule_id}"
                                    )

        unique_violations = self._deduplicate_violations(violations)
        unique_uncertain = tuple(dict.fromkeys(uncertain_reasons))
        unreferenced_topic_tuple = tuple(sorted(unreferenced_in_topic))
        all_topic_skus_checked = len(unreferenced_topic_tuple) == 0

        if unique_violations:
            status = ProhibitedCheckStatus.BLOCKED
            passed = False
            block_reason = TopicBlockReason.POLICY_PROHIBITED
            failure_classification = PolicyFailureClassification.TOPIC_POLICY_PROHIBITED
        elif unique_uncertain or unresolved_claim_ids or not all_topic_skus_checked:
            status = ProhibitedCheckStatus.UNCERTAIN
            passed = False
            block_reason = None
            failure_classification = PolicyFailureClassification.CONTEXT_OR_COVERAGE_UNCERTAIN
        else:
            status = ProhibitedCheckStatus.PASS
            passed = True
            block_reason = None
            failure_classification = PolicyFailureClassification.NONE

        checked_skus = tuple(sorted(checked_skus_set))
        sku_bindings_snap = tuple(
            (sku_id, slice_by_sku[sku_id].snapshot_versions)
            for sku_id in checked_skus
            if sku_id in slice_by_sku
        )
        decision_id = "ptg-topic-" + _canonical_json_sha256(
            {
                "policy_fp": policy_context.policy_fingerprint,
                "topic_id": topic.topic_id,
                "status": status.value,
                "violations": [v.violation_id for v in unique_violations],
                "uncertain": list(unique_uncertain),
                "eval_at": _dt_canonical(current_context.evaluation_time),
            }
        )[:16]

        return ProhibitedTopicCheckResult(
            decision_id=decision_id,
            rule_version=self.RULE_VERSION,
            check_layer="TOPIC_LAYER",
            status=status,
            passed=passed,
            failure_classification=failure_classification,
            recommended_block_reason=block_reason,
            violations=unique_violations,
            uncertain_reasons=unique_uncertain,
            unresolved_claim_ids=tuple(unresolved_claim_ids),
            checked_sku_ids=checked_skus,
            unchecked_referenced_sku_ids=(),
            unreferenced_mentioned_sku_ids=unreferenced_topic_tuple,
            all_referenced_skus_checked=all_topic_skus_checked,
            tenant_id=policy_context.tenant_id,
            session_id=policy_context.session_id,
            session_epoch=current_context.session_epoch,
            plan_id=policy_context.plan_id,
            plan_revision=policy_context.plan_revision,
            policy_fingerprint=policy_context.policy_fingerprint,
            plan_content_fingerprint=policy_context.plan_content_fingerprint,
            sku_snapshot_bindings=sku_bindings_snap,
            topic_id=topic.topic_id,
            candidate_id=None,
            candidate_content_hash=None,
            evaluated_at=current_context.evaluation_time,
        )

    def check_candidate(
        self,
        candidate: SpeechCandidate,
        *,
        policy_context: ProhibitedPolicyContext,
        current_context: CurrentPolicyContext,
        topic: Optional[StoryTopic] = None,
    ) -> ProhibitedTopicCheckResult:
        """Tầng 2 (Candidate Layer): Kiểm tra mọi draft, rewrite và fallback không có đường bypass."""
        referenced_skus = tuple(candidate.sku_refs)
        self._validate_context_and_freshness(
            policy_context=policy_context,
            current_context=current_context,
            required_sku_ids=referenced_skus,
            topic=topic,
            candidate=candidate,
        )

        slice_by_sku = {sl.sku_id: sl for sl in policy_context.sku_slices}
        target_sku = referenced_skus[0] if referenced_skus else (
            policy_context.sku_slices[0].sku_id if policy_context.sku_slices else "SHOP_WIDE"
        )
        target_name = slice_by_sku[target_sku].sku_name if target_sku in slice_by_sku else "Shop Catalog"
        matchers = build_entity_matchers(
            tenant_id=policy_context.tenant_id,
            target_sku_id=target_sku,
            target_sku_name=target_name,
            catalog_entities=policy_context.catalog_entities,
        )

        violations: list[ProhibitedViolation] = []
        uncertain_reasons: list[str] = []

        # 1. System Default & ProhibitedEchoGuard trên toàn ứng viên (không relax, bảo toàn echo attribution).
        self._check_system_and_echo_on_text(
            text=candidate.text,
            field_location="candidate.text",
            system_rules=policy_context.system_rules,
            bound_sku_id=referenced_skus[0] if len(referenced_skus) == 1 else None,
            violations=violations,
        )

        # 2. Plan-level prohibited topics trên toàn ứng viên thuộc plan.
        self._check_plan_rules_on_text(
            text=candidate.text,
            field_location="candidate.text",
            plan_rules=policy_context.plan_rules,
            bound_sku_id=referenced_skus[0] if len(referenced_skus) == 1 else None,
            violations=violations,
        )

        # 3. Phát hiện nhắc tên SKU khác chưa nằm trong candidate.sku_refs (`A-REV-02`).
        full_mentioned_skus = _match_skus_in_text(candidate.text, matchers)
        unreferenced_mentioned = tuple(
            sorted(s for s in full_mentioned_skus if s not in referenced_skus)
        )
        for unref_sku in unreferenced_mentioned:
            uncertain_reasons.append(f"UNREFERENCED_CROSS_SKU_MENTION:{unref_sku}")

        # 4. Entity-aware SKU-specific checks theo từng mệnh đề (`A-REV-02`).
        allow_single_default = candidate.scope_mode == TargetScopeMode.SINGLE_SKU
        clause_bindings = _segment_clauses_with_entity_binding(
            candidate.text,
            referenced_skus=referenced_skus,
            matchers=matchers,
            allow_single_sku_default=allow_single_default,
        )
        all_checked_skus = tuple(dict.fromkeys((*referenced_skus, *(s for s in full_mentioned_skus if s in slice_by_sku))))
        echo_guard_by_sku: dict[str, Optional[ProhibitedEchoGuard]] = {}
        for sku_id in all_checked_skus:
            sl = slice_by_sku[sku_id]
            echo_guard_by_sku[sku_id] = (
                ProhibitedEchoGuard(
                    extra_prohibited_phrases=[
                        v
                        for r in sl.prohibited_rules
                        for v in (r.lexicon_variants or (r.normalized_phrase,))
                    ]
                )
                if sl.prohibited_rules
                else None
            )

        ambiguous_probe_skus = (
            all_checked_skus
            if all_checked_skus
            else tuple(sorted(slice_by_sku.keys()))
        )

        for idx, (clause_text, bound_sku, binding_status) in enumerate(clause_bindings):
            loc = f"candidate.text.clause[{idx}]"
            if binding_status == EntityBindingStatus.EXACT_TARGET and bound_sku is not None:
                sl = slice_by_sku[bound_sku]
                self._check_sku_rules_on_text(
                    text=clause_text,
                    field_location=loc,
                    sku_id=bound_sku,
                    sku_rules=sl.prohibited_rules,
                    sku_echo_guard=echo_guard_by_sku[bound_sku],
                    violations=violations,
                )
            elif binding_status == EntityBindingStatus.EXACT_OTHER_SKU and bound_sku is not None:
                # Nếu SKU khác được nhắc đến thuộc catalog nhưng ngoài candidate.sku_refs -> kiểm tra vi phạm lẫn fail-closed (`CE-02`, `A-REV-07`).
                uncertain_reasons.append(f"CROSS_SKU_CLAUSE_BINDING:{bound_sku}")
                if bound_sku in slice_by_sku:
                    sl_other = slice_by_sku[bound_sku]
                    self._check_sku_rules_on_text(
                        text=clause_text,
                        field_location=loc,
                        sku_id=bound_sku,
                        sku_rules=sl_other.prohibited_rules,
                        sku_echo_guard=echo_guard_by_sku.get(bound_sku),
                        violations=violations,
                    )
            elif binding_status == EntityBindingStatus.AMBIGUOUS_ENTITY:
                # Kiểm tra xem mệnh đề mơ hồ có khớp quy tắc cấm của bất kỳ SKU liên quan nào không -> fail-closed UNCERTAIN.
                for sku_id in ambiguous_probe_skus:
                    sl = slice_by_sku[sku_id]
                    for rule in sl.prohibited_rules:
                        if _match_rule_in_text(clause_text, rule) is not None:
                            uncertain_reasons.append(
                                f"AMBIGUOUS_ENTITY_PROHIBITED_RISK:{sku_id}:{rule.rule_id}"
                            )
                    eg = echo_guard_by_sku.get(sku_id)
                    if eg is not None and not eg.check(clause_text).passed:
                        matched_sku_phrases = {
                            v
                            for r in sl.prohibited_rules
                            for v in (r.lexicon_variants or (r.normalized_phrase,))
                        }
                        norm_c = _normalize_match_text(clause_text)
                        alnum_c = f" {_normalize_alnum_tokens(clause_text)} "
                        for ph in eg.check(clause_text).matched_phrases:
                            ph_norm = _normalize_match_text(ph)
                            if ph_norm in matched_sku_phrases and (
                                _contains_whole_phrase(norm_c, ph_norm)
                                or (
                                    _normalize_alnum_tokens(ph_norm)
                                    and f" {_normalize_alnum_tokens(ph_norm)} " in alnum_c
                                )
                            ):
                                uncertain_reasons.append(f"AMBIGUOUS_ENTITY_ECHO_RISK:{sku_id}")

        unique_violations = self._deduplicate_violations(violations)
        unique_uncertain = tuple(dict.fromkeys(uncertain_reasons))
        all_checked = len(unreferenced_mentioned) == 0 and all(
            s in slice_by_sku for s in referenced_skus
        )

        if unique_violations:
            status = ProhibitedCheckStatus.BLOCKED
            passed = False
            # Candidate-layer violation chỉ đánh dấu candidate BLOCKED; không tự quy kết block Topic (`FINAL-02`).
            block_reason: Optional[TopicBlockReason] = None
            failure_classification = PolicyFailureClassification.CANDIDATE_PROHIBITED_CONTENT
        elif unique_uncertain or not all_checked:
            status = ProhibitedCheckStatus.UNCERTAIN
            passed = False
            block_reason = None
            failure_classification = PolicyFailureClassification.CONTEXT_OR_COVERAGE_UNCERTAIN
        else:
            status = ProhibitedCheckStatus.PASS
            passed = True
            block_reason = None
            failure_classification = PolicyFailureClassification.NONE

        cand_hash = compute_candidate_content_hash(candidate)
        sku_bindings_snap = tuple(
            (sku_id, slice_by_sku[sku_id].snapshot_versions)
            for sku_id in sorted(referenced_skus)
            if sku_id in slice_by_sku
        )
        decision_id = "ptg-cand-" + _canonical_json_sha256(
            {
                "policy_fp": policy_context.policy_fingerprint,
                "topic_id": topic.topic_id if topic is not None else None,
                "candidate_id": candidate.candidate_id,
                "candidate_hash": cand_hash,
                "status": status.value,
                "violations": [v.violation_id for v in unique_violations],
                "uncertain": list(unique_uncertain),
                "eval_at": _dt_canonical(current_context.evaluation_time),
            }
        )[:16]

        return ProhibitedTopicCheckResult(
            decision_id=decision_id,
            rule_version=self.RULE_VERSION,
            check_layer="CANDIDATE_LAYER",
            status=status,
            passed=passed,
            failure_classification=failure_classification,
            recommended_block_reason=block_reason,
            violations=unique_violations,
            uncertain_reasons=unique_uncertain,
            unresolved_claim_ids=(),
            checked_sku_ids=tuple(sorted(referenced_skus)),
            unchecked_referenced_sku_ids=(),
            unreferenced_mentioned_sku_ids=unreferenced_mentioned,
            all_referenced_skus_checked=all_checked,
            tenant_id=policy_context.tenant_id,
            session_id=policy_context.session_id,
            session_epoch=current_context.session_epoch,
            plan_id=policy_context.plan_id,
            plan_revision=policy_context.plan_revision,
            policy_fingerprint=policy_context.policy_fingerprint,
            plan_content_fingerprint=policy_context.plan_content_fingerprint,
            sku_snapshot_bindings=sku_bindings_snap,
            topic_id=topic.topic_id if topic is not None else None,
            candidate_id=candidate.candidate_id,
            candidate_content_hash=cand_hash,
            evaluated_at=current_context.evaluation_time,
        )

    @staticmethod
    def _assert_immutable_policy_context(policy_context: ProhibitedPolicyContext) -> None:
        """Ngăn bypass qua `model_construct` truyền list thay tuple (`F-C16.2`, `C-REV-01`)."""
        top_tuples = (
            policy_context.system_rules,
            policy_context.plan_rules,
            policy_context.sku_slices,
            policy_context.topic_fingerprints,
            policy_context.topic_sku_map,
            policy_context.catalog_entities,
        )
        if not all(isinstance(field_val, tuple) for field_val in top_tuples):
            raise UnverifiableEvidenceContextError(
                "ProhibitedPolicyContext chứa container có thể thay đổi (yêu cầu tuple bất biến).",
                code="UNVERIFIED_MUTABLE_POLICY_CONTAINER",
            )
        for rule in (*policy_context.system_rules, *policy_context.plan_rules):
            if not isinstance(rule, ProhibitedPolicyRule) or not isinstance(rule.lexicon_variants, tuple):
                raise UnverifiableEvidenceContextError(
                    "ProhibitedPolicyRule chứa cấu trúc không hợp lệ hoặc có thể thay đổi.",
                    code="UNVERIFIED_MUTABLE_POLICY_CONTAINER",
                )
        for pair in (*policy_context.topic_fingerprints, *policy_context.topic_sku_map):
            if not isinstance(pair, tuple) or len(pair) != 2:
                raise UnverifiableEvidenceContextError(
                    "ProhibitedPolicyContext chứa cặp ánh xạ topic không bất biến.",
                    code="UNVERIFIED_MUTABLE_POLICY_CONTAINER",
                )
        for sl in policy_context.sku_slices:
            if (
                not isinstance(sl, SkuPolicySlice)
                or not isinstance(sl.prohibited_rules, tuple)
                or not isinstance(sl.allowed_claims_by_id, tuple)
                or not isinstance(sl.active_chunk_ids, tuple)
                or any(not isinstance(pair, tuple) or len(pair) != 2 for pair in sl.allowed_claims_by_id)
            ):
                raise UnverifiableEvidenceContextError(
                    "SkuPolicySlice chứa container có thể thay đổi.",
                    code="UNVERIFIED_MUTABLE_POLICY_CONTAINER",
                )
            for rule in sl.prohibited_rules:
                if not isinstance(rule, ProhibitedPolicyRule) or not isinstance(rule.lexicon_variants, tuple):
                    raise UnverifiableEvidenceContextError(
                        "ProhibitedPolicyRule trong SkuPolicySlice chứa cấu trúc không hợp lệ hoặc có thể thay đổi.",
                        code="UNVERIFIED_MUTABLE_POLICY_CONTAINER",
                    )

    def _validate_context_and_freshness(
        self,
        *,
        policy_context: ProhibitedPolicyContext,
        current_context: CurrentPolicyContext,
        required_sku_ids: tuple[str, ...],
        topic: Optional[StoryTopic],
        candidate: Optional[SpeechCandidate],
    ) -> None:
        if not isinstance(policy_context, ProhibitedPolicyContext):
            raise UnverifiableEvidenceContextError(
                "policy_context phải là thực thể ProhibitedPolicyContext hợp lệ.",
                code="INVALID_POLICY_CONTEXT_TYPE",
            )
        self._assert_immutable_policy_context(policy_context)
        expected_seal = _compute_hmac_seal(_policy_context_seal_payload(policy_context))
        if not hmac.compare_digest(expected_seal, policy_context.integrity_seal):
            raise UnverifiableEvidenceContextError(
                "ProhibitedPolicyContext không qua được xác thực chữ ký nội bộ (dựng trực tiếp hoặc bị chỉnh sửa).",
                code="TAMPERED_OR_UNVERIFIED_POLICY_CONTEXT",
            )
        if not isinstance(current_context, CurrentPolicyContext):
            raise UnverifiableEvidenceContextError(
                "Bắt buộc phải cung cấp CurrentPolicyContext hợp lệ.",
                code="MISSING_CURRENT_POLICY_CONTEXT",
            )

        if policy_context.rule_version != self.RULE_VERSION:
            raise StalePreparedEvidenceError(
                f"Rule version drift: prepared='{policy_context.rule_version}', guard='{self.RULE_VERSION}'.",
                code="POLICY_RULE_VERSION_MISMATCH",
            )

        ctx_sys_phrases = {r.normalized_phrase for r in policy_context.system_rules}
        if ctx_sys_phrases != set(self._system_phrases):
            raise StalePreparedEvidenceError(
                "Tập system_rules trong ProhibitedPolicyContext không khớp cấu hình hiện hành của guard.",
                code="SYSTEM_POLICY_RULES_MISMATCH",
            )

        if (
            policy_context.tenant_id != current_context.tenant_id
            or policy_context.session_id != current_context.session_id
            or policy_context.plan_id != current_context.plan_id
        ):
            raise EvidenceScopeMismatchError(
                "Lệch phạm vi tenant_id/session_id/plan_id giữa ProhibitedPolicyContext và CurrentPolicyContext.",
                code="POLICY_SCOPE_MISMATCH",
            )
        if policy_context.plan_revision != current_context.plan_revision:
            raise EvidenceScopeMismatchError(
                f"plan_revision lệch giữa prepared ({policy_context.plan_revision}) và current ({current_context.plan_revision}).",
                code="PLAN_REVISION_MISMATCH",
            )
        if policy_context.session_epoch != current_context.session_epoch:
            raise EvidenceScopeMismatchError(
                "session_epoch lệch hoặc bất đối xứng giữa prepared và current context.",
                code="SESSION_EPOCH_MISMATCH",
            )
        if not isinstance(current_context.sku_contexts, tuple):
            raise UnverifiableEvidenceContextError(
                "CurrentPolicyContext.sku_contexts phải là tuple bất biến.",
                code="UNVERIFIED_MUTABLE_CURRENT_POLICY_CONTAINER",
            )
        seen_current_skus: set[str] = set()
        for sc in current_context.sku_contexts:
            if not isinstance(sc, CurrentEvidenceContext):
                raise UnverifiableEvidenceContextError(
                    "CurrentPolicyContext chứa phần tử không phải CurrentEvidenceContext.",
                    code="INVALID_CURRENT_SKU_CONTEXT_ITEM",
                )
            if sc.tenant_id != current_context.tenant_id:
                raise EvidenceScopeMismatchError(
                    f"CurrentEvidenceContext của '{sc.sku_id}' lệch tenant_id với CurrentPolicyContext.",
                    code="SKU_CONTEXT_TENANT_MISMATCH",
                )
            if sc.sku_id in seen_current_skus:
                raise EvidenceScopeMismatchError(
                    f"CurrentPolicyContext chứa sku_id trùng lặp: '{sc.sku_id}'.",
                    code="DUPLICATE_CURRENT_SKU_CONTEXT",
                )
            seen_current_skus.add(sc.sku_id)
            if sc.plan_revision != current_context.plan_revision:
                raise EvidenceScopeMismatchError(
                    f"CurrentEvidenceContext của '{sc.sku_id}' lệch plan_revision với CurrentPolicyContext.",
                    code="SKU_CONTEXT_PLAN_REVISION_MISMATCH",
                )
            if sc.session_epoch != current_context.session_epoch:
                raise EvidenceScopeMismatchError(
                    f"CurrentEvidenceContext của '{sc.sku_id}' lệch session_epoch với CurrentPolicyContext.",
                    code="SKU_CONTEXT_SESSION_EPOCH_MISMATCH",
                )
            if sc.evaluation_time != current_context.evaluation_time:
                raise StalePreparedEvidenceError(
                    f"CurrentEvidenceContext của '{sc.sku_id}' lệch evaluation_time với CurrentPolicyContext.",
                    code="SKU_CONTEXT_EVALUATION_TIME_DRIFT",
                )

        if current_context.plan_approval_status != StoryPlanApprovalStatus.APPROVED:
            raise StalePreparedEvidenceError(
                f"StoryPlan hiện hành không còn APPROVED ({current_context.plan_approval_status.value}).",
                code="PLAN_APPROVAL_REVOKED_OR_STALE",
            )
        if policy_context.plan_content_fingerprint != current_context.current_plan_content_fingerprint:
            raise StalePreparedEvidenceError(
                "Nội dung StoryPlan đã thay đổi so với ProhibitedPolicyContext.",
                code="PLAN_CONTENT_FINGERPRINT_DRIFT",
            )
        if policy_context.policy_fingerprint != current_context.current_policy_fingerprint:
            raise StalePreparedEvidenceError(
                "Chính sách cấm đã thay đổi so với ProhibitedPolicyContext.",
                code="POLICY_FINGERPRINT_DRIFT",
            )

        eval_ts = current_context.evaluation_time
        if eval_ts < policy_context.prepared_at:
            raise StalePreparedEvidenceError(
                "evaluation_time đứng trước prepared_at của ProhibitedPolicyContext.",
                code="EVALUATION_BEFORE_PREPARATION",
            )
        if (
            policy_context.validity_intersection_start is not None
            and eval_ts < policy_context.validity_intersection_start
        ):
            raise StalePreparedEvidenceError(
                "evaluation_time đứng trước giao điểm hiệu lực bắt đầu của bằng chứng.",
                code="BEFORE_VALIDITY_INTERSECTION_START",
            )
        if (
            policy_context.validity_intersection_end is not None
            and eval_ts > policy_context.validity_intersection_end
        ):
            raise StalePreparedEvidenceError(
                "ProhibitedPolicyContext đã hết hạn hiệu lực tại evaluation_time.",
                code="AFTER_VALIDITY_INTERSECTION_END",
            )
        if (
            policy_context.next_future_activation_at is not None
            and eval_ts >= policy_context.next_future_activation_at
        ):
            raise StalePreparedEvidenceError(
                "Có nguồn quy tắc/bằng chứng mới đạt mốc valid_from tại evaluation_time.",
                code="FUTURE_POLICY_EVIDENCE_ACTIVATED",
            )

        slice_by_sku = {sl.sku_id: sl for sl in policy_context.sku_slices}
        current_by_sku = {sc.sku_id: sc for sc in current_context.sku_contexts}

        for sku_id in required_sku_ids:
            sl = slice_by_sku.get(sku_id)
            cur = current_by_sku.get(sku_id)
            if sl is None or cur is None:
                raise EvidenceScopeMismatchError(
                    f"Thiếu ngữ cảnh chính sách đầy đủ cho SKU tham chiếu '{sku_id}'.",
                    code="INCOMPLETE_SKU_POLICY_CONTEXT",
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

        if topic is not None:
            topic_fps = dict(policy_context.topic_fingerprints)
            expected_topic_fp = topic_fps.get(topic.topic_id)
            if expected_topic_fp is None:
                raise EvidenceScopeMismatchError(
                    f"StoryTopic '{topic.topic_id}' không thuộc StoryPlan đã duyệt '{policy_context.plan_id}'.",
                    code="TOPIC_NOT_IN_APPROVED_PLAN",
                )
            if compute_topic_content_fingerprint(topic) != expected_topic_fp:
                raise EvidenceScopeMismatchError(
                    f"Nội dung StoryTopic '{topic.topic_id}' không khớp bản đã duyệt.",
                    code="TOPIC_CONTENT_MISMATCH",
                )

        if candidate is not None:
            if candidate.tenant_id != policy_context.tenant_id or candidate.session_id != policy_context.session_id:
                raise EvidenceScopeMismatchError(
                    "SpeechCandidate lệch tenant_id hoặc session_id với chính sách phiên.",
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
            if topic is not None and topic.sku_id is not None and topic.sku_id not in candidate.sku_refs:
                raise EvidenceScopeMismatchError(
                    f"StoryTopic '{topic.topic_id}' gắn với SKU '{topic.sku_id}' nhưng không nằm trong candidate.sku_refs={candidate.sku_refs}.",
                    code="TOPIC_SKU_MISMATCH_WITH_CANDIDATE",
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

    def _check_system_and_echo_on_text(
        self,
        *,
        text: str,
        field_location: str,
        system_rules: tuple[ProhibitedPolicyRule, ...],
        bound_sku_id: Optional[str],
        violations: list[ProhibitedViolation],
    ) -> None:
        rule_by_phrase = {r.normalized_phrase: r for r in system_rules}
        echo_res = self._system_echo_guard.check(text)
        matched_via_echo: set[str] = set()

        if not echo_res.passed:
            for phrase in echo_res.matched_phrases:
                matched_via_echo.add(phrase)
                rule = rule_by_phrase.get(phrase)
                rule_id = rule.rule_id if rule is not None else "prule-sys-echo"
                is_neg_echo = _has_negation_context(text, phrase)
                v_kind = (
                    ProhibitedViolationKind.ECHO_POLICY_VIOLATION
                    if is_neg_echo
                    else ProhibitedViolationKind.SYSTEM_POLICY_VIOLATION
                )
                explanation = (
                    f"Chặn bởi chính sách chống lặp cụm từ y tế (ProhibitedEchoGuard) ở hệ thống: '{phrase}'."
                    if is_neg_echo
                    else f"Vi phạm danh sách cụm từ cấm mặc định của hệ thống: '{phrase}'."
                )
                violations.append(
                    self._make_violation(
                        kind=v_kind,
                        scope=PolicyRuleScope.SYSTEM_DEFAULT,
                        rule_id=rule_id,
                        matched_phrase=phrase,
                        source_sku_id=None,
                        bound_sku_id=bound_sku_id,
                        field_location=field_location,
                        echo_detected=is_neg_echo,
                        explanation=explanation,
                    )
                )

        # Kiểm tra thêm biến thể bỏ dấu/ranh giới từ của system_rules mà không relax echo guard.
        for rule in system_rules:
            if rule.normalized_phrase in matched_via_echo:
                continue
            matched = _match_rule_in_text(text, rule)
            if matched is not None:
                is_neg_echo = _has_negation_context(text, matched)
                violations.append(
                    self._make_violation(
                        kind=(
                            ProhibitedViolationKind.ECHO_POLICY_VIOLATION
                            if is_neg_echo
                            else ProhibitedViolationKind.SYSTEM_POLICY_VIOLATION
                        ),
                        scope=PolicyRuleScope.SYSTEM_DEFAULT,
                        rule_id=rule.rule_id,
                        matched_phrase=matched,
                        source_sku_id=None,
                        bound_sku_id=bound_sku_id,
                        field_location=field_location,
                        echo_detected=is_neg_echo,
                        explanation=f"Phát hiện cụm từ cấm hệ thống (kể cả biến thể chuẩn hóa): '{matched}'.",
                    )
                )

    @staticmethod
    def _check_plan_rules_on_text(
        *,
        text: str,
        field_location: str,
        plan_rules: tuple[ProhibitedPolicyRule, ...],
        bound_sku_id: Optional[str],
        violations: list[ProhibitedViolation],
    ) -> None:
        for rule in plan_rules:
            matched = _match_rule_in_text(text, rule)
            if matched is not None:
                v_kind = (
                    ProhibitedViolationKind.PROHIBITED_LEXICON_MATCH
                    if rule.theme_code is not None
                    else ProhibitedViolationKind.PLAN_TOPIC_POLICY_VIOLATION
                )
                violations.append(
                    ProhibitedTopicGuard._make_violation(
                        kind=v_kind,
                        scope=PolicyRuleScope.PLAN_PROHIBITED,
                        rule_id=rule.rule_id,
                        matched_phrase=matched,
                        source_sku_id=None,
                        bound_sku_id=bound_sku_id,
                        field_location=field_location,
                        echo_detected=False,
                        explanation=f"Vi phạm chủ đề cấm của StoryPlan ('{rule.raw_phrase}') qua cụm '{matched}'.",
                    )
                )

    @staticmethod
    def _check_sku_rules_on_text(
        *,
        text: str,
        field_location: str,
        sku_id: str,
        sku_rules: tuple[ProhibitedPolicyRule, ...],
        sku_echo_guard: Optional[ProhibitedEchoGuard],
        violations: list[ProhibitedViolation],
    ) -> None:
        matched_by_rule: set[str] = set()
        for rule in sku_rules:
            matched = _match_rule_in_text(text, rule)
            if matched is not None:
                matched_by_rule.add(matched)
                is_echo = _has_negation_context(text, matched)
                violations.append(
                    ProhibitedTopicGuard._make_violation(
                        kind=(
                            ProhibitedViolationKind.ECHO_POLICY_VIOLATION
                            if is_echo
                            else ProhibitedViolationKind.SKU_PROHIBITED_CLAIM_VIOLATION
                        ),
                        scope=PolicyRuleScope.SKU_PROHIBITED,
                        rule_id=rule.rule_id,
                        matched_phrase=matched,
                        source_sku_id=sku_id,
                        bound_sku_id=sku_id,
                        field_location=field_location,
                        echo_detected=is_echo,
                        explanation=f"Vi phạm quy định cấm riêng của SKU '{sku_id}': '{matched}'.",
                    )
                )

        if sku_echo_guard is not None and sku_rules:
            echo_res = sku_echo_guard.check(text)
            if not echo_res.passed:
                norm_text = _normalize_match_text(text)
                alnum_text = f" {_normalize_alnum_tokens(text)} "
                owned_phrases_map: dict[str, ProhibitedPolicyRule] = {}
                for r in sku_rules:
                    for v in (r.lexicon_variants or (r.normalized_phrase,)):
                        vn = _normalize_match_text(v)
                        if vn and vn not in owned_phrases_map:
                            owned_phrases_map[vn] = r
                for phrase in echo_res.matched_phrases:
                    phrase_norm = _normalize_match_text(phrase)
                    if phrase_norm in matched_by_rule or phrase_norm not in owned_phrases_map:
                        continue
                    phrase_alnum = _normalize_alnum_tokens(phrase_norm)
                    if not (
                        _contains_whole_phrase(norm_text, phrase_norm)
                        or (phrase_alnum and f" {phrase_alnum} " in alnum_text)
                    ):
                        continue
                    matching_rule = owned_phrases_map[phrase_norm]
                    is_echo = _has_negation_context(text, phrase_norm)
                    violations.append(
                        ProhibitedTopicGuard._make_violation(
                            kind=(
                                ProhibitedViolationKind.ECHO_POLICY_VIOLATION
                                if is_echo
                                else ProhibitedViolationKind.SKU_PROHIBITED_CLAIM_VIOLATION
                            ),
                            scope=PolicyRuleScope.SKU_PROHIBITED,
                            rule_id=matching_rule.rule_id,
                            matched_phrase=phrase_norm,
                            source_sku_id=sku_id,
                            bound_sku_id=sku_id,
                            field_location=field_location,
                            echo_detected=is_echo,
                            explanation=f"Chặn cụm từ cấm riêng của SKU '{sku_id}': '{phrase_norm}'.",
                        )
                    )

    @staticmethod
    def _make_violation(
        *,
        kind: ProhibitedViolationKind,
        scope: PolicyRuleScope,
        rule_id: str,
        matched_phrase: str,
        source_sku_id: Optional[str],
        bound_sku_id: Optional[str],
        field_location: str,
        echo_detected: bool,
        explanation: str,
    ) -> ProhibitedViolation:
        vid = "ptv-" + _canonical_json_sha256(
            {
                "kind": kind.value,
                "scope": scope.value,
                "rule_id": rule_id,
                "matched_phrase": matched_phrase,
                "source_sku_id": source_sku_id,
                "bound_sku_id": bound_sku_id,
                "field_location": field_location,
                "echo_detected": echo_detected,
            }
        )[:16]
        return ProhibitedViolation(
            violation_id=vid,
            kind=kind,
            scope=scope,
            rule_id=rule_id,
            matched_phrase=matched_phrase,
            source_sku_id=source_sku_id,
            bound_sku_id=bound_sku_id,
            field_location=field_location,
            echo_detected=echo_detected,
            explanation=explanation,
        )

    @staticmethod
    def _deduplicate_violations(violations: list[ProhibitedViolation]) -> tuple[ProhibitedViolation, ...]:
        seen: set[str] = set()
        unique: list[ProhibitedViolation] = []
        for v in violations:
            if v.violation_id not in seen:
                seen.add(v.violation_id)
                unique.append(v)
        unique.sort(key=lambda v: (v.scope.value, v.kind.value, v.field_location, v.violation_id))
        return tuple(unique)


__all__ = [
    "CurrentPolicyContext",
    "DraftPolicyValidationResult",
    "DraftTopicPolicyReport",
    "PolicyFailureClassification",
    "PolicyRuleScope",
    "PolicySourceStatus",
    "ProhibitedCheckStatus",
    "ProhibitedPolicyContext",
    "ProhibitedPolicyRule",
    "ProhibitedTopicCheckResult",
    "ProhibitedTopicGuard",
    "ProhibitedViolation",
    "ProhibitedViolationKind",
    "SYSTEM_DEFAULT_PROHIBITED_PHRASES",
    "SkuPolicySlice",
    "compute_candidate_content_hash",
    "compute_draft_plan_binding_digest",
    "compute_story_plan_fingerprint",
    "compute_topic_content_fingerprint",
    "verify_draft_policy_validation_seal",
]
