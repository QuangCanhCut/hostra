"""Kiểm thử đơn vị cho `E04RecoveryStateManager`, `E04SessionRecoveryState` và `FallbackRefreshService` (`E04-T06` — `RI`, `ACK`, `SF-01..SF-20`).

1. File này giải quyết vấn đề gì?
   Xác minh vòng đời phục hồi trạng thái phiên `E04SessionRecoveryState`/`E04RecoveryStateManager`
   (gắn chặt `replan_policy`, `CLOSE-T05-01`, `SimulatedPlaybackHarness` thật, tái kiểm định T03
   tin cậy và di trú revision) cùng toàn bộ 20 kịch bản làm mới câu dự phòng (`SF-01..SF-20`)
   qua quy trình 8 bước `OD-E04-02`.
2. Trách nhiệm chính của module là gì?
   Kiểm thử các ca `RI` (khởi tạo, phục hồi sau restart, sửa `replan_policy`, `PYTHONHASHSEED`),
   `ACK` (tích hợp `SimulatedPlaybackHarness` thật, cắt ngắn lịch sử `CLOSE-T05-01`, idempotency),
   và toàn bộ 20 ca `SF` (bao gồm ca benign refresh chạy trực tiếp qua `P05KnowledgeAdapter` thật).
3. Module này liên kết với các thành phần nào?
   Kiểm thử `E04RecoveryStateManager`, `E04SessionRecoveryState`, `compute_full_e04_story_plan_sha256`
   (`p06.agent.e04.recovery_state`), `FallbackRefreshService`, `FallbackMaterialBaseline`,
   `BoundFallbackCandidate` (`p06.guardrails.fallback_refresh`), `P05TrustedEvidenceBridge`,
   `P05KnowledgeAdapter`, `MockPlaybackAckBus`, `SimulatedPlaybackHarness`, `VirtualClock`.
4. Input và output chính là gì?
   Input là `StoryPlan`, `VersionedKnowledgeStore`, `SpeechCandidate`, và chuỗi sự kiện `MockPlaybackAckBus`/
   `SimulatedPlaybackHarness`; Output là kết quả kiểm thử pytest tất định 100% offline.
5. Có những constraints hoặc invariants quan trọng nào?
   - Chạy 100% offline, không dùng LLM thật, không sửa `../knowledge-verification/`.
   - Luôn bảo toàn `is_playback_completed=False` trên `FallbackSelectionOutcome`.
   - Không bao giờ làm mới khi có bất kỳ lý do từ chối nào ngoài `STALE_*_VERSION` hoặc có thay đổi
     thông số vật chất / trích dẫn.
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import pytest
from pydantic import ValidationError

from p06.adapters import (
    AckApplyStatus,
    CandidateVerificationResult,
    CoherentRuntimeEvidenceSnapshot,
    IncoherentEvidenceSnapshotError,
    KnowledgeVerifierPort,
    P05KnowledgeAdapter,
    P05TrustedEvidenceBridge,
    SkuEvidenceView,
)
from p06.adapters.mocks.playback_bus import MockPlaybackAckBus
from p06.adapters.p05_knowledge_adapter import _load_p05_modules
from p06.agent.e04.recovery_state import (
    E04RecoveryStateManager,
    E04SessionRecoveryState,
    compute_full_e04_story_plan_sha256,
)
from p06.guardrails import (
    BoundFallbackCandidate,
    ConflictDetectionScope,
    EvidenceConflictDetector,
    FallbackMaterialBaseline,
    FallbackRefreshService,
    FallbackSelectionOutcome,
    ProhibitedTopicGuard,
    QualifierPreservationGuard,
    compute_candidate_content_hash,
)
from p06.planning.blocked_topic_registry import TopicBlockRequest
from p06.schemas import (
    BlockKey,
    CandidateOrigin,
    CandidateVerificationStatus,
    CoverageMode,
    PlaybackOutcomeStatus,
    ProposedResponseCoverage,
    ReplanFlexibilityPolicy,
    SnapshotVersions,
    SpeechCandidate,
    StoryArc,
    StoryCheckpoint,
    StoryPlan,
    StoryPlanApprovalStatus,
    StoryTopic,
    TargetScopeMode,
    TopicBlockReason,
)
from p06.simulation.playback_harness import SimulatedPlaybackHarness
from p06.simulation.virtual_clock import VirtualClock

P06_ROOT: Path = Path(__file__).resolve().parents[3]
E01_SEED_PATH: Path = P06_ROOT / "data" / "products" / "e01_verified_skus.json"
P05_DIR: Path = P06_ROOT.parent / "knowledge-verification"

TENANT_A = "tenant-p06-poc-01"
SESSION_A = "sess-t06-01"
PLAN_A = "plan-t06-01"
SKU_HONEY = "SKU-HONEY-01"
SKU_TEA = "SKU-TEA-02"

T_APPROVED = datetime(2026, 11, 27, 9, 0, tzinfo=timezone.utc)
T_EVAL = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)


def _make_approved_plan(
    *,
    plan_revision: int = 1,
    prohibited_topics: list[str] | None = None,
    replan_policy: ReplanFlexibilityPolicy | None = None,
    topic_fact_refs: list[str] | None = None,
    topic_talking_points: list[str] | None = None,
    is_mandatory: bool = False,
) -> StoryPlan:
    """Tạo `StoryPlan` `APPROVED` chuẩn mực dùng cho kiểm thử phục hồi và fallback."""
    topic = StoryTopic(
        topic_id="topic-honey-intro",
        title="Giới thiệu mật ong hoa cà phê",
        sku_id=SKU_HONEY,
        is_mandatory=is_mandatory,
        fact_refs=["ev-e01-honey-shipping"] if topic_fact_refs is None else topic_fact_refs,
        allowed_claim_ids=[],
        talking_points=(
            ["Mật ong hoa cà phê Đắk Lắk nguyên chất"]
            if topic_talking_points is None
            else topic_talking_points
        ),
    )
    arc = StoryArc(
        arc_id="arc-honey-01",
        position=1,
        title="Mật ong hoa cà phê Đắk Lắk",
        sku_id=SKU_HONEY,
        target_duration_sec=120,
        topics=[topic],
    )
    return StoryPlan(
        plan_id=PLAN_A,
        tenant_id=TENANT_A,
        session_id=SESSION_A,
        plan_revision=plan_revision,
        approval_status=StoryPlanApprovalStatus.APPROVED,
        approved_by="owner-test-01",
        approved_at=T_APPROVED,
        session_goal="Giới thiệu mật ong hoa cà phê Đắk Lắk rõ thông số.",
        pinned_sku_ids=[SKU_HONEY, SKU_TEA],
        mandatory_messages=[],
        prohibited_topics=[] if prohibited_topics is None else prohibited_topics,
        knowledge_versions_by_sku={SKU_HONEY: 1, SKU_TEA: 1},
        arcs=[arc],
        is_synthetic=True,
        replan_policy=replan_policy or ReplanFlexibilityPolicy(),
    )


def _make_bridge_and_store(
    seed_path: Path = E01_SEED_PATH,
) -> tuple[P05TrustedEvidenceBridge, P05KnowledgeAdapter, Any, Any]:
    """Tạo mới cặp `(bridge, adapter, store, p05_schemas)` độc lập."""
    p05_schemas, p05_gate = _load_p05_modules(P05_DIR)
    store = p05_gate.VersionedKnowledgeStore.from_seed_file(seed_path).clone()
    adapter = P05KnowledgeAdapter(store=store, p05_dir=P05_DIR)
    bridge = P05TrustedEvidenceBridge(adapter)
    return bridge, adapter, store, p05_schemas


def _make_fallback_candidate(
    snapshot: CoherentRuntimeEvidenceSnapshot,
    *,
    candidate_id: str = "fb-honey-01",
    text: str = (
        "Mật ong hoa cà phê Đắk Lắk chai thủy tinh 500ml giá niêm yết 159.000đ, "
        "khai thác chính vụ tại Cư M'gar."
    ),
    cited_evidence_ids: list[str] | None = None,
    stated_price_vnd: Optional[int] = 159000,
    mentions_ocop: bool = False,
    origin: CandidateOrigin = CandidateOrigin.PREAPPROVED_FALLBACK,
    covered_topic_ids: list[str] | None = None,
) -> SpeechCandidate:
    """Dựng ứng viên dự phòng gắn chặt phiên bản của `snapshot`."""
    binding = snapshot.view.to_version_binding(
        cited_evidence_ids=(
            ["ev-e01-honey-origin"] if cited_evidence_ids is None else cited_evidence_ids
        ),
        stated_price_vnd=stated_price_vnd,
        mentions_ocop=mentions_ocop,
    )
    return SpeechCandidate(
        candidate_id=candidate_id,
        tenant_id=snapshot.tenant_id,
        session_id=SESSION_A,
        session_epoch=1,
        origin=origin,
        source_chunk_id="chunk-fb-01" if origin == CandidateOrigin.PROACTIVE_STORY else None,
        scope_mode=TargetScopeMode.SINGLE_SKU,
        sku_refs=[snapshot.sku_id],
        sku_bindings=[binding],
        session_rights_version=1,
        intent="safe_fallback",
        text=text,
        estimated_duration_sec=8.0,
        proposed_coverage=ProposedResponseCoverage(
            covered_topic_ids=[] if covered_topic_ids is None else covered_topic_ids,
            covered_intents=["safe_fallback"] if not covered_topic_ids else [],
            coverage_mode=CoverageMode.FULL,
        ),
    )


def _bump_all_active_knowledge_version(store: Any, sku_id: str, new_kv: int) -> None:
    """Đồng bộ nâng `knowledge_version` của `ProductFact` và các chunk/claim `APPROVED` đang hoạt động."""
    store.facts[sku_id] = store.facts[sku_id].model_copy(update={"knowledge_version": new_kv})
    for eid, ch in list(store.chunks.items()):
        if ch.sku_id == sku_id and ch.approval_status.value == "APPROVED":
            store.chunks[eid] = ch.model_copy(update={"knowledge_version": new_kv})
    for idx, cl in enumerate(list(store.claims)):
        if cl.sku_id == sku_id and cl.approval_status.value == "APPROVED":
            store.claims[idx] = cl.model_copy(update={"knowledge_version": new_kv})


# ===========================================================================
# Recovery Invariants (RI) & ACK Grounding (ACK)
# ===========================================================================


class TestRecoveryStateAndAckIntegration:
    """Kiểm định `E04SessionRecoveryState`, `E04RecoveryStateManager` (`RI` & `ACK`)."""

    def test_ri01_initialize_rejects_unapproved_plan_and_unknown_sku(self) -> None:
        """RI-01: Từ chối `StoryPlan` chưa `APPROVED` hoặc `active_sku_id` ngoài `pinned_sku_ids`."""
        plan = _make_approved_plan()
        draft_payload = copy.deepcopy(plan.model_dump())
        draft_payload["approval_status"] = StoryPlanApprovalStatus.DRAFT
        draft_payload["approved_by"] = None
        draft_payload["approved_at"] = None
        draft_plan = StoryPlan.model_validate(draft_payload)

        with pytest.raises(ValueError, match="APPROVED"):
            E04RecoveryStateManager.initialize(draft_plan, session_epoch=1, active_sku_id=SKU_HONEY)

        with pytest.raises(ValueError, match="pinned_sku_ids"):
            E04RecoveryStateManager.initialize(plan, session_epoch=1, active_sku_id="SKU-UNKNOWN")

    def test_ri02_restore_detects_replan_policy_tampering_via_full_plan_sha256(self) -> None:
        """RI-02: `compute_full_e04_story_plan_sha256` phát hiện thay đổi `replan_policy` khi `restore()`."""
        plan_v1 = _make_approved_plan(
            replan_policy=ReplanFlexibilityPolicy(allow_tactical_replan=False)
        )
        mgr = E04RecoveryStateManager.initialize(plan_v1, session_epoch=1, active_sku_id=SKU_HONEY)
        saved_state = E04SessionRecoveryState.model_validate_json(mgr.to_state().model_dump_json())

        # Sửa riêng replan_policy trên cùng plan_revision=1 (không đổi topic/arc).
        tampered_plan = StoryPlan.model_validate(
            {
                **copy.deepcopy(plan_v1.model_dump()),
                "replan_policy": ReplanFlexibilityPolicy(
                    allow_tactical_replan=True,
                    allow_reorder_within_arc=True,
                    max_replans_per_turn=1,
                ).model_dump(),
            }
        )
        assert compute_full_e04_story_plan_sha256(tampered_plan) != saved_state.approved_plan_sha256
        with pytest.raises(ValueError, match="approved_plan_sha256"):
            E04RecoveryStateManager.restore(saved_state, approved_story_plan=tampered_plan)

    def test_ri03_json_roundtrip_and_cross_snapshot_scope_validation(self) -> None:
        """RI-03: Round-trip JSON khôi phục nguyên vẹn và từ chối mọi lệch scope trên 4 snapshot T05."""
        plan = _make_approved_plan()
        mgr = E04RecoveryStateManager.initialize(plan, session_epoch=1, active_sku_id=SKU_HONEY)
        mgr.register_topic_block(
            TopicBlockRequest(
                block_key=BlockKey(
                    tenant_id=TENANT_A,
                    session_id=SESSION_A,
                    plan_id=PLAN_A,
                    sku_id=SKU_HONEY,
                    plan_revision=1,
                    topic_id="topic-honey-intro",
                ),
                reason=TopicBlockReason.OWNER_ACTION_REQUIRED,
                blocked_at_turn_index=0,
                details="Chờ owner xác nhận lại thông số.",
                snapshot_versions=SnapshotVersions(knowledge_version=1, ocop_version=1, rights_version=1),
            )
        )
        raw_json = mgr.to_state().model_dump_json()
        loaded_state = E04SessionRecoveryState.model_validate_json(raw_json)
        restored = E04RecoveryStateManager.restore(loaded_state, approved_story_plan=plan)
        assert restored.canonical_blocked_projection().active_blocked_ids(
            tenant_id=TENANT_A,
            session_id=SESSION_A,
            plan_id=PLAN_A,
            sku_id=SKU_HONEY,
            plan_revision=1,
        ) == frozenset({"topic-honey-intro"})

        # Sửa lệch active_sku_id trên stall_state -> ValidationError.
        bad_payload = json.loads(raw_json)
        bad_payload["stall_state"]["active_sku_id"] = SKU_TEA
        with pytest.raises(ValidationError):
            E04SessionRecoveryState.model_validate(bad_payload)

    def test_ri04_revalidate_conflict_with_trusted_evidence_clears_when_resolved(self) -> None:
        """RI-04: `revalidate_conflict_with_trusted_evidence` dựng chứng cứ T03 tin cậy và gỡ block khi hết mâu thuẫn."""
        bridge, _, store, _ = _make_bridge_and_store()
        plan = _make_approved_plan()
        mgr = E04RecoveryStateManager.initialize(plan, session_epoch=1, active_sku_id=SKU_HONEY)

        # Đăng ký block CONTRADICTORY_EVIDENCE ở version 1.
        mgr.register_topic_block(
            TopicBlockRequest(
                block_key=BlockKey(
                    tenant_id=TENANT_A,
                    session_id=SESSION_A,
                    plan_id=PLAN_A,
                    sku_id=SKU_HONEY,
                    plan_revision=1,
                    topic_id="topic-honey-intro",
                ),
                reason=TopicBlockReason.CONTRADICTORY_EVIDENCE,
                blocked_at_turn_index=0,
                details="Phát hiện mâu thuẫn giá tại v1.",
                snapshot_versions=SnapshotVersions(knowledge_version=1, ocop_version=1, rights_version=1),
            )
        )

        # Chụp snapshot v2 sạch mâu thuẫn.
        _bump_all_active_knowledge_version(store, SKU_HONEY, 2)
        snap_v2 = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)

        # Snapshot giả mạo/thiếu seal phải bị từ chối.
        unsealed = snap_v2.model_copy(update={"integrity_seal": None})
        detector = EvidenceConflictDetector()
        scope = ConflictDetectionScope(
            tenant_id=TENANT_A,
            session_id=SESSION_A,
            plan_id=PLAN_A,
            sku_id=SKU_HONEY,
            plan_revision=1,
            session_epoch=1,
        )
        ctx = snap_v2.to_current_evidence_context(
            evaluation_time=T_EVAL,
            plan_revision=1,
            session_epoch=1,
        )
        with pytest.raises(IncoherentEvidenceSnapshotError):
            mgr.revalidate_conflict_with_trusted_evidence(
                detector=detector,
                snapshot=unsealed,
                scope=scope,
                current_context=ctx,
            )

        # Snapshot v2 tin cậy sẽ tự chạy T03, niêm phong VerifiedConflictRevalidationEvidence và gỡ block.
        outcome = mgr.revalidate_conflict_with_trusted_evidence(
            detector=detector,
            snapshot=snap_v2,
            scope=scope,
            current_context=ctx,
            attempted_turn_index=1,
        )
        assert len(outcome.fully_unblocked_keys) == 1
        assert mgr.registry.active_blocked_ids(SKU_HONEY) == frozenset()

    def test_ri05_migrate_approved_plan_revision_preserves_governance_and_updates_sha(self) -> None:
        """RI-05: Di trú `plan_revision` mới hơn cập nhật `approved_plan_sha256`, giữ block quản trị và từ chối hạ revision."""
        plan_v1 = _make_approved_plan(plan_revision=1)
        mgr = E04RecoveryStateManager.initialize(plan_v1, session_epoch=1, active_sku_id=SKU_HONEY)
        mgr.register_topic_block(
            TopicBlockRequest(
                block_key=BlockKey(
                    tenant_id=TENANT_A,
                    session_id=SESSION_A,
                    plan_id=PLAN_A,
                    sku_id=SKU_HONEY,
                    plan_revision=1,
                    topic_id="topic-honey-intro",
                ),
                reason=TopicBlockReason.POLICY_PROHIBITED,
                blocked_at_turn_index=0,
                details="Cấm nội dung nhạy cảm ở rev 1.",
            )
        )

        # Không cho phép migrate sang cùng revision 1.
        with pytest.raises(ValueError, match="lớn hơn"):
            mgr.migrate_approved_plan_revision(plan_v1)

        plan_v2 = _make_approved_plan(plan_revision=2)
        mig_res = mgr.migrate_approved_plan_revision(plan_v2)
        assert mig_res.old_plan_revision == 1
        assert mig_res.new_plan_revision == 2
        assert mgr.plan_revision == 2
        assert mgr.approved_plan_sha256 == compute_full_e04_story_plan_sha256(plan_v2)
        assert mgr.registry.active_blocked_ids(SKU_HONEY) == frozenset({"topic-honey-intro"})
        assert mgr.stall_state.plan_revision == 2

    def test_ri06_pythonhashseed_determinism_subprocess(self) -> None:
        """RI-06: `compute_full_e04_story_plan_sha256` bất biến tuyệt đối qua các giá trị `PYTHONHASHSEED` khác nhau."""
        script = (
            "from datetime import datetime, timezone; "
            "from p06.agent.e04.recovery_state import compute_full_e04_story_plan_sha256; "
            "from p06.schemas import StoryArc, StoryPlan, StoryPlanApprovalStatus, StoryTopic, ReplanFlexibilityPolicy; "
            "t = datetime(2026, 11, 27, 9, 0, tzinfo=timezone.utc); "
            "p = StoryPlan(plan_id='p1', tenant_id='t1', session_id='s1', plan_revision=1, "
            "approval_status=StoryPlanApprovalStatus.APPROVED, approved_by='u1', approved_at=t, "
            "session_goal='g1', pinned_sku_ids=['SKU-1'], "
            "arcs=[StoryArc(arc_id='a1', position=1, title='A1', sku_id='SKU-1', target_duration_sec=60, "
            "topics=[StoryTopic(topic_id='tp1', title='TP1', sku_id='SKU-1')])], "
            "replan_policy=ReplanFlexibilityPolicy(allow_tactical_replan=True, allow_reorder_within_arc=True, max_replans_per_turn=2)); "
            "print(compute_full_e04_story_plan_sha256(p))"
        )
        hashes: list[str] = []
        for seed in ("1", "987654"):
            proc = subprocess.run(
                [sys.executable, "-c", script],
                env={**os.environ, "PYTHONHASHSEED": seed},
                capture_output=True,
                text=True,
                check=False,
            )
            assert proc.returncode == 0, proc.stderr
            hashes.append(proc.stdout.strip())
        assert hashes[0] == hashes[1]

    def test_ack01_real_simulated_playback_harness_integration(self) -> None:
        """ACK-01: Kết nối `SimulatedPlaybackHarness` + `MockPlaybackAckBus` thật; lỗi `FAILED`/`UNKNOWN` không tăng tiến độ."""
        plan = _make_approved_plan()
        bridge, _, _, _ = _make_bridge_and_store()
        snap = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)
        clock = VirtualClock(T_EVAL)
        bus = MockPlaybackAckBus(clock=clock, simulation_run_id="sim-t06-ack-01")
        harness = SimulatedPlaybackHarness(
            initial_checkpoint=StoryCheckpoint(
                tenant_id=TENANT_A,
                session_id=SESSION_A,
                session_epoch=1,
                plan_id=PLAN_A,
                plan_revision=1,
                active_sku_id=SKU_HONEY,
                current_arc_id="arc-honey-01",
                next_topic_id="topic-honey-intro",
                updated_at=T_EVAL,
            ),
            expected_simulation_run_id="sim-t06-ack-01",
            played_history_window_size=3,
            story_plan=plan,
        )
        mgr = E04RecoveryStateManager.initialize(
            plan,
            session_epoch=1,
            active_sku_id=SKU_HONEY,
            window_size=3,
        )

        # Lượt 1: COMPLETED -> Applied.
        cand_1 = _make_fallback_candidate(snap, candidate_id="cand-ack-1").mark_verified("dec-1", T_EVAL)
        harness.register_pending_turn("turn-1", cand_1, plan_revision=1)
        ack_1 = bus.dispatch_turn(cand_1, "turn-1", plan_revision=1)
        apply_1 = harness.apply_ack(ack_1)
        assert apply_1.status == AckApplyStatus.APPLIED
        rec_1 = mgr.apply_authoritative_playback_ack(ack_1, apply_1, attempted_turn_index=0)
        assert rec_1 is not None
        assert mgr.ack_tracker.total_completed_playbacks == 1

        # Lượt 2: FAILED -> IGNORED_NON_COMPLETED -> không tăng total_completed_playbacks.
        cand_2 = _make_fallback_candidate(snap, candidate_id="cand-ack-2").mark_verified("dec-2", T_EVAL)
        harness.register_pending_turn("turn-2", cand_2, plan_revision=1)
        ack_2 = bus.dispatch_turn(
            cand_2,
            "turn-2",
            plan_revision=1,
            outcome_override=PlaybackOutcomeStatus.FAILED,
            failure_reason="TTS timeout",
        )
        apply_2 = harness.apply_ack(ack_2)
        assert apply_2.status == AckApplyStatus.IGNORED_NON_COMPLETED
        assert mgr.apply_authoritative_playback_ack(ack_2, apply_2, attempted_turn_index=1) is None
        assert mgr.ack_tracker.total_completed_playbacks == 1

        # Replay ACK 1 trên harness -> REJECTED_DUPLICATE -> manager giữ nguyên total=1.
        dup_apply = harness.apply_ack(ack_1)
        assert dup_apply.status == AckApplyStatus.REJECTED_DUPLICATE
        assert mgr.apply_authoritative_playback_ack(ack_1, dup_apply, attempted_turn_index=2) is None
        assert mgr.ack_tracker.total_completed_playbacks == 1

    def test_ack02_close_t05_01_window_truncation_and_restore_idempotency(self) -> None:
        """ACK-02 (`CLOSE-T05-01`): Khi `total > window_size`, từ chối snapshot thiếu `completed_event_turn_pairs` và chống replay sau `restore()`."""
        plan = _make_approved_plan()
        bridge, _, _, _ = _make_bridge_and_store()
        snap = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)
        clock = VirtualClock(T_EVAL)
        bus = MockPlaybackAckBus(clock=clock, simulation_run_id="sim-t06-ack-02")
        harness = SimulatedPlaybackHarness(
            initial_checkpoint=StoryCheckpoint(
                tenant_id=TENANT_A,
                session_id=SESSION_A,
                session_epoch=1,
                plan_id=PLAN_A,
                plan_revision=1,
                active_sku_id=SKU_HONEY,
                current_arc_id="arc-honey-01",
                next_topic_id="topic-honey-intro",
                updated_at=T_EVAL,
            ),
            expected_simulation_run_id="sim-t06-ack-02",
            played_history_window_size=2,
            story_plan=plan,
        )
        mgr = E04RecoveryStateManager.initialize(
            plan,
            session_epoch=1,
            active_sku_id=SKU_HONEY,
            window_size=2,
        )

        first_ack_pair = None
        for idx in range(4):
            cand = _make_fallback_candidate(snap, candidate_id=f"cand-w-{idx}").mark_verified(
                f"dec-w-{idx}", clock.now()
            )
            turn_id = f"turn-w-{idx}"
            harness.register_pending_turn(turn_id, cand, plan_revision=1)
            ack = bus.dispatch_turn(cand, turn_id, plan_revision=1)
            apply_res = harness.apply_ack(ack)
            assert apply_res.status == AckApplyStatus.APPLIED
            mgr.apply_authoritative_playback_ack(ack, apply_res, attempted_turn_index=idx)
            if idx == 0:
                first_ack_pair = (ack, apply_res)

        state = mgr.to_state()
        assert state.ack_history.total_completed_playbacks == 4
        assert len(state.ack_history.recent_records) == 2
        assert len(state.ack_history.completed_event_turn_pairs) == 4

        # Cắt bỏ completed_event_turn_pairs -> ValidationError (CLOSE-T05-01).
        truncated_payload = copy.deepcopy(state.model_dump())
        truncated_payload["ack_history"]["completed_event_turn_pairs"] = []
        with pytest.raises(ValidationError):
            E04SessionRecoveryState.model_validate(truncated_payload)

        # Khôi phục sau restart từ JSON và replay turn-w-0 (đã trượt khỏi window W=2) -> idempotent None.
        restored = E04RecoveryStateManager.restore(
            E04SessionRecoveryState.model_validate_json(state.model_dump_json()),
            approved_story_plan=plan,
        )
        assert first_ack_pair is not None
        assert (
            restored.apply_authoritative_playback_ack(
                first_ack_pair[0],
                first_ack_pair[1],
                attempted_turn_index=4,
            )
            is None
        )
        assert restored.ack_tracker.total_completed_playbacks == 4


# ===========================================================================
# Safe Fallback Refresh 20 Cases (SF-01..SF-20)
# ===========================================================================


class TestFallbackRefreshServiceSF:
    """Bộ 20 ca kiểm định `FallbackRefreshService` (`SF-01..SF-20`) theo `CR-T06-02` & `OD-E04-02`."""

    def test_sf01_capture_baseline_requires_approved_plan_matching_version_and_verified_candidate(self) -> None:
        """SF-01: `capture_baseline` chặn kế hoạch chưa `APPROVED`, lệch version hoặc candidate không đạt P05."""
        bridge, adapter, store, _ = _make_bridge_and_store()
        service = FallbackRefreshService()
        snap_v1 = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)
        plan = _make_approved_plan()
        cand_v1 = _make_fallback_candidate(snap_v1)

        # Kế hoạch DRAFT bị chặn.
        draft_plan = StoryPlan.model_validate(
            {
                **copy.deepcopy(plan.model_dump()),
                "approval_status": StoryPlanApprovalStatus.DRAFT,
                "approved_by": None,
                "approved_at": None,
            }
        )
        with pytest.raises(ValueError, match="APPROVED"):
            service.capture_baseline(
                cand_v1, snap_v1, story_plan=draft_plan, verifier=adapter, evaluation_time=T_EVAL
            )

        # Chặn chụp v11/v2 cho candidate v1.
        _bump_all_active_knowledge_version(store, SKU_HONEY, 2)
        snap_v2 = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)
        with pytest.raises(ValueError, match="Phiên bản"):
            service.capture_baseline(
                cand_v1, snap_v2, story_plan=plan, verifier=adapter, evaluation_time=T_EVAL
            )

        # Chặn candidate sai giá không đạt verify_candidate.
        bad_price_cand = _make_fallback_candidate(
            snap_v2,
            text="Mật ong hoa cà phê Đắk Lắk chai 500ml giá 999.000đ.",
            stated_price_vnd=999000,
        )
        with pytest.raises(ValueError, match="kiểm định"):
            service.capture_baseline(
                bad_price_cand, snap_v2, story_plan=plan, verifier=adapter, evaluation_time=T_EVAL
            )

    def test_sf02_capture_baseline_auto_resolves_claims_even_when_caller_passes_empty(self) -> None:
        """SF-02: Tự động giải quyết toàn bộ claim liên quan kể cả khi truyền `cited_claim_ids=()`."""
        bridge, adapter, _, _ = _make_bridge_and_store()
        service = FallbackRefreshService()
        snap_v1 = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)
        plan = _make_approved_plan()
        cand = _make_fallback_candidate(snap_v1, cited_evidence_ids=["ev-e01-honey-origin"])

        bound = service.capture_baseline(
            cand,
            snap_v1,
            story_plan=plan,
            verifier=adapter,
            evaluation_time=T_EVAL,
            cited_claim_ids=(),
        )
        # `clm-e01-honey-allowed-01` trỏ tới `ev-e01-honey-origin` -> tự động giải quyết vào baseline!
        assert "clm-e01-honey-allowed-01" in bound.baseline.cited_claim_ids
        assert bound.baseline.provenance_kind == "CAPTURED_AT_APPROVAL"
        assert bound.baseline.approved_by == plan.approved_by

    def test_sf03_verified_direct_when_versions_current_and_guards_pass(self) -> None:
        """SF-03: Khi phiên bản khớp và toàn bộ T03+T04+hygiene+attribution đạt -> trả `VERIFIED_DIRECT`."""
        bridge, adapter, _, _ = _make_bridge_and_store()
        service = FallbackRefreshService()
        snap = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)
        plan = _make_approved_plan()
        cand = _make_fallback_candidate(snap)
        bound = service.capture_baseline(
            cand, snap, story_plan=plan, verifier=adapter, evaluation_time=T_EVAL
        )

        outcome = service.select_or_refresh_fallback(
            [bound],
            fresh_snapshot=snap,
            story_plan=plan,
            verifier=adapter,
            evaluation_time=T_EVAL,
            evidence_bridge=bridge,
        )
        assert outcome.status == "VERIFIED_DIRECT"
        assert outcome.refresh_attempted is False
        assert outcome.refresh_succeeded is False
        assert outcome.is_playback_completed is False
        assert outcome.candidate is not None
        assert outcome.candidate.text == cand.text
        assert outcome.final_candidate_content_hash == compute_candidate_content_hash(outcome.candidate)

    def test_sf04_verified_direct_still_enforces_t04_and_rejects_on_guard_failure(self) -> None:
        """SF-04: Kể cả khi verifier trả `VERIFIED`, nhánh `VERIFIED_DIRECT` vẫn bắt buộc chạy T03/T04 và từ chối nếu T04 chặn."""
        bridge, adapter, _, _ = _make_bridge_and_store()
        service = FallbackRefreshService()
        snap = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)
        plan_clean = _make_approved_plan()
        cand = _make_fallback_candidate(snap)
        bound = service.capture_baseline(
            cand, snap, story_plan=plan_clean, verifier=adapter, evaluation_time=T_EVAL
        )

        # Tạo plan_forbidden cùng revision với một prohibited_topic trúng văn bản fallback,
        # nhưng re-capture trên plan_forbidden không được -> giả lập verifier mock vẫn trả VERIFIED
        # trong khi plan cấm cụm từ trong fallback -> PTG chặn tại nhánh VERIFIED_DIRECT!
        plan_forbidden = _make_approved_plan(prohibited_topics=["chai thủy tinh 500ml"])
        # Cập nhật baseline cho plan_forbidden bằng cách giả lập verifier mock cho pass P05, kiểm tra T04 PTG chặn!
        fake_baseline = FallbackMaterialBaseline.model_validate(
            {
                **copy.deepcopy(bound.baseline.model_dump()),
                "approved_plan_sha256": compute_full_e04_story_plan_sha256(plan_forbidden),
                "integrity_seal": None,
            }
        )
        from p06.guardrails.fallback_refresh import _compute_baseline_hmac

        sealed_fake_baseline = FallbackMaterialBaseline.model_validate(
            {**copy.deepcopy(fake_baseline.model_dump()), "integrity_seal": _compute_baseline_hmac(fake_baseline)}
        )
        bound_forbidden = BoundFallbackCandidate(candidate=cand, baseline=sealed_fake_baseline)

        outcome = service.select_or_refresh_fallback(
            [bound_forbidden],
            fresh_snapshot=snap,
            story_plan=plan_forbidden,
            verifier=adapter,
            evaluation_time=T_EVAL,
        )
        assert outcome.status == "REJECTED"
        assert outcome.refresh_attempted is False
        assert any(r.startswith("T04_PTG_") for r in outcome.failure_reasons)

    def test_sf05_benign_refresh_through_real_p05_adapter_on_unrelated_chunk_update(self) -> None:
        """SF-05: Ca benign refresh thực chạy qua `P05KnowledgeAdapter` thật khi thêm chunk không liên quan và tăng `knowledge_version`."""
        bridge, adapter, store, p05_schemas = _make_bridge_and_store()
        service = FallbackRefreshService()
        snap_v1 = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)
        plan = _make_approved_plan()
        cand_v1 = _make_fallback_candidate(snap_v1)
        bound = service.capture_baseline(
            cand_v1, snap_v1, story_plan=plan, verifier=adapter, evaluation_time=T_EVAL
        )

        # Thêm một chunk mới hoàn toàn không liên quan (không chứa safety slot mới, không chạm chunk trích dẫn),
        # đồng thời nâng knowledge_version = 2 trên store thật.
        _bump_all_active_knowledge_version(store, SKU_HONEY, 2)
        unrelated_chunk = p05_schemas.EvidenceChunk(
            evidence_id="ev-e01-honey-packaging-note",
            tenant_id=TENANT_A,
            sku_id=SKU_HONEY,
            section="packaging",
            content="Thùng carton giao hàng được dán băng keo niêm phong logo cửa hàng sạch sẽ.",
            knowledge_version=2,
            approval_status=p05_schemas.ApprovalStatus.APPROVED,
            provenance=copy.deepcopy(store.facts[SKU_HONEY].provenance),
        )
        store.chunks[unrelated_chunk.evidence_id] = unrelated_chunk

        snap_v2 = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)
        assert snap_v2.snapshot_versions.knowledge_version == 2

        outcome = service.select_or_refresh_fallback(
            [bound],
            fresh_snapshot=snap_v2,
            story_plan=plan,
            verifier=adapter,
            evaluation_time=T_EVAL,
            evidence_bridge=bridge,
        )
        assert outcome.status == "REFRESHED_AND_VERIFIED"
        assert outcome.refresh_attempted is True
        assert outcome.refresh_succeeded is True
        assert outcome.is_playback_completed is False
        assert outcome.candidate is not None
        assert outcome.candidate.text == cand_v1.text
        assert outcome.candidate.sku_bindings[0].knowledge_version == 2
        assert outcome.final_candidate_content_hash == compute_candidate_content_hash(outcome.candidate)
        assert len(outcome.audit.stages) >= 6

    def test_sf06_benign_refresh_on_ocop_and_rights_version_bump_via_real_adapter(self) -> None:
        """SF-06: Làm mới thành công khi `ocop_version`/`rights_version` tăng (vẫn `VERIFIED`/`ACTIVE`) qua `P05KnowledgeAdapter` thật."""
        bridge, adapter, store, _ = _make_bridge_and_store()
        service = FallbackRefreshService()
        snap_v1 = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)
        plan = _make_approved_plan()
        cand_v1 = _make_fallback_candidate(snap_v1)
        bound = service.capture_baseline(
            cand_v1, snap_v1, story_plan=plan, verifier=adapter, evaluation_time=T_EVAL
        )

        store.eligibilities[SKU_HONEY] = store.eligibilities[SKU_HONEY].model_copy(
            update={"ocop_version": 2, "rights_version": 2}
        )
        snap_v2 = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)

        outcome = service.select_or_refresh_fallback(
            [bound],
            fresh_snapshot=snap_v2,
            story_plan=plan,
            verifier=adapter,
            evaluation_time=T_EVAL,
            evidence_bridge=bridge,
        )
        assert outcome.status == "REFRESHED_AND_VERIFIED"
        assert outcome.snapshot_versions == SnapshotVersions(
            knowledge_version=1,
            ocop_version=2,
            rights_version=2,
        )

    def test_sf07_rejects_immediately_when_direct_verify_fails_non_stale_reason(self) -> None:
        """SF-07: Từ chối ngay (`refresh_attempted=False`) khi `verify_candidate` trả lỗi ngoài `STALE_*_VERSION`."""
        bridge, adapter, store, _ = _make_bridge_and_store()
        service = FallbackRefreshService()
        snap_v1 = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)
        plan = _make_approved_plan()
        cand_v1 = _make_fallback_candidate(snap_v1)
        bound = service.capture_baseline(
            cand_v1, snap_v1, story_plan=plan, verifier=adapter, evaluation_time=T_EVAL
        )

        # Đổi giá ở kho -> P05 trả STALE_KNOWLEDGE_VERSION KÈM PRICE_MISMATCH -> cấm refresh!
        _bump_all_active_knowledge_version(store, SKU_HONEY, 2)
        store.facts[SKU_HONEY] = store.facts[SKU_HONEY].model_copy(update={"price_vnd": 175000})
        snap_v2 = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)

        outcome = service.select_or_refresh_fallback(
            [bound],
            fresh_snapshot=snap_v2,
            story_plan=plan,
            verifier=adapter,
            evaluation_time=T_EVAL,
        )
        assert outcome.status == "REJECTED"
        assert outcome.refresh_attempted is False
        assert "PRICE_MISMATCH" in outcome.failure_reasons

    def test_sf08_material_fact_delta_price_rejected(self) -> None:
        """SF-08: Khi câu fallback không nêu số giá nhưng `price_vnd` thay đổi -> Bước 4 từ chối `MATERIAL_FACT_DELTA_PRICE`."""
        bridge, adapter, store, _ = _make_bridge_and_store()
        service = FallbackRefreshService()
        snap_v1 = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)
        plan = _make_approved_plan()
        # Fallback không nêu giá bằng số, chỉ trích dẫn chunk nguồn gốc.
        cand_v1 = _make_fallback_candidate(
            snap_v1,
            text="Mật ong hoa cà phê Đắk Lắk khai thác chính vụ tại Cư M'gar, hương thơm dịu tự nhiên.",
            cited_evidence_ids=["ev-e01-honey-origin"],
            stated_price_vnd=None,
        )
        bound = service.capture_baseline(
            cand_v1, snap_v1, story_plan=plan, verifier=adapter, evaluation_time=T_EVAL
        )

        _bump_all_active_knowledge_version(store, SKU_HONEY, 2)
        store.facts[SKU_HONEY] = store.facts[SKU_HONEY].model_copy(update={"price_vnd": 189000})
        snap_v2 = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)

        outcome = service.select_or_refresh_fallback(
            [bound],
            fresh_snapshot=snap_v2,
            story_plan=plan,
            verifier=adapter,
            evaluation_time=T_EVAL,
        )
        assert outcome.status == "REJECTED"
        assert outcome.refresh_attempted is True
        assert "MATERIAL_FACT_DELTA_PRICE" in outcome.failure_reasons

    def test_sf09_material_fact_delta_weight_rejected(self) -> None:
        """SF-09: Thay đổi `weight_display` trên `ProductFact` bị chặn với `MATERIAL_FACT_DELTA_WEIGHT`."""
        bridge, adapter, store, _ = _make_bridge_and_store()
        service = FallbackRefreshService()
        snap_v1 = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)
        plan = _make_approved_plan()
        cand_v1 = _make_fallback_candidate(snap_v1)
        bound = service.capture_baseline(
            cand_v1, snap_v1, story_plan=plan, verifier=adapter, evaluation_time=T_EVAL
        )

        _bump_all_active_knowledge_version(store, SKU_HONEY, 2)
        store.facts[SKU_HONEY] = store.facts[SKU_HONEY].model_copy(
            update={"weight_display": "250ml (chai thủy tinh)"}
        )
        snap_v2 = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)

        outcome = service.select_or_refresh_fallback(
            [bound], fresh_snapshot=snap_v2, story_plan=plan, verifier=adapter, evaluation_time=T_EVAL
        )
        assert outcome.status == "REJECTED"
        assert "MATERIAL_FACT_DELTA_WEIGHT" in outcome.failure_reasons

    def test_sf10_material_fact_delta_expiry_rejected(self) -> None:
        """SF-10: Thay đổi `expiry_display` bị chặn với `MATERIAL_FACT_DELTA_EXPIRY`."""
        bridge, adapter, store, _ = _make_bridge_and_store()
        service = FallbackRefreshService()
        snap_v1 = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)
        plan = _make_approved_plan()
        cand_v1 = _make_fallback_candidate(snap_v1)
        bound = service.capture_baseline(
            cand_v1, snap_v1, story_plan=plan, verifier=adapter, evaluation_time=T_EVAL
        )

        _bump_all_active_knowledge_version(store, SKU_HONEY, 2)
        store.facts[SKU_HONEY] = store.facts[SKU_HONEY].model_copy(
            update={"expiry_display": "12 tháng kể từ ngày sản xuất"}
        )
        snap_v2 = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)

        outcome = service.select_or_refresh_fallback(
            [bound], fresh_snapshot=snap_v2, story_plan=plan, verifier=adapter, evaluation_time=T_EVAL
        )
        assert outcome.status == "REJECTED"
        assert "MATERIAL_FACT_DELTA_EXPIRY" in outcome.failure_reasons

    def test_sf11_material_fact_delta_ocop_code_rejected(self) -> None:
        """SF-11: Đổi `ocop_code` (dù `ocop_status` vẫn `VERIFIED`) bị chặn với `MATERIAL_FACT_DELTA_OCOP`."""
        bridge, adapter, store, _ = _make_bridge_and_store()
        service = FallbackRefreshService()
        snap_v1 = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)
        plan = _make_approved_plan()
        cand_v1 = _make_fallback_candidate(snap_v1)
        bound = service.capture_baseline(
            cand_v1, snap_v1, story_plan=plan, verifier=adapter, evaluation_time=T_EVAL
        )

        store.eligibilities[SKU_HONEY] = store.eligibilities[SKU_HONEY].model_copy(
            update={"ocop_version": 2, "ocop_code": "SYNTH-OCOP-4S-DL-999"}
        )
        snap_v2 = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)

        outcome = service.select_or_refresh_fallback(
            [bound], fresh_snapshot=snap_v2, story_plan=plan, verifier=adapter, evaluation_time=T_EVAL
        )
        assert outcome.status == "REJECTED"
        assert "MATERIAL_FACT_DELTA_OCOP" in outcome.failure_reasons

    def test_sf12_ineligible_food_safety_or_rights_revoked_rejected(self) -> None:
        """SF-12: Khi `food_safety_verified=False` hoặc `rights_status=REVOKED` -> từ chối `SKU_INELIGIBLE`."""
        bridge, adapter, store, p05_schemas = _make_bridge_and_store()
        service = FallbackRefreshService()
        snap_v1 = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)
        plan = _make_approved_plan()
        cand_v1 = _make_fallback_candidate(snap_v1)
        bound = service.capture_baseline(
            cand_v1, snap_v1, story_plan=plan, verifier=adapter, evaluation_time=T_EVAL
        )

        store.update_rights_status(SKU_HONEY, p05_schemas.RightsStatus.REVOKED)
        snap_revoked = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)

        outcome = service.select_or_refresh_fallback(
            [bound], fresh_snapshot=snap_revoked, story_plan=plan, verifier=adapter, evaluation_time=T_EVAL
        )
        assert outcome.status == "REJECTED"
        assert "SKU_INELIGIBLE" in outcome.failure_reasons

    def test_sf13_material_fact_delta_storage_rejected(self) -> None:
        """SF-13: Thay đổi `storage_instructions` bị chặn với `MATERIAL_FACT_DELTA_STORAGE`."""
        bridge, adapter, store, _ = _make_bridge_and_store()
        service = FallbackRefreshService()
        snap_v1 = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)
        plan = _make_approved_plan()
        cand_v1 = _make_fallback_candidate(snap_v1)
        bound = service.capture_baseline(
            cand_v1, snap_v1, story_plan=plan, verifier=adapter, evaluation_time=T_EVAL
        )

        _bump_all_active_knowledge_version(store, SKU_HONEY, 2)
        store.facts[SKU_HONEY] = store.facts[SKU_HONEY].model_copy(
            update={"storage_instructions": "Bảo quản ngăn mát tủ lạnh từ 2 đến 5 độ C."}
        )
        snap_v2 = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)

        outcome = service.select_or_refresh_fallback(
            [bound], fresh_snapshot=snap_v2, story_plan=plan, verifier=adapter, evaluation_time=T_EVAL
        )
        assert outcome.status == "REJECTED"
        assert "MATERIAL_FACT_DELTA_STORAGE" in outcome.failure_reasons

    def test_sf14_material_fact_delta_safety_slots_rejected_when_new_safety_warning_added(self) -> None:
        """SF-14: Bổ sung cảnh báo an toàn mới (dị ứng/độ tuổi) bị chặn ở `MATERIAL_FACT_DELTA_SAFETY_SLOTS`."""
        bridge, adapter, store, p05_schemas = _make_bridge_and_store()
        service = FallbackRefreshService()
        snap_v1 = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)
        plan = _make_approved_plan()
        cand_v1 = _make_fallback_candidate(snap_v1)
        bound = service.capture_baseline(
            cand_v1, snap_v1, story_plan=plan, verifier=adapter, evaluation_time=T_EVAL
        )

        _bump_all_active_knowledge_version(store, SKU_HONEY, 2)
        safety_chunk = p05_schemas.EvidenceChunk(
            evidence_id="ev-e01-honey-new-allergen",
            tenant_id=TENANT_A,
            sku_id=SKU_HONEY,
            section="safety",
            content="Cảnh báo mới: người dị ứng phấn hoa nên thận trọng khi sử dụng.",
            knowledge_version=2,
            approval_status=p05_schemas.ApprovalStatus.APPROVED,
            provenance=copy.deepcopy(store.facts[SKU_HONEY].provenance),
        )
        store.chunks[safety_chunk.evidence_id] = safety_chunk
        snap_v2 = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)

        outcome = service.select_or_refresh_fallback(
            [bound], fresh_snapshot=snap_v2, story_plan=plan, verifier=adapter, evaluation_time=T_EVAL
        )
        assert outcome.status == "REJECTED"
        assert "MATERIAL_FACT_DELTA_SAFETY_SLOTS" in outcome.failure_reasons

    def test_sf15_cited_chunk_changed_or_unapproved_rejected(self) -> None:
        """SF-15: Chunk đang trích dẫn bị sửa nội dung hoặc hạ `DRAFT` bị chặn ở Bước 3/4."""
        bridge, adapter, store, p05_schemas = _make_bridge_and_store()
        service = FallbackRefreshService()
        snap_v1 = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)
        plan = _make_approved_plan()
        cand_v1 = _make_fallback_candidate(snap_v1)
        bound = service.capture_baseline(
            cand_v1, snap_v1, story_plan=plan, verifier=adapter, evaluation_time=T_EVAL
        )

        # Trường hợp A: Đổi nội dung chunk trích dẫn -> MATERIAL_FACT_DELTA_CITED_CHUNK.
        store_edit = store.clone()
        _bump_all_active_knowledge_version(store_edit, SKU_HONEY, 2)
        store_edit.chunks["ev-e01-honey-origin"] = store_edit.chunks["ev-e01-honey-origin"].model_copy(
            update={"content": "Mật ong hoa cà phê Đắk Lắk thu hoạch trái vụ tại Lâm Đồng."}
        )
        adapter_edit = P05KnowledgeAdapter(store=store_edit, p05_dir=P05_DIR)
        bridge_edit = P05TrustedEvidenceBridge(adapter_edit)
        snap_edit = bridge_edit.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)

        out_edit = service.select_or_refresh_fallback(
            [bound], fresh_snapshot=snap_edit, story_plan=plan, verifier=adapter_edit, evaluation_time=T_EVAL
        )
        assert out_edit.status == "REJECTED"
        assert "MATERIAL_FACT_DELTA_CITED_CHUNK" in out_edit.failure_reasons

        # Trường hợp B: Chunk trích dẫn chuyển sang DRAFT -> P05 trả UNAPPROVED_FACT -> không refresh.
        store_unapp = store.clone()
        _bump_all_active_knowledge_version(store_unapp, SKU_HONEY, 2)
        store_unapp.chunks["ev-e01-honey-origin"] = store_unapp.chunks["ev-e01-honey-origin"].model_copy(
            update={"approval_status": p05_schemas.ApprovalStatus.DRAFT}
        )
        adapter_unapp = P05KnowledgeAdapter(store=store_unapp, p05_dir=P05_DIR)
        bridge_unapp = P05TrustedEvidenceBridge(adapter_unapp)
        snap_unapp = bridge_unapp.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)
        out_unapp = service.select_or_refresh_fallback(
            [bound], fresh_snapshot=snap_unapp, story_plan=plan, verifier=adapter_unapp, evaluation_time=T_EVAL
        )
        assert out_unapp.status == "REJECTED"

    def test_sf16_cited_claim_changed_or_revoked_rejected(self) -> None:
        """SF-16: Claim tự động giải quyết bị sửa nội dung hoặc bị thu hồi (`REJECTED`) -> từ chối refresh."""
        bridge, adapter, store, p05_schemas = _make_bridge_and_store()
        service = FallbackRefreshService()
        snap_v1 = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)
        plan = _make_approved_plan()
        cand_v1 = _make_fallback_candidate(snap_v1)
        bound = service.capture_baseline(
            cand_v1, snap_v1, story_plan=plan, verifier=adapter, evaluation_time=T_EVAL
        )

        # Tìm clm-e01-honey-allowed-01 và chuyển sang REJECTED tại v2.
        _bump_all_active_knowledge_version(store, SKU_HONEY, 2)
        for idx, cl in enumerate(store.claims):
            if cl.claim_id == "clm-e01-honey-allowed-01":
                store.claims[idx] = cl.model_copy(
                    update={"approval_status": p05_schemas.ApprovalStatus.REJECTED}
                )
        snap_v2 = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)

        outcome = service.select_or_refresh_fallback(
            [bound], fresh_snapshot=snap_v2, story_plan=plan, verifier=adapter, evaluation_time=T_EVAL
        )
        assert outcome.status == "REJECTED"
        assert "UNAPPROVED_CITED_CLAIM:clm-e01-honey-allowed-01" in outcome.failure_reasons

    def test_sf17_plan_sha_drift_or_step2_prohibited_claim_rejected(self) -> None:
        """SF-17: Sai `approved_plan_sha256` (sửa `replan_policy`) hoặc dính claim `PROHIBITED` mới bị chặn."""
        bridge, adapter, store, p05_schemas = _make_bridge_and_store()
        service = FallbackRefreshService()
        snap_v1 = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)
        plan_v1 = _make_approved_plan()
        cand_v1 = _make_fallback_candidate(snap_v1)
        verified_c = adapter.verify_candidate(cand_v1, verified_at=T_EVAL).candidate
        bound = service.capture_baseline(
            cand_v1, snap_v1, story_plan=plan_v1, verifier=adapter, evaluation_time=T_EVAL
        )

        # Sửa replan_policy trên plan nhưng giữ nguyên plan_revision -> PLAN_OR_SCOPE_MISMATCH.
        tampered_plan = StoryPlan.model_validate(
            {
                **copy.deepcopy(plan_v1.model_dump()),
                "replan_policy": ReplanFlexibilityPolicy(
                    allow_tactical_replan=True,
                    allow_reorder_within_arc=True,
                    max_replans_per_turn=1,
                ).model_dump(),
            }
        )
        out_plan = service.select_or_refresh_fallback(
            [bound], fresh_snapshot=snap_v1, story_plan=tampered_plan, verifier=adapter, evaluation_time=T_EVAL
        )
        assert out_plan.status == "REJECTED"
        assert "PLAN_OR_SCOPE_MISMATCH" in out_plan.failure_reasons

        # Thêm một PROHIBITED claim ở v2 khớp cụm từ trong fallback -> STEP2_PTG_BLOCKED (hoặc PROHIBITED_CLAIM).
        _bump_all_active_knowledge_version(store, SKU_HONEY, 2)
        store.claims.append(
            p05_schemas.ClaimRegistryEntry(
                claim_id="clm-e01-honey-prohibited-new",
                tenant_id=TENANT_A,
                sku_id=SKU_HONEY,
                claim_text="khai thác chính vụ tại Cư M'gar",
                category=p05_schemas.ClaimCategory.PROHIBITED,
                evidence_ids=[],
                requires_ocop_verified=False,
                approval_status=p05_schemas.ApprovalStatus.APPROVED,
                knowledge_version=2,
                provenance=copy.deepcopy(store.facts[SKU_HONEY].provenance),
            )
        )
        snap_v2 = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)
        out_prohib = service.select_or_refresh_fallback(
            [bound], fresh_snapshot=snap_v2, story_plan=plan_v1, verifier=adapter, evaluation_time=T_EVAL
        )
        assert out_prohib.status == "REJECTED"

    def test_sf18_topic_independent_turn_authorized_guardrails(self) -> None:
        """SF-18 (`GA-T06-05`): Kiểm soát chặt `topic_independent_turn_authorized=True` và QPG mandatory topic uncertainty."""
        bridge, adapter, store, _ = _make_bridge_and_store()
        service = FallbackRefreshService()
        snap_v1 = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)

        # Plan có topic mandatory gắn với `ev-e01-honey-usage` (chứa cảnh báo trẻ em dưới 1 tuổi).
        plan_mandatory = _make_approved_plan(
            topic_fact_refs=["ev-e01-honey-usage"],
            topic_talking_points=["Lưu ý không dùng cho trẻ em dưới 1 tuổi"],
            is_mandatory=True,
        )
        cand_v1 = _make_fallback_candidate(snap_v1)
        bound = service.capture_baseline(
            cand_v1, snap_v1, story_plan=plan_mandatory, verifier=adapter, evaluation_time=T_EVAL
        )

        # 1. Mặc định topic_independent_turn_authorized=False -> QPG chặn UNCERTAIN vì fallback chưa phủ requirement của mandatory topic!
        out_false = service.select_or_refresh_fallback(
            [bound],
            fresh_snapshot=snap_v1,
            story_plan=plan_mandatory,
            verifier=adapter,
            evaluation_time=T_EVAL,
            topic_independent_turn_authorized=False,
        )
        assert out_false.status == "REJECTED"
        assert "T04_QPG_UNCERTAIN" in out_false.failure_reasons

        # 2. Khi topic_independent_turn_authorized=True trên fallback chuẩn -> được phép qua!
        out_true = service.select_or_refresh_fallback(
            [bound],
            fresh_snapshot=snap_v1,
            story_plan=plan_mandatory,
            verifier=adapter,
            evaluation_time=T_EVAL,
            topic_independent_turn_authorized=True,
        )
        assert out_true.status == "VERIFIED_DIRECT"

        # 3. Nếu covered_topic_ids khác rỗng mà đặt topic_independent_turn_authorized=True -> từ chối!
        cand_with_topic = _make_fallback_candidate(
            snap_v1,
            candidate_id="fb-with-topic",
            covered_topic_ids=["topic-honey-intro"],
        )
        bound_with_topic = service.capture_baseline(
            cand_with_topic, snap_v1, story_plan=plan_mandatory, verifier=adapter, evaluation_time=T_EVAL
        )
        out_unauth = service.select_or_refresh_fallback(
            [bound_with_topic],
            fresh_snapshot=snap_v1,
            story_plan=plan_mandatory,
            verifier=adapter,
            evaluation_time=T_EVAL,
            topic_independent_turn_authorized=True,
        )
        assert out_unauth.status == "REJECTED"
        assert "TOPIC_INDEPENDENT_TURN_UNAUTHORIZED" in out_unauth.failure_reasons

    def test_sf19_pre_step8_concurrent_drift_and_step8_hash_mismatch_rejected(self) -> None:
        """SF-19: Phát hiện trôi phiên bản ngay trước Bước 8 (`REFRESH_CONCURRENT_VERSION_DRIFT`) và biến đổi hash/checked_versions ở Bước 8."""
        bridge, adapter, store, _ = _make_bridge_and_store()
        service = FallbackRefreshService()
        snap_v1 = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)
        plan = _make_approved_plan()
        cand_v1 = _make_fallback_candidate(snap_v1)
        bound = service.capture_baseline(
            cand_v1, snap_v1, story_plan=plan, verifier=adapter, evaluation_time=T_EVAL
        )

        # Nâng v2 sạch để vào đường làm mới.
        _bump_all_active_knowledge_version(store, SKU_HONEY, 2)
        snap_v2 = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)

        # Kịch bản A: Giả lập bridge phát hiện store vừa nhảy lên v3 trước Bước 8.
        class _DriftingBridge(P05TrustedEvidenceBridge):
            def acquire_coherent_sku_snapshot(self, tenant_id: str, sku_id: str, **kwargs: Any) -> CoherentRuntimeEvidenceSnapshot:
                _bump_all_active_knowledge_version(store, SKU_HONEY, 3)
                return super().acquire_coherent_sku_snapshot(tenant_id, sku_id, **kwargs)

        drifting_bridge = _DriftingBridge(adapter)
        out_drift = service.select_or_refresh_fallback(
            [bound],
            fresh_snapshot=snap_v2,
            story_plan=plan,
            verifier=adapter,
            evaluation_time=T_EVAL,
            evidence_bridge=drifting_bridge,
        )
        assert out_drift.status == "REJECTED"
        assert "REFRESH_CONCURRENT_VERSION_DRIFT" in out_drift.failure_reasons

        # Kịch bản B: Verifier tự ý sửa text sau khi đã nhận refreshed_draft -> STEP8_TEXT_MUTATED / STEP8_CANDIDATE_HASH_MISMATCH.
        class _MutatingVerifier(KnowledgeVerifierPort):
            def get_sku_evidence(self, tenant_id: str, sku_id: str, at_time: Optional[datetime] = None) -> SkuEvidenceView:
                return adapter.get_sku_evidence(tenant_id, sku_id, at_time=at_time)

            def verify_candidate(self, candidate: SpeechCandidate, verified_at: Optional[datetime] = None) -> CandidateVerificationResult:
                if candidate.sku_bindings[0].knowledge_version == 1:
                    return CandidateVerificationResult(
                        status=CandidateVerificationStatus.REJECTED,
                        candidate=candidate.mark_rejected(["STALE_KNOWLEDGE_VERSION"]),
                        reasons=("STALE_KNOWLEDGE_VERSION",),
                    )
                tampered_cand = SpeechCandidate.model_validate(
                    {
                        **copy.deepcopy(candidate.model_dump()),
                        "text": candidate.text + " (đã sửa lén)",
                    }
                ).mark_verified("mock-allow", verified_at or T_EVAL)
                return CandidateVerificationResult(
                    status=CandidateVerificationStatus.VERIFIED,
                    candidate=tampered_cand,
                    gate_decision_id="mock-allow",
                    per_sku_decisions={
                        SKU_HONEY: {
                            "status": "ALLOW",
                            "checked_knowledge_version": snap_v2.snapshot_versions.knowledge_version,
                            "checked_ocop_version": snap_v2.snapshot_versions.ocop_version,
                            "checked_rights_version": snap_v2.snapshot_versions.rights_version,
                        }
                    },
                )

        out_mut = service.select_or_refresh_fallback(
            [bound],
            fresh_snapshot=snap_v2,
            story_plan=plan,
            verifier=_MutatingVerifier(),
            evaluation_time=T_EVAL,
        )
        assert out_mut.status == "REJECTED"
        assert "STEP8_CANDIDATE_HASH_MISMATCH" in out_mut.failure_reasons

    def test_sf20_historical_baseline_reconstruction_repetition_filter_and_tamper_seal(self) -> None:
        """SF-20: Tái dựng baseline từ snapshot lịch sử không có seal, lọc lặp và chặn seal baseline giả mạo."""
        bridge, adapter, store, _ = _make_bridge_and_store()
        service = FallbackRefreshService()
        snap_v1 = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)
        plan = _make_approved_plan()
        cand_v1 = _make_fallback_candidate(snap_v1)

        # Snapshot lịch sử đọc lại sau restart (integrity_seal=None).
        hist_snap_v1 = snap_v1.model_copy(update={"integrity_seal": None})
        reconstructed = service.reconstruct_baseline_from_historical_snapshot(
            cand_v1,
            hist_snap_v1,
            story_plan=plan,
            verifier=adapter,
            historical_evaluation_time=T_EVAL,
        )
        assert reconstructed.baseline.provenance_kind == "RECONSTRUCTED_FROM_AUTHORITATIVE_HISTORY"

        # 1. Lọc lặp qua excluded_normalized_texts.
        out_excl = service.select_or_refresh_fallback(
            [reconstructed],
            fresh_snapshot=snap_v1,
            story_plan=plan,
            verifier=adapter,
            evaluation_time=T_EVAL,
            excluded_normalized_texts=[cand_v1.text],
        )
        assert out_excl.status == "REJECTED"
        assert "EXCLUDED_REPEATED_FALLBACK_TEXT" in out_excl.failure_reasons

        # 2. Tamper integrity_seal trên baseline -> UNTRUSTED_BASELINE_SEAL.
        tampered_baseline = reconstructed.baseline.model_copy(update={"integrity_seal": None})
        tampered_bound = BoundFallbackCandidate(candidate=cand_v1, baseline=tampered_baseline)
        out_bad_seal = service.select_or_refresh_fallback(
            [tampered_bound],
            fresh_snapshot=snap_v1,
            story_plan=plan,
            verifier=adapter,
            evaluation_time=T_EVAL,
        )
        assert out_bad_seal.status == "REJECTED"
        assert "UNTRUSTED_BASELINE_SEAL" in out_bad_seal.failure_reasons

        # 3. Tamper integrity_seal trên fresh_snapshot -> UNTRUSTED_FRESH_SNAPSHOT_*.
        out_bad_fresh = service.select_or_refresh_fallback(
            [reconstructed],
            fresh_snapshot=hist_snap_v1,
            story_plan=plan,
            verifier=adapter,
            evaluation_time=T_EVAL,
        )
        assert out_bad_fresh.status == "REJECTED"
        assert any(r.startswith("UNTRUSTED_FRESH_SNAPSHOT_") for r in out_bad_fresh.failure_reasons)

    def test_sf21_direct_missing_per_sku_decision_step2_ptg_blocked_and_ack_revision_mismatch(
        self,
    ) -> None:
        """F-05 / F-07 / F-09: `DIRECT_MISSING_CHECKED_VERSIONS`, cô lập `STEP2_PTG_BLOCKED` và chặn lệch `plan_revision` ACK."""
        bridge, adapter, store, p05_schemas = _make_bridge_and_store()
        service = FallbackRefreshService()
        snap_v1 = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)
        plan_v1 = _make_approved_plan(plan_revision=1)
        cand_v1 = _make_fallback_candidate(snap_v1)
        verified_c = adapter.verify_candidate(cand_v1, verified_at=T_EVAL).candidate
        bound = service.capture_baseline(
            cand_v1, snap_v1, story_plan=plan_v1, verifier=adapter, evaluation_time=T_EVAL
        )

        # 1. F-05: VERIFIED nhưng thiếu per_sku_decisions[SKU_HONEY] -> từ chối fail-closed DIRECT_MISSING_CHECKED_VERSIONS.
        class _MissingPerSkuVerifier(KnowledgeVerifierPort):
            def get_sku_evidence(self, tenant_id: str, sku_id: str, *, at_time: Any = None) -> SkuEvidenceView:
                return adapter.get_sku_evidence(tenant_id, sku_id, at_time=at_time)

            def verify_candidate(
                self, candidate: SpeechCandidate, *, verified_at: Any = None
            ) -> CandidateVerificationResult:
                real = adapter.verify_candidate(candidate, verified_at=verified_at)
                return real.model_copy(update={"per_sku_decisions": {}})

        out_missing_dec = service.select_or_refresh_fallback(
            [bound],
            fresh_snapshot=snap_v1,
            story_plan=plan_v1,
            verifier=_MissingPerSkuVerifier(),
            evaluation_time=T_EVAL,
        )
        assert out_missing_dec.status == "REJECTED"
        assert out_missing_dec.refresh_attempted is False
        assert "DIRECT_MISSING_CHECKED_VERSIONS" in out_missing_dec.failure_reasons

        # 2. F-07: Cô lập Bước 2 STEP2_PTG_BLOCKED (verifier giả lập trả STALE_KNOWLEDGE_VERSION thuần túy để đi vào Bước 2).
        _bump_all_active_knowledge_version(store, SKU_HONEY, 2)
        store.claims.append(
            p05_schemas.ClaimRegistryEntry(
                claim_id="clm-e01-honey-prohibited-step2",
                tenant_id=TENANT_A,
                sku_id=SKU_HONEY,
                claim_text="khai thác chính vụ tại Cư M'gar",
                category=p05_schemas.ClaimCategory.PROHIBITED,
                evidence_ids=[],
                requires_ocop_verified=False,
                approval_status=p05_schemas.ApprovalStatus.APPROVED,
                knowledge_version=2,
                provenance=copy.deepcopy(store.facts[SKU_HONEY].provenance),
            )
        )
        snap_v2 = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)

        class _StaleOnlyVerifier(KnowledgeVerifierPort):
            def get_sku_evidence(self, tenant_id: str, sku_id: str, *, at_time: Any = None) -> SkuEvidenceView:
                return adapter.get_sku_evidence(tenant_id, sku_id, at_time=at_time)

            def verify_candidate(
                self, candidate: SpeechCandidate, *, verified_at: Any = None
            ) -> CandidateVerificationResult:
                return CandidateVerificationResult(
                    status=CandidateVerificationStatus.REJECTED,
                    reasons=("STALE_KNOWLEDGE_VERSION",),
                    candidate=candidate.mark_rejected(["STALE_KNOWLEDGE_VERSION"]),
                    per_sku_decisions={},
                )

        out_step2 = service.select_or_refresh_fallback(
            [bound],
            fresh_snapshot=snap_v2,
            story_plan=plan_v1,
            verifier=_StaleOnlyVerifier(),
            evaluation_time=T_EVAL,
        )
        assert out_step2.status == "REJECTED"
        assert out_step2.refresh_attempted is True
        assert "STEP2_PTG_BLOCKED" in out_step2.failure_reasons

        # 3. F-09: apply_authoritative_playback_ack chặn checkpoint lệch plan_revision.
        clock = VirtualClock(T_EVAL)
        bus = MockPlaybackAckBus(clock=clock, simulation_run_id="sim-rev-check")
        harness = SimulatedPlaybackHarness(
            initial_checkpoint=StoryCheckpoint(
                tenant_id=TENANT_A,
                session_id=SESSION_A,
                session_epoch=1,
                plan_id=PLAN_A,
                plan_revision=1,
                active_sku_id=SKU_HONEY,
                current_arc_id="arc-honey-01",
                next_topic_id="topic-honey-intro",
                updated_at=T_EVAL,
            ),
            expected_simulation_run_id="sim-rev-check",
            played_history_window_size=2,
            story_plan=plan_v1,
        )
        harness.register_pending_turn("turn-rev-1", verified_c, plan_revision=1)
        ack_v1 = bus.dispatch_turn(verified_c, "turn-rev-1", plan_revision=1)
        apply_v1 = harness.apply_ack(ack_v1)

        plan_v2 = _make_approved_plan(plan_revision=2)
        mgr_v2 = E04RecoveryStateManager.initialize(plan_v2, session_epoch=1, active_sku_id=SKU_HONEY)
        with pytest.raises(ValueError, match="plan_revision"):
            mgr_v2.apply_authoritative_playback_ack(ack_v1, apply_v1, attempted_turn_index=0)
