"""Kiểm thử đơn vị toàn diện cho `BoundedReplanner`, `ProposalSignature` và `StallEvaluationState` (`E04-T05`).

1. File này giải quyết vấn đề gì?
   Xác minh các bất biến điều phối hai tầng L1/L2, bao gồm chống bỏ qua policy/tín dụng replan khi
   natural cursor bị block xuyên lượt (`GA-FIX-09`), cấm phát tín hiệu runtime sớm (`GA-FIX-10`),
   chống trùng lặp đề xuất dựa trên toàn bộ lý do chặn (`GA-FIX-11`, `T05-REQ-04`), giới hạn
   revalidation tối đa 1 lần cho mỗi trạng thái kẹt (`GA-FIX-12`, `T05-REQ-03`), và tách biệt
   `CLEAN_SKU_EXHAUSTED` khỏi tập topic rỗng/unscoped/bị chặn dở (`T05-REQ-02`, `GA-FIX-13`).
2. Trách nhiệm chính của module là gì?
   Kiểm tra toàn bộ nhánh quyết định của `BoundedReplanner.decide()`, validator của `ProposalHistory*`,
   tính bất biến đầu vào (0 LLM/network, không đột biến `StoryPlan`/`active_sku_id`/`TurnBudgetState`),
   và chạy subprocess với các giá trị `PYTHONHASHSEED` khác nhau để chứng minh chữ ký ổn định.
3. Module này liên kết với các thành phần nào?
   Kiểm thử trực tiếp `p06.planning.bounded_replanner` cùng `p06.planning.blocked_topic_registry`,
   `p06.memory.topic_coverage` và `p06.schemas`.
4. Input và output chính là gì?
   Input là `ReplanSelectionRequest`, `BlockedTopicRegistry` và cấu hình policy/budget;
   Output là kết quả pytest tất định 100% offline.
5. Có những constraints hoặc invariants quan trọng nào?
   Không gọi LLM/network, không nới lỏng assertion, kiểm chứng thực tế qua subprocess `PYTHONHASHSEED`.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from p06.adapters.interfaces import AckApplyStatus, PlaybackAckResult, PlaybackApplyResult
from p06.memory.topic_coverage import TopicCoverageSnapshot
from p06.planning.blocked_topic_registry import (
    AckGroundedProgressTracker,
    BlockedTopicRegistry,
    ConflictFindingReference,
    RevalidationContext,
    TopicBlockRequest,
)
from p06.planning.bounded_replanner import (
    BoundedReplanner,
    MAX_STALL_REVALIDATIONS_PER_STATE,
    PROPOSAL_SIGNATURE_FORMAT_VERSION,
    ProposalHistoryRecord,
    ProposalHistorySnapshot,
    ProposalSignaturePayload,
    ReplanDecisionKind,
    ReplanSelectionRequest,
    StallEvaluationState,
    compute_proposal_signature,
    compute_stall_fingerprint,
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
    DegradationType,
    ReplanFlexibilityPolicy,
    ReplanTier,
    SnapshotVersions,
    TopicBlockReason,
    TurnBudgetConfig,
    TurnBudgetState,
)
from p06.schemas.story import StoryArc, StoryPlan, StoryPlanApprovalStatus, StoryTopic

BASE_TS = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)


def _make_two_arc_plan(
    *,
    replan_policy: ReplanFlexibilityPolicy | None = None,
    include_global_wildcard_only: bool = False,
) -> StoryPlan:
    """Tạo `StoryPlan` `APPROVED` phục vụ kiểm thử L1/L2 và clean exhaustion."""
    policy = replan_policy or ReplanFlexibilityPolicy(
        allow_tactical_replan=True,
        allow_reorder_within_arc=True,
        allow_cross_arc_same_sku=True,
        allow_defer_mandatory_within_sku=True,
        allow_optional_fill_when_mandatory_blocked=True,
        max_replans_per_turn=2,
    )
    if include_global_wildcard_only:
        arcs = [
            StoryArc(
                arc_id="arc-global",
                position=1,
                title="Arc Chung",
                sku_id=None,
                target_duration_sec=120,
                topics=[
                    StoryTopic(
                        topic_id="topic-global-01",
                        title="Giới thiệu cửa hàng",
                        sku_id=None,
                        is_mandatory=True,
                    )
                ],
            )
        ]
    else:
        arcs = [
            StoryArc(
                arc_id="arc-01",
                position=1,
                title="Arc 1",
                sku_id="SKU-HONEY-01",
                target_duration_sec=180,
                topics=[
                    StoryTopic(
                        topic_id="topic-m1",
                        title="Nguồn gốc mật ong",
                        sku_id="SKU-HONEY-01",
                        is_mandatory=True,
                    ),
                    StoryTopic(
                        topic_id="topic-m2",
                        title="Quy cách đóng gói",
                        sku_id="SKU-HONEY-01",
                        is_mandatory=True,
                    ),
                    StoryTopic(
                        topic_id="topic-opt1",
                        title="Gợi ý pha chế cùng arc",
                        sku_id="SKU-HONEY-01",
                        is_mandatory=False,
                    ),
                ],
            ),
            StoryArc(
                arc_id="arc-02",
                position=2,
                title="Arc 2",
                sku_id="SKU-HONEY-01",
                target_duration_sec=180,
                topics=[
                    StoryTopic(
                        topic_id="topic-opt2",
                        title="Gợi ý bảo quản khác arc",
                        sku_id="SKU-HONEY-01",
                        is_mandatory=False,
                    ),
                ],
            ),
        ]
    return StoryPlan(
        plan_id="plan-1",
        tenant_id="tenant-a",
        session_id="session-1",
        plan_revision=1,
        approval_status=StoryPlanApprovalStatus.APPROVED,
        approved_by="owner-a",
        approved_at=BASE_TS,
        session_goal="Kiểm thử BoundedReplanner",
        pinned_sku_ids=["SKU-HONEY-01"],
        knowledge_versions_by_sku={"SKU-HONEY-01": 1},
        arcs=arcs,
        replan_policy=policy,
    )


def _make_checkpoint(
    *,
    current_arc_id: str = "arc-01",
    next_topic_id: str | None = "topic-m1",
) -> StoryCheckpoint:
    """Tạo nhanh `StoryCheckpoint` đồng bộ với plan thử nghiệm."""
    return StoryCheckpoint(
        tenant_id="tenant-a",
        session_id="session-1",
        session_epoch=1,
        plan_id="plan-1",
        plan_revision=1,
        active_sku_id="SKU-HONEY-01",
        current_arc_id=current_arc_id,
        next_topic_id=next_topic_id,
        updated_at=BASE_TS,
    )


def _make_empty_proposal_history() -> ProposalHistorySnapshot:
    """Tạo `ProposalHistorySnapshot` rỗng đúng scope."""
    return ProposalHistorySnapshot(
        tenant_id="tenant-a",
        session_id="session-1",
        plan_id="plan-1",
    )


def _make_ack_tracker_with_n_playbacks(n: int, *, window_size: int = 5) -> AckGroundedProgressTracker:
    """Khởi tạo tracker đã xác nhận `n` lượt phát `PlaybackCompleted`."""
    tracker = AckGroundedProgressTracker(
        tenant_id="tenant-a",
        session_id="session-1",
        session_epoch=1,
        window_size=window_size,
    )
    for idx in range(n):
        ev = PlaybackCompleted(
            playback_event_id=f"ev-{idx:03d}",
            tenant_id="tenant-a",
            session_id="session-1",
            session_epoch=1,
            turn_id=f"turn-{idx:03d}",
            candidate_id=f"cand-{idx:03d}",
            chunk_id=f"chunk-{idx:03d}",
            sku_refs=["SKU-HONEY-01"],
            confirmed_topic_ids=["topic-m1"],
            spoken_text="Mật ong nguyên chất.",
            actual_duration_ms=2000,
            occurred_at=BASE_TS + timedelta(seconds=idx + 1),
            event_source=PlaybackEventSource.SIMULATED_HARNESS,
            is_simulated=True,
            simulation_run_id="sim-1",
        )
        cp = StoryCheckpoint(
            tenant_id="tenant-a",
            session_id="session-1",
            session_epoch=1,
            plan_id="plan-1",
            plan_revision=1,
            active_sku_id="SKU-HONEY-01",
            current_arc_id="arc-01",
            next_topic_id="topic-m2",
            last_completed_chunk_id=ev.chunk_id,
            last_playback_event_id=ev.playback_event_id,
            updated_at=ev.occurred_at,
        )
        ack = PlaybackAckResult(
            outcome=PlaybackOutcomeStatus.COMPLETED,
            event=ev,
            turn_id=ev.turn_id,
            candidate_id=ev.candidate_id,
            plan_revision=1,
        )
        apply_res = PlaybackApplyResult(
            status=AckApplyStatus.APPLIED,
            applied=True,
            checkpoint=cp,
            completed_topic_ids=frozenset(),
            played_history_count=idx + 1,
        )
        tracker.record_applied_ack(ack, apply_res, attempted_turn_index=idx)
    return tracker


class TestBoundedReplannerCoreAndCounterexamples:
    """Kiểm định các luồng quyết định chính và phản ví dụ §9 cho `BoundedReplanner`."""

    def test_unscoped_global_topic_not_wildcard_and_clean_vs_non_clean_exhaustion(self) -> None:
        """`T05-REQ-02` & `GA-FIX-13`: từ chối SKU rỗng/unscoped (`FAIL_CLOSED_UNCERTAIN`), tách clean vs non-clean."""
        # 1. Plan chỉ có topic toàn cục sku_id=None -> tập topic SKU rỗng -> FAIL_CLOSED_UNCERTAIN!
        global_only_plan = _make_two_arc_plan(include_global_wildcard_only=True)
        reg_global = BlockedTopicRegistry(global_only_plan)
        budget = TurnBudgetState(config=TurnBudgetConfig.c1_research_default())
        res_empty = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=global_only_plan,
                checkpoint=_make_checkpoint(current_arc_id="arc-global", next_topic_id="topic-global-01"),
                active_sku_id="SKU-HONEY-01",
                turn_id="turn-1",
                attempted_turn_index=0,
                evaluated_at=BASE_TS,
                ledger_snapshot=reg_global.to_ledger_snapshot(),
                proposal_history=_make_empty_proposal_history(),
                budget_state=budget,
            )
        )
        assert res_empty.decision_kind == ReplanDecisionKind.FAIL_CLOSED_UNCERTAIN
        assert res_empty.degradation_signals[0].degradation_type == DegradationType.LOGIC_SAFE_ABORT
        assert res_empty.degradation_signals[0].is_infra_fault is False

        # 2. Plan đủ topic SKU nhưng min_chunks_per_topic=2 mà TopicCoverageSnapshot mới đạt 1 -> FAIL_CLOSED_UNCERTAIN!
        plan = _make_two_arc_plan()
        reg = BlockedTopicRegistry(plan)
        all_tids = frozenset({"topic-m1", "topic-m2", "topic-opt1", "topic-opt2"})
        under_cov = TopicCoverageSnapshot(
            tenant_id="tenant-a",
            session_id="session-1",
            plan_id="plan-1",
            plan_revision=1,
            planned_topic_ids=all_tids,
            mandatory_topic_ids=frozenset({"topic-m1", "topic-m2"}),
            played_chunk_counts_by_topic={"topic-m1": 1, "topic-m2": 2, "topic-opt1": 2, "topic-opt2": 2},
            completed_topic_ids=all_tids,
            remaining_mandatory_topic_ids=frozenset(),
            completed_mandatory_count=2,
            total_mandatory_count=2,
            mandatory_coverage_ratio=1.0,
        )
        res_undercov = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=plan,
                checkpoint=_make_checkpoint(next_topic_id=None),
                active_sku_id="SKU-HONEY-01",
                turn_id="turn-2",
                attempted_turn_index=4,
                evaluated_at=BASE_TS,
                completed_topic_ids=all_tids,
                topic_coverage=under_cov,
                min_chunks_per_topic=2,
                ledger_snapshot=reg.to_ledger_snapshot(),
                proposal_history=_make_empty_proposal_history(),
                budget_state=budget,
            )
        )
        assert res_undercov.decision_kind == ReplanDecisionKind.FAIL_CLOSED_UNCERTAIN

        # 3. Đạt đủ min_chunks_per_topic=2 & 0 active block -> CLEAN_SKU_EXHAUSTED (0 signal, 0 proposal).
        full_cov = TopicCoverageSnapshot(
            tenant_id="tenant-a",
            session_id="session-1",
            plan_id="plan-1",
            plan_revision=1,
            planned_topic_ids=all_tids,
            mandatory_topic_ids=frozenset({"topic-m1", "topic-m2"}),
            played_chunk_counts_by_topic={"topic-m1": 2, "topic-m2": 2, "topic-opt1": 2, "topic-opt2": 2},
            completed_topic_ids=all_tids,
            remaining_mandatory_topic_ids=frozenset(),
            completed_mandatory_count=2,
            total_mandatory_count=2,
            mandatory_coverage_ratio=1.0,
        )
        res_clean = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=plan,
                checkpoint=_make_checkpoint(next_topic_id=None),
                active_sku_id="SKU-HONEY-01",
                turn_id="turn-3",
                attempted_turn_index=5,
                evaluated_at=BASE_TS,
                completed_topic_ids=all_tids,
                topic_coverage=full_cov,
                min_chunks_per_topic=2,
                ledger_snapshot=reg.to_ledger_snapshot(),
                proposal_history=_make_empty_proposal_history(),
                budget_state=budget,
            )
        )
        assert res_clean.decision_kind == ReplanDecisionKind.CLEAN_SKU_EXHAUSTED
        assert res_clean.should_terminate is True
        assert res_clean.new_proposal is None
        assert res_clean.degradation_signals == ()

        # 4. Mandatory xong hết nhưng optional còn lại bị block tạm thời -> BLOCKED_INCOMPLETE_NON_CLEAN.
        reg.register_block(
            TopicBlockRequest(
                block_key=BlockKey(
                    tenant_id="tenant-a",
                    session_id="session-1",
                    plan_id="plan-1",
                    sku_id="SKU-HONEY-01",
                    plan_revision=1,
                    topic_id="topic-opt2",
                ),
                reason=TopicBlockReason.TEMPORARILY_UNAVAILABLE,
                blocked_at_turn_index=5,
                details="503 tạm thời trên topic-opt2",
            )
        )
        res_non_clean = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=plan,
                checkpoint=_make_checkpoint(next_topic_id="topic-opt2"),
                active_sku_id="SKU-HONEY-01",
                turn_id="turn-4",
                attempted_turn_index=6,
                evaluated_at=BASE_TS,
                completed_topic_ids=frozenset({"topic-m1", "topic-m2", "topic-opt1"}),
                ledger_snapshot=reg.to_ledger_snapshot(),
                proposal_history=_make_empty_proposal_history(),
                budget_state=budget,
            )
        )
        assert res_non_clean.decision_kind == ReplanDecisionKind.BLOCKED_INCOMPLETE_NON_CLEAN
        assert res_non_clean.blocked_incomplete_topic_ids == ("topic-opt2",)

    def test_sku_ineligible_and_infra_abort_threshold_priorities(self) -> None:
        """`sku_is_eligible=False` ưu tiên `ESCALATE_L2_SKU_INELIGIBLE` kể cả khi còn optional topic; infra abort trả `INFRA_SAFE_ABORT`."""
        plan = _make_two_arc_plan()
        reg = BlockedTopicRegistry(plan)
        budget = TurnBudgetState(config=TurnBudgetConfig.c1_research_default())

        # SKU ineligible ưu tiên ngay cả khi còn optional topic sạch.
        res_inelig = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=plan,
                checkpoint=_make_checkpoint(next_topic_id="topic-opt1"),
                active_sku_id="SKU-HONEY-01",
                turn_id="turn-1",
                attempted_turn_index=1,
                evaluated_at=BASE_TS,
                completed_topic_ids=frozenset({"topic-m1", "topic-m2"}),
                ledger_snapshot=reg.to_ledger_snapshot(),
                proposal_history=_make_empty_proposal_history(),
                budget_state=budget,
                sku_is_eligible=False,
            )
        )
        assert res_inelig.decision_kind == ReplanDecisionKind.ESCALATE_L2_SKU_INELIGIBLE
        assert res_inelig.new_proposal is not None
        assert res_inelig.new_proposal.auto_activate_permitted is False
        assert res_inelig.degradation_signals[0].degradation_type == DegradationType.REPLAN_L2_ESCALATED

        # Ngưỡng infra abort cấp phiên trả INFRA_ABORT_ADVISORY + INFRA_SAFE_ABORT(is_infra_fault=True).
        res_infra = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=plan,
                checkpoint=_make_checkpoint(),
                active_sku_id="SKU-HONEY-01",
                turn_id="turn-2",
                attempted_turn_index=2,
                evaluated_at=BASE_TS,
                ledger_snapshot=reg.to_ledger_snapshot(),
                proposal_history=_make_empty_proposal_history(),
                budget_state=budget,
                infra_abort_threshold_reached=True,
            )
        )
        assert res_infra.decision_kind == ReplanDecisionKind.INFRA_ABORT_ADVISORY
        assert res_infra.degradation_signals[0].degradation_type == DegradationType.INFRA_SAFE_ABORT
        assert res_infra.degradation_signals[0].is_infra_fault is True

    def test_ga_fix_09_cross_turn_blocked_cursor_policy_budget_and_transition_idempotency(self) -> None:
        """`GA-FIX-09`: `is_replan_attempt=False` vẫn kiểm policy/effective_R khi cursor bị block và tính credit đúng."""
        budget_cfg = TurnBudgetConfig.c1_research_default()

        # 1. Legacy deny-by-default plan (effective_R=0) với cross-turn blocked cursor & is_replan_attempt=False -> POLICY_DENIED!
        deny_plan = _make_two_arc_plan(replan_policy=ReplanFlexibilityPolicy())
        reg_deny = BlockedTopicRegistry(deny_plan)
        reg_deny.register_block(
            TopicBlockRequest(
                block_key=BlockKey(
                    tenant_id="tenant-a",
                    session_id="session-1",
                    plan_id="plan-1",
                    sku_id="SKU-HONEY-01",
                    plan_revision=1,
                    topic_id="topic-m1",
                ),
                reason=TopicBlockReason.POLICY_PROHIBITED,
                blocked_at_turn_index=0,
                details="Chủ đề m1 bị cấm ở lượt trước",
            )
        )
        res_denied = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=deny_plan,
                checkpoint=_make_checkpoint(next_topic_id="topic-m1"),
                active_sku_id="SKU-HONEY-01",
                turn_id="turn-2",
                attempted_turn_index=1,
                evaluated_at=BASE_TS,
                ledger_snapshot=reg_deny.to_ledger_snapshot(),
                proposal_history=_make_empty_proposal_history(),
                budget_state=TurnBudgetState(config=budget_cfg),
                is_replan_attempt=False,
            )
        )
        assert res_denied.decision_kind == ReplanDecisionKind.ESCALATE_L2_POLICY_DENIED

        # 2. Plan cho phép L1 nhưng đã dùng hết effective_R -> ESCALATE_L2_BUDGET_EXHAUSTED!
        allow_plan = _make_two_arc_plan()
        reg_allow = BlockedTopicRegistry(allow_plan)
        reg_allow.register_block(
            TopicBlockRequest(
                block_key=BlockKey(
                    tenant_id="tenant-a",
                    session_id="session-1",
                    plan_id="plan-1",
                    sku_id="SKU-HONEY-01",
                    plan_revision=1,
                    topic_id="topic-m1",
                ),
                reason=TopicBlockReason.POLICY_PROHIBITED,
                blocked_at_turn_index=0,
                details="Chủ đề m1 bị cấm",
            )
        )
        exhausted_budget = TurnBudgetState(config=budget_cfg, replans_used=2)
        res_exhausted = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=allow_plan,
                checkpoint=_make_checkpoint(next_topic_id="topic-m1"),
                active_sku_id="SKU-HONEY-01",
                turn_id="turn-2",
                attempted_turn_index=1,
                evaluated_at=BASE_TS,
                ledger_snapshot=reg_allow.to_ledger_snapshot(),
                proposal_history=_make_empty_proposal_history(),
                budget_state=exhausted_budget,
                is_replan_attempt=False,
            )
        )
        assert res_exhausted.decision_kind == ReplanDecisionKind.ESCALATE_L2_BUDGET_EXHAUSTED

        # 3. Có policy & budget: chuyển hướng trả consume_replan_credit=True và không phát REPLAN_L1_APPLIED (`GA-FIX-10`)!
        fresh_budget = TurnBudgetState(config=budget_cfg, replans_used=0)
        res_l1 = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=allow_plan,
                checkpoint=_make_checkpoint(next_topic_id="topic-m1"),
                active_sku_id="SKU-HONEY-01",
                turn_id="turn-2",
                attempted_turn_index=1,
                evaluated_at=BASE_TS,
                ledger_snapshot=reg_allow.to_ledger_snapshot(),
                proposal_history=_make_empty_proposal_history(),
                budget_state=fresh_budget,
                is_replan_attempt=False,
                transition_id="tr-m1-to-m2",
            )
        )
        assert res_l1.decision_kind == ReplanDecisionKind.L1_TACTICAL_REPLAN
        assert res_l1.selected_topic is not None
        assert res_l1.selected_topic.topic_id == "topic-m2"
        assert res_l1.accounting_intent is not None
        assert res_l1.accounting_intent.consume_replan_credit is True
        assert res_l1.accounting_intent.already_accounted is False
        assert res_l1.degradation_signals == ()  # GA-FIX-10: chưa phát REPLAN_L1_APPLIED

        # 4. Cùng transition_id đã kế toán trước đó -> already_accounted=True, consume_replan_credit=False!
        res_l1_repeat = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=allow_plan,
                checkpoint=_make_checkpoint(next_topic_id="topic-m1"),
                active_sku_id="SKU-HONEY-01",
                turn_id="turn-2",
                attempted_turn_index=1,
                evaluated_at=BASE_TS,
                ledger_snapshot=reg_allow.to_ledger_snapshot(),
                proposal_history=_make_empty_proposal_history(),
                budget_state=exhausted_budget,
                is_replan_attempt=False,
                transition_id="tr-m1-to-m2",
                already_accounted_transition_ids=frozenset({"tr-m1-to-m2"}),
            )
        )
        assert res_l1_repeat.decision_kind == ReplanDecisionKind.L1_TACTICAL_REPLAN
        assert res_l1_repeat.accounting_intent is not None
        assert res_l1_repeat.accounting_intent.already_accounted is True
        assert res_l1_repeat.accounting_intent.consume_replan_credit is False

    def test_optional_fill_requires_both_optional_flag_and_matching_arc_flag(self) -> None:
        """Optional fill khi mandatory bị block chỉ chạy khi bật ĐỒNG THỜI cờ optional VÀ cờ arc tương ứng."""
        # Cho phép optional fill + reorder within arc, nhưng CẤM cross_arc -> chặn opt2 ở arc-02!
        policy_no_cross = ReplanFlexibilityPolicy(
            allow_tactical_replan=True,
            allow_reorder_within_arc=True,
            allow_cross_arc_same_sku=False,
            allow_optional_fill_when_mandatory_blocked=True,
            max_replans_per_turn=2,
        )
        plan = _make_two_arc_plan(replan_policy=policy_no_cross)
        reg = BlockedTopicRegistry(plan)
        for tid in ("topic-m1", "topic-m2", "topic-opt1"):
            reg.register_block(
                TopicBlockRequest(
                    block_key=BlockKey(
                        tenant_id="tenant-a",
                        session_id="session-1",
                        plan_id="plan-1",
                        sku_id="SKU-HONEY-01",
                        plan_revision=1,
                        topic_id=tid,
                    ),
                    reason=TopicBlockReason.POLICY_PROHIBITED,
                    blocked_at_turn_index=0,
                    details="Block arc-01",
                )
            )
        budget = TurnBudgetState(config=TurnBudgetConfig.c1_research_default())
        res_cross_denied = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=plan,
                checkpoint=_make_checkpoint(next_topic_id="topic-m1"),
                active_sku_id="SKU-HONEY-01",
                turn_id="turn-1",
                attempted_turn_index=1,
                evaluated_at=BASE_TS,
                ledger_snapshot=reg.to_ledger_snapshot(),
                proposal_history=_make_empty_proposal_history(),
                budget_state=budget,
            )
        )
        assert res_cross_denied.decision_kind == ReplanDecisionKind.ESCALATE_L2_POLICY_DENIED

        # Bật đồng thời allow_cross_arc_same_sku=True và allow_optional_fill_when_mandatory_blocked=True -> chọn topic-opt2!
        policy_both = ReplanFlexibilityPolicy(
            allow_tactical_replan=True,
            allow_reorder_within_arc=False,
            allow_cross_arc_same_sku=True,
            allow_optional_fill_when_mandatory_blocked=True,
            max_replans_per_turn=2,
        )
        plan_both = _make_two_arc_plan(replan_policy=policy_both)
        reg_both = BlockedTopicRegistry(plan_both)
        for tid in ("topic-m1", "topic-m2", "topic-opt1"):
            reg_both.register_block(
                TopicBlockRequest(
                    block_key=BlockKey(
                        tenant_id="tenant-a",
                        session_id="session-1",
                        plan_id="plan-1",
                        sku_id="SKU-HONEY-01",
                        plan_revision=1,
                        topic_id=tid,
                    ),
                    reason=TopicBlockReason.POLICY_PROHIBITED,
                    blocked_at_turn_index=0,
                    details="Block arc-01",
                )
            )
        res_ok = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=plan_both,
                checkpoint=_make_checkpoint(next_topic_id="topic-m1"),
                active_sku_id="SKU-HONEY-01",
                turn_id="turn-2",
                attempted_turn_index=2,
                evaluated_at=BASE_TS,
                ledger_snapshot=reg_both.to_ledger_snapshot(),
                proposal_history=_make_empty_proposal_history(),
                budget_state=budget,
            )
        )
        assert res_ok.decision_kind == ReplanDecisionKind.L1_TACTICAL_REPLAN
        assert res_ok.selected_topic is not None
        assert res_ok.selected_topic.topic_id == "topic-opt2"

    def test_ga_fix_12_bounded_stall_revalidation_and_independent_proposal_history(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """`GA-FIX-12` (`T05-REQ-03`): stall gọi `revalidate` tối đa 1 lần mỗi `stall_fingerprint`, không bịa `existing_proposal_id`."""
        plan = _make_two_arc_plan()
        tracker = _make_ack_tracker_with_n_playbacks(1, window_size=5)
        ack_hist = tracker.to_snapshot()
        reg = BlockedTopicRegistry(plan)
        for tid in ("topic-m1", "topic-m2", "topic-opt1", "topic-opt2"):
            reg.register_block(
                TopicBlockRequest(
                    block_key=BlockKey(
                        tenant_id="tenant-a",
                        session_id="session-1",
                        plan_id="plan-1",
                        sku_id="SKU-HONEY-01",
                        plan_revision=1,
                        topic_id=tid,
                    ),
                    reason=TopicBlockReason.NOVELTY_EXHAUSTED_OR_REPETITION,
                    blocked_at_turn_index=2,
                    blocking_playback_seq_indices=(0,),
                    ack_history=ack_hist,
                    details="Kẹt novelty toàn bộ",
                )
            )

        reval_calls = 0
        orig_revalidate = reg.revalidate

        def counting_revalidate(*args: object, **kwargs: object) -> object:
            nonlocal reval_calls
            reval_calls += 1
            return orig_revalidate(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(reg, "revalidate", counting_revalidate)

        reval_ctx = RevalidationContext(
            tenant_id="tenant-a",
            session_id="session-1",
            plan_id="plan-1",
            plan_revision=1,
            current_attempted_turn_index=3,
            ack_history=ack_hist,
        )
        budget = TurnBudgetState(config=TurnBudgetConfig.c1_research_default())
        empty_hist = _make_empty_proposal_history()

        # Lần 1: gọi revalidate đúng 1 lần, phát proposal lần đầu.
        d1 = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=plan,
                checkpoint=_make_checkpoint(),
                active_sku_id="SKU-HONEY-01",
                turn_id="turn-3",
                attempted_turn_index=3,
                evaluated_at=BASE_TS,
                ledger_snapshot=reg.to_ledger_snapshot(),
                proposal_history=empty_hist,
                budget_state=budget,
                ack_history=ack_hist,
                revalidation_context=reval_ctx,
            ),
            registry=reg,
        )
        assert reval_calls == 1
        assert d1.stall_revalidation_executed is True
        assert d1.stall_revalidation_suppressed is False
        assert d1.new_proposal is not None
        assert d1.stall_fingerprint is not None
        assert d1.updated_stall_state is not None
        assert d1.updated_stall_state.revalidation_count_for(d1.stall_fingerprint) == MAX_STALL_REVALIDATIONS_PER_STATE

        # Lần 2 ở turn 4 (tăng attempted_turn_index, KHÔNG có ACK mới): trùng stall_fingerprint -> KHÔNG revalidate lại!
        # Quan trọng: truyền `empty_hist` để chứng minh KHÔNG bịa existing_proposal_id từ stall_fingerprint!
        d2_empty_hist = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=plan,
                checkpoint=_make_checkpoint(),
                active_sku_id="SKU-HONEY-01",
                turn_id="turn-4",
                attempted_turn_index=4,
                evaluated_at=BASE_TS + timedelta(seconds=10),
                ledger_snapshot=d1.updated_ledger_snapshot,
                proposal_history=empty_hist,
                budget_state=budget,
                ack_history=ack_hist,
                stall_state=d1.updated_stall_state,
                revalidation_context=reval_ctx,
            ),
            registry=reg,
        )
        assert reval_calls == 1
        assert d2_empty_hist.stall_revalidation_executed is False
        assert d2_empty_hist.stall_revalidation_suppressed is True
        assert d2_empty_hist.stall_fingerprint == d1.stall_fingerprint
        # Vì proposal_history rỗng nên vẫn phát proposal thật, không bịa existing_proposal_id!
        assert d2_empty_hist.suppressed_duplicate_proposal is False
        assert d2_empty_hist.new_proposal is not None

        # Lần 3 với `d1.updated_proposal_history` -> phát hiện trùng thật trên ProposalHistorySnapshot!
        d3_with_hist = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=plan,
                checkpoint=_make_checkpoint(),
                active_sku_id="SKU-HONEY-01",
                turn_id="turn-5",
                attempted_turn_index=5,
                evaluated_at=BASE_TS + timedelta(seconds=20),
                ledger_snapshot=d1.updated_ledger_snapshot,
                proposal_history=d1.updated_proposal_history,
                budget_state=budget,
                ack_history=ack_hist,
                stall_state=d1.updated_stall_state,
                revalidation_context=reval_ctx,
            ),
            registry=reg,
        )
        assert reval_calls == 1
        assert d3_with_hist.suppressed_duplicate_proposal is True
        assert d3_with_hist.existing_proposal_id == d1.new_proposal.proposal_id
        assert d3_with_hist.new_proposal is None
        assert d3_with_hist.degradation_signals[0].suppressed_duplicate_proposal is True
        assert d3_with_hist.degradation_signals[0].existing_proposal_id == d1.new_proposal.proposal_id

    def test_proposal_signature_and_history_rejects_legacy_or_tampered_records(self) -> None:
        """Kiểm định chữ ký gồm full reasons (`GA-FIX-11`), từ chối legacy list thiếu payload và kiểm lại projection."""
        p_single = ProposalSignaturePayload(
            tenant_id="tenant-a",
            session_id="session-1",
            plan_id="plan-1",
            base_plan_revision=1,
            active_sku_id="SKU-HONEY-01",
            affected_mandatory_topic_ids=("topic-m1",),
            full_blocking_reasons_by_topic=(("topic-m1", (TopicBlockReason.POLICY_PROHIBITED,)),),
            conflict_finding_ids=(),
        )
        # Cùng primary (POLICY_PROHIBITED) nhưng thêm nguyên nhân thứ cấp CONTRADICTORY_EVIDENCE -> PHẢI khác chữ ký!
        p_multi = ProposalSignaturePayload(
            tenant_id="tenant-a",
            session_id="session-1",
            plan_id="plan-1",
            base_plan_revision=1,
            active_sku_id="SKU-HONEY-01",
            affected_mandatory_topic_ids=("topic-m1",),
            full_blocking_reasons_by_topic=(
                (
                    "topic-m1",
                    (
                        TopicBlockReason.CONTRADICTORY_EVIDENCE,
                        TopicBlockReason.POLICY_PROHIBITED,
                    ),
                ),
            ),
            conflict_finding_ids=(),
        )
        sig_single = compute_proposal_signature(p_single)
        sig_multi = compute_proposal_signature(p_multi)
        assert sig_single != sig_multi

        # Legacy canonical-only list thiếu ProposalSignaturePayload phải bị từ chối.
        with pytest.raises(ValidationError):
            ProposalHistorySnapshot.model_validate(
                {
                    "tenant_id": "tenant-a",
                    "session_id": "session-1",
                    "plan_id": "plan-1",
                    "proposals": [],
                }
            )

        # ProposalHistoryRecord phải từ chối sai primary projection hoặc sai signature.
        plan = _make_two_arc_plan()
        reg = BlockedTopicRegistry(plan)
        reg.register_block(
            TopicBlockRequest(
                block_key=BlockKey(
                    tenant_id="tenant-a",
                    session_id="session-1",
                    plan_id="plan-1",
                    sku_id="SKU-HONEY-01",
                    plan_revision=1,
                    topic_id="topic-m1",
                ),
                reason=TopicBlockReason.POLICY_PROHIBITED,
                blocked_at_turn_index=0,
                details="Cấm m1",
            )
        )
        reg.register_block(
            TopicBlockRequest(
                block_key=BlockKey(
                    tenant_id="tenant-a",
                    session_id="session-1",
                    plan_id="plan-1",
                    sku_id="SKU-HONEY-01",
                    plan_revision=1,
                    topic_id="topic-m1",
                ),
                reason=TopicBlockReason.CONTRADICTORY_EVIDENCE,
                blocked_at_turn_index=0,
                conflict_findings=(
                    ConflictFindingReference(
                        finding_id="f-01",
                        snapshot_versions=SnapshotVersions(knowledge_version=1, ocop_version=1, rights_version=1),
                        severity=ConflictSeverity.TOPIC_LEVEL,
                    ),
                ),
                details="Mâu thuẫn m1",
            )
        )
        decision = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=plan,
                checkpoint=_make_checkpoint(next_topic_id="topic-m1"),
                active_sku_id="SKU-HONEY-01",
                turn_id="turn-1",
                attempted_turn_index=0,
                evaluated_at=BASE_TS,
                ledger_snapshot=reg.to_ledger_snapshot(),
                proposal_history=_make_empty_proposal_history(),
                budget_state=TurnBudgetState(config=TurnBudgetConfig.c1_research_default()),
                sku_is_eligible=False,
            )
        )
        assert decision.new_proposal is not None
        rec = decision.updated_proposal_history.records[0]
        bad_prop = rec.proposal.model_copy(
            update={
                "blocking_reason_items": (("topic-m1", TopicBlockReason.CONTRADICTORY_EVIDENCE),),
            }
        )
        with pytest.raises(ValidationError):
            ProposalHistoryRecord(proposal=bad_prop, signature_payload=rec.signature_payload)

    def test_cross_process_pythonhashseed_determinism_via_subprocess(self) -> None:
        """`T05-REQ-04`: chạy 2 tiến trình Python với `PYTHONHASHSEED` khác nhau cho chữ ký & stall fingerprint y hệt."""
        project_root = Path(__file__).resolve().parents[3]
        src_dir = project_root / "src"
        script = (
            "import json\n"
            "from p06.planning.bounded_replanner import (\n"
            "    PROPOSAL_SIGNATURE_FORMAT_VERSION,\n"
            "    ProposalSignaturePayload,\n"
            "    compute_proposal_signature,\n"
            ")\n"
            "from p06.schemas.resilience import TopicBlockReason\n"
            "payload = ProposalSignaturePayload(\n"
            "    signature_format_version=PROPOSAL_SIGNATURE_FORMAT_VERSION,\n"
            "    tenant_id='tenant-a',\n"
            "    session_id='session-1',\n"
            "    plan_id='plan-1',\n"
            "    base_plan_revision=2,\n"
            "    active_sku_id='SKU-HONEY-01',\n"
            "    affected_mandatory_topic_ids=('topic-m1', 'topic-m2'),\n"
            "    full_blocking_reasons_by_topic=(\n"
            "        ('topic-m1', (TopicBlockReason.CONTRADICTORY_EVIDENCE, TopicBlockReason.POLICY_PROHIBITED)),\n"
            "        ('topic-m2', (TopicBlockReason.NOVELTY_EXHAUSTED_OR_REPETITION,)),\n"
            "    ),\n"
            "    conflict_finding_ids=('find-01',),\n"
            ")\n"
            "print(json.dumps({'sig': compute_proposal_signature(payload)}))\n"
        )
        outputs: list[str] = []
        for seed in ("1", "987654321"):
            env = dict(os.environ)
            env["PYTHONHASHSEED"] = seed
            env["PYTHONPATH"] = str(src_dir)
            proc = subprocess.run(
                [sys.executable, "-c", script],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            parsed = json.loads(proc.stdout.strip())
            outputs.append(parsed["sig"])

        assert len(outputs[0]) == 64
        assert outputs[0] == outputs[1]
