"""Kiểm thử đơn vị cho `ReplanFlexibilityPolicy` deny-by-default và tương thích `StoryPlan` (`E04-T02`).

1. File này giải quyết vấn đề gì?
   Xác minh chính sách điều phối `ReplanFlexibilityPolicy` tuân thủ nguyên tắc mặc định từ chối
   (deny-by-default), từ chối các tổ hợp cờ mâu thuẫn, và không tự cấp quyền cho `StoryPlan` E01.
2. Trách nhiệm chính của module là gì?
   Kiểm thử cross-field `@model_validator`, tính `effective_max_replans`, cập nhật tái kiểm định
   (`validated_update`), từ chối trường thừa/bool giả dạng int và round-trip `StoryPlan`.
3. Module này liên kết với các thành phần nào?
   Kiểm thử `p06.schemas.resilience.ReplanFlexibilityPolicy` và `p06.schemas.story.StoryPlan`.
4. Input và output chính là gì?
   Input là payload `ReplanFlexibilityPolicy` và JSON `StoryPlan` cũ không có trường `replan_policy`;
   Output là khẳng định từ chối cấu hình sai và mặc định `effective_R == 0` cho kế hoạch lịch sử.
5. Có những constraints hoặc invariants quan trọng nào?
   Không thực thi runtime selection/replan (thuộc T05/T06); chạy offline 100%.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from p06.schemas import (
    ReplanFlexibilityPolicy,
    StoryArc,
    StoryPlan,
    StoryPlanApprovalStatus,
    StoryTopic,
)


def _legacy_e01_story_plan_dict() -> dict[str, object]:
    """Tạo payload từ điển mô phỏng `StoryPlan` chuẩn E01 chưa hề có trường `replan_policy`."""
    return {
        "contract_version": "p06-mock-v0.1",
        "plan_id": "plan-e01-legacy-01",
        "tenant_id": "tenant-e01",
        "session_id": "session-e01",
        "plan_revision": 1,
        "approval_status": "APPROVED",
        "approved_by": "owner-e01",
        "approved_at": "2026-11-26T10:00:00Z",
        "session_goal": "Giới thiệu mật ong rừng chuẩn E01",
        "pinned_sku_ids": ["SKU-HONEY-01"],
        "mandatory_messages": ["Không nói công dụng thuốc"],
        "prohibited_topics": ["Chữa bệnh"],
        "knowledge_versions_by_sku": {"SKU-HONEY-01": 1},
        "arcs": [
            {
                "arc_id": "arc-01",
                "position": 1,
                "title": "Mật ong",
                "sku_id": "SKU-HONEY-01",
                "target_duration_sec": 300,
                "topics": [
                    {
                        "topic_id": "topic-01",
                        "title": "Nguồn gốc",
                        "sku_id": "SKU-HONEY-01",
                        "is_mandatory": True,
                        "fact_refs": ["ev-01"],
                        "allowed_claim_ids": ["clm-01"],
                        "talking_points": ["Thu hoạch mùa hoa cà phê"],
                    }
                ],
            }
        ],
        "is_synthetic": True,
    }


class TestReplanFlexibilityPolicy:
    """Kiểm định mô hình deny-by-default và validator liên trường của `ReplanFlexibilityPolicy`."""

    def test_deny_by_default_values(self) -> None:
        """Mọi cờ mặc định phải là `False` và `max_replans_per_turn == 0`."""
        policy = ReplanFlexibilityPolicy()
        assert policy.allow_tactical_replan is False
        assert policy.allow_reorder_within_arc is False
        assert policy.allow_cross_arc_same_sku is False
        assert policy.allow_defer_mandatory_within_sku is False
        assert policy.allow_optional_fill_when_mandatory_blocked is False
        assert policy.max_replans_per_turn == 0
        assert policy.effective_max_replans(2) == 0

    @pytest.mark.parametrize(
        "bad_kwargs",
        [
            {"allow_tactical_replan": False, "allow_reorder_within_arc": True},
            {"allow_tactical_replan": False, "allow_cross_arc_same_sku": True},
            {"allow_tactical_replan": False, "allow_defer_mandatory_within_sku": True},
            {"allow_tactical_replan": False, "allow_optional_fill_when_mandatory_blocked": True},
            {"allow_tactical_replan": False, "max_replans_per_turn": 1},
            {"allow_tactical_replan": True, "allow_reorder_within_arc": True, "max_replans_per_turn": 0},
            {"allow_tactical_replan": True, "allow_cross_arc_same_sku": True, "max_replans_per_turn": 0},
            {"allow_tactical_replan": True, "max_replans_per_turn": 2},
            {
                "allow_tactical_replan": True,
                "allow_defer_mandatory_within_sku": True,
                "max_replans_per_turn": 2,
            },
            {
                "allow_tactical_replan": True,
                "allow_optional_fill_when_mandatory_blocked": True,
                "max_replans_per_turn": 1,
            },
        ],
    )
    def test_contradictory_permission_combinations_rejected(self, bad_kwargs: dict[str, object]) -> None:
        """Từ chối mọi tổ hợp mâu thuẫn giữa `allow_tactical_replan`, sub-flags và `max_replans_per_turn`."""
        with pytest.raises(ValidationError):
            ReplanFlexibilityPolicy(**bad_kwargs)  # type: ignore[arg-type]

    def test_valid_enabled_policy_and_effective_r_calculation(self) -> None:
        """Kiểm tra chính sách hợp lệ khi bật và giới hạn `effective_R = min(system_R, policy_max)`."""
        policy = ReplanFlexibilityPolicy(
            allow_tactical_replan=True,
            allow_reorder_within_arc=True,
            allow_cross_arc_same_sku=False,
            max_replans_per_turn=1,
        )
        assert policy.effective_max_replans(2) == 1
        assert policy.effective_max_replans(0) == 0

        with pytest.raises(ValueError):
            policy.effective_max_replans(True)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            policy.effective_max_replans(-1)

        with pytest.raises(ValidationError):
            ReplanFlexibilityPolicy(
                allow_tactical_replan=True,
                allow_reorder_within_arc=True,
                max_replans_per_turn=True,  # type: ignore[arg-type]
            )
        with pytest.raises(ValidationError):
            ReplanFlexibilityPolicy(extra_perm=True)  # type: ignore[call-arg]

    def test_validated_update_and_immutability(self) -> None:
        """Kiểm tra tính bất biến và `validated_update` ép chạy lại validator."""
        policy = ReplanFlexibilityPolicy()
        with pytest.raises(ValidationError):
            policy.allow_tactical_replan = True  # type: ignore[misc]
        with pytest.raises(ValidationError):
            policy.validated_update(allow_tactical_replan=True)

        enabled = policy.validated_update(
            allow_tactical_replan=True,
            allow_cross_arc_same_sku=True,
            max_replans_per_turn=2,
        )
        assert enabled.effective_max_replans(5) == 2

    def test_legacy_e01_story_plan_defaults_to_deny_by_default_and_preserves_approval(self) -> None:
        """`StoryPlan` cũ không có `replan_policy` phải nạp thành công với quyền từ chối mặc định."""
        legacy_plan = StoryPlan.model_validate(_legacy_e01_story_plan_dict())
        assert legacy_plan.replan_policy == ReplanFlexibilityPolicy()
        assert legacy_plan.replan_policy.allow_tactical_replan is False
        assert legacy_plan.replan_policy.effective_max_replans(2) == 0
        assert legacy_plan.approval_status == StoryPlanApprovalStatus.APPROVED
        assert legacy_plan.plan_revision == 1

        restored = StoryPlan.model_validate_json(legacy_plan.model_dump_json())
        assert restored == legacy_plan

    def test_story_plan_with_approval_preserves_explicit_replan_policy(self) -> None:
        """`with_approval` bảo toàn chính sách replan đã cấu hình trên kế hoạch."""
        policy = ReplanFlexibilityPolicy(
            allow_tactical_replan=True,
            allow_reorder_within_arc=True,
            max_replans_per_turn=2,
        )
        draft = StoryPlan(
            plan_id="plan-e04-01",
            tenant_id="tenant-01",
            session_id="session-01",
            plan_revision=1,
            session_goal="Thử nghiệm E04",
            pinned_sku_ids=["SKU-HONEY-01"],
            arcs=[
                StoryArc(
                    arc_id="arc-01",
                    position=1,
                    title="Arc 1",
                    sku_id="SKU-HONEY-01",
                    target_duration_sec=180,
                    topics=[StoryTopic(topic_id="t1", title="T1", sku_id="SKU-HONEY-01")],
                )
            ],
            replan_policy=policy,
        )
        approved = draft.with_approval("owner-01", datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc))
        assert approved.approval_status == StoryPlanApprovalStatus.APPROVED
        assert approved.replan_policy == policy
