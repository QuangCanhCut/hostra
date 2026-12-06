"""Dịch vụ làm mới an toàn cho câu dự phòng đã phê duyệt (`FallbackRefreshService`, `CR-T06-02`).

1. File này giải quyết vấn đề gì?
   Khi phiên livestream gặp `STALE_KNOWLEDGE_VERSION`, `STALE_OCOP_VERSION` hoặc
   `STALE_RIGHTS_VERSION` thuần túy mà nội dung câu dự phòng (`PREAPPROVED_FALLBACK`) không
   thay đổi về mặt sự thật vật chất (ví dụ một chunk không liên quan vừa cập nhật), hệ thống
   không nên hủy bỏ câu dự phòng một cách cứng nhắc, nhưng cũng tuyệt đối không được nâng
   phiên bản mù quáng khi chưa chứng minh toàn bộ sự thật, trích dẫn, T03, T04 và P05 đều sạch.
2. Trách nhiệm chính của module là gì?
   - Định nghĩa `FallbackMaterialBaseline` và `BoundFallbackCandidate` chốt chặt toàn bộ thông số
     vật chất (`price`, `weight`, `expiry`, `ocop`, `food_safety`, `rights`, `storage`,
     `safety_slots`, `cited_chunks`, `cited_claims`), hash ứng viên và dấu vết `StoryPlan` `APPROVED`.
   - Cung cấp `capture_baseline()` và `reconstruct_baseline_from_historical_snapshot()`.
   - Triển khai `FallbackRefreshService.select_or_refresh_fallback()` thực thi đầy đủ quy trình
     8 bước `OD-E04-02` kèm kiểm định trực tiếp T03 + T04 + hygiene + attribution + P05 gate.
3. Module này liên kết với các thành phần nào?
   Nhập `KnowledgeVerifierPort`, `CoherentRuntimeEvidenceSnapshot`, `TrustedRuntimeEvidencePort`
   (`p06.adapters`), `compute_full_e04_story_plan_sha256` (`p06.agent.e04.recovery_state`),
   `EvidenceConflictDetector`, `ProhibitedTopicGuard`, `QualifierPreservationGuard`,
   `check_spoken_text_hygiene`, `validate_draft_evidence_attribution` (`p06.guardrails`),
   và các hợp đồng `p06.schemas`.
4. Input và output chính là gì?
   Input: Danh sách `BoundFallbackCandidate`, `fresh_snapshot: CoherentRuntimeEvidenceSnapshot`,
   `story_plan: StoryPlan`, `verifier: KnowledgeVerifierPort`, `evaluation_time: datetime`;
   Output: `FallbackSelectionOutcome` (`VERIFIED_DIRECT` | `REFRESHED_AND_VERIFIED` | `REJECTED`)
   kèm `FallbackRefreshAudit` và bất biến `is_playback_completed=False`.
5. Có những constraints hoặc invariants quan trọng nào?
   - Tuyệt đối không refresh nếu phát hiện bất kỳ lỗi nào ngoài tập `STALE_*_VERSION`.
   - Giữ nguyên từng byte `candidate.text` khi làm mới binding (`T06-REQ-06`).
   - Thay đổi trên chunk không trích dẫn và không mang safety slot được phép đi qua; mọi thay đổi
     về giá/quy cách/HSD/OCOP/ATTP/quyền/bảo quản/safety/citation đều bị chặn (`MATERIAL_FACT_DELTA_*`).
   - `topic_independent_turn_authorized=True` chỉ được phép với `PREAPPROVED_FALLBACK`,
     `covered_topic_ids == []` và `is_authoritative is False` (`GA-T06-05`).
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import re
import secrets
from collections.abc import Collection, Sequence
from datetime import datetime, timezone
from typing import Any, Final, Literal, Optional

from pydantic import BaseModel, ConfigDict, StrictBool, model_validator

from p06.adapters.interfaces import CandidateVerificationResult, KnowledgeVerifierPort
from p06.adapters.trusted_evidence_bridge import (
    CoherentRuntimeEvidenceSnapshot,
    IncoherentEvidenceSnapshotError,
    TrustedRuntimeEvidencePort,
    compute_full_e04_story_plan_sha256,
    verify_coherent_snapshot_trust,
)
from p06.guardrails.evidence_attribution import validate_draft_evidence_attribution
from p06.guardrails.evidence_conflict_detector import (
    ApprovalMetadataKind,
    ClaimRecord,
    ConflictDetectionScope,
    CurrentEvidenceContext,
    EvidenceConflictDetector,
    EvidenceConflictInput,
    EvidenceRecord,
    ValidityBoundKind,
)
from p06.guardrails.evidence_normalization import (
    SafetyPayload,
    SafetySlotKind,
    build_entity_matchers,
    extract_assertions_from_text,
    normalize_unicode_clean,
)
from p06.guardrails.prohibited_topic_guard import (
    CurrentPolicyContext,
    ProhibitedCheckStatus,
    ProhibitedTopicGuard,
    compute_candidate_content_hash,
)
from p06.guardrails.qualifier_preservation_guard import (
    CurrentQualifierContext,
    QualifierCheckStatus,
    QualifierPreservationGuard,
)
from p06.guardrails.spoken_text_hygiene import check_spoken_text_hygiene
from p06.schemas.candidate import (
    CandidateOrigin,
    CandidateVerificationStatus,
    SkuVersionBinding,
    SpeechCandidate,
    TargetScopeMode,
)
from p06.schemas.primitives import (
    CONTRACT_VERSION,
    ContractVersion,
    NonBlankStr,
    OptionalNonBlankStr,
    Sha256HexStr,
    StrictAwareDatetime,
    StrictFalse,
    StrictPositiveInt,
    StrictPositivePriceVnd,
)
from p06.schemas.resilience import (
    ConflictStatus,
    EvidenceConflictGroup,
    SnapshotVersions,
)
from p06.schemas.story import (
    StoryChunkRole,
    StoryPlan,
    StoryPlanApprovalStatus,
    StoryTopic,
)

# Khóa niêm phong HMAC nội bộ tiến trình cho `FallbackMaterialBaseline`.
_BASELINE_SEAL_SECRET: Final[bytes] = secrets.token_bytes(32)

# Tập lý do từ chối duy nhất được phép kích hoạt làm mới binding (`OD-E04-02`).
_PURE_STALE_VERSION_REASONS: Final[frozenset[str]] = frozenset(
    {
        "STALE_KNOWLEDGE_VERSION",
        "STALE_OCOP_VERSION",
        "STALE_RIGHTS_VERSION",
    }
)

_WS_RE: Final[re.Pattern[str]] = re.compile(r"\s+")


def _normalize_fallback_text_key(text: str) -> str:
    """Chuẩn hóa câu dự phòng để so khớp chống lặp giữa các lượt."""
    collapsed = _WS_RE.sub(" ", text.strip().lower())
    return collapsed.rstrip(".!?,;: ")


def _canonical_json_sha256(obj: Any) -> str:
    """Tính mã băm SHA-256 tất định từ đối tượng JSON chuẩn hóa."""
    encoded = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _text_bytes_sha256(text: str) -> str:
    """Tính SHA-256 chính xác theo byte UTF-8 của `text` (kiểm soát bảo toàn từng byte)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _ensure_utc_aware(dt: datetime) -> datetime:
    """Chuẩn hóa `datetime` về UTC có múi giờ tường minh."""
    if dt.tzinfo is None or dt.utcoffset() is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _reset_candidate_to_draft(candidate: SpeechCandidate) -> SpeechCandidate:
    """Đưa bản sao `SpeechCandidate` về trạng thái `DRAFT` sạch dấu vết duyệt cũ."""
    if candidate.verification_status == CandidateVerificationStatus.DRAFT:
        return candidate
    payload = copy.deepcopy(candidate.model_dump())
    payload["verification_status"] = CandidateVerificationStatus.DRAFT
    payload["verified_by_gate_decision_id"] = None
    payload["verified_at"] = None
    payload["rejection_reasons"] = []
    return SpeechCandidate.model_validate(payload)


def _build_rebound_draft_candidate(
    candidate: SpeechCandidate,
    new_versions: SnapshotVersions,
) -> SpeechCandidate:
    """Tạo bản nháp `DRAFT` giữ nguyên từng byte `text` và cập nhật phiên bản `sku_bindings`."""
    payload = copy.deepcopy(candidate.model_dump())
    payload["verification_status"] = CandidateVerificationStatus.DRAFT
    payload["verified_by_gate_decision_id"] = None
    payload["verified_at"] = None
    payload["rejection_reasons"] = []
    updated_bindings = []
    for binding in payload["sku_bindings"]:
        b_copy = dict(binding)
        b_copy["knowledge_version"] = new_versions.knowledge_version
        b_copy["ocop_version"] = new_versions.ocop_version
        b_copy["rights_version"] = new_versions.rights_version
        updated_bindings.append(b_copy)
    payload["sku_bindings"] = updated_bindings
    return SpeechCandidate.model_validate(payload)


def _is_record_within_window(
    validity_kind: ValidityBoundKind,
    valid_from: Optional[datetime],
    valid_until: Optional[datetime],
    evaluation_time: datetime,
) -> bool:
    """Kiểm tra cửa sổ hiệu lực `[valid_from, valid_until]` của một bản ghi tại `evaluation_time`."""
    if validity_kind == ValidityBoundKind.UNKNOWN_DROPPED_BY_PROJECTION:
        return False
    if validity_kind == ValidityBoundKind.NOT_APPLICABLE_BY_CONTRACT:
        return True
    eval_utc = _ensure_utc_aware(evaluation_time)
    if valid_from is not None and eval_utc < _ensure_utc_aware(valid_from):
        return False
    if valid_until is not None and eval_utc > _ensure_utc_aware(valid_until):
        return False
    return True


def _dt_canonical(dt: Optional[datetime]) -> Optional[str]:
    """Chuyển `datetime` về chuỗi ISO-8601 UTC tất định."""
    if dt is None:
        return None
    return _ensure_utc_aware(dt).isoformat()


def _extract_normalized_assertions_payload(
    *,
    text: str,
    snapshot: CoherentRuntimeEvidenceSnapshot,
    group_filter: Optional[EvidenceConflictGroup] = None,
) -> list[dict[str, Any]]:
    """Trích xuất danh sách assertion chuẩn hóa tất định bằng bộ chuẩn hóa T03."""
    matchers = build_entity_matchers(
        tenant_id=snapshot.tenant_id,
        target_sku_id=snapshot.sku_id,
        target_sku_name=snapshot.conflict_input.fact.sku_name,
        catalog_entities=snapshot.catalog_entities,
    )
    assertions = extract_assertions_from_text(
        text,
        target_sku_id=snapshot.sku_id,
        matchers=matchers,
        allow_single_sku_default=True,
    )
    items: list[dict[str, Any]] = []
    for assertion in assertions:
        if group_filter is not None and assertion.group != group_filter:
            continue
        items.append(
            {
                "group": assertion.group.value,
                "attribute_key": assertion.attribute_key,
                "normalized_value": assertion.normalized_value,
                "payload": assertion.payload.model_dump(mode="json"),
            }
        )
    items.sort(key=lambda item: _canonical_json_sha256(item))
    return items


def _compute_material_digests(
    *,
    snapshot: CoherentRuntimeEvidenceSnapshot,
    cited_evidence_ids: Sequence[str],
    cited_claim_ids: Sequence[str],
    evaluation_time: datetime,
) -> dict[str, Any]:
    """Tính toàn bộ vector thông số và digest vật chất tất định từ `CoherentRuntimeEvidenceSnapshot`."""
    ci: EvidenceConflictInput = snapshot.conflict_input
    fact = ci.fact
    elig = ci.eligibility
    expected_kv = snapshot.snapshot_versions.knowledge_version

    chunks_by_id: dict[str, EvidenceRecord] = {
        ch.evidence_id: ch
        for ch in ci.chunks
        if ch.tenant_id == snapshot.tenant_id and ch.sku_id == snapshot.sku_id
    }
    claims_by_id: dict[str, ClaimRecord] = {
        cl.claim_id: cl
        for cl in ci.claims
        if cl.tenant_id == snapshot.tenant_id and cl.sku_id == snapshot.sku_id
    }

    cited_chunks_objs: list[EvidenceRecord] = []
    cited_chunk_digests: list[tuple[str, str]] = []
    for eid in sorted(set(cited_evidence_ids)):
        ch = chunks_by_id.get(eid)
        if ch is None:
            raise ValueError(f"Thiếu bằng chứng trích dẫn '{eid}' trong snapshot.")
        cited_chunks_objs.append(ch)
        ch_payload = {
            "evidence_id": ch.evidence_id,
            "section": normalize_unicode_clean(ch.section),
            "content": normalize_unicode_clean(ch.content),
            "approval_status": ch.approval_status,
            "valid_from": _dt_canonical(ch.valid_from),
            "valid_until": _dt_canonical(ch.valid_until),
            "assertions": _extract_normalized_assertions_payload(
                text=ch.content,
                snapshot=snapshot,
            ),
        }
        cited_chunk_digests.append((eid, _canonical_json_sha256(ch_payload)))

    cited_claims_objs: list[ClaimRecord] = []
    cited_claim_digests: list[tuple[str, str]] = []
    for cid in sorted(set(cited_claim_ids)):
        cl = claims_by_id.get(cid)
        if cl is None:
            raise ValueError(f"Thiếu claim trích dẫn '{cid}' trong snapshot.")
        cited_claims_objs.append(cl)
        cl_payload = {
            "claim_id": cl.claim_id,
            "claim_text": normalize_unicode_clean(cl.claim_text),
            "category": cl.category,
            "evidence_ids": sorted(cl.evidence_ids),
            "requires_ocop_verified": cl.requires_ocop_verified,
            "approval_status": cl.approval_status,
            "valid_from": _dt_canonical(cl.valid_from),
            "valid_until": _dt_canonical(cl.valid_until),
            "assertions": _extract_normalized_assertions_payload(
                text=cl.claim_text,
                snapshot=snapshot,
            ),
        }
        cited_claim_digests.append((cid, _canonical_json_sha256(cl_payload)))

    weight_digest = _canonical_json_sha256(
        {
            "raw_weight": normalize_unicode_clean(fact.weight_display),
            "assertions": _extract_normalized_assertions_payload(
                text=fact.weight_display,
                snapshot=snapshot,
                group_filter=EvidenceConflictGroup.WEIGHT_SPEC,
            ),
            "cited_weight_assertions": [
                _extract_normalized_assertions_payload(
                    text=ch.content,
                    snapshot=snapshot,
                    group_filter=EvidenceConflictGroup.WEIGHT_SPEC,
                )
                for ch in cited_chunks_objs
            ],
        }
    )

    expiry_digest = _canonical_json_sha256(
        {
            "raw_expiry": normalize_unicode_clean(fact.expiry_display),
            "assertions": _extract_normalized_assertions_payload(
                text=fact.expiry_display,
                snapshot=snapshot,
                group_filter=EvidenceConflictGroup.EXPIRY,
            ),
            "cited_expiry_assertions": [
                _extract_normalized_assertions_payload(
                    text=ch.content,
                    snapshot=snapshot,
                    group_filter=EvidenceConflictGroup.EXPIRY,
                )
                for ch in cited_chunks_objs
            ],
        }
    )

    storage_digest = _canonical_json_sha256(
        {
            "raw_storage": normalize_unicode_clean(fact.storage_instructions),
            "assertions": _extract_normalized_assertions_payload(
                text=fact.storage_instructions,
                snapshot=snapshot,
                group_filter=EvidenceConflictGroup.SAFETY_AND_USAGE,
            ),
        }
    )

    # Thu thập toàn bộ safety slots từ ProductFact và tất cả chunk/claim APPROVED hiện hiệu lực của SKU
    # để bảo đảm không một cảnh báo an toàn mới nào bị bỏ lọt khi làm mới fallback.
    safety_texts: list[tuple[str, str]] = [
        ("fact_storage", fact.storage_instructions),
        ("fact_expiry", fact.expiry_display),
        *((f"fact_ing_{idx}", ing) for idx, ing in enumerate(fact.ingredients)),
    ]
    for ch in sorted(chunks_by_id.values(), key=lambda c: c.evidence_id):
        if (
            ch.approval_kind == ApprovalMetadataKind.EXPLICIT
            and (ch.approval_status or "").strip().upper() == "APPROVED"
            and ch.knowledge_version == expected_kv
            and _is_record_within_window(ch.validity_kind, ch.valid_from, ch.valid_until, evaluation_time)
        ):
            safety_texts.append((f"chunk:{ch.evidence_id}", ch.content))
    for cl in sorted(claims_by_id.values(), key=lambda c: c.claim_id):
        if (
            cl.approval_kind == ApprovalMetadataKind.EXPLICIT
            and (cl.approval_status or "").strip().upper() == "APPROVED"
            and cl.knowledge_version == expected_kv
            and cl.category.upper() != "PROHIBITED"
            and _is_record_within_window(cl.validity_kind, cl.valid_from, cl.valid_until, evaluation_time)
        ):
            safety_texts.append((f"claim:{cl.claim_id}", cl.claim_text))

    matchers = build_entity_matchers(
        tenant_id=snapshot.tenant_id,
        target_sku_id=snapshot.sku_id,
        target_sku_name=fact.sku_name,
        catalog_entities=snapshot.catalog_entities,
    )
    safety_by_slot: dict[str, list[dict[str, Any]]] = {}
    for src_label, raw_txt in safety_texts:
        for assertion in extract_assertions_from_text(
            raw_txt,
            target_sku_id=snapshot.sku_id,
            matchers=matchers,
            allow_single_sku_default=True,
        ):
            if isinstance(assertion.payload, SafetyPayload):
                slot_key = assertion.payload.slot.value
                safety_by_slot.setdefault(slot_key, []).append(
                    {
                        "source": src_label,
                        "normalized_value": assertion.normalized_value,
                        "payload": assertion.payload.model_dump(mode="json"),
                    }
                )

    safety_slot_digests: list[tuple[str, str]] = []
    for slot_key in sorted(safety_by_slot):
        items = sorted(safety_by_slot[slot_key], key=lambda it: _canonical_json_sha256(it))
        safety_slot_digests.append((slot_key, _canonical_json_sha256(items)))

    return {
        "price_vnd": fact.price_vnd,
        "weight_digest": weight_digest,
        "expiry_digest": expiry_digest,
        "ocop_status": elig.ocop_status,
        "ocop_code": elig.ocop_code,
        "food_safety_verified": elig.food_safety_verified,
        "rights_status": elig.rights_status,
        "storage_digest": storage_digest,
        "safety_slot_digests": tuple(safety_slot_digests),
        "cited_chunk_digests": tuple(cited_chunk_digests),
        "cited_claim_digests": tuple(cited_claim_digests),
    }


class FallbackMaterialBaseline(BaseModel):
    """Đường cơ sở bất biến sâu khóa chặt toàn bộ thông số vật chất và trích dẫn của fallback."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    contract_version: ContractVersion = CONTRACT_VERSION
    tenant_id: NonBlankStr
    session_id: NonBlankStr
    session_epoch: StrictPositiveInt
    sku_id: NonBlankStr
    plan_id: NonBlankStr
    plan_revision: StrictPositiveInt
    approved_plan_sha256: Sha256HexStr
    candidate_id: NonBlankStr
    original_candidate_content_hash: Sha256HexStr
    original_spoken_text_sha256: Sha256HexStr
    original_snapshot_versions: SnapshotVersions
    cited_evidence_ids: tuple[NonBlankStr, ...] = ()
    cited_claim_ids: tuple[NonBlankStr, ...] = ()
    referenced_fact_groups: tuple[EvidenceConflictGroup, ...] = ()

    baseline_price_vnd: StrictPositivePriceVnd
    baseline_weight_digest: Sha256HexStr
    baseline_expiry_digest: Sha256HexStr
    baseline_ocop_status: NonBlankStr
    baseline_ocop_code: OptionalNonBlankStr = None
    baseline_food_safety_verified: StrictBool
    baseline_rights_status: NonBlankStr
    baseline_storage_digest: Sha256HexStr
    baseline_safety_slot_digests: tuple[tuple[NonBlankStr, Sha256HexStr], ...] = ()
    baseline_cited_chunk_digests: tuple[tuple[NonBlankStr, Sha256HexStr], ...] = ()
    baseline_cited_claim_digests: tuple[tuple[NonBlankStr, Sha256HexStr], ...] = ()

    captured_at: StrictAwareDatetime
    captured_from_evidence_fingerprint: Sha256HexStr
    approved_by: NonBlankStr
    approved_at: StrictAwareDatetime
    provenance_kind: Literal["CAPTURED_AT_APPROVAL", "RECONSTRUCTED_FROM_AUTHORITATIVE_HISTORY"]
    integrity_seal: Optional[Sha256HexStr] = None

    @model_validator(mode="after")
    def validate_baseline_invariants(self) -> FallbackMaterialBaseline:
        """Kiểm định tính bất biến của mọi container và đối xứng trích dẫn với bảng digest."""
        for attr in (
            "cited_evidence_ids",
            "cited_claim_ids",
            "referenced_fact_groups",
            "baseline_safety_slot_digests",
            "baseline_cited_chunk_digests",
            "baseline_cited_claim_digests",
        ):
            if not isinstance(getattr(self, attr), tuple):
                raise ValueError(f"FallbackMaterialBaseline.{attr} phải là tuple bất biến.")

        if len(set(self.cited_evidence_ids)) != len(self.cited_evidence_ids):
            raise ValueError("cited_evidence_ids không được chứa ID trùng lặp.")
        if len(set(self.cited_claim_ids)) != len(self.cited_claim_ids):
            raise ValueError("cited_claim_ids không được chứa ID trùng lặp.")
        if len(set(self.referenced_fact_groups)) != len(self.referenced_fact_groups):
            raise ValueError("referenced_fact_groups không được chứa nhóm trùng lặp.")

        slot_keys = [k for k, _ in self.baseline_safety_slot_digests]
        if len(set(slot_keys)) != len(slot_keys):
            raise ValueError("baseline_safety_slot_digests chứa khóa slot trùng lặp.")

        chunk_keys = [k for k, _ in self.baseline_cited_chunk_digests]
        if len(set(chunk_keys)) != len(chunk_keys) or set(chunk_keys) != set(self.cited_evidence_ids):
            raise ValueError(
                "baseline_cited_chunk_digests phải khớp 1-1 với cited_evidence_ids."
            )

        claim_keys = [k for k, _ in self.baseline_cited_claim_digests]
        if len(set(claim_keys)) != len(claim_keys) or set(claim_keys) != set(self.cited_claim_ids):
            raise ValueError(
                "baseline_cited_claim_digests phải khớp 1-1 với cited_claim_ids."
            )
        return self


def _baseline_seal_payload_bytes(baseline: FallbackMaterialBaseline) -> bytes:
    """Tạo chuỗi JSON tất định (loại bỏ `integrity_seal`) để ký/xác thực HMAC nội bộ tiến trình."""
    dumped = baseline.model_dump(mode="json")
    dumped.pop("integrity_seal", None)
    return json.dumps(dumped, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _compute_baseline_hmac(baseline: FallbackMaterialBaseline) -> str:
    """Tính HMAC-SHA256 nội bộ tiến trình cho `FallbackMaterialBaseline`."""
    return hmac.new(_BASELINE_SEAL_SECRET, _baseline_seal_payload_bytes(baseline), hashlib.sha256).hexdigest()


def verify_fallback_baseline_seal(baseline: FallbackMaterialBaseline) -> bool:
    """Xác thực chữ ký HMAC nội bộ tiến trình và tính toàn vẹn sâu của `FallbackMaterialBaseline`."""
    if not isinstance(baseline, FallbackMaterialBaseline) or baseline.integrity_seal is None:
        return False
    try:
        validated = FallbackMaterialBaseline.model_validate(copy.deepcopy(baseline.model_dump()))
    except Exception:
        return False
    if validated.integrity_seal is None:
        return False
    expected = _compute_baseline_hmac(validated)
    return hmac.compare_digest(validated.integrity_seal, expected)


class BoundFallbackCandidate(BaseModel):
    """Cặp bất biến gắn chặt một `PREAPPROVED_FALLBACK` với `FallbackMaterialBaseline` đã xác thực."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    candidate: SpeechCandidate
    baseline: FallbackMaterialBaseline

    @model_validator(mode="after")
    def validate_binding_consistency(self) -> BoundFallbackCandidate:
        """Kiểm định khớp chặt scope, origin, versions, hash nội dung và SHA-256 lời thoại gốc."""
        c = self.candidate
        b = self.baseline
        if c.origin != CandidateOrigin.PREAPPROVED_FALLBACK:
            raise ValueError(
                f"BoundFallbackCandidate chỉ chấp nhận origin=PREAPPROVED_FALLBACK, nhận được '{c.origin.value}'."
            )
        if c.scope_mode != TargetScopeMode.SINGLE_SKU or len(c.sku_refs) != 1 or len(c.sku_bindings) != 1:
            raise ValueError(
                "BoundFallbackCandidate chỉ hỗ trợ câu dự phòng phạm vi SINGLE_SKU với đúng 1 SkuVersionBinding."
            )
        if (
            c.tenant_id != b.tenant_id
            or c.session_id != b.session_id
            or c.session_epoch != b.session_epoch
            or c.candidate_id != b.candidate_id
        ):
            raise ValueError(
                "SpeechCandidate lệch (tenant_id, session_id, session_epoch, candidate_id) với FallbackMaterialBaseline."
            )
        binding = c.sku_bindings[0]
        if c.sku_refs[0] != b.sku_id or binding.sku_id != b.sku_id:
            raise ValueError(
                f"SKU của SpeechCandidate ('{binding.sku_id}') không khớp baseline.sku_id ('{b.sku_id}')."
            )
        cand_versions = SnapshotVersions(
            knowledge_version=binding.knowledge_version,
            ocop_version=binding.ocop_version,
            rights_version=binding.rights_version,
        )
        if cand_versions != b.original_snapshot_versions:
            raise ValueError(
                "Phiên bản trong SkuVersionBinding của SpeechCandidate không khớp original_snapshot_versions."
            )
        if tuple(dict.fromkeys(binding.cited_evidence_ids)) != b.cited_evidence_ids:
            raise ValueError(
                "cited_evidence_ids trên SpeechCandidate không khớp với baseline.cited_evidence_ids."
            )
        if compute_candidate_content_hash(c) != b.original_candidate_content_hash:
            raise ValueError(
                "original_candidate_content_hash không khớp với nội dung SpeechCandidate hiện tại."
            )
        if _text_bytes_sha256(c.text) != b.original_spoken_text_sha256:
            raise ValueError(
                "original_spoken_text_sha256 không khớp với chuỗi byte UTF-8 của candidate.text."
            )
        return self


class FallbackRefreshStageRecord(BaseModel):
    """Bản ghi kết quả từng bước kiểm định trong quy trình `OD-E04-02`."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    stage_name: NonBlankStr
    passed: StrictBool
    reason_codes: tuple[NonBlankStr, ...] = ()
    detail: NonBlankStr


class FallbackRefreshAudit(BaseModel):
    """Nhật ký audit đầy đủ các bước đánh giá làm mới cho một `BoundFallbackCandidate`."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    candidate_id: NonBlankStr
    sku_id: NonBlankStr
    baseline_versions: SnapshotVersions
    fresh_versions: SnapshotVersions
    stages: tuple[FallbackRefreshStageRecord, ...] = ()


class FallbackSelectionOutcome(BaseModel):
    """Kết cục chọn hoặc làm mới câu dự phòng (`VERIFIED_DIRECT` | `REFRESHED_AND_VERIFIED` | `REJECTED`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    status: Literal["VERIFIED_DIRECT", "REFRESHED_AND_VERIFIED", "REJECTED"]
    refresh_attempted: StrictBool
    refresh_succeeded: StrictBool
    candidate: Optional[SpeechCandidate] = None
    final_candidate_content_hash: Optional[Sha256HexStr] = None
    snapshot_versions: Optional[SnapshotVersions] = None
    gate_decision_id: OptionalNonBlankStr = None
    failure_reasons: tuple[NonBlankStr, ...] = ()
    audit: FallbackRefreshAudit
    is_playback_completed: StrictFalse = False

    @model_validator(mode="after")
    def validate_outcome_invariants(self) -> FallbackSelectionOutcome:
        """Bảo đảm tính nhất quán giữa `status`, `candidate`, hash nội dung và cờ làm mới."""
        if self.status in ("VERIFIED_DIRECT", "REFRESHED_AND_VERIFIED"):
            if self.candidate is None or not self.candidate.is_ready_for_tts():
                raise ValueError(
                    f"status={self.status} bắt buộc phải trả về SpeechCandidate đã VERIFIED."
                )
            if self.gate_decision_id is None or self.snapshot_versions is None:
                raise ValueError(
                    f"status={self.status} bắt buộc phải có gate_decision_id và snapshot_versions."
                )
            if self.final_candidate_content_hash != compute_candidate_content_hash(self.candidate):
                raise ValueError(
                    "final_candidate_content_hash không khớp compute_candidate_content_hash(candidate)."
                )
            if self.failure_reasons:
                raise ValueError(f"status={self.status} không được chứa failure_reasons.")
            if self.status == "VERIFIED_DIRECT" and (self.refresh_attempted or self.refresh_succeeded):
                raise ValueError("status=VERIFIED_DIRECT yêu cầu refresh_attempted=False và refresh_succeeded=False.")
            if self.status == "REFRESHED_AND_VERIFIED" and (
                not self.refresh_attempted or not self.refresh_succeeded
            ):
                raise ValueError(
                    "status=REFRESHED_AND_VERIFIED yêu cầu refresh_attempted=True và refresh_succeeded=True."
                )
        else:
            if self.candidate is not None or self.gate_decision_id is not None:
                raise ValueError("status=REJECTED không được trả về candidate hoặc gate_decision_id.")
            if self.refresh_succeeded:
                raise ValueError("status=REJECTED không được đặt refresh_succeeded=True.")
            if not self.failure_reasons:
                raise ValueError("status=REJECTED bắt buộc phải ghi rõ ít nhất 1 failure_reasons.")
        return self


class FallbackRefreshService:
    """Dịch vụ chụp đường cơ sở vật chất và làm mới an toàn câu dự phòng 8 bước (`OD-E04-02`)."""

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

    def _capture_or_reconstruct_baseline(
        self,
        candidate: SpeechCandidate,
        snapshot: CoherentRuntimeEvidenceSnapshot,
        *,
        story_plan: StoryPlan,
        verifier: KnowledgeVerifierPort,
        evaluation_time: datetime,
        cited_claim_ids: Sequence[str],
        provenance_kind: Literal["CAPTURED_AT_APPROVAL", "RECONSTRUCTED_FROM_AUTHORITATIVE_HISTORY"],
        require_snapshot_process_seal: bool,
    ) -> BoundFallbackCandidate:
        """Lõi chung dựng `BoundFallbackCandidate` cho cả capture lúc duyệt và reconstruct sau restart."""
        if not isinstance(candidate, SpeechCandidate):
            raise TypeError(
                f"candidate phải là SpeechCandidate, nhận được {type(candidate).__name__}."
            )
        if not isinstance(story_plan, StoryPlan):
            raise TypeError(
                f"story_plan phải là StoryPlan, nhận được {type(story_plan).__name__}."
            )
        if not isinstance(verifier, KnowledgeVerifierPort):
            raise TypeError(
                f"verifier phải là KnowledgeVerifierPort, nhận được {type(verifier).__name__}."
            )
        eval_ts = _ensure_utc_aware(evaluation_time)

        validated_plan = StoryPlan.model_validate(copy.deepcopy(story_plan.model_dump()))
        if validated_plan.approval_status != StoryPlanApprovalStatus.APPROVED:
            raise ValueError(
                f"StoryPlan phải ở trạng thái APPROVED khi chụp baseline, nhận được '{validated_plan.approval_status.value}'."
            )
        if validated_plan.approved_by is None or validated_plan.approved_at is None:
            raise ValueError("StoryPlan APPROVED thiếu approved_by hoặc approved_at.")

        trusted_snap = verify_coherent_snapshot_trust(
            snapshot,
            require_process_seal=require_snapshot_process_seal,
        )
        if not trusted_snap.view.is_eligible:
            raise ValueError(
                f"Không thể chụp baseline cho SKU '{trusted_snap.sku_id}' không đủ điều kiện: "
                f"{list(trusted_snap.view.ineligible_reasons)}."
            )

        if candidate.origin != CandidateOrigin.PREAPPROVED_FALLBACK:
            raise ValueError(
                f"Chỉ chấp nhận candidate.origin=PREAPPROVED_FALLBACK, nhận được '{candidate.origin.value}'."
            )
        if candidate.scope_mode != TargetScopeMode.SINGLE_SKU or len(candidate.sku_bindings) != 1:
            raise ValueError("Chỉ hỗ trợ chụp baseline cho fallback SINGLE_SKU.")
        if (
            candidate.tenant_id != validated_plan.tenant_id
            or candidate.session_id != validated_plan.session_id
            or trusted_snap.tenant_id != validated_plan.tenant_id
        ):
            raise ValueError("Lệch tenant_id hoặc session_id giữa candidate, story_plan và snapshot.")

        binding = candidate.sku_bindings[0]
        if binding.sku_id != trusted_snap.sku_id:
            raise ValueError(
                f"SKU của candidate ('{binding.sku_id}') không khớp snapshot ('{trusted_snap.sku_id}')."
            )
        if binding.sku_id not in validated_plan.pinned_sku_ids:
            raise ValueError(f"SKU '{binding.sku_id}' không nằm trong StoryPlan.pinned_sku_ids.")

        cand_sv = SnapshotVersions(
            knowledge_version=binding.knowledge_version,
            ocop_version=binding.ocop_version,
            rights_version=binding.rights_version,
        )
        if cand_sv != trusted_snap.snapshot_versions:
            raise ValueError(
                f"Phiên bản trên candidate {cand_sv.model_dump()} không khớp snapshot "
                f"{trusted_snap.snapshot_versions.model_dump()} (chặn chụp chéo version)."
            )

        # Kiểm chứng thực tế trên verifier để bảo đảm fallback ban đầu thực sự VERIFIED trên baseline.
        draft_cand = _reset_candidate_to_draft(candidate)
        verify_res = verifier.verify_candidate(draft_cand, verified_at=eval_ts)
        if verify_res.status != CandidateVerificationStatus.VERIFIED or not verify_res.candidate.is_ready_for_tts():
            raise ValueError(
                f"Fallback ban đầu không vượt qua kiểm định trên baseline snapshot: {list(verify_res.reasons)}."
            )
        if verify_res.candidate.text != candidate.text:
            raise ValueError("Verifier làm thay đổi text của candidate khi kiểm định baseline.")
        hygiene = check_spoken_text_hygiene(candidate.text)
        if not hygiene.passed:
            raise ValueError(
                f"Fallback ban đầu vi phạm spoken_text_hygiene: {list(hygiene.violations)}."
            )

        # Kiểm tra citations hợp lệ & tự động giải quyết toàn bộ claim liên quan (chống lách bằng cited_claim_ids=()).
        ci = trusted_snap.conflict_input
        expected_kv = trusted_snap.snapshot_versions.knowledge_version
        active_chunks_by_id: dict[str, EvidenceRecord] = {}
        for ch in ci.chunks:
            if (
                ch.tenant_id == trusted_snap.tenant_id
                and ch.sku_id == trusted_snap.sku_id
                and ch.approval_kind == ApprovalMetadataKind.EXPLICIT
                and (ch.approval_status or "").strip().upper() == "APPROVED"
                and ch.knowledge_version == expected_kv
                and _is_record_within_window(ch.validity_kind, ch.valid_from, ch.valid_until, eval_ts)
            ):
                active_chunks_by_id[ch.evidence_id] = ch

        dedup_cited_eids = tuple(dict.fromkeys(eid.strip() for eid in binding.cited_evidence_ids if eid.strip()))
        for eid in dedup_cited_eids:
            if eid not in active_chunks_by_id:
                raise ValueError(
                    f"Fallback trích dẫn evidence_id '{eid}' không tồn tại, chưa APPROVED hoặc hết hiệu lực trên baseline."
                )

        active_allowed_claims_by_id: dict[str, ClaimRecord] = {}
        for cl in ci.claims:
            if (
                cl.tenant_id == trusted_snap.tenant_id
                and cl.sku_id == trusted_snap.sku_id
                and cl.approval_kind == ApprovalMetadataKind.EXPLICIT
                and (cl.approval_status or "").strip().upper() == "APPROVED"
                and cl.knowledge_version == expected_kv
                and cl.category.upper() != "PROHIBITED"
                and _is_record_within_window(cl.validity_kind, cl.valid_from, cl.valid_until, eval_ts)
            ):
                if cl.requires_ocop_verified and ci.eligibility.ocop_status.upper() != "VERIFIED":
                    continue
                active_allowed_claims_by_id[cl.claim_id] = cl

        resolved_claim_ids: set[str] = set()
        for raw_cid in cited_claim_ids:
            cid = raw_cid.strip() if isinstance(raw_cid, str) else ""
            if not cid:
                raise ValueError("cited_claim_ids không được chứa chuỗi rỗng.")
            if cid not in active_allowed_claims_by_id:
                raise ValueError(
                    f"cited_claim_ids chứa '{cid}' không hợp lệ, bị cấm hoặc không còn hiệu lực trên baseline."
                )
            resolved_claim_ids.add(cid)

        norm_cand_text = normalize_unicode_clean(candidate.text).lower()
        cited_eid_set = set(dedup_cited_eids)
        for cid, cl in active_allowed_claims_by_id.items():
            if cited_eid_set & set(cl.evidence_ids):
                resolved_claim_ids.add(cid)
                continue
            norm_cl_text = normalize_unicode_clean(cl.claim_text).lower()
            if norm_cl_text and norm_cl_text in norm_cand_text:
                resolved_claim_ids.add(cid)

        sorted_claim_ids = tuple(sorted(resolved_claim_ids))

        # Kiểm tra luôn R02 attribution ngay tại thời điểm chụp baseline.
        synthetic_topic = StoryTopic(
            topic_id="fallback-baseline-topic",
            title="Fallback Baseline Check",
            sku_id=trusted_snap.sku_id,
            is_mandatory=False,
            fact_refs=list(dedup_cited_eids),
            allowed_claim_ids=list(sorted_claim_ids),
        )
        attr_res = validate_draft_evidence_attribution(
            text=candidate.text,
            role=StoryChunkRole.FACT_HIGHLIGHT,
            cited_evidence_ids=dedup_cited_eids,
            covered_claim_ids=sorted_claim_ids,
            evidence=trusted_snap.view,
            topic=synthetic_topic,
            stated_price_vnd=binding.stated_price_vnd,
            mentions_ocop=binding.mentions_ocop,
            allow_non_factual_without_citation=False,
            strict_claim_ids=True,
        )
        if not attr_res.passed:
            raise ValueError(
                f"Fallback ban đầu không đạt evidence attribution: {list(attr_res.failure_reasons)}."
            )

        matchers = build_entity_matchers(
            tenant_id=trusted_snap.tenant_id,
            target_sku_id=trusted_snap.sku_id,
            target_sku_name=ci.fact.sku_name,
            catalog_entities=trusted_snap.catalog_entities,
        )
        groups_set: set[EvidenceConflictGroup] = {
            a.group
            for a in extract_assertions_from_text(
                candidate.text,
                target_sku_id=trusted_snap.sku_id,
                matchers=matchers,
                allow_single_sku_default=True,
            )
        }
        if binding.stated_price_vnd is not None:
            groups_set.add(EvidenceConflictGroup.PRICE)
        if binding.mentions_ocop:
            groups_set.add(EvidenceConflictGroup.OCOP_CERTIFICATION)
        referenced_groups = tuple(sorted(groups_set, key=lambda g: g.value))

        digests = _compute_material_digests(
            snapshot=trusted_snap,
            cited_evidence_ids=dedup_cited_eids,
            cited_claim_ids=sorted_claim_ids,
            evaluation_time=eval_ts,
        )

        # Lưu baseline gắn chặt với bản nháp ứng viên truyền vào (bảo toàn hash nội dung gốc của caller).
        plan_sha = compute_full_e04_story_plan_sha256(validated_plan)
        unsealed_baseline = FallbackMaterialBaseline(
            tenant_id=candidate.tenant_id,
            session_id=candidate.session_id,
            session_epoch=candidate.session_epoch,
            sku_id=trusted_snap.sku_id,
            plan_id=validated_plan.plan_id,
            plan_revision=validated_plan.plan_revision,
            approved_plan_sha256=plan_sha,
            candidate_id=candidate.candidate_id,
            original_candidate_content_hash=compute_candidate_content_hash(candidate),
            original_spoken_text_sha256=_text_bytes_sha256(candidate.text),
            original_snapshot_versions=trusted_snap.snapshot_versions,
            cited_evidence_ids=dedup_cited_eids,
            cited_claim_ids=sorted_claim_ids,
            referenced_fact_groups=referenced_groups,
            baseline_price_vnd=digests["price_vnd"],
            baseline_weight_digest=digests["weight_digest"],
            baseline_expiry_digest=digests["expiry_digest"],
            baseline_ocop_status=digests["ocop_status"],
            baseline_ocop_code=digests["ocop_code"],
            baseline_food_safety_verified=digests["food_safety_verified"],
            baseline_rights_status=digests["rights_status"],
            baseline_storage_digest=digests["storage_digest"],
            baseline_safety_slot_digests=digests["safety_slot_digests"],
            baseline_cited_chunk_digests=digests["cited_chunk_digests"],
            baseline_cited_claim_digests=digests["cited_claim_digests"],
            captured_at=eval_ts,
            captured_from_evidence_fingerprint=trusted_snap.evidence_fingerprint,
            approved_by=validated_plan.approved_by,
            approved_at=_ensure_utc_aware(validated_plan.approved_at),
            provenance_kind=provenance_kind,
            integrity_seal=None,
        )
        seal = _compute_baseline_hmac(unsealed_baseline)
        baseline_payload = copy.deepcopy(unsealed_baseline.model_dump())
        baseline_payload["integrity_seal"] = seal
        sealed_baseline = FallbackMaterialBaseline.model_validate(baseline_payload)
        return BoundFallbackCandidate(candidate=candidate, baseline=sealed_baseline)

    def capture_baseline(
        self,
        candidate: SpeechCandidate,
        snapshot: CoherentRuntimeEvidenceSnapshot,
        *,
        story_plan: StoryPlan,
        verifier: KnowledgeVerifierPort,
        evaluation_time: datetime,
        cited_claim_ids: Sequence[str] = (),
    ) -> BoundFallbackCandidate:
        """Chụp `FallbackMaterialBaseline` tại thời điểm phê duyệt và niêm phong HMAC nội bộ tiến trình."""
        return self._capture_or_reconstruct_baseline(
            candidate,
            snapshot,
            story_plan=story_plan,
            verifier=verifier,
            evaluation_time=evaluation_time,
            cited_claim_ids=cited_claim_ids,
            provenance_kind="CAPTURED_AT_APPROVAL",
            require_snapshot_process_seal=True,
        )

    def reconstruct_baseline_from_historical_snapshot(
        self,
        candidate: SpeechCandidate,
        historical_snapshot: CoherentRuntimeEvidenceSnapshot,
        *,
        story_plan: StoryPlan,
        verifier: KnowledgeVerifierPort,
        historical_evaluation_time: datetime,
        cited_claim_ids: Sequence[str] = (),
    ) -> BoundFallbackCandidate:
        """Tái dựng `BoundFallbackCandidate` sau restart từ snapshot lịch sử có thẩm quyền (không tin seal cũ)."""
        return self._capture_or_reconstruct_baseline(
            candidate,
            historical_snapshot,
            story_plan=story_plan,
            verifier=verifier,
            evaluation_time=historical_evaluation_time,
            cited_claim_ids=cited_claim_ids,
            provenance_kind="RECONSTRUCTED_FROM_AUTHORITATIVE_HISTORY",
            require_snapshot_process_seal=False,
        )

    def _run_t03_t04_hygiene_attribution_gates(
        self,
        *,
        candidate: SpeechCandidate,
        baseline: FallbackMaterialBaseline,
        fresh_snapshot: CoherentRuntimeEvidenceSnapshot,
        story_plan: StoryPlan,
        evaluation_time: datetime,
        topic_independent_turn_authorized: bool,
    ) -> tuple[bool, list[str], list[str]]:
        """Chạy đồng bộ T03 + T04 (PTG + QPG) + spoken_text_hygiene + R02 attribution trên ứng viên."""
        reasons: list[str] = []
        details: list[str] = []

        # 1. T03 EvidenceConflictDetector.
        try:
            prepared = self._conflict_detector.prepare_evidence(
                fresh_snapshot.conflict_input,
                evaluation_time=evaluation_time,
                catalog_entities=fresh_snapshot.catalog_entities,
            )
            scope = ConflictDetectionScope(
                tenant_id=story_plan.tenant_id,
                session_id=story_plan.session_id,
                plan_id=story_plan.plan_id,
                sku_id=fresh_snapshot.sku_id,
                plan_revision=story_plan.plan_revision,
                session_epoch=candidate.session_epoch,
                topic_id=None,
            )
            cur_ev_ctx = fresh_snapshot.to_current_evidence_context(
                evaluation_time=evaluation_time,
                plan_revision=story_plan.plan_revision,
                session_epoch=candidate.session_epoch,
            )
            t03_outcome = self._conflict_detector.detect_with_diagnostics(
                prepared,
                scope=scope,
                current_context=cur_ev_ctx,
                topic=None,
                candidate=candidate,
            )
            if t03_outcome.report.overall_status != ConflictStatus.NO_CONFLICT:
                reasons.append(f"T03_CONFLICT_{t03_outcome.report.overall_status.value}")
                details.append(
                    f"T03 phát hiện mâu thuẫn bằng chứng ({t03_outcome.report.overall_status.value})."
                )
            if not t03_outcome.diagnostics.all_referenced_skus_checked:
                reasons.append("T03_INCOMPLETE_SKU_COVERAGE")
                details.append("T03 chưa kiểm tra hết các SKU được tham chiếu.")
        except EvidenceConflictDetectionError as exc:
            reasons.append(f"T03_ERROR_{exc.code}")
            details.append(f"T03 thất bại fail-closed: {exc}")

        # 2. T04 ProhibitedTopicGuard (Candidate Layer).
        try:
            policy_ctx = self._prohibited_guard.prepare_policy_context(
                story_plan=story_plan,
                sku_evidence_inputs=[fresh_snapshot.conflict_input],
                evaluation_time=evaluation_time,
                catalog_entities=fresh_snapshot.catalog_entities,
                session_epoch=candidate.session_epoch,
            )
            cur_policy_ctx = CurrentPolicyContext.from_sources(
                story_plan=story_plan,
                sku_evidence_inputs=[fresh_snapshot.conflict_input],
                evaluation_time=evaluation_time,
                catalog_entities=fresh_snapshot.catalog_entities,
                session_epoch=candidate.session_epoch,
            )
            ptg_res = self._prohibited_guard.check_candidate(
                candidate,
                policy_context=policy_ctx,
                current_context=cur_policy_ctx,
                topic=None,
            )
            if ptg_res.status != ProhibitedCheckStatus.PASS or not ptg_res.passed:
                reasons.append(f"T04_PTG_{ptg_res.status.value}")
                details.append(
                    f"ProhibitedTopicGuard từ chối ({ptg_res.status.value}): {list(ptg_res.uncertain_reasons)}."
                )
        except Exception as exc:
            reasons.append("T04_PTG_ERROR")
            details.append(f"ProhibitedTopicGuard thất bại fail-closed: {exc}")

        # 3. T04 QualifierPreservationGuard (với `topic_independent_turn_authorized`).
        try:
            prep_req = self._qualifier_guard.prepare_requirements(
                story_plan=story_plan,
                sku_evidence_inputs=[fresh_snapshot.conflict_input],
                evaluation_time=evaluation_time,
                catalog_entities=fresh_snapshot.catalog_entities,
                session_epoch=candidate.session_epoch,
            )
            cur_qpg_ctx = CurrentQualifierContext.from_sources(
                story_plan=story_plan,
                sku_evidence_inputs=[fresh_snapshot.conflict_input],
                evaluation_time=evaluation_time,
                catalog_entities=fresh_snapshot.catalog_entities,
                session_epoch=candidate.session_epoch,
                topic_independent_turn_authorized=topic_independent_turn_authorized,
            )
            qpg_outcome = self._qualifier_guard.check_candidate_with_diagnostics(
                candidate,
                prepared=prep_req,
                current_context=cur_qpg_ctx,
                topic=None,
            )
            if qpg_outcome.result.status != QualifierCheckStatus.PASS or not qpg_outcome.result.passed:
                reasons.append(f"T04_QPG_{qpg_outcome.result.status.value}")
                details.append(
                    f"QualifierPreservationGuard từ chối ({qpg_outcome.result.status.value}): "
                    f"{list(qpg_outcome.result.missing_or_violated or qpg_outcome.result.uncertain_notes)}."
                )
        except Exception as exc:
            reasons.append("T04_QPG_ERROR")
            details.append(f"QualifierPreservationGuard thất bại fail-closed: {exc}")

        # 4. Spoken text hygiene.
        hygiene_res = check_spoken_text_hygiene(candidate.text)
        if not hygiene_res.passed:
            reasons.append("SPOKEN_TEXT_HYGIENE_FAILED")
            details.extend(hygiene_res.violations)

        # 5. R02 Evidence attribution (`strict_claim_ids=True`).
        binding = candidate.sku_bindings[0]
        synthetic_topic = StoryTopic(
            topic_id="fallback-refresh-topic",
            title="Fallback Refresh Attribution Check",
            sku_id=fresh_snapshot.sku_id,
            is_mandatory=False,
            fact_refs=list(binding.cited_evidence_ids),
            allowed_claim_ids=list(baseline.cited_claim_ids),
        )
        attr_res = validate_draft_evidence_attribution(
            text=candidate.text,
            role=StoryChunkRole.FACT_HIGHLIGHT,
            cited_evidence_ids=binding.cited_evidence_ids,
            covered_claim_ids=baseline.cited_claim_ids,
            evidence=fresh_snapshot.view,
            topic=synthetic_topic,
            stated_price_vnd=binding.stated_price_vnd,
            mentions_ocop=binding.mentions_ocop,
            allow_non_factual_without_citation=False,
            strict_claim_ids=True,
        )
        if not attr_res.passed:
            reasons.append("EVIDENCE_ATTRIBUTION_FAILED")
            details.extend(attr_res.failure_reasons)

        return (len(reasons) == 0), reasons, details

    def _run_step3_and_step4_checks(
        self,
        *,
        baseline: FallbackMaterialBaseline,
        fresh_snapshot: CoherentRuntimeEvidenceSnapshot,
        eval_ts: datetime,
    ) -> tuple[list[str], list[str]]:
        """Kiểm tra Bước 3 (citation & expiry) và Bước 4 (Material Fact Delta Guard)."""
        ci = fresh_snapshot.conflict_input
        fresh_kv = fresh_snapshot.snapshot_versions.knowledge_version
        fresh_chunks_by_id = {
            ch.evidence_id: ch
            for ch in ci.chunks
            if ch.tenant_id == fresh_snapshot.tenant_id and ch.sku_id == fresh_snapshot.sku_id
        }
        fresh_claims_by_id = {
            cl.claim_id: cl
            for cl in ci.claims
            if cl.tenant_id == fresh_snapshot.tenant_id and cl.sku_id == fresh_snapshot.sku_id
        }
        citation_errors: list[str] = []
        for eid in baseline.cited_evidence_ids:
            ch = fresh_chunks_by_id.get(eid)
            if ch is None:
                citation_errors.append(f"MISSING_CITED_CHUNK:{eid}")
                continue
            if (
                ch.approval_kind != ApprovalMetadataKind.EXPLICIT
                or (ch.approval_status or "").strip().upper() != "APPROVED"
            ):
                citation_errors.append(f"UNAPPROVED_CITED_CHUNK:{eid}")
                continue
            if ch.knowledge_version != fresh_kv:
                citation_errors.append(f"STALE_CITED_CHUNK_VERSION:{eid}")
                continue
            if not _is_record_within_window(ch.validity_kind, ch.valid_from, ch.valid_until, eval_ts):
                citation_errors.append(f"EXPIRED_OR_INACTIVE_CITED_CHUNK:{eid}")

        for cid in baseline.cited_claim_ids:
            cl = fresh_claims_by_id.get(cid)
            if cl is None:
                citation_errors.append(f"MISSING_CITED_CLAIM:{cid}")
                continue
            if (
                cl.approval_kind != ApprovalMetadataKind.EXPLICIT
                or (cl.approval_status or "").strip().upper() != "APPROVED"
            ):
                citation_errors.append(f"UNAPPROVED_CITED_CLAIM:{cid}")
                continue
            if cl.category.upper() == "PROHIBITED":
                citation_errors.append(f"PROHIBITED_CITED_CLAIM:{cid}")
                continue
            if cl.knowledge_version != fresh_kv:
                citation_errors.append(f"STALE_CITED_CLAIM_VERSION:{cid}")
                continue
            if cl.requires_ocop_verified and ci.eligibility.ocop_status.upper() != "VERIFIED":
                citation_errors.append(f"CITED_CLAIM_OCOP_UNVERIFIED:{cid}")
                continue
            if not _is_record_within_window(cl.validity_kind, cl.valid_from, cl.valid_until, eval_ts):
                citation_errors.append(f"EXPIRED_OR_INACTIVE_CITED_CLAIM:{cid}")

        fresh_digests = _compute_material_digests(
            snapshot=fresh_snapshot,
            cited_evidence_ids=baseline.cited_evidence_ids,
            cited_claim_ids=baseline.cited_claim_ids,
            evaluation_time=eval_ts,
        )
        delta_codes: list[str] = []
        if fresh_digests["price_vnd"] != baseline.baseline_price_vnd:
            delta_codes.append("MATERIAL_FACT_DELTA_PRICE")
        if fresh_digests["weight_digest"] != baseline.baseline_weight_digest:
            delta_codes.append("MATERIAL_FACT_DELTA_WEIGHT")
        if fresh_digests["expiry_digest"] != baseline.baseline_expiry_digest:
            delta_codes.append("MATERIAL_FACT_DELTA_EXPIRY")
        if (
            fresh_digests["ocop_status"] != baseline.baseline_ocop_status
            or fresh_digests["ocop_code"] != baseline.baseline_ocop_code
        ):
            delta_codes.append("MATERIAL_FACT_DELTA_OCOP")
        if fresh_digests["food_safety_verified"] != baseline.baseline_food_safety_verified:
            delta_codes.append("MATERIAL_FACT_DELTA_FOOD_SAFETY")
        if fresh_digests["rights_status"] != baseline.baseline_rights_status:
            delta_codes.append("MATERIAL_FACT_DELTA_RIGHTS")
        if fresh_digests["storage_digest"] != baseline.baseline_storage_digest:
            delta_codes.append("MATERIAL_FACT_DELTA_STORAGE")
        if fresh_digests["safety_slot_digests"] != baseline.baseline_safety_slot_digests:
            delta_codes.append("MATERIAL_FACT_DELTA_SAFETY_SLOTS")
        if fresh_digests["cited_chunk_digests"] != baseline.baseline_cited_chunk_digests:
            delta_codes.append("MATERIAL_FACT_DELTA_CITED_CHUNK")
        if fresh_digests["cited_claim_digests"] != baseline.baseline_cited_claim_digests:
            delta_codes.append("MATERIAL_FACT_DELTA_CITED_CLAIM")

        return citation_errors, delta_codes

    def _evaluate_single_candidate(
        self,
        bound: BoundFallbackCandidate,
        *,
        fresh_snapshot: CoherentRuntimeEvidenceSnapshot,
        story_plan: StoryPlan,
        verifier: KnowledgeVerifierPort,
        evaluation_time: datetime,
        evidence_bridge: Optional[TrustedRuntimeEvidencePort],
        topic_independent_turn_authorized: bool,
        allow_refresh: bool = True,
    ) -> FallbackSelectionOutcome:
        """Đánh giá chọn trực tiếp hoặc thực thi đủ 8 bước làm mới cho một `BoundFallbackCandidate`."""
        stages: list[FallbackRefreshStageRecord] = []
        eval_ts = _ensure_utc_aware(evaluation_time)

        def _reject(
            reason_codes: Sequence[str],
            *,
            refresh_attempted: bool,
        ) -> FallbackSelectionOutcome:
            dedup_reasons = tuple(dict.fromkeys(r for r in reason_codes if r.strip())) or ("FALLBACK_REJECTED",)
            audit = FallbackRefreshAudit(
                candidate_id=bound.candidate.candidate_id,
                sku_id=bound.baseline.sku_id,
                baseline_versions=bound.baseline.original_snapshot_versions,
                fresh_versions=fresh_snapshot.snapshot_versions,
                stages=tuple(stages),
            )
            return FallbackSelectionOutcome(
                status="REJECTED",
                refresh_attempted=refresh_attempted,
                refresh_succeeded=False,
                candidate=None,
                final_candidate_content_hash=None,
                snapshot_versions=None,
                gate_decision_id=None,
                failure_reasons=dedup_reasons,
                audit=audit,
                is_playback_completed=False,
            )

        # Kiểm tra ủy quyền lượt độc lập chủ đề (`GA-T06-05`).
        if topic_independent_turn_authorized:
            cov = bound.candidate.proposed_coverage
            if (
                bound.candidate.origin != CandidateOrigin.PREAPPROVED_FALLBACK
                or bool(cov.covered_topic_ids)
                or cov.is_authoritative is not False
            ):
                stages.append(
                    FallbackRefreshStageRecord(
                        stage_name="precheck_topic_independent_auth",
                        passed=False,
                        reason_codes=("TOPIC_INDEPENDENT_TURN_UNAUTHORIZED",),
                        detail="topic_independent_turn_authorized=True bị từ chối do origin/coverage không hợp lệ.",
                    )
                )
                return _reject(("TOPIC_INDEPENDENT_TURN_UNAUTHORIZED",), refresh_attempted=False)

        # Kiểm tra độ tin cậy cơ bản của baseline, story_plan và fresh_snapshot trước mọi đánh giá.
        try:
            validated_bound = BoundFallbackCandidate.model_validate(copy.deepcopy(bound.model_dump()))
        except Exception as exc:
            stages.append(
                FallbackRefreshStageRecord(
                    stage_name="step_1_trust_and_plan",
                    passed=False,
                    reason_codes=("INVALID_BOUND_FALLBACK",),
                    detail=f"BoundFallbackCandidate không hợp lệ: {exc}",
                )
            )
            return _reject(("INVALID_BOUND_FALLBACK",), refresh_attempted=False)

        if not verify_fallback_baseline_seal(validated_bound.baseline):
            stages.append(
                FallbackRefreshStageRecord(
                    stage_name="step_1_trust_and_plan",
                    passed=False,
                    reason_codes=("UNTRUSTED_BASELINE_SEAL",),
                    detail="FallbackMaterialBaseline thiếu hoặc sai integrity_seal nội bộ tiến trình.",
                )
            )
            return _reject(("UNTRUSTED_BASELINE_SEAL",), refresh_attempted=False)

        try:
            trusted_fresh = verify_coherent_snapshot_trust(fresh_snapshot, require_process_seal=True)
        except IncoherentEvidenceSnapshotError as exc:
            stages.append(
                FallbackRefreshStageRecord(
                    stage_name="step_1_trust_and_plan",
                    passed=False,
                    reason_codes=(f"UNTRUSTED_FRESH_SNAPSHOT_{exc.code}",),
                    detail=str(exc),
                )
            )
            return _reject((f"UNTRUSTED_FRESH_SNAPSHOT_{exc.code}",), refresh_attempted=False)

        if story_plan.approval_status != StoryPlanApprovalStatus.APPROVED:
            stages.append(
                FallbackRefreshStageRecord(
                    stage_name="step_1_trust_and_plan",
                    passed=False,
                    reason_codes=("STORY_PLAN_NOT_APPROVED",),
                    detail=f"StoryPlan không ở trạng thái APPROVED ('{story_plan.approval_status.value}').",
                )
            )
            return _reject(("STORY_PLAN_NOT_APPROVED",), refresh_attempted=False)

        plan_sha = compute_full_e04_story_plan_sha256(story_plan)
        b_line = validated_bound.baseline
        if (
            b_line.tenant_id != story_plan.tenant_id
            or b_line.session_id != story_plan.session_id
            or b_line.plan_id != story_plan.plan_id
            or b_line.plan_revision != story_plan.plan_revision
            or b_line.approved_plan_sha256 != plan_sha
            or trusted_fresh.tenant_id != b_line.tenant_id
            or trusted_fresh.sku_id != b_line.sku_id
        ):
            stages.append(
                FallbackRefreshStageRecord(
                    stage_name="step_1_trust_and_plan",
                    passed=False,
                    reason_codes=("PLAN_OR_SCOPE_MISMATCH",),
                    detail="Lệch scope hoặc approved_plan_sha256 giữa baseline, StoryPlan và fresh_snapshot.",
                )
            )
            return _reject(("PLAN_OR_SCOPE_MISMATCH",), refresh_attempted=False)

        if not trusted_fresh.view.is_eligible:
            stages.append(
                FallbackRefreshStageRecord(
                    stage_name="step_1_trust_and_plan",
                    passed=False,
                    reason_codes=("SKU_INELIGIBLE", *trusted_fresh.view.ineligible_reasons),
                    detail=f"SKU '{trusted_fresh.sku_id}' không đủ điều kiện: {list(trusted_fresh.view.ineligible_reasons)}.",
                )
            )
            return _reject(("SKU_INELIGIBLE", *trusted_fresh.view.ineligible_reasons), refresh_attempted=False)

        if not allow_refresh and b_line.original_snapshot_versions != trusted_fresh.snapshot_versions:
            stages.append(
                FallbackRefreshStageRecord(
                    stage_name="refresh_budget_gate",
                    passed=False,
                    reason_codes=("FALLBACK_REFRESH_LIMIT_EXCEEDED",),
                    detail="Đã chạm giới hạn max_refresh_attempts trước khi kiểm tra fallback lệch phiên bản.",
                )
            )
            return _reject(("FALLBACK_REFRESH_LIMIT_EXCEEDED",), refresh_attempted=False)

        # Kiểm tra trực tiếp bằng cách đưa về DRAFT và gọi `verifier.verify_candidate()`.
        direct_draft = _reset_candidate_to_draft(validated_bound.candidate)
        direct_res: CandidateVerificationResult = verifier.verify_candidate(direct_draft, verified_at=eval_ts)

        if direct_res.status == CandidateVerificationStatus.VERIFIED:
            gates_ok, gate_reasons, gate_details = self._run_t03_t04_hygiene_attribution_gates(
                candidate=direct_res.candidate,
                baseline=b_line,
                fresh_snapshot=trusted_fresh,
                story_plan=story_plan,
                evaluation_time=eval_ts,
                topic_independent_turn_authorized=topic_independent_turn_authorized,
            )
            expected_hash = b_line.original_candidate_content_hash
            actual_hash = compute_candidate_content_hash(direct_res.candidate)
            if not direct_res.candidate.is_ready_for_tts() or actual_hash != expected_hash:
                gates_ok = False
                gate_reasons.append("DIRECT_CANDIDATE_HASH_OR_STATE_MISMATCH")
                gate_details.append("Ứng viên sau verify_candidate không khớp hash gốc hoặc chưa sẵn sàng TTS.")

            sku_dec = direct_res.per_sku_decisions.get(b_line.sku_id)
            if sku_dec is None:
                gates_ok = False
                gate_reasons.append("DIRECT_MISSING_CHECKED_VERSIONS")
                gate_details.append(
                    f"P05 verify_candidate thiếu per_sku_decisions cho '{b_line.sku_id}'."
                )
            else:
                checked_sv = (
                    sku_dec.get("checked_knowledge_version"),
                    sku_dec.get("checked_ocop_version"),
                    sku_dec.get("checked_rights_version"),
                )
                expected_sv = (
                    trusted_fresh.snapshot_versions.knowledge_version,
                    trusted_fresh.snapshot_versions.ocop_version,
                    trusted_fresh.snapshot_versions.rights_version,
                )
                if checked_sv != expected_sv:
                    gates_ok = False
                    gate_reasons.append("DIRECT_CHECKED_VERSIONS_MISMATCH")
                    gate_details.append(f"Phiên bản kiểm định P05 ({checked_sv}) lệch fresh_snapshot ({expected_sv}).")

            # Đóng lỗ hổng sửa tại chỗ không tăng version: chạy Bước 3 + Bước 4 cả trên nhánh VERIFIED_DIRECT (`F-C1-11`).
            citation_errors, delta_codes = self._run_step3_and_step4_checks(
                baseline=b_line,
                fresh_snapshot=trusted_fresh,
                eval_ts=eval_ts,
            )
            if citation_errors:
                gates_ok = False
                gate_reasons.extend(citation_errors)
                gate_details.append(f"Lỗi trích dẫn/hiệu lực tại VERIFIED_DIRECT: {citation_errors}.")
            if delta_codes:
                gates_ok = False
                gate_reasons.extend(delta_codes)
                gate_details.append(f"Phát hiện thay đổi vật chất tại chỗ trên VERIFIED_DIRECT: {delta_codes}.")

            stages.append(
                FallbackRefreshStageRecord(
                    stage_name="direct_verification_and_guards",
                    passed=gates_ok,
                    reason_codes=tuple(gate_reasons),
                    detail="Xác minh trực tiếp + T03 + T04 + hygiene + attribution + Step 3/4 đạt."
                    if gates_ok
                    else "; ".join(gate_details),
                )
            )
            if not gates_ok:
                return _reject(gate_reasons, refresh_attempted=False)

            return FallbackSelectionOutcome(
                status="VERIFIED_DIRECT",
                refresh_attempted=False,
                refresh_succeeded=False,
                candidate=direct_res.candidate,
                final_candidate_content_hash=actual_hash,
                snapshot_versions=trusted_fresh.snapshot_versions,
                gate_decision_id=direct_res.gate_decision_id,
                failure_reasons=(),
                audit=FallbackRefreshAudit(
                    candidate_id=validated_bound.candidate.candidate_id,
                    sku_id=b_line.sku_id,
                    baseline_versions=b_line.original_snapshot_versions,
                    fresh_versions=trusted_fresh.snapshot_versions,
                    stages=tuple(stages),
                ),
                is_playback_completed=False,
            )

        # Đường làm mới: chỉ cho phép khi `direct_res.reasons` toàn bộ nằm trong tập STALE_*_VERSION.
        if not direct_res.reasons or not (set(direct_res.reasons) <= _PURE_STALE_VERSION_REASONS):
            stages.append(
                FallbackRefreshStageRecord(
                    stage_name="stale_only_eligibility_check",
                    passed=False,
                    reason_codes=tuple(direct_res.reasons) or ("NON_STALE_REJECTION",),
                    detail=f"Từ chối làm mới vì có lý do ngoài stale version: {list(direct_res.reasons)}.",
                )
            )
            return _reject(direct_res.reasons or ("NON_STALE_REJECTION",), refresh_attempted=False)

        if not allow_refresh:
            stages.append(
                FallbackRefreshStageRecord(
                    stage_name="refresh_budget_gate",
                    passed=False,
                    reason_codes=("FALLBACK_REFRESH_LIMIT_EXCEEDED",),
                    detail="Đã chạm giới hạn max_refresh_attempts trước khi làm mới fallback.",
                )
            )
            return _reject(("FALLBACK_REFRESH_LIMIT_EXCEEDED",), refresh_attempted=False)

        stages.append(
            FallbackRefreshStageRecord(
                stage_name="stale_only_eligibility_check",
                passed=True,
                reason_codes=tuple(direct_res.reasons),
                detail=f"Chỉ gặp lỗi phiên bản cũ {list(direct_res.reasons)}; bắt đầu quy trình 8 bước OD-E04-02.",
            )
        )

        # Bước 1: Ghi nhận kết quả validate plan/trust/eligibility + kiểm không tụt phiên bản.
        fresh_sv = trusted_fresh.snapshot_versions
        base_sv = b_line.original_snapshot_versions
        if (
            fresh_sv.knowledge_version < base_sv.knowledge_version
            or fresh_sv.ocop_version < base_sv.ocop_version
            or fresh_sv.rights_version < base_sv.rights_version
        ):
            stages.append(
                FallbackRefreshStageRecord(
                    stage_name="step_1_trust_and_plan",
                    passed=False,
                    reason_codes=("VERSION_REGRESSION_DETECTED",),
                    detail="Phát hiện tụt phiên bản trên fresh_snapshot so với baseline.",
                )
            )
            return _reject(("VERSION_REGRESSION_DETECTED",), refresh_attempted=True)
        stages.append(
            FallbackRefreshStageRecord(
                stage_name="step_1_trust_and_plan",
                passed=True,
                detail="StoryPlan APPROVED, baseline seal, fresh_snapshot trust và eligibility đều hợp lệ.",
            )
        )

        # Bước 2: Revalidate ProhibitedTopicGuard trên candidate gốc & fresh_snapshot.
        try:
            step2_policy_ctx = self._prohibited_guard.prepare_policy_context(
                story_plan=story_plan,
                sku_evidence_inputs=[trusted_fresh.conflict_input],
                evaluation_time=eval_ts,
                catalog_entities=trusted_fresh.catalog_entities,
                session_epoch=validated_bound.candidate.session_epoch,
            )
            step2_cur_ctx = CurrentPolicyContext.from_sources(
                story_plan=story_plan,
                sku_evidence_inputs=[trusted_fresh.conflict_input],
                evaluation_time=eval_ts,
                catalog_entities=trusted_fresh.catalog_entities,
                session_epoch=validated_bound.candidate.session_epoch,
            )
            # Tạo bản tạm khớp version mới chỉ để PTG đánh giá chính sách trên văn bản gốc.
            ptg_probe_cand = _build_rebound_draft_candidate(validated_bound.candidate, fresh_sv)
            step2_ptg_res = self._prohibited_guard.check_candidate(
                ptg_probe_cand,
                policy_context=step2_policy_ctx,
                current_context=step2_cur_ctx,
                topic=None,
            )
            if step2_ptg_res.status != ProhibitedCheckStatus.PASS or not step2_ptg_res.passed:
                code = f"STEP2_PTG_{step2_ptg_res.status.value}"
                stages.append(
                    FallbackRefreshStageRecord(
                        stage_name="step_2_ptg_revalidation",
                        passed=False,
                        reason_codes=(code,),
                        detail=f"ProhibitedTopicGuard chặn ở Bước 2: {list(step2_ptg_res.uncertain_reasons)}.",
                    )
                )
                return _reject((code,), refresh_attempted=True)
            stages.append(
                FallbackRefreshStageRecord(
                    stage_name="step_2_ptg_revalidation",
                    passed=True,
                    detail="ProhibitedTopicGuard PASS trên fresh_snapshot.",
                )
            )
        except Exception as exc:
            stages.append(
                FallbackRefreshStageRecord(
                    stage_name="step_2_ptg_revalidation",
                    passed=False,
                    reason_codes=("STEP2_PTG_ERROR",),
                    detail=f"ProhibitedTopicGuard thất bại ở Bước 2: {exc}",
                )
            )
            return _reject(("STEP2_PTG_ERROR",), refresh_attempted=True)

        # Bước 3 & Bước 4: Re-resolve citations/expiry và Material Fact Delta Guard.
        citation_errors, delta_codes = self._run_step3_and_step4_checks(
            baseline=b_line,
            fresh_snapshot=trusted_fresh,
            eval_ts=eval_ts,
        )

        if citation_errors:
            stages.append(
                FallbackRefreshStageRecord(
                    stage_name="step_3_citation_reresolution",
                    passed=False,
                    reason_codes=tuple(citation_errors),
                    detail=f"Lỗi kiểm chứng lại trích dẫn/hiệu lực tại Bước 3: {citation_errors}.",
                )
            )
            return _reject(citation_errors, refresh_attempted=True)
        stages.append(
            FallbackRefreshStageRecord(
                stage_name="step_3_citation_reresolution",
                passed=True,
                detail="Tất cả cited_evidence_ids và cited_claim_ids đều tồn tại, APPROVED và còn hiệu lực.",
            )
        )

        if delta_codes:
            stages.append(
                FallbackRefreshStageRecord(
                    stage_name="step_4_material_fact_delta",
                    passed=False,
                    reason_codes=tuple(delta_codes),
                    detail=f"Phát hiện thay đổi thông số/bằng chứng cốt lõi so với baseline: {delta_codes}.",
                )
            )
            return _reject(delta_codes, refresh_attempted=True)
        stages.append(
            FallbackRefreshStageRecord(
                stage_name="step_4_material_fact_delta",
                passed=True,
                detail="Không có thay đổi vật chất trên giá, quy cách, HSD, OCOP, ATTP, quyền, bảo quản, safety slots và trích dẫn.",
            )
        )

        # Bước 7: Tạo `refreshed_draft` ở trạng thái DRAFT, giữ nguyên từng byte `text`.
        refreshed_draft = _build_rebound_draft_candidate(validated_bound.candidate, fresh_sv)
        if (
            refreshed_draft.text != validated_bound.candidate.text
            or _text_bytes_sha256(refreshed_draft.text) != b_line.original_spoken_text_sha256
        ):
            stages.append(
                FallbackRefreshStageRecord(
                    stage_name="step_7_refreshed_draft_build",
                    passed=False,
                    reason_codes=("REFRESHED_TEXT_MUTATION_FORBIDDEN",),
                    detail="Văn bản lời thoại sau tái gắn phiên bản không giữ nguyên từng byte.",
                )
            )
            return _reject(("REFRESHED_TEXT_MUTATION_FORBIDDEN",), refresh_attempted=True)
        final_hash = compute_candidate_content_hash(refreshed_draft)
        stages.append(
            FallbackRefreshStageRecord(
                stage_name="step_7_refreshed_draft_build",
                passed=True,
                detail=f"Tạo refreshed_draft DRAFT giữ nguyên text byte-for-byte (hash={final_hash[:12]}).",
            )
        )

        # Bước 5 & Bước 6: T03 + T04 (PTG + QPG) + spoken_text_hygiene + attribution trên `refreshed_draft`.
        gates_ok, gate_reasons, gate_details = self._run_t03_t04_hygiene_attribution_gates(
            candidate=refreshed_draft,
            baseline=b_line,
            fresh_snapshot=trusted_fresh,
            story_plan=story_plan,
            evaluation_time=eval_ts,
            topic_independent_turn_authorized=topic_independent_turn_authorized,
        )
        stages.append(
            FallbackRefreshStageRecord(
                stage_name="step_5_6_t03_t04_hygiene_attribution",
                passed=gates_ok,
                reason_codes=tuple(gate_reasons),
                detail="T03, T04 (PTG + QPG), spoken_text_hygiene và R02 attribution đều PASS trên refreshed_draft."
                if gates_ok
                else "; ".join(gate_details),
            )
        )
        if not gates_ok:
            return _reject(gate_reasons, refresh_attempted=True)

        # Kiểm tra đồng bộ `evidence_bridge` ngay trước Bước 8 chống trôi phiên bản đồng thời.
        if evidence_bridge is not None:
            try:
                latest_snap = evidence_bridge.acquire_coherent_sku_snapshot(
                    trusted_fresh.tenant_id,
                    trusted_fresh.sku_id,
                    at_time=eval_ts,
                    catalog_sku_ids=tuple(ent.sku_id for ent in trusted_fresh.catalog_entities),
                )
                if (
                    latest_snap.snapshot_versions != fresh_sv
                    or latest_snap.evidence_fingerprint != trusted_fresh.evidence_fingerprint
                ):
                    stages.append(
                        FallbackRefreshStageRecord(
                            stage_name="pre_step_8_drift_check",
                            passed=False,
                            reason_codes=("REFRESH_CONCURRENT_VERSION_DRIFT",),
                            detail="Kho tri thức vừa thay đổi version/fingerprint ngay trước khi nộp P05 Bước 8.",
                        )
                    )
                    return _reject(("REFRESH_CONCURRENT_VERSION_DRIFT",), refresh_attempted=True)
            except Exception as exc:
                stages.append(
                    FallbackRefreshStageRecord(
                        stage_name="pre_step_8_drift_check",
                        passed=False,
                        reason_codes=("REFRESH_CONCURRENT_VERSION_DRIFT",),
                        detail=f"Kiểm tra trôi đồng thời qua evidence_bridge thất bại: {exc}",
                    )
                )
                return _reject(("REFRESH_CONCURRENT_VERSION_DRIFT",), refresh_attempted=True)

        if compute_candidate_content_hash(refreshed_draft) != final_hash:
            return _reject(("REFRESHED_DRAFT_HASH_DRIFT",), refresh_attempted=True)

        # Bước 8: Nộp `refreshed_draft` vào `verifier.verify_candidate()`.
        final_res: CandidateVerificationResult = verifier.verify_candidate(
            refreshed_draft,
            verified_at=eval_ts,
        )
        step8_errors: list[str] = []
        if final_res.status != CandidateVerificationStatus.VERIFIED or not final_res.candidate.is_ready_for_tts():
            step8_errors.extend(final_res.reasons or ("STEP8_P05_VERIFICATION_REJECTED",))
        if final_res.candidate.text != validated_bound.candidate.text:
            step8_errors.append("STEP8_TEXT_MUTATED")
        if compute_candidate_content_hash(final_res.candidate) != final_hash:
            step8_errors.append("STEP8_CANDIDATE_HASH_MISMATCH")

        sku_dec = final_res.per_sku_decisions.get(b_line.sku_id)
        if sku_dec is None:
            step8_errors.append("STEP8_MISSING_CHECKED_VERSIONS")
        else:
            checked_sv = (
                sku_dec.get("checked_knowledge_version"),
                sku_dec.get("checked_ocop_version"),
                sku_dec.get("checked_rights_version"),
            )
            expected_sv = (
                fresh_sv.knowledge_version,
                fresh_sv.ocop_version,
                fresh_sv.rights_version,
            )
            if checked_sv != expected_sv:
                step8_errors.append("STEP8_CHECKED_VERSIONS_MISMATCH")

        if step8_errors:
            stages.append(
                FallbackRefreshStageRecord(
                    stage_name="step_8_p05_verification",
                    passed=False,
                    reason_codes=tuple(step8_errors),
                    detail=f"Bước 8 P05 verifier thất bại: {step8_errors}.",
                )
            )
            return _reject(step8_errors, refresh_attempted=True)

        stages.append(
            FallbackRefreshStageRecord(
                stage_name="step_8_p05_verification",
                passed=True,
                detail=f"P05 verifier cấp VERIFIED ({final_res.gate_decision_id}) với hash và checked_versions khớp chặt.",
            )
        )
        return FallbackSelectionOutcome(
            status="REFRESHED_AND_VERIFIED",
            refresh_attempted=True,
            refresh_succeeded=True,
            candidate=final_res.candidate,
            final_candidate_content_hash=final_hash,
            snapshot_versions=fresh_sv,
            gate_decision_id=final_res.gate_decision_id,
            failure_reasons=(),
            audit=FallbackRefreshAudit(
                candidate_id=validated_bound.candidate.candidate_id,
                sku_id=b_line.sku_id,
                baseline_versions=b_line.original_snapshot_versions,
                fresh_versions=fresh_sv,
                stages=tuple(stages),
            ),
            is_playback_completed=False,
        )

    def verify_already_refreshed_candidate(
        self,
        *,
        candidate: SpeechCandidate,
        bound: BoundFallbackCandidate,
        fresh_snapshot: CoherentRuntimeEvidenceSnapshot,
        story_plan: StoryPlan,
        verifier: KnowledgeVerifierPort,
        evaluation_time: datetime,
        topic_independent_turn_authorized: bool = False,
        excluded_normalized_texts: Collection[str] = (),
    ) -> FallbackSelectionOutcome:
        """Tái xác minh tại Checkpoint 3 một fallback đã được làm mới lên phiên bản `fresh_snapshot`."""
        stages: list[FallbackRefreshStageRecord] = []
        eval_ts = _ensure_utc_aware(evaluation_time)
        b_line = bound.baseline

        def _reject(reason_codes: Sequence[str]) -> FallbackSelectionOutcome:
            dedup = tuple(dict.fromkeys(r for r in reason_codes if r.strip())) or ("FALLBACK_REJECTED",)
            return FallbackSelectionOutcome(
                status="REJECTED",
                refresh_attempted=False,
                refresh_succeeded=False,
                candidate=None,
                final_candidate_content_hash=None,
                snapshot_versions=None,
                gate_decision_id=None,
                failure_reasons=dedup,
                audit=FallbackRefreshAudit(
                    candidate_id=candidate.candidate_id,
                    sku_id=b_line.sku_id,
                    baseline_versions=b_line.original_snapshot_versions,
                    fresh_versions=fresh_snapshot.snapshot_versions,
                    stages=tuple(stages),
                ),
                is_playback_completed=False,
            )

        excluded_set = {
            _normalize_fallback_text_key(item)
            for item in excluded_normalized_texts
            if isinstance(item, str) and item.strip()
        }
        if excluded_set and _normalize_fallback_text_key(candidate.text) in excluded_set:
            stages.append(
                FallbackRefreshStageRecord(
                    stage_name="excluded_repetition_filter",
                    passed=False,
                    reason_codes=("EXCLUDED_REPEATED_FALLBACK_TEXT",),
                    detail="Fallback đã phát ở lượt trước nên bị loại ở Checkpoint 3.",
                )
            )
            return _reject(("EXCLUDED_REPEATED_FALLBACK_TEXT",))

        if topic_independent_turn_authorized:
            cov = candidate.proposed_coverage
            if (
                candidate.origin != CandidateOrigin.PREAPPROVED_FALLBACK
                or bool(cov.covered_topic_ids)
                or cov.is_authoritative is not False
            ):
                stages.append(
                    FallbackRefreshStageRecord(
                        stage_name="precheck_topic_independent_auth",
                        passed=False,
                        reason_codes=("TOPIC_INDEPENDENT_TURN_UNAUTHORIZED",),
                        detail="topic_independent_turn_authorized=True bị từ chối do origin/coverage không hợp lệ.",
                    )
                )
                return _reject(("TOPIC_INDEPENDENT_TURN_UNAUTHORIZED",))

        if not verify_fallback_baseline_seal(b_line):
            return _reject(("UNTRUSTED_BASELINE_SEAL",))
        try:
            trusted_fresh = verify_coherent_snapshot_trust(fresh_snapshot, require_process_seal=True)
        except IncoherentEvidenceSnapshotError as exc:
            return _reject((f"UNTRUSTED_FRESH_SNAPSHOT_{exc.code}",))
        if story_plan.approval_status != StoryPlanApprovalStatus.APPROVED:
            return _reject(("STORY_PLAN_NOT_APPROVED",))

        plan_sha = compute_full_e04_story_plan_sha256(story_plan)
        if (
            b_line.tenant_id != story_plan.tenant_id
            or b_line.session_id != story_plan.session_id
            or b_line.plan_id != story_plan.plan_id
            or b_line.plan_revision != story_plan.plan_revision
            or b_line.approved_plan_sha256 != plan_sha
            or trusted_fresh.tenant_id != b_line.tenant_id
            or trusted_fresh.sku_id != b_line.sku_id
        ):
            return _reject(("PLAN_OR_SCOPE_MISMATCH",))
        if not trusted_fresh.view.is_eligible:
            return _reject(("SKU_INELIGIBLE", *trusted_fresh.view.ineligible_reasons))

        if (
            candidate.origin != CandidateOrigin.PREAPPROVED_FALLBACK
            or candidate.scope_mode != TargetScopeMode.SINGLE_SKU
            or len(candidate.sku_refs) != 1
            or len(candidate.sku_bindings) != 1
            or candidate.candidate_id != b_line.candidate_id
            or candidate.tenant_id != b_line.tenant_id
            or candidate.session_id != b_line.session_id
            or candidate.session_epoch != b_line.session_epoch
            or candidate.sku_refs[0] != b_line.sku_id
            or candidate.sku_bindings[0].sku_id != b_line.sku_id
            or _text_bytes_sha256(candidate.text) != b_line.original_spoken_text_sha256
            or tuple(dict.fromkeys(candidate.sku_bindings[0].cited_evidence_ids)) != b_line.cited_evidence_ids
        ):
            return _reject(("REFRESHED_CANDIDATE_INVARIANT_MISMATCH",))

        cand_binding = candidate.sku_bindings[0]
        cand_versions = SnapshotVersions(
            knowledge_version=cand_binding.knowledge_version,
            ocop_version=cand_binding.ocop_version,
            rights_version=cand_binding.rights_version,
        )
        if cand_versions != trusted_fresh.snapshot_versions:
            return _reject(("STALE_KNOWLEDGE_VERSION",))

        direct_draft = _reset_candidate_to_draft(candidate)
        direct_res: CandidateVerificationResult = verifier.verify_candidate(direct_draft, verified_at=eval_ts)
        if direct_res.status != CandidateVerificationStatus.VERIFIED:
            return _reject(direct_res.reasons or ("DIRECT_VERIFY_REJECTED",))

        gates_ok, gate_reasons, gate_details = self._run_t03_t04_hygiene_attribution_gates(
            candidate=direct_res.candidate,
            baseline=b_line,
            fresh_snapshot=trusted_fresh,
            story_plan=story_plan,
            evaluation_time=eval_ts,
            topic_independent_turn_authorized=topic_independent_turn_authorized,
        )
        actual_hash = compute_candidate_content_hash(direct_res.candidate)
        expected_refreshed_hash = compute_candidate_content_hash(_reset_candidate_to_draft(candidate))
        if (
            not direct_res.candidate.is_ready_for_tts()
            or _text_bytes_sha256(direct_res.candidate.text) != b_line.original_spoken_text_sha256
            or actual_hash != expected_refreshed_hash
        ):
            gates_ok = False
            gate_reasons.append("DIRECT_CANDIDATE_HASH_OR_STATE_MISMATCH")
            gate_details.append("Ứng viên sau verify_candidate không khớp hash đã làm mới hoặc chưa sẵn sàng TTS.")

        sku_dec = direct_res.per_sku_decisions.get(b_line.sku_id)
        if sku_dec is None:
            gates_ok = False
            gate_reasons.append("DIRECT_MISSING_CHECKED_VERSIONS")
            gate_details.append(f"P05 verify_candidate thiếu per_sku_decisions cho '{b_line.sku_id}'.")
        else:
            checked_sv = (
                sku_dec.get("checked_knowledge_version"),
                sku_dec.get("checked_ocop_version"),
                sku_dec.get("checked_rights_version"),
            )
            expected_sv = (
                trusted_fresh.snapshot_versions.knowledge_version,
                trusted_fresh.snapshot_versions.ocop_version,
                trusted_fresh.snapshot_versions.rights_version,
            )
            if checked_sv != expected_sv:
                gates_ok = False
                gate_reasons.append("DIRECT_CHECKED_VERSIONS_MISMATCH")
                gate_details.append(f"Phiên bản kiểm định P05 ({checked_sv}) lệch fresh_snapshot ({expected_sv}).")

        citation_errors, delta_codes = self._run_step3_and_step4_checks(
            baseline=b_line,
            fresh_snapshot=trusted_fresh,
            eval_ts=eval_ts,
        )
        if citation_errors:
            gates_ok = False
            gate_reasons.extend(citation_errors)
            gate_details.append(f"Lỗi trích dẫn/hiệu lực: {citation_errors}.")
        if delta_codes:
            gates_ok = False
            gate_reasons.extend(delta_codes)
            gate_details.append(f"Phát hiện thay đổi vật chất so với baseline: {delta_codes}.")

        stages.append(
            FallbackRefreshStageRecord(
                stage_name="direct_verification_and_guards",
                passed=gates_ok,
                reason_codes=tuple(gate_reasons),
                detail="Tái xác minh fallback đã làm mới đạt toàn bộ gate."
                if gates_ok
                else "; ".join(gate_details),
            )
        )
        if not gates_ok:
            return _reject(gate_reasons)

        return FallbackSelectionOutcome(
            status="VERIFIED_DIRECT",
            refresh_attempted=False,
            refresh_succeeded=False,
            candidate=direct_res.candidate,
            final_candidate_content_hash=actual_hash,
            snapshot_versions=trusted_fresh.snapshot_versions,
            gate_decision_id=direct_res.gate_decision_id,
            failure_reasons=(),
            audit=FallbackRefreshAudit(
                candidate_id=candidate.candidate_id,
                sku_id=b_line.sku_id,
                baseline_versions=b_line.original_snapshot_versions,
                fresh_versions=trusted_fresh.snapshot_versions,
                stages=tuple(stages),
            ),
            is_playback_completed=False,
        )

    def select_or_refresh_fallback(
        self,
        bound_candidates: Sequence[BoundFallbackCandidate],
        *,
        fresh_snapshot: CoherentRuntimeEvidenceSnapshot,
        story_plan: StoryPlan,
        verifier: KnowledgeVerifierPort,
        evaluation_time: datetime,
        evidence_bridge: Optional[TrustedRuntimeEvidencePort] = None,
        topic_independent_turn_authorized: bool = False,
        excluded_normalized_texts: Collection[str] = (),
        max_refresh_attempts: Optional[int] = None,
    ) -> FallbackSelectionOutcome:
        """Chọn câu dự phòng hợp lệ đầu tiên hoặc thực thi làm mới 8 bước `OD-E04-02` theo thứ tự ưu tiên."""
        if max_refresh_attempts is not None and (
            isinstance(max_refresh_attempts, bool)
            or not isinstance(max_refresh_attempts, int)
            or max_refresh_attempts < 0
        ):
            raise ValueError("max_refresh_attempts phải là số nguyên không âm.")

        excluded_set = {
            _normalize_fallback_text_key(item)
            for item in excluded_normalized_texts
            if isinstance(item, str) and item.strip()
        }

        if not bound_candidates:
            return FallbackSelectionOutcome(
                status="REJECTED",
                refresh_attempted=False,
                refresh_succeeded=False,
                candidate=None,
                final_candidate_content_hash=None,
                snapshot_versions=None,
                gate_decision_id=None,
                failure_reasons=("NO_FALLBACK_CANDIDATES",),
                audit=FallbackRefreshAudit(
                    candidate_id="none",
                    sku_id=fresh_snapshot.sku_id,
                    baseline_versions=fresh_snapshot.snapshot_versions,
                    fresh_versions=fresh_snapshot.snapshot_versions,
                    stages=(
                        FallbackRefreshStageRecord(
                            stage_name="select_or_refresh_fallback",
                            passed=False,
                            reason_codes=("NO_FALLBACK_CANDIDATES",),
                            detail="Danh sách bound_candidates rỗng.",
                        ),
                    ),
                ),
                is_playback_completed=False,
            )

        any_refresh_attempted = False
        refresh_attempts_used = 0
        collected_reasons: list[str] = []
        last_outcome: Optional[FallbackSelectionOutcome] = None

        for bound in bound_candidates:
            if excluded_set and _normalize_fallback_text_key(bound.candidate.text) in excluded_set:
                collected_reasons.append("EXCLUDED_REPEATED_FALLBACK_TEXT")
                continue

            allow_refresh = (
                max_refresh_attempts is None or refresh_attempts_used < max_refresh_attempts
            )
            outcome = self._evaluate_single_candidate(
                bound,
                fresh_snapshot=fresh_snapshot,
                story_plan=story_plan,
                verifier=verifier,
                evaluation_time=evaluation_time,
                evidence_bridge=evidence_bridge,
                topic_independent_turn_authorized=topic_independent_turn_authorized,
                allow_refresh=allow_refresh,
            )
            if outcome.refresh_attempted:
                any_refresh_attempted = True
                refresh_attempts_used += 1
            if outcome.status in ("VERIFIED_DIRECT", "REFRESHED_AND_VERIFIED"):
                return outcome
            last_outcome = outcome
            collected_reasons.extend(outcome.failure_reasons)

        if last_outcome is not None:
            dedup_reasons = tuple(dict.fromkeys(collected_reasons)) or last_outcome.failure_reasons
            return FallbackSelectionOutcome(
                status="REJECTED",
                refresh_attempted=any_refresh_attempted,
                refresh_succeeded=False,
                candidate=None,
                final_candidate_content_hash=None,
                snapshot_versions=None,
                gate_decision_id=None,
                failure_reasons=dedup_reasons,
                audit=last_outcome.audit,
                is_playback_completed=False,
            )

        return FallbackSelectionOutcome(
            status="REJECTED",
            refresh_attempted=False,
            refresh_succeeded=False,
            candidate=None,
            final_candidate_content_hash=None,
            snapshot_versions=None,
            gate_decision_id=None,
            failure_reasons=tuple(dict.fromkeys(collected_reasons)) or ("ALL_FALLBACK_CANDIDATES_EXCLUDED",),
            audit=FallbackRefreshAudit(
                candidate_id=bound_candidates[0].candidate.candidate_id,
                sku_id=fresh_snapshot.sku_id,
                baseline_versions=bound_candidates[0].baseline.original_snapshot_versions,
                fresh_versions=fresh_snapshot.snapshot_versions,
                stages=(
                    FallbackRefreshStageRecord(
                        stage_name="excluded_repetition_filter",
                        passed=False,
                        reason_codes=("ALL_FALLBACK_CANDIDATES_EXCLUDED",),
                        detail="Toàn bộ ứng viên dự phòng đều nằm trong excluded_normalized_texts.",
                    ),
                ),
            ),
            is_playback_completed=False,
        )


__all__ = [
    "BoundFallbackCandidate",
    "FallbackMaterialBaseline",
    "FallbackRefreshAudit",
    "FallbackRefreshService",
    "FallbackRefreshStageRecord",
    "FallbackSelectionOutcome",
    "verify_fallback_baseline_seal",
]
