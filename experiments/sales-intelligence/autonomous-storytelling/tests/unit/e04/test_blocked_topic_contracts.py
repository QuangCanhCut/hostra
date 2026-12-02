"""Kiểm thử đơn vị cho `BlockKey` 6 chiều, `BlockedTopicEntry/Snapshot/Delta` và cô lập `AgentState` (`E04-T02`).

1. File này giải quyết vấn đề gì?
   Xác minh các hợp đồng dữ liệu chặn chủ đề xuyên lượt dùng khóa tổ hợp 6 chiều, ngăn rò rỉ
   đa tenant/session/plan, bảo toàn `blocked != completed` (`SHG-11`) và tương thích ngược `AgentState`.
2. Trách nhiệm chính của module là gì?
   Kiểm tra phân biệt 6 chiều `BlockKey`, ràng buộc reason-scope, version freshness, từ chối trùng lặp
   và lệch scope trong `Snapshot`/`Delta`, từ chối mâu thuẫn vừa block vừa unblock trong cùng `Delta`,
   và tương thích `AgentState.blocked_topics_snapshot=None` cho dữ liệu E01 lịch sử.
3. Module này liên kết với các thành phần nào?
   Kiểm thử `p06.schemas.resilience` (`BlockKey`, `BlockedTopic*`) và `p06.schemas.state.AgentState`.
4. Input và output chính là gì?
   Input là các bản ghi block hợp lệ và cố tình vi phạm scope/bất biến; Output là kết quả pytest tất định.
5. Có những constraints hoặc invariants quan trọng nào?
   Không triển khai `BlockedTopicRegistry` runtime lifecycle, Stall Escape hay cooldown execution (thuộc T05).
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from p06.schemas import (
    AgentState,
    BlockedTopicDelta,
    BlockedTopicEntry,
    BlockedTopicRegistrySnapshot,
    BlockKey,
    StoryArc,
    StoryCheckpoint,
    StoryPlan,
    StoryPlanApprovalStatus,
    StoryTopic,
    TopicBlockReason,
    TopicBlockScope,
)


def _make_block_key(
    *,
    tenant_id: str = "tenant-a",
    session_id: str = "session-1",
    plan_id: str = "plan-1",
    sku_id: str = "SKU-HONEY-01",
    plan_revision: int = 1,
    topic_id: str = "topic-01",
) -> BlockKey:
    """Khởi tạo nhanh `BlockKey` 6 chiều hợp lệ."""
    return BlockKey(
        tenant_id=tenant_id,
        session_id=session_id,
        plan_id=plan_id,
        sku_id=sku_id,
        plan_revision=plan_revision,
        topic_id=topic_id,
    )


def _make_entry(
    *,
    key: BlockKey | None = None,
    reason: TopicBlockReason = TopicBlockReason.NOVELTY_EXHAUSTED_OR_REPETITION,
    scope: TopicBlockScope = TopicBlockScope.WINDOW_BOUNDED,
    evidence_knowledge_version: int | None = 1,
    blocked_at_turn_index: int = 4,
    blocking_played_turn_indices: tuple[int, ...] = (1, 3),
    cooldown_until_turn_index: int | None = 9,
) -> BlockedTopicEntry:
    """Khởi tạo nhanh `BlockedTopicEntry` hợp lệ phục vụ kiểm thử."""
    return BlockedTopicEntry(
        block_key=key or _make_block_key(),
        evidence_knowledge_version=evidence_knowledge_version,
        ocop_version=1,
        rights_version=1,
        reason=reason,
        scope=scope,
        blocked_at_turn_index=blocked_at_turn_index,
        blocking_played_turn_indices=blocking_played_turn_indices,
        cooldown_until_turn_index=cooldown_until_turn_index,
        blocking_turn_ids=("turn-004",),
        details="Lặp ý trong cửa sổ W",
        is_mandatory=True,
    )


def _make_agent_state(
    *,
    completed_topic_ids: frozenset[str] = frozenset(),
    blocked_topics_snapshot: BlockedTopicRegistrySnapshot | None = None,
) -> AgentState:
    """Tạo `AgentState` tối giản cho kiểm thử cô lập `blocked_topics_snapshot`."""
    plan = StoryPlan(
        plan_id="plan-1",
        tenant_id="tenant-a",
        session_id="session-1",
        plan_revision=1,
        approval_status=StoryPlanApprovalStatus.APPROVED,
        approved_by="owner-a",
        approved_at=datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
        session_goal="Test blocked topics",
        pinned_sku_ids=["SKU-HONEY-01"],
        knowledge_versions_by_sku={"SKU-HONEY-01": 1},
        arcs=[
            StoryArc(
                arc_id="arc-01",
                position=1,
                title="Arc 1",
                sku_id="SKU-HONEY-01",
                target_duration_sec=200,
                topics=[
                    StoryTopic(topic_id="topic-01", title="Topic 1", sku_id="SKU-HONEY-01"),
                    StoryTopic(topic_id="topic-02", title="Topic 2", sku_id="SKU-HONEY-01"),
                ],
            )
        ],
    )
    cp = StoryCheckpoint(
        tenant_id="tenant-a",
        session_id="session-1",
        session_epoch=1,
        plan_id="plan-1",
        plan_revision=1,
        active_sku_id="SKU-HONEY-01",
        current_arc_id="arc-01",
        next_topic_id="topic-02",
    )
    return AgentState(
        tenant_id="tenant-a",
        session_id="session-1",
        session_epoch=1,
        active_sku_id="SKU-HONEY-01",
        story_plan=plan,
        story_checkpoint=cp,
        completed_topic_ids=completed_topic_ids,
        blocked_topics_snapshot=blocked_topics_snapshot,
    )


class TestBlockKeyAndEntryInvariants:
    """Kiểm định tính duy nhất 6 chiều của `BlockKey` và bất biến `BlockedTopicEntry`."""

    def test_block_key_distinguishes_all_6_dimensions_and_is_hashable(self) -> None:
        """Thay đổi bất kỳ chiều nào trong 6 chiều phải tạo thành khóa khác nhau."""
        base = _make_block_key()
        variants = (
            _make_block_key(tenant_id="tenant-b"),
            _make_block_key(session_id="session-2"),
            _make_block_key(plan_id="plan-2"),
            _make_block_key(sku_id="SKU-TEA-02"),
            _make_block_key(plan_revision=2),
            _make_block_key(topic_id="topic-02"),
        )
        all_keys = {base, *variants}
        assert len(all_keys) == 7
        assert base.as_scope_tuple() == (
            "tenant-a",
            "session-1",
            "plan-1",
            "SKU-HONEY-01",
            1,
            "topic-01",
        )

    def test_entry_deep_immutability_and_roundtrip(self) -> None:
        """Kiểm tra khóa gán thuộc tính và JSON round-trip giữ nguyên kiểu tuple/BlockKey."""
        entry = _make_entry()
        assert isinstance(entry.blocking_played_turn_indices, tuple)
        assert isinstance(entry.blocking_turn_ids, tuple)

        with pytest.raises(ValidationError):
            entry.details = "mutated"  # type: ignore[misc]
        with pytest.raises(ValidationError):
            entry.block_key.tenant_id = "tenant-b"  # type: ignore[misc]

        restored = BlockedTopicEntry.model_validate_json(entry.model_dump_json())
        assert restored == entry

    @pytest.mark.parametrize(
        ("reason", "bad_scope"),
        [
            (TopicBlockReason.TEMPORARILY_UNAVAILABLE, TopicBlockScope.PLAN_REVISION_BOUNDED),
            (TopicBlockReason.POLICY_PROHIBITED, TopicBlockScope.TURN_LOCAL),
            (TopicBlockReason.CONTRADICTORY_EVIDENCE, TopicBlockScope.WINDOW_BOUNDED),
            (TopicBlockReason.NOVELTY_EXHAUSTED_OR_REPETITION, TopicBlockScope.VERSION_BOUNDED),
            (TopicBlockReason.OWNER_ACTION_REQUIRED, TopicBlockScope.TURN_LOCAL),
        ],
    )
    def test_mismatched_reason_and_scope_rejected(
        self,
        reason: TopicBlockReason,
        bad_scope: TopicBlockScope,
    ) -> None:
        """Từ chối gắn sai `TopicBlockScope` cho từng `TopicBlockReason`."""
        with pytest.raises(ValidationError):
            _make_entry(reason=reason, scope=bad_scope)

    def test_entry_version_and_turn_index_bounds_rejected(self) -> None:
        """Từ chối thiếu version với `VERSION_BOUNDED`, cooldown < blocked_at, hoặc turn index vượt/trùng."""
        with pytest.raises(ValidationError):
            BlockedTopicEntry(
                block_key=_make_block_key(),
                reason=TopicBlockReason.CONTRADICTORY_EVIDENCE,
                scope=TopicBlockScope.VERSION_BOUNDED,
                blocked_at_turn_index=2,
                details="Conflict",
                is_mandatory=True,
            )

        with pytest.raises(ValidationError):
            _make_entry(blocked_at_turn_index=5, cooldown_until_turn_index=4)

        with pytest.raises(ValidationError):
            _make_entry(blocked_at_turn_index=3, blocking_played_turn_indices=(4,))

        with pytest.raises(ValidationError):
            _make_entry(blocked_at_turn_index=5, blocking_played_turn_indices=(1, 1))


class TestBlockedSnapshotDeltaAndAgentStateIsolation:
    """Kiểm định cô lập scope của `BlockedTopicRegistrySnapshot`/`Delta` và `AgentState`."""

    def test_snapshot_rejects_duplicates_and_scope_mismatch(self) -> None:
        """Từ chối trùng `BlockKey` và từ chối entry thuộc tenant/session/plan/revision khác."""
        entry = _make_entry()
        snap = BlockedTopicRegistrySnapshot(
            tenant_id="tenant-a",
            session_id="session-1",
            plan_id="plan-1",
            plan_revision=1,
            entries=(entry,),
        )
        assert snap.active_blocked_ids(
            tenant_id="tenant-a",
            session_id="session-1",
            plan_id="plan-1",
            sku_id="SKU-HONEY-01",
            plan_revision=1,
        ) == frozenset({"topic-01"})
        assert snap.active_blocked_ids(
            tenant_id="tenant-b",
            session_id="session-1",
            plan_id="plan-1",
            sku_id="SKU-HONEY-01",
            plan_revision=1,
        ) == frozenset()

        # MappingProxyType không cho phép đột biến tại chỗ.
        proxy = snap.entries_by_key()
        with pytest.raises(TypeError):
            proxy[entry.block_key] = entry  # type: ignore[index]

        with pytest.raises(ValidationError):
            BlockedTopicRegistrySnapshot(
                tenant_id="tenant-a",
                session_id="session-1",
                plan_id="plan-1",
                entries=(entry, entry),
            )

        for mismatch_key in (
            _make_block_key(tenant_id="tenant-other"),
            _make_block_key(session_id="session-other"),
            _make_block_key(plan_id="plan-other"),
            _make_block_key(plan_revision=2),
        ):
            with pytest.raises(ValidationError):
                BlockedTopicRegistrySnapshot(
                    tenant_id="tenant-a",
                    session_id="session-1",
                    plan_id="plan-1",
                    plan_revision=1,
                    entries=(_make_entry(key=mismatch_key),),
                )

    def test_delta_preserves_typed_identity_and_rejects_conflicts(self) -> None:
        """`BlockedTopicDelta` giữ `BlockKey` 6 chiều và từ chối vừa block vừa unblock cùng khóa."""
        k1 = _make_block_key(topic_id="topic-01")
        k2 = _make_block_key(topic_id="topic-02")
        delta = BlockedTopicDelta(
            tenant_id="tenant-a",
            session_id="session-1",
            plan_id="plan-1",
            plan_revision=1,
            added_entries=(_make_entry(key=k1),),
            unblocked_keys=(k2,),
        )
        restored = BlockedTopicDelta.model_validate_json(delta.model_dump_json())
        assert restored == delta

        with pytest.raises(ValidationError):
            BlockedTopicDelta(
                tenant_id="tenant-a",
                session_id="session-1",
                plan_id="plan-1",
                added_entries=(_make_entry(key=k1),),
                unblocked_keys=(k1,),
            )

        with pytest.raises(ValidationError):
            BlockedTopicDelta(
                tenant_id="tenant-a",
                session_id="session-1",
                plan_id="plan-1",
                unblocked_keys=(_make_block_key(tenant_id="tenant-evil"),),
            )

    def test_agent_state_legacy_none_and_blocked_ne_completed_invariant(self) -> None:
        """`AgentState` E01 (`blocked_topics_snapshot=None`) hợp lệ và cấm `blocked ∩ completed != ∅`."""
        legacy_state = _make_agent_state(blocked_topics_snapshot=None)
        assert legacy_state.blocked_topics_snapshot is None
        eff = legacy_state.effective_blocked_topics_snapshot()
        assert eff.tenant_id == "tenant-a"
        assert eff.entries == ()

        snap = BlockedTopicRegistrySnapshot(
            tenant_id="tenant-a",
            session_id="session-1",
            plan_id="plan-1",
            plan_revision=1,
            entries=(_make_entry(key=_make_block_key(topic_id="topic-01")),),
        )
        valid_e04 = _make_agent_state(
            completed_topic_ids=frozenset({"topic-02"}),
            blocked_topics_snapshot=snap,
        )
        assert valid_e04.blocked_topics_snapshot == snap

        with pytest.raises(ValidationError):
            _make_agent_state(
                completed_topic_ids=frozenset({"topic-01"}),
                blocked_topics_snapshot=snap,
            )

        bad_tenant_snap = BlockedTopicRegistrySnapshot(
            tenant_id="tenant-other",
            session_id="session-1",
            plan_id="plan-1",
            entries=(_make_entry(key=_make_block_key(tenant_id="tenant-other")),),
        )
        with pytest.raises(ValidationError):
            _make_agent_state(blocked_topics_snapshot=bad_tenant_snap)
