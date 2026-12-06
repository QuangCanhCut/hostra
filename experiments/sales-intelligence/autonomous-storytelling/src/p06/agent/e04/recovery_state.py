"""Bộ quản lý trạng thái phục hồi xuyên lượt và xuyên restart cho `P06-E04` (`recovery_state.py`).

1. File này giải quyết vấn đề gì?
   Hợp nhất toàn bộ 4 trạng thái cốt lõi của `E04-T05` (`BlockedTopicLedgerSnapshot`,
   `AckGroundedHistorySnapshot`, `ProposalHistorySnapshot`, `StallEvaluationState`) thành một
   hợp đồng bất biến duy nhất (`E04SessionRecoveryState`) có kiểm tra chéo phạm vi 6 chiều và
   toàn vẹn kế hoạch đã duyệt (`replan_policy` + cấu trúc `StoryPlan`) khi lưu/khôi phục phiên.
2. Trách nhiệm chính của module là gì?
   - Cung cấp hàm băm thuần `compute_full_e04_story_plan_sha256(story_plan)` bao trùm cả
     `replan_policy` để phát hiện sửa đổi trái phép sau khi phê duyệt.
   - Định nghĩa `E04SessionRecoveryState` với validator liên trường kiểm tra chặt sự đồng bộ
     `(tenant_id, session_id, plan_id, plan_revision, active_sku_id)` và `CLOSE-T05-01`.
   - Triển khai `E04RecoveryStateManager` quản lý khởi tạo, khôi phục sau restart (`restore`),
     ghi nhận ACK phát sóng từ harness (`apply_authoritative_playback_ack`), tái kiểm định
     mâu thuẫn bằng chứng từ `CoherentRuntimeEvidenceSnapshot`, và di trú `plan_revision`.
3. Module này liên kết với các thành phần nào?
   Sử dụng `BlockedTopicRegistry`, `AckGroundedProgressTracker`, `VerifiedConflictRevalidationEvidence`
   (`p06.planning.blocked_topic_registry`), `ProposalHistorySnapshot`, `StallEvaluationState`
   (`p06.planning.bounded_replanner`), `CoherentRuntimeEvidenceSnapshot`
   (`p06.adapters.trusted_evidence_bridge`), `EvidenceConflictDetector` (`p06.guardrails`),
   và các hợp đồng trong `p06.schemas`.
4. Input và output chính là gì?
   Input: `StoryPlan` `APPROVED`, `PlaybackAckResult`/`PlaybackApplyResult` từ `SimulatedPlaybackHarness`,
   `CoherentRuntimeEvidenceSnapshot`, hoặc `E04SessionRecoveryState` tuần tự hóa;
   Output: `E04SessionRecoveryState`, `BlockedTopicRegistrySnapshot`, `RevalidationOutcome`, `PlanMigrationResult`.
5. Có những constraints hoặc invariants quan trọng nào?
   - Tuyệt đối không tin chữ ký HMAC nội bộ tiến trình cũ sau restart (`restore` luôn tái kiểm định
     toàn bộ cấu trúc kế hoạch, SHA-256 `StoryPlan` và `AckGroundedHistorySnapshot`).
   - Bảo toàn `CLOSE-T05-01`: từ chối snapshot lịch sử ACK bị cắt ngắn nhưng thiếu `completed_event_turn_pairs`.
   - Không bao giờ tự duyệt `StoryPlan`, không cho phép hạ/giữ nguyên `plan_revision` khi migrate,
     và không tự xóa block quản trị khi chưa được giải quyết hợp lệ.
"""

from __future__ import annotations

import copy
from collections.abc import Set as AbstractSet
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, model_validator

from p06.adapters.interfaces import PlaybackAckResult, PlaybackApplyResult
from p06.adapters.trusted_evidence_bridge import (
    CoherentRuntimeEvidenceSnapshot,
    compute_full_e04_story_plan_sha256,
    verify_coherent_snapshot_trust,
)
from p06.guardrails.evidence_conflict_detector import (
    ConflictDetectionScope,
    CurrentEvidenceContext,
    EvidenceConflictDetector,
)
from p06.planning.blocked_topic_registry import (
    AckGroundedHistorySnapshot,
    AckGroundedProgressTracker,
    AckGroundedTurnRecord,
    BlockedTopicLedgerSnapshot,
    BlockedTopicRegistry,
    PlanMigrationResult,
    RegistryMutationResult,
    RevalidationContext,
    RevalidationOutcome,
    TopicBlockRequest,
    VerifiedConflictRevalidationEvidence,
)
from p06.planning.bounded_replanner import (
    ProposalHistoryRecord,
    ProposalHistorySnapshot,
    StallEvaluationState,
)
from p06.schemas.primitives import (
    CONTRACT_VERSION,
    ContractVersion,
    NonBlankStr,
    Sha256HexStr,
    StrictPositiveInt,
)
from p06.schemas.resilience import BlockedTopicRegistrySnapshot, SnapshotVersions
from p06.schemas.state import DEFAULT_PLAYED_HISTORY_WINDOW
from p06.schemas.story import StoryPlan, StoryPlanApprovalStatus, StoryTopic


def _assert_immutable_t05_snapshots(state: E04SessionRecoveryState) -> None:
    """Kiểm tra nhanh chống bypass `model_construct` chứa container khả biến trên 4 snapshot T05."""
    if not isinstance(state.blocked_ledger.entries, tuple) or not isinstance(
        state.blocked_ledger.retired_audit_entries, tuple
    ):
        raise ValueError("blocked_ledger phải chứa entries/retired_audit_entries dạng tuple bất biến.")
    if not isinstance(state.blocked_ledger.canonical_projection.entries, tuple):
        raise ValueError("blocked_ledger.canonical_projection.entries phải là tuple bất biến.")
    if not isinstance(state.proposal_history.records, tuple):
        raise ValueError("proposal_history.records phải là tuple bất biến.")
    if not isinstance(state.stall_state.seen_stall_counts, tuple):
        raise ValueError("stall_state.seen_stall_counts phải là tuple bất biến.")


class E04SessionRecoveryState(BaseModel):
    """Ảnh chụp trạng thái phục hồi bất biến sâu cho phiên livestream `P06-E04` (`D-T06-02`, `GA-T06-08`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    contract_version: ContractVersion = CONTRACT_VERSION
    tenant_id: NonBlankStr
    session_id: NonBlankStr
    session_epoch: StrictPositiveInt
    active_sku_id: NonBlankStr
    plan_id: NonBlankStr
    plan_revision: StrictPositiveInt
    approved_plan_sha256: Sha256HexStr
    blocked_ledger: BlockedTopicLedgerSnapshot
    ack_history: AckGroundedHistorySnapshot
    proposal_history: ProposalHistorySnapshot
    stall_state: StallEvaluationState

    @model_validator(mode="after")
    def validate_cross_snapshot_consistency(self) -> E04SessionRecoveryState:
        """Kiểm định đồng nhất 100% ngữ cảnh và toàn vẹn nội bộ qua toàn bộ 4 snapshot T05."""
        _assert_immutable_t05_snapshots(self)

        # 1. Xác thực `AckGroundedHistorySnapshot` chống cắt ngắn mất lịch sử (`CLOSE-T05-01`).
        self.ack_history.validate_history_integrity()
        if (
            self.ack_history.tenant_id != self.tenant_id
            or self.ack_history.session_id != self.session_id
            or self.ack_history.session_epoch != self.session_epoch
        ):
            raise ValueError(
                "ack_history lệch (tenant_id, session_id, session_epoch) với E04SessionRecoveryState."
            )

        # 2. Xác thực `BlockedTopicLedgerSnapshot` và phép chiếu chuẩn `canonical_projection`.
        self.blocked_ledger.validate_ledger_and_projection_consistency()
        if (
            self.blocked_ledger.tenant_id != self.tenant_id
            or self.blocked_ledger.session_id != self.session_id
            or self.blocked_ledger.plan_id != self.plan_id
        ):
            raise ValueError(
                "blocked_ledger lệch (tenant_id, session_id, plan_id) với E04SessionRecoveryState."
            )
        if self.blocked_ledger.plan_revision != self.plan_revision:
            raise ValueError(
                f"blocked_ledger.plan_revision ({self.blocked_ledger.plan_revision}) bắt buộc phải khớp "
                f"E04SessionRecoveryState.plan_revision ({self.plan_revision})."
            )

        # 3. Xác thực `ProposalHistorySnapshot`.
        self.proposal_history.validate_history_uniqueness_and_scope()
        if (
            self.proposal_history.tenant_id != self.tenant_id
            or self.proposal_history.session_id != self.session_id
            or self.proposal_history.plan_id != self.plan_id
        ):
            raise ValueError(
                "proposal_history lệch (tenant_id, session_id, plan_id) với E04SessionRecoveryState."
            )
        for rec in self.proposal_history.records:
            if rec.proposal.base_plan_revision > self.plan_revision:
                raise ValueError(
                    f"ProposalHistoryRecord '{rec.proposal.proposal_id}' mang base_plan_revision="
                    f"{rec.proposal.base_plan_revision} > plan_revision hiện tại ({self.plan_revision})."
                )

        # 4. Xác thực `StallEvaluationState`.
        self.stall_state.validate_stall_bounds()
        if (
            self.stall_state.tenant_id != self.tenant_id
            or self.stall_state.session_id != self.session_id
            or self.stall_state.plan_id != self.plan_id
            or self.stall_state.plan_revision != self.plan_revision
            or self.stall_state.active_sku_id != self.active_sku_id
        ):
            raise ValueError(
                "stall_state lệch (tenant_id, session_id, plan_id, plan_revision, active_sku_id) "
                "với E04SessionRecoveryState."
            )

        return self


class E04RecoveryStateManager:
    """Bộ điều phối vòng đời trạng thái phục hồi E04 gắn chặt `StoryPlan` `APPROVED` và ACK thật."""

    def __init__(
        self,
        *,
        story_plan: StoryPlan,
        session_epoch: int,
        active_sku_id: str,
        approved_plan_sha256: str,
        registry: BlockedTopicRegistry,
        ack_tracker: AckGroundedProgressTracker,
        proposal_history: ProposalHistorySnapshot,
        stall_state: StallEvaluationState,
    ) -> None:
        self._story_plan: StoryPlan = story_plan
        self._session_epoch: int = session_epoch
        self._active_sku_id: str = active_sku_id
        self._approved_plan_sha256: str = approved_plan_sha256
        self._registry: BlockedTopicRegistry = registry
        self._ack_tracker: AckGroundedProgressTracker = ack_tracker
        self._proposal_history: ProposalHistorySnapshot = proposal_history
        self._stall_state: StallEvaluationState = stall_state

    @classmethod
    def initialize(
        cls,
        story_plan: StoryPlan,
        *,
        session_epoch: int,
        active_sku_id: str,
        window_size: int = DEFAULT_PLAYED_HISTORY_WINDOW,
    ) -> E04RecoveryStateManager:
        """Khởi tạo bộ quản lý trạng thái phục hồi mới từ `StoryPlan` đã `APPROVED`.

        Args:
            story_plan: Kế hoạch kể chuyện đã được merchant phê duyệt (`APPROVED`).
            session_epoch: Thế hệ phiên livestream (>= 1).
            active_sku_id: Mã SKU đang hoạt động (phải nằm trong `story_plan.pinned_sku_ids`).
            window_size: Kích thước cửa sổ `W` theo dõi lịch sử phát sóng gắn ACK.

        Returns:
            E04RecoveryStateManager: Bộ quản lý sẵn sàng tiếp nhận ACK và tái kiểm định.

        Raises:
            TypeError: Nếu `story_plan` không phải `StoryPlan`.
            ValueError: Nếu `story_plan` chưa `APPROVED`, `session_epoch` < 1, hoặc `active_sku_id`
                không hợp lệ / không thuộc `pinned_sku_ids`.
        """
        if not isinstance(story_plan, StoryPlan):
            raise TypeError(
                f"story_plan phải là StoryPlan, nhận được {type(story_plan).__name__}."
            )
        validated_plan = StoryPlan.model_validate(copy.deepcopy(story_plan.model_dump()))
        if validated_plan.approval_status != StoryPlanApprovalStatus.APPROVED:
            raise ValueError(
                f"E04RecoveryStateManager chỉ chấp nhận StoryPlan APPROVED, nhận được "
                f"'{validated_plan.approval_status.value}'."
            )
        if isinstance(session_epoch, bool) or not isinstance(session_epoch, int) or session_epoch < 1:
            raise ValueError(
                f"session_epoch phải là số nguyên >= 1, nhận được {session_epoch!r}."
            )
        if not isinstance(active_sku_id, str) or not active_sku_id.strip():
            raise ValueError("active_sku_id không được rỗng.")
        clean_sku = active_sku_id.strip()
        if clean_sku not in validated_plan.pinned_sku_ids:
            raise ValueError(
                f"active_sku_id='{clean_sku}' không nằm trong pinned_sku_ids của StoryPlan."
            )

        plan_sha = compute_full_e04_story_plan_sha256(validated_plan)
        registry = BlockedTopicRegistry(validated_plan)
        ack_tracker = AckGroundedProgressTracker(
            tenant_id=validated_plan.tenant_id,
            session_id=validated_plan.session_id,
            session_epoch=session_epoch,
            window_size=window_size,
        )
        proposal_history = ProposalHistorySnapshot(
            tenant_id=validated_plan.tenant_id,
            session_id=validated_plan.session_id,
            plan_id=validated_plan.plan_id,
            records=(),
        )
        stall_state = StallEvaluationState(
            tenant_id=validated_plan.tenant_id,
            session_id=validated_plan.session_id,
            plan_id=validated_plan.plan_id,
            plan_revision=validated_plan.plan_revision,
            active_sku_id=clean_sku,
        )
        return cls(
            story_plan=validated_plan,
            session_epoch=session_epoch,
            active_sku_id=clean_sku,
            approved_plan_sha256=plan_sha,
            registry=registry,
            ack_tracker=ack_tracker,
            proposal_history=proposal_history,
            stall_state=stall_state,
        )

    @classmethod
    def restore(
        cls,
        state: E04SessionRecoveryState,
        *,
        approved_story_plan: StoryPlan,
    ) -> E04RecoveryStateManager:
        """Khôi phục bộ quản lý trạng thái sau restart từ `E04SessionRecoveryState` và kế hoạch gốc.

        Lý do thiết kế: Không tin các chứng thực nội bộ tiến trình cũ qua restart; luôn tái kiểm
        định toàn vẹn `state`, kiểm tra `approved_story_plan.approval_status == APPROVED`, đối
        chiếu `compute_full_e04_story_plan_sha256()` (bắt cả thay đổi `replan_policy`) và khôi phục
        `BlockedTopicRegistry` + `AckGroundedProgressTracker` với bảo toàn `CLOSE-T05-01`.

        Args:
            state: Ảnh chụp trạng thái đã lưu trữ hoặc giải tuần tự hóa từ JSON.
            approved_story_plan: Kế hoạch kể chuyện đã phê duyệt đối ứng.

        Returns:
            E04RecoveryStateManager: Bộ quản lý đã khôi phục đầy đủ bất biến.
        """
        if not isinstance(state, E04SessionRecoveryState):
            raise TypeError(
                f"state phải là E04SessionRecoveryState, nhận được {type(state).__name__}."
            )
        if not isinstance(approved_story_plan, StoryPlan):
            raise TypeError(
                f"approved_story_plan phải là StoryPlan, nhận được {type(approved_story_plan).__name__}."
            )

        _assert_immutable_t05_snapshots(state)
        validated_state = E04SessionRecoveryState.model_validate(copy.deepcopy(state.model_dump()))
        validated_plan = StoryPlan.model_validate(copy.deepcopy(approved_story_plan.model_dump()))

        if validated_plan.approval_status != StoryPlanApprovalStatus.APPROVED:
            raise ValueError(
                f"Không thể khôi phục với StoryPlan chưa APPROVED ('{validated_plan.approval_status.value}')."
            )
        if (
            validated_plan.tenant_id != validated_state.tenant_id
            or validated_plan.session_id != validated_state.session_id
            or validated_plan.plan_id != validated_state.plan_id
            or validated_plan.plan_revision != validated_state.plan_revision
        ):
            raise ValueError(
                "approved_story_plan lệch (tenant_id, session_id, plan_id, plan_revision) so với state."
            )
        if validated_state.active_sku_id not in validated_plan.pinned_sku_ids:
            raise ValueError(
                f"state.active_sku_id='{validated_state.active_sku_id}' không nằm trong "
                "approved_story_plan.pinned_sku_ids."
            )

        actual_plan_sha = compute_full_e04_story_plan_sha256(validated_plan)
        if actual_plan_sha != validated_state.approved_plan_sha256:
            raise ValueError(
                "approved_plan_sha256 không khớp với approved_story_plan (phát hiện thay đổi nội dung "
                "kế hoạch hoặc replan_policy sau khi phê duyệt)."
            )

        registry = BlockedTopicRegistry.from_ledger_snapshot(
            validated_plan,
            validated_state.blocked_ledger,
        )
        ack_tracker = AckGroundedProgressTracker.from_snapshot(validated_state.ack_history)

        return cls(
            story_plan=validated_plan,
            session_epoch=validated_state.session_epoch,
            active_sku_id=validated_state.active_sku_id,
            approved_plan_sha256=actual_plan_sha,
            registry=registry,
            ack_tracker=ack_tracker,
            proposal_history=validated_state.proposal_history,
            stall_state=validated_state.stall_state,
        )

    @property
    def story_plan(self) -> StoryPlan:
        """Kế hoạch `APPROVED` hiện hành đang gắn với bộ quản lý."""
        return self._story_plan

    @property
    def tenant_id(self) -> str:
        """Mã tenant sở hữu phiên."""
        return self._story_plan.tenant_id

    @property
    def session_id(self) -> str:
        """Mã phiên livestream."""
        return self._story_plan.session_id

    @property
    def session_epoch(self) -> int:
        """Thế hệ phiên livestream hiện hành."""
        return self._session_epoch

    @property
    def active_sku_id(self) -> str:
        """Mã SKU đang hoạt động."""
        return self._active_sku_id

    @property
    def plan_id(self) -> str:
        """Mã `StoryPlan` hiện hành."""
        return self._story_plan.plan_id

    @property
    def plan_revision(self) -> int:
        """Phiên bản `StoryPlan` hiện hành."""
        return self._story_plan.plan_revision

    @property
    def approved_plan_sha256(self) -> str:
        """Mã băm SHA-256 toàn vẹn của `StoryPlan` (bao gồm `replan_policy`)."""
        return self._approved_plan_sha256

    @property
    def registry(self) -> BlockedTopicRegistry:
        """Sổ đăng ký chủ đề bị chặn hiện hành."""
        return self._registry

    @property
    def ack_tracker(self) -> AckGroundedProgressTracker:
        """Bộ theo dõi tiến độ phát sóng gắn ACK."""
        return self._ack_tracker

    @property
    def proposal_history(self) -> ProposalHistorySnapshot:
        """Ảnh chụp lịch sử đề xuất L2 hiện hành."""
        return self._proposal_history

    @property
    def stall_state(self) -> StallEvaluationState:
        """Trạng thái giới hạn tái kiểm định stall hiện hành."""
        return self._stall_state

    def apply_authoritative_playback_ack(
        self,
        ack_result: PlaybackAckResult,
        apply_result: PlaybackApplyResult,
        *,
        attempted_turn_index: int,
        is_fallback_or_bridge: bool = False,
    ) -> Optional[AckGroundedTurnRecord]:
        """Ghi nhận ACK phát sóng từ `SimulatedPlaybackHarness` vào `AckGroundedProgressTracker`.

        Chỉ chấp nhận tiến độ khi cả `PlaybackApplyResult.applied` là `True` (`APPLIED`) và
        `PlaybackAckResult.outcome == COMPLETED` kèm `PlaybackCompleted` event khớp provenance.
        """
        if not isinstance(apply_result, PlaybackApplyResult):
            raise TypeError(
                f"apply_result phải là PlaybackApplyResult, nhận được {type(apply_result).__name__}."
            )
        if apply_result.checkpoint.plan_id != self._story_plan.plan_id:
            raise ValueError(
                f"apply_result.checkpoint.plan_id ('{apply_result.checkpoint.plan_id}') không khớp "
                f"với plan_id của manager ('{self._story_plan.plan_id}')."
            )
        if apply_result.checkpoint.plan_revision != self._story_plan.plan_revision:
            raise ValueError(
                f"apply_result.checkpoint.plan_revision ({apply_result.checkpoint.plan_revision}) không khớp "
                f"với plan_revision của manager ({self._story_plan.plan_revision})."
            )
        return self._ack_tracker.record_applied_ack(
            ack_result,
            apply_result,
            attempted_turn_index=attempted_turn_index,
            is_fallback_or_bridge=is_fallback_or_bridge,
        )

    def register_topic_block(
        self,
        request: TopicBlockRequest,
        *,
        completed_topic_ids: AbstractSet[str] = frozenset(),
    ) -> RegistryMutationResult:
        """Đăng ký một bản ghi chặn chủ đề vào `BlockedTopicRegistry` hiện hành."""
        return self._registry.register_block(
            request,
            completed_topic_ids=completed_topic_ids,
        )

    def revalidate_conflict_with_trusted_evidence(
        self,
        *,
        detector: EvidenceConflictDetector,
        snapshot: CoherentRuntimeEvidenceSnapshot,
        scope: ConflictDetectionScope,
        current_context: CurrentEvidenceContext,
        topic: Optional[StoryTopic] = None,
        completed_topic_ids: AbstractSet[str] = frozenset(),
        attempted_turn_index: int = 0,
    ) -> RevalidationOutcome:
        """Tái kiểm định mâu thuẫn bằng chứng T03 từ ảnh chụp tin cậy và cập nhật `BlockedTopicRegistry`.

        Luôn tự dựng `VerifiedConflictRevalidationEvidence.evaluate_with_detector(...)` từ
        `CoherentRuntimeEvidenceSnapshot` đã kiểm chứng HMAC nội bộ tiến trình, không nhận báo cáo
        mâu thuẫn thô không niêm phong từ caller.
        """
        if not isinstance(detector, EvidenceConflictDetector):
            raise TypeError(
                f"detector phải là EvidenceConflictDetector, nhận được {type(detector).__name__}."
            )
        trusted_snapshot = verify_coherent_snapshot_trust(snapshot, require_process_seal=True)

        if not isinstance(scope, ConflictDetectionScope):
            raise TypeError(
                f"scope phải là ConflictDetectionScope, nhận được {type(scope).__name__}."
            )
        if not isinstance(current_context, CurrentEvidenceContext):
            raise TypeError(
                f"current_context phải là CurrentEvidenceContext, nhận được {type(current_context).__name__}."
            )

        if (
            scope.tenant_id != self.tenant_id
            or scope.session_id != self.session_id
            or scope.plan_id != self.plan_id
        ):
            raise ValueError("ConflictDetectionScope lệch (tenant_id, session_id, plan_id) với manager.")
        if scope.plan_revision != self.plan_revision:
            raise ValueError(
                f"ConflictDetectionScope.plan_revision ({scope.plan_revision}) phải khớp "
                f"manager.plan_revision ({self.plan_revision})."
            )
        if scope.session_epoch is not None and scope.session_epoch != self.session_epoch:
            raise ValueError(
                f"ConflictDetectionScope.session_epoch ({scope.session_epoch}) lệch manager ({self.session_epoch})."
            )
        if trusted_snapshot.tenant_id != scope.tenant_id or trusted_snapshot.sku_id != scope.sku_id:
            raise ValueError("CoherentRuntimeEvidenceSnapshot lệch (tenant_id, sku_id) với scope.")

        if (
            current_context.tenant_id != trusted_snapshot.tenant_id
            or current_context.sku_id != trusted_snapshot.sku_id
            or current_context.snapshot_versions != trusted_snapshot.snapshot_versions
            or current_context.current_source_fingerprint != trusted_snapshot.evidence_fingerprint
            or current_context.current_catalog_fingerprint != trusted_snapshot.catalog_fingerprint
            or current_context.plan_revision != self.plan_revision
        ):
            raise ValueError(
                "CurrentEvidenceContext không khớp nhất quán với CoherentRuntimeEvidenceSnapshot và plan_revision."
            )

        prepared = detector.prepare_evidence(
            trusted_snapshot.conflict_input,
            evaluation_time=current_context.evaluation_time,
            catalog_entities=trusted_snapshot.catalog_entities,
        )
        verified_evidence = VerifiedConflictRevalidationEvidence.evaluate_with_detector(
            detector,
            prepared,
            scope=scope,
            current_context=current_context,
            topic=topic,
        )

        reval_ctx = RevalidationContext(
            tenant_id=self.tenant_id,
            session_id=self.session_id,
            plan_id=self.plan_id,
            plan_revision=self.plan_revision,
            current_attempted_turn_index=attempted_turn_index,
            ack_history=self._ack_tracker.to_snapshot(),
            current_snapshot_versions_by_sku=(
                (trusted_snapshot.sku_id, trusted_snapshot.snapshot_versions),
            ),
            verified_conflict_reports=(verified_evidence,),
            sku_eligibility_by_sku=(
                (trusted_snapshot.sku_id, trusted_snapshot.view.is_eligible),
            ),
        )
        return self._registry.revalidate(
            reval_ctx,
            completed_topic_ids=completed_topic_ids,
            sku_id=trusted_snapshot.sku_id,
        )

    def migrate_approved_plan_revision(
        self,
        new_approved_plan: StoryPlan,
        *,
        ctx: Optional[RevalidationContext] = None,
        completed_topic_ids: AbstractSet[str] = frozenset(),
        new_active_sku_id: Optional[str] = None,
    ) -> PlanMigrationResult:
        """Di trú toàn bộ trạng thái sang `plan_revision` mới hơn đã `APPROVED`.

        Bảo toàn các block quản trị chưa giải quyết, cập nhật `approved_plan_sha256`,
        đồng bộ scope của `stall_state` sang revision mới và giữ nguyên lịch sử proposal hợp lệ.
        """
        if not isinstance(new_approved_plan, StoryPlan):
            raise TypeError(
                f"new_approved_plan phải là StoryPlan, nhận được {type(new_approved_plan).__name__}."
            )
        validated_new_plan = StoryPlan.model_validate(copy.deepcopy(new_approved_plan.model_dump()))
        if validated_new_plan.approval_status != StoryPlanApprovalStatus.APPROVED:
            raise ValueError(
                f"migrate_approved_plan_revision yêu cầu StoryPlan APPROVED, nhận được "
                f"'{validated_new_plan.approval_status.value}'."
            )
        if validated_new_plan.plan_id != self.plan_id:
            raise ValueError(
                f"new_approved_plan.plan_id ('{validated_new_plan.plan_id}') không khớp "
                f"manager.plan_id ('{self.plan_id}')."
            )
        if validated_new_plan.plan_revision <= self.plan_revision:
            raise ValueError(
                f"new_approved_plan.plan_revision ({validated_new_plan.plan_revision}) bắt buộc phải "
                f"lớn hơn revision hiện tại ({self.plan_revision})."
            )

        target_sku = (
            new_active_sku_id.strip()
            if isinstance(new_active_sku_id, str) and new_active_sku_id.strip()
            else self._active_sku_id
        )
        if target_sku not in validated_new_plan.pinned_sku_ids:
            raise ValueError(
                f"active_sku_id='{target_sku}' không nằm trong pinned_sku_ids của revision mới."
            )

        migration_result = self._registry.migrate_to_plan_revision(
            validated_new_plan,
            revalidation_context=ctx,
            completed_topic_ids=completed_topic_ids,
        )

        self._story_plan = validated_new_plan
        self._active_sku_id = target_sku
        self._approved_plan_sha256 = compute_full_e04_story_plan_sha256(validated_new_plan)
        self._stall_state = StallEvaluationState(
            tenant_id=validated_new_plan.tenant_id,
            session_id=validated_new_plan.session_id,
            plan_id=validated_new_plan.plan_id,
            plan_revision=validated_new_plan.plan_revision,
            active_sku_id=target_sku,
        )
        return migration_result

    def record_proposal(self, record: ProposalHistoryRecord) -> ProposalHistorySnapshot:
        """Ghi nhận một đề xuất L2 đã xác thực chữ ký vào `proposal_history`."""
        if not isinstance(record, ProposalHistoryRecord):
            raise TypeError(
                f"record phải là ProposalHistoryRecord, nhận được {type(record).__name__}."
            )
        if record.proposal.base_plan_revision > self.plan_revision:
            raise ValueError(
                f"Không thể ghi ProposalHistoryRecord có base_plan_revision="
                f"{record.proposal.base_plan_revision} > manager.plan_revision ({self.plan_revision})."
            )
        self._proposal_history = self._proposal_history.with_record(record)
        return self._proposal_history

    def record_stall_revalidation(self, stall_fingerprint: str) -> StallEvaluationState:
        """Ghi nhận một lần tái kiểm định stall cho `stall_fingerprint` trong giới hạn cho phép."""
        self._stall_state = self._stall_state.with_recorded_revalidation(stall_fingerprint)
        return self._stall_state

    def sync_stall_state(self, updated_stall_state: StallEvaluationState) -> StallEvaluationState:
        """Đồng bộ `StallEvaluationState` trả về từ `BoundedReplanner.decide()` vào bộ quản lý (`F-C1-01`)."""
        if not isinstance(updated_stall_state, StallEvaluationState):
            raise TypeError(
                f"updated_stall_state phải là StallEvaluationState, nhận được {type(updated_stall_state).__name__}."
            )
        updated_stall_state.validate_stall_bounds()
        if (
            updated_stall_state.tenant_id != self.tenant_id
            or updated_stall_state.session_id != self.session_id
            or updated_stall_state.plan_id != self.plan_id
            or updated_stall_state.plan_revision != self.plan_revision
            or updated_stall_state.active_sku_id != self._active_sku_id
        ):
            raise ValueError(
                "updated_stall_state lệch (tenant_id, session_id, plan_id, plan_revision, active_sku_id) "
                "với E04RecoveryStateManager."
            )
        self._stall_state = updated_stall_state
        return self._stall_state

    def switch_active_sku(self, new_active_sku_id: str) -> None:
        """Chuyển `active_sku_id` tại ranh giới điều phối P08 (khớp `pinned_sku_ids`)."""
        if not isinstance(new_active_sku_id, str) or not new_active_sku_id.strip():
            raise ValueError("new_active_sku_id không được rỗng.")
        clean_sku = new_active_sku_id.strip()
        if clean_sku not in self._story_plan.pinned_sku_ids:
            raise ValueError(
                f"new_active_sku_id='{clean_sku}' không nằm trong StoryPlan.pinned_sku_ids."
            )
        if clean_sku == self._active_sku_id:
            return
        self._active_sku_id = clean_sku
        self._stall_state = StallEvaluationState(
            tenant_id=self.tenant_id,
            session_id=self.session_id,
            plan_id=self.plan_id,
            plan_revision=self.plan_revision,
            active_sku_id=clean_sku,
        )

    def canonical_blocked_projection(self) -> BlockedTopicRegistrySnapshot:
        """Trả về phép chiếu chuẩn T02 của danh sách chủ đề bị chặn hiện hành."""
        return self._registry.to_canonical_snapshot()

    def to_state(self) -> E04SessionRecoveryState:
        """Xuất `E04SessionRecoveryState` bất biến sâu phục vụ lưu trữ và khôi phục."""
        return E04SessionRecoveryState(
            tenant_id=self.tenant_id,
            session_id=self.session_id,
            session_epoch=self._session_epoch,
            active_sku_id=self._active_sku_id,
            plan_id=self.plan_id,
            plan_revision=self.plan_revision,
            approved_plan_sha256=self._approved_plan_sha256,
            blocked_ledger=self._registry.to_ledger_snapshot(),
            ack_history=self._ack_tracker.to_snapshot(),
            proposal_history=self._proposal_history,
            stall_state=self._stall_state,
        )


__all__ = [
    "E04RecoveryStateManager",
    "E04SessionRecoveryState",
    "compute_full_e04_story_plan_sha256",
]
