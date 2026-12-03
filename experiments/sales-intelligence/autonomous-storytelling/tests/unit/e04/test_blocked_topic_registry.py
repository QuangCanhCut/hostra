"""Kiểm thử đơn vị toàn diện cho `BlockedTopicRegistry` và `AckGroundedProgressTracker` (`E04-T05`).

1. File này giải quyết vấn đề gì?
   Xác minh tính đúng đắn và an toàn của bộ theo dõi lịch sử gắn ACK (`GA-FIX-07/08`), sổ cái
   đa nguyên nhân không mất mát (`GA-FIX-05`), di trú phiên bản kế hoạch (`GA-FIX-06`), cooldown
   hạ tầng (`GA-FIX-13`), bất biến `blocked ∩ completed == ∅`, và cửa sổ `W` vs `W+1` (`T05-REQ-01`).
2. Trách nhiệm chính của module là gì?
   Kiểm tra các kịch bản hợp lệ, ca biên, phản ví dụ §9 (tamper, duplicate `turn_id` khác `event_id`,
   `model_construct` bypass, tụt phiên bản, thiếu báo cáo, đổi nội dung topic khi migrate, cô lập 6 chiều).
3. Module này liên kết với các thành phần nào?
   Kiểm thử trực tiếp `p06.planning.blocked_topic_registry` cùng các hợp đồng `p06.schemas`,
   `p06.adapters.interfaces` và `p06.guardrails.prohibited_topic_guard`.
4. Input và output chính là gì?
   Input là `StoryPlan`, `PlaybackAckResult`/`PlaybackApplyResult`, `TopicBlockRequest`,
   `RevalidationContext`; Output là kết quả pytest tất định 100% offline.
5. Có những constraints hoặc invariants quan trọng nào?
   Không gọi LLM/network, không nới lỏng assertion, dùng `VirtualClock`-style explicit UTC timestamps.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from p06.adapters.interfaces import AckApplyStatus, PlaybackAckResult, PlaybackApplyResult
from p06.guardrails.evidence_conflict_detector import (
    ApprovalMetadataKind,
    ConflictDetectionScope,
    CurrentEvidenceContext,
    EligibilityRecord,
    EvidenceConflictDetector,
    EvidenceConflictInput,
    EvidenceRecord,
    FactRecord,
    ValidityBoundKind,
)
from p06.guardrails.prohibited_topic_guard import (
    PolicyFailureClassification,
    ProhibitedCheckStatus,
    ProhibitedTopicCheckResult,
    compute_story_plan_fingerprint,
    compute_topic_content_fingerprint,
)
from p06.planning.blocked_topic_registry import (
    AckGroundedHistorySnapshot,
    AckGroundedProgressTracker,
    AckGroundedTurnRecord,
    BlockedTopicLedgerEntry,
    BlockedTopicLedgerSnapshot,
    BlockedTopicRegistry,
    ConflictFindingReference,
    REASON_PRIORITY,
    RevalidationContext,
    TopicBlockCauseRecord,
    TopicBlockRequest,
    VerifiedConflictRevalidationEvidence,
)
from p06.schemas.events import (
    PlaybackCompleted,
    PlaybackEventSource,
    PlaybackOutcomeStatus,
    StoryCheckpoint,
)
from p06.schemas.resilience import (
    BlockKey,
    ConflictSeverity,
    ConflictStatus,
    EvidenceConflictFinding,
    EvidenceConflictGroup,
    EvidenceConflictReport,
    ReplanFlexibilityPolicy,
    SnapshotVersions,
    TopicBlockReason,
    TopicBlockScope,
)
from p06.schemas.story import StoryArc, StoryPlan, StoryPlanApprovalStatus, StoryTopic

BASE_TS = datetime(2026, 12, 2, 9, 0, tzinfo=timezone.utc)


def _make_plan(
    *,
    tenant_id: str = "tenant-a",
    session_id: str = "session-1",
    plan_id: str = "plan-1",
    plan_revision: int = 1,
    approval_status: StoryPlanApprovalStatus = StoryPlanApprovalStatus.APPROVED,
    topic_1_title: str = "Nguồn gốc mật ong",
    topic_1_mandatory: bool = True,
    include_topic_2: bool = True,
    topic_2_sku: str = "SKU-HONEY-01",
    include_sku_2_arc: bool = False,
) -> StoryPlan:
    """Tạo nhanh `StoryPlan` chuẩn phục vụ kiểm thử registry."""
    topics_arc1 = [
        StoryTopic(
            topic_id="topic-01",
            title=topic_1_title,
            sku_id="SKU-HONEY-01",
            is_mandatory=topic_1_mandatory,
            talking_points=["Mật ong hoa cà phê nguyên chất."],
        )
    ]
    if include_topic_2:
        topics_arc1.append(
            StoryTopic(
                topic_id="topic-02",
                title="Hướng dẫn bảo quản",
                sku_id=topic_2_sku,
                is_mandatory=False,
                talking_points=["Bảo quản nơi khô ráo, thoáng mát."],
            )
        )
    arcs = [
        StoryArc(
            arc_id="arc-01",
            position=1,
            title="Arc Mật Ong",
            sku_id="SKU-HONEY-01",
            target_duration_sec=180,
            topics=topics_arc1,
        )
    ]
    pinned = ["SKU-HONEY-01"]
    kv_map = {"SKU-HONEY-01": 1}
    if include_sku_2_arc or topic_2_sku == "SKU-TEA-02":
        pinned.append("SKU-TEA-02")
        kv_map["SKU-TEA-02"] = 1
        if include_sku_2_arc:
            arcs.append(
                StoryArc(
                    arc_id="arc-02",
                    position=2,
                    title="Arc Trà",
                    sku_id="SKU-TEA-02",
                    target_duration_sec=180,
                    topics=[
                        StoryTopic(
                            topic_id="topic-tea-01",
                            title="Trà Shan Tuyết",
                            sku_id="SKU-TEA-02",
                            is_mandatory=True,
                        )
                    ],
                )
            )

    return StoryPlan(
        plan_id=plan_id,
        tenant_id=tenant_id,
        session_id=session_id,
        plan_revision=plan_revision,
        approval_status=approval_status,
        approved_by="owner-a" if approval_status == StoryPlanApprovalStatus.APPROVED else None,
        approved_at=BASE_TS if approval_status == StoryPlanApprovalStatus.APPROVED else None,
        session_goal="Kiểm thử vòng đời chủ đề bị chặn",
        pinned_sku_ids=pinned,
        knowledge_versions_by_sku=kv_map,
        arcs=arcs,
        replan_policy=ReplanFlexibilityPolicy(
            allow_tactical_replan=True,
            allow_reorder_within_arc=True,
            max_replans_per_turn=2,
        ),
    )


def _make_key(
    *,
    tenant_id: str = "tenant-a",
    session_id: str = "session-1",
    plan_id: str = "plan-1",
    sku_id: str = "SKU-HONEY-01",
    plan_revision: int = 1,
    topic_id: str = "topic-01",
) -> BlockKey:
    """Tạo nhanh khóa tổ hợp 6 chiều `BlockKey`."""
    return BlockKey(
        tenant_id=tenant_id,
        session_id=session_id,
        plan_id=plan_id,
        sku_id=sku_id,
        plan_revision=plan_revision,
        topic_id=topic_id,
    )


def _make_ack_pair(
    *,
    seq_hint: int,
    event_id: str | None = None,
    turn_id: str | None = None,
    tenant_id: str = "tenant-a",
    session_id: str = "session-1",
    session_epoch: int = 1,
    plan_id: str = "plan-1",
    plan_revision: int = 1,
    outcome: PlaybackOutcomeStatus = PlaybackOutcomeStatus.COMPLETED,
    apply_status: AckApplyStatus = AckApplyStatus.APPLIED,
    applied: bool = True,
    topic_id: str = "topic-01",
    played_history_count: int | None = None,
) -> tuple[PlaybackAckResult, PlaybackApplyResult]:
    """Tạo cặp `(PlaybackAckResult, PlaybackApplyResult)` hợp lệ hoặc mô phỏng lỗi ACK."""
    eid = event_id or f"ev-{seq_hint:03d}"
    tid = turn_id or f"turn-{seq_hint:03d}"
    cid = f"cand-{seq_hint:03d}"
    chunk_id = f"chunk-{seq_hint:03d}"
    ts = BASE_TS + timedelta(seconds=seq_hint + 1)
    is_completed_applied = applied and outcome == PlaybackOutcomeStatus.COMPLETED
    cp = StoryCheckpoint(
        tenant_id=tenant_id,
        session_id=session_id,
        session_epoch=session_epoch,
        plan_id=plan_id,
        plan_revision=plan_revision,
        active_sku_id="SKU-HONEY-01",
        current_arc_id="arc-01",
        next_topic_id="topic-02",
        last_completed_chunk_id=chunk_id if is_completed_applied else None,
        last_playback_event_id=eid if is_completed_applied else None,
        updated_at=ts,
    )
    if outcome == PlaybackOutcomeStatus.COMPLETED:
        ev = PlaybackCompleted(
            playback_event_id=eid,
            tenant_id=tenant_id,
            session_id=session_id,
            session_epoch=session_epoch,
            turn_id=tid,
            candidate_id=cid,
            chunk_id=chunk_id,
            sku_refs=["SKU-HONEY-01"],
            confirmed_topic_ids=[topic_id],
            spoken_text="Mật ong hoa cà phê nguyên chất.",
            actual_duration_ms=2500,
            occurred_at=ts,
            event_source=PlaybackEventSource.SIMULATED_HARNESS,
            is_simulated=True,
            simulation_run_id="sim-run-01",
        )
        ack = PlaybackAckResult(
            outcome=PlaybackOutcomeStatus.COMPLETED,
            event=ev,
            turn_id=tid,
            candidate_id=cid,
            plan_revision=plan_revision,
        )
    else:
        ack = PlaybackAckResult(
            outcome=outcome,
            event=None,
            turn_id=tid,
            candidate_id=cid,
            plan_revision=plan_revision,
            failure_reason="Mất kết nối media P04",
        )

    resolved_count = (
        played_history_count
        if played_history_count is not None
        else (seq_hint + 1 if applied else seq_hint)
    )
    apply_res = PlaybackApplyResult(
        status=apply_status,
        applied=applied,
        checkpoint=cp,
        completed_topic_ids=frozenset({topic_id}) if applied else frozenset(),
        played_history_count=resolved_count,
        reason=None if applied else "Không áp dụng lượt phát không hoàn tất",
    )
    return ack, apply_res


class TestAckGroundedProgressTracker:
    """Kiểm định theo dõi tiến độ gắn ACK (`GA-FIX-07`, `GA-FIX-08`, `T05-REQ-01`)."""

    def test_ignores_failed_unknown_and_duplicate_turn_id_even_with_new_event_id(self) -> None:
        """Từ chối FAILED/UNKNOWN/REJECTED và chống trùng `turn_id` kể cả khi đổi `playback_event_id`."""
        tracker = AckGroundedProgressTracker(
            tenant_id="tenant-a",
            session_id="session-1",
            session_epoch=1,
            window_size=5,
        )

        # FAILED và UNKNOWN tuyệt đối không làm tăng total_completed_playbacks.
        ack_fail, apply_fail = _make_ack_pair(
            seq_hint=0,
            outcome=PlaybackOutcomeStatus.FAILED,
            apply_status=AckApplyStatus.IGNORED_NON_COMPLETED,
            applied=False,
        )
        assert tracker.record_applied_ack(ack_fail, apply_fail, attempted_turn_index=0) is None
        assert tracker.total_completed_playbacks == 0

        ack_unk, apply_unk = _make_ack_pair(
            seq_hint=1,
            outcome=PlaybackOutcomeStatus.UNKNOWN,
            apply_status=AckApplyStatus.IGNORED_NON_COMPLETED,
            applied=False,
        )
        assert tracker.record_applied_ack(ack_unk, apply_unk, attempted_turn_index=1) is None
        assert tracker.total_completed_playbacks == 0

        # Lượt thử thứ 2 thành công -> completed_playback_seq=0, attempted_turn_index=2.
        ack_ok, apply_ok = _make_ack_pair(
            seq_hint=2,
            event_id="ev-ok-1",
            turn_id="turn-ok-1",
            played_history_count=1,
        )
        rec = tracker.record_applied_ack(ack_ok, apply_ok, attempted_turn_index=2)
        assert rec is not None
        assert rec.completed_playback_seq == 0
        assert rec.attempted_turn_index == 2
        assert tracker.total_completed_playbacks == 1

        # Replay đúng cặp (playback_event_id, turn_id) -> trả None (idempotent).
        ack_replay, apply_replay = _make_ack_pair(
            seq_hint=2,
            event_id="ev-ok-1",
            turn_id="turn-ok-1",
            played_history_count=1,
        )
        assert tracker.record_applied_ack(ack_replay, apply_replay, attempted_turn_index=3) is None
        assert tracker.total_completed_playbacks == 1

        # Xung đột provenance: trùng event_id nhưng đổi turn_id -> từ chối fail-closed (ValueError).
        ack_dup_ev, apply_dup_ev = _make_ack_pair(
            seq_hint=3,
            event_id="ev-ok-1",
            turn_id="turn-new",
            played_history_count=1,
        )
        with pytest.raises(ValueError):
            tracker.record_applied_ack(ack_dup_ev, apply_dup_ev, attempted_turn_index=3)
        assert tracker.total_completed_playbacks == 1

        # Xung đột provenance: trùng turn_id nhưng khác playback_event_id -> từ chối fail-closed (ValueError).
        ack_dup_turn, apply_dup_turn = _make_ack_pair(
            seq_hint=4,
            event_id="ev-other",
            turn_id="turn-ok-1",
            played_history_count=1,
        )
        with pytest.raises(ValueError):
            tracker.record_applied_ack(ack_dup_turn, apply_dup_turn, attempted_turn_index=4)
        assert tracker.total_completed_playbacks == 1

    def test_sliding_window_keeps_total_count_and_rejects_tamper_or_domain_inversion(self) -> None:
        """Khi cửa sổ trượt cắt `recent_records`, `total_completed_playbacks` vẫn giữ đủ và chống tamper."""
        tracker = AckGroundedProgressTracker(
            tenant_id="tenant-a",
            session_id="session-1",
            session_epoch=1,
            window_size=5,
        )
        for idx in range(7):
            ack, apply_res = _make_ack_pair(seq_hint=idx)
            rec = tracker.record_applied_ack(ack, apply_res, attempted_turn_index=idx + 2)
            assert rec is not None
            assert rec.completed_playback_seq == idx
            assert rec.attempted_turn_index == idx + 2

        snap = tracker.to_snapshot()
        assert snap.total_completed_playbacks == 7
        assert len(snap.recent_records) == 5
        assert snap.recent_records[0].completed_playback_seq == 2
        assert snap.attempted_turn_index_for_playback_seq(0) == 2
        assert snap.has_playback_seq_exited_window(0) is True   # 7 - 0 = 7 > 5
        assert snap.has_playback_seq_exited_window(1) is True   # 7 - 1 = 6 > 5
        assert snap.has_playback_seq_exited_window(2) is False  # 7 - 2 = 5 <= 5

        restored = AckGroundedProgressTracker.from_snapshot(snap)
        assert restored.to_snapshot() == snap

        # Phản ví dụ: attempted_turn_index < completed_playback_seq bị từ chối.
        with pytest.raises(ValidationError):
            AckGroundedTurnRecord(
                completed_playback_seq=3,
                attempted_turn_index=2,
                playback_event_id="ev-bad",
                turn_id="turn-bad",
                candidate_id="cand-bad",
                occurred_at=BASE_TS,
            )

        # Phản ví dụ: tamper total_completed_playbacks bị từ chối.
        tampered_payload = snap.model_dump()
        tampered_payload["total_completed_playbacks"] = 99
        with pytest.raises(ValidationError):
            AckGroundedHistorySnapshot.model_validate(tampered_payload)

        # Phản ví dụ: vượt mặt bằng model_construct chứa list khả biến bị từ chối khi from_snapshot.
        bypass_snap = AckGroundedHistorySnapshot.model_construct(
            **{**snap.model_dump(), "recent_records": list(snap.recent_records)}
        )
        with pytest.raises((ValueError, ValidationError)):
            AckGroundedProgressTracker.from_snapshot(bypass_snap)


class TestLosslessMultiCauseAndRevalidation:
    """Kiểm định sổ cái đa nguyên nhân, cô lập 6D, `W` vs `W+1`, conflict, policy, owner, migration."""

    def test_multi_cause_priority_lossless_merge_and_plan_derived_mandatory_flag(self) -> None:
        """Giữ toàn bộ causes thứ cấp, ưu tiên 5>4>3>2>1, và không tin `caller_is_mandatory_hint`."""
        assert REASON_PRIORITY[TopicBlockReason.OWNER_ACTION_REQUIRED] == 5
        assert REASON_PRIORITY[TopicBlockReason.POLICY_PROHIBITED] == 4
        assert REASON_PRIORITY[TopicBlockReason.CONTRADICTORY_EVIDENCE] == 3
        assert REASON_PRIORITY[TopicBlockReason.NOVELTY_EXHAUSTED_OR_REPETITION] == 2
        assert REASON_PRIORITY[TopicBlockReason.TEMPORARILY_UNAVAILABLE] == 1

        plan = _make_plan(topic_1_mandatory=True)
        registry = BlockedTopicRegistry(plan)
        key = _make_key(topic_id="topic-01")

        # Caller giả mạo caller_is_mandatory_hint=False nhưng topic-01 bắt buộc -> luôn lấy True từ StoryPlan.
        res1 = registry.register_block(
            TopicBlockRequest(
                block_key=key,
                reason=TopicBlockReason.TEMPORARILY_UNAVAILABLE,
                blocked_at_turn_index=5,
                details="HTTP 503 tạm thời",
                caller_is_mandatory_hint=False,
            )
        )
        assert res1.applied is True
        assert res1.entry is not None
        assert res1.entry.is_mandatory is True
        assert res1.entry.primary_reason == TopicBlockReason.TEMPORARILY_UNAVAILABLE
        assert res1.entry.causes[0].cooldown_until_turn_index == 5

        # Lặp lại y hệt -> idempotent no-op.
        res_dup = registry.register_block(
            TopicBlockRequest(
                block_key=key,
                reason=TopicBlockReason.TEMPORARILY_UNAVAILABLE,
                blocked_at_turn_index=5,
                details="HTTP 503 tạm thời",
            )
        )
        assert res_dup.idempotent_noop is True
        assert res_dup.canonical_delta.added_entries == ()
        assert res_dup.canonical_delta.unblocked_keys == ()

        # Thêm POLICY_PROHIBITED -> nâng primary lên POLICY_PROHIBITED nhưng vẫn giữ TEMPORARILY_UNAVAILABLE.
        res2 = registry.register_block(
            TopicBlockRequest(
                block_key=key,
                reason=TopicBlockReason.POLICY_PROHIBITED,
                blocked_at_turn_index=5,
                details="Vi phạm chính sách cấm",
            )
        )
        assert res2.entry is not None
        assert res2.entry.primary_reason == TopicBlockReason.POLICY_PROHIBITED
        assert res2.entry.all_reasons() == (
            TopicBlockReason.POLICY_PROHIBITED,
            TopicBlockReason.TEMPORARILY_UNAVAILABLE,
        )
        assert res2.canonical_delta.unblocked_keys == ()
        assert len(res2.canonical_delta.added_entries) == 1

        # Revalidate ở turn 6 -> TEMPORARILY_UNAVAILABLE hết cooldown nhưng POLICY_PROHIBITED vẫn còn!
        reval = registry.revalidate(
            RevalidationContext(
                tenant_id="tenant-a",
                session_id="session-1",
                plan_id="plan-1",
                plan_revision=1,
                current_attempted_turn_index=6,
                provider_still_unavailable=False,
            )
        )
        assert reval.fully_unblocked_keys == ()
        assert reval.canonical_delta.unblocked_keys == ()
        assert key in reval.canonical_snapshot.entries_by_key()
        assert reval.ledger_snapshot.entries[0].all_reasons() == (TopicBlockReason.POLICY_PROHIBITED,)

    def test_temporarily_unavailable_cooldown_and_infra_never_becomes_governance(self) -> None:
        """`GA-FIX-13`: turn 5 block còn block ở turn 5, mở ở turn 6 nếu sạch; lỗi tiếp vẫn là infra."""
        plan = _make_plan()
        registry = BlockedTopicRegistry(plan)
        key = _make_key(topic_id="topic-01")

        registry.register_block(
            TopicBlockRequest(
                block_key=key,
                reason=TopicBlockReason.TEMPORARILY_UNAVAILABLE,
                blocked_at_turn_index=5,
                details="Timeout lượt 5",
            )
        )

        # Turn 5: vẫn còn trong cooldown (5 > 5 là False).
        out_t5 = registry.revalidate(
            RevalidationContext(
                tenant_id="tenant-a",
                session_id="session-1",
                plan_id="plan-1",
                plan_revision=1,
                current_attempted_turn_index=5,
                provider_still_unavailable=False,
            )
        )
        assert key in out_t5.canonical_snapshot.entries_by_key()

        # Turn 6 nhưng provider vẫn lỗi -> giữ TEMPORARILY_UNAVAILABLE, KHÔNG biến thành OWNER_ACTION_REQUIRED.
        out_t6_down = registry.revalidate(
            RevalidationContext(
                tenant_id="tenant-a",
                session_id="session-1",
                plan_id="plan-1",
                plan_revision=1,
                current_attempted_turn_index=6,
                provider_still_unavailable=True,
            )
        )
        entry_t6 = out_t6_down.canonical_snapshot.entries_by_key()[key]
        assert entry_t6.reason == TopicBlockReason.TEMPORARILY_UNAVAILABLE

        # Turn 6 và provider khả dụng -> mở khóa hoàn toàn.
        out_t6_ok = registry.revalidate(
            RevalidationContext(
                tenant_id="tenant-a",
                session_id="session-1",
                plan_id="plan-1",
                plan_revision=1,
                current_attempted_turn_index=6,
                provider_still_unavailable=False,
            )
        )
        assert out_t6_ok.fully_unblocked_keys == (key,)
        assert out_t6_ok.canonical_delta.unblocked_keys == (key,)
        assert out_t6_ok.canonical_snapshot.entries == ()

    def test_blocked_never_overlaps_completed_and_from_ledger_snapshot_rejects_mismatch(self) -> None:
        """Giữ bất biến `blocked ∩ completed == ∅` và từ chối tampered `canonical_projection`."""
        plan = _make_plan()
        registry = BlockedTopicRegistry(plan)
        key = _make_key(topic_id="topic-01")

        # Đã completed -> register_block bị từ chối sạch.
        mut = registry.register_block(
            TopicBlockRequest(
                block_key=key,
                reason=TopicBlockReason.POLICY_PROHIBITED,
                blocked_at_turn_index=1,
                details="Không được block topic đã hoàn tất",
            ),
            completed_topic_ids=frozenset({"topic-01"}),
        )
        assert mut.applied is False
        assert mut.rejected_already_completed is True
        assert registry.active_blocked_ids("SKU-HONEY-01") == frozenset()

        # Block quản trị trước, rồi completed_topic_ids -> fail-closed (không tự xóa lặng lẽ nguyên nhân quản trị).
        registry.register_block(
            TopicBlockRequest(
                block_key=key,
                reason=TopicBlockReason.POLICY_PROHIBITED,
                blocked_at_turn_index=2,
                details="Block trước khi completed",
            )
        )
        with pytest.raises(ValueError):
            registry.revalidate(
                RevalidationContext(
                    tenant_id="tenant-a",
                    session_id="session-1",
                    plan_id="plan-1",
                    plan_revision=1,
                    current_attempted_turn_index=3,
                ),
                completed_topic_ids=frozenset({"topic-01"}),
            )

        # Với block non-governance (NOVELTY_COOLDOWN), completed_topic_ids gỡ sạch khỏi blocked.
        non_gov_key = _make_key(topic_id="topic-02")
        registry.register_block(
            TopicBlockRequest(
                block_key=non_gov_key,
                reason=TopicBlockReason.TEMPORARILY_UNAVAILABLE,
                blocked_at_turn_index=2,
                details="Block non-governance trước khi completed",
            )
        )
        reval = registry.revalidate(
            RevalidationContext(
                tenant_id="tenant-a",
                session_id="session-1",
                plan_id="plan-1",
                plan_revision=1,
                current_attempted_turn_index=3,
            ),
            completed_topic_ids=frozenset({"topic-02"}),
        )
        assert reval.fully_unblocked_keys == (non_gov_key,)
        assert "topic-02" not in registry.active_blocked_ids("SKU-HONEY-01")

        # Tamper canonical_projection trong BlockedTopicLedgerSnapshot bị từ chối.
        registry.register_block(
            TopicBlockRequest(
                block_key=key,
                reason=TopicBlockReason.TEMPORARILY_UNAVAILABLE,
                blocked_at_turn_index=4,
                details="Block lại để test snapshot",
            )
        )
        ledger = registry.to_ledger_snapshot()
        restored = BlockedTopicRegistry.from_ledger_snapshot(plan, ledger)
        assert restored.to_ledger_snapshot() == ledger

        tampered = BlockedTopicLedgerSnapshot.model_construct(
            contract_version=ledger.contract_version,
            tenant_id=ledger.tenant_id,
            session_id=ledger.session_id,
            plan_id=ledger.plan_id,
            plan_revision=ledger.plan_revision,
            entries=ledger.entries,
            retired_audit_entries=ledger.retired_audit_entries,
            canonical_projection=ledger.canonical_projection.model_copy(
                update={"entries": ()}
            ),
        )
        with pytest.raises((ValueError, ValidationError)):
            BlockedTopicRegistry.from_ledger_snapshot(plan, tampered)

    def test_window_w_exact_boundary_w_vs_w_plus_1_and_failed_turns_do_not_slide(self) -> None:
        """Phản ví dụ Window-`W`: đúng `N - idx == W` vẫn block, failed turns không trượt, `W + 1` mới mở."""
        plan = _make_plan()
        registry = BlockedTopicRegistry(plan)
        tracker = AckGroundedProgressTracker(
            tenant_id="tenant-a",
            session_id="session-1",
            session_epoch=1,
            window_size=5,
        )
        # 1 playback hoàn tất tại seq=0 (attempted_turn_index=1).
        ack0, app0 = _make_ack_pair(seq_hint=0, topic_id="topic-01")
        tracker.record_applied_ack(ack0, app0, attempted_turn_index=1)

        key = _make_key(topic_id="topic-01")
        registry.register_block(
            TopicBlockRequest(
                block_key=key,
                reason=TopicBlockReason.NOVELTY_EXHAUSTED_OR_REPETITION,
                blocked_at_turn_index=2,
                blocking_playback_seq_indices=(0,),
                ack_history=tracker.to_snapshot(),
                snapshot_versions=SnapshotVersions(knowledge_version=1, ocop_version=1, rights_version=1),
                details="Lặp ý trong cửa sổ W=5",
            )
        )

        # Thêm 4 lượt phát hoàn tất nữa -> N = 5 (N - 0 = 5 == W -> VẪN BLOCK!).
        for idx in range(1, 5):
            ack_i, app_i = _make_ack_pair(seq_hint=idx, topic_id="topic-02")
            tracker.record_applied_ack(ack_i, app_i, attempted_turn_index=idx + 2)

        # Failed turns không làm N tăng -> attempted_turn_index=20 nhưng N vẫn = 5 -> VẪN BLOCK!
        ack_fail, app_fail = _make_ack_pair(
            seq_hint=99,
            outcome=PlaybackOutcomeStatus.FAILED,
            apply_status=AckApplyStatus.IGNORED_NON_COMPLETED,
            applied=False,
        )
        tracker.record_applied_ack(ack_fail, app_fail, attempted_turn_index=20)

        out_at_w = registry.revalidate(
            RevalidationContext(
                tenant_id="tenant-a",
                session_id="session-1",
                plan_id="plan-1",
                plan_revision=1,
                current_attempted_turn_index=21,
                ack_history=tracker.to_snapshot(),
            )
        )
        assert key in out_at_w.canonical_snapshot.entries_by_key()
        assert out_at_w.earliest_window_exit_playback_count == 6
        assert out_at_w.remaining_playbacks_until_window_exit == 1

        # Thử kv bump nhưng KHÔNG có verified_new_claim_topic_ids -> VẪN BLOCK.
        out_kv_no_claim = registry.revalidate(
            RevalidationContext(
                tenant_id="tenant-a",
                session_id="session-1",
                plan_id="plan-1",
                plan_revision=1,
                current_attempted_turn_index=21,
                ack_history=tracker.to_snapshot(),
                current_snapshot_versions_by_sku=(
                    ("SKU-HONEY-01", SnapshotVersions(knowledge_version=2, ocop_version=1, rights_version=1)),
                ),
            )
        )
        assert key in out_kv_no_claim.canonical_snapshot.entries_by_key()

        # Thêm đúng 1 PlaybackCompleted nữa -> N = 6 (N - 0 = 6 > W=5 -> MỞ KHÓA!).
        ack5, app5 = _make_ack_pair(seq_hint=5, topic_id="topic-02")
        tracker.record_applied_ack(ack5, app5, attempted_turn_index=22)
        out_at_w_plus_1 = registry.revalidate(
            RevalidationContext(
                tenant_id="tenant-a",
                session_id="session-1",
                plan_id="plan-1",
                plan_revision=1,
                current_attempted_turn_index=23,
                ack_history=tracker.to_snapshot(),
            )
        )
        assert out_at_w_plus_1.fully_unblocked_keys == (key,)
        assert out_at_w_plus_1.canonical_snapshot.entries == ()

    def test_contradictory_evidence_preserves_multi_version_findings_and_blocks_regression(self) -> None:
        """Giữ nguyên finding v1 khi có finding v2, chặn version regression và `UNCERTAIN_AMBIGUOUS`."""
        plan = _make_plan()
        registry = BlockedTopicRegistry(plan)
        key = _make_key(topic_id="topic-01")

        f1 = ConflictFindingReference(
            finding_id="find-price-v1",
            snapshot_versions=SnapshotVersions(knowledge_version=1, ocop_version=2, rights_version=1),
            severity=ConflictSeverity.TOPIC_LEVEL,
        )
        f2 = ConflictFindingReference(
            finding_id="find-weight-v2",
            snapshot_versions=SnapshotVersions(knowledge_version=2, ocop_version=2, rights_version=1),
            severity=ConflictSeverity.TOPIC_LEVEL,
        )

        registry.register_block(
            TopicBlockRequest(
                block_key=key,
                reason=TopicBlockReason.CONTRADICTORY_EVIDENCE,
                blocked_at_turn_index=1,
                conflict_findings=(f1,),
                details="Mâu thuẫn giá tại kv=1",
            )
        )
        # Đăng ký thêm f2 ở kv=2 -> KHÔNG được xóa f1!
        res_add = registry.register_block(
            TopicBlockRequest(
                block_key=key,
                reason=TopicBlockReason.CONTRADICTORY_EVIDENCE,
                blocked_at_turn_index=2,
                conflict_findings=(f2,),
                details="Mâu thuẫn khối lượng tại kv=2",
            )
        )
        assert res_add.entry is not None
        assert len(res_add.entry.causes[0].conflict_findings) == 2

        def _verified_clean_for_versions(sv: SnapshotVersions) -> VerifiedConflictRevalidationEvidence:
            det = EvidenceConflictDetector()
            ev_in = EvidenceConflictInput(
                target_tenant_id="tenant-a",
                target_sku_id="SKU-HONEY-01",
                projection_mode="FULL_RECORDS",
                snapshot_versions=sv,
                fact=FactRecord(
                    tenant_id="tenant-a",
                    sku_id="SKU-HONEY-01",
                    sku_name="Mật ong hoa cà phê",
                    price_vnd=159_000,
                    weight_display="500ml",
                    expiry_display="24 tháng",
                    origin="Đắk Lắk",
                    ingredients=("Mật ong nguyên chất",),
                    storage_instructions="Nơi khô ráo",
                    knowledge_version=sv.knowledge_version,
                    approval_kind=ApprovalMetadataKind.EXPLICIT,
                    approval_status="APPROVED",
                    validity_kind=ValidityBoundKind.EXPLICIT_BOUNDED,
                    valid_from=BASE_TS - timedelta(days=30),
                    valid_until=BASE_TS + timedelta(days=30),
                ),
                eligibility=EligibilityRecord(
                    tenant_id="tenant-a",
                    sku_id="SKU-HONEY-01",
                    ocop_status="VERIFIED",
                    ocop_version=sv.ocop_version,
                    ocop_code="OCOP-4S",
                    food_safety_verified=True,
                    rights_status="ACTIVE",
                    rights_version=sv.rights_version,
                ),
                chunks=(
                    EvidenceRecord(
                        evidence_id="ev-clean-1",
                        tenant_id="tenant-a",
                        sku_id="SKU-HONEY-01",
                        section="overview",
                        content="Mật ong hoa cà phê 500ml giá 159.000đ, hạn dùng 24 tháng.",
                        knowledge_version=sv.knowledge_version,
                        approval_kind=ApprovalMetadataKind.EXPLICIT,
                        approval_status="APPROVED",
                        validity_kind=ValidityBoundKind.NOT_APPLICABLE_BY_CONTRACT,
                    ),
                ),
            )
            prep = det.prepare_evidence(ev_in, evaluation_time=BASE_TS)
            cur = CurrentEvidenceContext.from_evidence_input(
                ev_in,
                evaluation_time=BASE_TS,
                plan_revision=1,
            )
            scope = ConflictDetectionScope(
                tenant_id="tenant-a",
                session_id="session-1",
                plan_id="plan-1",
                sku_id="SKU-HONEY-01",
                plan_revision=1,
                topic_id="topic-01",
            )
            return VerifiedConflictRevalidationEvidence.evaluate_with_detector(
                det,
                prep,
                scope=scope,
                current_context=cur,
            )

        # Kiểm tra tụt phiên bản (kv=3 nhưng ov=1 < 2) -> bị chặn!
        sv_reg = SnapshotVersions(knowledge_version=3, ocop_version=1, rights_version=1)
        out_reg = registry.revalidate(
            RevalidationContext(
                tenant_id="tenant-a",
                session_id="session-1",
                plan_id="plan-1",
                plan_revision=1,
                current_attempted_turn_index=3,
                current_snapshot_versions_by_sku=(("SKU-HONEY-01", sv_reg),),
                verified_conflict_reports=(_verified_clean_for_versions(sv_reg),),
            )
        )
        assert len(out_reg.ledger_snapshot.entries[0].causes[0].conflict_findings) == 2

        # Kiểm tra tại (2, 2, 1): f1 được gỡ, NHƯNG f2 vẫn còn chưa giải quyết nên giữ block!
        sv_v2 = SnapshotVersions(knowledge_version=2, ocop_version=2, rights_version=1)
        out_v2 = registry.revalidate(
            RevalidationContext(
                tenant_id="tenant-a",
                session_id="session-1",
                plan_id="plan-1",
                plan_revision=1,
                current_attempted_turn_index=4,
                current_snapshot_versions_by_sku=(("SKU-HONEY-01", sv_v2),),
                verified_conflict_reports=(_verified_clean_for_versions(sv_v2),),
            )
        )
        remaining_findings = out_v2.ledger_snapshot.entries[0].causes[0].conflict_findings
        assert remaining_findings == (f2,)

        # Báo cáo UNCERTAIN_AMBIGUOUS tại (3, 2, 1) -> VẪN GIỮ BLOCK!
        sv_v3 = SnapshotVersions(knowledge_version=3, ocop_version=2, rights_version=1)
        uncertain_report = EvidenceConflictReport(
            report_id="rep-unc",
            tenant_id="tenant-a",
            session_id="session-1",
            plan_id="plan-1",
            sku_id="SKU-HONEY-01",
            topic_id="topic-01",
            overall_status=ConflictStatus.UNCERTAIN_AMBIGUOUS,
            findings=(
                EvidenceConflictFinding(
                    finding_id="find-amb",
                    tenant_id="tenant-a",
                    session_id="session-1",
                    plan_id="plan-1",
                    sku_id="SKU-HONEY-01",
                    topic_id="topic-01",
                    group=EvidenceConflictGroup.WEIGHT_SPEC,
                    severity=ConflictSeverity.TOPIC_LEVEL,
                    status=ConflictStatus.UNCERTAIN_AMBIGUOUS,
                    source_a="A",
                    source_b="B",
                    normalized_a="500g",
                    normalized_b="500ml",
                    explanation="Mơ hồ đơn vị",
                ),
            ),
            checked_at=BASE_TS,
        )
        out_unc = registry.revalidate(
            RevalidationContext(
                tenant_id="tenant-a",
                session_id="session-1",
                plan_id="plan-1",
                plan_revision=1,
                current_attempted_turn_index=5,
                current_snapshot_versions_by_sku=(("SKU-HONEY-01", sv_v3),),
                conflict_reports=(uncertain_report,),
            )
        )
        assert key in out_unc.canonical_snapshot.entries_by_key()

        # Sạch tại (3, 2, 1) với chứng cứ T03 được niêm phong -> mở khóa hoàn toàn!
        out_v3_clean = registry.revalidate(
            RevalidationContext(
                tenant_id="tenant-a",
                session_id="session-1",
                plan_id="plan-1",
                plan_revision=1,
                current_attempted_turn_index=6,
                current_snapshot_versions_by_sku=(("SKU-HONEY-01", sv_v3),),
                verified_conflict_reports=(_verified_clean_for_versions(sv_v3),),
            )
        )
        assert out_v3_clean.fully_unblocked_keys == (key,)

    def test_plan_migration_retires_removed_or_reskued_topics_and_requires_fresh_ptg_on_new_revision(
        self,
    ) -> None:
        """`GA-FIX-06`: di trú sang revision mới, đưa topic xóa/đổi SKU vào retired, không kế thừa pass cũ."""
        plan_v1 = _make_plan(plan_revision=1, topic_2_sku="SKU-HONEY-01")
        registry = BlockedTopicRegistry(plan_v1)

        k1 = _make_key(plan_revision=1, topic_id="topic-01")
        k2 = _make_key(plan_revision=1, topic_id="topic-02")

        registry.register_block(
            TopicBlockRequest(
                block_key=k1,
                reason=TopicBlockReason.POLICY_PROHIBITED,
                blocked_at_turn_index=1,
                details="Cấm ở revision 1",
            )
        )
        registry.register_block(
            TopicBlockRequest(
                block_key=k2,
                reason=TopicBlockReason.OWNER_ACTION_REQUIRED,
                blocked_at_turn_index=2,
                details="Chờ owner ở revision 1",
            )
        )

        # Cùng revision=1 dù có ProhibitedTopicCheckResult PASS cũng KHÔNG được mở khóa POLICY_PROHIBITED.
        fake_same_rev_ptg = ProhibitedTopicCheckResult(
            decision_id="ptg-rev1",
            rule_version="e04-t04-ptg-v1",
            check_layer="TOPIC_LAYER",
            status=ProhibitedCheckStatus.PASS,
            passed=True,
            failure_classification=PolicyFailureClassification.NONE,
            checked_sku_ids=("SKU-HONEY-01",),
            all_referenced_skus_checked=True,
            tenant_id="tenant-a",
            session_id="session-1",
            plan_id="plan-1",
            plan_revision=1,
            policy_fingerprint="a" * 64,
            plan_content_fingerprint=compute_story_plan_fingerprint(plan_v1),
            topic_id="topic-01",
            evaluated_at=BASE_TS,
        )
        out_same_rev = registry.revalidate(
            RevalidationContext(
                tenant_id="tenant-a",
                session_id="session-1",
                plan_id="plan-1",
                plan_revision=1,
                current_attempted_turn_index=3,
                prohibited_check_results=(fake_same_rev_ptg,),
            )
        )
        assert k1 in out_same_rev.canonical_snapshot.entries_by_key()

        # Kế hoạch chưa APPROVED phải bị từ chối khi migrate.
        draft_v2 = _make_plan(
            plan_revision=2,
            approval_status=StoryPlanApprovalStatus.DRAFT,
        )
        with pytest.raises(ValueError):
            registry.migrate_to_plan_revision(draft_v2)

        # Plan v2: đổi nội dung topic-01 + đổi SKU topic-02 sang SKU-TEA-02 (trong arc không gắn SKU).
        plan_v2 = StoryPlan(
            plan_id="plan-1",
            tenant_id="tenant-a",
            session_id="session-1",
            plan_revision=2,
            approval_status=StoryPlanApprovalStatus.APPROVED,
            approved_by="owner-a",
            approved_at=BASE_TS,
            session_goal="Migration v2",
            pinned_sku_ids=["SKU-HONEY-01", "SKU-TEA-02"],
            knowledge_versions_by_sku={"SKU-HONEY-01": 1, "SKU-TEA-02": 1},
            arcs=[
                StoryArc(
                    arc_id="arc-01",
                    position=1,
                    title="Arc Mật Ong",
                    sku_id=None,
                    target_duration_sec=180,
                    topics=[
                        StoryTopic(
                            topic_id="topic-01",
                            title="Nguồn gốc mật ong đã chuẩn hóa",
                            sku_id="SKU-HONEY-01",
                            is_mandatory=False,
                            talking_points=["Mật ong hoa cà phê nguyên chất."],
                        ),
                        StoryTopic(
                            topic_id="topic-02",
                            title="Hướng dẫn bảo quản",
                            sku_id="SKU-TEA-02",
                            is_mandatory=False,
                        ),
                    ],
                )
            ],
        )

        # Truyền PTG result cũ (mang plan_content_fingerprint của v1) -> KHÔNG được tự mở khóa!
        stale_fp_ptg = ProhibitedTopicCheckResult(
            decision_id="ptg-stale-fp",
            rule_version="e04-t04-ptg-v1",
            check_layer="TOPIC_LAYER",
            status=ProhibitedCheckStatus.PASS,
            passed=True,
            failure_classification=PolicyFailureClassification.NONE,
            checked_sku_ids=("SKU-HONEY-01",),
            all_referenced_skus_checked=True,
            tenant_id="tenant-a",
            session_id="session-1",
            plan_id="plan-1",
            plan_revision=2,
            policy_fingerprint="a" * 64,
            plan_content_fingerprint=compute_story_plan_fingerprint(plan_v1),
            topic_id="topic-01",
            evaluated_at=BASE_TS,
        )
        mig = registry.migrate_to_plan_revision(
            plan_v2,
            revalidation_context=RevalidationContext(
                tenant_id="tenant-a",
                session_id="session-1",
                plan_id="plan-1",
                plan_revision=2,
                current_attempted_turn_index=4,
                prohibited_check_results=(stale_fp_ptg,),
            ),
        )
        # topic-02 đổi SKU nên bị đưa vào retired_audit_entries.
        assert [r.block_key for r in mig.retired_entries] == [k2]
        assert len(mig.ledger_snapshot.retired_audit_entries) == 1
        # topic-01 di trú sang revision=2, cập nhật is_mandatory=False & topic_content_fingerprint mới, và VẪN BLOCK!
        k1_v2 = _make_key(plan_revision=2, topic_id="topic-01")
        assert k1_v2 in mig.canonical_snapshot.entries_by_key()
        migrated_t1 = mig.ledger_snapshot.entries[0]
        assert migrated_t1.is_mandatory is False
        assert migrated_t1.topic_content_fingerprint == compute_topic_content_fingerprint(
            plan_v2.arcs[0].topics[0]
        )

        # Dùng PTG result sạch khớp đúng plan_v2 -> mở khóa thành công!
        fresh_ptg = ProhibitedTopicCheckResult(
            decision_id="ptg-v2-clean",
            rule_version="e04-t04-ptg-v1",
            check_layer="TOPIC_LAYER",
            status=ProhibitedCheckStatus.PASS,
            passed=True,
            failure_classification=PolicyFailureClassification.NONE,
            checked_sku_ids=("SKU-HONEY-01",),
            all_referenced_skus_checked=True,
            tenant_id="tenant-a",
            session_id="session-1",
            plan_id="plan-1",
            plan_revision=2,
            policy_fingerprint="b" * 64,
            plan_content_fingerprint=compute_story_plan_fingerprint(plan_v2),
            topic_id="topic-01",
            evaluated_at=BASE_TS,
        )
        out_v2_ok = registry.revalidate(
            RevalidationContext(
                tenant_id="tenant-a",
                session_id="session-1",
                plan_id="plan-1",
                plan_revision=2,
                current_attempted_turn_index=5,
                prohibited_check_results=(fresh_ptg,),
            )
        )
        assert out_v2_ok.fully_unblocked_keys == (k1_v2,)

    def test_owner_action_waits_for_conflict_or_policy_blocker_and_partial_unblock_updates_delta(
        self,
    ) -> None:
        """`OWNER_ACTION_REQUIRED` không mở khi còn conflict/policy; gỡ 1 cause giữ key khỏi `unblocked_keys`."""
        plan = _make_plan()
        registry = BlockedTopicRegistry(plan)
        tracker = AckGroundedProgressTracker(
            tenant_id="tenant-a",
            session_id="session-1",
            session_epoch=1,
            window_size=5,
        )
        ack0, app0 = _make_ack_pair(seq_hint=0, topic_id="topic-01")
        tracker.record_applied_ack(ack0, app0, attempted_turn_index=0)

        key = _make_key(topic_id="topic-01")
        registry.register_block(
            TopicBlockRequest(
                block_key=key,
                reason=TopicBlockReason.NOVELTY_EXHAUSTED_OR_REPETITION,
                blocked_at_turn_index=1,
                blocking_playback_seq_indices=(0,),
                ack_history=tracker.to_snapshot(),
                details="Lặp ý",
            )
        )
        ver1 = SnapshotVersions(knowledge_version=1, ocop_version=1, rights_version=1)
        registry.register_block(
            TopicBlockRequest(
                block_key=key,
                reason=TopicBlockReason.OWNER_ACTION_REQUIRED,
                blocked_at_turn_index=2,
                snapshot_versions=ver1,
                details="Thiếu OCOP",
            )
        )

        # Nếu chỉ có sku_eligibility_by_sku=True mà thiếu bằng chứng version/revision mới -> giữ nguyên OWNER_ACTION_REQUIRED.
        unversioned_out = registry.revalidate(
            RevalidationContext(
                tenant_id="tenant-a",
                session_id="session-1",
                plan_id="plan-1",
                plan_revision=1,
                current_attempted_turn_index=3,
                ack_history=tracker.to_snapshot(),
                sku_eligibility_by_sku=(("SKU-HONEY-01", True),),
            )
        )
        assert unversioned_out.canonical_delta.unblocked_keys == ()
        assert unversioned_out.partially_cleared_reasons == ()

        # Nếu version không tăng so với ver1 (1, 1, 1) -> vẫn giữ nguyên OWNER_ACTION_REQUIRED.
        same_ver_out = registry.revalidate(
            RevalidationContext(
                tenant_id="tenant-a",
                session_id="session-1",
                plan_id="plan-1",
                plan_revision=1,
                current_attempted_turn_index=3,
                ack_history=tracker.to_snapshot(),
                sku_eligibility_by_sku=(("SKU-HONEY-01", True),),
                current_snapshot_versions_by_sku=(("SKU-HONEY-01", ver1),),
            )
        )
        assert same_ver_out.canonical_delta.unblocked_keys == ()
        assert same_ver_out.partially_cleared_reasons == ()

        # Khi kèm current_snapshot_versions_by_sku + sku_eligibility_by_sku=True, OWNER_ACTION_REQUIRED được gỡ nhưng NOVELTY vẫn còn -> primary hạ xuống NOVELTY, unblocked_keys=().
        partial_out = registry.revalidate(
            RevalidationContext(
                tenant_id="tenant-a",
                session_id="session-1",
                plan_id="plan-1",
                plan_revision=1,
                current_attempted_turn_index=3,
                ack_history=tracker.to_snapshot(),
                sku_eligibility_by_sku=(("SKU-HONEY-01", True),),
                current_snapshot_versions_by_sku=(
                    ("SKU-HONEY-01", SnapshotVersions(knowledge_version=2, ocop_version=1, rights_version=1)),
                ),
            )
        )
        assert partial_out.canonical_delta.unblocked_keys == ()
        assert len(partial_out.canonical_delta.added_entries) == 1
        assert partial_out.canonical_delta.added_entries[0].reason == TopicBlockReason.NOVELTY_EXHAUSTED_OR_REPETITION
        assert partial_out.partially_cleared_reasons == ((key, (TopicBlockReason.OWNER_ACTION_REQUIRED,)),)
