"""Kiểm thử ma trận biên ngân sách cho `TurnBudgetConfig`, `TurnBudgetState`, `PlannerBudgetConfig` (`E04-T02`).

1. File này giải quyết vấn đề gì?
   Xác minh đầy đủ các bất biến liên trường cho cấu hình ngân sách lượt (`B1`, `C1`, `C2`, `C1_ablation`),
   dual deadlines, `TurnBudgetState`, tính nhất quán `effective_R`, `PlannerBudgetConfig` và
   `SessionAbortThresholds`.
2. Trách nhiệm chính của module là gì?
   Kiểm tra ma trận biên: `M_used=0`, `M_used=M` (Valid Last Call), vượt `M/K/T/R`, vượt `effective_R`,
   `replan_draft > replans_used`, `initial > 1`, lệch tổng `logical_calls_used`, trace chuẩn
   `initial -> rewrite 503 -> transient retry` không double-count, và planner dual deadlines.
3. Module này liên kết với các thành phần nào?
   Kiểm thử `p06.schemas.resilience` và đồng bộ `AgentState.turn_budget` với `StoryPlan.replan_policy`.
4. Input và output chính là gì?
   Input là các cấu hình nghiên cứu đã khóa trong `DR-P06-018` và tổ hợp counter hợp lệ/vi phạm;
   Output là xác nhận accept/reject chính xác từ Pydantic v2 validators.
5. Có những constraints hoặc invariants quan trọng nào?
   Không áp đặt `1 + K + T + R <= M` lên `TurnBudgetConfig`; không triển khai runtime `TurnBudgetManager`.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from p06.schemas import (
    AgentState,
    PlannerBudgetConfig,
    ReplanFlexibilityPolicy,
    SessionAbortThresholds,
    StoryArc,
    StoryCheckpoint,
    StoryPlan,
    StoryPlanApprovalStatus,
    StoryTopic,
    TurnBudgetConfig,
    TurnBudgetState,
)


def _make_state_with_policy(
    policy: ReplanFlexibilityPolicy,
    turn_budget: TurnBudgetState,
) -> AgentState:
    """Tạo `AgentState` hợp lệ gắn kèm `StoryPlan.replan_policy` và `TurnBudgetState`."""
    plan = StoryPlan(
        plan_id="plan-budget-01",
        tenant_id="tenant-01",
        session_id="session-01",
        plan_revision=1,
        approval_status=StoryPlanApprovalStatus.APPROVED,
        approved_by="owner-01",
        approved_at=datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
        session_goal="Kiểm định ngân sách E04",
        pinned_sku_ids=["SKU-HONEY-01"],
        knowledge_versions_by_sku={"SKU-HONEY-01": 1},
        arcs=[
            StoryArc(
                arc_id="arc-01",
                position=1,
                title="Arc 1",
                sku_id="SKU-HONEY-01",
                target_duration_sec=200,
                topics=[StoryTopic(topic_id="t1", title="T1", sku_id="SKU-HONEY-01")],
            )
        ],
        replan_policy=policy,
    )
    checkpoint = StoryCheckpoint(
        tenant_id="tenant-01",
        session_id="session-01",
        session_epoch=1,
        plan_id="plan-budget-01",
        plan_revision=1,
        active_sku_id="SKU-HONEY-01",
        current_arc_id="arc-01",
        next_topic_id="t1",
    )
    return AgentState(
        tenant_id="tenant-01",
        session_id="session-01",
        session_epoch=1,
        active_sku_id="SKU-HONEY-01",
        story_plan=plan,
        story_checkpoint=checkpoint,
        turn_budget=turn_budget,
    )


class TestTurnBudgetConfigPresetsAndInvariants:
    """Kiểm định 4 preset nghiên cứu đã khóa (`B1`, `C1`, `C2`, `C1_ablation`) và deadline validators."""

    def test_locked_research_presets_exact_values(self) -> None:
        """Xác nhận các tham số `(K, T, R, M, compute, wall_clock)` khớp chính xác `DR-P06-018`."""
        b1 = TurnBudgetConfig.b1_offline()
        assert (b1.max_rewrite_retries, b1.max_transient_retries, b1.max_replans, b1.max_logical_calls) == (0, 0, 0, 1)
        assert (b1.compute_deadline_sec, b1.hard_wall_clock_deadline_sec) == (15.0, 25.0)

        c1 = TurnBudgetConfig.c1_research_default()
        assert (c1.max_rewrite_retries, c1.max_transient_retries, c1.max_replans, c1.max_logical_calls) == (1, 1, 2, 4)
        assert (c1.compute_deadline_sec, c1.hard_wall_clock_deadline_sec) == (15.0, 45.0)
        assert (c1.fallback_verification_reserve_sec, c1.min_call_timeout_sec) == (1.5, 1.0)

        c2 = TurnBudgetConfig.c2_research_default()
        assert (c2.max_rewrite_retries, c2.max_transient_retries, c2.max_replans, c2.max_logical_calls) == (2, 1, 2, 5)
        assert (c2.compute_deadline_sec, c2.hard_wall_clock_deadline_sec) == (20.0, 60.0)

        c1_abl = TurnBudgetConfig.c1_ablation_research_default()
        assert (c1_abl.max_rewrite_retries, c1_abl.max_transient_retries, c1_abl.max_replans, c1_abl.max_logical_calls) == (1, 1, 2, 5)
        assert (c1_abl.compute_deadline_sec, c1_abl.hard_wall_clock_deadline_sec) == (20.0, 60.0)

        # Kiểm chứng không áp đặt 1 + K + T + R <= M (vì C1 có 1+1+1+2 = 5 > M=4, C2 có 1+2+1+2 = 6 > M=5).
        assert 1 + c1.max_rewrite_retries + c1.max_transient_retries + c1.max_replans > c1.max_logical_calls
        assert 1 + c2.max_rewrite_retries + c2.max_transient_retries + c2.max_replans > c2.max_logical_calls

    def test_invalid_deadlines_reserves_and_non_finite_rejected(self) -> None:
        """Từ chối compute > wall_clock, reserve + min_timeout >= compute, NaN/inf/bool/âm."""
        with pytest.raises(ValidationError):
            TurnBudgetConfig(
                max_rewrite_retries=1,
                max_transient_retries=1,
                max_replans=2,
                max_logical_calls=4,
                compute_deadline_sec=50.0,
                hard_wall_clock_deadline_sec=45.0,
            )

        with pytest.raises(ValidationError):
            TurnBudgetConfig(
                max_rewrite_retries=0,
                max_transient_retries=0,
                max_replans=0,
                max_logical_calls=1,
                compute_deadline_sec=2.5,
                hard_wall_clock_deadline_sec=10.0,
                fallback_verification_reserve_sec=1.5,
                min_call_timeout_sec=1.0,
            )

        for bad_num in (0, -1.0, math.nan, math.inf, True):
            with pytest.raises(ValidationError):
                TurnBudgetConfig.c1_research_default().validated_update(compute_deadline_sec=bad_num)

        with pytest.raises(ValidationError):
            TurnBudgetConfig.c1_research_default().validated_update(max_rewrite_retries=True)


class TestTurnBudgetStateBoundaryMatrix:
    """Kiểm định đầy đủ ma trận biên ngân sách lượt và trace chuẩn không double-count."""

    def test_zero_budget_and_valid_last_call_boundaries(self) -> None:
        """Hỗ trợ `M_used = 0` và Valid Last Call `M_used == M` mà không tự đánh dấu fail."""
        b1_cfg = TurnBudgetConfig.b1_offline()
        zero_state = TurnBudgetState(config=b1_cfg)
        assert zero_state.logical_calls_used == 0
        assert zero_state.remaining_logical_calls == 1
        assert zero_state.is_logical_call_budget_exhausted is False

        last_call = zero_state.validated_update(initial_draft_calls=1, logical_calls_used=1)
        assert last_call.logical_calls_used == last_call.max_logical_calls == 1
        assert last_call.remaining_logical_calls == 0
        assert last_call.is_logical_call_budget_exhausted is True

        restored = TurnBudgetState.model_validate_json(last_call.model_dump_json())
        assert restored == last_call

    def test_worked_trace_rewrite_503_then_transient_retry_no_double_count(self) -> None:
        """Kiểm chứng chuỗi: initial(1,0,0,1) -> rewrite gặp 503(1,1,0,2) -> retry chính rewrite(1,1,1,3)."""
        c1_cfg = TurnBudgetConfig.c1_research_default()

        step1_initial = TurnBudgetState(
            config=c1_cfg,
            initial_draft_calls=1,
            rewrite_retries_used=0,
            transient_retries_used=0,
            logical_calls_used=1,
        )
        assert (
            step1_initial.initial_draft_calls,
            step1_initial.rewrite_retries_used,
            step1_initial.transient_retries_used,
            step1_initial.logical_calls_used,
        ) == (1, 0, 0, 1)

        # Bước 2: rewrite gặp 503 -> tiêu thụ đúng 1 của K và 1 của M (tổng M_used=2).
        step2_rewrite_503 = step1_initial.validated_update(
            rewrite_retries_used=1,
            logical_calls_used=2,
        )
        assert (
            step2_rewrite_503.initial_draft_calls,
            step2_rewrite_503.rewrite_retries_used,
            step2_rewrite_503.transient_retries_used,
            step2_rewrite_503.logical_calls_used,
        ) == (1, 1, 0, 2)

        # Bước 3: transient retry cho chính rewrite -> tiêu thụ 1 của T và 1 của M, KHÔNG double-count K.
        step3_transient_retry = step2_rewrite_503.validated_update(
            transient_retries_used=1,
            logical_calls_used=3,
        )
        assert (
            step3_transient_retry.initial_draft_calls,
            step3_transient_retry.rewrite_retries_used,
            step3_transient_retry.transient_retries_used,
            step3_transient_retry.logical_calls_used,
        ) == (1, 1, 1, 3)

    @pytest.mark.parametrize(
        "bad_fields",
        [
            {"initial_draft_calls": 2, "logical_calls_used": 2},
            {"initial_draft_calls": 1, "rewrite_retries_used": 2, "logical_calls_used": 3},
            {"initial_draft_calls": 1, "transient_retries_used": 2, "logical_calls_used": 3},
            {"replans_used": 3, "logical_calls_used": 0},
            {"replans_used": 1, "replan_draft_calls": 2, "logical_calls_used": 2},
            {
                "initial_draft_calls": 1,
                "replans_used": 2,
                "replan_draft_calls": 2,
                "rewrite_retries_used": 1,
                "transient_retries_used": 1,
                "logical_calls_used": 5,
            },
            {"initial_draft_calls": 1, "rewrite_retries_used": 1, "logical_calls_used": 1},
            {"initial_draft_calls": 1, "logical_calls_used": 2},
        ],
    )
    def test_budget_overflow_and_counter_mismatch_rejected(self, bad_fields: dict[str, int]) -> None:
        """Từ chối mọi trường hợp vượt `M/K/T/R`, `initial > 1`, `replan_draft > replans` hoặc lệch tổng."""
        c1_cfg = TurnBudgetConfig.c1_research_default()
        with pytest.raises(ValidationError):
            TurnBudgetState(config=c1_cfg, **bad_fields)

    def test_effective_r_consistency_standalone_and_in_agent_state(self) -> None:
        """Kiểm chứng `replans_used` bị chặn theo `effective_R = min(system_R, policy.max_replans_per_turn)`."""
        c1_cfg = TurnBudgetConfig.c1_research_default()  # system_R = 2
        strict_policy = ReplanFlexibilityPolicy(
            allow_tactical_replan=True,
            allow_reorder_within_arc=True,
            max_replans_per_turn=1,
        )
        deny_policy = ReplanFlexibilityPolicy()  # effective_R = 0

        budget_1_replan = TurnBudgetState(
            config=c1_cfg,
            initial_draft_calls=1,
            replans_used=1,
            replan_draft_calls=1,
            logical_calls_used=2,
        )
        assert budget_1_replan.effective_max_replans(strict_policy) == 1
        budget_1_replan.validate_against_policy(strict_policy)
        _make_state_with_policy(strict_policy, budget_1_replan)

        with pytest.raises(ValueError):
            budget_1_replan.validate_against_policy(deny_policy)
        with pytest.raises(ValidationError):
            _make_state_with_policy(deny_policy, budget_1_replan)

        budget_2_replans = TurnBudgetState(
            config=c1_cfg,
            initial_draft_calls=1,
            replans_used=2,
            replan_draft_calls=2,
            logical_calls_used=3,
        )
        with pytest.raises(ValidationError):
            _make_state_with_policy(strict_policy, budget_2_replans)


class TestPlannerBudgetAndSessionAbortThresholds:
    """Kiểm định `PlannerBudgetConfig` (`OD-E04-03`) và `SessionAbortThresholds`."""

    def test_planner_budget_defaults_and_invariants(self) -> None:
        """Kiểm tra mặc định `3 / 1 / 1 / 20.0s / 45.0s` và từ chối cấu hình sai."""
        planner = PlannerBudgetConfig()
        assert planner.max_planner_logical_calls == 3
        assert planner.max_planner_rewrite_retries == 1
        assert planner.max_planner_transient_retries == 1
        assert planner.planner_compute_deadline_sec == 20.0
        assert planner.planner_wall_clock_deadline_sec == 45.0

        with pytest.raises(ValidationError):
            PlannerBudgetConfig(
                max_planner_logical_calls=2,
                max_planner_rewrite_retries=1,
                max_planner_transient_retries=1,
            )
        with pytest.raises(ValidationError):
            PlannerBudgetConfig(
                planner_compute_deadline_sec=50.0,
                planner_wall_clock_deadline_sec=45.0,
            )
        for bad in (0.0, -5.0, math.nan, math.inf, True):
            with pytest.raises(ValidationError):
                PlannerBudgetConfig(planner_wall_clock_deadline_sec=bad)  # type: ignore[arg-type]

    def test_session_abort_thresholds_defaults_and_bounds(self) -> None:
        """Kiểm tra mặc định `3 / 3 / 6` và từ chối tổng abort nhỏ hơn abort liên tiếp."""
        thresholds = SessionAbortThresholds()
        assert (
            thresholds.max_consecutive_logic_aborts,
            thresholds.max_consecutive_infra_aborts,
            thresholds.max_total_session_aborts,
        ) == (3, 3, 6)

        with pytest.raises(ValidationError):
            SessionAbortThresholds(
                max_consecutive_logic_aborts=4,
                max_consecutive_infra_aborts=3,
                max_total_session_aborts=3,
            )
