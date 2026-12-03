"""Sổ đăng ký chủ đề bị chặn xuyên lượt và theo dõi tiến độ gắn ACK (`BlockedTopicRegistry`, `E04-T05`).

1. File này giải quyết vấn đề gì?
   Khắc phục tình trạng `excluded_topic_ids` bị xóa trắng giữa các lượt dẫn tới kẹt vòng lặp vô tận
   (`topic deadlock`), đồng thời ngăn lỗi trượt cửa sổ `W` bằng các lượt thất bại/chưa phát và
   ngăn mất mát nguyên nhân chặn thứ cấp khi một chủ đề chịu nhiều lý do chặn chồng lấn.
2. Trách nhiệm chính của module là gì?
   - Theo dõi tiến độ phát sóng thực tế gắn chặt ACK (`AckGroundedProgressTracker`, `AckGroundedTurnRecord`,
     `AckGroundedHistorySnapshot`) tách biệt `completed_playback_seq` khỏi `attempted_turn_index`.
   - Duy trì sổ cái đa nguyên nhân không mất mát (`BlockedTopicLedgerEntry`, `BlockedTopicLedgerSnapshot`)
     kèm phép chiếu ưu tiên sang hợp đồng chuẩn T02 (`BlockedTopicRegistrySnapshot`, `BlockedTopicDelta`).
   - Thực thi vòng đời chặn/tái kiểm định/di trú phiên bản (`register_block`, `revalidate`,
     `migrate_to_plan_revision`) với tách biệt lỗi hạ tầng tạm thời và block quản trị.
3. Module này liên kết với các thành phần nào?
   Tiêu thụ hợp đồng từ `p06.schemas.resilience`, `p06.schemas.story`, `p06.schemas.events`,
   `p06.adapters.interfaces`, và tái sử dụng hàm băm/kiểm định từ `p06.guardrails.prohibited_topic_guard`;
   cung cấp snapshot/revalidation cho `p06.planning.bounded_replanner`.
4. Input và output chính là gì?
   Input là ACK phát sóng đã áp dụng (`PlaybackAckResult`, `PlaybackApplyResult`), yêu cầu chặn chủ đề
   (`TopicBlockRequest`), ngữ cảnh tái kiểm định (`RevalidationContext`), hoặc `StoryPlan` revision mới;
   Output là `AckGroundedHistorySnapshot`, `RegistryMutationResult`, `RevalidationOutcome`,
   `PlanMigrationResult` và `BlockedTopicLedgerSnapshot`.
5. Có những constraints hoặc invariants quan trọng nào?
   - `blocked ∩ completed == ∅` (`SHG-11`) tại mọi thời điểm: chủ đề đã hoàn tất không bao giờ bị ghi chặn.
   - Window-`W` chỉ trượt trên lịch sử có `PlaybackCompleted` hợp lệ (`applied=True & COMPLETED`).
   - Toàn bộ model Pydantic v2 đều `frozen=True`, `extra="forbid"`, `revalidate_instances="always"`,
     không chứa container khả biến trần (`list`/`dict`/`set`) và tuyệt đối không dùng `model_copy`.
   - `is_mandatory` và `topic_content_fingerprint` luôn lấy trực tiếp từ `StoryPlan` đã `APPROVED`.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import secrets
from collections.abc import Iterable, Mapping, Set as AbstractSet
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Annotated, Any, Final, Optional, TypeVar

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, model_validator

from p06.adapters.interfaces import (
    AckApplyStatus,
    PlaybackAckResult,
    PlaybackApplyResult,
)
from p06.guardrails.evidence_conflict_detector import (
    ConflictDetectionScope,
    CurrentEvidenceContext,
    EvidenceConflictDetector,
    PreparedEvidence,
)
from p06.guardrails.prohibited_topic_guard import (
    ProhibitedCheckStatus,
    ProhibitedTopicCheckResult,
    compute_story_plan_fingerprint,
    compute_topic_content_fingerprint,
)
from p06.schemas.candidate import SpeechCandidate
from p06.schemas.events import PlaybackOutcomeStatus
from p06.schemas.primitives import (
    CONTRACT_VERSION,
    ContractVersion,
    NonBlankStr,
    OptionalNonBlankStr,
    Sha256HexStr,
    StrictAwareDatetime,
    StrictNonNegInt,
    StrictPositiveInt,
)
from p06.schemas.resilience import (
    BlockKey,
    BlockedTopicDelta,
    BlockedTopicEntry,
    BlockedTopicRegistrySnapshot,
    ConflictSeverity,
    ConflictStatus,
    EvidenceConflictReport,
    SnapshotVersions,
    TopicBlockReason,
    TopicBlockScope,
)
from p06.schemas.state import DEFAULT_PLAYED_HISTORY_WINDOW, MAX_PLAYED_HISTORY_WINDOW
from p06.schemas.story import StoryArc, StoryPlan, StoryPlanApprovalStatus, StoryTopic

# Thứ tự ưu tiên bất biến khi chiếu đa nguyên nhân về một `TopicBlockReason` chính (GA-FIX-05).
REASON_PRIORITY: Final[dict[TopicBlockReason, int]] = {
    TopicBlockReason.OWNER_ACTION_REQUIRED: 5,
    TopicBlockReason.POLICY_PROHIBITED: 4,
    TopicBlockReason.CONTRADICTORY_EVIDENCE: 3,
    TopicBlockReason.NOVELTY_EXHAUSTED_OR_REPETITION: 2,
    TopicBlockReason.TEMPORARILY_UNAVAILABLE: 1,
}

# Ánh xạ bắt buộc từ lý do chặn sang phạm vi hiệu lực theo đặc tả E04-T01 §3.8.
_REASON_TO_SCOPE: Final[dict[TopicBlockReason, TopicBlockScope]] = {
    TopicBlockReason.TEMPORARILY_UNAVAILABLE: TopicBlockScope.TURN_LOCAL,
    TopicBlockReason.POLICY_PROHIBITED: TopicBlockScope.PLAN_REVISION_BOUNDED,
    TopicBlockReason.CONTRADICTORY_EVIDENCE: TopicBlockScope.VERSION_BOUNDED,
    TopicBlockReason.NOVELTY_EXHAUSTED_OR_REPETITION: TopicBlockScope.WINDOW_BOUNDED,
    TopicBlockReason.OWNER_ACTION_REQUIRED: TopicBlockScope.PLAN_REVISION_BOUNDED,
}

# Các lý do mang tính quản trị/an toàn: tuyệt đối không cho phép caller `completed_topic_ids` xóa âm thầm.
_GOVERNANCE_BLOCK_REASONS: Final[frozenset[TopicBlockReason]] = frozenset(
    {
        TopicBlockReason.OWNER_ACTION_REQUIRED,
        TopicBlockReason.POLICY_PROHIBITED,
        TopicBlockReason.CONTRADICTORY_EVIDENCE,
    }
)

_ModelT = TypeVar("_ModelT", bound=BaseModel)


# ---------------------------------------------------------------------------
# Internal Helpers (Deep Revalidation, Version Order, StoryPlan Indexing)
# ---------------------------------------------------------------------------


def _normalize_value_for_revalidation(value: Any) -> Any:
    """Chuẩn hóa đệ quy `BaseModel` và container để ép chạy lại mọi validator, cấm `model_copy`."""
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
    """Tái kiểm định toàn bộ bất biến lồng nhau để chặn bypass kiểu `model_construct`."""
    # Gọi trước các method kiểm định container bất biến nếu có (như `model_construct` truyền list/set).
    for field_name, field_val in vars(instance).items():
        if isinstance(field_val, (list, set, dict)):
            # Lưu ý: StoryPlan/StoryArc/StoryTopic kế thừa từ E01 sử dụng list/dict hợp lệ theo schema gốc.
            if not isinstance(instance, (StoryPlan, StoryArc, StoryTopic)):
                raise ValueError(
                    f"{type(instance).__name__}.{field_name} chứa container khả biến ({type(field_val).__name__}); "
                    "nghi ngờ bypass qua model_construct."
                )
    return type(instance).model_validate(_normalize_value_for_revalidation(instance))


def _validate_strict_non_neg_int(value: Any, field_name: str) -> int:
    """Kiểm định số nguyên không âm thuần túy, từ chối `bool`."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field_name} phải là số nguyên >= 0 thuần túy, nhận được {value!r}.")
    return value


def _validate_strict_positive_int(value: Any, field_name: str) -> int:
    """Kiểm định số nguyên dương >= 1 thuần túy, từ chối `bool`."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{field_name} phải là số nguyên >= 1 thuần túy, nhận được {value!r}.")
    return value


def _validate_non_blank(value: Any, field_name: str) -> str:
    """Kiểm định chuỗi định danh khác rỗng sau khi strip."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} phải là chuỗi khác rỗng.")
    return value.strip()


def _is_strictly_newer_snapshot_versions(
    current: SnapshotVersions,
    baseline: SnapshotVersions,
) -> bool:
    """Kiểm tra `current` mới hơn hẳn `baseline` và không có thành phần nào tụt phiên bản."""
    no_regression = (
        current.knowledge_version >= baseline.knowledge_version
        and current.ocop_version >= baseline.ocop_version
        and current.rights_version >= baseline.rights_version
    )
    strictly_advanced = (
        current.knowledge_version,
        current.ocop_version,
        current.rights_version,
    ) != (
        baseline.knowledge_version,
        baseline.ocop_version,
        baseline.rights_version,
    )
    return no_regression and strictly_advanced


def _has_snapshot_version_regression(
    current: SnapshotVersions,
    baseline: SnapshotVersions,
) -> bool:
    """Phát hiện tụt phiên bản bất thường trên bất kỳ chiều nào giữa `current` và `baseline`."""
    return (
        current.knowledge_version < baseline.knowledge_version
        or current.ocop_version < baseline.ocop_version
        or current.rights_version < baseline.rights_version
    )


def _merge_snapshot_versions_upper(
    a: Optional[SnapshotVersions],
    b: Optional[SnapshotVersions],
) -> Optional[SnapshotVersions]:
    """Lấy cận trên từng chiều phiên bản khi hợp nhất metadata hiển thị (không xóa finding cũ)."""
    if a is None:
        return b
    if b is None:
        return a
    return SnapshotVersions(
        knowledge_version=max(a.knowledge_version, b.knowledge_version),
        ocop_version=max(a.ocop_version, b.ocop_version),
        rights_version=max(a.rights_version, b.rights_version),
    )


def _index_plan_topics(
    story_plan: StoryPlan,
) -> dict[str, tuple[StoryArc, StoryTopic, bool, str]]:
    """Lập chỉ mục `topic_id -> (arc, topic, is_mandatory, topic_content_fingerprint)` từ `StoryPlan`."""
    index: dict[str, tuple[StoryArc, StoryTopic, bool, str]] = {}
    for arc in story_plan.arcs:
        for topic in arc.topics:
            index[topic.topic_id] = (
                arc,
                topic,
                bool(topic.is_mandatory),
                compute_topic_content_fingerprint(topic),
            )
    return index


def _is_topic_compatible_with_sku(arc: StoryArc, topic: StoryTopic, sku_id: str) -> bool:
    """Kiểm tra `sku_id` của `BlockKey` có hợp lệ cho `StoryTopic` trong `StoryArc` hay không."""
    if topic.sku_id is not None:
        return topic.sku_id == sku_id
    if arc.sku_id is not None:
        return arc.sku_id == sku_id
    return True


def _select_primary_cause(causes: tuple[TopicBlockCauseRecord, ...]) -> TopicBlockCauseRecord:
    """Chọn nguyên nhân đại diện có độ ưu tiên cao nhất theo thứ tự chuẩn `GA-FIX-05`."""
    return max(causes, key=lambda c: (REASON_PRIORITY[c.reason], c.reason.value))


def _sort_causes(causes: Iterable[TopicBlockCauseRecord]) -> tuple[TopicBlockCauseRecord, ...]:
    """Sắp xếp danh sách nguyên nhân tất định theo độ ưu tiên giảm dần."""
    return tuple(
        sorted(causes, key=lambda c: (-REASON_PRIORITY[c.reason], c.reason.value))
    )


# Khóa niêm phong nội bộ tiến trình cho VerifiedConflictRevalidationEvidence (`FINAL-05`).
_CONFLICT_REVAL_SEAL_SECRET: Final[bytes] = secrets.token_bytes(32)


def _conflict_reval_seal_payload(
    *,
    report: EvidenceConflictReport,
    plan_revision: int,
    snapshot_versions: SnapshotVersions,
    evidence_fingerprint: str,
    evaluated_at: datetime,
    all_referenced_skus_checked: bool,
) -> bytes:
    """Tạo payload JSON tất định dùng ký/xác thực HMAC cho `VerifiedConflictRevalidationEvidence`."""
    payload = {
        "report": report.model_dump(mode="json"),
        "plan_revision": plan_revision,
        "snapshot_versions": snapshot_versions.model_dump(mode="json"),
        "evidence_fingerprint": evidence_fingerprint,
        "evaluated_at": evaluated_at.astimezone(timezone.utc).isoformat(),
        "all_referenced_skus_checked": all_referenced_skus_checked,
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _compute_conflict_reval_hmac(payload: bytes) -> str:
    return hmac.new(_CONFLICT_REVAL_SEAL_SECRET, payload, hashlib.sha256).hexdigest()


class VerifiedConflictRevalidationEvidence(BaseModel):
    """Bằng chứng tái kiểm định T03 gắn chặt `(plan_revision, snapshot_versions, evidence_fingerprint)` kèm HMAC (`FINAL-05`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    report: EvidenceConflictReport
    plan_revision: StrictPositiveInt
    snapshot_versions: SnapshotVersions
    evidence_fingerprint: Sha256HexStr
    evaluated_at: StrictAwareDatetime
    all_referenced_skus_checked: StrictBool
    integrity_seal: Optional[Sha256HexStr] = None

    @classmethod
    def evaluate_with_detector(
        cls,
        detector: EvidenceConflictDetector,
        prepared: PreparedEvidence,
        *,
        scope: ConflictDetectionScope,
        current_context: CurrentEvidenceContext,
        topic: Optional[StoryTopic] = None,
        candidate: Optional[SpeechCandidate] = None,
    ) -> VerifiedConflictRevalidationEvidence:
        """Chạy `EvidenceConflictDetector.detect_with_diagnostics()` và niêm phong kết quả T03 theo version/revision."""
        if not isinstance(detector, EvidenceConflictDetector):
            raise TypeError(
                f"detector phải là EvidenceConflictDetector, nhận được {type(detector).__name__}."
            )
        if scope.plan_revision is None:
            raise ValueError(
                "ConflictDetectionScope.plan_revision bắt buộc phải tường minh khi tạo VerifiedConflictRevalidationEvidence."
            )
        if current_context.plan_revision is not None and current_context.plan_revision != scope.plan_revision:
            raise ValueError(
                f"CurrentEvidenceContext.plan_revision ({current_context.plan_revision}) lệch "
                f"ConflictDetectionScope.plan_revision ({scope.plan_revision})."
            )
        outcome = detector.detect_with_diagnostics(
            prepared,
            scope=scope,
            current_context=current_context,
            topic=topic,
            candidate=candidate,
        )
        rep = outcome.report
        sv = SnapshotVersions(
            knowledge_version=current_context.snapshot_versions.knowledge_version,
            ocop_version=current_context.snapshot_versions.ocop_version,
            rights_version=current_context.snapshot_versions.rights_version,
        )
        seal_bytes = _conflict_reval_seal_payload(
            report=rep,
            plan_revision=scope.plan_revision,
            snapshot_versions=sv,
            evidence_fingerprint=current_context.current_source_fingerprint,
            evaluated_at=rep.checked_at,
            all_referenced_skus_checked=outcome.diagnostics.all_referenced_skus_checked,
        )
        seal = _compute_conflict_reval_hmac(seal_bytes)
        return cls.model_validate(
            {
                "report": _normalize_value_for_revalidation(rep),
                "plan_revision": scope.plan_revision,
                "snapshot_versions": _normalize_value_for_revalidation(sv),
                "evidence_fingerprint": current_context.current_source_fingerprint,
                "evaluated_at": rep.checked_at,
                "all_referenced_skus_checked": outcome.diagnostics.all_referenced_skus_checked,
                "integrity_seal": seal,
            }
        )


def verify_conflict_revalidation_evidence_seal(
    evidence: VerifiedConflictRevalidationEvidence,
) -> bool:
    """Xác thực chữ ký HMAC nội bộ tiến trình của `VerifiedConflictRevalidationEvidence` (`FINAL-05`)."""
    if not isinstance(evidence, VerifiedConflictRevalidationEvidence) or evidence.integrity_seal is None:
        return False
    try:
        validated = _deep_revalidate(evidence)
    except Exception:
        return False
    if validated.integrity_seal is None:
        return False
    expected_bytes = _conflict_reval_seal_payload(
        report=validated.report,
        plan_revision=validated.plan_revision,
        snapshot_versions=validated.snapshot_versions,
        evidence_fingerprint=validated.evidence_fingerprint,
        evaluated_at=validated.evaluated_at,
        all_referenced_skus_checked=validated.all_referenced_skus_checked,
    )
    expected_seal = _compute_conflict_reval_hmac(expected_bytes)
    return hmac.compare_digest(validated.integrity_seal, expected_seal)


def _normalize_completed_topic_ids(completed_topic_ids: AbstractSet[str]) -> frozenset[str]:
    """Chuẩn hóa tập `completed_topic_ids` và từ chối phần tử rỗng hoặc sai kiểu."""
    cleaned: set[str] = set()
    for raw in completed_topic_ids:
        cleaned.add(_validate_non_blank(raw, "completed_topic_ids item"))
    return frozenset(cleaned)


# ---------------------------------------------------------------------------
# ACK-Grounded History Contracts & Tracker (GA-FIX-07, GA-FIX-08, T05-REQ-01)
# ---------------------------------------------------------------------------


class AckGroundedTurnRecord(BaseModel):
    """Bản ghi bất biến một lượt đã thực sự phát xong và được `PlaybackCompleted` xác nhận.

    Lý do thiết kế: Phân tách `completed_playback_seq` (chỉ số 0-based trong chuỗi lượt đã phát
    thành công dùng cho cửa sổ `W`) khỏi `attempted_turn_index` (chỉ số lượt thử thực thi).
    """

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    completed_playback_seq: StrictNonNegInt
    attempted_turn_index: StrictNonNegInt
    playback_event_id: NonBlankStr
    turn_id: NonBlankStr
    candidate_id: NonBlankStr
    chunk_id: OptionalNonBlankStr = None
    confirmed_topic_ids: tuple[NonBlankStr, ...] = ()
    sku_refs: tuple[NonBlankStr, ...] = ()
    is_fallback_or_bridge: StrictBool = False
    occurred_at: StrictAwareDatetime

    @model_validator(mode="after")
    def validate_record_invariants(self) -> AckGroundedTurnRecord:
        """Bảo đảm `attempted_turn_index >= completed_playback_seq` và container bất biến."""
        if not isinstance(self.confirmed_topic_ids, tuple) or not isinstance(self.sku_refs, tuple):
            raise ValueError("confirmed_topic_ids và sku_refs phải là tuple bất biến.")
        if self.attempted_turn_index < self.completed_playback_seq:
            raise ValueError(
                f"attempted_turn_index ({self.attempted_turn_index}) không được nhỏ hơn "
                f"completed_playback_seq ({self.completed_playback_seq})."
            )
        if len(set(self.confirmed_topic_ids)) != len(self.confirmed_topic_ids):
            raise ValueError("confirmed_topic_ids không được chứa topic_id trùng lặp.")
        if len(set(self.sku_refs)) != len(self.sku_refs):
            raise ValueError("sku_refs không được chứa sku_id trùng lặp.")
        return self


class AckGroundedHistorySnapshot(BaseModel):
    """Ảnh chụp bất biến toàn vẹn lịch sử phát sóng gắn ACK phục vụ Window-`W` (`GA-FIX-07/08`).

    Mọi biến thể cố tình làm sai lệch `total_completed_playbacks`, trùng `playback_event_id` hoặc
    trùng `turn_id` (kể cả khi khác `playback_event_id`) đều bị từ chối ở cấp validator.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    contract_version: ContractVersion = CONTRACT_VERSION
    tenant_id: NonBlankStr
    session_id: NonBlankStr
    session_epoch: StrictPositiveInt
    window_size: Annotated[StrictInt, Field(ge=1, le=MAX_PLAYED_HISTORY_WINDOW)] = (
        DEFAULT_PLAYED_HISTORY_WINDOW
    )
    total_completed_playbacks: StrictNonNegInt = 0
    seen_playback_event_ids: frozenset[NonBlankStr] = Field(default_factory=frozenset)
    seen_completed_turn_ids: frozenset[NonBlankStr] = Field(default_factory=frozenset)
    recent_records: tuple[AckGroundedTurnRecord, ...] = ()
    attempted_turn_by_playback_seq: tuple[tuple[StrictNonNegInt, StrictNonNegInt], ...] = ()
    completed_event_turn_pairs: tuple[tuple[NonBlankStr, NonBlankStr], ...] = ()
    last_ack_occurred_at: Optional[StrictAwareDatetime] = None

    @model_validator(mode="after")
    def validate_history_integrity(self) -> AckGroundedHistorySnapshot:
        """Kiểm định chặt chống tamper bộ đếm, trùng ID và ánh xạ 2 domain."""
        if (
            not isinstance(self.seen_playback_event_ids, frozenset)
            or not isinstance(self.seen_completed_turn_ids, frozenset)
            or not isinstance(self.recent_records, tuple)
            or not isinstance(self.attempted_turn_by_playback_seq, tuple)
            or not isinstance(self.completed_event_turn_pairs, tuple)
        ):
            raise ValueError("AckGroundedHistorySnapshot chứa container không bất biến.")

        total = self.total_completed_playbacks
        if len(self.seen_playback_event_ids) != total:
            raise ValueError(
                f"total_completed_playbacks ({total}) không khớp số lượng "
                f"seen_playback_event_ids ({len(self.seen_playback_event_ids)})."
            )
        if len(self.seen_completed_turn_ids) != total:
            raise ValueError(
                f"total_completed_playbacks ({total}) không khớp số lượng "
                f"seen_completed_turn_ids ({len(self.seen_completed_turn_ids)})."
            )
        if len(self.attempted_turn_by_playback_seq) != total:
            raise ValueError(
                f"total_completed_playbacks ({total}) không khớp độ dài "
                f"attempted_turn_by_playback_seq ({len(self.attempted_turn_by_playback_seq)})."
            )
        expected_recent_len = min(total, self.window_size)
        if total > expected_recent_len and not self.completed_event_turn_pairs:
            raise ValueError(
                f"AckGroundedHistorySnapshot đã cắt ngắn cửa sổ (total_completed_playbacks={total} > "
                f"window_size={self.window_size}) bắt buộc phải có đầy đủ completed_event_turn_pairs "
                f"({total} cặp) để khôi phục chống replay không mất mát."
            )
        if self.completed_event_turn_pairs:
            if len(self.completed_event_turn_pairs) != total:
                raise ValueError(
                    f"completed_event_turn_pairs có độ dài ({len(self.completed_event_turn_pairs)}) "
                    f"không khớp total_completed_playbacks ({total})."
                )
            pair_ev_map: dict[str, str] = {}
            pair_turn_map: dict[str, str] = {}
            for ev_id, turn_id in self.completed_event_turn_pairs:
                if ev_id not in self.seen_playback_event_ids or turn_id not in self.seen_completed_turn_ids:
                    raise ValueError(
                        f"completed_event_turn_pairs chứa cặp ({ev_id}, {turn_id}) ngoài tập ID đã ghi nhận."
                    )
                if ev_id in pair_ev_map or turn_id in pair_turn_map:
                    raise ValueError(
                        f"completed_event_turn_pairs chứa ánh xạ trùng lặp hoặc xung đột tại ({ev_id}, {turn_id})."
                    )
                pair_ev_map[ev_id] = turn_id
                pair_turn_map[turn_id] = ev_id
            for rec in self.recent_records:
                if pair_ev_map.get(rec.playback_event_id) != rec.turn_id:
                    raise ValueError(
                        f"recent_records chứa ({rec.playback_event_id}, {rec.turn_id}) lệch completed_event_turn_pairs."
                    )
        if self.last_ack_occurred_at is not None:
            if total == 0:
                raise ValueError(
                    "last_ack_occurred_at phải là None khi total_completed_playbacks == 0."
                )
            if self.recent_records and self.last_ack_occurred_at < self.recent_records[-1].occurred_at:
                raise ValueError(
                    "last_ack_occurred_at không được nhỏ hơn occurred_at của bản ghi gần nhất."
                )

        # Kiểm tra ánh xạ 0..total-1 sang attempted_turn_index tăng dần hợp lệ và >= seq.
        seq_to_attempt: dict[int, int] = {}
        prev_attempt = -1
        for expected_seq, pair in enumerate(self.attempted_turn_by_playback_seq):
            if not isinstance(pair, tuple) or len(pair) != 2:
                raise ValueError("Phần tử attempted_turn_by_playback_seq phải là cặp 2 số nguyên.")
            seq, attempt_idx = pair
            if seq != expected_seq:
                raise ValueError(
                    f"attempted_turn_by_playback_seq phải liên tục 0..{total - 1}, "
                    f"tại vị trí {expected_seq} nhận được {seq}."
                )
            if attempt_idx < seq:
                raise ValueError(
                    f"attempted_turn_index ({attempt_idx}) không được nhỏ hơn completed_playback_seq ({seq})."
                )
            if attempt_idx < prev_attempt:
                raise ValueError(
                    f"attempted_turn_index ({attempt_idx}) đi ngược chiều so với lượt trước ({prev_attempt})."
                )
            prev_attempt = attempt_idx
            seq_to_attempt[seq] = attempt_idx

        if len(self.recent_records) != expected_recent_len:
            raise ValueError(
                f"recent_records có độ dài ({len(self.recent_records)}) không khớp "
                f"min(total_completed_playbacks={total}, window_size={self.window_size})={expected_recent_len}."
            )

        seen_recent_events: set[str] = set()
        seen_recent_turns: set[str] = set()
        start_seq = total - expected_recent_len
        for offset, rec in enumerate(self.recent_records):
            expected_seq = start_seq + offset
            if rec.completed_playback_seq != expected_seq:
                raise ValueError(
                    f"recent_records[{offset}] có completed_playback_seq={rec.completed_playback_seq}, "
                    f"kỳ vọng {expected_seq}."
                )
            if rec.playback_event_id in seen_recent_events:
                raise ValueError(
                    f"recent_records chứa playback_event_id trùng lặp: '{rec.playback_event_id}'."
                )
            seen_recent_events.add(rec.playback_event_id)
            if rec.turn_id in seen_recent_turns:
                raise ValueError(
                    f"recent_records chứa turn_id trùng lặp: '{rec.turn_id}'."
                )
            seen_recent_turns.add(rec.turn_id)
            if rec.playback_event_id not in self.seen_playback_event_ids:
                raise ValueError(
                    f"recent_records chứa playback_event_id '{rec.playback_event_id}' thiếu trong seen_playback_event_ids."
                )
            if rec.turn_id not in self.seen_completed_turn_ids:
                raise ValueError(
                    f"recent_records chứa turn_id '{rec.turn_id}' thiếu trong seen_completed_turn_ids."
                )
            mapped_attempt = seq_to_attempt.get(rec.completed_playback_seq)
            if mapped_attempt != rec.attempted_turn_index:
                raise ValueError(
                    f"attempted_turn_index của seq={rec.completed_playback_seq} ({rec.attempted_turn_index}) "
                    f"không khớp ánh xạ ({mapped_attempt})."
                )
        return self

    def attempted_turn_map(self) -> MappingProxyType[int, int]:
        """Trả về khung nhìn chỉ đọc từ `completed_playback_seq` sang `attempted_turn_index`."""
        return MappingProxyType(dict(self.attempted_turn_by_playback_seq))

    def attempted_turn_index_for_playback_seq(self, playback_seq: int) -> Optional[int]:
        """Tra cứu `attempted_turn_index` ứng với một `completed_playback_seq` đã xác nhận."""
        if isinstance(playback_seq, bool) or not isinstance(playback_seq, int) or playback_seq < 0:
            return None
        if playback_seq >= self.total_completed_playbacks:
            return None
        return self.attempted_turn_by_playback_seq[playback_seq][1]

    def has_playback_seq_exited_window(self, playback_seq: int) -> bool:
        """Kiểm tra `playback_seq` đã trượt ra khỏi cửa sổ `W` hay chưa (`N - idx > W`)."""
        seq = _validate_strict_non_neg_int(playback_seq, "playback_seq")
        if seq >= self.total_completed_playbacks:
            raise ValueError(
                f"playback_seq ({seq}) chưa tồn tại trong lịch sử (total={self.total_completed_playbacks})."
            )
        return (self.total_completed_playbacks - seq) > self.window_size


class AckGroundedProgressTracker:
    """Bộ theo dõi tiến độ phát sóng chỉ chấp nhận sự kiện đã áp dụng thành công từ P04/harness."""

    def __init__(
        self,
        *,
        tenant_id: str,
        session_id: str,
        session_epoch: int,
        window_size: int = DEFAULT_PLAYED_HISTORY_WINDOW,
    ) -> None:
        """Khởi tạo bộ theo dõi gắn chặt `(tenant_id, session_id, session_epoch)` và kích thước `W`."""
        self._tenant_id: str = _validate_non_blank(tenant_id, "tenant_id")
        self._session_id: str = _validate_non_blank(session_id, "session_id")
        self._session_epoch: int = _validate_strict_positive_int(session_epoch, "session_epoch")
        valid_ws = _validate_strict_positive_int(window_size, "window_size")
        if valid_ws > MAX_PLAYED_HISTORY_WINDOW:
            raise ValueError(
                f"window_size ({valid_ws}) vượt quá MAX_PLAYED_HISTORY_WINDOW ({MAX_PLAYED_HISTORY_WINDOW})."
            )
        self._window_size: int = valid_ws
        self._total_completed_playbacks: int = 0
        self._seen_playback_event_ids: set[str] = set()
        self._seen_completed_turn_ids: set[str] = set()
        self._event_to_turn: dict[str, str] = {}
        self._turn_to_event: dict[str, str] = {}
        self._recent_records: list[AckGroundedTurnRecord] = []
        self._attempted_turn_by_playback_seq: list[tuple[int, int]] = []
        self._last_ack_occurred_at: Optional[datetime] = None

    @property
    def tenant_id(self) -> str:
        """Mã tenant gắn với tracker."""
        return self._tenant_id

    @property
    def session_id(self) -> str:
        """Mã phiên gắn với tracker."""
        return self._session_id

    @property
    def session_epoch(self) -> int:
        """Thế hệ phiên gắn với tracker."""
        return self._session_epoch

    @property
    def window_size(self) -> int:
        """Kích thước cửa sổ `W`."""
        return self._window_size

    @property
    def total_completed_playbacks(self) -> int:
        """Tổng số lượt phát sóng hoàn tất thực sự (không giảm khi cắt cửa sổ)."""
        return self._total_completed_playbacks

    def record_applied_ack(
        self,
        ack_result: PlaybackAckResult,
        apply_result: PlaybackApplyResult,
        *,
        attempted_turn_index: int,
        is_fallback_or_bridge: bool = False,
    ) -> Optional[AckGroundedTurnRecord]:
        """Ghi nhận một lượt phát hoàn tất khi và chỉ khi ACK & apply_result đều xác nhận `APPLIED`.

        Args:
            ack_result: Kết quả ACK từ bus phát sóng P04/mock.
            apply_result: Kết quả đối chiếu 5 lớp từ harness phiên.
            attempted_turn_index: Chỉ số lượt thử thực thi hiện tại (`>= 0`).
            is_fallback_or_bridge: Đánh dấu lượt phát là câu dự phòng hay câu chuyển tiếp.

        Returns:
            Optional[AckGroundedTurnRecord]: Bản ghi mới tạo nếu hợp lệ và chưa trùng lặp;
                `None` nếu ACK không phải `APPLIED`/`COMPLETED` hoặc trùng `playback_event_id`/`turn_id`.

        Raises:
            TypeError: Nếu kiểu tham số không hợp lệ.
            ValueError: Nếu lệch `(tenant_id, session_id, session_epoch)`, mâu thuẫn trạng thái
                `apply_result` vs `ack_result`, hoặc `attempted_turn_index` không hợp lệ.
        """
        if not isinstance(ack_result, PlaybackAckResult):
            raise TypeError(
                f"ack_result phải là PlaybackAckResult, nhận được {type(ack_result).__name__}."
            )
        if not isinstance(apply_result, PlaybackApplyResult):
            raise TypeError(
                f"apply_result phải là PlaybackApplyResult, nhận được {type(apply_result).__name__}."
            )
        if not isinstance(is_fallback_or_bridge, bool):
            raise ValueError("is_fallback_or_bridge phải là bool thuần túy.")
        attempt_idx = _validate_strict_non_neg_int(attempted_turn_index, "attempted_turn_index")

        validated_ack = _deep_revalidate(ack_result)
        validated_apply = _deep_revalidate(apply_result)
        cp = validated_apply.checkpoint
        if (
            cp.tenant_id != self._tenant_id
            or cp.session_id != self._session_id
            or cp.session_epoch != self._session_epoch
        ):
            raise ValueError(
                "apply_result.checkpoint lệch (tenant_id, session_id, session_epoch) với tracker."
            )

        # Chỉ chấp nhận khi đồng thời applied=True, APPLIED, COMPLETED và event != None.
        if not validated_apply.applied or validated_apply.status != AckApplyStatus.APPLIED:
            return None

        if validated_ack.outcome != PlaybackOutcomeStatus.COMPLETED or validated_ack.event is None:
            raise ValueError(
                "apply_result báo APPLIED nhưng ack_result không phải outcome=COMPLETED kèm event."
            )

        event = validated_ack.event
        if (
            event.tenant_id != self._tenant_id
            or event.session_id != self._session_id
            or event.session_epoch != self._session_epoch
        ):
            raise ValueError(
                "PlaybackCompleted event lệch (tenant_id, session_id, session_epoch) với tracker."
            )

        # Đối chiếu chéo provenance giữa ACK và PlaybackApplyResult (`GB-REV-06`, chống ghép ACK A + ApplyResult B).
        if validated_ack.plan_revision is not None and validated_ack.plan_revision != cp.plan_revision:
            raise ValueError(
                f"ack_result.plan_revision ({validated_ack.plan_revision}) không khớp "
                f"apply_result.checkpoint.plan_revision ({cp.plan_revision})."
            )
        if cp.updated_at != event.occurred_at:
            raise ValueError(
                "apply_result.checkpoint.updated_at không khớp với PlaybackCompleted.occurred_at."
            )
        if event.chunk_id is not None:
            if cp.last_playback_event_id != event.playback_event_id:
                raise ValueError(
                    f"apply_result.checkpoint.last_playback_event_id ('{cp.last_playback_event_id}') "
                    f"không khớp với ACK playback_event_id ('{event.playback_event_id}')."
                )
            if cp.last_completed_chunk_id != event.chunk_id:
                raise ValueError(
                    f"apply_result.checkpoint.last_completed_chunk_id ('{cp.last_completed_chunk_id}') "
                    f"không khớp với ACK chunk_id ('{event.chunk_id}')."
                )

        # Phát hiện xung đột provenance khi cùng turn_id mang playback_event_id khác hoặc ngược lại.
        ev_id = event.playback_event_id
        turn_id = event.turn_id
        known_turn = self._event_to_turn.get(ev_id)
        known_ev = self._turn_to_event.get(turn_id)
        if known_turn is not None and known_turn != turn_id:
            raise ValueError(
                f"Xung đột provenance: playback_event_id='{ev_id}' từng gắn turn_id='{known_turn}', "
                f"không khớp turn_id='{turn_id}'."
            )
        if known_ev is not None and known_ev != ev_id:
            raise ValueError(
                f"Xung đột provenance: turn_id='{turn_id}' đã hoàn tất ở playback_event_id='{known_ev}', "
                f"từ chối replay/ghi đè bằng playback_event_id='{ev_id}'."
            )
        if ev_id in self._seen_playback_event_ids and turn_id not in self._seen_completed_turn_ids:
            raise ValueError(
                f"Xung đột provenance: playback_event_id='{ev_id}' đã ghi nhận nhưng turn_id='{turn_id}' mới."
            )
        if turn_id in self._seen_completed_turn_ids and ev_id not in self._seen_playback_event_ids:
            raise ValueError(
                f"Xung đột provenance: turn_id='{turn_id}' đã hoàn tất trước đó nhưng dùng playback_event_id='{ev_id}' khác."
            )

        # Replay idempotent đúng cặp (playback_event_id, turn_id) đã hoàn tất -> trả None, không tăng bộ đếm.
        if ev_id in self._seen_playback_event_ids and turn_id in self._seen_completed_turn_ids:
            return None

        if self._last_ack_occurred_at is not None and event.occurred_at < self._last_ack_occurred_at:
            raise ValueError(
                f"ACK mới đến sai thứ tự thời gian (stale): event.occurred_at={event.occurred_at.isoformat()} "
                f"< last_ack_occurred_at={self._last_ack_occurred_at.isoformat()}."
            )

        seq = self._total_completed_playbacks
        if validated_apply.played_history_count < seq + 1:
            raise ValueError(
                f"apply_result.played_history_count ({validated_apply.played_history_count}) "
                f"nhỏ hơn tổng số lượt phát kỳ vọng ({seq + 1})."
            )
        if attempt_idx < seq:
            raise ValueError(
                f"attempted_turn_index ({attempt_idx}) không được nhỏ hơn completed_playback_seq ({seq})."
            )
        if self._attempted_turn_by_playback_seq:
            prev_attempt = self._attempted_turn_by_playback_seq[-1][1]
            if attempt_idx < prev_attempt:
                raise ValueError(
                    f"attempted_turn_index ({attempt_idx}) không được nhỏ hơn lượt hoàn tất trước ({prev_attempt})."
                )

        unique_topics = tuple(dict.fromkeys(t.strip() for t in event.confirmed_topic_ids if t.strip()))
        unique_skus = tuple(dict.fromkeys(s.strip() for s in event.sku_refs if s.strip()))

        record = AckGroundedTurnRecord(
            completed_playback_seq=seq,
            attempted_turn_index=attempt_idx,
            playback_event_id=ev_id,
            turn_id=turn_id,
            candidate_id=event.candidate_id,
            chunk_id=event.chunk_id,
            confirmed_topic_ids=unique_topics,
            sku_refs=unique_skus,
            is_fallback_or_bridge=is_fallback_or_bridge,
            occurred_at=event.occurred_at,
        )

        self._total_completed_playbacks = seq + 1
        self._seen_playback_event_ids.add(ev_id)
        self._seen_completed_turn_ids.add(turn_id)
        self._event_to_turn[ev_id] = turn_id
        self._turn_to_event[turn_id] = ev_id
        self._attempted_turn_by_playback_seq.append((seq, attempt_idx))
        self._recent_records.append(record)
        self._last_ack_occurred_at = event.occurred_at
        if len(self._recent_records) > self._window_size:
            self._recent_records = self._recent_records[-self._window_size :]
        return record

    def to_snapshot(self) -> AckGroundedHistorySnapshot:
        """Xuất bản chụp bất biến đã qua `model_validate` toàn phần."""
        return AckGroundedHistorySnapshot.model_validate(
            {
                "contract_version": CONTRACT_VERSION,
                "tenant_id": self._tenant_id,
                "session_id": self._session_id,
                "session_epoch": self._session_epoch,
                "window_size": self._window_size,
                "total_completed_playbacks": self._total_completed_playbacks,
                "seen_playback_event_ids": frozenset(self._seen_playback_event_ids),
                "seen_completed_turn_ids": frozenset(self._seen_completed_turn_ids),
                "recent_records": tuple(_normalize_value_for_revalidation(r) for r in self._recent_records),
                "attempted_turn_by_playback_seq": tuple(self._attempted_turn_by_playback_seq),
                "completed_event_turn_pairs": tuple(sorted(self._event_to_turn.items())),
                "last_ack_occurred_at": self._last_ack_occurred_at,
            }
        )

    @classmethod
    def from_snapshot(cls, snapshot: AckGroundedHistorySnapshot) -> AckGroundedProgressTracker:
        """Khôi phục tracker từ `AckGroundedHistorySnapshot` qua `model_validate` sâu (chặn bypass)."""
        if not isinstance(snapshot, AckGroundedHistorySnapshot):
            raise TypeError(
                f"snapshot phải là AckGroundedHistorySnapshot, nhận được {type(snapshot).__name__}."
            )
        validated = _deep_revalidate(snapshot)
        tracker = cls(
            tenant_id=validated.tenant_id,
            session_id=validated.session_id,
            session_epoch=validated.session_epoch,
            window_size=validated.window_size,
        )
        tracker._total_completed_playbacks = validated.total_completed_playbacks
        tracker._seen_playback_event_ids = set(validated.seen_playback_event_ids)
        tracker._seen_completed_turn_ids = set(validated.seen_completed_turn_ids)
        if validated.completed_event_turn_pairs:
            tracker._event_to_turn = {
                ev_id: t_id for ev_id, t_id in validated.completed_event_turn_pairs
            }
            tracker._turn_to_event = {
                t_id: ev_id for ev_id, t_id in validated.completed_event_turn_pairs
            }
        elif len(validated.recent_records) == validated.total_completed_playbacks:
            tracker._event_to_turn = {
                r.playback_event_id: r.turn_id for r in validated.recent_records
            }
            tracker._turn_to_event = {
                r.turn_id: r.playback_event_id for r in validated.recent_records
            }
        else:
            raise ValueError(
                "AckGroundedHistorySnapshot bị cắt ngắn nhưng thiếu completed_event_turn_pairs đầy đủ; "
                "từ chối khôi phục fail-closed."
            )
        if (
            len(tracker._event_to_turn) != validated.total_completed_playbacks
            or len(tracker._turn_to_event) != validated.total_completed_playbacks
            or set(tracker._event_to_turn.keys()) != tracker._seen_playback_event_ids
            or set(tracker._turn_to_event.keys()) != tracker._seen_completed_turn_ids
        ):
            raise ValueError(
                "Không thể khôi phục song ánh danh tính ACK đầy đủ khớp seen_playback_event_ids và seen_completed_turn_ids."
            )
        tracker._recent_records = list(validated.recent_records)
        tracker._attempted_turn_by_playback_seq = list(validated.attempted_turn_by_playback_seq)
        tracker._last_ack_occurred_at = (
            validated.last_ack_occurred_at
            if validated.last_ack_occurred_at is not None
            else (validated.recent_records[-1].occurred_at if validated.recent_records else None)
        )
        return tracker


# ---------------------------------------------------------------------------
# Lossless Multi-Cause Ledger Contracts (GA-FIX-05, GA-FIX-06, GA-FIX-13)
# ---------------------------------------------------------------------------


class ConflictFindingReference(BaseModel):
    """Tham chiếu một phát hiện mâu thuẫn chưa giải quyết gắn `SnapshotVersions` riêng (`GA-FIX-05`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    finding_id: NonBlankStr
    snapshot_versions: SnapshotVersions
    severity: ConflictSeverity


class OwnerActionOccurrence(BaseModel):
    """Một phát sinh `OWNER_ACTION_REQUIRED` độc lập kèm revision/version nguồn (`FINAL-01`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    origin_plan_revision: StrictPositiveInt
    blocked_at_turn_index: StrictNonNegInt
    snapshot_versions: Optional[SnapshotVersions] = None
    details: NonBlankStr


def _owner_occurrence_key(occ: OwnerActionOccurrence) -> tuple[int, Optional[tuple[int, int, int]], str]:
    sv_tuple = (
        (
            occ.snapshot_versions.knowledge_version,
            occ.snapshot_versions.ocop_version,
            occ.snapshot_versions.rights_version,
        )
        if occ.snapshot_versions is not None
        else None
    )
    return (occ.origin_plan_revision, sv_tuple, occ.details)


def _owner_occurrence_sort_key(
    occ: OwnerActionOccurrence,
) -> tuple[int, bool, int, int, int, str, int]:
    sv = occ.snapshot_versions
    return (
        occ.origin_plan_revision,
        sv is not None,
        sv.knowledge_version if sv is not None else 0,
        sv.ocop_version if sv is not None else 0,
        sv.rights_version if sv is not None else 0,
        occ.details,
        occ.blocked_at_turn_index,
    )


def _merge_owner_action_occurrences(
    occs: Iterable[OwnerActionOccurrence],
) -> tuple[OwnerActionOccurrence, ...]:
    by_key: dict[tuple[int, Optional[tuple[int, int, int]], str], OwnerActionOccurrence] = {}
    for occ in occs:
        k = _owner_occurrence_key(occ)
        prev = by_key.get(k)
        if prev is None or occ.blocked_at_turn_index < prev.blocked_at_turn_index:
            by_key[k] = occ
    return tuple(sorted(by_key.values(), key=_owner_occurrence_sort_key))


def _effective_owner_action_occurrences(
    cause: TopicBlockCauseRecord,
) -> tuple[OwnerActionOccurrence, ...]:
    if cause.owner_action_occurrences:
        return cause.owner_action_occurrences
    return (
        OwnerActionOccurrence(
            origin_plan_revision=cause.latest_origin_plan_revision or cause.origin_plan_revision,
            blocked_at_turn_index=cause.blocked_at_turn_index,
            snapshot_versions=cause.snapshot_versions,
            details=cause.details,
        ),
    )


class TopicBlockCauseRecord(BaseModel):
    """Bản ghi bất biến một nguyên nhân chặn cụ thể bên trong sổ cái đa nguyên nhân."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    reason: TopicBlockReason
    scope: TopicBlockScope
    origin_plan_revision: StrictPositiveInt
    latest_origin_plan_revision: Optional[StrictPositiveInt] = None
    blocked_at_turn_index: StrictNonNegInt
    cooldown_until_turn_index: Optional[StrictNonNegInt] = None
    blocking_playback_seq_indices: tuple[StrictNonNegInt, ...] = ()
    blocking_played_attempted_turn_indices: tuple[StrictNonNegInt, ...] = ()
    blocking_turn_ids: tuple[NonBlankStr, ...] = ()
    snapshot_versions: Optional[SnapshotVersions] = None
    conflict_findings: tuple[ConflictFindingReference, ...] = ()
    owner_action_occurrences: tuple[OwnerActionOccurrence, ...] = ()
    prohibited_decision_id: OptionalNonBlankStr = None
    details: NonBlankStr

    @model_validator(mode="after")
    def validate_cause_invariants(self) -> TopicBlockCauseRecord:
        """Kiểm định quan hệ reason-scope, cooldown, version và tính hợp lệ chỉ số lượt."""
        if (
            not isinstance(self.blocking_playback_seq_indices, tuple)
            or not isinstance(self.blocking_played_attempted_turn_indices, tuple)
            or not isinstance(self.blocking_turn_ids, tuple)
            or not isinstance(self.conflict_findings, tuple)
            or not isinstance(self.owner_action_occurrences, tuple)
        ):
            raise ValueError("TopicBlockCauseRecord chứa container không bất biến.")
        if (
            self.latest_origin_plan_revision is not None
            and self.latest_origin_plan_revision < self.origin_plan_revision
        ):
            raise ValueError(
                f"latest_origin_plan_revision ({self.latest_origin_plan_revision}) không được nhỏ hơn "
                f"origin_plan_revision ({self.origin_plan_revision})."
            )
        if self.owner_action_occurrences:
            if self.reason != TopicBlockReason.OWNER_ACTION_REQUIRED:
                raise ValueError(
                    "owner_action_occurrences chỉ hợp lệ cho TopicBlockReason.OWNER_ACTION_REQUIRED."
                )
            eff_latest_origin = self.latest_origin_plan_revision or self.origin_plan_revision
            for occ in self.owner_action_occurrences:
                if occ.origin_plan_revision < self.origin_plan_revision or occ.origin_plan_revision > eff_latest_origin:
                    raise ValueError(
                        f"owner_action_occurrences chứa origin_plan_revision={occ.origin_plan_revision} ngoài "
                        f"[{self.origin_plan_revision}, {eff_latest_origin}]."
                    )

        expected_scope = _REASON_TO_SCOPE[self.reason]
        if self.scope != expected_scope:
            raise ValueError(
                f"TopicBlockReason.{self.reason.value} bắt buộc dùng scope={expected_scope.value}, "
                f"nhận được {self.scope.value}."
            )

        if self.reason == TopicBlockReason.TEMPORARILY_UNAVAILABLE:
            if self.cooldown_until_turn_index is None:
                raise ValueError(
                    "TEMPORARILY_UNAVAILABLE bắt buộc phải đặt cooldown_until_turn_index."
                )

        if (
            self.cooldown_until_turn_index is not None
            and self.cooldown_until_turn_index < self.blocked_at_turn_index
        ):
            raise ValueError(
                f"cooldown_until_turn_index ({self.cooldown_until_turn_index}) không được nhỏ hơn "
                f"blocked_at_turn_index ({self.blocked_at_turn_index})."
            )

        if len(set(self.blocking_playback_seq_indices)) != len(self.blocking_playback_seq_indices):
            raise ValueError("blocking_playback_seq_indices không được chứa chỉ số trùng lặp.")
        if len(set(self.blocking_played_attempted_turn_indices)) != len(
            self.blocking_played_attempted_turn_indices
        ):
            raise ValueError("blocking_played_attempted_turn_indices không được chứa chỉ số trùng lặp.")
        for played_idx in self.blocking_played_attempted_turn_indices:
            if played_idx > self.blocked_at_turn_index:
                raise ValueError(
                    f"blocking_played_attempted_turn_indices chứa chỉ số ({played_idx}) > "
                    f"blocked_at_turn_index ({self.blocked_at_turn_index})."
                )
        if len(set(self.blocking_turn_ids)) != len(self.blocking_turn_ids):
            raise ValueError("blocking_turn_ids không được chứa turn_id trùng lặp.")

        if self.scope == TopicBlockScope.VERSION_BOUNDED:
            if self.snapshot_versions is None and not self.conflict_findings:
                raise ValueError(
                    "CONTRADICTORY_EVIDENCE (VERSION_BOUNDED) bắt buộc phải có snapshot_versions hoặc conflict_findings."
                )

        seen_finding_keys: set[tuple[str, int, int, int, str]] = set()
        for cf in self.conflict_findings:
            fkey = (
                cf.finding_id,
                cf.snapshot_versions.knowledge_version,
                cf.snapshot_versions.ocop_version,
                cf.snapshot_versions.rights_version,
                cf.severity.value,
            )
            if fkey in seen_finding_keys:
                raise ValueError(
                    f"conflict_findings chứa bản ghi trùng lặp hoàn toàn cho finding_id='{cf.finding_id}'."
                )
            seen_finding_keys.add(fkey)
        return self


class BlockedTopicLedgerEntry(BaseModel):
    """Mục sổ cái bất biến lưu đầy đủ mọi nguyên nhân đang chặn một `BlockKey` (`GA-FIX-05`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    block_key: BlockKey
    is_mandatory: StrictBool
    topic_content_fingerprint: Sha256HexStr
    causes: tuple[TopicBlockCauseRecord, ...] = Field(min_length=1)
    primary_reason: TopicBlockReason

    @model_validator(mode="after")
    def validate_ledger_entry_invariants(self) -> BlockedTopicLedgerEntry:
        """Bảo đảm tính duy nhất của mỗi `TopicBlockReason` và khớp `primary_reason`."""
        if not isinstance(self.causes, tuple) or not self.causes:
            raise ValueError("BlockedTopicLedgerEntry.causes bắt buộc là tuple không rỗng.")
        seen_reasons: set[TopicBlockReason] = set()
        for cause in self.causes:
            if cause.reason in seen_reasons:
                raise ValueError(
                    f"BlockedTopicLedgerEntry chứa nguyên nhân trùng lặp: '{cause.reason.value}'."
                )
            seen_reasons.add(cause.reason)
        expected_primary = _select_primary_cause(self.causes).reason
        if self.primary_reason != expected_primary:
            raise ValueError(
                f"primary_reason='{self.primary_reason.value}' không khớp phép chiếu ưu tiên "
                f"('{expected_primary.value}')."
            )
        return self

    def all_reasons(self) -> tuple[TopicBlockReason, ...]:
        """Trả về toàn bộ lý do chặn đang hiệu lực sắp theo thứ tự ưu tiên chuẩn giảm dần."""
        return tuple(
            sorted((c.reason for c in self.causes), key=lambda r: (-REASON_PRIORITY[r], r.value))
        )

    def to_canonical_entry(self) -> BlockedTopicEntry:
        """Chiếu nguyên nhân ưu tiên cao nhất sang DTO chuẩn T02 `BlockedTopicEntry`."""
        primary = _select_primary_cause(self.causes)
        # Nếu primary không mang version, kế thừa cận trên version từ các cause có version để phục vụ truy vết.
        sv = primary.snapshot_versions
        if sv is None:
            for cause in _sort_causes(self.causes):
                if cause.snapshot_versions is not None:
                    sv = _merge_snapshot_versions_upper(sv, cause.snapshot_versions)
        if sv is None and primary.conflict_findings:
            for cf in primary.conflict_findings:
                sv = _merge_snapshot_versions_upper(sv, cf.snapshot_versions)
        return BlockedTopicEntry(
            block_key=self.block_key,
            evidence_knowledge_version=sv.knowledge_version if sv is not None else None,
            ocop_version=sv.ocop_version if sv is not None else None,
            rights_version=sv.rights_version if sv is not None else None,
            reason=primary.reason,
            scope=primary.scope,
            blocked_at_turn_index=primary.blocked_at_turn_index,
            blocking_played_turn_indices=primary.blocking_played_attempted_turn_indices,
            cooldown_until_turn_index=primary.cooldown_until_turn_index,
            blocking_turn_ids=primary.blocking_turn_ids,
            details=primary.details,
            is_mandatory=self.is_mandatory,
        )


class BlockedTopicLedgerSnapshot(BaseModel):
    """Ảnh chụp toàn bộ sổ cái đa nguyên nhân kèm phép chiếu T02 và lịch sử đã di trú (`retired`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    contract_version: ContractVersion = CONTRACT_VERSION
    tenant_id: NonBlankStr
    session_id: NonBlankStr
    plan_id: NonBlankStr
    plan_revision: Optional[StrictPositiveInt] = None
    entries: tuple[BlockedTopicLedgerEntry, ...] = ()
    retired_audit_entries: tuple[BlockedTopicLedgerEntry, ...] = ()
    canonical_projection: BlockedTopicRegistrySnapshot

    @model_validator(mode="after")
    def validate_ledger_and_projection_consistency(self) -> BlockedTopicLedgerSnapshot:
        """Kiểm định scope, chống trùng `BlockKey` và khớp chính xác 1-1 với `canonical_projection`."""
        if not isinstance(self.entries, tuple) or not isinstance(self.retired_audit_entries, tuple):
            raise ValueError("entries và retired_audit_entries phải là tuple bất biến.")

        seen_keys: set[BlockKey] = set()
        expected_canonical_by_key: dict[BlockKey, BlockedTopicEntry] = {}
        for entry in self.entries:
            key = entry.block_key
            if key in seen_keys:
                raise ValueError(
                    f"BlockedTopicLedgerSnapshot chứa BlockKey trùng lặp cho '{key.topic_id}'."
                )
            seen_keys.add(key)
            if (
                key.tenant_id != self.tenant_id
                or key.session_id != self.session_id
                or key.plan_id != self.plan_id
            ):
                raise ValueError("BlockedTopicLedgerEntry lệch (tenant_id, session_id, plan_id).")
            if self.plan_revision is not None and key.plan_revision != self.plan_revision:
                raise ValueError(
                    f"BlockedTopicLedgerEntry có plan_revision={key.plan_revision} không khớp "
                    f"ledger.plan_revision={self.plan_revision}."
                )
            expected_canonical_by_key[key] = entry.to_canonical_entry()

        for retired in self.retired_audit_entries:
            rkey = retired.block_key
            if (
                rkey.tenant_id != self.tenant_id
                or rkey.session_id != self.session_id
                or rkey.plan_id != self.plan_id
            ):
                raise ValueError("retired_audit_entries chứa bản ghi lệch (tenant_id, session_id, plan_id).")

        proj = self.canonical_projection
        if (
            proj.tenant_id != self.tenant_id
            or proj.session_id != self.session_id
            or proj.plan_id != self.plan_id
            or proj.plan_revision != self.plan_revision
        ):
            raise ValueError("canonical_projection lệch scope với BlockedTopicLedgerSnapshot.")

        actual_canonical_by_key = dict(proj.entries_by_key())
        if actual_canonical_by_key != expected_canonical_by_key:
            raise ValueError(
                "canonical_projection không khớp chính xác với phép chiếu primary từ BlockedTopicLedgerSnapshot.entries."
            )
        return self


# ---------------------------------------------------------------------------
# Operation Request / Context / Outcome DTOs
# ---------------------------------------------------------------------------


class TopicBlockRequest(BaseModel):
    """Yêu cầu đăng ký chặn một chủ đề đưa vào `BlockedTopicRegistry.register_block()`."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    block_key: BlockKey
    reason: TopicBlockReason
    blocked_at_turn_index: StrictNonNegInt
    details: NonBlankStr
    blocking_turn_ids: tuple[NonBlankStr, ...] = ()
    cooldown_until_turn_index: Optional[StrictNonNegInt] = None
    blocking_playback_seq_indices: tuple[StrictNonNegInt, ...] = ()
    ack_history: Optional[AckGroundedHistorySnapshot] = None
    snapshot_versions: Optional[SnapshotVersions] = None
    conflict_findings: tuple[ConflictFindingReference, ...] = ()
    prohibited_check_result: Optional[ProhibitedTopicCheckResult] = None
    # Bỏ qua cờ caller để khóa bất biến `is_mandatory` luôn lấy từ `StoryPlan` (`GA-FIX-05`).
    caller_is_mandatory_hint: Optional[StrictBool] = None


class RegistryMutationResult(BaseModel):
    """Kết quả bất biến sau một lần gọi `BlockedTopicRegistry.register_block()`."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    applied: StrictBool
    rejected_already_completed: StrictBool = False
    idempotent_noop: StrictBool = False
    ledger_snapshot: BlockedTopicLedgerSnapshot
    canonical_snapshot: BlockedTopicRegistrySnapshot
    canonical_delta: BlockedTopicDelta
    entry: Optional[BlockedTopicLedgerEntry] = None


class RevalidationContext(BaseModel):
    """Ngữ cảnh chứng cứ đầu vào cho `BlockedTopicRegistry.revalidate()`."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    tenant_id: NonBlankStr
    session_id: NonBlankStr
    plan_id: NonBlankStr
    plan_revision: StrictPositiveInt
    current_attempted_turn_index: StrictNonNegInt
    ack_history: Optional[AckGroundedHistorySnapshot] = None
    provider_still_unavailable: StrictBool = False
    unavailable_sku_ids: frozenset[NonBlankStr] = Field(default_factory=frozenset)
    current_snapshot_versions_by_sku: tuple[tuple[NonBlankStr, SnapshotVersions], ...] = ()
    verified_new_claim_topic_ids: frozenset[NonBlankStr] = Field(default_factory=frozenset)
    conflict_reports: tuple[EvidenceConflictReport, ...] = ()
    verified_conflict_reports: tuple[VerifiedConflictRevalidationEvidence, ...] = ()
    prohibited_check_results: tuple[ProhibitedTopicCheckResult, ...] = ()
    sku_eligibility_by_sku: tuple[tuple[NonBlankStr, StrictBool], ...] = ()
    topic_content_fingerprints_by_topic: tuple[tuple[NonBlankStr, Sha256HexStr], ...] = ()

    @model_validator(mode="after")
    def validate_context_containers(self) -> RevalidationContext:
        """Bảo đảm không có khóa SKU/topic trùng lặp trong các bảng tra cứu dạng tuple."""
        sku_ver_keys = [k for k, _ in self.current_snapshot_versions_by_sku]
        if len(set(sku_ver_keys)) != len(sku_ver_keys):
            raise ValueError("current_snapshot_versions_by_sku chứa sku_id trùng lặp.")
        sku_elig_keys = [k for k, _ in self.sku_eligibility_by_sku]
        if len(set(sku_elig_keys)) != len(sku_elig_keys):
            raise ValueError("sku_eligibility_by_sku chứa sku_id trùng lặp.")
        topic_fp_keys = [k for k, _ in self.topic_content_fingerprints_by_topic]
        if len(set(topic_fp_keys)) != len(topic_fp_keys):
            raise ValueError("topic_content_fingerprints_by_topic chứa topic_id trùng lặp.")
        return self


class RevalidationOutcome(BaseModel):
    """Kết quả tái kiểm định toàn bộ sổ cái chủ đề bị chặn."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    ledger_snapshot: BlockedTopicLedgerSnapshot
    canonical_snapshot: BlockedTopicRegistrySnapshot
    canonical_delta: BlockedTopicDelta
    fully_unblocked_keys: tuple[BlockKey, ...] = ()
    partially_cleared_reasons: tuple[tuple[BlockKey, tuple[TopicBlockReason, ...]], ...] = ()
    partially_cleared_finding_ids: tuple[tuple[BlockKey, tuple[NonBlankStr, ...]], ...] = ()
    earliest_window_exit_playback_count: Optional[StrictPositiveInt] = None
    remaining_playbacks_until_window_exit: Optional[StrictNonNegInt] = None


class PlanMigrationResult(BaseModel):
    """Kết quả di trú sổ cái sang `plan_revision` mới hơn (`GA-FIX-06`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    old_plan_revision: StrictPositiveInt
    new_plan_revision: StrictPositiveInt
    ledger_snapshot: BlockedTopicLedgerSnapshot
    canonical_snapshot: BlockedTopicRegistrySnapshot
    canonical_delta: BlockedTopicDelta
    retired_entries: tuple[BlockedTopicLedgerEntry, ...] = ()
    migrated_entries: tuple[BlockedTopicLedgerEntry, ...] = ()
    revalidation_outcome: Optional[RevalidationOutcome] = None


# ---------------------------------------------------------------------------
# BlockedTopicRegistry Runtime Lifecycle
# ---------------------------------------------------------------------------


class BlockedTopicRegistry:
    """Sổ đăng ký quản lý vòng đời chủ đề bị chặn đa nguyên nhân gắn với `StoryPlan` `APPROVED`."""

    def __init__(
        self,
        story_plan: StoryPlan,
        *,
        session_id: Optional[str] = None,
    ) -> None:
        """Khởi tạo sổ đăng ký gắn chặt với một `StoryPlan` đã duyệt (`Gate G6`)."""
        if not isinstance(story_plan, StoryPlan):
            raise TypeError(f"story_plan phải là StoryPlan, nhận được {type(story_plan).__name__}.")
        if story_plan.approval_status != StoryPlanApprovalStatus.APPROVED:
            raise ValueError(
                f"BlockedTopicRegistry chỉ chấp nhận StoryPlan APPROVED, nhận được '{story_plan.approval_status.value}'."
            )
        if session_id is not None:
            clean_sid = _validate_non_blank(session_id, "session_id")
            if clean_sid != story_plan.session_id:
                raise ValueError(
                    f"session_id='{clean_sid}' không khớp với StoryPlan.session_id='{story_plan.session_id}'."
                )

        self._story_plan: StoryPlan = _deep_revalidate(story_plan)
        self._topic_index: dict[str, tuple[StoryArc, StoryTopic, bool, str]] = _index_plan_topics(
            self._story_plan
        )
        self._plan_fingerprint: str = compute_story_plan_fingerprint(self._story_plan)
        self._entries: dict[BlockKey, BlockedTopicLedgerEntry] = {}
        self._retired_audit_entries: list[BlockedTopicLedgerEntry] = []

    @property
    def story_plan(self) -> StoryPlan:
        """Kế hoạch `APPROVED` hiện hành đang gắn với sổ đăng ký."""
        return self._story_plan

    @property
    def tenant_id(self) -> str:
        """Mã tenant gắn với sổ đăng ký."""
        return self._story_plan.tenant_id

    @property
    def session_id(self) -> str:
        """Mã phiên gắn với sổ đăng ký."""
        return self._story_plan.session_id

    @property
    def plan_id(self) -> str:
        """Mã `StoryPlan` gắn với sổ đăng ký."""
        return self._story_plan.plan_id

    @property
    def plan_revision(self) -> int:
        """Phiên bản `StoryPlan` hiện hành."""
        return self._story_plan.plan_revision

    def active_blocked_ids(self, sku_id: str) -> frozenset[str]:
        """Truy vấn nhanh các `topic_id` đang bị chặn cho `sku_id` ở revision hiện hành."""
        clean_sku = _validate_non_blank(sku_id, "sku_id")
        return frozenset(
            key.topic_id
            for key in self._entries
            if key.sku_id == clean_sku and key.plan_revision == self._story_plan.plan_revision
        )

    def _build_snapshots(self) -> tuple[BlockedTopicLedgerSnapshot, BlockedTopicRegistrySnapshot]:
        """Xây dựng đồng thời snapshot sổ cái và phép chiếu chuẩn T02 qua `model_validate`."""
        sorted_entries = tuple(
            self._entries[k] for k in sorted(self._entries, key=lambda key: key.as_scope_tuple())
        )
        canonical_entries = tuple(entry.to_canonical_entry() for entry in sorted_entries)
        canonical_snapshot = BlockedTopicRegistrySnapshot.model_validate(
            {
                "contract_version": CONTRACT_VERSION,
                "tenant_id": self._story_plan.tenant_id,
                "session_id": self._story_plan.session_id,
                "plan_id": self._story_plan.plan_id,
                "plan_revision": self._story_plan.plan_revision,
                "entries": tuple(_normalize_value_for_revalidation(e) for e in canonical_entries),
            }
        )
        ledger_snapshot = BlockedTopicLedgerSnapshot.model_validate(
            {
                "contract_version": CONTRACT_VERSION,
                "tenant_id": self._story_plan.tenant_id,
                "session_id": self._story_plan.session_id,
                "plan_id": self._story_plan.plan_id,
                "plan_revision": self._story_plan.plan_revision,
                "entries": tuple(_normalize_value_for_revalidation(e) for e in sorted_entries),
                "retired_audit_entries": tuple(
                    _normalize_value_for_revalidation(r) for r in self._retired_audit_entries
                ),
                "canonical_projection": _normalize_value_for_revalidation(canonical_snapshot),
            }
        )
        return ledger_snapshot, canonical_snapshot

    def to_ledger_snapshot(self) -> BlockedTopicLedgerSnapshot:
        """Xuất ảnh chụp sổ cái đa nguyên nhân bất biến."""
        ledger_snap, _ = self._build_snapshots()
        return ledger_snap

    def to_canonical_snapshot(self) -> BlockedTopicRegistrySnapshot:
        """Xuất ảnh chụp phép chiếu chuẩn T02 bất biến."""
        _, canonical_snap = self._build_snapshots()
        return canonical_snap

    @classmethod
    def from_ledger_snapshot(
        cls,
        story_plan: StoryPlan,
        ledger_snapshot: BlockedTopicLedgerSnapshot,
    ) -> BlockedTopicRegistry:
        """Khôi phục `BlockedTopicRegistry` từ `BlockedTopicLedgerSnapshot` qua `model_validate` sâu."""
        if not isinstance(ledger_snapshot, BlockedTopicLedgerSnapshot):
            raise TypeError(
                f"ledger_snapshot phải là BlockedTopicLedgerSnapshot, nhận được {type(ledger_snapshot).__name__}."
            )
        validated_ledger = _deep_revalidate(ledger_snapshot)
        registry = cls(story_plan)
        if (
            validated_ledger.tenant_id != story_plan.tenant_id
            or validated_ledger.session_id != story_plan.session_id
            or validated_ledger.plan_id != story_plan.plan_id
        ):
            raise ValueError("ledger_snapshot lệch (tenant_id, session_id, plan_id) với story_plan.")
        if (
            validated_ledger.plan_revision is not None
            and validated_ledger.plan_revision != story_plan.plan_revision
        ):
            raise ValueError(
                f"ledger_snapshot.plan_revision ({validated_ledger.plan_revision}) không khớp "
                f"story_plan.plan_revision ({story_plan.plan_revision})."
            )

        for entry in validated_ledger.entries:
            key = entry.block_key
            if key.plan_revision != story_plan.plan_revision:
                raise ValueError(
                    f"Entry trong ledger_snapshot có plan_revision={key.plan_revision} không khớp kế hoạch."
                )
            topic_meta = registry._topic_index.get(key.topic_id)
            if topic_meta is None:
                raise ValueError(f"topic_id '{key.topic_id}' trong ledger không tồn tại trong StoryPlan.")
            arc, topic, is_mandatory, topic_fp = topic_meta
            if key.sku_id not in story_plan.pinned_sku_ids or not _is_topic_compatible_with_sku(
                arc, topic, key.sku_id
            ):
                raise ValueError(
                    f"Entry trong ledger cho topic '{key.topic_id}' lệch SKU '{key.sku_id}' so với StoryPlan."
                )
            if entry.is_mandatory != is_mandatory:
                raise ValueError(
                    f"Entry cho '{key.topic_id}' có is_mandatory={entry.is_mandatory} không khớp StoryPlan ({is_mandatory})."
                )
            if entry.topic_content_fingerprint != topic_fp:
                raise ValueError(
                    f"Entry cho '{key.topic_id}' có topic_content_fingerprint không khớp StoryPlan."
                )
            registry._entries[key] = entry

        registry._retired_audit_entries = list(validated_ledger.retired_audit_entries)
        return registry

    def _validate_block_key_against_plan(self, key: BlockKey) -> tuple[StoryArc, StoryTopic, bool, str]:
        """Xác thực 6 chiều `BlockKey` khớp ngữ cảnh và thuộc `StoryPlan` hiện hành."""
        if (
            key.tenant_id != self._story_plan.tenant_id
            or key.session_id != self._story_plan.session_id
            or key.plan_id != self._story_plan.plan_id
            or key.plan_revision != self._story_plan.plan_revision
        ):
            raise ValueError(
                "BlockKey lệch (tenant_id, session_id, plan_id, plan_revision) với BlockedTopicRegistry."
            )
        if key.sku_id not in self._story_plan.pinned_sku_ids:
            raise ValueError(
                f"BlockKey.sku_id='{key.sku_id}' không nằm trong StoryPlan.pinned_sku_ids."
            )
        meta = self._topic_index.get(key.topic_id)
        if meta is None:
            raise ValueError(f"BlockKey.topic_id='{key.topic_id}' không tồn tại trong StoryPlan.")
        arc, topic, is_mandatory, topic_fp = meta
        if not _is_topic_compatible_with_sku(arc, topic, key.sku_id):
            raise ValueError(
                f"Topic '{key.topic_id}' không tương thích với sku_id='{key.sku_id}' trong StoryPlan."
            )
        return arc, topic, is_mandatory, topic_fp

    def _evict_completed_entries(self, completed_ids: frozenset[str]) -> list[BlockKey]:
        """Loại bỏ block tác nghiệp của chủ đề đã `completed`; kiểm định toàn bộ trước khi xóa nguyên tử (`GB-REV-05`)."""
        keys_to_evict: list[BlockKey] = []
        for key in list(self._entries):
            if key.topic_id in completed_ids:
                entry = self._entries[key]
                gov_reasons = [c.reason.value for c in entry.causes if c.reason in _GOVERNANCE_BLOCK_REASONS]
                if gov_reasons:
                    raise ValueError(
                        f"Không thể xóa âm thầm chủ đề '{key.topic_id}' qua completed_topic_ids vì còn "
                        f"nguyên nhân quản trị chưa giải quyết ({gov_reasons})."
                    )
                keys_to_evict.append(key)
        for key in keys_to_evict:
            self._entries.pop(key)
        return keys_to_evict

    def _build_cause_from_request(self, req: TopicBlockRequest) -> TopicBlockCauseRecord:
        """Chuyển đổi và kiểm định `TopicBlockRequest` thành `TopicBlockCauseRecord` chuẩn hóa."""
        key = req.block_key
        reason = req.reason
        scope = _REASON_TO_SCOPE[reason]

        cooldown_until = req.cooldown_until_turn_index
        if reason == TopicBlockReason.TEMPORARILY_UNAVAILABLE and cooldown_until is None:
            # Mặc định cooldown_until == blocked_at_turn_index (GA-FIX-13: turn 5 block -> turn 6 hết cooldown).
            cooldown_until = req.blocked_at_turn_index

        seq_indices: tuple[int, ...] = ()
        played_attempt_indices: tuple[int, ...] = ()
        if reason == TopicBlockReason.NOVELTY_EXHAUSTED_OR_REPETITION:
            if req.ack_history is None:
                raise ValueError(
                    "NOVELTY_EXHAUSTED_OR_REPETITION bắt buộc phải gắn AckGroundedHistorySnapshot (`T05-REQ-01`)."
                )
            ack_hist = _deep_revalidate(req.ack_history)
            if ack_hist.tenant_id != key.tenant_id or ack_hist.session_id != key.session_id:
                raise ValueError("AckGroundedHistorySnapshot lệch (tenant_id, session_id) với BlockKey.")
            if not req.blocking_playback_seq_indices:
                raise ValueError(
                    "NOVELTY_EXHAUSTED_OR_REPETITION bắt buộc phải có ít nhất một blocking_playback_seq_indices."
                )
            mapped_attempts: list[int] = []
            for seq in sorted(set(req.blocking_playback_seq_indices)):
                attempt_idx = ack_hist.attempted_turn_index_for_playback_seq(seq)
                if attempt_idx is None:
                    raise ValueError(
                        f"blocking_playback_seq_indices chứa chỉ số {seq} chưa tồn tại trong AckGroundedHistorySnapshot."
                    )
                if attempt_idx > req.blocked_at_turn_index:
                    raise ValueError(
                        f"playback_seq={seq} ánh xạ tới attempted_turn_index={attempt_idx} > "
                        f"blocked_at_turn_index={req.blocked_at_turn_index}."
                    )
                mapped_attempts.append(attempt_idx)
            seq_indices = tuple(sorted(set(req.blocking_playback_seq_indices)))
            played_attempt_indices = tuple(sorted(set(mapped_attempts)))

        sv = req.snapshot_versions
        if reason == TopicBlockReason.CONTRADICTORY_EVIDENCE:
            if sv is None and req.conflict_findings:
                for cf in req.conflict_findings:
                    sv = _merge_snapshot_versions_upper(sv, cf.snapshot_versions)
            if sv is None:
                raise ValueError(
                    "CONTRADICTORY_EVIDENCE bắt buộc phải có snapshot_versions hoặc conflict_findings."
                )

        prohibited_decision_id: Optional[str] = None
        if req.prohibited_check_result is not None:
            ptg = req.prohibited_check_result
            if (
                ptg.tenant_id != key.tenant_id
                or ptg.session_id != key.session_id
                or ptg.plan_id != key.plan_id
                or ptg.plan_revision != key.plan_revision
            ):
                raise ValueError("ProhibitedTopicCheckResult lệch scope với BlockKey.")
            if ptg.topic_id is not None and ptg.topic_id != key.topic_id:
                raise ValueError("ProhibitedTopicCheckResult lệch topic_id với BlockKey.")
            prohibited_decision_id = ptg.decision_id

        dedup_turn_ids = tuple(dict.fromkeys(req.blocking_turn_ids))
        dedup_findings = tuple(
            sorted(
                {
                    (
                        cf.finding_id,
                        cf.snapshot_versions.knowledge_version,
                        cf.snapshot_versions.ocop_version,
                        cf.snapshot_versions.rights_version,
                        cf.severity.value,
                    ): cf
                    for cf in req.conflict_findings
                }.values(),
                key=lambda f: (
                    f.finding_id,
                    f.snapshot_versions.knowledge_version,
                    f.snapshot_versions.ocop_version,
                    f.snapshot_versions.rights_version,
                ),
            )
        )

        owner_occs: tuple[OwnerActionOccurrence, ...] = ()
        if reason == TopicBlockReason.OWNER_ACTION_REQUIRED:
            owner_occs = (
                OwnerActionOccurrence(
                    origin_plan_revision=key.plan_revision,
                    blocked_at_turn_index=req.blocked_at_turn_index,
                    snapshot_versions=sv,
                    details=req.details,
                ),
            )

        return TopicBlockCauseRecord.model_validate(
            {
                "reason": reason,
                "scope": scope,
                "origin_plan_revision": key.plan_revision,
                "latest_origin_plan_revision": key.plan_revision,
                "blocked_at_turn_index": req.blocked_at_turn_index,
                "cooldown_until_turn_index": cooldown_until,
                "blocking_playback_seq_indices": seq_indices,
                "blocking_played_attempted_turn_indices": played_attempt_indices,
                "blocking_turn_ids": dedup_turn_ids,
                "snapshot_versions": _normalize_value_for_revalidation(sv) if sv is not None else None,
                "conflict_findings": tuple(_normalize_value_for_revalidation(f) for f in dedup_findings),
                "owner_action_occurrences": tuple(
                    _normalize_value_for_revalidation(occ) for occ in owner_occs
                ),
                "prohibited_decision_id": prohibited_decision_id,
                "details": req.details,
            }
        )

    @staticmethod
    def _merge_same_reason_cause(
        existing: TopicBlockCauseRecord,
        incoming: TopicBlockCauseRecord,
    ) -> TopicBlockCauseRecord:
        """Hợp nhất không mất mát hai bản ghi cùng `TopicBlockReason` (giữ nguyên mọi finding & occurrence cũ, `FINAL-01`)."""
        merged_blocked_at = max(existing.blocked_at_turn_index, incoming.blocked_at_turn_index)
        merged_cooldown: Optional[int] = existing.cooldown_until_turn_index
        if incoming.cooldown_until_turn_index is not None:
            merged_cooldown = (
                incoming.cooldown_until_turn_index
                if merged_cooldown is None
                else max(merged_cooldown, incoming.cooldown_until_turn_index)
            )
        merged_seqs = tuple(
            sorted(set(existing.blocking_playback_seq_indices) | set(incoming.blocking_playback_seq_indices))
        )
        merged_attempts = tuple(
            sorted(
                set(existing.blocking_played_attempted_turn_indices)
                | set(incoming.blocking_played_attempted_turn_indices)
            )
        )
        merged_turn_ids = tuple(
            dict.fromkeys((*existing.blocking_turn_ids, *incoming.blocking_turn_ids))
        )
        merged_sv = _merge_snapshot_versions_upper(existing.snapshot_versions, incoming.snapshot_versions)
        existing_latest = existing.latest_origin_plan_revision or existing.origin_plan_revision
        incoming_latest = incoming.latest_origin_plan_revision or incoming.origin_plan_revision
        merged_latest_origin = max(existing_latest, incoming_latest)

        merged_owner_occs: tuple[OwnerActionOccurrence, ...] = ()
        merged_details = incoming.details
        if existing.reason == TopicBlockReason.OWNER_ACTION_REQUIRED:
            merged_owner_occs = _merge_owner_action_occurrences(
                (*_effective_owner_action_occurrences(existing), *_effective_owner_action_occurrences(incoming))
            )
            merged_details = merged_owner_occs[-1].details

        # Không bao giờ xóa conflict finding ở version cũ khi phát hiện version mới hơn (`GA-FIX-05`).
        findings_map: dict[tuple[str, int, int, int, str], ConflictFindingReference] = {}
        for cf in (*existing.conflict_findings, *incoming.conflict_findings):
            fkey = (
                cf.finding_id,
                cf.snapshot_versions.knowledge_version,
                cf.snapshot_versions.ocop_version,
                cf.snapshot_versions.rights_version,
                cf.severity.value,
            )
            findings_map[fkey] = cf
        merged_findings = tuple(
            sorted(
                findings_map.values(),
                key=lambda f: (
                    f.finding_id,
                    f.snapshot_versions.knowledge_version,
                    f.snapshot_versions.ocop_version,
                    f.snapshot_versions.rights_version,
                ),
            )
        )

        return TopicBlockCauseRecord.model_validate(
            {
                "reason": existing.reason,
                "scope": existing.scope,
                "origin_plan_revision": min(existing.origin_plan_revision, incoming.origin_plan_revision),
                "latest_origin_plan_revision": merged_latest_origin,
                "blocked_at_turn_index": merged_blocked_at,
                "cooldown_until_turn_index": merged_cooldown,
                "blocking_playback_seq_indices": merged_seqs,
                "blocking_played_attempted_turn_indices": merged_attempts,
                "blocking_turn_ids": merged_turn_ids,
                "snapshot_versions": _normalize_value_for_revalidation(merged_sv) if merged_sv is not None else None,
                "conflict_findings": tuple(_normalize_value_for_revalidation(f) for f in merged_findings),
                "owner_action_occurrences": tuple(
                    _normalize_value_for_revalidation(occ) for occ in merged_owner_occs
                ),
                "prohibited_decision_id": incoming.prohibited_decision_id or existing.prohibited_decision_id,
                "details": merged_details,
            }
        )

    def register_block(
        self,
        request: TopicBlockRequest,
        *,
        completed_topic_ids: AbstractSet[str] = frozenset(),
    ) -> RegistryMutationResult:
        """Đăng ký hoặc hợp nhất nguyên nhân chặn vào sổ cái, giữ bất biến `blocked ∩ completed == ∅`."""
        if not isinstance(request, TopicBlockRequest):
            raise TypeError(
                f"request phải là TopicBlockRequest, nhận được {type(request).__name__}."
            )
        req = _deep_revalidate(request)
        key = req.block_key
        _, _, is_mandatory, topic_fp = self._validate_block_key_against_plan(key)
        completed_set = _normalize_completed_topic_ids(completed_topic_ids)

        evicted_keys = self._evict_completed_entries(completed_set)
        if key.topic_id in completed_set:
            ledger_snap, canonical_snap = self._build_snapshots()
            delta = BlockedTopicDelta.model_validate(
                {
                    "contract_version": CONTRACT_VERSION,
                    "tenant_id": self._story_plan.tenant_id,
                    "session_id": self._story_plan.session_id,
                    "plan_id": self._story_plan.plan_id,
                    "plan_revision": self._story_plan.plan_revision,
                    "added_entries": (),
                    "unblocked_keys": tuple(
                        _normalize_value_for_revalidation(k) for k in evicted_keys
                    ),
                }
            )
            return RegistryMutationResult(
                applied=False,
                rejected_already_completed=True,
                idempotent_noop=False,
                ledger_snapshot=ledger_snap,
                canonical_snapshot=canonical_snap,
                canonical_delta=delta,
                entry=None,
            )

        new_cause = self._build_cause_from_request(req)
        existing_entry = self._entries.get(key)

        if existing_entry is None:
            new_causes = (new_cause,)
            updated_entry = BlockedTopicLedgerEntry.model_validate(
                {
                    "block_key": _normalize_value_for_revalidation(key),
                    "is_mandatory": is_mandatory,
                    "topic_content_fingerprint": topic_fp,
                    "causes": (_normalize_value_for_revalidation(new_cause),),
                    "primary_reason": new_cause.reason,
                }
            )
            self._entries[key] = updated_entry
            added_canonical = (updated_entry.to_canonical_entry(),)
            idempotent_noop = False
        else:
            old_canonical = existing_entry.to_canonical_entry()
            cause_by_reason = {c.reason: c for c in existing_entry.causes}
            if new_cause.reason in cause_by_reason:
                cause_by_reason[new_cause.reason] = self._merge_same_reason_cause(
                    cause_by_reason[new_cause.reason],
                    new_cause,
                )
            else:
                cause_by_reason[new_cause.reason] = new_cause
            new_causes = _sort_causes(cause_by_reason.values())
            new_primary = _select_primary_cause(new_causes).reason
            updated_entry = BlockedTopicLedgerEntry.model_validate(
                {
                    "block_key": _normalize_value_for_revalidation(key),
                    "is_mandatory": is_mandatory,
                    "topic_content_fingerprint": topic_fp,
                    "causes": tuple(_normalize_value_for_revalidation(c) for c in new_causes),
                    "primary_reason": new_primary,
                }
            )
            idempotent_noop = updated_entry == existing_entry
            self._entries[key] = updated_entry
            new_canonical = updated_entry.to_canonical_entry()
            added_canonical = (new_canonical,) if new_canonical != old_canonical else ()

        ledger_snap, canonical_snap = self._build_snapshots()
        delta = BlockedTopicDelta.model_validate(
            {
                "contract_version": CONTRACT_VERSION,
                "tenant_id": self._story_plan.tenant_id,
                "session_id": self._story_plan.session_id,
                "plan_id": self._story_plan.plan_id,
                "plan_revision": self._story_plan.plan_revision,
                "added_entries": tuple(_normalize_value_for_revalidation(e) for e in added_canonical),
                "unblocked_keys": tuple(
                    _normalize_value_for_revalidation(k) for k in evicted_keys
                ),
            }
        )
        return RegistryMutationResult(
            applied=not idempotent_noop,
            rejected_already_completed=False,
            idempotent_noop=idempotent_noop,
            ledger_snapshot=ledger_snap,
            canonical_snapshot=canonical_snap,
            canonical_delta=delta,
            entry=updated_entry,
        )

    def _recheck_cause(
        self,
        entry: BlockedTopicLedgerEntry,
        cause: TopicBlockCauseRecord,
        ctx: RevalidationContext,
        *,
        ack_hist: Optional[AckGroundedHistorySnapshot],
        sku_versions: Mapping[str, SnapshotVersions],
        sku_eligibility: Mapping[str, bool],
        ctx_topic_fps: Mapping[str, str],
    ) -> Optional[TopicBlockCauseRecord]:
        """Đánh giá lại một `TopicBlockCauseRecord`; trả về `None` nếu đã đủ điều kiện gỡ bỏ."""
        key = entry.block_key
        reason = cause.reason

        if reason == TopicBlockReason.TEMPORARILY_UNAVAILABLE:
            cooldown_until = (
                cause.cooldown_until_turn_index
                if cause.cooldown_until_turn_index is not None
                else cause.blocked_at_turn_index
            )
            infra_busy = ctx.provider_still_unavailable or (key.sku_id in ctx.unavailable_sku_ids)
            # Chỉ mở khi đã qua lượt cooldown VÀ hạ tầng khả dụng trở lại (không bao giờ biến thành governance).
            if ctx.current_attempted_turn_index > cooldown_until and not infra_busy:
                return None
            return cause

        if reason == TopicBlockReason.NOVELTY_EXHAUSTED_OR_REPETITION:
            # Con đường 1: Toàn bộ chỉ số phát gây lặp đã trượt khỏi cửa sổ W trên ACK-grounded history.
            if ack_hist is not None and cause.blocking_playback_seq_indices:
                if all(
                    ack_hist.has_playback_seq_exited_window(seq)
                    for seq in cause.blocking_playback_seq_indices
                ):
                    return None
            # Con đường 2: Phiên bản tri thức mới hơn hẳn kèm claim mới đã kiểm chứng cho topic này.
            cur_sv = sku_versions.get(key.sku_id)
            if (
                cur_sv is not None
                and cause.snapshot_versions is not None
                and cur_sv.knowledge_version > cause.snapshot_versions.knowledge_version
                and key.topic_id in ctx.verified_new_claim_topic_ids
            ):
                return None
            return cause

        if reason == TopicBlockReason.CONTRADICTORY_EVIDENCE:
            cur_sv = sku_versions.get(key.sku_id)
            if cur_sv is None:
                return cause
            # Báo cáo thô chưa niêm phong chỉ được phép giữ chặn, tuyệt đối không được dùng để gỡ (`FINAL-05`).
            raw_blocking_reports = [
                rep
                for rep in ctx.conflict_reports
                if rep.tenant_id == key.tenant_id
                and rep.session_id == key.session_id
                and rep.plan_id == key.plan_id
                and rep.sku_id == key.sku_id
                and (rep.topic_id is None or rep.topic_id == key.topic_id)
                and rep.overall_status != ConflictStatus.NO_CONFLICT
            ]
            if any(rep.overall_status == ConflictStatus.UNCERTAIN_AMBIGUOUS for rep in raw_blocking_reports):
                return cause

            verified_scope_reports = [
                ev
                for ev in ctx.verified_conflict_reports
                if verify_conflict_revalidation_evidence_seal(ev)
                and ev.report.tenant_id == key.tenant_id
                and ev.report.session_id == key.session_id
                and ev.report.plan_id == key.plan_id
                and ev.report.sku_id == key.sku_id
                and (ev.report.topic_id is None or ev.report.topic_id == key.topic_id)
                and ev.plan_revision == ctx.plan_revision
                and ev.snapshot_versions == cur_sv
                and ev.all_referenced_skus_checked is True
            ]
            if not verified_scope_reports:
                return cause
            if any(ev.report.overall_status == ConflictStatus.UNCERTAIN_AMBIGUOUS for ev in verified_scope_reports):
                return cause

            verified_blocking = [
                ev for ev in verified_scope_reports if ev.report.overall_status != ConflictStatus.NO_CONFLICT
            ]
            all_clean = not raw_blocking_reports and not verified_blocking
            if cause.conflict_findings:
                unresolved_findings: list[ConflictFindingReference] = []
                if all_clean:
                    for cf in cause.conflict_findings:
                        if not _is_strictly_newer_snapshot_versions(cur_sv, cf.snapshot_versions):
                            unresolved_findings.append(cf)
                else:
                    still_present_ids = {
                        f.finding_id
                        for rep in raw_blocking_reports
                        for f in rep.findings
                    } | {
                        f.finding_id
                        for ev in verified_blocking
                        for f in ev.report.findings
                    }
                    for cf in cause.conflict_findings:
                        if (
                            not _is_strictly_newer_snapshot_versions(cur_sv, cf.snapshot_versions)
                            or not still_present_ids
                            or cf.finding_id in still_present_ids
                        ):
                            unresolved_findings.append(cf)
                if unresolved_findings:
                    return TopicBlockCauseRecord.model_validate(
                        {
                            **copy.deepcopy(cause.model_dump()),
                            "conflict_findings": tuple(
                                _normalize_value_for_revalidation(f) for f in unresolved_findings
                            ),
                        }
                    )
                if not all_clean:
                    return cause
                if cause.snapshot_versions is not None and not _is_strictly_newer_snapshot_versions(
                    cur_sv, cause.snapshot_versions
                ):
                    return cause
                return None

            if not all_clean:
                return cause
            if cause.snapshot_versions is not None and _is_strictly_newer_snapshot_versions(
                cur_sv, cause.snapshot_versions
            ):
                return None
            return cause

        if reason == TopicBlockReason.POLICY_PROHIBITED:
            # Bắt buộc phải đã chuyển sang plan_revision mới hơn origin mới nhất (`FINAL-01`).
            eff_policy_origin = cause.latest_origin_plan_revision or cause.origin_plan_revision
            if ctx.plan_revision <= eff_policy_origin:
                return cause
            if key.topic_id in ctx_topic_fps and ctx_topic_fps[key.topic_id] != entry.topic_content_fingerprint:
                return cause
            matching_checks = [
                chk
                for chk in ctx.prohibited_check_results
                if chk.tenant_id == key.tenant_id
                and chk.session_id == key.session_id
                and chk.plan_id == key.plan_id
                and chk.plan_revision == ctx.plan_revision
                and chk.topic_id == key.topic_id
                and chk.check_layer == "TOPIC_LAYER"
            ]
            if not matching_checks:
                return cause
            for chk in matching_checks:
                if chk.status != ProhibitedCheckStatus.PASS or chk.passed is not True:
                    return cause
                if not chk.all_referenced_skus_checked:
                    return cause
                if chk.plan_content_fingerprint != self._plan_fingerprint:
                    return cause
            return None

        if reason == TopicBlockReason.OWNER_ACTION_REQUIRED:
            if sku_eligibility.get(key.sku_id) is not True:
                return cause
            cur_sv = sku_versions.get(key.sku_id)

            entry_reasons = {c.reason for c in entry.causes}
            # Nếu entry KHÔNG giữ nguyên nhân CONTRADICTORY_EVIDENCE tách riêng, không tự gỡ OWNER_ACTION_REQUIRED khi còn conflict.
            if TopicBlockReason.CONTRADICTORY_EVIDENCE not in entry_reasons:
                for rep in ctx.conflict_reports:
                    if (
                        rep.tenant_id == key.tenant_id
                        and rep.session_id == key.session_id
                        and rep.plan_id == key.plan_id
                        and rep.sku_id == key.sku_id
                        and (rep.topic_id is None or rep.topic_id == key.topic_id)
                        and rep.overall_status != ConflictStatus.NO_CONFLICT
                    ):
                        return cause
                for ev in ctx.verified_conflict_reports:
                    rep = ev.report
                    if (
                        rep.tenant_id == key.tenant_id
                        and rep.session_id == key.session_id
                        and rep.plan_id == key.plan_id
                        and rep.sku_id == key.sku_id
                        and (rep.topic_id is None or rep.topic_id == key.topic_id)
                        and (
                            not verify_conflict_revalidation_evidence_seal(ev)
                            or rep.overall_status != ConflictStatus.NO_CONFLICT
                        )
                    ):
                        return cause
            if TopicBlockReason.POLICY_PROHIBITED not in entry_reasons:
                for chk in ctx.prohibited_check_results:
                    if (
                        chk.tenant_id == key.tenant_id
                        and chk.session_id == key.session_id
                        and chk.plan_id == key.plan_id
                        and chk.plan_revision == ctx.plan_revision
                        and chk.topic_id == key.topic_id
                        and (chk.status != ProhibitedCheckStatus.PASS or chk.passed is not True)
                    ):
                        return cause

            # Kiểm định độc lập từng OwnerActionOccurrence (`FINAL-01`): một cause mới ở revision N không được kế thừa chuyển đổi revision <= N trước đó.
            unresolved_occs: list[OwnerActionOccurrence] = []
            for occ in _effective_owner_action_occurrences(cause):
                if occ.snapshot_versions is not None:
                    if cur_sv is None or _has_snapshot_version_regression(cur_sv, occ.snapshot_versions):
                        unresolved_occs.append(occ)
                        continue
                    if (
                        not _is_strictly_newer_snapshot_versions(cur_sv, occ.snapshot_versions)
                        and ctx.plan_revision <= occ.origin_plan_revision
                    ):
                        unresolved_occs.append(occ)
                        continue
                elif ctx.plan_revision <= occ.origin_plan_revision:
                    unresolved_occs.append(occ)
                    continue

            if not unresolved_occs:
                return None

            sorted_unresolved = _merge_owner_action_occurrences(unresolved_occs)
            remaining_sv: Optional[SnapshotVersions] = None
            for occ in sorted_unresolved:
                remaining_sv = _merge_snapshot_versions_upper(remaining_sv, occ.snapshot_versions)
            return TopicBlockCauseRecord.model_validate(
                {
                    **copy.deepcopy(cause.model_dump()),
                    "origin_plan_revision": min(
                        cause.origin_plan_revision,
                        min(o.origin_plan_revision for o in sorted_unresolved),
                    ),
                    "latest_origin_plan_revision": max(
                        o.origin_plan_revision for o in sorted_unresolved
                    ),
                    "blocked_at_turn_index": max(
                        o.blocked_at_turn_index for o in sorted_unresolved
                    ),
                    "snapshot_versions": (
                        _normalize_value_for_revalidation(remaining_sv)
                        if remaining_sv is not None
                        else None
                    ),
                    "owner_action_occurrences": tuple(
                        _normalize_value_for_revalidation(occ) for occ in sorted_unresolved
                    ),
                    "details": sorted_unresolved[-1].details,
                }
            )

        return cause

    def revalidate(
        self,
        context: RevalidationContext,
        *,
        completed_topic_ids: AbstractSet[str] = frozenset(),
        sku_id: Optional[str] = None,
    ) -> RevalidationOutcome:
        """Tái kiểm định toàn bộ các nguyên nhân đang chặn theo chứng cứ mới nhất (`GA-FIX-05/13`)."""
        if not isinstance(context, RevalidationContext):
            raise TypeError(
                f"context phải là RevalidationContext, nhận được {type(context).__name__}."
            )
        filter_sku_id = _validate_non_blank(sku_id, "sku_id") if sku_id is not None else None
        ctx = _deep_revalidate(context)
        if (
            ctx.tenant_id != self._story_plan.tenant_id
            or ctx.session_id != self._story_plan.session_id
            or ctx.plan_id != self._story_plan.plan_id
            or ctx.plan_revision != self._story_plan.plan_revision
        ):
            raise ValueError("RevalidationContext lệch scope với BlockedTopicRegistry.")

        ack_hist: Optional[AckGroundedHistorySnapshot] = None
        if ctx.ack_history is not None:
            ack_hist = _deep_revalidate(ctx.ack_history)
            if ack_hist.tenant_id != ctx.tenant_id or ack_hist.session_id != ctx.session_id:
                raise ValueError("RevalidationContext.ack_history lệch (tenant_id, session_id).")

        completed_set = _normalize_completed_topic_ids(completed_topic_ids)
        evicted_keys = self._evict_completed_entries(completed_set)

        sku_versions = dict(ctx.current_snapshot_versions_by_sku)
        sku_eligibility = dict(ctx.sku_eligibility_by_sku)
        ctx_topic_fps = dict(ctx.topic_content_fingerprints_by_topic)

        fully_unblocked: list[BlockKey] = list(evicted_keys)
        updated_canonical: list[BlockedTopicEntry] = []
        partially_cleared: list[tuple[BlockKey, tuple[TopicBlockReason, ...]]] = []
        partially_cleared_findings: list[tuple[BlockKey, tuple[str, ...]]] = []

        for key in sorted(self._entries, key=lambda k: k.as_scope_tuple()):
            entry = self._entries[key]
            old_canonical = entry.to_canonical_entry()
            remaining_causes: list[TopicBlockCauseRecord] = []
            cleared_reasons: list[TopicBlockReason] = []
            cleared_finding_ids: list[str] = []

            for cause in entry.causes:
                rechecked = self._recheck_cause(
                    entry,
                    cause,
                    ctx,
                    ack_hist=ack_hist,
                    sku_versions=sku_versions,
                    sku_eligibility=sku_eligibility,
                    ctx_topic_fps=ctx_topic_fps,
                )
                if rechecked is None:
                    cleared_reasons.append(cause.reason)
                    if cause.conflict_findings:
                        cleared_finding_ids.extend(cf.finding_id for cf in cause.conflict_findings)
                else:
                    if cause.conflict_findings and len(rechecked.conflict_findings) < len(
                        cause.conflict_findings
                    ):
                        kept_keys = {
                            (
                                f.finding_id,
                                f.snapshot_versions.knowledge_version,
                                f.snapshot_versions.ocop_version,
                                f.snapshot_versions.rights_version,
                            )
                            for f in rechecked.conflict_findings
                        }
                        for cf in cause.conflict_findings:
                            ck = (
                                cf.finding_id,
                                cf.snapshot_versions.knowledge_version,
                                cf.snapshot_versions.ocop_version,
                                cf.snapshot_versions.rights_version,
                            )
                            if ck not in kept_keys:
                                cleared_finding_ids.append(cf.finding_id)
                    remaining_causes.append(rechecked)

            if not remaining_causes:
                self._entries.pop(key)
                fully_unblocked.append(key)
                continue

            sorted_remaining = _sort_causes(remaining_causes)
            new_primary = _select_primary_cause(sorted_remaining).reason
            new_entry = BlockedTopicLedgerEntry.model_validate(
                {
                    "block_key": _normalize_value_for_revalidation(key),
                    "is_mandatory": entry.is_mandatory,
                    "topic_content_fingerprint": entry.topic_content_fingerprint,
                    "causes": tuple(_normalize_value_for_revalidation(c) for c in sorted_remaining),
                    "primary_reason": new_primary,
                }
            )
            self._entries[key] = new_entry
            if cleared_reasons:
                partially_cleared.append(
                    (key, tuple(sorted(cleared_reasons, key=lambda r: r.value)))
                )
            if cleared_finding_ids:
                partially_cleared_findings.append(
                    (key, tuple(sorted(dict.fromkeys(cleared_finding_ids))))
                )
            new_canonical = new_entry.to_canonical_entry()
            if new_canonical != old_canonical:
                updated_canonical.append(new_canonical)

        earliest_exit: Optional[int] = None
        remaining_until_exit: Optional[int] = None
        if ack_hist is not None:
            exit_counts = [
                max(cause.blocking_playback_seq_indices) + ack_hist.window_size + 1
                for entry in self._entries.values()
                if (filter_sku_id is None or entry.block_key.sku_id == filter_sku_id)
                and not (set(entry.all_reasons()) & _GOVERNANCE_BLOCK_REASONS)
                for cause in entry.causes
                if cause.reason == TopicBlockReason.NOVELTY_EXHAUSTED_OR_REPETITION
                and cause.blocking_playback_seq_indices
            ]
            if exit_counts:
                earliest_exit = min(exit_counts)
                remaining_until_exit = max(0, earliest_exit - ack_hist.total_completed_playbacks)

        ledger_snap, canonical_snap = self._build_snapshots()
        delta = BlockedTopicDelta.model_validate(
            {
                "contract_version": CONTRACT_VERSION,
                "tenant_id": self._story_plan.tenant_id,
                "session_id": self._story_plan.session_id,
                "plan_id": self._story_plan.plan_id,
                "plan_revision": self._story_plan.plan_revision,
                "added_entries": tuple(_normalize_value_for_revalidation(e) for e in updated_canonical),
                "unblocked_keys": tuple(
                    _normalize_value_for_revalidation(k) for k in fully_unblocked
                ),
            }
        )
        return RevalidationOutcome(
            ledger_snapshot=ledger_snap,
            canonical_snapshot=canonical_snap,
            canonical_delta=delta,
            fully_unblocked_keys=tuple(fully_unblocked),
            partially_cleared_reasons=tuple(partially_cleared),
            partially_cleared_finding_ids=tuple(partially_cleared_findings),
            earliest_window_exit_playback_count=earliest_exit,
            remaining_playbacks_until_window_exit=remaining_until_exit,
        )

    def migrate_to_plan_revision(
        self,
        new_story_plan: StoryPlan,
        *,
        revalidation_context: Optional[RevalidationContext] = None,
        completed_topic_ids: AbstractSet[str] = frozenset(),
    ) -> PlanMigrationResult:
        """Di trú sổ cái sang `plan_revision` mới hơn đã `APPROVED` (`GA-FIX-06`).

        Chủ đề bị xóa hoặc đổi SKU được lưu vết vào `retired_audit_entries`; chủ đề giữ lại
        cập nhật `is_mandatory`/`topic_content_fingerprint` từ kế hoạch mới và mang theo toàn bộ
        nguyên nhân quản trị chưa được giải quyết sang revision mới.
        """
        if not isinstance(new_story_plan, StoryPlan):
            raise TypeError(
                f"new_story_plan phải là StoryPlan, nhận được {type(new_story_plan).__name__}."
            )
        new_plan = _deep_revalidate(new_story_plan)
        if new_plan.approval_status != StoryPlanApprovalStatus.APPROVED:
            raise ValueError(
                f"migrate_to_plan_revision yêu cầu StoryPlan APPROVED, nhận được '{new_plan.approval_status.value}'."
            )
        if (
            new_plan.tenant_id != self._story_plan.tenant_id
            or new_plan.session_id != self._story_plan.session_id
            or new_plan.plan_id != self._story_plan.plan_id
        ):
            raise ValueError("new_story_plan lệch (tenant_id, session_id, plan_id) với sổ đăng ký.")
        if new_plan.plan_revision <= self._story_plan.plan_revision:
            raise ValueError(
                f"new_story_plan.plan_revision ({new_plan.plan_revision}) bắt buộc phải lớn hơn "
                f"revision hiện hành ({self._story_plan.plan_revision})."
            )

        if revalidation_context is not None:
            ctx = _deep_revalidate(revalidation_context)
            if (
                ctx.tenant_id != new_plan.tenant_id
                or ctx.session_id != new_plan.session_id
                or ctx.plan_id != new_plan.plan_id
                or ctx.plan_revision != new_plan.plan_revision
            ):
                raise ValueError("revalidation_context lệch scope với new_story_plan.")
        else:
            ctx = None

        old_revision = self._story_plan.plan_revision
        new_topic_index = _index_plan_topics(new_plan)
        completed_set = _normalize_completed_topic_ids(completed_topic_ids)

        retired_now: list[BlockedTopicLedgerEntry] = []
        migrated_now: list[BlockedTopicLedgerEntry] = []
        unblocked_old_keys: list[BlockKey] = []
        new_entries_map: dict[BlockKey, BlockedTopicLedgerEntry] = {}

        for old_key in sorted(self._entries, key=lambda k: k.as_scope_tuple()):
            old_entry = self._entries[old_key]
            unblocked_old_keys.append(old_key)

            topic_meta = new_topic_index.get(old_key.topic_id)
            if topic_meta is None:
                retired_now.append(old_entry)
                continue
            new_arc, new_topic, new_is_mandatory, new_topic_fp = topic_meta
            if new_arc.sku_id is None and new_topic.sku_id is None:
                # Topic đã chuyển từ SKU-scoped sang global -> không được giữ dangling dưới old_key.sku_id (`F-11`).
                retired_now.append(old_entry)
                continue
            if old_key.sku_id not in new_plan.pinned_sku_ids or not _is_topic_compatible_with_sku(
                new_arc, new_topic, old_key.sku_id
            ):
                retired_now.append(old_entry)
                continue

            if old_key.topic_id in completed_set:
                gov_reasons = [
                    c.reason.value for c in old_entry.causes if c.reason in _GOVERNANCE_BLOCK_REASONS
                ]
                if gov_reasons:
                    raise ValueError(
                        f"Không thể bỏ qua block quản trị của '{old_key.topic_id}' qua completed_topic_ids "
                        f"khi di trú revision ({gov_reasons})."
                    )
                # Chỉ bỏ qua block tác nghiệp nếu chủ đề đã hoàn tất hợp lệ.
                retired_now.append(old_entry)
                continue

            # Nếu nội dung chủ đề đã thay đổi ở revision mới, chỉ mang sang các cause vẫn đòi hỏi kiểm chứng lại trên revision mới.
            if new_topic_fp != old_entry.topic_content_fingerprint:
                kept_causes = tuple(
                    c
                    for c in old_entry.causes
                    if c.reason in {TopicBlockReason.POLICY_PROHIBITED, TopicBlockReason.OWNER_ACTION_REQUIRED}
                )
                if not kept_causes:
                    retired_now.append(old_entry)
                    continue
                migrated_causes = _sort_causes(kept_causes)
                migrated_primary = _select_primary_cause(migrated_causes).reason
            else:
                migrated_causes = old_entry.causes
                migrated_primary = old_entry.primary_reason

            new_key = BlockKey(
                tenant_id=old_key.tenant_id,
                session_id=old_key.session_id,
                plan_id=old_key.plan_id,
                sku_id=old_key.sku_id,
                plan_revision=new_plan.plan_revision,
                topic_id=old_key.topic_id,
            )
            migrated_entry = BlockedTopicLedgerEntry.model_validate(
                {
                    "block_key": _normalize_value_for_revalidation(new_key),
                    "is_mandatory": new_is_mandatory,
                    "topic_content_fingerprint": new_topic_fp,
                    "causes": tuple(_normalize_value_for_revalidation(c) for c in migrated_causes),
                    "primary_reason": migrated_primary,
                }
            )
            new_entries_map[new_key] = migrated_entry
            migrated_now.append(migrated_entry)

        self._story_plan = new_plan
        self._topic_index = new_topic_index
        self._plan_fingerprint = compute_story_plan_fingerprint(new_plan)
        self._entries = new_entries_map
        self._retired_audit_entries.extend(retired_now)

        reval_outcome: Optional[RevalidationOutcome] = None
        if ctx is not None:
            reval_outcome = self.revalidate(ctx, completed_topic_ids=completed_set)

        ledger_snap, canonical_snap = self._build_snapshots()
        # Dùng plan_revision=None trên delta xuyên revision để chứa cả unblocked_keys cũ và added_entries mới.
        delta = BlockedTopicDelta.model_validate(
            {
                "contract_version": CONTRACT_VERSION,
                "tenant_id": new_plan.tenant_id,
                "session_id": new_plan.session_id,
                "plan_id": new_plan.plan_id,
                "plan_revision": None,
                "added_entries": tuple(_normalize_value_for_revalidation(e) for e in canonical_snap.entries),
                "unblocked_keys": tuple(
                    _normalize_value_for_revalidation(k) for k in unblocked_old_keys
                ),
            }
        )
        return PlanMigrationResult(
            old_plan_revision=old_revision,
            new_plan_revision=new_plan.plan_revision,
            ledger_snapshot=ledger_snap,
            canonical_snapshot=canonical_snap,
            canonical_delta=delta,
            retired_entries=tuple(retired_now),
            migrated_entries=tuple(migrated_now),
            revalidation_outcome=reval_outcome,
        )


__all__ = [
    "AckGroundedHistorySnapshot",
    "AckGroundedProgressTracker",
    "AckGroundedTurnRecord",
    "BlockedTopicLedgerEntry",
    "BlockedTopicLedgerSnapshot",
    "BlockedTopicRegistry",
    "ConflictFindingReference",
    "OwnerActionOccurrence",
    "PlanMigrationResult",
    "REASON_PRIORITY",
    "RegistryMutationResult",
    "RevalidationContext",
    "RevalidationOutcome",
    "TopicBlockCauseRecord",
    "TopicBlockRequest",
    "VerifiedConflictRevalidationEvidence",
    "verify_conflict_revalidation_evidence_seal",
]
