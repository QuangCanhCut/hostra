"""Bộ kiểm thử đối kháng độc lập Pha C1 cho `BlockedTopicRegistry`, `AckGroundedProgressTracker` & `BoundedReplanner` (`E04-T05`).

1. File này giải quyết vấn đề gì?
   Kiểm chứng độc lập vòng đời chặn chủ đề, tiến độ gắn ACK, điều phối L1/L2, chống trùng lặp
   đề xuất xuyên tiến trình và phục hồi bế tắc dựa trên đặc tả `E04-T01 v1.2` cùng các yêu cầu
   `GB-REV-04`, `GB-REV-05`, `GB-REV-06`, `GB-REV-08`, `GB-REV-09`, `GB-REV-10` và hồi quy
   `E04-CASE-2A-01` / `E04-CASE-2B-02`.
2. Trách nhiệm chính của module là gì?
   - `GB-REV-04`: Ma trận tiến hóa phiên bản `(kv, ov, rv)` và vòng đời mâu thuẫn đa phát hiện.
   - `GB-REV-05`: Thẩm quyền hoàn tất (`blocked ∩ completed == ∅`), bảo toàn đa nguyên nhân
     không mất mát qua JSON round-trip, di trú revision và chống giả mạo `is_mandatory`.
   - `GB-REV-06`: Toàn vẹn provenance ACK (chống ghép chéo ACK/ApplyResult, trùng event/turn,
     cửa sổ `N - blocking_playback_seq > W`, lượt lỗi không trượt cửa sổ, restore chống replay).
   - `GB-REV-08`: Danh tính chuyển đổi chiến thuật, khóa `idempotency_key`, tổ hợp chính sách
     merchant, bất biến đầu vào và cấm phát tín hiệu suy giảm sớm.
   - `GB-REV-09`: Kiểm thử **tiến trình con thực (`subprocess`)** khác `PYTHONHASHSEED` khôi phục
     `ProposalHistorySnapshot` từ `tmp_path` ngoài repo và chống trùng `REVIEW_REQUIRED`, kèm
     các ca sửa payload, `DRAFT`, thiếu payload, sai version định danh chữ ký.
   - `GB-REV-10`: Chặn lặp tái kiểm định khi kẹt (`MAX_STALL_REVALIDATIONS_PER_STATE=1`),
     bất biến theo timestamp, reset khi state đổi vật chất, deadlock `1`-topic/`1`-claim,
     cooldown cùng lượt vs lượt sau và tính `earliest_window_exit` qua nhiều chủ đề.
   - Hồi quy cơ chế lịch sử: `E04-CASE-2A-01` (`W=10, lag=6, m=2`) & `E04-CASE-2B-02` (`W=20, lag=12, m=2`).
3. Constraints:
   Chặn tuyệt đối kết nối mạng (`socket.create_connection`, `socket.socket.connect`);
   không sửa bất kỳ file nào ngoài phạm vi test file này.
"""

from __future__ import annotations

import copy
import json
import os
import socket
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import pytest
from pydantic import ValidationError

from p06.adapters.interfaces import (
    AckApplyStatus,
    PlaybackAckResult,
    PlaybackApplyResult,
)
from p06.adapters.mocks.playback_bus import MockPlaybackAckBus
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
from p06.memory.topic_coverage import GlobalTopicCoverage
from p06.planning.blocked_topic_registry import (
    REASON_PRIORITY,
    AckGroundedHistorySnapshot,
    AckGroundedProgressTracker,
    BlockedTopicLedgerSnapshot,
    BlockedTopicRegistry,
    ConflictFindingReference,
    OwnerActionOccurrence,
    RevalidationContext,
    TopicBlockRequest,
    VerifiedConflictRevalidationEvidence,
    verify_conflict_revalidation_evidence_seal,
)
from p06.planning.bounded_replanner import (
    MAX_STALL_REVALIDATIONS_PER_STATE,
    PROPOSAL_SIGNATURE_FORMAT_VERSION,
    BoundedReplanner,
    ProposalHistoryRecord,
    ProposalHistorySnapshot,
    ProposalSignaturePayload,
    ReplanDecisionKind,
    ReplanSelectionRequest,
    StallEvaluationState,
    compute_proposal_signature,
    compute_stall_fingerprint,
)
from p06.schemas.candidate import (
    CandidateOrigin,
    CandidateVerificationStatus,
    ProposedResponseCoverage,
    SkuVersionBinding,
    SpeechCandidate,
    TargetScopeMode,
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
    DegradationType,
    EvidenceConflictFinding,
    EvidenceConflictGroup,
    EvidenceConflictReport,
    ReplanFlexibilityPolicy,
    ReplanTier,
    SnapshotVersions,
    StoryReplanProposal,
    TopicBlockReason,
    TurnBudgetConfig,
    TurnBudgetState,
)
from p06.schemas.story import (
    StoryArc,
    StoryPlan,
    StoryPlanApprovalStatus,
    StoryTopic,
)
from p06.simulation.playback_harness import SimulatedPlaybackHarness
from p06.simulation.virtual_clock import VirtualClock

# ---------------------------------------------------------------------------
# Socket Guard & Shared Builders
# ---------------------------------------------------------------------------

_EXPERIMENTS_ROOT = Path(__file__).resolve().parents[3]
_T0 = datetime(2026, 12, 3, 6, 0, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _block_network_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Khóa tuyệt đối kết nối mạng trong toàn bộ test suite Pha C1."""

    def _forbid_connect(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Cấm mọi kết nối mạng / live API trong unit test độc lập T05.")

    monkeypatch.setattr(socket, "create_connection", _forbid_connect)
    monkeypatch.setattr(socket.socket, "connect", _forbid_connect)


def _policy_full(max_replans: int = 2, **overrides: Any) -> ReplanFlexibilityPolicy:
    params: dict[str, Any] = {
        "allow_tactical_replan": True,
        "allow_reorder_within_arc": True,
        "allow_cross_arc_same_sku": True,
        "allow_defer_mandatory_within_sku": False,
        "allow_optional_fill_when_mandatory_blocked": False,
        "max_replans_per_turn": max_replans,
    }
    params.update(overrides)
    return ReplanFlexibilityPolicy(**params)


def _make_topic(
    tid: str,
    *,
    sku_id: str = "SKU-HONEY-01",
    is_mandatory: bool = True,
    title: Optional[str] = None,
) -> StoryTopic:
    return StoryTopic(
        topic_id=tid,
        title=title or f"Chủ đề {tid}",
        sku_id=sku_id,
        is_mandatory=is_mandatory,
        fact_refs=[f"ev-{tid}"],
        allowed_claim_ids=[f"clm-{tid}"],
        talking_points=[f"Nội dung chuẩn cho {tid}."],
    )


def _make_plan(
    *,
    tenant_id: str = "tenant-r1",
    session_id: str = "sess-r1",
    plan_id: str = "plan-r1",
    plan_revision: int = 1,
    arcs: Optional[list[StoryArc]] = None,
    replan_policy: Optional[ReplanFlexibilityPolicy] = None,
    prohibited_topics: Optional[list[str]] = None,
) -> StoryPlan:
    actual_arcs = arcs or [
        StoryArc(
            arc_id="arc-1",
            position=1,
            title="Arc 1",
            sku_id="SKU-HONEY-01",
            target_duration_sec=240,
            topics=[
                _make_topic("t-1", is_mandatory=True),
                _make_topic("t-2", is_mandatory=True),
                _make_topic("t-3", is_mandatory=False),
            ],
        ),
        StoryArc(
            arc_id="arc-2",
            position=2,
            title="Arc 2",
            sku_id="SKU-HONEY-01",
            target_duration_sec=240,
            topics=[
                _make_topic("t-4", is_mandatory=True),
                _make_topic("t-5", is_mandatory=False),
            ],
        ),
    ]
    return StoryPlan(
        plan_id=plan_id,
        tenant_id=tenant_id,
        session_id=session_id,
        plan_revision=plan_revision,
        approval_status=StoryPlanApprovalStatus.APPROVED,
        approved_by="owner-01",
        approved_at=_T0,
        session_goal="Kiểm thử phục hồi T05",
        pinned_sku_ids=["SKU-HONEY-01"],
        prohibited_topics=prohibited_topics or [],
        knowledge_versions_by_sku={"SKU-HONEY-01": 1},
        arcs=actual_arcs,
        replan_policy=replan_policy or _policy_full(),
    )


def _make_checkpoint(
    plan: StoryPlan,
    *,
    session_epoch: int = 1,
    active_sku_id: str = "SKU-HONEY-01",
    current_arc_id: Optional[str] = None,
    next_topic_id: Optional[str] = None,
) -> StoryCheckpoint:
    arc0 = plan.arcs[0]
    return StoryCheckpoint(
        tenant_id=plan.tenant_id,
        session_id=plan.session_id,
        session_epoch=session_epoch,
        plan_id=plan.plan_id,
        plan_revision=plan.plan_revision,
        active_sku_id=active_sku_id,
        current_arc_id=current_arc_id or arc0.arc_id,
        next_topic_id=next_topic_id if next_topic_id is not None else arc0.topics[0].topic_id,
    )


def _block_key(
    plan: StoryPlan,
    topic_id: str,
    *,
    sku_id: str = "SKU-HONEY-01",
    session_id: Optional[str] = None,
) -> BlockKey:
    return BlockKey(
        tenant_id=plan.tenant_id,
        session_id=session_id or plan.session_id,
        plan_id=plan.plan_id,
        sku_id=sku_id,
        plan_revision=plan.plan_revision,
        topic_id=topic_id,
    )


def _make_verified_conflict_reval(
    plan: StoryPlan,
    sv: SnapshotVersions,
    *,
    sku_id: str = "SKU-HONEY-01",
    topic_id: Optional[str] = "t-1",
    extra_conflict_chunk_content: Optional[str] = None,
    checked_at: datetime = _T0,
) -> VerifiedConflictRevalidationEvidence:
    """Chạy `EvidenceConflictDetector` thực thụ để tạo bằng chứng T03 đã niêm phong HMAC (`FINAL-05`)."""
    det = EvidenceConflictDetector()
    chunks_list = [
        EvidenceRecord(
            evidence_id="ev-reval-clean",
            tenant_id=plan.tenant_id,
            sku_id=sku_id,
            section="overview",
            content="Mật ong hoa cà phê 500ml giá 159.000đ, hạn dùng 24 tháng.",
            knowledge_version=sv.knowledge_version,
            approval_kind=ApprovalMetadataKind.EXPLICIT,
            approval_status="APPROVED",
            validity_kind=ValidityBoundKind.NOT_APPLICABLE_BY_CONTRACT,
        )
    ]
    if extra_conflict_chunk_content is not None:
        chunks_list.append(
            EvidenceRecord(
                evidence_id="ev-reval-conflict",
                tenant_id=plan.tenant_id,
                sku_id=sku_id,
                section="expiry",
                content=extra_conflict_chunk_content,
                knowledge_version=sv.knowledge_version,
                approval_kind=ApprovalMetadataKind.EXPLICIT,
                approval_status="APPROVED",
                validity_kind=ValidityBoundKind.NOT_APPLICABLE_BY_CONTRACT,
            )
        )
    ev_in = EvidenceConflictInput(
        target_tenant_id=plan.tenant_id,
        target_sku_id=sku_id,
        projection_mode="FULL_RECORDS",
        snapshot_versions=sv,
        fact=FactRecord(
            tenant_id=plan.tenant_id,
            sku_id=sku_id,
            sku_name="Mật ong hoa cà phê Đắk Lắk",
            price_vnd=159_000,
            weight_display="500ml",
            expiry_display="24 tháng",
            origin="Đắk Lắk",
            ingredients=("Mật ong nguyên chất",),
            storage_instructions="Bảo quản nơi khô ráo.",
            knowledge_version=sv.knowledge_version,
            approval_kind=ApprovalMetadataKind.EXPLICIT,
            approval_status="APPROVED",
            validity_kind=ValidityBoundKind.EXPLICIT_BOUNDED,
            valid_from=checked_at - timedelta(days=30),
            valid_until=checked_at + timedelta(days=30),
        ),
        eligibility=EligibilityRecord(
            tenant_id=plan.tenant_id,
            sku_id=sku_id,
            ocop_status="VERIFIED",
            ocop_version=sv.ocop_version,
            ocop_code="OCOP-4S",
            food_safety_verified=True,
            rights_status="ACTIVE",
            rights_version=sv.rights_version,
        ),
        chunks=tuple(chunks_list),
    )
    prep = det.prepare_evidence(ev_in, evaluation_time=checked_at)
    cur = CurrentEvidenceContext.from_evidence_input(
        ev_in,
        evaluation_time=checked_at,
        plan_revision=plan.plan_revision,
    )
    scope = ConflictDetectionScope(
        tenant_id=plan.tenant_id,
        session_id=plan.session_id,
        plan_id=plan.plan_id,
        sku_id=sku_id,
        plan_revision=plan.plan_revision,
        topic_id=topic_id,
    )
    return VerifiedConflictRevalidationEvidence.evaluate_with_detector(
        det,
        prep,
        scope=scope,
        current_context=cur,
    )


def _make_conflict_report(
    plan: StoryPlan,
    *,
    sku_id: str = "SKU-HONEY-01",
    topic_id: Optional[str] = None,
    overall_status: ConflictStatus = ConflictStatus.NO_CONFLICT,
    findings: tuple[EvidenceConflictFinding, ...] = (),
    checked_at: datetime = _T0,
    report_id: str = "ecr-1",
) -> EvidenceConflictReport:
    return EvidenceConflictReport(
        report_id=report_id,
        tenant_id=plan.tenant_id,
        session_id=plan.session_id,
        plan_id=plan.plan_id,
        sku_id=sku_id,
        topic_id=topic_id,
        overall_status=overall_status,
        findings=findings,
        checked_at=checked_at,
    )


def _make_finding(
    plan: StoryPlan,
    finding_id: str,
    *,
    sku_id: str = "SKU-HONEY-01",
    topic_id: Optional[str] = "t-1",
    group: EvidenceConflictGroup = EvidenceConflictGroup.PRICE,
    severity: ConflictSeverity = ConflictSeverity.TOPIC_LEVEL,
    status: ConflictStatus = ConflictStatus.CONFIRMED_CONFLICT,
) -> EvidenceConflictFinding:
    return EvidenceConflictFinding(
        finding_id=finding_id,
        tenant_id=plan.tenant_id,
        session_id=plan.session_id,
        plan_id=plan.plan_id,
        sku_id=sku_id,
        topic_id=topic_id,
        group=group,
        severity=severity,
        status=status,
        source_a="src_a",
        source_b="src_b",
        normalized_a="159000",
        normalized_b="189000",
        explanation="Mâu thuẫn giá kiểm thử.",
    )


def _make_ack_pair(
    *,
    tenant_id: str,
    session_id: str,
    session_epoch: int,
    plan_id: str,
    plan_revision: int,
    turn_id: str,
    event_id: str,
    candidate_id: str,
    topic_id: str,
    sku_id: str = "SKU-HONEY-01",
    outcome: PlaybackOutcomeStatus = PlaybackOutcomeStatus.COMPLETED,
    applied: bool = True,
    apply_status: AckApplyStatus = AckApplyStatus.APPLIED,
    occurred_at: datetime = _T0,
    played_history_count: Optional[int] = None,
) -> tuple[PlaybackAckResult, PlaybackApplyResult]:
    event = PlaybackCompleted(
        playback_event_id=event_id,
        tenant_id=tenant_id,
        session_id=session_id,
        session_epoch=session_epoch,
        turn_id=turn_id,
        candidate_id=candidate_id,
        chunk_id=f"chk-{turn_id}",
        sku_refs=[sku_id],
        confirmed_topic_ids=[topic_id],
        spoken_text=f"Lời thoại cho {topic_id} ở lượt {turn_id}.",
        actual_duration_ms=3000,
        occurred_at=occurred_at,
        event_source=PlaybackEventSource.SIMULATED_HARNESS,
        is_simulated=True,
        simulation_run_id="sim-run-c1",
    )
    ack = PlaybackAckResult(
        outcome=outcome,
        event=event if outcome == PlaybackOutcomeStatus.COMPLETED else None,
        turn_id=turn_id,
        candidate_id=candidate_id,
        plan_revision=plan_revision,
        failure_reason=None if outcome == PlaybackOutcomeStatus.COMPLETED else "SIMULATED_FAIL",
    )
    cp = StoryCheckpoint(
        tenant_id=tenant_id,
        session_id=session_id,
        session_epoch=session_epoch,
        plan_id=plan_id,
        plan_revision=plan_revision,
        active_sku_id=sku_id,
        current_arc_id="arc-1",
        next_topic_id=topic_id,
        last_completed_chunk_id=event.chunk_id if applied else None,
        last_playback_event_id=event_id if applied else None,
        updated_at=occurred_at,
    )
    resolved_count = (
        played_history_count
        if played_history_count is not None
        else (1 if applied else 0)
    )
    apply_res = PlaybackApplyResult(
        status=apply_status,
        applied=applied,
        checkpoint=cp,
        completed_topic_ids=(topic_id,) if applied else (),
        played_history_count=resolved_count,
        reason=None if applied else f"SIMULATED_{apply_status.value}",
    )
    return ack, apply_res


def _record_completed_playbacks(
    tracker: AckGroundedProgressTracker,
    plan: StoryPlan,
    topic_ids: list[str],
    *,
    start_turn_index: int = 0,
) -> list[int]:
    seqs: list[int] = []
    base_count = tracker.total_completed_playbacks
    for offset, tid in enumerate(topic_ids):
        turn_idx = start_turn_index + offset
        ack, apply_res = _make_ack_pair(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            session_epoch=1,
            plan_id=plan.plan_id,
            plan_revision=plan.plan_revision,
            turn_id=f"turn-{turn_idx}",
            event_id=f"evpb-{turn_idx}",
            candidate_id=f"cand-{turn_idx}",
            topic_id=tid,
            occurred_at=_T0 + timedelta(seconds=turn_idx + 1),
            played_history_count=base_count + offset + 1,
        )
        rec = tracker.record_applied_ack(ack, apply_res, attempted_turn_index=turn_idx)
        assert rec is not None
        seqs.append(rec.completed_playback_seq)
    return seqs


def _make_budget_state(
    *,
    max_replans: int = 2,
    replans_used: int = 0,
) -> TurnBudgetState:
    cfg = TurnBudgetConfig(
        max_rewrite_retries=1,
        max_transient_retries=1,
        max_replans=max_replans,
        max_logical_calls=4,
        compute_deadline_sec=15.0,
        hard_wall_clock_deadline_sec=45.0,
    )
    return TurnBudgetState(
        config=cfg,
        initial_draft_calls=0,
        replan_draft_calls=0,
        rewrite_retries_used=0,
        transient_retries_used=0,
        replans_used=replans_used,
        logical_calls_used=0,
    )


# ===========================================================================
# GB-REV-04: Version Progression & Conflict Lifecycle
# ===========================================================================


class TestGBRev04VersionProgressionAndConflictLifecycle:
    """Kiểm thử ma trận tiến hóa `(kv, ov, rv)` và vòng đời mâu thuẫn bằng chứng."""

    def test_version_progression_matrix_and_regressions(self) -> None:
        plan = _make_plan()
        base_ver = SnapshotVersions(knowledge_version=10, ocop_version=3, rights_version=5)

        def _register_conflict(finding_ids: tuple[str, ...] = ("ecf-1",)) -> BlockedTopicRegistry:
            reg = BlockedTopicRegistry(plan)
            reg.register_block(
                TopicBlockRequest(
                    block_key=_block_key(plan, "t-1"),
                    reason=TopicBlockReason.CONTRADICTORY_EVIDENCE,
                    blocked_at_turn_index=1,
                    details="Mâu thuẫn bằng chứng.",
                    snapshot_versions=base_ver,
                    conflict_findings=tuple(
                        ConflictFindingReference(
                            finding_id=fid,
                            snapshot_versions=base_ver,
                            severity=ConflictSeverity.TOPIC_LEVEL,
                        )
                        for fid in finding_ids
                    ),
                )
            )
            return reg

        # 1. (10,3,5) -> (11,3,5) với bằng chứng T03 NO_CONFLICT mới được niêm phong: PHẢI gỡ chặn.
        sv_11 = SnapshotVersions(knowledge_version=11, ocop_version=3, rights_version=5)
        reg1 = _register_conflict()
        out1 = reg1.revalidate(
            RevalidationContext(
                tenant_id=plan.tenant_id,
                session_id=plan.session_id,
                plan_id=plan.plan_id,
                plan_revision=plan.plan_revision,
                current_attempted_turn_index=2,
                current_snapshot_versions_by_sku=(("SKU-HONEY-01", sv_11),),
                verified_conflict_reports=(_make_verified_conflict_reval(plan, sv_11, topic_id="t-1"),),
            )
        )
        assert _block_key(plan, "t-1") in out1.fully_unblocked_keys
        assert "t-1" not in reg1.active_blocked_ids("SKU-HONEY-01")

        # 2. OCOP-only bump (10,3,5) -> (10,4,5) cho lỗi OCOP: PHẢI gỡ chặn.
        sv_ocop = SnapshotVersions(knowledge_version=10, ocop_version=4, rights_version=5)
        reg2 = _register_conflict()
        out2 = reg2.revalidate(
            RevalidationContext(
                tenant_id=plan.tenant_id,
                session_id=plan.session_id,
                plan_id=plan.plan_id,
                plan_revision=plan.plan_revision,
                current_attempted_turn_index=2,
                current_snapshot_versions_by_sku=(("SKU-HONEY-01", sv_ocop),),
                verified_conflict_reports=(_make_verified_conflict_reval(plan, sv_ocop, topic_id="t-1"),),
            )
        )
        assert _block_key(plan, "t-1") in out2.fully_unblocked_keys

        # 3. Rights-only bump (10,3,5) -> (10,3,6) cho vấn đề quyền: PHẢI gỡ chặn.
        sv_rights = SnapshotVersions(knowledge_version=10, ocop_version=3, rights_version=6)
        reg3 = _register_conflict()
        out3 = reg3.revalidate(
            RevalidationContext(
                tenant_id=plan.tenant_id,
                session_id=plan.session_id,
                plan_id=plan.plan_id,
                plan_revision=plan.plan_revision,
                current_attempted_turn_index=2,
                current_snapshot_versions_by_sku=(("SKU-HONEY-01", sv_rights),),
                verified_conflict_reports=(_make_verified_conflict_reval(plan, sv_rights, topic_id="t-1"),),
            )
        )
        assert _block_key(plan, "t-1") in out3.fully_unblocked_keys

        # 4. Tụt phiên bản (10,3,5) -> (11,2,5): PHẢI tiếp tục giữ chặn.
        sv_reg = SnapshotVersions(knowledge_version=11, ocop_version=2, rights_version=5)
        reg4 = _register_conflict()
        out4 = reg4.revalidate(
            RevalidationContext(
                tenant_id=plan.tenant_id,
                session_id=plan.session_id,
                plan_id=plan.plan_id,
                plan_revision=plan.plan_revision,
                current_attempted_turn_index=2,
                current_snapshot_versions_by_sku=(("SKU-HONEY-01", sv_reg),),
                verified_conflict_reports=(_make_verified_conflict_reval(plan, sv_reg, topic_id="t-1"),),
            )
        )
        assert _block_key(plan, "t-1") not in out4.fully_unblocked_keys
        assert "t-1" in reg4.active_blocked_ids("SKU-HONEY-01")

        # 5. Bump lên (11,3,5) nhưng còn conflict, thiếu report, sai tenant/SKU/topic hoặc UNCERTAIN_AMBIGUOUS: PHẢI giữ chặn.
        for ctx in (
            # Còn CONFIRMED_CONFLICT
            RevalidationContext(
                tenant_id=plan.tenant_id,
                session_id=plan.session_id,
                plan_id=plan.plan_id,
                plan_revision=plan.plan_revision,
                current_attempted_turn_index=2,
                current_snapshot_versions_by_sku=(
                    ("SKU-HONEY-01", SnapshotVersions(knowledge_version=11, ocop_version=3, rights_version=5)),
                ),
                conflict_reports=(
                    _make_conflict_report(
                        plan,
                        topic_id="t-1",
                        overall_status=ConflictStatus.CONFIRMED_CONFLICT,
                        findings=(_make_finding(plan, "ecf-1"),),
                    ),
                ),
            ),
            # Không có report mới (stale / missing)
            RevalidationContext(
                tenant_id=plan.tenant_id,
                session_id=plan.session_id,
                plan_id=plan.plan_id,
                plan_revision=plan.plan_revision,
                current_attempted_turn_index=2,
                current_snapshot_versions_by_sku=(
                    ("SKU-HONEY-01", SnapshotVersions(knowledge_version=11, ocop_version=3, rights_version=5)),
                ),
                conflict_reports=(),
            ),
            # Report của topic/SKU khác (sai phạm vi)
            RevalidationContext(
                tenant_id=plan.tenant_id,
                session_id=plan.session_id,
                plan_id=plan.plan_id,
                plan_revision=plan.plan_revision,
                current_attempted_turn_index=2,
                current_snapshot_versions_by_sku=(
                    ("SKU-HONEY-01", SnapshotVersions(knowledge_version=11, ocop_version=3, rights_version=5)),
                ),
                conflict_reports=(
                    _make_conflict_report(plan, topic_id="t-2", overall_status=ConflictStatus.NO_CONFLICT),
                ),
            ),
            # Report mang UNCERTAIN_AMBIGUOUS
            RevalidationContext(
                tenant_id=plan.tenant_id,
                session_id=plan.session_id,
                plan_id=plan.plan_id,
                plan_revision=plan.plan_revision,
                current_attempted_turn_index=2,
                current_snapshot_versions_by_sku=(
                    ("SKU-HONEY-01", SnapshotVersions(knowledge_version=11, ocop_version=3, rights_version=5)),
                ),
                conflict_reports=(
                    _make_conflict_report(
                        plan,
                        topic_id="t-1",
                        overall_status=ConflictStatus.UNCERTAIN_AMBIGUOUS,
                        findings=(_make_finding(plan, "ecf-amb", status=ConflictStatus.UNCERTAIN_AMBIGUOUS),),
                    ),
                ),
            ),
        ):
            reg_stay = _register_conflict()
            out_stay = reg_stay.revalidate(ctx)
            assert _block_key(plan, "t-1") not in out_stay.fully_unblocked_keys
            assert "t-1" in reg_stay.active_blocked_ids("SKU-HONEY-01")

    def test_multiple_independent_findings_partial_resolution_retains_unresolved(self) -> None:
        plan = _make_plan()
        ver1 = SnapshotVersions(knowledge_version=10, ocop_version=3, rights_version=5)
        ver2 = SnapshotVersions(knowledge_version=11, ocop_version=3, rights_version=5)
        verified_expiry_still_conflicting = _make_verified_conflict_reval(
            plan,
            ver2,
            topic_id="t-1",
            extra_conflict_chunk_content="Hạn sử dụng 12 tháng kể từ ngày đóng chai.",
        )
        assert verified_expiry_still_conflicting.report.overall_status == ConflictStatus.CONFIRMED_CONFLICT
        expiry_fid = verified_expiry_still_conflicting.report.findings[0].finding_id

        reg = BlockedTopicRegistry(plan)
        reg.register_block(
            TopicBlockRequest(
                block_key=_block_key(plan, "t-1"),
                reason=TopicBlockReason.CONTRADICTORY_EVIDENCE,
                blocked_at_turn_index=1,
                details="Mâu thuẫn 1 (giá).",
                snapshot_versions=ver1,
                conflict_findings=(
                    ConflictFindingReference(
                        finding_id="ecf-price-1",
                        snapshot_versions=ver1,
                        severity=ConflictSeverity.TOPIC_LEVEL,
                    ),
                ),
            )
        )
        reg.register_block(
            TopicBlockRequest(
                block_key=_block_key(plan, "t-1"),
                reason=TopicBlockReason.CONTRADICTORY_EVIDENCE,
                blocked_at_turn_index=2,
                details="Mâu thuẫn 2 (HSD).",
                snapshot_versions=ver1,
                conflict_findings=(
                    ConflictFindingReference(
                        finding_id=expiry_fid,
                        snapshot_versions=ver1,
                        severity=ConflictSeverity.TOPIC_LEVEL,
                    ),
                ),
            )
        )
        # Bump kv=11 chỉ giải quyết ecf-price-1; expiry_fid vẫn còn trong bằng chứng T03 mới.
        out = reg.revalidate(
            RevalidationContext(
                tenant_id=plan.tenant_id,
                session_id=plan.session_id,
                plan_id=plan.plan_id,
                plan_revision=plan.plan_revision,
                current_attempted_turn_index=3,
                current_snapshot_versions_by_sku=(("SKU-HONEY-01", ver2),),
                verified_conflict_reports=(verified_expiry_still_conflicting,),
            )
        )
        assert "t-1" in reg.active_blocked_ids("SKU-HONEY-01")
        assert _block_key(plan, "t-1") not in out.fully_unblocked_keys
        entry = reg.to_ledger_snapshot().entries[0]
        remaining_fids = {f.finding_id for f in entry.causes[0].conflict_findings}
        assert remaining_fids == {expiry_fid}

    def test_owner_action_required_unblocks_only_when_version_advances_and_eligible(self) -> None:
        plan = _make_plan()
        ver1 = SnapshotVersions(knowledge_version=10, ocop_version=3, rights_version=5)
        reg = BlockedTopicRegistry(plan)
        reg.register_block(
            TopicBlockRequest(
                block_key=_block_key(plan, "t-1"),
                reason=TopicBlockReason.OWNER_ACTION_REQUIRED,
                blocked_at_turn_index=1,
                details="Thiếu chứng nhận OCOP/quyền.",
                snapshot_versions=ver1,
            )
        )
        # Cùng version dù sku_eligibility=True không tự gỡ chặn.
        reg.revalidate(
            RevalidationContext(
                tenant_id=plan.tenant_id,
                session_id=plan.session_id,
                plan_id=plan.plan_id,
                plan_revision=plan.plan_revision,
                current_attempted_turn_index=2,
                current_snapshot_versions_by_sku=(("SKU-HONEY-01", ver1),),
                sku_eligibility_by_sku=(("SKU-HONEY-01", True),),
            )
        )
        assert "t-1" in reg.active_blocked_ids("SKU-HONEY-01")

        # Rights-only bump (10,3,5)->(10,3,6) với sku_eligibility=True -> gỡ chặn.
        ver_rights_bump = SnapshotVersions(knowledge_version=10, ocop_version=3, rights_version=6)
        out_ok = reg.revalidate(
            RevalidationContext(
                tenant_id=plan.tenant_id,
                session_id=plan.session_id,
                plan_id=plan.plan_id,
                plan_revision=plan.plan_revision,
                current_attempted_turn_index=3,
                current_snapshot_versions_by_sku=(("SKU-HONEY-01", ver_rights_bump),),
                sku_eligibility_by_sku=(("SKU-HONEY-01", True),),
            )
        )
        assert _block_key(plan, "t-1") in out_ok.fully_unblocked_keys


# ===========================================================================
# GB-REV-05: Completion Authority & Lossless Block Lifecycle
# ===========================================================================


class TestGBRev05CompletionAuthorityAndLosslessLifecycle:
    """Kiểm thử bất biến `blocked != completed`, di trú revision và bảo toàn đa nguyên nhân."""

    @pytest.mark.parametrize(
        "gov_reason",
        [
            TopicBlockReason.OWNER_ACTION_REQUIRED,
            TopicBlockReason.POLICY_PROHIBITED,
            TopicBlockReason.CONTRADICTORY_EVIDENCE,
        ],
    )
    def test_arbitrary_completed_topic_ids_cannot_silently_evict_governance_block(
        self, gov_reason: TopicBlockReason
    ) -> None:
        plan = _make_plan()
        reg = BlockedTopicRegistry(plan)
        ver1 = SnapshotVersions(knowledge_version=1, ocop_version=1, rights_version=1)
        reg.register_block(
            TopicBlockRequest(
                block_key=_block_key(plan, "t-1"),
                reason=gov_reason,
                blocked_at_turn_index=1,
                details=f"Chặn quản trị {gov_reason.value}.",
                snapshot_versions=ver1,
            )
        )
        # Kẻ gọi cố truyền completed_topic_ids={"t-1"} để xóa lén block quản trị.
        with pytest.raises(ValueError):
            reg.revalidate(
                RevalidationContext(
                    tenant_id=plan.tenant_id,
                    session_id=plan.session_id,
                    plan_id=plan.plan_id,
                    plan_revision=plan.plan_revision,
                    current_attempted_turn_index=2,
                ),
                completed_topic_ids=frozenset({"t-1"}),
            )
        assert "t-1" in reg.active_blocked_ids("SKU-HONEY-01")

        # Và ở chiều ngược lại: topic đã completed trước thì không thể ghi đè thành blocked.
        reg2 = BlockedTopicRegistry(plan)
        mut = reg2.register_block(
            TopicBlockRequest(
                block_key=_block_key(plan, "t-2"),
                reason=gov_reason,
                blocked_at_turn_index=1,
                details="Thử chặn topic đã hoàn tất.",
                snapshot_versions=ver1,
            ),
            completed_topic_ids=frozenset({"t-2"}),
        )
        assert mut.applied is False
        assert mut.rejected_already_completed is True
        assert "t-2" not in reg2.active_blocked_ids("SKU-HONEY-01")

    def test_removed_topic_and_reused_topic_id_with_changed_content_or_sku_on_migration(self) -> None:
        plan_v1 = _make_plan(plan_revision=1)
        reg = BlockedTopicRegistry(plan_v1)
        ver1 = SnapshotVersions(knowledge_version=1, ocop_version=1, rights_version=1)
        for tid in ("t-removed", "t-reused-content", "t-same"):
            pass
        plan_v1 = _make_plan(
            plan_revision=1,
            arcs=[
                StoryArc(
                    arc_id="arc-1",
                    position=1,
                    title="Arc 1",
                    sku_id="SKU-HONEY-01",
                    target_duration_sec=240,
                    topics=[
                        _make_topic("t-removed"),
                        _make_topic("t-reused-content", title="Nội dung cũ bị cấm"),
                        _make_topic("t-same", title="Nội dung giữ nguyên"),
                    ],
                )
            ],
        )
        reg = BlockedTopicRegistry(plan_v1)
        for tid in ("t-removed", "t-reused-content", "t-same"):
            reg.register_block(
                TopicBlockRequest(
                    block_key=_block_key(plan_v1, tid),
                    reason=TopicBlockReason.CONTRADICTORY_EVIDENCE,
                    blocked_at_turn_index=1,
                    details=f"Block {tid}",
                    snapshot_versions=ver1,
                )
            )

        plan_v2 = _make_plan(
            plan_revision=2,
            arcs=[
                StoryArc(
                    arc_id="arc-1",
                    position=1,
                    title="Arc 1",
                    sku_id="SKU-HONEY-01",
                    target_duration_sec=240,
                    topics=[
                        # t-removed bị xóa; t-reused-content đổi nội dung; t-same giữ nguyên.
                        _make_topic("t-reused-content", title="Nội dung mới đã làm sạch hoàn toàn"),
                        _make_topic("t-same", title="Nội dung giữ nguyên"),
                    ],
                )
            ],
        )
        mig = reg.migrate_to_plan_revision(plan_v2)
        retired_tids = {e.block_key.topic_id for e in mig.retired_entries}
        active_v2_tids = reg.active_blocked_ids("SKU-HONEY-01")
        assert "t-removed" in retired_tids
        assert "t-reused-content" in retired_tids
        assert "t-reused-content" not in active_v2_tids
        assert "t-same" in active_v2_tids

    def test_conflicting_plan_revisions_and_caller_is_mandatory_tamper(self) -> None:
        plan_v2 = _make_plan(plan_revision=2)
        reg = BlockedTopicRegistry(plan_v2)
        # Không thể di trú lùi hoặc cùng revision.
        with pytest.raises(ValueError):
            reg.migrate_to_plan_revision(_make_plan(plan_revision=1))
        with pytest.raises(ValueError):
            reg.migrate_to_plan_revision(_make_plan(plan_revision=2))

        # Caller gửi caller_is_mandatory_hint=False cho topic thực sự is_mandatory=True trong StoryPlan.
        mut = reg.register_block(
            TopicBlockRequest(
                block_key=_block_key(plan_v2, "t-1"),
                reason=TopicBlockReason.POLICY_PROHIBITED,
                blocked_at_turn_index=1,
                details="Cấm nội dung.",
                caller_is_mandatory_hint=False,
            )
        )
        assert mut.entry is not None
        assert mut.entry.is_mandatory is True

    def test_primary_clears_while_secondary_remains_and_json_roundtrip_preserves_secondary(self) -> None:
        plan = _make_plan()
        reg = BlockedTopicRegistry(plan)
        ver1 = SnapshotVersions(knowledge_version=1, ocop_version=1, rights_version=1)
        # Ghi nhận nguyên nhân chính OWNER_ACTION_REQUIRED (prio 5) và thứ cấp CONTRADICTORY_EVIDENCE (prio 3).
        reg.register_block(
            TopicBlockRequest(
                block_key=_block_key(plan, "t-1"),
                reason=TopicBlockReason.OWNER_ACTION_REQUIRED,
                blocked_at_turn_index=1,
                details="Chờ owner.",
                snapshot_versions=ver1,
            )
        )
        snap_before = reg.to_canonical_snapshot()
        mut2 = reg.register_block(
            TopicBlockRequest(
                block_key=_block_key(plan, "t-1"),
                reason=TopicBlockReason.CONTRADICTORY_EVIDENCE,
                blocked_at_turn_index=2,
                details="Mâu thuẫn giá.",
                snapshot_versions=ver1,
            )
        )
        # Canonical projection không đổi primary reason nhưng ledger giữ đủ cả 2 nguyên nhân qua JSON round-trip.
        assert mut2.canonical_snapshot.entries[0].reason == TopicBlockReason.OWNER_ACTION_REQUIRED
        assert snap_before.entries[0].reason == TopicBlockReason.OWNER_ACTION_REQUIRED

        ledger_json = reg.to_ledger_snapshot().model_dump_json()
        restored_ledger = BlockedTopicLedgerSnapshot.model_validate_json(ledger_json)
        restored_reg = BlockedTopicRegistry.from_ledger_snapshot(plan, restored_ledger)
        assert restored_reg.to_ledger_snapshot().entries[0].all_reasons() == (
            TopicBlockReason.OWNER_ACTION_REQUIRED,
            TopicBlockReason.CONTRADICTORY_EVIDENCE,
        )

        # Trường hợp A: Primary (OWNER_ACTION_REQUIRED) được gỡ khi ov bump -> secondary CONTRADICTORY_EVIDENCE lộ ra làm primary!
        ver_ov_bump = SnapshotVersions(knowledge_version=1, ocop_version=2, rights_version=1)
        out_a = restored_reg.revalidate(
            RevalidationContext(
                tenant_id=plan.tenant_id,
                session_id=plan.session_id,
                plan_id=plan.plan_id,
                plan_revision=plan.plan_revision,
                current_attempted_turn_index=3,
                current_snapshot_versions_by_sku=(("SKU-HONEY-01", ver_ov_bump),),
                sku_eligibility_by_sku=(("SKU-HONEY-01", True),),
                conflict_reports=(
                    _make_conflict_report(
                        plan,
                        topic_id="t-1",
                        overall_status=ConflictStatus.CONFIRMED_CONFLICT,
                        findings=(_make_finding(plan, "ecf-still-there"),),
                    ),
                ),
            )
        )
        assert "t-1" in restored_reg.active_blocked_ids("SKU-HONEY-01")
        assert restored_reg.to_canonical_snapshot().entries[0].reason == TopicBlockReason.CONTRADICTORY_EVIDENCE
        assert _block_key(plan, "t-1") not in out_a.fully_unblocked_keys

        # Trường hợp B: Tạo registry mới với POLICY_PROHIBITED + CONTRADICTORY_EVIDENCE; xóa secondary, primary giữ nguyên.
        reg_b = BlockedTopicRegistry(plan)
        reg_b.register_block(
            TopicBlockRequest(
                block_key=_block_key(plan, "t-1"),
                reason=TopicBlockReason.POLICY_PROHIBITED,
                blocked_at_turn_index=1,
                details="Chính sách cấm.",
            )
        )
        reg_b.register_block(
            TopicBlockRequest(
                block_key=_block_key(plan, "t-1"),
                reason=TopicBlockReason.CONTRADICTORY_EVIDENCE,
                blocked_at_turn_index=2,
                details="Mâu thuẫn giá.",
                snapshot_versions=ver1,
            )
        )
        ver_kv_bump = SnapshotVersions(knowledge_version=2, ocop_version=1, rights_version=1)
        reg_b.revalidate(
            RevalidationContext(
                tenant_id=plan.tenant_id,
                session_id=plan.session_id,
                plan_id=plan.plan_id,
                plan_revision=plan.plan_revision,
                current_attempted_turn_index=3,
                current_snapshot_versions_by_sku=(("SKU-HONEY-01", ver_kv_bump),),
                verified_conflict_reports=(_make_verified_conflict_reval(plan, ver_kv_bump, topic_id="t-1"),),
            )
        )
        assert restored_reg is not reg_b
        assert reg_b.to_ledger_snapshot().entries[0].all_reasons() == (TopicBlockReason.POLICY_PROHIBITED,)
        assert reg_b.to_canonical_snapshot().entries[0].reason == TopicBlockReason.POLICY_PROHIBITED


# ===========================================================================
# GB-REV-06: ACK Provenance, Index Domains & Restore
# ===========================================================================


class TestGBRev06AckProvenanceIndexDomainsAndRestore:
    """Kiểm thử provenance ACK, phân tách 2 domain chỉ số và biên chính xác cửa sổ `W`."""

    def test_mismatched_ack_and_apply_result_rejected(self) -> None:
        plan = _make_plan()
        tracker = AckGroundedProgressTracker(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            session_epoch=1,
            window_size=5,
        )
        ack_a, _ = _make_ack_pair(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            session_epoch=1,
            plan_id=plan.plan_id,
            plan_revision=1,
            turn_id="turn-A",
            event_id="ev-A",
            candidate_id="cand-A",
            topic_id="t-1",
        )
        _, apply_b = _make_ack_pair(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            session_epoch=1,
            plan_id=plan.plan_id,
            plan_revision=1,
            turn_id="turn-B",
            event_id="ev-B",
            candidate_id="cand-B",
            topic_id="t-2",
        )
        # Ghép chéo ACK A với ApplyResult B.
        with pytest.raises(ValueError):
            tracker.record_applied_ack(ack_a, apply_b, attempted_turn_index=0)

        # Sai candidate_id giữa event và ack.
        bad_ack = PlaybackAckResult.model_construct(
            outcome=PlaybackOutcomeStatus.COMPLETED,
            event=ack_a.event,
            turn_id="turn-A",
            candidate_id="cand-OTHER",
            plan_revision=1,
            auto_replay_permitted=False,
            failure_reason=None,
        )
        _, apply_a = _make_ack_pair(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            session_epoch=1,
            plan_id=plan.plan_id,
            plan_revision=1,
            turn_id="turn-A",
            event_id="ev-A",
            candidate_id="cand-A",
            topic_id="t-1",
        )
        with pytest.raises(ValueError):
            tracker.record_applied_ack(bad_ack, apply_a, attempted_turn_index=0)

        # Sai tenant / session / stale epoch.
        ack_foreign, apply_foreign = _make_ack_pair(
            tenant_id="tenant-OTHER",
            session_id=plan.session_id,
            session_epoch=1,
            plan_id=plan.plan_id,
            plan_revision=1,
            turn_id="turn-F",
            event_id="ev-F",
            candidate_id="cand-F",
            topic_id="t-1",
        )
        with pytest.raises(ValueError):
            tracker.record_applied_ack(ack_foreign, apply_foreign, attempted_turn_index=0)

        ack_stale_ep, apply_stale_ep = _make_ack_pair(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            session_epoch=2,
            plan_id=plan.plan_id,
            plan_revision=1,
            turn_id="turn-E",
            event_id="ev-E",
            candidate_id="cand-E",
            topic_id="t-1",
        )
        with pytest.raises(ValueError):
            tracker.record_applied_ack(ack_stale_ep, apply_stale_ep, attempted_turn_index=0)

    def test_duplicate_event_or_turn_non_completed_and_restore_replay_rejected(self) -> None:
        plan = _make_plan()
        tracker = AckGroundedProgressTracker(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            session_epoch=1,
            window_size=3,
        )
        ack1, apply1 = _make_ack_pair(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            session_epoch=1,
            plan_id=plan.plan_id,
            plan_revision=1,
            turn_id="turn-1",
            event_id="ev-1",
            candidate_id="cand-1",
            topic_id="t-1",
        )
        assert tracker.record_applied_ack(ack1, apply1, attempted_turn_index=0) is not None

        # Trùng playback_event_id: từ chối hoặc trả None và tuyệt đối không tăng total_completed_playbacks.
        try:
            dup_res = tracker.record_applied_ack(ack1, apply1, attempted_turn_index=1)
        except ValueError:
            dup_res = None
        assert dup_res is None
        assert tracker.to_snapshot().total_completed_playbacks == 1

        # Cùng turn_id nhưng khác playback_event_id.
        ack_dup_turn, apply_dup_turn = _make_ack_pair(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            session_epoch=1,
            plan_id=plan.plan_id,
            plan_revision=1,
            turn_id="turn-1",
            event_id="ev-1-dup",
            candidate_id="cand-1",
            topic_id="t-1",
        )
        with pytest.raises(ValueError):
            tracker.record_applied_ack(ack_dup_turn, apply_dup_turn, attempted_turn_index=1)

        # FAILED / UNKNOWN / applied=False / unplayed fallback không làm tăng bộ đếm.
        for idx, (outcome, applied, status) in enumerate(
            [
                (PlaybackOutcomeStatus.FAILED, False, AckApplyStatus.IGNORED_NON_COMPLETED),
                (PlaybackOutcomeStatus.UNKNOWN, False, AckApplyStatus.IGNORED_NON_COMPLETED),
                (PlaybackOutcomeStatus.COMPLETED, False, AckApplyStatus.REJECTED_DUPLICATE),
            ],
            start=2,
        ):
            ack_bad, apply_bad = _make_ack_pair(
                tenant_id=plan.tenant_id,
                session_id=plan.session_id,
                session_epoch=1,
                plan_id=plan.plan_id,
                plan_revision=1,
                turn_id=f"turn-bad-{idx}",
                event_id=f"ev-bad-{idx}",
                candidate_id=f"cand-bad-{idx}",
                topic_id="t-2",
                outcome=outcome,
                applied=applied,
                apply_status=status,
            )
            assert tracker.record_applied_ack(ack_bad, apply_bad, attempted_turn_index=idx) is None
        assert tracker.to_snapshot().total_completed_playbacks == 1

        # Applied fallback/bridge hợp lệ ĐƯỢC phép tịnh tiến bộ đếm.
        ack_fb, apply_fb = _make_ack_pair(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            session_epoch=1,
            plan_id=plan.plan_id,
            plan_revision=1,
            turn_id="turn-fb",
            event_id="ev-fb",
            candidate_id="cand-fb",
            topic_id="t-2",
            played_history_count=2,
        )
        rec_fb = tracker.record_applied_ack(
            ack_fb,
            apply_fb,
            attempted_turn_index=5,
            is_fallback_or_bridge=True,
        )
        assert rec_fb is not None
        assert rec_fb.is_fallback_or_bridge is True
        assert tracker.to_snapshot().total_completed_playbacks == 2

        # Restore qua JSON round-trip sau đó phát lại ACK cũ -> không tăng tiến độ / từ chối replay.
        snap_json = tracker.to_snapshot().model_dump_json()
        restored_snap = AckGroundedHistorySnapshot.model_validate_json(snap_json)
        restored_tracker = AckGroundedProgressTracker.from_snapshot(restored_snap)
        count_before_replay = restored_tracker.to_snapshot().total_completed_playbacks
        try:
            replay_res = restored_tracker.record_applied_ack(ack1, apply1, attempted_turn_index=6)
        except ValueError:
            replay_res = None
        assert replay_res is None
        assert restored_tracker.to_snapshot().total_completed_playbacks == count_before_replay

    def test_truncated_history_tampered_count_and_exact_window_boundary(self) -> None:
        plan = _make_plan()
        W = 3
        tracker = AckGroundedProgressTracker(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            session_epoch=1,
            window_size=W,
        )
        # Ghi nhận playback_seq = 0 cho t-1.
        _record_completed_playbacks(tracker, plan, ["t-1"], start_turn_index=0)
        reg = BlockedTopicRegistry(plan)
        reg.register_block(
            TopicBlockRequest(
                block_key=_block_key(plan, "t-1"),
                reason=TopicBlockReason.NOVELTY_EXHAUSTED_OR_REPETITION,
                blocked_at_turn_index=0,
                details="Trùng lặp trong cửa sổ W=3.",
                blocking_playback_seq_indices=(0,),
                ack_history=tracker.to_snapshot(),
            )
        )

        # Thực hiện 10 lượt thất bại không làm trượt cửa sổ.
        for fail_idx in range(1, 11):
            ack_f, apply_f = _make_ack_pair(
                tenant_id=plan.tenant_id,
                session_id=plan.session_id,
                session_epoch=1,
                plan_id=plan.plan_id,
                plan_revision=1,
                turn_id=f"turn-f-{fail_idx}",
                event_id=f"ev-f-{fail_idx}",
                candidate_id=f"cand-f-{fail_idx}",
                topic_id="t-2",
                outcome=PlaybackOutcomeStatus.FAILED,
                applied=False,
                apply_status=AckApplyStatus.IGNORED_NON_COMPLETED,
            )
            tracker.record_applied_ack(ack_f, apply_f, attempted_turn_index=fail_idx)

        # Tổng đã phát thành công vẫn là 1; t-1 vẫn bị chặn.
        reg.revalidate(
            RevalidationContext(
                tenant_id=plan.tenant_id,
                session_id=plan.session_id,
                plan_id=plan.plan_id,
                plan_revision=plan.plan_revision,
                current_attempted_turn_index=10,
                ack_history=tracker.to_snapshot(),
            )
        )
        assert "t-1" in reg.active_blocked_ids("SKU-HONEY-01")

        # Tiến tới N = 3 (N - blocking_seq = 3 - 0 = 3 == W): VẪN BỊ CHẶN!
        _record_completed_playbacks(tracker, plan, ["t-2", "t-3"], start_turn_index=11)
        snap_w = tracker.to_snapshot()
        assert snap_w.total_completed_playbacks == 3
        assert snap_w.has_playback_seq_exited_window(0) is False
        out_w = reg.revalidate(
            RevalidationContext(
                tenant_id=plan.tenant_id,
                session_id=plan.session_id,
                plan_id=plan.plan_id,
                plan_revision=plan.plan_revision,
                current_attempted_turn_index=13,
                ack_history=snap_w,
            )
        )
        assert "t-1" in reg.active_blocked_ids("SKU-HONEY-01")
        assert out_w.remaining_playbacks_until_window_exit == 1

        # Tiến tới N = 4 (N - blocking_seq = 4 - 0 = 4 == W + 1 > W): PHẢI GỠ CHẶN!
        _record_completed_playbacks(tracker, plan, ["t-4"], start_turn_index=14)
        snap_w1 = tracker.to_snapshot()
        assert snap_w1.total_completed_playbacks == 4
        assert snap_w1.has_playback_seq_exited_window(0) is True
        out_w1 = reg.revalidate(
            RevalidationContext(
                tenant_id=plan.tenant_id,
                session_id=plan.session_id,
                plan_id=plan.plan_id,
                plan_revision=plan.plan_revision,
                current_attempted_turn_index=15,
                ack_history=snap_w1,
            )
        )
        assert _block_key(plan, "t-1") in out_w1.fully_unblocked_keys
        assert "t-1" not in reg.active_blocked_ids("SKU-HONEY-01")

        # Thêm 4 lượt nữa (N=8 > W=3): recent_records giữ tối đa W, total_completed_playbacks == 8.
        _record_completed_playbacks(tracker, plan, ["t-2", "t-3", "t-4", "t-5"], start_turn_index=16)
        snap_trunc = tracker.to_snapshot()
        assert snap_trunc.total_completed_playbacks == 8
        assert len(snap_trunc.recent_records) <= W
        assert len(snap_trunc.seen_playback_event_ids) == 8

        # Tamper total_completed_playbacks -> ValidationError.
        bad_dict = snap_trunc.model_dump()
        bad_dict["total_completed_playbacks"] = 99
        with pytest.raises(ValidationError):
            AckGroundedHistorySnapshot.model_validate(bad_dict)

        # Tất cả blocking_playback_seq_indices phải cùng thoát khỏi W mới được gỡ chặn.
        reg_multi = BlockedTopicRegistry(plan)
        reg_multi.register_block(
            TopicBlockRequest(
                block_key=_block_key(plan, "t-2"),
                reason=TopicBlockReason.NOVELTY_EXHAUSTED_OR_REPETITION,
                blocked_at_turn_index=20,
                details="Nhiều vị trí chặn.",
                blocking_playback_seq_indices=(2, 6),  # tại N=8: 8-2=6>3 nhưng 8-6=2<=3
                ack_history=snap_trunc,
            )
        )
        reg_multi.revalidate(
            RevalidationContext(
                tenant_id=plan.tenant_id,
                session_id=plan.session_id,
                plan_id=plan.plan_id,
                plan_revision=plan.plan_revision,
                current_attempted_turn_index=21,
                ack_history=snap_trunc,
            )
        )
        assert "t-2" in reg_multi.active_blocked_ids("SKU-HONEY-01")


# ===========================================================================
# GB-REV-08: Tactical Transition Identity & Budget Intent
# ===========================================================================


class TestGBRev08TacticalTransitionIdentityAndBudgetIntent:
    """Kiểm thử phân biệt tiến triển tự nhiên vs tactical, chính sách merchant và idempotency."""

    def test_natural_vs_tactical_and_cannot_bypass_r_or_policy(self) -> None:
        plan = _make_plan(replan_policy=_policy_full(max_replans=2, allow_defer_mandatory_within_sku=True))
        reg = BlockedTopicRegistry(plan)
        cp = _make_checkpoint(plan, next_topic_id="t-1")
        prop_hist = ProposalHistorySnapshot(
            tenant_id=plan.tenant_id, session_id=plan.session_id, plan_id=plan.plan_id
        )

        # Tiến triển tự nhiên: consume_replan_credit=False.
        nat_req = ReplanSelectionRequest(
            story_plan=plan,
            checkpoint=cp,
            active_sku_id="SKU-HONEY-01",
            turn_id="turn-1",
            attempted_turn_index=0,
            evaluated_at=_T0,
            ledger_snapshot=reg.to_ledger_snapshot(),
            proposal_history=prop_hist,
            budget_state=_make_budget_state(max_replans=2, replans_used=0),
            is_replan_attempt=False,
            transition_id="tr-nat-1",
        )
        nat_dec = BoundedReplanner.decide(nat_req)
        assert nat_dec.decision_kind == ReplanDecisionKind.CONTINUE_NATURAL
        assert nat_dec.accounting_intent is None or nat_dec.accounting_intent.consume_replan_credit is False

        # Chặn t-1 rồi gọi với is_replan_attempt=False khi chính sách KHÔNG cho phép replan (effective_R=0):
        # Không được phép lách R để nhảy sang t-2!
        plan_deny = _make_plan(replan_policy=ReplanFlexibilityPolicy())
        reg_deny = BlockedTopicRegistry(plan_deny)
        reg_deny.register_block(
            TopicBlockRequest(
                block_key=_block_key(plan_deny, "t-1"),
                reason=TopicBlockReason.POLICY_PROHIBITED,
                blocked_at_turn_index=0,
                details="Cấm.",
            )
        )
        bypass_req = ReplanSelectionRequest(
            story_plan=plan_deny,
            checkpoint=_make_checkpoint(plan_deny, next_topic_id="t-1"),
            active_sku_id="SKU-HONEY-01",
            turn_id="turn-2",
            attempted_turn_index=1,
            evaluated_at=_T0,
            ledger_snapshot=reg_deny.to_ledger_snapshot(),
            proposal_history=prop_hist,
            budget_state=_make_budget_state(max_replans=2, replans_used=0),
            is_replan_attempt=False,
            transition_id="tr-bypass-attempt",
        )
        bypass_dec = BoundedReplanner.decide(bypass_req)
        assert bypass_dec.decision_kind == ReplanDecisionKind.ESCALATE_L2_POLICY_DENIED
        assert bypass_dec.selected_topic is None

        # Explicit tactical khi policy từ chối -> ESCALATE_L2_POLICY_DENIED.
        tac_deny_dec = BoundedReplanner.decide(bypass_req.model_copy(update={"is_replan_attempt": True}))
        assert tac_deny_dec.decision_kind == ReplanDecisionKind.ESCALATE_L2_POLICY_DENIED

        # Exhausted replans_used == effective_R -> ESCALATE_L2_BUDGET_EXHAUSTED.
        reg.register_block(
            TopicBlockRequest(
                block_key=_block_key(plan, "t-1"),
                reason=TopicBlockReason.CONTRADICTORY_EVIDENCE,
                blocked_at_turn_index=0,
                details="Mâu thuẫn.",
                snapshot_versions=SnapshotVersions(knowledge_version=1, ocop_version=1, rights_version=1),
            )
        )
        exh_req = ReplanSelectionRequest(
            story_plan=plan,
            checkpoint=_make_checkpoint(plan, next_topic_id="t-1"),
            active_sku_id="SKU-HONEY-01",
            turn_id="turn-3",
            attempted_turn_index=2,
            evaluated_at=_T0,
            ledger_snapshot=reg.to_ledger_snapshot(),
            proposal_history=prop_hist,
            budget_state=_make_budget_state(max_replans=2, replans_used=2),
            is_replan_attempt=True,
            transition_id="tr-exhausted",
        )
        exh_dec = BoundedReplanner.decide(exh_req)
        assert exh_dec.decision_kind == ReplanDecisionKind.ESCALATE_L2_BUDGET_EXHAUSTED

    def test_merchant_policy_combinations_immutability_and_no_premature_degradation(self) -> None:
        prop_hist_base = ProposalHistorySnapshot(tenant_id="tenant-r1", session_id="sess-r1", plan_id="plan-r1")

        # 1. allow_reorder_within_arc=True, allow_cross_arc_same_sku=False, allow_defer_mandatory_within_sku=True:
        # không nhảy sang arc-2 và không lấp bằng optional t-3.
        plan_within = _make_plan(
            replan_policy=_policy_full(
                allow_reorder_within_arc=True,
                allow_cross_arc_same_sku=False,
                allow_defer_mandatory_within_sku=True,
                allow_optional_fill_when_mandatory_blocked=False,
            )
        )
        reg_within = BlockedTopicRegistry(plan_within)
        for tid in ("t-1", "t-2"):
            reg_within.register_block(
                TopicBlockRequest(
                    block_key=_block_key(plan_within, tid),
                    reason=TopicBlockReason.POLICY_PROHIBITED,
                    blocked_at_turn_index=0,
                    details="Cấm.",
                )
            )
        dec_within = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=plan_within,
                checkpoint=_make_checkpoint(plan_within, current_arc_id="arc-1", next_topic_id="t-1"),
                active_sku_id="SKU-HONEY-01",
                turn_id="t-within",
                attempted_turn_index=1,
                evaluated_at=_T0,
                ledger_snapshot=reg_within.to_ledger_snapshot(),
                proposal_history=prop_hist_base,
                budget_state=_make_budget_state(),
                is_replan_attempt=True,
                transition_id="tr-within",
            )
        )
        # Không thể nhảy sang t-4 (arc-2) và không thể lấp bằng t-3 (optional).
        assert dec_within.decision_kind in {
            ReplanDecisionKind.ESCALATE_L2_POLICY_DENIED,
            ReplanDecisionKind.ESCALATE_L2_NO_L1_ALTERNATIVE,
        }
        assert dec_within.selected_topic is None

        # 2. allow_optional_fill_when_mandatory_blocked=True cho phép lấp tạm bằng t-3.
        plan_opt = _make_plan(
            replan_policy=_policy_full(
                allow_reorder_within_arc=True,
                allow_cross_arc_same_sku=False,
                allow_defer_mandatory_within_sku=True,
                allow_optional_fill_when_mandatory_blocked=True,
            )
        )
        reg_opt = BlockedTopicRegistry(plan_opt)
        for tid in ("t-1", "t-2"):
            reg_opt.register_block(
                TopicBlockRequest(
                    block_key=_block_key(plan_opt, tid),
                    reason=TopicBlockReason.POLICY_PROHIBITED,
                    blocked_at_turn_index=0,
                    details="Cấm.",
                )
            )
        dec_opt = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=plan_opt,
                checkpoint=_make_checkpoint(plan_opt, current_arc_id="arc-1", next_topic_id="t-1"),
                active_sku_id="SKU-HONEY-01",
                turn_id="t-opt",
                attempted_turn_index=1,
                evaluated_at=_T0,
                ledger_snapshot=reg_opt.to_ledger_snapshot(),
                proposal_history=prop_hist_base,
                budget_state=_make_budget_state(),
                is_replan_attempt=True,
                transition_id="tr-opt",
            )
        )
        assert dec_opt.decision_kind == ReplanDecisionKind.L1_TACTICAL_REPLAN
        assert dec_opt.selected_topic is not None
        assert dec_opt.selected_topic.topic_id == "t-3"

        # 3. allow_cross_arc_same_sku=True cho phép nhảy từ arc-1 sang t-4 ở arc-2;
        # đồng thời xác nhận allow_defer_mandatory_within_sku=False bị từ chối khi hoãn topic bắt buộc.
        plan_no_defer = _make_plan(
            replan_policy=_policy_full(
                allow_reorder_within_arc=False,
                allow_cross_arc_same_sku=True,
                allow_defer_mandatory_within_sku=False,
                allow_optional_fill_when_mandatory_blocked=False,
            )
        )
        reg_no_defer = BlockedTopicRegistry(plan_no_defer)
        reg_no_defer.register_block(
            TopicBlockRequest(
                block_key=_block_key(plan_no_defer, "t-1"),
                reason=TopicBlockReason.POLICY_PROHIBITED,
                blocked_at_turn_index=0,
                details="Cấm.",
            )
        )
        dec_no_defer = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=plan_no_defer,
                checkpoint=_make_checkpoint(plan_no_defer, current_arc_id="arc-1", next_topic_id="t-1"),
                active_sku_id="SKU-HONEY-01",
                turn_id="t-no-defer",
                attempted_turn_index=1,
                evaluated_at=_T0,
                ledger_snapshot=reg_no_defer.to_ledger_snapshot(),
                proposal_history=prop_hist_base,
                budget_state=_make_budget_state(),
                is_replan_attempt=True,
                transition_id="tr-no-defer",
            )
        )
        assert dec_no_defer.decision_kind == ReplanDecisionKind.ESCALATE_L2_POLICY_DENIED

        plan_cross = _make_plan(
            replan_policy=_policy_full(
                allow_reorder_within_arc=False,
                allow_cross_arc_same_sku=True,
                allow_defer_mandatory_within_sku=True,
                allow_optional_fill_when_mandatory_blocked=False,
            )
        )
        reg_cross = BlockedTopicRegistry(plan_cross)
        reg_cross.register_block(
            TopicBlockRequest(
                block_key=_block_key(plan_cross, "t-1"),
                reason=TopicBlockReason.POLICY_PROHIBITED,
                blocked_at_turn_index=0,
                details="Cấm.",
            )
        )
        req_cross = ReplanSelectionRequest(
            story_plan=plan_cross,
            checkpoint=_make_checkpoint(plan_cross, current_arc_id="arc-1", next_topic_id="t-1"),
            active_sku_id="SKU-HONEY-01",
            turn_id="t-cross",
            attempted_turn_index=1,
            evaluated_at=_T0,
            ledger_snapshot=reg_cross.to_ledger_snapshot(),
            proposal_history=prop_hist_base,
            budget_state=_make_budget_state(),
            is_replan_attempt=True,
            transition_id="tr-cross",
        )
        snapshot_req_before = copy.deepcopy(req_cross.model_dump())
        dec_cross = BoundedReplanner.decide(req_cross)
        assert dec_cross.decision_kind == ReplanDecisionKind.L1_TACTICAL_REPLAN
        assert dec_cross.selected_arc_id == "arc-2"
        assert dec_cross.selected_topic is not None and dec_cross.selected_topic.topic_id == "t-4"
        # Không đột biến đầu vào và không phát tín hiệu áp dụng sớm.
        assert req_cross.model_dump() == snapshot_req_before
        for sig in dec_cross.degradation_signals:
            assert sig.degradation_type not in {
                DegradationType.REPLAN_L1_APPLIED,
                DegradationType.FALLBACK_USED,
                DegradationType.TRANSIENT_RECOVERED,
            }

    def test_idempotency_key_replay_same_turn_vs_different_turns_and_distinct_transitions(self) -> None:
        plan = _make_plan(replan_policy=_policy_full(max_replans=2, allow_defer_mandatory_within_sku=True))
        reg = BlockedTopicRegistry(plan)
        reg.register_block(
            TopicBlockRequest(
                block_key=_block_key(plan, "t-1"),
                reason=TopicBlockReason.POLICY_PROHIBITED,
                blocked_at_turn_index=0,
                details="Cấm t-1.",
            )
        )
        prop_hist = ProposalHistorySnapshot(tenant_id=plan.tenant_id, session_id=plan.session_id, plan_id=plan.plan_id)

        # Replay cùng transition_id trong cùng turn -> already_accounted=True, consume_replan_credit=False.
        req_replay = ReplanSelectionRequest(
            story_plan=plan,
            checkpoint=_make_checkpoint(plan, next_topic_id="t-1"),
            active_sku_id="SKU-HONEY-01",
            turn_id="turn-1",
            attempted_turn_index=1,
            evaluated_at=_T0,
            ledger_snapshot=reg.to_ledger_snapshot(),
            proposal_history=prop_hist,
            budget_state=_make_budget_state(max_replans=2, replans_used=1),
            is_replan_attempt=True,
            transition_id="turn1-tr-1",
            already_accounted_transition_ids=frozenset({"turn1-tr-1"}),
        )
        dec_replay = BoundedReplanner.decide(req_replay)
        assert dec_replay.decision_kind == ReplanDecisionKind.L1_TACTICAL_REPLAN
        assert dec_replay.accounting_intent is not None
        assert dec_replay.accounting_intent.already_accounted is True
        assert dec_replay.accounting_intent.consume_replan_credit is False

        # Cùng cặp chủ đề (t-1 -> t-2) ở turn khác với transition_id mới -> vẫn tính credit R!
        req_new_turn = ReplanSelectionRequest(
            story_plan=plan,
            checkpoint=_make_checkpoint(plan, next_topic_id="t-1"),
            active_sku_id="SKU-HONEY-01",
            turn_id="turn-2",
            attempted_turn_index=2,
            evaluated_at=_T0,
            ledger_snapshot=reg.to_ledger_snapshot(),
            proposal_history=prop_hist,
            budget_state=_make_budget_state(max_replans=2, replans_used=0),
            is_replan_attempt=True,
            transition_id="turn2-tr-1",
            already_accounted_transition_ids=frozenset({"turn1-tr-1"}),
        )
        dec_new_turn = BoundedReplanner.decide(req_new_turn)
        assert dec_new_turn.accounting_intent is not None
        assert dec_new_turn.accounting_intent.already_accounted is False
        assert dec_new_turn.accounting_intent.consume_replan_credit is True

        # Hai transition_id khác nhau trong cùng một turn đều tiêu thụ credit R.
        req_same_turn_second = ReplanSelectionRequest(
            story_plan=plan,
            checkpoint=_make_checkpoint(plan, next_topic_id="t-1"),
            active_sku_id="SKU-HONEY-01",
            turn_id="turn-1",
            attempted_turn_index=1,
            evaluated_at=_T0,
            ledger_snapshot=reg.to_ledger_snapshot(),
            proposal_history=prop_hist,
            budget_state=_make_budget_state(max_replans=2, replans_used=1),
            is_replan_attempt=True,
            transition_id="turn1-tr-2",
            already_accounted_transition_ids=frozenset({"turn1-tr-1"}),
        )
        dec_second = BoundedReplanner.decide(req_same_turn_second)
        assert dec_second.accounting_intent is not None
        assert dec_second.accounting_intent.consume_replan_credit is True


# ===========================================================================
# GB-REV-09: Cross-Process Proposal Restoration (Mandatory Real Subprocess)
# ===========================================================================


class TestGBRev09CrossProcessProposalRestoration:
    """Kiểm thử khôi phục `ProposalHistorySnapshot` xuyên tiến trình với `PYTHONHASHSEED` khác nhau."""

    def test_cross_process_subprocess_restore_different_pythonhashseed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir_str:
            state_file = Path(tmp_dir_str) / "cross_process_proposal_history.json"
            self._run_cross_process_subprocess_restore(state_file)

    def _run_cross_process_subprocess_restore(self, state_file: Path) -> None:
        script_a = """
import json
from datetime import datetime, timezone
from pathlib import Path
from p06.planning.blocked_topic_registry import BlockedTopicRegistry, TopicBlockRequest
from p06.planning.bounded_replanner import BoundedReplanner, ProposalHistorySnapshot, ReplanSelectionRequest
from p06.schemas.events import StoryCheckpoint
from p06.schemas.resilience import BlockKey, ReplanFlexibilityPolicy, TopicBlockReason, TurnBudgetConfig, TurnBudgetState
from p06.schemas.story import StoryArc, StoryPlan, StoryPlanApprovalStatus, StoryTopic

t0 = datetime(2026, 12, 3, 6, 0, 0, tzinfo=timezone.utc)
plan = StoryPlan(
    plan_id="plan-subproc",
    tenant_id="tenant-sub",
    session_id="sess-sub",
    plan_revision=1,
    approval_status=StoryPlanApprovalStatus.APPROVED,
    approved_by="owner-01",
    approved_at=t0,
    session_goal="Cross-process dedup",
    pinned_sku_ids=["SKU-HONEY-01"],
    knowledge_versions_by_sku={"SKU-HONEY-01": 1},
    replan_policy=ReplanFlexibilityPolicy(allow_tactical_replan=True, allow_reorder_within_arc=True, max_replans_per_turn=2),
    arcs=[StoryArc(arc_id="arc-1", position=1, title="Arc 1", sku_id="SKU-HONEY-01", target_duration_sec=180, topics=[
        StoryTopic(topic_id="t-m1", title="Topic 1", sku_id="SKU-HONEY-01", is_mandatory=True, fact_refs=["ev-1"], allowed_claim_ids=["clm-1"], talking_points=["P1"]),
        StoryTopic(topic_id="t-m2", title="Topic 2", sku_id="SKU-HONEY-01", is_mandatory=True, fact_refs=["ev-2"], allowed_claim_ids=["clm-2"], talking_points=["P2"]),
    ])],
)
reg = BlockedTopicRegistry(plan)
for tid in ("t-m1", "t-m2"):
    reg.register_block(TopicBlockRequest(
        block_key=BlockKey(tenant_id=plan.tenant_id, session_id=plan.session_id, plan_id=plan.plan_id, sku_id="SKU-HONEY-01", plan_revision=1, topic_id=tid),
        reason=TopicBlockReason.POLICY_PROHIBITED,
        blocked_at_turn_index=0,
        details=f"Cấm {tid}",
    ))
req = ReplanSelectionRequest(
    story_plan=plan,
    checkpoint=StoryCheckpoint(tenant_id=plan.tenant_id, session_id=plan.session_id, session_epoch=1, plan_id=plan.plan_id, plan_revision=1, active_sku_id="SKU-HONEY-01", current_arc_id="arc-1", next_topic_id="t-m1"),
    active_sku_id="SKU-HONEY-01",
    turn_id="turn-a",
    attempted_turn_index=1,
    evaluated_at=t0,
    ledger_snapshot=reg.to_ledger_snapshot(),
    proposal_history=ProposalHistorySnapshot(tenant_id=plan.tenant_id, session_id=plan.session_id, plan_id=plan.plan_id),
    budget_state=TurnBudgetState(config=TurnBudgetConfig(max_rewrite_retries=1, max_transient_retries=1, max_replans=2, max_logical_calls=4, compute_deadline_sec=15.0, hard_wall_clock_deadline_sec=45.0)),
    is_replan_attempt=True,
)
dec = BoundedReplanner.decide(req)
assert dec.new_proposal is not None
assert dec.new_proposal.approval_status == "REVIEW_REQUIRED"
payload = {
    "original_id": dec.new_proposal.proposal_id,
    "original_sig": dec.new_proposal.proposal_signature,
    "proposal_history": json.loads(dec.updated_proposal_history.model_dump_json()),
    "ledger_snapshot": json.loads(dec.updated_ledger_snapshot.model_dump_json()),
    "plan": json.loads(plan.model_dump_json()),
}
Path(r'''%s''').write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
""" % str(state_file)

        script_b = """
import json
from datetime import datetime, timezone
from pathlib import Path
from p06.planning.blocked_topic_registry import BlockedTopicLedgerSnapshot
from p06.planning.bounded_replanner import BoundedReplanner, ProposalHistorySnapshot, ReplanSelectionRequest
from p06.schemas.events import StoryCheckpoint
from p06.schemas.resilience import TurnBudgetConfig, TurnBudgetState
from p06.schemas.story import StoryPlan

t1 = datetime(2026, 12, 3, 6, 5, 0, tzinfo=timezone.utc)
raw = json.loads(Path(r'''%s''').read_text(encoding="utf-8"))
plan = StoryPlan.model_validate(raw["plan"])
restored_history = ProposalHistorySnapshot.model_validate(raw["proposal_history"])
restored_ledger = BlockedTopicLedgerSnapshot.model_validate(raw["ledger_snapshot"])
req = ReplanSelectionRequest(
    story_plan=plan,
    checkpoint=StoryCheckpoint(tenant_id=plan.tenant_id, session_id=plan.session_id, session_epoch=1, plan_id=plan.plan_id, plan_revision=1, active_sku_id="SKU-HONEY-01", current_arc_id="arc-1", next_topic_id="t-m2"),
    active_sku_id="SKU-HONEY-01",
    turn_id="turn-b",
    attempted_turn_index=2,
    evaluated_at=t1,
    ledger_snapshot=restored_ledger,
    proposal_history=restored_history,
    budget_state=TurnBudgetState(config=TurnBudgetConfig(max_rewrite_retries=1, max_transient_retries=1, max_replans=2, max_logical_calls=4, compute_deadline_sec=15.0, hard_wall_clock_deadline_sec=45.0)),
    is_replan_attempt=True,
)
dec = BoundedReplanner.decide(req)
assert dec.new_proposal is None, f"Kỳ vọng không tạo proposal trùng, nhận {dec.new_proposal}"
assert dec.suppressed_duplicate_proposal is True
assert dec.existing_proposal_id == raw["original_id"]
assert restored_history.records[0].proposal.proposal_signature == raw["original_sig"]
""" % str(state_file)

        src_path = str(_EXPERIMENTS_ROOT / "src")
        env_a = {**os.environ, "PYTHONHASHSEED": "111", "PYTHONPATH": src_path}
        env_b = {**os.environ, "PYTHONHASHSEED": "999", "PYTHONPATH": src_path}

        proc_a = subprocess.run(
            [sys.executable, "-c", script_a],
            cwd=str(_EXPERIMENTS_ROOT),
            env=env_a,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_a.returncode == 0, f"Process A thất bại:\nSTDOUT:{proc_a.stdout}\nSTDERR:{proc_a.stderr}"
        assert state_file.exists()

        proc_b = subprocess.run(
            [sys.executable, "-c", script_b],
            cwd=str(_EXPERIMENTS_ROOT),
            env=env_b,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_b.returncode == 0, f"Process B thất bại:\nSTDOUT:{proc_b.stdout}\nSTDERR:{proc_b.stderr}"

    def test_permutation_invariance_semantic_deltas_draft_non_suppression_and_tampering(self) -> None:
        plan = _make_plan(
            arcs=[
                StoryArc(
                    arc_id="arc-1",
                    position=1,
                    title="Arc 1",
                    sku_id="SKU-HONEY-01",
                    target_duration_sec=180,
                    topics=[
                        _make_topic("t-1", is_mandatory=True),
                        _make_topic("t-2", is_mandatory=True),
                    ],
                )
            ]
        )
        ver1 = SnapshotVersions(knowledge_version=1, ocop_version=1, rights_version=1)
        empty_hist = ProposalHistorySnapshot(tenant_id=plan.tenant_id, session_id=plan.session_id, plan_id=plan.plan_id)

        def _run_with_order(order: list[str], extra_secondary: bool = False, extra_finding: bool = False) -> Any:
            reg = BlockedTopicRegistry(plan)
            for tid in order:
                reg.register_block(
                    TopicBlockRequest(
                        block_key=_block_key(plan, tid),
                        reason=TopicBlockReason.OWNER_ACTION_REQUIRED,
                        blocked_at_turn_index=0,
                        details="Chờ owner.",
                        snapshot_versions=ver1,
                        conflict_findings=(
                            ConflictFindingReference(
                                finding_id="ecf-a",
                                snapshot_versions=ver1,
                                severity=ConflictSeverity.TOPIC_LEVEL,
                            ),
                        )
                        if not extra_finding
                        else (
                            ConflictFindingReference(
                                finding_id="ecf-a",
                                snapshot_versions=ver1,
                                severity=ConflictSeverity.TOPIC_LEVEL,
                            ),
                            ConflictFindingReference(
                                finding_id="ecf-b",
                                snapshot_versions=ver1,
                                severity=ConflictSeverity.TOPIC_LEVEL,
                            ),
                        ),
                    )
                )
            if extra_secondary:
                reg.register_block(
                    TopicBlockRequest(
                        block_key=_block_key(plan, "t-1"),
                        reason=TopicBlockReason.CONTRADICTORY_EVIDENCE,
                        blocked_at_turn_index=1,
                        details="Nguyên nhân thứ cấp.",
                        snapshot_versions=ver1,
                    )
                )
            return reg

        reg_a = _run_with_order(["t-1", "t-2"])
        reg_b = _run_with_order(["t-2", "t-1"])

        dec_a = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=plan,
                checkpoint=_make_checkpoint(plan, next_topic_id="t-1"),
                active_sku_id="SKU-HONEY-01",
                turn_id="t-perm-a",
                attempted_turn_index=1,
                evaluated_at=_T0,
                ledger_snapshot=reg_a.to_ledger_snapshot(),
                proposal_history=empty_hist,
                budget_state=_make_budget_state(),
                is_replan_attempt=True,
            )
        )
        assert dec_a.new_proposal is not None

        # Hoán vị thứ tự chèn t-2 trước t-1 -> chữ ký giống hệt và bị chống trùng.
        dec_b = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=plan,
                checkpoint=_make_checkpoint(plan, next_topic_id="t-2"),
                active_sku_id="SKU-HONEY-01",
                turn_id="t-perm-b",
                attempted_turn_index=2,
                evaluated_at=_T0 + timedelta(seconds=10),
                ledger_snapshot=reg_b.to_ledger_snapshot(),
                proposal_history=dec_a.updated_proposal_history,
                budget_state=_make_budget_state(),
                is_replan_attempt=True,
            )
        )
        assert dec_b.new_proposal is None
        assert dec_b.suppressed_duplicate_proposal is True
        assert dec_b.existing_proposal_id == dec_a.new_proposal.proposal_id

        # Thay đổi nguyên nhân thứ cấp (cùng primary) -> PHẢI phát proposal mới.
        reg_sec = _run_with_order(["t-1", "t-2"], extra_secondary=True)
        dec_sec = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=plan,
                checkpoint=_make_checkpoint(plan, next_topic_id="t-1"),
                active_sku_id="SKU-HONEY-01",
                turn_id="t-sec",
                attempted_turn_index=3,
                evaluated_at=_T0,
                ledger_snapshot=reg_sec.to_ledger_snapshot(),
                proposal_history=dec_a.updated_proposal_history,
                budget_state=_make_budget_state(),
                is_replan_attempt=True,
            )
        )
        assert dec_sec.new_proposal is not None
        assert dec_sec.suppressed_duplicate_proposal is False

        # Thay đổi conflict_finding_ids -> PHẢI phát proposal mới.
        reg_f = _run_with_order(["t-1", "t-2"], extra_finding=True)
        dec_f = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=plan,
                checkpoint=_make_checkpoint(plan, next_topic_id="t-1"),
                active_sku_id="SKU-HONEY-01",
                turn_id="t-finding",
                attempted_turn_index=4,
                evaluated_at=_T0,
                ledger_snapshot=reg_f.to_ledger_snapshot(),
                proposal_history=dec_a.updated_proposal_history,
                budget_state=_make_budget_state(),
                is_replan_attempt=True,
            )
        )
        assert dec_f.new_proposal is not None

        # DRAFT trong lịch sử KHÔNG được phép chặn REVIEW_REQUIRED mới.
        draft_rec_dict = copy.deepcopy(dec_a.updated_proposal_history.records[0].model_dump())
        draft_rec_dict["proposal"]["approval_status"] = "DRAFT"
        draft_rec_dict["proposal"]["proposal_id"] = "prop-draft-only"
        draft_only_hist = ProposalHistorySnapshot(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            plan_id=plan.plan_id,
            records=(ProposalHistoryRecord.model_validate(draft_rec_dict),),
        )
        dec_over_draft = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=plan,
                checkpoint=_make_checkpoint(plan, next_topic_id="t-1"),
                active_sku_id="SKU-HONEY-01",
                turn_id="t-draft-check",
                attempted_turn_index=5,
                evaluated_at=_T0,
                ledger_snapshot=reg_a.to_ledger_snapshot(),
                proposal_history=draft_only_hist,
                budget_state=_make_budget_state(),
                is_replan_attempt=True,
            )
        )
        assert dec_over_draft.new_proposal is not None
        assert dec_over_draft.suppressed_duplicate_proposal is False

        # Kiểm thử reject payload thiếu, format version lạ, tamper digest/projection/scope.
        valid_rec_dict = copy.deepcopy(dec_a.updated_proposal_history.records[0].model_dump())
        with pytest.raises(ValidationError):
            ProposalHistoryRecord.model_validate({"proposal": valid_rec_dict["proposal"]})
        bad_ver = copy.deepcopy(valid_rec_dict)
        bad_ver["signature_payload"]["signature_format_version"] = "e04-t05-psig-v99"
        with pytest.raises(ValidationError):
            ProposalHistoryRecord.model_validate(bad_ver)
        bad_sig = copy.deepcopy(valid_rec_dict)
        bad_sig["proposal"]["proposal_signature"] = "f" * 64
        with pytest.raises(ValidationError):
            ProposalHistoryRecord.model_validate(bad_sig)
        bad_proj = copy.deepcopy(dec_a.updated_proposal_history.records[0].model_dump(mode="json"))
        bad_proj["proposal"]["blocking_reason_items"][0][1] = "TEMPORARILY_UNAVAILABLE"
        with pytest.raises(ValidationError):
            ProposalHistoryRecord.model_validate(bad_proj)
        bad_scope = copy.deepcopy(valid_rec_dict)
        bad_scope["proposal"]["tenant_id"] = "tenant-other"
        with pytest.raises(ValidationError):
            ProposalHistoryRecord.model_validate(bad_scope)

        # Stall fingerprint trùng nhưng proposal_history rỗng: vẫn PHẢI phát proposal mới.
        stall_fp = compute_stall_fingerprint(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            plan_id=plan.plan_id,
            plan_revision=plan.plan_revision,
            active_sku_id="SKU-HONEY-01",
            completed_topic_ids=frozenset(),
            ack_history=None,
            ledger_snapshot=reg_a.to_ledger_snapshot(),
        )
        stall_already = StallEvaluationState(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            plan_id=plan.plan_id,
            plan_revision=plan.plan_revision,
            active_sku_id="SKU-HONEY-01",
            last_stall_fingerprint=stall_fp,
            seen_stall_counts=((stall_fp, 1),),
        )
        dec_missing_prop_hist = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=plan,
                checkpoint=_make_checkpoint(plan, next_topic_id="t-1"),
                active_sku_id="SKU-HONEY-01",
                turn_id="t-stall-missing-hist",
                attempted_turn_index=6,
                evaluated_at=_T0,
                ledger_snapshot=reg_a.to_ledger_snapshot(),
                proposal_history=empty_hist,
                budget_state=_make_budget_state(),
                stall_state=stall_already,
                is_replan_attempt=True,
            )
        )
        assert dec_missing_prop_hist.new_proposal is not None


# ===========================================================================
# GB-REV-10: Stall Termination & State Progression
# ===========================================================================


class TestGBRev10StallTerminationAndStateProgression:
    """Kiểm thử dừng an toàn khi all-topic stall, bất biến fingerprint và cooldown."""

    def test_max_stall_revalidations_timestamp_invariance_and_reset_on_material_change(self) -> None:
        assert MAX_STALL_REVALIDATIONS_PER_STATE == 1
        plan = _make_plan(
            arcs=[
                StoryArc(
                    arc_id="arc-1",
                    position=1,
                    title="Arc 1",
                    sku_id="SKU-HONEY-01",
                    target_duration_sec=180,
                    topics=[_make_topic("t-single", is_mandatory=True)],
                )
            ]
        )
        tracker = AckGroundedProgressTracker(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            session_epoch=1,
            window_size=5,
        )
        _record_completed_playbacks(tracker, plan, ["t-single"], start_turn_index=0)
        reg = BlockedTopicRegistry(plan)
        reg.register_block(
            TopicBlockRequest(
                block_key=_block_key(plan, "t-single"),
                reason=TopicBlockReason.NOVELTY_EXHAUSTED_OR_REPETITION,
                blocked_at_turn_index=0,
                details="1 topic 1 claim deadlock.",
                blocking_playback_seq_indices=(0,),
                ack_history=tracker.to_snapshot(),
            )
        )
        prop_hist = ProposalHistorySnapshot(tenant_id=plan.tenant_id, session_id=plan.session_id, plan_id=plan.plan_id)

        # Bất biến theo timestamp và attempted_turn_index.
        fp1 = compute_stall_fingerprint(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            plan_id=plan.plan_id,
            plan_revision=plan.plan_revision,
            active_sku_id="SKU-HONEY-01",
            completed_topic_ids=frozenset(),
            ack_history=tracker.to_snapshot(),
            ledger_snapshot=reg.to_ledger_snapshot(),
            current_snapshot_versions=SnapshotVersions(knowledge_version=1, ocop_version=1, rights_version=1),
        )
        fp2 = compute_stall_fingerprint(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            plan_id=plan.plan_id,
            plan_revision=plan.plan_revision,
            active_sku_id="SKU-HONEY-01",
            completed_topic_ids=frozenset(),
            ack_history=tracker.to_snapshot(),
            ledger_snapshot=reg.to_ledger_snapshot(),
            current_snapshot_versions=SnapshotVersions(knowledge_version=1, ocop_version=1, rights_version=1),
        )
        assert fp1 == fp2

        # Lượt 1: chạy revalidation đúng 1 lần; cấp L2 proposal + safe termination.
        dec1 = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=plan,
                checkpoint=_make_checkpoint(plan, next_topic_id="t-single"),
                active_sku_id="SKU-HONEY-01",
                turn_id="turn-s1",
                attempted_turn_index=1,
                evaluated_at=_T0,
                min_chunks_per_topic=2,
                ledger_snapshot=reg.to_ledger_snapshot(),
                proposal_history=prop_hist,
                budget_state=_make_budget_state(),
                ack_history=tracker.to_snapshot(),
                revalidation_context=RevalidationContext(
                    tenant_id=plan.tenant_id,
                    session_id=plan.session_id,
                    plan_id=plan.plan_id,
                    plan_revision=plan.plan_revision,
                    current_attempted_turn_index=1,
                    ack_history=tracker.to_snapshot(),
                ),
                current_snapshot_versions=SnapshotVersions(knowledge_version=1, ocop_version=1, rights_version=1),
            )
        )
        assert dec1.stall_revalidation_executed is True
        assert dec1.stall_revalidation_suppressed is False
        assert dec1.should_terminate is True
        assert dec1.new_proposal is not None
        assert dec1.new_proposal.auto_activate_permitted is False
        assert dec1.blocked_incomplete_topic_ids == ("t-single",)
        for sig in dec1.degradation_signals:
            assert sig.is_authoritative_command is False

        # Restore StallEvaluationState qua JSON và chạy lại trên state không đổi (timestamp khác): PHẢI chặn lặp revalidation.
        assert dec1.updated_stall_state is not None
        restored_stall = StallEvaluationState.model_validate_json(dec1.updated_stall_state.model_dump_json())
        dec2 = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=plan,
                checkpoint=_make_checkpoint(plan, next_topic_id="t-single"),
                active_sku_id="SKU-HONEY-01",
                turn_id="turn-s2",
                attempted_turn_index=99,
                evaluated_at=_T0 + timedelta(minutes=5),
                min_chunks_per_topic=2,
                ledger_snapshot=dec1.updated_ledger_snapshot,
                proposal_history=dec1.updated_proposal_history,
                budget_state=_make_budget_state(),
                ack_history=tracker.to_snapshot(),
                stall_state=restored_stall,
                revalidation_context=RevalidationContext(
                    tenant_id=plan.tenant_id,
                    session_id=plan.session_id,
                    plan_id=plan.plan_id,
                    plan_revision=plan.plan_revision,
                    current_attempted_turn_index=99,
                    ack_history=tracker.to_snapshot(),
                ),
                current_snapshot_versions=SnapshotVersions(knowledge_version=1, ocop_version=1, rights_version=1),
            )
        )
        assert dec2.stall_revalidation_executed is False
        assert dec2.stall_revalidation_suppressed is True
        assert dec2.suppressed_duplicate_proposal is True
        assert dec2.should_terminate is True

        # Thay đổi vật chất (tăng knowledge_version) tạo stall_fingerprint mới và mở lại 1 lần revalidation.
        dec3 = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=plan,
                checkpoint=_make_checkpoint(plan, next_topic_id="t-single"),
                active_sku_id="SKU-HONEY-01",
                turn_id="turn-s3",
                attempted_turn_index=100,
                evaluated_at=_T0 + timedelta(minutes=6),
                min_chunks_per_topic=2,
                ledger_snapshot=dec2.updated_ledger_snapshot,
                proposal_history=dec2.updated_proposal_history,
                budget_state=_make_budget_state(),
                ack_history=tracker.to_snapshot(),
                stall_state=dec2.updated_stall_state,
                revalidation_context=RevalidationContext(
                    tenant_id=plan.tenant_id,
                    session_id=plan.session_id,
                    plan_id=plan.plan_id,
                    plan_revision=plan.plan_revision,
                    current_attempted_turn_index=100,
                    ack_history=tracker.to_snapshot(),
                    current_snapshot_versions_by_sku=(
                        ("SKU-HONEY-01", SnapshotVersions(knowledge_version=2, ocop_version=1, rights_version=1)),
                    ),
                ),
                current_snapshot_versions=SnapshotVersions(knowledge_version=2, ocop_version=1, rights_version=1),
            )
        )
        assert dec3.stall_fingerprint != dec1.stall_fingerprint
        assert dec3.stall_revalidation_executed is True

    def test_mixed_governance_and_temporary_plus_novelty_cooldown_and_earliest_exit(self) -> None:
        plan = _make_plan(
            arcs=[
                StoryArc(
                    arc_id="arc-1",
                    position=1,
                    title="Arc 1",
                    sku_id="SKU-HONEY-01",
                    target_duration_sec=180,
                    topics=[
                        _make_topic("t-1", is_mandatory=True),
                        _make_topic("t-2", is_mandatory=True),
                    ],
                )
            ]
        )
        tracker = AckGroundedProgressTracker(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            session_epoch=1,
            window_size=5,
        )
        _record_completed_playbacks(tracker, plan, ["t-1", "t-2", "t-1", "t-2", "t-1"], start_turn_index=0)
        snap = tracker.to_snapshot()  # seq 0..4, total=5

        # Earliest-window-exit across multiple blocked topics: min(2 + 5 + 1, 4 + 5 + 1) = 8.
        reg_exit = BlockedTopicRegistry(plan)
        reg_exit.register_block(
            TopicBlockRequest(
                block_key=_block_key(plan, "t-1"),
                reason=TopicBlockReason.NOVELTY_EXHAUSTED_OR_REPETITION,
                blocked_at_turn_index=5,
                details="Chặn t-1 ở seq 0,2.",
                blocking_playback_seq_indices=(0, 2),
                ack_history=snap,
            )
        )
        reg_exit.register_block(
            TopicBlockRequest(
                block_key=_block_key(plan, "t-2"),
                reason=TopicBlockReason.NOVELTY_EXHAUSTED_OR_REPETITION,
                blocked_at_turn_index=5,
                details="Chặn t-2 ở seq 1,4.",
                blocking_playback_seq_indices=(1, 4),
                ack_history=snap,
            )
        )
        out_exit = reg_exit.revalidate(
            RevalidationContext(
                tenant_id=plan.tenant_id,
                session_id=plan.session_id,
                plan_id=plan.plan_id,
                plan_revision=plan.plan_revision,
                current_attempted_turn_index=6,
                ack_history=snap,
            )
        )
        assert out_exit.earliest_window_exit_playback_count == 8
        assert out_exit.remaining_playbacks_until_window_exit == 3

        # Mixed temporary + novelty + cooldown same turn vs next turn.
        reg_temp = BlockedTopicRegistry(plan)
        reg_temp.register_block(
            TopicBlockRequest(
                block_key=_block_key(plan, "t-1"),
                reason=TopicBlockReason.TEMPORARILY_UNAVAILABLE,
                blocked_at_turn_index=5,
                cooldown_until_turn_index=5,
                details="503 ở lượt 5.",
            )
        )
        reg_temp.register_block(
            TopicBlockRequest(
                block_key=_block_key(plan, "t-2"),
                reason=TopicBlockReason.NOVELTY_EXHAUSTED_OR_REPETITION,
                blocked_at_turn_index=5,
                details="Trùng lặp t-2.",
                blocking_playback_seq_indices=(4,),
                ack_history=snap,
            )
        )
        # Cùng lượt 5 -> cooldown còn hiệu lực -> t-1 vẫn bị chặn.
        reg_temp.revalidate(
            RevalidationContext(
                tenant_id=plan.tenant_id,
                session_id=plan.session_id,
                plan_id=plan.plan_id,
                plan_revision=plan.plan_revision,
                current_attempted_turn_index=5,
                ack_history=snap,
            )
        )
        assert "t-1" in reg_temp.active_blocked_ids("SKU-HONEY-01")

        # Sang lượt 6 -> TEMPORARILY_UNAVAILABLE hết hạn -> t-1 được mở lại qua BoundedReplanner.
        dec_recovered = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=plan,
                checkpoint=_make_checkpoint(plan, next_topic_id="t-1"),
                active_sku_id="SKU-HONEY-01",
                turn_id="turn-6",
                attempted_turn_index=6,
                evaluated_at=_T0,
                ledger_snapshot=reg_temp.to_ledger_snapshot(),
                proposal_history=ProposalHistorySnapshot(
                    tenant_id=plan.tenant_id, session_id=plan.session_id, plan_id=plan.plan_id
                ),
                budget_state=_make_budget_state(),
                ack_history=snap,
                revalidation_context=RevalidationContext(
                    tenant_id=plan.tenant_id,
                    session_id=plan.session_id,
                    plan_id=plan.plan_id,
                    plan_revision=plan.plan_revision,
                    current_attempted_turn_index=6,
                    ack_history=snap,
                ),
            )
        )
        assert dec_recovered.selected_topic is not None
        assert dec_recovered.selected_topic.topic_id == "t-1"

        # Mixed governance + novelty: t-1 POLICY_PROHIBITED, t-2 NOVELTY_EXHAUSTED -> leo thang L2 có governance.
        reg_mix = BlockedTopicRegistry(plan)
        reg_mix.register_block(
            TopicBlockRequest(
                block_key=_block_key(plan, "t-1"),
                reason=TopicBlockReason.POLICY_PROHIBITED,
                blocked_at_turn_index=5,
                details="Chính sách cấm.",
            )
        )
        reg_mix.register_block(
            TopicBlockRequest(
                block_key=_block_key(plan, "t-2"),
                reason=TopicBlockReason.NOVELTY_EXHAUSTED_OR_REPETITION,
                blocked_at_turn_index=5,
                details="Trùng lặp.",
                blocking_playback_seq_indices=(4,),
                ack_history=snap,
            )
        )
        dec_mix = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=plan,
                checkpoint=_make_checkpoint(plan, next_topic_id="t-1"),
                active_sku_id="SKU-HONEY-01",
                turn_id="turn-mix",
                attempted_turn_index=6,
                evaluated_at=_T0,
                ledger_snapshot=reg_mix.to_ledger_snapshot(),
                proposal_history=ProposalHistorySnapshot(
                    tenant_id=plan.tenant_id, session_id=plan.session_id, plan_id=plan.plan_id
                ),
                budget_state=_make_budget_state(),
                ack_history=snap,
            )
        )
        assert dec_mix.replan_tier == ReplanTier.ADVISORY_PLAN_REVISION_PROPOSAL
        assert dec_mix.new_proposal is not None
        assert set(dec_mix.blocked_incomplete_topic_ids) == {"t-1", "t-2"}


# ===========================================================================
# Historical Mechanism Regression: E04-CASE-2A-01 & E04-CASE-2B-02
# ===========================================================================


class TestHistoricalMechanismRegressionE04Case2A01And2B02:
    """Hồi quy cơ chế `E04-CASE-2A-01` (`W=10, lag=6, m=2`) & `E04-CASE-2B-02` (`W=20, lag=12, m=2`)."""

    def _load_plan_with_policy(self, rel_path: str, key: str) -> StoryPlan:
        raw = json.loads((_EXPERIMENTS_ROOT / rel_path).read_text(encoding="utf-8"))
        plan_dict = copy.deepcopy(raw["plans"][key])
        plan_dict["replan_policy"] = _policy_full(
            max_replans=2,
            allow_defer_mandatory_within_sku=True,
        ).model_dump()
        return StoryPlan.model_validate(plan_dict)

    def _run_deadlock_and_slide_regression(
        self,
        *,
        plan: StoryPlan,
        sku_id: str,
        window_size: int,
        lag: int,
        min_chunks_per_topic: int,
    ) -> None:
        sku_topics = [
            t
            for arc in sorted(plan.arcs, key=lambda a: a.position)
            for t in arc.topics
            if (t.sku_id or arc.sku_id) == sku_id
        ][:lag]
        assert len(sku_topics) == lag
        assert window_size > lag

        clock = VirtualClock(start_at=_T0)
        cp0 = StoryCheckpoint(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            session_epoch=1,
            plan_id=plan.plan_id,
            plan_revision=plan.plan_revision,
            active_sku_id=sku_id,
            current_arc_id=plan.arcs[0].arc_id,
            next_topic_id=sku_topics[0].topic_id,
            updated_at=_T0,
        )
        harness = SimulatedPlaybackHarness(
            initial_checkpoint=cp0,
            expected_simulation_run_id=f"sim-{plan.plan_id}",
            played_history_window_size=window_size,
            story_plan=plan,
            min_chunks_per_topic=min_chunks_per_topic,
        )
        bus = MockPlaybackAckBus(clock=clock, simulation_run_id=f"sim-{plan.plan_id}")
        tracker = AckGroundedProgressTracker(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            session_epoch=1,
            window_size=window_size,
        )

        # Phát đủ `lag` lượt đầu tiên (1 chunk/topic với min_chunks_per_topic=2 -> chưa topic nào completed!).
        for idx, topic in enumerate(sku_topics):
            turn_id = f"turn-pre-{idx}"
            cand = SpeechCandidate(
                candidate_id=f"cand-pre-{idx}",
                turn_id=turn_id,
                tenant_id=plan.tenant_id,
                session_id=plan.session_id,
                session_epoch=1,
                origin=CandidateOrigin.PROACTIVE_STORY,
                source_chunk_id=f"chk-pre-{idx}",
                scope_mode=TargetScopeMode.SINGLE_SKU,
                sku_refs=[sku_id],
                sku_bindings=[
                    SkuVersionBinding(
                        sku_id=sku_id,
                        knowledge_version=1,
                        ocop_version=1,
                        rights_version=1,
                        cited_evidence_ids=list(topic.fact_refs[:1]) or ["ev-fallback"],
                    )
                ],
                session_rights_version=1,
                intent="PRODUCT_STORY",
                text=f"Chia sẻ góc nhìn {idx + 1} về sản phẩm chuẩn thông số.",
                estimated_duration_sec=4.0,
                proposed_coverage=ProposedResponseCoverage(covered_topic_ids=[topic.topic_id]),
            ).mark_verified(gate_decision_id=f"p05-pre-{idx}", verified_at=clock.now())
            harness.register_pending_turn(
                turn_id=turn_id,
                candidate=cand,
                plan_revision=plan.plan_revision,
            )
            ack = bus.dispatch_turn(cand, turn_id=turn_id, plan_revision=plan.plan_revision)
            next_tid = sku_topics[(idx + 1) % lag].topic_id
            apply_res = harness.apply_ack(ack, next_topic_id=next_tid)
            assert apply_res.applied is True
            tracker.record_applied_ack(ack, apply_res, attempted_turn_index=idx)

        assert tracker.to_snapshot().total_completed_playbacks == lag
        assert harness.completed_topic_ids == frozenset()

        # Toàn bộ `lag` topic đều chạm cửa sổ W > lag và bị block NOVELTY_EXHAUSTED_OR_REPETITION.
        reg = BlockedTopicRegistry(plan)
        for idx, topic in enumerate(sku_topics):
            reg.register_block(
                TopicBlockRequest(
                    block_key=_block_key(plan, topic.topic_id, sku_id=sku_id),
                    reason=TopicBlockReason.NOVELTY_EXHAUSTED_OR_REPETITION,
                    blocked_at_turn_index=lag,
                    details=f"Deadlock W={window_size} > lag={lag} tại seq={idx}.",
                    blocking_playback_seq_indices=(idx,),
                    ack_history=tracker.to_snapshot(),
                ),
                completed_topic_ids=harness.completed_topic_ids,
            )

        # Kiểm chứng không lặp kẹt vô ích và giữ bất biến blocked ∩ completed == ∅.
        prop_hist = ProposalHistorySnapshot(tenant_id=plan.tenant_id, session_id=plan.session_id, plan_id=plan.plan_id)
        dec1 = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=plan,
                checkpoint=harness.checkpoint,
                active_sku_id=sku_id,
                turn_id="turn-stall-1",
                attempted_turn_index=lag + 1,
                evaluated_at=clock.now(),
                completed_topic_ids=harness.completed_topic_ids,
                topic_coverage=harness.topic_coverage.snapshot(),
                min_chunks_per_topic=min_chunks_per_topic,
                ledger_snapshot=reg.to_ledger_snapshot(),
                proposal_history=prop_hist,
                budget_state=_make_budget_state(),
                ack_history=tracker.to_snapshot(),
                revalidation_context=RevalidationContext(
                    tenant_id=plan.tenant_id,
                    session_id=plan.session_id,
                    plan_id=plan.plan_id,
                    plan_revision=plan.plan_revision,
                    current_attempted_turn_index=lag + 1,
                    ack_history=tracker.to_snapshot(),
                ),
            )
        )
        assert dec1.should_terminate is True
        assert dec1.new_proposal is not None
        assert dec1.stall_revalidation_executed is True
        assert reg.active_blocked_ids(sku_id).isdisjoint(harness.completed_topic_ids)
        assert len(dec1.blocked_incomplete_topic_ids) == lag

        # Lượt kế tiếp không trượt cửa sổ giả -> chặn lặp proposal & stall revalidation.
        dec2 = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=plan,
                checkpoint=harness.checkpoint,
                active_sku_id=sku_id,
                turn_id="turn-stall-2",
                attempted_turn_index=lag + 2,
                evaluated_at=clock.now(),
                completed_topic_ids=harness.completed_topic_ids,
                topic_coverage=harness.topic_coverage.snapshot(),
                min_chunks_per_topic=min_chunks_per_topic,
                ledger_snapshot=dec1.updated_ledger_snapshot,
                proposal_history=dec1.updated_proposal_history,
                budget_state=_make_budget_state(),
                ack_history=tracker.to_snapshot(),
                stall_state=dec1.updated_stall_state,
                revalidation_context=RevalidationContext(
                    tenant_id=plan.tenant_id,
                    session_id=plan.session_id,
                    plan_id=plan.plan_id,
                    plan_revision=plan.plan_revision,
                    current_attempted_turn_index=lag + 2,
                    ack_history=tracker.to_snapshot(),
                ),
            )
        )
        assert dec2.suppressed_duplicate_proposal is True
        assert dec2.stall_revalidation_suppressed is True

        # Nếu có (W - lag + 1) lượt phát bridge hợp lệ đẩy tổng lên W + 1, topic đầu tiên (seq=0) thoát cửa sổ!
        needed = window_size - lag + 1
        for k in range(needed):
            turn_idx = lag + 3 + k
            ack_b, apply_b = _make_ack_pair(
                tenant_id=plan.tenant_id,
                session_id=plan.session_id,
                session_epoch=1,
                plan_id=plan.plan_id,
                plan_revision=plan.plan_revision,
                turn_id=f"turn-bridge-{k}",
                event_id=f"ev-bridge-{k}",
                candidate_id=f"cand-bridge-{k}",
                topic_id=plan.arcs[1].topics[0].topic_id,
                sku_id=plan.arcs[1].sku_id or "SKU-TEA-02",
                occurred_at=clock.now() + timedelta(seconds=k + 1),
                played_history_count=lag + k + 1,
            )
            tracker.record_applied_ack(
                ack_b,
                apply_b,
                attempted_turn_index=turn_idx,
                is_fallback_or_bridge=True,
            )

        out_clear = reg.revalidate(
            RevalidationContext(
                tenant_id=plan.tenant_id,
                session_id=plan.session_id,
                plan_id=plan.plan_id,
                plan_revision=plan.plan_revision,
                current_attempted_turn_index=lag + 3 + needed,
                ack_history=tracker.to_snapshot(),
            )
        )
        assert _block_key(plan, sku_topics[0].topic_id, sku_id=sku_id) in out_clear.fully_unblocked_keys
        assert sku_topics[0].topic_id not in reg.active_blocked_ids(sku_id)

    def test_e04_case_2a_01_ext_v1_w10_lag6_m2(self) -> None:
        plan = self._load_plan_with_policy(
            "data/story_plans/e01_ext_v1_story_plans.json",
            "product_education_10m_ext",
        )
        self._run_deadlock_and_slide_regression(
            plan=plan,
            sku_id="SKU-HONEY-01",
            window_size=10,
            lag=6,
            min_chunks_per_topic=2,
        )

    def test_e04_case_2b_02_formal_v1_w20_lag12_m2(self) -> None:
        plan = self._load_plan_with_policy(
            "data/story_plans/e01_formal_v1_story_plans.json",
            "window_stress_12lag_3sku",
        )
        self._run_deadlock_and_slide_regression(
            plan=plan,
            sku_id="SKU-HONEY-01",
            window_size=20,
            lag=12,
            min_chunks_per_topic=2,
        )


# ===========================================================================
# Phase C3 Remediation Regressions (C2-M05, C2-M06, C2-M07)
# ===========================================================================


class TestPhaseC3RemediationRegressions:
    """Kiểm thử hồi quy độc lập cho các bản vá phục hồi T05 trong Pha C3."""

    def test_c2_m05_sku_wide_contradictory_evidence_and_partial_finding_clear(self) -> None:
        plan = _make_plan()
        ver1 = SnapshotVersions(knowledge_version=1, ocop_version=1, rights_version=1)
        ver2 = SnapshotVersions(knowledge_version=2, ocop_version=1, rights_version=1)
        verified_sku_wide = _make_verified_conflict_reval(
            plan,
            ver2,
            topic_id=None,
            extra_conflict_chunk_content="Hạn sử dụng 12 tháng kể từ ngày sản xuất.",
        )
        assert verified_sku_wide.report.topic_id is None
        assert verified_sku_wide.report.overall_status == ConflictStatus.CONFIRMED_CONFLICT
        live_fid = verified_sku_wide.report.findings[0].finding_id

        reg = BlockedTopicRegistry(plan)
        k1 = _block_key(plan, "t-1")
        k2 = _block_key(plan, "t-2")
        for bk, find_id in ((k1, "ecf-price-1"), (k2, live_fid)):
            reg.register_block(
                TopicBlockRequest(
                    block_key=bk,
                    reason=TopicBlockReason.CONTRADICTORY_EVIDENCE,
                    blocked_at_turn_index=1,
                    details="Mâu thuẫn tri thức đầu vào.",
                    snapshot_versions=ver1,
                    conflict_findings=(
                        ConflictFindingReference(
                            finding_id=find_id,
                            snapshot_versions=ver1,
                            severity=ConflictSeverity.SKU_LEVEL,
                        ),
                    ),
                )
            )
        # Bổ sung finding vẫn còn tồn tại ở k1 để kiểm tra partial finding clearing.
        reg.register_block(
            TopicBlockRequest(
                block_key=k1,
                reason=TopicBlockReason.CONTRADICTORY_EVIDENCE,
                blocked_at_turn_index=2,
                details="Mâu thuẫn hạn dùng.",
                snapshot_versions=ver1,
                conflict_findings=(
                    ConflictFindingReference(
                        finding_id=live_fid,
                        snapshot_versions=ver1,
                        severity=ConflictSeverity.TOPIC_LEVEL,
                    ),
                ),
            )
        )

        # Báo cáo T03 được niêm phong ở cấp SKU (topic_id=None) mang CONFIRMED_CONFLICT -> giữ chặn cả k1 và k2, chỉ gỡ finding đã sạch.
        out_sku_wide = reg.revalidate(
            RevalidationContext(
                tenant_id=plan.tenant_id,
                session_id=plan.session_id,
                plan_id=plan.plan_id,
                plan_revision=plan.plan_revision,
                current_attempted_turn_index=3,
                current_snapshot_versions_by_sku=(("SKU-HONEY-01", ver2),),
                verified_conflict_reports=(verified_sku_wide,),
            )
        )
        assert out_sku_wide.fully_unblocked_keys == ()
        assert "t-1" in reg.active_blocked_ids("SKU-HONEY-01")
        assert "t-2" in reg.active_blocked_ids("SKU-HONEY-01")
        assert out_sku_wide.partially_cleared_finding_ids == ((k1, ("ecf-price-1",)),)

    def test_c2_m06_migrate_retires_sku_to_global_and_changed_content_operational_blocks(self) -> None:
        plan_v1 = _make_plan(plan_revision=1)
        reg = BlockedTopicRegistry(plan_v1)
        tracker = AckGroundedProgressTracker(
            tenant_id=plan_v1.tenant_id,
            session_id=plan_v1.session_id,
            session_epoch=1,
            window_size=5,
        )
        _record_completed_playbacks(tracker, plan_v1, ["t-1"])

        # t-1 bị chặn tác nghiệp (NOVELTY), t-2 bị chặn quản trị (POLICY_PROHIBITED), t-4 sẽ chuyển sang global.
        reg.register_block(
            TopicBlockRequest(
                block_key=_block_key(plan_v1, "t-1"),
                reason=TopicBlockReason.NOVELTY_EXHAUSTED_OR_REPETITION,
                blocked_at_turn_index=1,
                blocking_playback_seq_indices=(0,),
                ack_history=tracker.to_snapshot(),
                details="Lặp ý ở rev 1.",
            )
        )
        reg.register_block(
            TopicBlockRequest(
                block_key=_block_key(plan_v1, "t-2"),
                reason=TopicBlockReason.POLICY_PROHIBITED,
                blocked_at_turn_index=1,
                details="Vi phạm policy ở rev 1.",
            )
        )
        reg.register_block(
            TopicBlockRequest(
                block_key=_block_key(plan_v1, "t-4"),
                reason=TopicBlockReason.OWNER_ACTION_REQUIRED,
                blocked_at_turn_index=1,
                details="Chờ owner duyệt ở rev 1.",
            )
        )

        # Sang plan_v2: t-1 đổi nội dung (rút bỏ operational block), t-2 đổi nội dung (vẫn giữ POLICY_PROHIBITED),
        # t-4 chuyển thành global arc+topic (sku_id=None -> không giữ dangling dưới old_key.sku_id).
        arc1_v2 = StoryArc(
            arc_id="arc-1",
            position=1,
            title="Arc 1 v2",
            sku_id="SKU-HONEY-01",
            target_duration_sec=240,
            topics=[
                _make_topic("t-1", is_mandatory=True, title="Chủ đề t-1 đã viết lại nội dung mới"),
                _make_topic("t-2", is_mandatory=True, title="Chủ đề t-2 đã sửa"),
                _make_topic("t-3", is_mandatory=False),
            ],
        )
        global_topic_v2 = StoryTopic(
            topic_id="t-4",
            title="Lời chào phiên chung không gắn SKU",
            sku_id=None,
            is_mandatory=False,
            fact_refs=[],
            allowed_claim_ids=[],
            talking_points=["Chào mừng anh chị đến với phiên live."],
        )
        arc_global_v2 = StoryArc(
            arc_id="arc-2",
            position=2,
            title="Arc Global",
            sku_id=None,
            target_duration_sec=120,
            topics=[global_topic_v2],
        )
        plan_v2 = _make_plan(plan_revision=2, arcs=[arc1_v2, arc_global_v2])

        mig = reg.migrate_to_plan_revision(plan_v2)
        retired_ids = {e.block_key.topic_id for e in mig.retired_entries}
        active_ids = reg.active_blocked_ids("SKU-HONEY-01")
        assert {"t-1", "t-4"}.issubset(retired_ids)
        assert "t-1" not in active_ids
        assert "t-4" not in active_ids
        assert "t-2" in active_ids

    def test_c2_m07_transition_id_scoping_and_already_accounted_pairs_mismatch(self) -> None:
        plan = _make_plan(replan_policy=_policy_full(allow_defer_mandatory_within_sku=True))
        cp = _make_checkpoint(plan, next_topic_id="t-1")
        reg = BlockedTopicRegistry(plan)
        reg.register_block(
            TopicBlockRequest(
                block_key=_block_key(plan, "t-1"),
                reason=TopicBlockReason.POLICY_PROHIBITED,
                blocked_at_turn_index=1,
                details="Cấm t-1.",
            )
        )
        prop_hist = ProposalHistorySnapshot(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            plan_id=plan.plan_id,
            records=(),
        )
        base_req = ReplanSelectionRequest(
            story_plan=plan,
            checkpoint=cp,
            active_sku_id="SKU-HONEY-01",
            turn_id="turn-l1-c3",
            attempted_turn_index=2,
            evaluated_at=_T0 + timedelta(seconds=10),
            ledger_snapshot=reg.to_ledger_snapshot(),
            proposal_history=prop_hist,
            budget_state=_make_budget_state(max_replans=2, replans_used=0),
            transition_id="custom-tr-01",
        )
        dec = BoundedReplanner.decide(base_req)
        assert dec.decision_kind == ReplanDecisionKind.L1_TACTICAL_REPLAN
        assert dec.accounting_intent is not None
        assert dec.accounting_intent.transition_id == "custom-tr-01"
        assert dec.accounting_intent.idempotency_key is not None
        assert dec.accounting_intent.idempotency_key.startswith("tr-idem-")

        # Mismatch cặp (from_topic_id, to_topic_id) cho cùng transition_id -> fail-closed (ValueError).
        bad_pair_req = ReplanSelectionRequest(
            story_plan=plan,
            checkpoint=cp,
            active_sku_id="SKU-HONEY-01",
            turn_id="turn-l1-c3",
            attempted_turn_index=2,
            evaluated_at=_T0 + timedelta(seconds=10),
            ledger_snapshot=reg.to_ledger_snapshot(),
            proposal_history=prop_hist,
            budget_state=_make_budget_state(max_replans=2, replans_used=1),
            transition_id="custom-tr-01",
            already_accounted_transition_pairs=(("custom-tr-01", "t-1", "t-999"),),
        )
        with pytest.raises(ValueError):
            BoundedReplanner.decide(bad_pair_req)

        # Đánh dấu already_accounted khi replans_used == 0 -> fail-closed (ValueError).
        inconsistent_req = ReplanSelectionRequest(
            story_plan=plan,
            checkpoint=cp,
            active_sku_id="SKU-HONEY-01",
            turn_id="turn-l1-c3",
            attempted_turn_index=2,
            evaluated_at=_T0 + timedelta(seconds=10),
            ledger_snapshot=reg.to_ledger_snapshot(),
            proposal_history=prop_hist,
            budget_state=_make_budget_state(max_replans=2, replans_used=0),
            transition_id="custom-tr-01",
            already_accounted_transition_ids=frozenset({"custom-tr-01"}),
        )
        with pytest.raises(ValueError):
            BoundedReplanner.decide(inconsistent_req)

    def test_c4_m01_cooldown_transient_recovers_alongside_governance_or_without_novelty(self) -> None:
        plan = _make_plan(replan_policy=_policy_full(allow_defer_mandatory_within_sku=True))
        cp = _make_checkpoint(plan, next_topic_id="t-1")
        prop_hist = ProposalHistorySnapshot(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            plan_id=plan.plan_id,
            records=(),
        )

        # Trường hợp 1: Một topic bị governance block (t-1 POLICY), các topic còn lại chỉ bị TEMPORARILY_UNAVAILABLE hết cooldown (không có NOVELTY).
        reg_gov_and_trans = BlockedTopicRegistry(plan)
        reg_gov_and_trans.register_block(
            TopicBlockRequest(
                block_key=_block_key(plan, "t-1"),
                reason=TopicBlockReason.POLICY_PROHIBITED,
                blocked_at_turn_index=0,
                details="Cấm t-1",
            )
        )
        for tid in ("t-2", "t-3", "t-4", "t-5"):
            reg_gov_and_trans.register_block(
                TopicBlockRequest(
                    block_key=_block_key(plan, tid),
                    reason=TopicBlockReason.TEMPORARILY_UNAVAILABLE,
                    blocked_at_turn_index=1,
                    cooldown_until_turn_index=2,
                    details=f"Tạm nghẽn {tid}",
                )
            )
        dec_gov_trans = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=plan,
                checkpoint=cp,
                active_sku_id="SKU-HONEY-01",
                turn_id="turn-recov-mixed",
                attempted_turn_index=3,
                evaluated_at=_T0 + timedelta(seconds=15),
                ledger_snapshot=reg_gov_and_trans.to_ledger_snapshot(),
                proposal_history=prop_hist,
                budget_state=_make_budget_state(max_replans=2, replans_used=0),
                revalidation_context=RevalidationContext(
                    tenant_id=plan.tenant_id,
                    session_id=plan.session_id,
                    plan_id=plan.plan_id,
                    plan_revision=1,
                    current_attempted_turn_index=3,
                    provider_still_unavailable=False,
                ),
            )
        )
        assert dec_gov_trans.stall_revalidation_executed is True
        assert dec_gov_trans.decision_kind == ReplanDecisionKind.L1_TACTICAL_REPLAN
        assert dec_gov_trans.selected_topic is not None
        assert dec_gov_trans.selected_topic.topic_id == "t-2"

        # Trường hợp 2: Toàn bộ topic chỉ bị TEMPORARILY_UNAVAILABLE (không có NOVELTY hay governance), hết cooldown -> tự phục hồi sang CONTINUE_NATURAL.
        reg_pure_trans = BlockedTopicRegistry(plan)
        for tid in ("t-1", "t-2", "t-3", "t-4", "t-5"):
            reg_pure_trans.register_block(
                TopicBlockRequest(
                    block_key=_block_key(plan, tid),
                    reason=TopicBlockReason.TEMPORARILY_UNAVAILABLE,
                    blocked_at_turn_index=1,
                    cooldown_until_turn_index=2,
                    details=f"Tạm nghẽn {tid}",
                )
            )
        dec_pure = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=plan,
                checkpoint=cp,
                active_sku_id="SKU-HONEY-01",
                turn_id="turn-recov-pure",
                attempted_turn_index=3,
                evaluated_at=_T0 + timedelta(seconds=20),
                ledger_snapshot=reg_pure_trans.to_ledger_snapshot(),
                proposal_history=prop_hist,
                budget_state=_make_budget_state(max_replans=2, replans_used=0),
                revalidation_context=RevalidationContext(
                    tenant_id=plan.tenant_id,
                    session_id=plan.session_id,
                    plan_id=plan.plan_id,
                    plan_revision=1,
                    current_attempted_turn_index=3,
                    provider_still_unavailable=False,
                ),
            )
        )
        assert dec_pure.stall_revalidation_executed is True
        assert dec_pure.decision_kind == ReplanDecisionKind.CONTINUE_NATURAL
        assert dec_pure.selected_topic is not None
        assert dec_pure.selected_topic.topic_id == "t-1"

    def test_c4_m02_unversioned_owner_action_cannot_clear_same_revision_and_atomic_eviction(self) -> None:
        plan_v1 = _make_plan(plan_revision=1)
        reg = BlockedTopicRegistry(plan_v1)
        reg.register_block(
            TopicBlockRequest(
                block_key=_block_key(plan_v1, "t-1"),
                reason=TopicBlockReason.OWNER_ACTION_REQUIRED,
                blocked_at_turn_index=1,
                snapshot_versions=None,
                details="Owner action unversioned ở rev 1",
            )
        )
        reg.register_block(
            TopicBlockRequest(
                block_key=_block_key(plan_v1, "t-2"),
                reason=TopicBlockReason.TEMPORARILY_UNAVAILABLE,
                blocked_at_turn_index=1,
                cooldown_until_turn_index=10,
                details="Transient t-2",
            )
        )
        reg.register_block(
            TopicBlockRequest(
                block_key=_block_key(plan_v1, "t-4"),
                reason=TopicBlockReason.POLICY_PROHIBITED,
                blocked_at_turn_index=1,
                details="Governance t-4",
            )
        )

        # Unversioned OWNER_ACTION_REQUIRED ở cùng plan_revision=1 không thể bị gỡ dù truyền cur_sv.
        same_rev_out = reg.revalidate(
            RevalidationContext(
                tenant_id=plan_v1.tenant_id,
                session_id=plan_v1.session_id,
                plan_id=plan_v1.plan_id,
                plan_revision=1,
                current_attempted_turn_index=2,
                sku_eligibility_by_sku=(("SKU-HONEY-01", True),),
                current_snapshot_versions_by_sku=(
                    ("SKU-HONEY-01", SnapshotVersions(knowledge_version=1, ocop_version=1, rights_version=1)),
                ),
            )
        )
        assert _block_key(plan_v1, "t-1") not in same_rev_out.fully_unblocked_keys
        assert "t-1" in reg.active_blocked_ids("SKU-HONEY-01")

        # Kiểm tra tính nguyên tử của _evict_completed_entries: completed_topic_ids chứa cả t-2 (operational) và t-4 (governance) -> ném ValueError nhưng t-2 không bị xóa nửa chừng.
        with pytest.raises(ValueError):
            reg.revalidate(
                RevalidationContext(
                    tenant_id=plan_v1.tenant_id,
                    session_id=plan_v1.session_id,
                    plan_id=plan_v1.plan_id,
                    plan_revision=1,
                    current_attempted_turn_index=3,
                ),
                completed_topic_ids=frozenset({"t-2", "t-4"}),
            )
        assert "t-2" in reg.active_blocked_ids("SKU-HONEY-01")
        assert "t-4" in reg.active_blocked_ids("SKU-HONEY-01")

        # Sang plan_revision=2, unversioned OWNER_ACTION_REQUIRED mới đủ điều kiện được gỡ khi eligible=True.
        plan_v2 = _make_plan(plan_revision=2)
        mig = reg.migrate_to_plan_revision(
            plan_v2,
            revalidation_context=RevalidationContext(
                tenant_id=plan_v2.tenant_id,
                session_id=plan_v2.session_id,
                plan_id=plan_v2.plan_id,
                plan_revision=2,
                current_attempted_turn_index=4,
                sku_eligibility_by_sku=(("SKU-HONEY-01", True),),
            ),
        )
        assert mig.revalidation_outcome is not None
        assert "t-1" not in reg.active_blocked_ids("SKU-HONEY-01")

    def test_c4_b04_b05_effective_r_zero_optional_fill_and_duplicate_review_required_and_conflicting_pairs(
        self,
    ) -> None:
        # 1. C2-B04: optional fill phải bị chặn khi effective_R == 0 (runtime max_replans == 0) ngay cả khi policy bật allow_optional_fill_when_mandatory_blocked.
        policy_opt = _policy_full(
            max_replans=2,
            allow_optional_fill_when_mandatory_blocked=True,
        )
        plan = _make_plan(replan_policy=policy_opt)
        cp = _make_checkpoint(plan, next_topic_id="t-3")  # t-3 là optional trong khi mandatory t-1 bị chặn
        reg = BlockedTopicRegistry(plan)
        reg.register_block(
            TopicBlockRequest(
                block_key=_block_key(plan, "t-1"),
                reason=TopicBlockReason.POLICY_PROHIBITED,
                blocked_at_turn_index=0,
                details="Cấm mandatory t-1",
            )
        )
        prop_hist = ProposalHistorySnapshot(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            plan_id=plan.plan_id,
            records=(),
        )
        dec_opt = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=plan,
                checkpoint=cp,
                active_sku_id="SKU-HONEY-01",
                turn_id="turn-opt-zero-r",
                attempted_turn_index=1,
                evaluated_at=_T0 + timedelta(seconds=5),
                ledger_snapshot=reg.to_ledger_snapshot(),
                proposal_history=prop_hist,
                budget_state=_make_budget_state(max_replans=0, replans_used=0),
                is_replan_attempt=False,
            )
        )
        assert dec_opt.decision_kind == ReplanDecisionKind.ESCALATE_L2_POLICY_DENIED

        # 2. C2-B05: find_matching_proposal fail-closed khi ProposalHistorySnapshot (model_construct) có 2 REVIEW_REQUIRED cùng signature.
        assert dec_opt.new_proposal is not None
        assert len(dec_opt.updated_proposal_history.records) == 1
        rec_1 = dec_opt.updated_proposal_history.records[0]
        sig_payload = rec_1.signature_payload
        prop_2_data = rec_1.proposal.model_dump()
        prop_2_data["proposal_id"] = "prop-dup-2"
        rec_2 = ProposalHistoryRecord(
            proposal=StoryReplanProposal.model_validate(prop_2_data),
            signature_payload=sig_payload,
        )
        forged_hist = ProposalHistorySnapshot.model_construct(
            contract_version=prop_hist.contract_version,
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            plan_id=plan.plan_id,
            records=(rec_1, rec_2),
        )
        with pytest.raises(ValueError):
            forged_hist.find_matching_proposal(
                base_plan_revision=1,
                active_sku_id="SKU-HONEY-01",
                proposal_signature=rec_1.proposal.proposal_signature,
            )

        # 3. Minor #3: already_accounted_transition_pairs chứa 2 cặp xung đột cùng transition_id -> fail-closed ValueError.
        plan_l1 = _make_plan(replan_policy=_policy_full(allow_defer_mandatory_within_sku=True))
        reg_l1 = BlockedTopicRegistry(plan_l1)
        reg_l1.register_block(
            TopicBlockRequest(
                block_key=_block_key(plan_l1, "t-1"),
                reason=TopicBlockReason.POLICY_PROHIBITED,
                blocked_at_turn_index=0,
                details="Cấm t-1",
            )
        )
        with pytest.raises(ValueError):
            BoundedReplanner.decide(
                ReplanSelectionRequest(
                    story_plan=plan_l1,
                    checkpoint=_make_checkpoint(plan_l1, next_topic_id="t-1"),
                    active_sku_id="SKU-HONEY-01",
                    turn_id="turn-conf-pairs",
                    attempted_turn_index=1,
                    evaluated_at=_T0 + timedelta(seconds=10),
                    ledger_snapshot=reg_l1.to_ledger_snapshot(),
                    proposal_history=prop_hist,
                    budget_state=_make_budget_state(max_replans=2, replans_used=1),
                    transition_id="dup-tr-id",
                    already_accounted_transition_pairs=(
                        ("dup-tr-id", "t-1", "t-2"),
                        ("dup-tr-id", "t-1", "t-3"),
                    ),
                )
            )


# ===========================================================================
# Final Tech Lead Micro-Check Regressions (FINAL-01, FINAL-03, FINAL-04, FINAL-05)
# ===========================================================================


class TestFinalMicroCheckRegressions:
    """Bộ kiểm thử đối kháng cho toàn bộ `FINAL-01`, `FINAL-03`, `FINAL-04`, `FINAL-05`."""

    def test_final01_owner_action_merge_migration_and_independent_occurrence_resolution(
        self,
    ) -> None:
        p1 = _make_plan(plan_revision=1)
        p2 = _make_plan(plan_revision=2)
        p3 = _make_plan(plan_revision=3)
        reg = BlockedTopicRegistry(p1)

        # 1-5: Đăng ký unversioned rev 1 -> di trú rev 2 -> đăng ký mới unversioned rev 2 -> merge -> revalidate tại rev 2 VẪN PHẢI CHẶN.
        reg.register_block(
            TopicBlockRequest(
                block_key=_block_key(p1, "t-1"),
                reason=TopicBlockReason.OWNER_ACTION_REQUIRED,
                blocked_at_turn_index=0,
                snapshot_versions=None,
                details="Owner action unversioned ở rev 1",
            )
        )
        # Bảo toàn các block quản trị đi kèm (POLICY_PROHIBITED trên t-2).
        reg.register_block(
            TopicBlockRequest(
                block_key=_block_key(p1, "t-2"),
                reason=TopicBlockReason.POLICY_PROHIBITED,
                blocked_at_turn_index=0,
                details="Cấm chính sách trên t-2",
            )
        )
        reg.migrate_to_plan_revision(p2)
        req_rev2_unversioned = TopicBlockRequest(
            block_key=_block_key(p2, "t-1"),
            reason=TopicBlockReason.OWNER_ACTION_REQUIRED,
            blocked_at_turn_index=2,
            snapshot_versions=None,
            details="Owner action unversioned mới ở rev 2",
        )
        reg.register_block(req_rev2_unversioned)
        # Idempotence khi đăng ký lặp hệt rev-2 occurrence.
        dup_mut = reg.register_block(req_rev2_unversioned)
        assert dup_mut.idempotent_noop is True

        # JSON round-trip trước tái kiểm định tại rev 2.
        restored_rev2 = BlockedTopicRegistry.from_ledger_snapshot(
            p2,
            BlockedTopicLedgerSnapshot.model_validate_json(reg.to_ledger_snapshot().model_dump_json()),
        )
        out_rev2 = restored_rev2.revalidate(
            RevalidationContext(
                tenant_id=p2.tenant_id,
                session_id=p2.session_id,
                plan_id=p2.plan_id,
                plan_revision=2,
                current_attempted_turn_index=3,
                sku_eligibility_by_sku=(("SKU-HONEY-01", True),),
            )
        )
        assert out_rev2.fully_unblocked_keys == ()
        assert "t-1" in restored_rev2.active_blocked_ids("SKU-HONEY-01")
        assert "t-2" in restored_rev2.active_blocked_ids("SKU-HONEY-01")

        # Sang rev 3 hợp lệ mới gỡ được rev-2 occurrence.
        mig3 = restored_rev2.migrate_to_plan_revision(
            p3,
            revalidation_context=RevalidationContext(
                tenant_id=p3.tenant_id,
                session_id=p3.session_id,
                plan_id=p3.plan_id,
                plan_revision=3,
                current_attempted_turn_index=4,
                sku_eligibility_by_sku=(("SKU-HONEY-01", True),),
            ),
        )
        assert mig3.revalidation_outcome is not None
        assert "t-1" not in restored_rev2.active_blocked_ids("SKU-HONEY-01")
        assert "t-2" in restored_rev2.active_blocked_ids("SKU-HONEY-01")

        # Tương tác versioned rev 1 + unversioned rev 2 và tính đối xứng thứ tự merge.
        v1 = SnapshotVersions(knowledge_version=1, ocop_version=1, rights_version=1)
        v2 = SnapshotVersions(knowledge_version=2, ocop_version=1, rights_version=1)
        reg_order_a = BlockedTopicRegistry(p2)
        reg_order_b = BlockedTopicRegistry(p2)
        c_ver = TopicBlockRequest(
            block_key=_block_key(p2, "t-4"),
            reason=TopicBlockReason.OWNER_ACTION_REQUIRED,
            blocked_at_turn_index=1,
            snapshot_versions=v1,
            details="Thiếu versioned OCOP",
        )
        c_unver = TopicBlockRequest(
            block_key=_block_key(p2, "t-4"),
            reason=TopicBlockReason.OWNER_ACTION_REQUIRED,
            blocked_at_turn_index=2,
            snapshot_versions=None,
            details="Yêu cầu bổ sung ở rev 2",
        )
        reg_order_a.register_block(c_ver)
        reg_order_a.register_block(c_unver)
        reg_order_b.register_block(c_unver)
        reg_order_b.register_block(c_ver)
        assert reg_order_a.to_canonical_snapshot() == reg_order_b.to_canonical_snapshot()

        # Tại rev 2 với version v2: c_ver được gỡ NHƯNG c_unver ở rev 2 VẪN GIỮ CHẶN cho tới rev 3.
        out_mix = reg_order_a.revalidate(
            RevalidationContext(
                tenant_id=p2.tenant_id,
                session_id=p2.session_id,
                plan_id=p2.plan_id,
                plan_revision=2,
                current_attempted_turn_index=5,
                sku_eligibility_by_sku=(("SKU-HONEY-01", True),),
                current_snapshot_versions_by_sku=(("SKU-HONEY-01", v2),),
            )
        )
        assert "t-4" in reg_order_a.active_blocked_ids("SKU-HONEY-01")
        assert out_mix.fully_unblocked_keys == ()

    def test_final03_beyond_window_ack_replay_and_cross_pair_rejected_after_restore(self) -> None:
        plan = _make_plan()
        tracker = AckGroundedProgressTracker(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            session_epoch=1,
            window_size=2,
        )
        # Ghi 4 lượt hoàn tất với W=2 -> cặp (ev-0, turn-0) và (ev-1, turn-1) đều đã trượt khỏi recent_records.
        _record_completed_playbacks(tracker, plan, ["t-1", "t-2", "t-3", "t-4"], start_turn_index=0)
        assert tracker.total_completed_playbacks == 4

        restored = AckGroundedProgressTracker.from_snapshot(
            AckGroundedHistorySnapshot.model_validate_json(tracker.to_snapshot().model_dump_json())
        )
        assert restored.total_completed_playbacks == 4

        # Step 4: Replay đúng cặp cũ (evpb-0, turn-0) -> idempotent None, không tăng bộ đếm.
        ack_exact, app_exact = _make_ack_pair(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            session_epoch=1,
            plan_id=plan.plan_id,
            plan_revision=1,
            turn_id="turn-0",
            event_id="evpb-0",
            candidate_id="cand-0",
            topic_id="t-1",
            occurred_at=_T0 + timedelta(seconds=1),
            played_history_count=5,
        )
        assert restored.record_applied_ack(ack_exact, app_exact, attempted_turn_index=4) is None
        assert restored.total_completed_playbacks == 4

        # Step 5, 6 & crossed evicted pair (evpb-0, turn-1): đều phải ném ValueError.
        for ev_id, t_id, ts_off in (
            ("evpb-NEW", "turn-0", 20),
            ("evpb-0", "turn-NEW", 21),
            ("evpb-0", "turn-1", 22),
        ):
            ack_bad, app_bad = _make_ack_pair(
                tenant_id=plan.tenant_id,
                session_id=plan.session_id,
                session_epoch=1,
                plan_id=plan.plan_id,
                plan_revision=1,
                turn_id=t_id,
                event_id=ev_id,
                candidate_id="cand-bad",
                topic_id="t-1",
                occurred_at=_T0 + timedelta(seconds=ts_off),
                played_history_count=5,
            )
            with pytest.raises(ValueError):
                restored.record_applied_ack(ack_bad, app_bad, attempted_turn_index=4)
        assert restored.total_completed_playbacks == 4

        # Step 7: Stale epoch và timestamp đi ngược trên ACK mới -> đều phải ném ValueError.
        ack_old_ts, app_old_ts = _make_ack_pair(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            session_epoch=1,
            plan_id=plan.plan_id,
            plan_revision=1,
            turn_id="turn-new-ts-stale",
            event_id="ev-new-ts-stale",
            candidate_id="cand-stale",
            topic_id="t-5",
            occurred_at=_T0 + timedelta(seconds=1),
            played_history_count=5,
        )
        with pytest.raises(ValueError):
            restored.record_applied_ack(ack_old_ts, app_old_ts, attempted_turn_index=4)

        ack_epoch, app_epoch = _make_ack_pair(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            session_epoch=99,
            plan_id=plan.plan_id,
            plan_revision=1,
            turn_id="turn-ep",
            event_id="ev-ep",
            candidate_id="cand-ep",
            topic_id="t-5",
            occurred_at=_T0 + timedelta(seconds=30),
            played_history_count=5,
        )
        with pytest.raises(ValueError):
            restored.record_applied_ack(ack_epoch, app_epoch, attempted_turn_index=4)

        # Step 8: ACK hợp lệ thực sự tiếp theo tăng đúng +1.
        ack_ok, app_ok = _make_ack_pair(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            session_epoch=1,
            plan_id=plan.plan_id,
            plan_revision=1,
            turn_id="turn-4",
            event_id="evpb-4",
            candidate_id="cand-4",
            topic_id="t-5",
            occurred_at=_T0 + timedelta(seconds=40),
            played_history_count=5,
        )
        rec_ok = restored.record_applied_ack(ack_ok, app_ok, attempted_turn_index=4)
        assert rec_ok is not None
        assert rec_ok.completed_playback_seq == 4
        assert restored.total_completed_playbacks == 5

        # Phản ví dụ bijection bypass: lặp lại cặp trong cửa sổ ở completed_event_turn_pairs thay cho cặp ngoài cửa sổ -> từ chối.
        snap_now = restored.to_snapshot()
        dup_pairs = (("evpb-4", "turn-4"), ("evpb-4", "turn-4"), ("evpb-4", "turn-4"), ("evpb-3", "turn-3"), ("evpb-4", "turn-4"))
        tampered_dup = AckGroundedHistorySnapshot.model_construct(
            **{
                **snap_now.model_dump(),
                "recent_records": snap_now.recent_records,
                "completed_event_turn_pairs": dup_pairs,
            }
        )
        with pytest.raises((ValidationError, ValueError)):
            AckGroundedProgressTracker.from_snapshot(tampered_dup)

    def test_final04_gate_a_block_reason_precedence_and_proposal_consistency(self) -> None:
        expected_order = [
            TopicBlockReason.OWNER_ACTION_REQUIRED,
            TopicBlockReason.POLICY_PROHIBITED,
            TopicBlockReason.CONTRADICTORY_EVIDENCE,
            TopicBlockReason.NOVELTY_EXHAUSTED_OR_REPETITION,
            TopicBlockReason.TEMPORARILY_UNAVAILABLE,
        ]
        assert sorted(REASON_PRIORITY, key=lambda r: -REASON_PRIORITY[r]) == expected_order

        plan = _make_plan()
        tracker = AckGroundedProgressTracker(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            session_epoch=1,
            window_size=5,
        )
        _record_completed_playbacks(tracker, plan, ["t-1"])
        ver1 = SnapshotVersions(knowledge_version=1, ocop_version=1, rights_version=1)

        reqs = [
            TopicBlockRequest(
                block_key=_block_key(plan, "t-1"),
                reason=TopicBlockReason.TEMPORARILY_UNAVAILABLE,
                blocked_at_turn_index=1,
                details="temp",
            ),
            TopicBlockRequest(
                block_key=_block_key(plan, "t-1"),
                reason=TopicBlockReason.NOVELTY_EXHAUSTED_OR_REPETITION,
                blocked_at_turn_index=1,
                blocking_playback_seq_indices=(0,),
                ack_history=tracker.to_snapshot(),
                details="novelty",
            ),
            TopicBlockRequest(
                block_key=_block_key(plan, "t-1"),
                reason=TopicBlockReason.CONTRADICTORY_EVIDENCE,
                blocked_at_turn_index=1,
                snapshot_versions=ver1,
                details="conflict",
            ),
            TopicBlockRequest(
                block_key=_block_key(plan, "t-1"),
                reason=TopicBlockReason.POLICY_PROHIBITED,
                blocked_at_turn_index=1,
                details="policy",
            ),
            TopicBlockRequest(
                block_key=_block_key(plan, "t-1"),
                reason=TopicBlockReason.OWNER_ACTION_REQUIRED,
                blocked_at_turn_index=1,
                snapshot_versions=ver1,
                details="owner",
            ),
        ]
        reg_fwd = BlockedTopicRegistry(plan)
        reg_rev = BlockedTopicRegistry(plan)
        for r in reqs:
            reg_fwd.register_block(r)
        for r in reversed(reqs):
            reg_rev.register_block(r)
        assert reg_fwd.to_canonical_snapshot() == reg_rev.to_canonical_snapshot()
        assert reg_fwd.to_canonical_snapshot().entries[0].reason == TopicBlockReason.OWNER_ACTION_REQUIRED
        assert list(reg_fwd.to_ledger_snapshot().entries[0].all_reasons()) == expected_order

        # Bảo đảm đồng nhất giữa projection trên canonical registry và payload đề xuất L2.
        reg_l2 = BlockedTopicRegistry(plan)
        for r in reqs:
            reg_l2.register_block(r)
        for tid in ("t-2", "t-3", "t-4", "t-5"):
            reg_l2.register_block(
                TopicBlockRequest(
                    block_key=_block_key(plan, tid),
                    reason=TopicBlockReason.POLICY_PROHIBITED,
                    blocked_at_turn_index=1,
                    details=f"cấm {tid}",
                )
            )
        dec = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=plan,
                checkpoint=_make_checkpoint(plan, next_topic_id="t-1"),
                active_sku_id="SKU-HONEY-01",
                turn_id="turn-l2-prec",
                attempted_turn_index=2,
                evaluated_at=_T0 + timedelta(seconds=10),
                ledger_snapshot=reg_l2.to_ledger_snapshot(),
                proposal_history=ProposalHistorySnapshot(
                    tenant_id=plan.tenant_id,
                    session_id=plan.session_id,
                    plan_id=plan.plan_id,
                ),
                budget_state=_make_budget_state(),
                is_replan_attempt=True,
            )
        )
        assert dec.new_proposal is not None
        assert dict(dec.new_proposal.blocking_reason_items)["t-1"] == TopicBlockReason.OWNER_ACTION_REQUIRED

    def test_final05_verified_conflict_provenance_and_version_progression_counterexamples(
        self,
    ) -> None:
        p1 = _make_plan(plan_revision=1)
        p2 = _make_plan(plan_revision=2)
        v9 = SnapshotVersions(knowledge_version=9, ocop_version=3, rights_version=5)
        v10 = SnapshotVersions(knowledge_version=10, ocop_version=3, rights_version=5)
        v11 = SnapshotVersions(knowledge_version=11, ocop_version=3, rights_version=5)
        v_reg = SnapshotVersions(knowledge_version=11, ocop_version=2, rights_version=5)

        def _reg10(plan_obj: StoryPlan = p1) -> BlockedTopicRegistry:
            r = BlockedTopicRegistry(plan_obj)
            r.register_block(
                TopicBlockRequest(
                    block_key=_block_key(plan_obj, "t-1"),
                    reason=TopicBlockReason.CONTRADICTORY_EVIDENCE,
                    blocked_at_turn_index=1,
                    snapshot_versions=v10,
                    conflict_findings=(
                        ConflictFindingReference(
                            finding_id="ecf-10",
                            snapshot_versions=v10,
                            severity=ConflictSeverity.TOPIC_LEVEL,
                        ),
                    ),
                    details="Mâu thuẫn v10",
                )
            )
            return r

        # 3: Chứng cứ T03 hợp lệ ở (11,3,5) gỡ sạch.
        reg_ok = _reg10(p1)
        verified_v11_p1 = _make_verified_conflict_reval(p1, v11, topic_id="t-1")
        assert verify_conflict_revalidation_evidence_seal(verified_v11_p1) is True
        out_ok = reg_ok.revalidate(
            RevalidationContext(
                tenant_id=p1.tenant_id,
                session_id=p1.session_id,
                plan_id=p1.plan_id,
                plan_revision=1,
                current_attempted_turn_index=2,
                current_snapshot_versions_by_sku=(("SKU-HONEY-01", v11),),
                verified_conflict_reports=(verified_v11_p1,),
            )
        )
        assert _block_key(p1, "t-1") in out_ok.fully_unblocked_keys

        # 4a: Báo cáo thô NO_CONFLICT chưa niêm phong + cur_sv=(11,3,5) KHÔNG ĐƯỢC gỡ.
        reg_raw = _reg10(p1)
        out_raw = reg_raw.revalidate(
            RevalidationContext(
                tenant_id=p1.tenant_id,
                session_id=p1.session_id,
                plan_id=p1.plan_id,
                plan_revision=1,
                current_attempted_turn_index=2,
                current_snapshot_versions_by_sku=(("SKU-HONEY-01", v11),),
                conflict_reports=(
                    _make_conflict_report(p1, topic_id="t-1", overall_status=ConflictStatus.NO_CONFLICT),
                ),
            )
        )
        assert out_raw.fully_unblocked_keys == ()
        assert "t-1" in reg_raw.active_blocked_ids("SKU-HONEY-01")

        # 4b: Bằng chứng T03 đã niêm phong từ version cũ (9,3,5) hoặc (10,3,5) tái sử dụng với cur_sv=(11,3,5) KHÔNG ĐƯỢC gỡ.
        for old_sv in (v9, v10):
            reg_stale = _reg10(p1)
            stale_verified = _make_verified_conflict_reval(p1, old_sv, topic_id="t-1")
            out_stale = reg_stale.revalidate(
                RevalidationContext(
                    tenant_id=p1.tenant_id,
                    session_id=p1.session_id,
                    plan_id=p1.plan_id,
                    plan_revision=1,
                    current_attempted_turn_index=2,
                    current_snapshot_versions_by_sku=(("SKU-HONEY-01", v11),),
                    verified_conflict_reports=(stale_verified,),
                )
            )
            assert out_stale.fully_unblocked_keys == ()
            assert "t-1" in reg_stale.active_blocked_ids("SKU-HONEY-01")

        # 5: Lệch revision (report từ rev 1 đem dùng ở rev 2), khác SKU, giả mạo seal, hoặc tụt ov (11,2,5) -> ĐỀU GIỮ CHẶN.
        reg_p2 = _reg10(p2)
        forged_seal = VerifiedConflictRevalidationEvidence.model_construct(
            **{**_make_verified_conflict_reval(p2, v11, topic_id="t-1").model_dump(), "integrity_seal": "f" * 64}
        )
        other_sku_p2 = StoryPlan(
            **{
                **p2.model_dump(),
                "pinned_sku_ids": ["SKU-OTHER"],
                "knowledge_versions_by_sku": {"SKU-OTHER": 1},
                "arcs": [
                    StoryArc(
                        arc_id="arc-o",
                        position=1,
                        title="Arc O",
                        sku_id="SKU-OTHER",
                        target_duration_sec=120,
                        topics=[_make_topic("t-o", sku_id="SKU-OTHER")],
                    )
                ],
            }
        )
        other_sku_verified = _make_verified_conflict_reval(other_sku_p2, v11, sku_id="SKU-OTHER", topic_id="t-1")
        out_bad = reg_p2.revalidate(
            RevalidationContext(
                tenant_id=p2.tenant_id,
                session_id=p2.session_id,
                plan_id=p2.plan_id,
                plan_revision=2,
                current_attempted_turn_index=2,
                current_snapshot_versions_by_sku=(("SKU-HONEY-01", v11),),
                verified_conflict_reports=(verified_v11_p1, forged_seal, other_sku_verified),
            )
        )
        assert out_bad.fully_unblocked_keys == ()
        assert "t-1" in reg_p2.active_blocked_ids("SKU-HONEY-01")

        # 6: Tụt phiên bản (11,2,5) dù bằng chứng T03 hợp lệ ở (11,2,5) vẫn phải giữ chặn so với (10,3,5).
        reg_down = _reg10(p1)
        out_down = reg_down.revalidate(
            RevalidationContext(
                tenant_id=p1.tenant_id,
                session_id=p1.session_id,
                plan_id=p1.plan_id,
                plan_revision=1,
                current_attempted_turn_index=2,
                current_snapshot_versions_by_sku=(("SKU-HONEY-01", v_reg),),
                verified_conflict_reports=(_make_verified_conflict_reval(p1, v_reg, topic_id="t-1"),),
            )
        )
        assert out_down.fully_unblocked_keys == ()
        assert "t-1" in reg_down.active_blocked_ids("SKU-HONEY-01")


class TestPreCommitClosureRegressions:
    """Kiểm thử hồi quy đóng trước commit (`CLOSE-T05-01`..`03`)."""

    def test_close_t05_01_truncated_snapshot_missing_or_partial_identity_history_rejected(self) -> None:
        plan = _make_plan()
        tracker = AckGroundedProgressTracker(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            session_epoch=1,
            window_size=2,
        )
        # 1-2: Ghi 4 lượt hoàn tất với W=2 -> recent_records chỉ còn 2 bản ghi, snapshot chứa đủ 4 cặp.
        _record_completed_playbacks(tracker, plan, ["t-1", "t-2", "t-3", "t-4"], start_turn_index=0)
        snap = tracker.to_snapshot()
        assert snap.total_completed_playbacks == 4
        assert len(snap.recent_records) == 2
        assert len(snap.completed_event_turn_pairs) == 4

        # 3: Snapshot cắt ngắn hợp lệ với đầy đủ 4 cặp khôi phục thành công.
        restored = AckGroundedProgressTracker.from_snapshot(
            AckGroundedHistorySnapshot.model_validate_json(snap.model_dump_json())
        )
        assert restored.total_completed_playbacks == 4

        # 4-5: Snapshot cắt ngắn thiếu completed_event_turn_pairs (rỗng hoặc bán phần) phải bị từ chối fail-closed,
        # kể cả khi vượt mặt constructor qua model_copy / model_construct tại biên from_snapshot().
        partial_pairs_2 = snap.completed_event_turn_pairs[:2]
        partial_pairs_3 = snap.completed_event_turn_pairs[:3]
        for invalid_pairs in ((), partial_pairs_2, partial_pairs_3):
            payload = {**snap.model_dump(), "completed_event_turn_pairs": invalid_pairs}
            with pytest.raises((ValidationError, ValueError)):
                AckGroundedHistorySnapshot.model_validate(payload)

            copied_bypass = snap.model_copy(update={"completed_event_turn_pairs": invalid_pairs})
            with pytest.raises((ValidationError, ValueError)):
                AckGroundedProgressTracker.from_snapshot(copied_bypass)

            constructed_bypass = AckGroundedHistorySnapshot.model_construct(
                **{
                    **snap.model_dump(),
                    "recent_records": snap.recent_records,
                    "completed_event_turn_pairs": invalid_pairs,
                }
            )
            with pytest.raises((ValidationError, ValueError)):
                AckGroundedProgressTracker.from_snapshot(constructed_bypass)

        # Từ chối ánh xạ trùng lặp hoặc mâu thuẫn trên snapshot cắt ngắn qua mọi con đường bypass.
        dup_pairs = (("evpb-0", "turn-0"), ("evpb-0", "turn-0"), ("evpb-2", "turn-2"), ("evpb-3", "turn-3"))
        conflict_ev_pairs = (("evpb-0", "turn-0"), ("evpb-0", "turn-1"), ("evpb-2", "turn-2"), ("evpb-3", "turn-3"))
        swapped_recent_pairs = (("evpb-0", "turn-0"), ("evpb-1", "turn-1"), ("evpb-2", "turn-3"), ("evpb-3", "turn-2"))
        for bad_pairs in (dup_pairs, conflict_ev_pairs, swapped_recent_pairs):
            with pytest.raises((ValidationError, ValueError)):
                AckGroundedHistorySnapshot.model_validate(
                    {**snap.model_dump(), "completed_event_turn_pairs": bad_pairs}
                )
            with pytest.raises((ValidationError, ValueError)):
                AckGroundedProgressTracker.from_snapshot(
                    snap.model_copy(update={"completed_event_turn_pairs": bad_pairs})
                )
            with pytest.raises((ValidationError, ValueError)):
                AckGroundedProgressTracker.from_snapshot(
                    AckGroundedHistorySnapshot.model_construct(
                        **{
                            **snap.model_dump(),
                            "recent_records": snap.recent_records,
                            "completed_event_turn_pairs": bad_pairs,
                        }
                    )
                )

        # 6: Replay đúng cặp cũ ngoài cửa sổ (evpb-0, turn-0) là no-op, không tăng tổng đếm.
        ack_old, app_old = _make_ack_pair(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            session_epoch=1,
            plan_id=plan.plan_id,
            plan_revision=1,
            turn_id="turn-0",
            event_id="evpb-0",
            candidate_id="cand-0",
            topic_id="t-1",
            occurred_at=_T0 + timedelta(seconds=1),
            played_history_count=5,
        )
        assert restored.record_applied_ack(ack_old, app_old, attempted_turn_index=4) is None
        assert restored.total_completed_playbacks == 4

        # 7: Replay ghép chéo ngoài cửa sổ (evpb-0, turn-1) phải bị từ chối bằng ValueError.
        ack_cross, app_cross = _make_ack_pair(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            session_epoch=1,
            plan_id=plan.plan_id,
            plan_revision=1,
            turn_id="turn-1",
            event_id="evpb-0",
            candidate_id="cand-cross",
            topic_id="t-1",
            occurred_at=_T0 + timedelta(seconds=25),
            played_history_count=5,
        )
        with pytest.raises(ValueError):
            restored.record_applied_ack(ack_cross, app_cross, attempted_turn_index=4)
        assert restored.total_completed_playbacks == 4

        # 8: ACK hợp lệ tiếp theo (evpb-4, turn-4) tăng đúng +1 (4 -> 5).
        ack_next, app_next = _make_ack_pair(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            session_epoch=1,
            plan_id=plan.plan_id,
            plan_revision=1,
            turn_id="turn-4",
            event_id="evpb-4",
            candidate_id="cand-4",
            topic_id="t-5",
            occurred_at=_T0 + timedelta(seconds=35),
            played_history_count=5,
        )
        rec_next = restored.record_applied_ack(ack_next, app_next, attempted_turn_index=4)
        assert rec_next is not None
        assert rec_next.completed_playback_seq == 4
        assert restored.total_completed_playbacks == 5

    def test_close_t05_01_complete_non_truncated_legacy_snapshot_restores_with_full_replay_protection(
        self,
    ) -> None:
        plan = _make_plan()
        tracker = AckGroundedProgressTracker(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            session_epoch=1,
            window_size=2,
        )
        _record_completed_playbacks(tracker, plan, ["t-1", "t-2"], start_turn_index=0)
        snap = tracker.to_snapshot()
        assert snap.total_completed_playbacks == 2
        assert len(snap.recent_records) == 2

        # 9: Legacy snapshot không bị cắt ngắn (total == len(recent_records) == 2), không có completed_event_turn_pairs
        # vẫn khôi phục được vì recent_records chứa đủ 100% ánh xạ danh tính và bằng chứng.
        legacy_payload = {
            **snap.model_dump(),
            "completed_event_turn_pairs": (),
            "last_ack_occurred_at": None,
        }
        legacy_snap = AckGroundedHistorySnapshot.model_validate(legacy_payload)
        restored = AckGroundedProgressTracker.from_snapshot(legacy_snap)
        assert restored.total_completed_playbacks == 2

        # Replay đúng cặp cũ không tăng đếm; ghép chéo vẫn bị từ chối; ACK mới tăng +1.
        ack_exact, app_exact = _make_ack_pair(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            session_epoch=1,
            plan_id=plan.plan_id,
            plan_revision=1,
            turn_id="turn-0",
            event_id="evpb-0",
            candidate_id="cand-0",
            topic_id="t-1",
            occurred_at=_T0 + timedelta(seconds=1),
            played_history_count=3,
        )
        assert restored.record_applied_ack(ack_exact, app_exact, attempted_turn_index=2) is None
        assert restored.total_completed_playbacks == 2

        ack_cross, app_cross = _make_ack_pair(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            session_epoch=1,
            plan_id=plan.plan_id,
            plan_revision=1,
            turn_id="turn-1",
            event_id="evpb-0",
            candidate_id="cand-cross",
            topic_id="t-1",
            occurred_at=_T0 + timedelta(seconds=12),
            played_history_count=3,
        )
        with pytest.raises(ValueError):
            restored.record_applied_ack(ack_cross, app_cross, attempted_turn_index=2)
        assert restored.total_completed_playbacks == 2

        ack_next, app_next = _make_ack_pair(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            session_epoch=1,
            plan_id=plan.plan_id,
            plan_revision=1,
            turn_id="turn-2",
            event_id="evpb-2",
            candidate_id="cand-2",
            topic_id="t-3",
            occurred_at=_T0 + timedelta(seconds=20),
            played_history_count=3,
        )
        rec_next = restored.record_applied_ack(ack_next, app_next, attempted_turn_index=2)
        assert rec_next is not None
        assert rec_next.completed_playback_seq == 2
        assert restored.total_completed_playbacks == 3
        assert len(restored.to_snapshot().completed_event_turn_pairs) == 3

        # Legacy snapshot non-truncated nhưng thiếu bằng chứng (seen_playback_event_ids không khớp hoặc pairs bán phần) -> từ chối.
        with pytest.raises((ValidationError, ValueError)):
            AckGroundedProgressTracker.from_snapshot(
                AckGroundedHistorySnapshot.model_construct(
                    **{
                        **legacy_snap.model_dump(),
                        "recent_records": legacy_snap.recent_records,
                        "seen_playback_event_ids": frozenset({"evpb-0"}),
                    }
                )
            )
        with pytest.raises((ValidationError, ValueError)):
            AckGroundedProgressTracker.from_snapshot(
                AckGroundedHistorySnapshot.model_construct(
                    **{
                        **legacy_snap.model_dump(),
                        "recent_records": legacy_snap.recent_records,
                        "completed_event_turn_pairs": (("evpb-0", "turn-0"),),
                    }
                )
            )
