"""Bộ điều phối tái lập kế hoạch có giới hạn hai tầng (`BoundedReplanner`, `E04-T05`).

1. File này giải quyết vấn đề gì?
   Giải tỏa bế tắc vòng lặp khi chủ đề bị chặn xuyên lượt (`L1 tactical in-plan replan`) và leo
   thang đề xuất chỉnh sửa cấp cố vấn (`L2 StoryReplanProposal` ở trạng thái `DRAFT`/`REVIEW_REQUIRED`)
   khi hết quyền/ngân sách/phương án thay thế, đồng thời chặn spam đề xuất trùng lặp xuyên tiến trình
   và ngăn vòng lặp vô hạn khi toàn bộ chủ đề kẹt cửa sổ `W`.
2. Trách nhiệm chính của module là gì?
   - Tính chữ ký tất định xuyên tiến trình `compute_proposal_signature` (`e04-t05-psig-v1`, 8 thành phần
     với danh sách đầy đủ toàn bộ lý do chặn của từng chủ đề) và kiểm định `ProposalHistoryRecord`/
     `ProposalHistorySnapshot`.
   - Tính `compute_stall_fingerprint` phi thời gian/phi bộ đếm thử lượt và giới hạn tối đa
     `MAX_STALL_REVALIDATIONS_PER_STATE = 1` lần tái kiểm định khi gặp all-topic novelty stall.
   - Thực thi `BoundedReplanner.decide()` thuần tất định (0 LLM/network, không đột biến state)
     bao gồm `GA-FIX-09..13`, tách rạch ròi `CLEAN_SKU_EXHAUSTED` với `BLOCKED_INCOMPLETE_NON_CLEAN`.
3. Module này liên kết với các thành phần nào?
   Tiêu thụ `BlockedTopicRegistry`, `BlockedTopicLedgerSnapshot`, `AckGroundedHistorySnapshot`,
   `RevalidationContext` từ `p06.planning.blocked_topic_registry`; `TopicCoverageSnapshot` từ
   `p06.memory.topic_coverage`; và DTO chuẩn từ `p06.schemas.resilience`, `p06.schemas.story`,
   `p06.schemas.events`.
4. Input và output chính là gì?
   Input là `ReplanSelectionRequest` (kế hoạch `APPROVED`, `StoryCheckpoint`, `BlockedTopicLedgerSnapshot`,
   `ProposalHistorySnapshot`, `TurnBudgetState`, `StallEvaluationState`, v.v.);
   Output là `ReplanDecision` bất biến chứa loại quyết định, chủ đề chọn (nếu có), ý định kế toán
   tín dụng replan, `StoryReplanProposal` mới (nếu leo thang không trùng) và `DegradationSignal`.
5. Có những constraints hoặc invariants quan trọng nào?
   - Không gọi LLM/mạng, không sửa `StoryPlan`, `active_sku_id` (`I-04`), hay `TurnBudgetState`.
   - Không dùng `hash()` nội tại Python, timestamp hay random ID trong chữ ký/stall fingerprint.
   - Không phát `FALLBACK_USED`, `REPLAN_L1_APPLIED` hay `TRANSIENT_RECOVERED` trước khi thực thi runtime.
   - Toàn bộ model Pydantic v2 dùng `frozen=True`, `extra="forbid"`, `revalidate_instances="always"`,
     không chứa container khả biến trần (`list`/`dict`/`set`) và không dùng `model_copy`.
"""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Mapping, Set as AbstractSet
from enum import Enum
from typing import Any, Final, Literal, Optional, TypeVar

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from p06.memory.topic_coverage import TopicCoverageSnapshot
from p06.planning.blocked_topic_registry import (
    REASON_PRIORITY,
    AckGroundedHistorySnapshot,
    BlockedTopicLedgerEntry,
    BlockedTopicLedgerSnapshot,
    BlockedTopicRegistry,
    RevalidationContext,
)
from p06.schemas.events import StoryCheckpoint
from p06.schemas.primitives import (
    CONTRACT_VERSION,
    RESEARCH_MOCK_CONTRACT_MATURITY,
    ContractVersion,
    NonBlankStr,
    OptionalNonBlankStr,
    Sha256HexStr,
    StrictAwareDatetime,
    StrictNonNegInt,
    StrictPositiveInt,
)
from p06.schemas.resilience import (
    DegradationSignal,
    DegradationType,
    ReplanTier,
    SnapshotVersions,
    StoryReplanProposal,
    TopicBlockReason,
    TurnBudgetState,
)
from p06.schemas.story import StoryArc, StoryPlan, StoryPlanApprovalStatus, StoryTopic

PROPOSAL_SIGNATURE_FORMAT_VERSION: Final[str] = "e04-t05-psig-v1"
MAX_STALL_REVALIDATIONS_PER_STATE: Final[int] = 1

_ModelT = TypeVar("_ModelT", bound=BaseModel)


# ---------------------------------------------------------------------------
# Internal Helpers (Canonical JSON SHA-256, Deep Revalidation, SKU Scoping)
# ---------------------------------------------------------------------------


def _canonical_json_dumps(obj: Any) -> str:
    """Tuần tự hóa JSON chuẩn tắc (khóa sắp thứ tự, không khoảng trắng thừa) phục vụ băm tất định."""
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _canonical_json_sha256(obj: Any) -> str:
    """Tính mã băm SHA-256 hex 64 ký tự từ JSON chuẩn tắc, ổn định giữa mọi tiến trình/`PYTHONHASHSEED`."""
    return hashlib.sha256(_canonical_json_dumps(obj).encode("utf-8")).hexdigest()


def _normalize_value_for_revalidation(value: Any) -> Any:
    """Chuẩn hóa đệ quy `BaseModel` và container để tái kiểm định bất biến sâu."""
    if isinstance(value, BaseModel):
        return copy.deepcopy(value.model_dump())
    if isinstance(value, list):
        return [_normalize_value_for_revalidation(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_normalize_value_for_revalidation(item) for item in value)
    if isinstance(value, set):
        return {_normalize_value_for_revalidation(item) for item in value}
    if isinstance(value, frozenset):
        return frozenset(_normalize_value_for_revalidation(item) for item in value)
    if isinstance(value, Mapping):
        return {
            _normalize_value_for_revalidation(k): _normalize_value_for_revalidation(v)
            for k, v in value.items()
        }
    return copy.deepcopy(value)


def _deep_revalidate(instance: _ModelT) -> _ModelT:
    """Tái kiểm định đối tượng Pydantic v2 qua `model_validate` để chặn bypass `model_construct`."""
    for field_name, field_val in vars(instance).items():
        if isinstance(field_val, (list, set, dict)):
            if not isinstance(instance, (StoryPlan, StoryArc, StoryTopic)):
                raise ValueError(
                    f"{type(instance).__name__}.{field_name} chứa container khả biến ({type(field_val).__name__}); "
                    "nghi ngờ bypass qua model_construct."
                )
    return type(instance).model_validate(_normalize_value_for_revalidation(instance))


def _ordered_sku_topics(story_plan: StoryPlan, active_sku_id: str) -> tuple[tuple[StoryArc, StoryTopic], ...]:
    """Lấy danh sách có thứ tự các `(StoryArc, StoryTopic)` gắn tường minh với `active_sku_id`.

    Lý do thiết kế: Chủ đề toàn cục không gắn SKU (`arc.sku_id is None and topic.sku_id is None`)
    tuyệt đối không được coi là wildcard thỏa mãn độ phủ hay thay thế cho SKU mục tiêu (`GA-FIX-13`).
    """
    ordered_arcs = sorted(story_plan.arcs, key=lambda arc: arc.position)
    pairs: list[tuple[StoryArc, StoryTopic]] = []
    for arc in ordered_arcs:
        for topic in arc.topics:
            if topic.sku_id is not None:
                if topic.sku_id == active_sku_id:
                    pairs.append((arc, topic))
            elif arc.sku_id == active_sku_id:
                pairs.append((arc, topic))
    return tuple(pairs)


def _compute_following_cursor(
    chosen_pair: tuple[StoryArc, StoryTopic],
    ordered_unblocked: list[tuple[StoryArc, StoryTopic]],
) -> tuple[Optional[str], Optional[str]]:
    """Tính gợi ý `(next_topic_id, next_arc_id)` sau chủ đề vừa chọn theo thứ tự ưu tiên."""
    prioritized = [p for p in ordered_unblocked if p[1].is_mandatory] + [
        p for p in ordered_unblocked if not p[1].is_mandatory
    ]
    chosen_plan_idx = ordered_unblocked.index(chosen_pair)
    remaining_after = [p for p in prioritized if p[1].topic_id != chosen_pair[1].topic_id]
    if not remaining_after:
        return None, None
    plan_index_by_tid = {p[1].topic_id: idx for idx, p in enumerate(ordered_unblocked)}
    following = [p for p in remaining_after if plan_index_by_tid[p[1].topic_id] > chosen_plan_idx]
    next_arc, next_topic = following[0] if following else remaining_after[0]
    return next_topic.topic_id, next_arc.arc_id


# ---------------------------------------------------------------------------
# Proposal Signature & History Contracts (T05-REQ-04, GA-FIX-11)
# ---------------------------------------------------------------------------


class ProposalSignaturePayload(BaseModel):
    """Tải trọng 8 thành phần chuẩn hóa để băm chữ ký chống trùng `StoryReplanProposal`.

    Lưu ý bất biến: Thành phần thứ 7 (`full_blocking_reasons_by_topic`) lưu TOÀN BỘ tập lý do chặn
    đã sắp thứ tự cho từng chủ đề (không nén mất nguyên nhân thứ cấp như phép chiếu chính).
    """

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    signature_format_version: Literal["e04-t05-psig-v1"] = PROPOSAL_SIGNATURE_FORMAT_VERSION
    tenant_id: NonBlankStr
    session_id: NonBlankStr
    plan_id: NonBlankStr
    base_plan_revision: StrictPositiveInt
    active_sku_id: NonBlankStr
    affected_mandatory_topic_ids: tuple[NonBlankStr, ...] = ()
    full_blocking_reasons_by_topic: tuple[tuple[NonBlankStr, tuple[TopicBlockReason, ...]], ...] = ()
    conflict_finding_ids: tuple[NonBlankStr, ...] = ()

    @model_validator(mode="after")
    def validate_canonical_ordering(self) -> ProposalSignaturePayload:
        """Bảo đảm các tập hợp đầu vào đều bất biến, duy nhất và đã sắp thứ tự chuẩn tắc."""
        if (
            not isinstance(self.affected_mandatory_topic_ids, tuple)
            or not isinstance(self.full_blocking_reasons_by_topic, tuple)
            or not isinstance(self.conflict_finding_ids, tuple)
        ):
            raise ValueError("ProposalSignaturePayload chứa container không bất biến.")

        if tuple(sorted(set(self.affected_mandatory_topic_ids))) != self.affected_mandatory_topic_ids:
            raise ValueError(
                "affected_mandatory_topic_ids phải là tuple duy nhất và sắp thứ tự tăng dần."
            )
        if tuple(sorted(set(self.conflict_finding_ids))) != self.conflict_finding_ids:
            raise ValueError(
                "conflict_finding_ids phải là tuple duy nhất và sắp thứ tự tăng dần."
            )

        topic_ids: list[str] = []
        for item in self.full_blocking_reasons_by_topic:
            if not isinstance(item, tuple) or len(item) != 2:
                raise ValueError("Mỗi phần tử full_blocking_reasons_by_topic phải là cặp (topic_id, reasons).")
            tid, reasons = item
            if not isinstance(reasons, tuple) or not reasons:
                raise ValueError(f"Chủ đề '{tid}' trong full_blocking_reasons_by_topic phải có >= 1 reason dạng tuple.")
            expected_reasons = tuple(sorted(set(reasons), key=lambda r: r.value))
            if expected_reasons != reasons:
                raise ValueError(
                    f"Danh sách reasons cho chủ đề '{tid}' phải duy nhất và sắp thứ tự tăng dần theo tên enum."
                )
            topic_ids.append(tid)

        if tuple(sorted(set(topic_ids))) != tuple(topic_ids):
            raise ValueError(
                "Khóa topic_id trong full_blocking_reasons_by_topic phải duy nhất và sắp thứ tự tăng dần."
            )

        if not (
            self.affected_mandatory_topic_ids
            or self.full_blocking_reasons_by_topic
            or self.conflict_finding_ids
        ):
            raise ValueError(
                "ProposalSignaturePayload phải có ít nhất một chủ đề/lý do chặn hoặc conflict finding."
            )
        return self


def compute_proposal_signature(payload: ProposalSignaturePayload) -> str:
    """Tính SHA-256 64 ký tự tất định cho `ProposalSignaturePayload` (không `hash()`, không timestamp/random)."""
    if not isinstance(payload, ProposalSignaturePayload):
        raise TypeError(
            f"payload phải là ProposalSignaturePayload, nhận được {type(payload).__name__}."
        )
    validated = _deep_revalidate(payload)
    canonical_obj = {
        "signature_format_version": validated.signature_format_version,
        "tenant_id": validated.tenant_id,
        "session_id": validated.session_id,
        "plan_id": validated.plan_id,
        "base_plan_revision": validated.base_plan_revision,
        "active_sku_id": validated.active_sku_id,
        "affected_mandatory_topic_ids": list(validated.affected_mandatory_topic_ids),
        "full_blocking_reasons_by_topic": [
            [tid, [r.value for r in reasons]]
            for tid, reasons in validated.full_blocking_reasons_by_topic
        ],
        "conflict_finding_ids": list(validated.conflict_finding_ids),
    }
    return _canonical_json_sha256(canonical_obj)


class ProposalHistoryRecord(BaseModel):
    """Bản ghi lịch sử L2 ghép cặp `StoryReplanProposal` với `ProposalSignaturePayload` xác thực."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    proposal: StoryReplanProposal
    signature_payload: ProposalSignaturePayload

    @model_validator(mode="after")
    def validate_signature_scope_and_projection(self) -> ProposalHistoryRecord:
        """Kiểm lại chữ ký SHA-256, phạm vi scope 5 chiều và phép chiếu primary `blocking_reason_items`."""
        expected_sig = compute_proposal_signature(self.signature_payload)
        if self.proposal.proposal_signature != expected_sig:
            raise ValueError(
                f"proposal.proposal_signature ('{self.proposal.proposal_signature}') không khớp "
                f"chữ ký tính từ signature_payload ('{expected_sig}')."
            )

        p = self.proposal
        sp = self.signature_payload
        if (
            p.tenant_id != sp.tenant_id
            or p.session_id != sp.session_id
            or p.plan_id != sp.plan_id
            or p.base_plan_revision != sp.base_plan_revision
            or p.active_sku_id != sp.active_sku_id
        ):
            raise ValueError(
                "StoryReplanProposal lệch (tenant_id, session_id, plan_id, base_plan_revision, active_sku_id) "
                "so với signature_payload."
            )

        if tuple(sorted(p.affected_mandatory_topic_ids)) != sp.affected_mandatory_topic_ids:
            raise ValueError(
                "StoryReplanProposal.affected_mandatory_topic_ids không khớp với signature_payload."
            )
        if tuple(sorted(p.conflict_finding_ids)) != sp.conflict_finding_ids:
            raise ValueError(
                "StoryReplanProposal.conflict_finding_ids không khớp với signature_payload."
            )

        expected_primary_map = {
            tid: max(reasons, key=lambda r: (REASON_PRIORITY[r], r.value))
            for tid, reasons in sp.full_blocking_reasons_by_topic
        }
        actual_primary_map = dict(p.blocking_reason_items)
        if actual_primary_map != expected_primary_map:
            raise ValueError(
                "StoryReplanProposal.blocking_reason_items không khớp phép chiếu primary từ full_blocking_reasons_by_topic."
            )
        return self


class ProposalHistorySnapshot(BaseModel):
    """Ảnh chụp bất biến lịch sử đề xuất L2 (`ProposalHistoryRecord`), từ chối danh sách legacy thiếu payload."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    contract_version: ContractVersion = CONTRACT_VERSION
    tenant_id: NonBlankStr
    session_id: NonBlankStr
    plan_id: NonBlankStr
    records: tuple[ProposalHistoryRecord, ...] = ()

    @model_validator(mode="after")
    def validate_history_uniqueness_and_scope(self) -> ProposalHistorySnapshot:
        """Kiểm định tính duy nhất của `proposal_id`, chữ ký và đồng nhất scope."""
        if not isinstance(self.records, tuple):
            raise ValueError("ProposalHistorySnapshot.records phải là tuple bất biến.")

        seen_ids: set[str] = set()
        seen_sigs: set[tuple[int, str, str]] = set()
        for rec in self.records:
            p = rec.proposal
            if (
                p.tenant_id != self.tenant_id
                or p.session_id != self.session_id
                or p.plan_id != self.plan_id
            ):
                raise ValueError(
                    f"ProposalHistoryRecord '{p.proposal_id}' lệch (tenant_id, session_id, plan_id) với ProposalHistorySnapshot."
                )
            if p.proposal_id in seen_ids:
                raise ValueError(f"ProposalHistorySnapshot chứa proposal_id trùng lặp: '{p.proposal_id}'.")
            seen_ids.add(p.proposal_id)

            if p.approval_status == "REVIEW_REQUIRED":
                sig_key = (p.base_plan_revision, p.active_sku_id, p.proposal_signature)
                if sig_key in seen_sigs:
                    raise ValueError(
                        f"ProposalHistorySnapshot chứa proposal_signature trùng lặp tại revision={p.base_plan_revision}, "
                        f"sku='{p.active_sku_id}'."
                    )
                seen_sigs.add(sig_key)
        return self

    def find_matching_proposal(
        self,
        *,
        base_plan_revision: int,
        active_sku_id: str,
        proposal_signature: str,
    ) -> Optional[ProposalHistoryRecord]:
        """Tìm đề xuất L2 `REVIEW_REQUIRED` khớp chữ ký trên cùng revision & SKU (`DRAFT` không triệt tiêu `REVIEW_REQUIRED`)."""
        matches: list[ProposalHistoryRecord] = []
        for rec in self.records:
            p = rec.proposal
            if (
                p.base_plan_revision == base_plan_revision
                and p.active_sku_id == active_sku_id
                and p.proposal_signature == proposal_signature
                and p.approval_status == "REVIEW_REQUIRED"
            ):
                matches.append(rec)
        if len(matches) > 1:
            raise ValueError(
                f"ProposalHistorySnapshot chứa {len(matches)} bản ghi REVIEW_REQUIRED trùng chữ ký "
                f"tại revision={base_plan_revision}, sku='{active_sku_id}'."
            )
        return _deep_revalidate(matches[0]) if matches else None

    def with_record(self, record: ProposalHistoryRecord) -> ProposalHistorySnapshot:
        """Tạo bản sao `ProposalHistorySnapshot` mới bổ sung `record` qua `model_validate`."""
        validated_rec = _deep_revalidate(record)
        payload = copy.deepcopy(self.model_dump())
        payload["records"] = [*payload["records"], _normalize_value_for_revalidation(validated_rec)]
        return ProposalHistorySnapshot.model_validate(payload)


# ---------------------------------------------------------------------------
# Bounded Stall Revalidation Contracts (GA-FIX-12, T05-REQ-03)
# ---------------------------------------------------------------------------


def compute_stall_fingerprint(
    *,
    tenant_id: str,
    session_id: str,
    plan_id: str,
    plan_revision: int,
    active_sku_id: str,
    completed_topic_ids: AbstractSet[str],
    ack_history: Optional[AckGroundedHistorySnapshot],
    ledger_snapshot: BlockedTopicLedgerSnapshot,
    current_snapshot_versions: Optional[SnapshotVersions] = None,
    has_cooldown_eligible_transient: bool = False,
) -> str:
    """Tính dấu vân tay trạng thái bế tắc (`stall_fingerprint`) tất định, không timestamp/random/attempt_turn.

    Lý do thiết kế: Việc loại bỏ `attempted_turn_index`, dấu thời gian và ID ngẫu nhiên bảo đảm
    khi chưa có bất kỳ `PlaybackCompleted` ACK mới hay thay đổi ledger/version nào, các lượt lặp
    kế tiếp cho cùng `stall_fingerprint` và chỉ được phép gọi `registry.revalidate()` tối đa 1 lần.
    """
    validated_ledger = _deep_revalidate(ledger_snapshot)
    validated_ack = _deep_revalidate(ack_history) if ack_history is not None else None

    sku_entries_payload = []
    for entry in sorted(validated_ledger.entries, key=lambda e: e.block_key.as_scope_tuple()):
        if entry.block_key.sku_id != active_sku_id or entry.block_key.plan_revision != plan_revision:
            continue
        causes_payload = []
        for cause in sorted(entry.causes, key=lambda c: c.reason.value):
            causes_payload.append(
                {
                    "reason": cause.reason.value,
                    "blocking_playback_seq_indices": list(cause.blocking_playback_seq_indices),
                    "snapshot_versions": (
                        cause.snapshot_versions.model_dump(mode="json")
                        if cause.snapshot_versions is not None
                        else None
                    ),
                    "conflict_findings": [
                        {
                            "finding_id": cf.finding_id,
                            "sv": cf.snapshot_versions.model_dump(mode="json"),
                        }
                        for cf in cause.conflict_findings
                    ],
                }
            )
        sku_entries_payload.append(
            {
                "topic_id": entry.block_key.topic_id,
                "topic_fp": entry.topic_content_fingerprint,
                "causes": causes_payload,
            }
        )

    payload = {
        "tenant_id": tenant_id.strip(),
        "session_id": session_id.strip(),
        "plan_id": plan_id.strip(),
        "plan_revision": plan_revision,
        "active_sku_id": active_sku_id.strip(),
        "completed_topic_ids": sorted(t.strip() for t in completed_topic_ids if t.strip()),
        "ack_total_completed_playbacks": (
            validated_ack.total_completed_playbacks if validated_ack is not None else None
        ),
        "ack_window_size": validated_ack.window_size if validated_ack is not None else None,
        "sku_entries": sku_entries_payload,
        "current_snapshot_versions": (
            current_snapshot_versions.model_dump(mode="json")
            if current_snapshot_versions is not None
            else None
        ),
        "has_cooldown_eligible_transient": bool(has_cooldown_eligible_transient),
    }
    return _canonical_json_sha256(payload)


class StallEvaluationState(BaseModel):
    """Trạng thái bất biến giới hạn số lần tái kiểm định khi gặp all-topic novelty stall (`GA-FIX-12`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    tenant_id: NonBlankStr
    session_id: NonBlankStr
    plan_id: NonBlankStr
    plan_revision: StrictPositiveInt
    active_sku_id: NonBlankStr
    last_stall_fingerprint: Optional[Sha256HexStr] = None
    seen_stall_counts: tuple[tuple[Sha256HexStr, StrictPositiveInt], ...] = ()

    @model_validator(mode="after")
    def validate_stall_bounds(self) -> StallEvaluationState:
        """Bảo đảm không `stall_fingerprint` nào vượt quá `MAX_STALL_REVALIDATIONS_PER_STATE`."""
        if not isinstance(self.seen_stall_counts, tuple):
            raise ValueError("StallEvaluationState.seen_stall_counts phải là tuple bất biến.")
        seen_fps: set[str] = set()
        for fp, count in self.seen_stall_counts:
            if fp in seen_fps:
                raise ValueError(f"seen_stall_counts chứa stall_fingerprint trùng lặp: '{fp}'.")
            seen_fps.add(fp)
            if count > MAX_STALL_REVALIDATIONS_PER_STATE:
                raise ValueError(
                    f"Số lần revalidate ({count}) cho stall_fingerprint '{fp}' vượt quá trần "
                    f"MAX_STALL_REVALIDATIONS_PER_STATE ({MAX_STALL_REVALIDATIONS_PER_STATE})."
                )
        if self.last_stall_fingerprint is not None and self.last_stall_fingerprint not in seen_fps:
            raise ValueError(
                "last_stall_fingerprint phải tồn tại trong seen_stall_counts."
            )
        return self

    def revalidation_count_for(self, stall_fingerprint: str) -> int:
        """Trả về số lần đã gọi `registry.revalidate()` cho `stall_fingerprint` này."""
        for fp, count in self.seen_stall_counts:
            if fp == stall_fingerprint:
                return count
        return 0

    def can_revalidate(self, stall_fingerprint: str) -> bool:
        """Kiểm tra có được phép tái kiểm định cho `stall_fingerprint` này hay không (`< 1`)."""
        return self.revalidation_count_for(stall_fingerprint) < MAX_STALL_REVALIDATIONS_PER_STATE

    def with_recorded_revalidation(self, stall_fingerprint: str) -> StallEvaluationState:
        """Ghi nhận 1 lần tái kiểm định cho `stall_fingerprint` qua `model_validate`."""
        counts_map = dict(self.seen_stall_counts)
        next_count = counts_map.get(stall_fingerprint, 0) + 1
        counts_map[stall_fingerprint] = next_count
        sorted_pairs = tuple(sorted(counts_map.items(), key=lambda item: item[0]))
        return StallEvaluationState.model_validate(
            {
                "tenant_id": self.tenant_id,
                "session_id": self.session_id,
                "plan_id": self.plan_id,
                "plan_revision": self.plan_revision,
                "active_sku_id": self.active_sku_id,
                "last_stall_fingerprint": stall_fingerprint,
                "seen_stall_counts": sorted_pairs,
            }
        )


# ---------------------------------------------------------------------------
# BoundedReplanner Request / Decision / Accounting Contracts
# ---------------------------------------------------------------------------


class ReplanDecisionKind(str, Enum):
    """Phân loại kết cục điều phối của `BoundedReplanner` (tách biệt rành mạch L1, L2 và Safe Abort)."""

    CONTINUE_NATURAL = "CONTINUE_NATURAL"
    L1_TACTICAL_REPLAN = "L1_TACTICAL_REPLAN"
    CLEAN_SKU_EXHAUSTED = "CLEAN_SKU_EXHAUSTED"
    BLOCKED_INCOMPLETE_NON_CLEAN = "BLOCKED_INCOMPLETE_NON_CLEAN"
    ESCALATE_L2_SKU_INELIGIBLE = "ESCALATE_L2_SKU_INELIGIBLE"
    ESCALATE_L2_POLICY_DENIED = "ESCALATE_L2_POLICY_DENIED"
    ESCALATE_L2_BUDGET_EXHAUSTED = "ESCALATE_L2_BUDGET_EXHAUSTED"
    ESCALATE_L2_NO_L1_ALTERNATIVE = "ESCALATE_L2_NO_L1_ALTERNATIVE"
    INFRA_ABORT_ADVISORY = "INFRA_ABORT_ADVISORY"
    FAIL_CLOSED_UNCERTAIN = "FAIL_CLOSED_UNCERTAIN"


class ReplanTransitionAccountingIntent(BaseModel):
    """Ý định kế toán tín dụng chuyển hướng L1 (không tự đột biến `TurnBudgetState`, `GA-FIX-09`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    transition_id: NonBlankStr
    from_topic_id: NonBlankStr
    to_topic_id: NonBlankStr
    consume_replan_credit: StrictBool
    already_accounted: StrictBool = False
    idempotency_key: OptionalNonBlankStr = None

    @model_validator(mode="after")
    def validate_accounting_consistency(self) -> ReplanTransitionAccountingIntent:
        """Bảo đảm `already_accounted=True` không bao giờ đòi trừ thêm tín dụng replan."""
        if self.already_accounted and self.consume_replan_credit:
            raise ValueError(
                "Khi already_accounted=True thì consume_replan_credit bắt buộc phải là False."
            )
        return self


class ReplanSelectionRequest(BaseModel):
    """Đầu vào bất biến cho `BoundedReplanner.decide()`."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    story_plan: StoryPlan
    checkpoint: StoryCheckpoint
    active_sku_id: NonBlankStr
    turn_id: NonBlankStr
    attempted_turn_index: StrictNonNegInt
    evaluated_at: StrictAwareDatetime
    completed_topic_ids: frozenset[NonBlankStr] = Field(default_factory=frozenset)
    topic_coverage: Optional[TopicCoverageSnapshot] = None
    min_chunks_per_topic: StrictPositiveInt = 1
    ledger_snapshot: BlockedTopicLedgerSnapshot
    proposal_history: ProposalHistorySnapshot
    budget_state: TurnBudgetState
    ack_history: Optional[AckGroundedHistorySnapshot] = None
    stall_state: Optional[StallEvaluationState] = None
    revalidation_context: Optional[RevalidationContext] = None
    sku_is_eligible: StrictBool = True
    infra_abort_threshold_reached: StrictBool = False
    is_replan_attempt: StrictBool = False
    transition_id: OptionalNonBlankStr = None
    already_accounted_transition_ids: frozenset[NonBlankStr] = Field(default_factory=frozenset)
    already_accounted_transition_pairs: tuple[tuple[NonBlankStr, NonBlankStr, NonBlankStr], ...] = ()
    current_snapshot_versions: Optional[SnapshotVersions] = None


class ReplanDecision(BaseModel):
    """Kết quả quyết định bất biến của `BoundedReplanner` (chỉ cố vấn/đề xuất, không tự đột biến state)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    decision_kind: ReplanDecisionKind
    replan_tier: ReplanTier
    should_terminate: StrictBool
    selected_arc_id: OptionalNonBlankStr = None
    selected_topic: Optional[StoryTopic] = None
    next_topic_id_after_selection: OptionalNonBlankStr = None
    next_arc_id_after_selection: OptionalNonBlankStr = None
    accounting_intent: Optional[ReplanTransitionAccountingIntent] = None
    new_proposal: Optional[StoryReplanProposal] = None
    suppressed_duplicate_proposal: StrictBool = False
    existing_proposal_id: OptionalNonBlankStr = None
    degradation_signals: tuple[DegradationSignal, ...] = ()
    recommended_fallback: StrictBool = False
    blocked_incomplete_topic_ids: tuple[NonBlankStr, ...] = ()
    stall_fingerprint: Optional[Sha256HexStr] = None
    stall_revalidation_executed: StrictBool = False
    stall_revalidation_suppressed: StrictBool = False
    updated_ledger_snapshot: BlockedTopicLedgerSnapshot
    updated_proposal_history: ProposalHistorySnapshot
    updated_stall_state: Optional[StallEvaluationState] = None
    details: NonBlankStr

    @model_validator(mode="after")
    def validate_decision_invariants(self) -> ReplanDecision:
        """Kiểm định tính nhất quán giữa `decision_kind`, chọn chủ đề, L2 proposal và signals (`GA-FIX-10`)."""
        if self.suppressed_duplicate_proposal and self.existing_proposal_id is None:
            raise ValueError(
                "Khi suppressed_duplicate_proposal=True, bắt buộc phải có existing_proposal_id thật."
            )
        if self.suppressed_duplicate_proposal and self.new_proposal is not None:
            raise ValueError(
                "Không được vừa suppressed_duplicate_proposal=True vừa phát hành new_proposal."
            )

        # Cấm tuyệt đối các tín hiệu runtime chưa xảy ra trong BoundedReplanner (`GA-FIX-10`).
        forbidden_types = {
            DegradationType.FALLBACK_USED,
            DegradationType.REPLAN_L1_APPLIED,
            DegradationType.TRANSIENT_RECOVERED,
        }
        for sig in self.degradation_signals:
            if sig.degradation_type in forbidden_types:
                raise ValueError(
                    f"BoundedReplanner tuyệt đối không được phát DegradationSignal({sig.degradation_type.value}) "
                    "trước khi thực thi runtime (`GA-FIX-10`)."
                )

        if self.decision_kind in {
            ReplanDecisionKind.CONTINUE_NATURAL,
            ReplanDecisionKind.L1_TACTICAL_REPLAN,
        }:
            if self.should_terminate:
                raise ValueError(f"{self.decision_kind.value} không được đặt should_terminate=True.")
            if self.selected_topic is None or self.selected_arc_id is None:
                raise ValueError(f"{self.decision_kind.value} bắt buộc có selected_arc_id và selected_topic.")
            if self.decision_kind == ReplanDecisionKind.L1_TACTICAL_REPLAN:
                if self.replan_tier != ReplanTier.TACTICAL_IN_PLAN_REPLAN:
                    raise ValueError("L1_TACTICAL_REPLAN phải dùng replan_tier=TACTICAL_IN_PLAN_REPLAN.")
                if self.accounting_intent is None:
                    raise ValueError("L1_TACTICAL_REPLAN bắt buộc phải có accounting_intent.")
        else:
            if self.selected_topic is not None or self.selected_arc_id is not None:
                raise ValueError(f"{self.decision_kind.value} không được chọn selected_topic.")

        return self


# ---------------------------------------------------------------------------
# BoundedReplanner Core Logic
# ---------------------------------------------------------------------------


class BoundedReplanner:
    """Bộ điều phối chọn chủ đề L1 và leo thang L2 tất định, không dùng LLM và không đột biến state."""

    @staticmethod
    def decide(
        request: ReplanSelectionRequest,
        *,
        registry: Optional[BlockedTopicRegistry] = None,
    ) -> ReplanDecision:
        """Xác định tất định hành động L1/L2/Exhaustion/Abort cho lượt hiện hành.

        Args:
            request: Toàn bộ ngữ cảnh bất biến của lượt cần điều phối.
            registry: Sổ đăng ký `BlockedTopicRegistry` đang giữ trong bộ nhớ (tùy chọn);
                nếu cung cấp và gặp all-topic novelty stall lần đầu, tối đa 1 lần gọi
                `registry.revalidate(...)` sẽ được thực thi cho mỗi `stall_fingerprint`.

        Returns:
            ReplanDecision: Quyết định bất biến kèm ý định kế toán và proposal/signal (nếu có).

        Raises:
            TypeError: Nếu `request` hoặc `registry` sai kiểu hợp đồng.
            ValueError: Nếu `StoryPlan` chưa `APPROVED` hoặc ngữ cảnh định danh cốt lõi xung đột.
        """
        if not isinstance(request, ReplanSelectionRequest):
            raise TypeError(
                f"request phải là ReplanSelectionRequest, nhận được {type(request).__name__}."
            )
        if registry is not None and not isinstance(registry, BlockedTopicRegistry):
            raise TypeError(
                f"registry phải là BlockedTopicRegistry hoặc None, nhận được {type(registry).__name__}."
            )

        req = _deep_revalidate(request)
        plan = req.story_plan
        cp = req.checkpoint
        sku_id = req.active_sku_id

        if plan.approval_status != StoryPlanApprovalStatus.APPROVED:
            raise ValueError(
                f"BoundedReplanner chỉ nhận StoryPlan APPROVED, nhận được '{plan.approval_status.value}'."
            )
        if sku_id not in plan.pinned_sku_ids:
            raise ValueError(
                f"Vi phạm I-04: active_sku_id='{sku_id}' không nằm trong StoryPlan.pinned_sku_ids."
            )
        if (
            cp.tenant_id != plan.tenant_id
            or cp.session_id != plan.session_id
            or cp.plan_id != plan.plan_id
            or cp.plan_revision != plan.plan_revision
            or cp.active_sku_id != sku_id
        ):
            raise ValueError("StoryCheckpoint không khớp ngữ cảnh (tenant, session, plan, revision, active_sku_id).")

        ledger = req.ledger_snapshot
        if (
            ledger.tenant_id != plan.tenant_id
            or ledger.session_id != plan.session_id
            or ledger.plan_id != plan.plan_id
            or (ledger.plan_revision is not None and ledger.plan_revision != plan.plan_revision)
        ):
            raise ValueError("ledger_snapshot lệch scope với StoryPlan.")

        prop_hist = req.proposal_history
        if (
            prop_hist.tenant_id != plan.tenant_id
            or prop_hist.session_id != plan.session_id
            or prop_hist.plan_id != plan.plan_id
        ):
            raise ValueError("proposal_history lệch (tenant_id, session_id, plan_id) với StoryPlan.")

        if req.ack_history is not None:
            if (
                req.ack_history.tenant_id != plan.tenant_id
                or req.ack_history.session_id != plan.session_id
                or req.ack_history.session_epoch != cp.session_epoch
            ):
                raise ValueError("ack_history lệch (tenant_id, session_id, session_epoch).")

        stall_state = req.stall_state or StallEvaluationState(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            plan_id=plan.plan_id,
            plan_revision=plan.plan_revision,
            active_sku_id=sku_id,
        )
        if (
            stall_state.tenant_id != plan.tenant_id
            or stall_state.session_id != plan.session_id
            or stall_state.plan_id != plan.plan_id
            or stall_state.plan_revision != plan.plan_revision
            or stall_state.active_sku_id != sku_id
        ):
            raise ValueError("stall_state lệch ngữ cảnh với ReplanSelectionRequest.")

        # 0. Kiểm tra tập chủ đề thuộc SKU (không coi unscoped global topic là wildcard cho SKU) & tính nhất quán coverage.
        ordered_sku_pairs = _ordered_sku_topics(plan, sku_id)
        if not ordered_sku_pairs:
            return BoundedReplanner._fail_closed_uncertain(
                req=req,
                ledger=ledger,
                prop_hist=prop_hist,
                stall_state=stall_state,
                details=f"Tập chủ đề thuộc active_sku_id='{sku_id}' bị rỗng (fail-closed, cấm coi topic toàn cục là wildcard).",
            )

        sku_topic_ids = [t.topic_id for _, t in ordered_sku_pairs]
        sku_topic_id_set = frozenset(sku_topic_ids)
        effective_completed = req.completed_topic_ids & sku_topic_id_set

        if req.topic_coverage is not None:
            cov = req.topic_coverage
            if (
                cov.tenant_id != plan.tenant_id
                or cov.session_id != plan.session_id
                or cov.plan_id != plan.plan_id
                or cov.plan_revision != plan.plan_revision
            ):
                return BoundedReplanner._fail_closed_uncertain(
                    req=req,
                    ledger=ledger,
                    prop_hist=prop_hist,
                    stall_state=stall_state,
                    details="TopicCoverageSnapshot lệch scope với StoryPlan.",
                )
            for tid in sku_topic_ids:
                count = cov.played_chunk_counts_by_topic.get(tid, 0)
                if tid in effective_completed and count < req.min_chunks_per_topic:
                    return BoundedReplanner._fail_closed_uncertain(
                        req=req,
                        ledger=ledger,
                        prop_hist=prop_hist,
                        stall_state=stall_state,
                        details=(
                            f"Chủ đề '{tid}' đánh dấu completed nhưng played_chunk_counts ({count}) < "
                            f"min_chunks_per_topic ({req.min_chunks_per_topic})."
                        ),
                    )
                if count >= req.min_chunks_per_topic and tid in cov.completed_topic_ids:
                    effective_completed = effective_completed | frozenset({tid})

        active_entries_by_topic: dict[str, BlockedTopicLedgerEntry] = {
            entry.block_key.topic_id: entry
            for entry in ledger.entries
            if entry.block_key.sku_id == sku_id and entry.block_key.plan_revision == plan.plan_revision
        }

        if set(active_entries_by_topic) & set(effective_completed):
            overlap = sorted(set(active_entries_by_topic) & set(effective_completed))
            return BoundedReplanner._fail_closed_uncertain(
                req=req,
                ledger=ledger,
                prop_hist=prop_hist,
                stall_state=stall_state,
                details=f"Vi phạm SHG-11: phát hiện topic vừa blocked vừa completed: {overlap}.",
            )

        # Kiểm tra ngân sách hiện tại có vượt trần policy không.
        policy = plan.replan_policy
        effective_r = req.budget_state.effective_max_replans(policy)
        if req.budget_state.replans_used > effective_r:
            return BoundedReplanner._fail_closed_uncertain(
                req=req,
                ledger=ledger,
                prop_hist=prop_hist,
                stall_state=stall_state,
                details=(
                    f"TurnBudgetState không hợp lệ: replans_used ({req.budget_state.replans_used}) > "
                    f"effective_R ({effective_r})."
                ),
            )

        # 1. Ngưỡng dừng hạ tầng cấp phiên ưu tiên trả INFRA_ABORT_ADVISORY.
        if req.infra_abort_threshold_reached:
            sig_id = "dsig-" + _canonical_json_sha256(
                {
                    "turn_id": req.turn_id,
                    "kind": ReplanDecisionKind.INFRA_ABORT_ADVISORY.value,
                    "sku_id": sku_id,
                }
            )[:16]
            signal = DegradationSignal(
                signal_id=sig_id,
                tenant_id=plan.tenant_id,
                plan_id=plan.plan_id,
                turn_id=req.turn_id,
                session_id=plan.session_id,
                active_sku_id=sku_id,
                degradation_type=DegradationType.INFRA_SAFE_ABORT,
                is_infra_fault=True,
                recommended_action="SAFE_ABORT_INFRA_THRESHOLD",
                details="Phiên đã chạm ngưỡng dừng an toàn do lỗi hạ tầng liên tiếp.",
                created_at=req.evaluated_at,
            )
            return ReplanDecision(
                decision_kind=ReplanDecisionKind.INFRA_ABORT_ADVISORY,
                replan_tier=ReplanTier.NONE,
                should_terminate=True,
                degradation_signals=(signal,),
                blocked_incomplete_topic_ids=tuple(sorted(active_entries_by_topic)),
                updated_ledger_snapshot=ledger,
                updated_proposal_history=prop_hist,
                updated_stall_state=stall_state,
                details="Chạm ngưỡng infra abort cấp phiên -> dừng an toàn hạ tầng.",
            )

        # 2. Mất điều kiện SKU hoặc có OWNER_ACTION_REQUIRED -> ưu tiên ESCALATE_L2_SKU_INELIGIBLE ngay cả khi còn optional topic.
        has_owner_action = any(
            TopicBlockReason.OWNER_ACTION_REQUIRED in e.all_reasons()
            for e in active_entries_by_topic.values()
        )
        incomplete_pairs = [
            (arc, topic) for arc, topic in ordered_sku_pairs if topic.topic_id not in effective_completed
        ]
        if not req.sku_is_eligible or has_owner_action:
            return BoundedReplanner._escalate_l2(
                decision_kind=ReplanDecisionKind.ESCALATE_L2_SKU_INELIGIBLE,
                req=req,
                ordered_sku_pairs=ordered_sku_pairs,
                incomplete_pairs=incomplete_pairs,
                active_entries_by_topic=active_entries_by_topic,
                ledger=ledger,
                prop_hist=prop_hist,
                stall_state=stall_state,
                stall_fp=None,
                stall_reval_executed=False,
                stall_reval_suppressed=False,
                force_owner_action_on_incomplete=not req.sku_is_eligible,
                suggested_actions=(
                    "Khôi phục điều kiện OCOP VERIFIED / ATTP / Rights ACTIVE cho SKU hoặc duyệt revision kế hoạch mới.",
                ),
                details=f"SKU '{sku_id}' không đủ điều kiện hoặc có block OWNER_ACTION_REQUIRED.",
            )

        # 3. Kiểm tra Clean Exhaustion (`T05-REQ-02`, `GA-FIX-13`).
        if not incomplete_pairs:
            # Mọi chủ đề SKU đều đã completed theo min_chunks_per_topic và 0 active block.
            return ReplanDecision(
                decision_kind=ReplanDecisionKind.CLEAN_SKU_EXHAUSTED,
                replan_tier=ReplanTier.NONE,
                should_terminate=True,
                updated_ledger_snapshot=ledger,
                updated_proposal_history=prop_hist,
                updated_stall_state=stall_state,
                details=f"Toàn bộ chủ đề của SKU '{sku_id}' đã hoàn tất sạch với 0 chủ đề bị chặn.",
            )

        # 4. Kiểm tra all-topic stall & chạy tối đa 1 lần revalidation cho mỗi stall_fingerprint (`GA-FIX-12`).
        unblocked_incomplete = [
            (arc, topic)
            for arc, topic in incomplete_pairs
            if topic.topic_id not in active_entries_by_topic
        ]
        stall_fp: Optional[str] = None
        stall_reval_executed = False
        stall_reval_suppressed = False

        if not unblocked_incomplete:
            has_governance_block = any(
                reason
                in {
                    TopicBlockReason.OWNER_ACTION_REQUIRED,
                    TopicBlockReason.POLICY_PROHIBITED,
                    TopicBlockReason.CONTRADICTORY_EVIDENCE,
                }
                for entry in active_entries_by_topic.values()
                for reason in entry.all_reasons()
            )
            has_novelty_block = any(
                TopicBlockReason.NOVELTY_EXHAUSTED_OR_REPETITION in entry.all_reasons()
                for entry in active_entries_by_topic.values()
            )
            has_cooldown_eligible_transient = False
            if req.revalidation_context is not None:
                rctx = req.revalidation_context
                infra_busy = rctx.provider_still_unavailable or (sku_id in rctx.unavailable_sku_ids)
                if not infra_busy:
                    for entry in active_entries_by_topic.values():
                        for cause in entry.causes:
                            if cause.reason == TopicBlockReason.TEMPORARILY_UNAVAILABLE:
                                cd_until = (
                                    cause.cooldown_until_turn_index
                                    if cause.cooldown_until_turn_index is not None
                                    else cause.blocked_at_turn_index
                                )
                                if rctx.current_attempted_turn_index > cd_until:
                                    has_cooldown_eligible_transient = True
                                    break
                        if has_cooldown_eligible_transient:
                            break

            if has_novelty_block and not has_governance_block:
                stall_fp = compute_stall_fingerprint(
                    tenant_id=plan.tenant_id,
                    session_id=plan.session_id,
                    plan_id=plan.plan_id,
                    plan_revision=plan.plan_revision,
                    active_sku_id=sku_id,
                    completed_topic_ids=effective_completed,
                    ack_history=req.ack_history,
                    ledger_snapshot=ledger,
                    current_snapshot_versions=req.current_snapshot_versions,
                    has_cooldown_eligible_transient=has_cooldown_eligible_transient,
                )
                if req.revalidation_context is not None:
                    if stall_state.can_revalidate(stall_fp):
                        target_registry = (
                            registry
                            if registry is not None
                            else BlockedTopicRegistry.from_ledger_snapshot(plan, ledger)
                        )
                        reval_outcome = target_registry.revalidate(
                            req.revalidation_context,
                            completed_topic_ids=effective_completed,
                        )
                        stall_reval_executed = True
                        stall_state = stall_state.with_recorded_revalidation(stall_fp)
                        ledger = reval_outcome.ledger_snapshot
                        active_entries_by_topic = {
                            entry.block_key.topic_id: entry
                            for entry in ledger.entries
                            if entry.block_key.sku_id == sku_id
                            and entry.block_key.plan_revision == plan.plan_revision
                        }
                        unblocked_incomplete = [
                            (arc, topic)
                            for arc, topic in incomplete_pairs
                            if topic.topic_id not in active_entries_by_topic
                        ]
                    else:
                        stall_reval_suppressed = True
            elif has_cooldown_eligible_transient and req.revalidation_context is not None:
                # Hết cooldown TEMPORARILY_UNAVAILABLE -> cho phép revalidate kể cả khi cùng tồn tại governance block hoặc không có novelty (`C4`).
                transient_reval_fp = compute_stall_fingerprint(
                    tenant_id=plan.tenant_id,
                    session_id=plan.session_id,
                    plan_id=plan.plan_id,
                    plan_revision=plan.plan_revision,
                    active_sku_id=sku_id,
                    completed_topic_ids=effective_completed,
                    ack_history=req.ack_history,
                    ledger_snapshot=ledger,
                    current_snapshot_versions=req.current_snapshot_versions,
                    has_cooldown_eligible_transient=True,
                )
                if stall_state.can_revalidate(transient_reval_fp):
                    target_registry = (
                        registry
                        if registry is not None
                        else BlockedTopicRegistry.from_ledger_snapshot(plan, ledger)
                    )
                    reval_outcome = target_registry.revalidate(
                        req.revalidation_context,
                        completed_topic_ids=effective_completed,
                    )
                    stall_reval_executed = True
                    stall_state = stall_state.with_recorded_revalidation(transient_reval_fp)
                    ledger = reval_outcome.ledger_snapshot
                    active_entries_by_topic = {
                        entry.block_key.topic_id: entry
                        for entry in ledger.entries
                        if entry.block_key.sku_id == sku_id
                        and entry.block_key.plan_revision == plan.plan_revision
                    }
                    unblocked_incomplete = [
                        (arc, topic)
                        for arc, topic in incomplete_pairs
                        if topic.topic_id not in active_entries_by_topic
                    ]
                else:
                    stall_reval_suppressed = True

        # Nếu vẫn không còn bất kỳ chủ đề nào chạy được sau khi kiểm tra stall:
        if not unblocked_incomplete:
            blocked_mandatory_incomplete = [
                topic.topic_id
                for _, topic in incomplete_pairs
                if topic.is_mandatory and topic.topic_id in active_entries_by_topic
            ]
            has_governance_block = any(
                reason
                in {
                    TopicBlockReason.OWNER_ACTION_REQUIRED,
                    TopicBlockReason.POLICY_PROHIBITED,
                    TopicBlockReason.CONTRADICTORY_EVIDENCE,
                }
                for entry in active_entries_by_topic.values()
                for reason in entry.all_reasons()
            )
            if blocked_mandatory_incomplete or has_governance_block or stall_fp is not None:
                if has_governance_block or stall_fp is not None:
                    return BoundedReplanner._escalate_l2(
                        decision_kind=ReplanDecisionKind.ESCALATE_L2_NO_L1_ALTERNATIVE,
                        req=req,
                        ordered_sku_pairs=ordered_sku_pairs,
                        incomplete_pairs=incomplete_pairs,
                        active_entries_by_topic=active_entries_by_topic,
                        ledger=ledger,
                        prop_hist=prop_hist,
                        stall_state=stall_state,
                        stall_fp=stall_fp,
                        stall_reval_executed=stall_reval_executed,
                        stall_reval_suppressed=stall_reval_suppressed,
                        force_owner_action_on_incomplete=False,
                        suggested_actions=(
                            "Bổ sung chủ đề hoặc làm mới bằng chứng/duyệt revision mới để thoát trạng thái kẹt toàn phần.",
                        ),
                        details=(
                            f"Không còn chủ đề L1 khả dụng cho SKU '{sku_id}' "
                            "(toàn bộ chủ đề còn lại đều đang bị chặn)."
                        ),
                    )
            # Chỉ còn chủ đề bị TEMPORARILY_UNAVAILABLE (không có governance/novelty block) -> không nâng cấp thành L2 governance!
            return ReplanDecision(
                decision_kind=ReplanDecisionKind.BLOCKED_INCOMPLETE_NON_CLEAN,
                replan_tier=ReplanTier.NONE,
                should_terminate=True,
                recommended_fallback=True,
                blocked_incomplete_topic_ids=tuple(sorted(active_entries_by_topic)),
                stall_fingerprint=stall_fp,
                stall_revalidation_executed=stall_reval_executed,
                stall_revalidation_suppressed=stall_reval_suppressed,
                updated_ledger_snapshot=ledger,
                updated_proposal_history=prop_hist,
                updated_stall_state=stall_state,
                details=(
                    f"SKU '{sku_id}' tạm thời không có chủ đề khả dụng do TEMPORARILY_UNAVAILABLE "
                    "(khuyến nghị fallback an toàn, không tạo governance block/L2 proposal)."
                ),
            )

        # 5. Xác định natural cursor & kiểm tra GA-FIX-09 (cursor bị block buộc kiểm tra policy + effective_R).
        natural_pair: Optional[tuple[StoryArc, StoryTopic]] = None
        if cp.next_topic_id is not None:
            for pair in incomplete_pairs:
                if pair[1].topic_id == cp.next_topic_id:
                    natural_pair = pair
                    break
        if natural_pair is None:
            prioritized_incomplete = [p for p in incomplete_pairs if p[1].is_mandatory] + [
                p for p in incomplete_pairs if not p[1].is_mandatory
            ]
            natural_pair = prioritized_incomplete[0]

        natural_arc, natural_topic = natural_pair
        natural_cursor_blocked = natural_topic.topic_id in active_entries_by_topic
        any_mandatory_blocked = any(
            topic.is_mandatory and topic.topic_id in active_entries_by_topic
            for _, topic in incomplete_pairs
        )

        # Trường hợp không cần đổi hướng: natural cursor không bị block và không phải replan attempt.
        if not natural_cursor_blocked and not req.is_replan_attempt:
            # Chặn lấp bằng optional nếu vẫn còn chủ đề bắt buộc của SKU đang bị block trừ khi policy + effective_R cho phép.
            if not natural_topic.is_mandatory and any_mandatory_blocked:
                if (
                    not policy.allow_tactical_replan
                    or not policy.allow_optional_fill_when_mandatory_blocked
                    or effective_r == 0
                ):
                    return BoundedReplanner._escalate_l2(
                        decision_kind=ReplanDecisionKind.ESCALATE_L2_POLICY_DENIED,
                        req=req,
                        ordered_sku_pairs=ordered_sku_pairs,
                        incomplete_pairs=incomplete_pairs,
                        active_entries_by_topic=active_entries_by_topic,
                        ledger=ledger,
                        prop_hist=prop_hist,
                        stall_state=stall_state,
                        stall_fp=stall_fp,
                        stall_reval_executed=stall_reval_executed,
                        stall_reval_suppressed=stall_reval_suppressed,
                        force_owner_action_on_incomplete=False,
                        suggested_actions=(
                            "Chính sách từ chối lấp chủ đề tùy chọn khi chủ đề bắt buộc đang bị chặn.",
                        ),
                        details="Chính sách không cho phép optional fill khi mandatory topic đang bị chặn.",
                    )

            next_tid, next_aid = _compute_following_cursor(natural_pair, unblocked_incomplete)
            return ReplanDecision(
                decision_kind=ReplanDecisionKind.CONTINUE_NATURAL,
                replan_tier=ReplanTier.NONE,
                should_terminate=False,
                selected_arc_id=natural_arc.arc_id,
                selected_topic=natural_topic,
                next_topic_id_after_selection=next_tid,
                next_arc_id_after_selection=next_aid,
                stall_fingerprint=stall_fp,
                stall_revalidation_executed=stall_reval_executed,
                stall_revalidation_suppressed=stall_reval_suppressed,
                updated_ledger_snapshot=ledger,
                updated_proposal_history=prop_hist,
                updated_stall_state=stall_state,
                details=f"Tiếp tục mạch tự nhiên vào chủ đề '{natural_topic.topic_id}'.",
            )

        # 6. Cần điều phối chiến thuật L1 (natural cursor bị block xuyên lượt hoặc is_replan_attempt=True).
        origin_arc_id = natural_arc.arc_id
        origin_topic_id = natural_topic.topic_id
        origin_entry = active_entries_by_topic.get(origin_topic_id)
        origin_is_transient_only = (
            origin_entry is not None
            and frozenset(origin_entry.all_reasons()) == frozenset({TopicBlockReason.TEMPORARILY_UNAVAILABLE})
            and not any(
                reason
                in {
                    TopicBlockReason.OWNER_ACTION_REQUIRED,
                    TopicBlockReason.POLICY_PROHIBITED,
                    TopicBlockReason.CONTRADICTORY_EVIDENCE,
                }
                for e in active_entries_by_topic.values()
                for reason in e.all_reasons()
            )
        )

        def _transient_or_escalate_l2(
            *,
            decision_kind: ReplanDecisionKind,
            suggested_actions: tuple[str, ...],
            details: str,
        ) -> ReplanDecision:
            if origin_is_transient_only:
                return ReplanDecision(
                    decision_kind=ReplanDecisionKind.BLOCKED_INCOMPLETE_NON_CLEAN,
                    replan_tier=ReplanTier.NONE,
                    should_terminate=True,
                    recommended_fallback=True,
                    blocked_incomplete_topic_ids=tuple(sorted(active_entries_by_topic)),
                    stall_fingerprint=stall_fp,
                    stall_revalidation_executed=stall_reval_executed,
                    stall_revalidation_suppressed=stall_reval_suppressed,
                    updated_ledger_snapshot=ledger,
                    updated_proposal_history=prop_hist,
                    updated_stall_state=stall_state,
                    details=(
                        f"Chủ đề '{origin_topic_id}' chỉ gặp lỗi hạ tầng tạm thời (TEMPORARILY_UNAVAILABLE) "
                        "và không thể điều phối L1; khuyến nghị fallback an toàn mà không tạo governance L2."
                    ),
                )
            return BoundedReplanner._escalate_l2(
                decision_kind=decision_kind,
                req=req,
                ordered_sku_pairs=ordered_sku_pairs,
                incomplete_pairs=incomplete_pairs,
                active_entries_by_topic=active_entries_by_topic,
                ledger=ledger,
                prop_hist=prop_hist,
                stall_state=stall_state,
                stall_fp=stall_fp,
                stall_reval_executed=stall_reval_executed,
                stall_reval_suppressed=stall_reval_suppressed,
                force_owner_action_on_incomplete=False,
                suggested_actions=suggested_actions,
                details=details,
            )

        if not policy.allow_tactical_replan or effective_r == 0:
            return _transient_or_escalate_l2(
                decision_kind=ReplanDecisionKind.ESCALATE_L2_POLICY_DENIED,
                suggested_actions=(
                    "Bật ReplanFlexibilityPolicy hoặc duyệt kế hoạch mới vì chính sách hiện tại cấm replan L1.",
                ),
                details="Chính sách deny-by-default / effective_R == 0 từ chối điều phối L1.",
            )

        # Lọc các ứng viên chưa bị chặn thỏa mãn toàn bộ cờ của ReplanFlexibilityPolicy.
        other_unblocked = [
            (cand_arc, cand_topic)
            for cand_arc, cand_topic in unblocked_incomplete
            if cand_topic.topic_id != origin_topic_id
        ]
        if not other_unblocked:
            return _transient_or_escalate_l2(
                decision_kind=ReplanDecisionKind.ESCALATE_L2_NO_L1_ALTERNATIVE,
                suggested_actions=(
                    "Không còn chủ đề thay thế nào khác trong kế hoạch cho SKU hiện tại.",
                ),
                details=f"Không còn ứng viên L1 thay thế cho chủ đề '{origin_topic_id}'.",
            )

        eligible_candidates: list[tuple[StoryArc, StoryTopic]] = []
        for cand_arc, cand_topic in other_unblocked:
            same_arc = cand_arc.arc_id == origin_arc_id
            if same_arc and not policy.allow_reorder_within_arc:
                continue
            if not same_arc and not policy.allow_cross_arc_same_sku:
                continue
            if cand_topic.is_mandatory and any_mandatory_blocked:
                # Trì hoãn một mandatory topic đang bị chặn để chuyển sang mandatory topic khác đòi hỏi allow_defer_mandatory_within_sku.
                if not policy.allow_defer_mandatory_within_sku:
                    continue
            if not cand_topic.is_mandatory and any_mandatory_blocked:
                # Chỉ chấp nhận optional fill khi ĐỒNG THỜI bật allow_optional_fill_when_mandatory_blocked VÀ cờ arc tương ứng.
                if not policy.allow_optional_fill_when_mandatory_blocked:
                    continue
            eligible_candidates.append((cand_arc, cand_topic))

        if not eligible_candidates:
            return _transient_or_escalate_l2(
                decision_kind=ReplanDecisionKind.ESCALATE_L2_POLICY_DENIED,
                suggested_actions=(
                    "Không có chủ đề thay thế nào thỏa mãn ReplanFlexibilityPolicy (arc/optional fill).",
                ),
                details="Mọi ứng viên còn lại đều bị từ chối bởi cờ phân quyền ReplanFlexibilityPolicy.",
            )

        prioritized_eligible = [p for p in eligible_candidates if p[1].is_mandatory] + [
            p for p in eligible_candidates if not p[1].is_mandatory
        ]
        chosen_arc, chosen_topic = prioritized_eligible[0]

        scoped_transition_key = "replan-key-" + _canonical_json_sha256(
            {
                "tenant_id": plan.tenant_id,
                "session_id": plan.session_id,
                "plan_id": plan.plan_id,
                "plan_revision": plan.plan_revision,
                "active_sku_id": sku_id,
                "turn_id": req.turn_id,
                "from_topic_id": origin_topic_id,
                "to_topic_id": chosen_topic.topic_id,
            }
        )[:16]
        transition_id = req.transition_id or scoped_transition_key
        idempotency_key = "tr-idem-" + _canonical_json_sha256(
            {
                "tenant_id": plan.tenant_id,
                "session_id": plan.session_id,
                "plan_id": plan.plan_id,
                "plan_revision": plan.plan_revision,
                "active_sku_id": sku_id,
                "turn_id": req.turn_id,
                "transition_id": transition_id,
                "from_topic_id": origin_topic_id,
                "to_topic_id": chosen_topic.topic_id,
            }
        )[:24]
        recorded_pairs: dict[str, tuple[str, str]] = {}
        for tid, f_id, t_id in req.already_accounted_transition_pairs:
            prev_pair = recorded_pairs.get(tid)
            if prev_pair is not None and prev_pair != (f_id, t_id):
                raise ValueError(
                    f"already_accounted_transition_pairs chứa các cặp xung đột cho transition_id='{tid}': "
                    f"{prev_pair} vs {(f_id, t_id)}."
                )
            recorded_pairs[tid] = (f_id, t_id)
        if transition_id in recorded_pairs and recorded_pairs[transition_id] != (
            origin_topic_id,
            chosen_topic.topic_id,
        ):
            raise ValueError(
                f"Xung đột idempotency transition_id='{transition_id}': từng ghi nhận cặp "
                f"{recorded_pairs[transition_id]}, không khớp ({origin_topic_id}, {chosen_topic.topic_id})."
            )
        already_accounted = (
            transition_id in req.already_accounted_transition_ids
            or idempotency_key in req.already_accounted_transition_ids
            or transition_id in recorded_pairs
        )
        if already_accounted and req.budget_state.replans_used == 0:
            raise ValueError(
                f"Trạng thái mâu thuẫn: transition_id='{transition_id}' đánh dấu already_accounted=True "
                "nhưng budget_state.replans_used == 0."
            )

        if not already_accounted and req.budget_state.replans_used >= effective_r:
            return _transient_or_escalate_l2(
                decision_kind=ReplanDecisionKind.ESCALATE_L2_BUDGET_EXHAUSTED,
                suggested_actions=(
                    "Đã dùng hết ngân sách replan trong lượt (effective_R); cần Owner rà soát hoặc duyệt revision mới.",
                ),
                details=(
                    f"Ngân sách replan đã cạn: replans_used ({req.budget_state.replans_used}) >= "
                    f"effective_R ({effective_r})."
                ),
            )

        next_tid, next_aid = _compute_following_cursor((chosen_arc, chosen_topic), unblocked_incomplete)
        accounting_intent = ReplanTransitionAccountingIntent(
            transition_id=transition_id,
            from_topic_id=origin_topic_id,
            to_topic_id=chosen_topic.topic_id,
            consume_replan_credit=not already_accounted,
            already_accounted=already_accounted,
            idempotency_key=idempotency_key,
        )
        return ReplanDecision(
            decision_kind=ReplanDecisionKind.L1_TACTICAL_REPLAN,
            replan_tier=ReplanTier.TACTICAL_IN_PLAN_REPLAN,
            should_terminate=False,
            selected_arc_id=chosen_arc.arc_id,
            selected_topic=chosen_topic,
            next_topic_id_after_selection=next_tid,
            next_arc_id_after_selection=next_aid,
            accounting_intent=accounting_intent,
            degradation_signals=(),
            stall_fingerprint=stall_fp,
            stall_revalidation_executed=stall_reval_executed,
            stall_revalidation_suppressed=stall_reval_suppressed,
            updated_ledger_snapshot=ledger,
            updated_proposal_history=prop_hist,
            updated_stall_state=stall_state,
            details=(
                f"Điều phối L1 chuyển từ chủ đề bị chặn '{origin_topic_id}' sang '{chosen_topic.topic_id}'."
            ),
        )

    @staticmethod
    def _fail_closed_uncertain(
        *,
        req: ReplanSelectionRequest,
        ledger: BlockedTopicLedgerSnapshot,
        prop_hist: ProposalHistorySnapshot,
        stall_state: StallEvaluationState,
        details: str,
    ) -> ReplanDecision:
        """Trả kết cục fail-closed `FAIL_CLOSED_UNCERTAIN` kèm `DegradationSignal(LOGIC_SAFE_ABORT)`."""
        plan = req.story_plan
        sig_id = "dsig-" + _canonical_json_sha256(
            {
                "turn_id": req.turn_id,
                "kind": ReplanDecisionKind.FAIL_CLOSED_UNCERTAIN.value,
                "sku_id": req.active_sku_id,
                "details": details,
            }
        )[:16]
        signal = DegradationSignal(
            signal_id=sig_id,
            tenant_id=plan.tenant_id,
            plan_id=plan.plan_id,
            turn_id=req.turn_id,
            session_id=plan.session_id,
            active_sku_id=req.active_sku_id,
            degradation_type=DegradationType.LOGIC_SAFE_ABORT,
            is_infra_fault=False,
            recommended_action="FAIL_CLOSED_INSPECT_PLAN_OR_COVERAGE",
            details=details,
            created_at=req.evaluated_at,
        )
        return ReplanDecision(
            decision_kind=ReplanDecisionKind.FAIL_CLOSED_UNCERTAIN,
            replan_tier=ReplanTier.NONE,
            should_terminate=True,
            degradation_signals=(signal,),
            updated_ledger_snapshot=ledger,
            updated_proposal_history=prop_hist,
            updated_stall_state=stall_state,
            details=details,
        )

    @staticmethod
    def _escalate_l2(
        *,
        decision_kind: ReplanDecisionKind,
        req: ReplanSelectionRequest,
        ordered_sku_pairs: tuple[tuple[StoryArc, StoryTopic], ...],
        incomplete_pairs: list[tuple[StoryArc, StoryTopic]],
        active_entries_by_topic: dict[str, BlockedTopicLedgerEntry],
        ledger: BlockedTopicLedgerSnapshot,
        prop_hist: ProposalHistorySnapshot,
        stall_state: StallEvaluationState,
        stall_fp: Optional[str],
        stall_reval_executed: bool,
        stall_reval_suppressed: bool,
        force_owner_action_on_incomplete: bool,
        suggested_actions: tuple[str, ...],
        details: str,
    ) -> ReplanDecision:
        """Tạo hoặc chống trùng `StoryReplanProposal` L2 hoàn toàn độc lập trên `ProposalHistorySnapshot`."""
        plan = req.story_plan
        sku_id = req.active_sku_id

        # Thu thập danh sách chủ đề bắt buộc bị ảnh hưởng và đầy đủ mọi nguyên nhân theo từng chủ đề.
        reasons_map: dict[str, set[TopicBlockReason]] = {}
        finding_ids: set[str] = set()
        for tid, entry in active_entries_by_topic.items():
            reasons_map.setdefault(tid, set()).update(entry.all_reasons())
            for cause in entry.causes:
                for cf in cause.conflict_findings:
                    finding_ids.add(cf.finding_id)

        if force_owner_action_on_incomplete:
            target_pairs = incomplete_pairs if incomplete_pairs else list(ordered_sku_pairs)
            for _, topic in target_pairs:
                reasons_map.setdefault(topic.topic_id, set()).add(TopicBlockReason.OWNER_ACTION_REQUIRED)

        affected_mandatory = sorted(
            {
                topic.topic_id
                for _, topic in ordered_sku_pairs
                if topic.is_mandatory
                and (
                    topic.topic_id in reasons_map
                    or (force_owner_action_on_incomplete and any(t.topic_id == topic.topic_id for _, t in incomplete_pairs))
                )
            }
        )
        # Nếu vẫn chưa có chủ đề cụ thể nào trong reasons_map (ví dụ policy deny khi cursor là optional), gắn cursor/incomplete.
        if not reasons_map and incomplete_pairs:
            fallback_tid = req.checkpoint.next_topic_id or incomplete_pairs[0][1].topic_id
            if any(t.topic_id == fallback_tid for _, t in incomplete_pairs):
                reasons_map[fallback_tid] = {TopicBlockReason.TEMPORARILY_UNAVAILABLE}

        full_blocking_reasons = tuple(
            (tid, tuple(sorted(reasons_map[tid], key=lambda r: r.value)))
            for tid in sorted(reasons_map)
        )
        sorted_findings = tuple(sorted(finding_ids))

        sig_payload = ProposalSignaturePayload(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            plan_id=plan.plan_id,
            base_plan_revision=plan.plan_revision,
            active_sku_id=sku_id,
            affected_mandatory_topic_ids=tuple(affected_mandatory),
            full_blocking_reasons_by_topic=full_blocking_reasons,
            conflict_finding_ids=sorted_findings,
        )
        proposal_sig = compute_proposal_signature(sig_payload)

        # Kiểm tra độc lập trên ProposalHistorySnapshot; không bao giờ dùng stall_fingerprint để bịa existing_proposal_id.
        existing = prop_hist.find_matching_proposal(
            base_plan_revision=plan.plan_revision,
            active_sku_id=sku_id,
            proposal_signature=proposal_sig,
        )

        if existing is not None:
            new_proposal: Optional[StoryReplanProposal] = None
            suppressed = True
            existing_id: Optional[str] = existing.proposal.proposal_id
            updated_hist = prop_hist
        else:
            blocking_reason_items = tuple(
                (tid, max(rs, key=lambda r: (REASON_PRIORITY[r], r.value)))
                for tid, rs in full_blocking_reasons
            )
            proposal_id = "prop-" + proposal_sig[:16]
            new_proposal = StoryReplanProposal(
                proposal_id=proposal_id,
                proposal_signature=proposal_sig,
                tenant_id=plan.tenant_id,
                session_id=plan.session_id,
                plan_id=plan.plan_id,
                base_plan_revision=plan.plan_revision,
                active_sku_id=sku_id,
                replan_tier=ReplanTier.ADVISORY_PLAN_REVISION_PROPOSAL,
                approval_status="REVIEW_REQUIRED",
                auto_activate_permitted=False,
                affected_mandatory_topic_ids=tuple(affected_mandatory),
                blocking_reason_items=blocking_reason_items,
                conflict_finding_ids=sorted_findings,
                suggested_owner_actions=suggested_actions,
                created_at=req.evaluated_at,
            )
            rec = ProposalHistoryRecord(proposal=new_proposal, signature_payload=sig_payload)
            updated_hist = prop_hist.with_record(rec)
            suppressed = False
            existing_id = None

        sig_id = "dsig-" + _canonical_json_sha256(
            {
                "turn_id": req.turn_id,
                "kind": decision_kind.value,
                "proposal_sig": proposal_sig,
                "suppressed": suppressed,
            }
        )[:16]
        signal = DegradationSignal(
            signal_id=sig_id,
            tenant_id=plan.tenant_id,
            plan_id=plan.plan_id,
            turn_id=req.turn_id,
            session_id=plan.session_id,
            active_sku_id=sku_id,
            degradation_type=DegradationType.REPLAN_L2_ESCALATED,
            is_infra_fault=False,
            suppressed_duplicate_proposal=suppressed,
            existing_proposal_id=existing_id,
            recommended_action="REVIEW_ADVISORY_REPLAN_PROPOSAL",
            details=details,
            created_at=req.evaluated_at,
        )
        return ReplanDecision(
            decision_kind=decision_kind,
            replan_tier=ReplanTier.ADVISORY_PLAN_REVISION_PROPOSAL,
            should_terminate=True,
            new_proposal=new_proposal,
            suppressed_duplicate_proposal=suppressed,
            existing_proposal_id=existing_id,
            degradation_signals=(signal,),
            blocked_incomplete_topic_ids=tuple(sorted(reasons_map)),
            stall_fingerprint=stall_fp,
            stall_revalidation_executed=stall_reval_executed,
            stall_revalidation_suppressed=stall_reval_suppressed,
            updated_ledger_snapshot=ledger,
            updated_proposal_history=updated_hist,
            updated_stall_state=stall_state,
            details=details,
        )


__all__ = [
    "BoundedReplanner",
    "MAX_STALL_REVALIDATIONS_PER_STATE",
    "PROPOSAL_SIGNATURE_FORMAT_VERSION",
    "ProposalHistoryRecord",
    "ProposalHistorySnapshot",
    "ProposalSignaturePayload",
    "ReplanDecision",
    "ReplanDecisionKind",
    "ReplanSelectionRequest",
    "ReplanTransitionAccountingIntent",
    "StallEvaluationState",
    "compute_proposal_signature",
    "compute_stall_fingerprint",
]
