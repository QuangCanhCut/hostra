"""Kiểm thử đơn vị pipeline kiểm chứng B4 (`check_guardrails`, `verify_p05`, `pre_dispatch`) & TOCTOU (`§27` Scenarios 01..16).

1. File này giải quyết vấn đề gì?
   Xác minh trọn vẹn 16 kịch bản an toàn nội dung, phân loại 7 mức ưu tiên, bảo toàn sự thật
   quản trị, chống giả mạo snapshot (`GBI-T06-05`), chống TOCTOU tại Checkpoint 2 (`verify_p05`)
   và Checkpoint 3 (`pre_dispatch`) theo đặc tả `P06-E04-T06`.
2. Trách nhiệm chính của module là gì?
   Kiểm thử `E04VerificationPipeline` (`run_guardrails`, `run_checkpoint2_verify_p05`,
   `run_checkpoint3_pre_dispatch`), `run_check_guardrails`, và `run_verify_p05`.
3. Module này liên kết với các thành phần nào?
   Nhập `E04VerificationPipeline`, `run_check_guardrails`, `run_verify_p05`, `E04GraphRuntimeDeps`,
   `E04TurnExecutionContext`, `E04FailurePriority`, `P05TrustedEvidenceBridge`, `P05KnowledgeAdapter`,
   `TurnBudgetManager`, và `MockLLMProvider`.
4. Input và output chính là gì?
   Input là `StoryPlan`, `AgentState`, `VersionedKnowledgeStore`, `SpeechCandidate`, và `FakeClock`;
   Output là kết quả kiểm thử pytest tất định 100% offline.
5. Có những constraints hoặc invariants quan trọng nào?
   - Luôn gọi `verify_coherent_snapshot_trust(..., require_process_seal=True)` ở runtime.
   - Không bao giờ áp dụng ngoại lệ fallback refresh cho `PROACTIVE_STORY` hoặc `RESUME_BRIDGE`.
   - Không bỏ qua `Valid-Last-Call` trước deadline, và fail-closed khi deadline đã hết.
"""

from __future__ import annotations

import copy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from p06.adapters import (
    CandidateVerificationResult,
    KnowledgeVerifierPort,
    P05KnowledgeAdapter,
    P05TrustedEvidenceBridge,
)
from p06.adapters.p05_knowledge_adapter import _load_p05_modules
from p06.agent.e04.budget_manager import TurnBudgetManager
from p06.agent.e04.deps import E04GraphRuntimeDeps, E04TurnExecutionContext
from p06.agent.e04.failure_routing import E04FailurePriority
from p06.agent.e04.nodes.check_guardrails import run_check_guardrails
from p06.agent.e04.nodes.verify_p05 import run_verify_p05
from p06.agent.e04.recovery_state import compute_full_e04_story_plan_sha256
from p06.agent.e04.verification_pipeline import E04VerificationPipeline
from p06.guardrails import (
    FallbackRefreshService,
    ProhibitedTopicGuard,
    QualifierPreservationGuard,
    compute_candidate_content_hash,
)
from p06.memory.repetition_detector import RepetitionDetector
from p06.providers.base import CallRole
from p06.providers.mock_provider import MockLLMProvider
from p06.schemas import (
    AgentState,
    AgentTurnOutcome,
    CandidateOrigin,
    CandidateVerificationStatus,
    CoverageMode,
    ProposedResponseCoverage,
    ReplanFlexibilityPolicy,
    SpeechCandidate,
    StoryArc,
    StoryCheckpoint,
    StoryChunk,
    StoryChunkRole,
    StoryPlan,
    StoryPlanApprovalStatus,
    StoryTopic,
    TargetScopeMode,
    TopicBlockReason,
    TurnBudgetConfig,
)
from p06.simulation.virtual_clock import VirtualClock

P06_ROOT: Path = Path(__file__).resolve().parents[3]
E01_SEED_PATH: Path = P06_ROOT / "data" / "products" / "e01_verified_skus.json"
P05_DIR: Path = P06_ROOT.parent / "knowledge-verification"

TENANT_A = "tenant-p06-poc-01"
SESSION_A = "sess-b4-01"
PLAN_A = "plan-b4-01"
SKU_HONEY = "SKU-HONEY-01"
SKU_TEA = "SKU-TEA-02"
T_APPROVED = datetime(2026, 11, 27, 9, 0, tzinfo=timezone.utc)
T_EVAL = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)


class _FakeMonotonicClock:
    def __init__(self, initial: float = 100.0) -> None:
        self._now = initial

    def __call__(self) -> float:
        return self._now

    def advance(self, sec: float) -> None:
        self._now += sec

    def sleep(self, sec: float) -> None:
        if sec > 0.0:
            self._now += sec


def _make_bridge_and_store() -> tuple[P05TrustedEvidenceBridge, P05KnowledgeAdapter, Any, Any]:
    p05_schemas, p05_gate = _load_p05_modules(P05_DIR)
    store = p05_gate.VersionedKnowledgeStore.from_seed_file(E01_SEED_PATH).clone()
    adapter = P05KnowledgeAdapter(store=store, p05_dir=P05_DIR)
    bridge = P05TrustedEvidenceBridge(adapter)
    return bridge, adapter, store, p05_schemas


def _make_approved_plan(
    *,
    topic_title: str = "Giới thiệu nguồn gốc mật ong hoa cà phê",
    talking_points: list[str] | None = None,
    prohibited_topics: list[str] | None = None,
    approval_status: StoryPlanApprovalStatus = StoryPlanApprovalStatus.APPROVED,
    pinned_sku_ids: list[str] | None = None,
    allowed_claim_ids: list[str] | None = None,
) -> StoryPlan:
    topic = StoryTopic(
        topic_id="topic-honey-origin",
        title=topic_title,
        sku_id=SKU_HONEY,
        is_mandatory=True,
        fact_refs=["ev-e01-honey-origin"],
        allowed_claim_ids=[] if allowed_claim_ids is None else allowed_claim_ids,
        talking_points=(
            ["Mật ong hoa cà phê Đắk Lắk nguyên chất"]
            if talking_points is None
            else talking_points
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
    skus = [SKU_HONEY, SKU_TEA] if pinned_sku_ids is None else pinned_sku_ids
    kv_map = {s: 1 for s in skus}
    return StoryPlan(
        plan_id=PLAN_A,
        tenant_id=TENANT_A,
        session_id=SESSION_A,
        plan_revision=1,
        approval_status=approval_status,
        approved_by="owner-01" if approval_status == StoryPlanApprovalStatus.APPROVED else None,
        approved_at=T_APPROVED if approval_status == StoryPlanApprovalStatus.APPROVED else None,
        session_goal="Giới thiệu sản phẩm mật ong Đắk Lắk trung thực.",
        pinned_sku_ids=skus,
        mandatory_messages=[],
        prohibited_topics=[] if prohibited_topics is None else prohibited_topics,
        knowledge_versions_by_sku=kv_map,
        arcs=[arc],
        is_synthetic=True,
        replan_policy=ReplanFlexibilityPolicy(),
    )


def _make_draft_candidate(
    snapshot: Any,
    *,
    candidate_id: str = "cand-b4-01",
    text: str = (
        "Mật ong hoa cà phê Đắk Lắk chai thủy tinh 500ml giá niêm yết 159.000đ, "
        "khai thác tại Cư M'gar."
    ),
    cited_evidence_ids: list[str] | None = None,
    stated_price_vnd: Optional[int] = 159000,
    mentions_ocop: bool = False,
    origin: CandidateOrigin = CandidateOrigin.PROACTIVE_STORY,
    scope_mode: TargetScopeMode = TargetScopeMode.SINGLE_SKU,
    covered_topic_ids: list[str] | None = None,
    session_epoch: int = 1,
    tenant_id: Optional[str] = None,
    session_id: Optional[str] = None,
) -> SpeechCandidate:
    binding = snapshot.view.to_version_binding(
        cited_evidence_ids=(
            ["ev-e01-honey-origin"] if cited_evidence_ids is None else cited_evidence_ids
        ),
        stated_price_vnd=stated_price_vnd,
        mentions_ocop=mentions_ocop,
    )
    eff_topics = ["topic-honey-origin"] if covered_topic_ids is None else covered_topic_ids
    return SpeechCandidate(
        candidate_id=candidate_id,
        tenant_id=tenant_id or snapshot.tenant_id,
        session_id=session_id or SESSION_A,
        session_epoch=session_epoch,
        origin=origin,
        source_chunk_id="chunk-b4-01" if origin == CandidateOrigin.PROACTIVE_STORY else None,
        scope_mode=scope_mode,
        sku_refs=[snapshot.sku_id] if scope_mode == TargetScopeMode.SINGLE_SKU else [],
        sku_bindings=[binding] if scope_mode == TargetScopeMode.SINGLE_SKU else [],
        policy_version=1 if scope_mode == TargetScopeMode.SHOP_WIDE_POLICY else None,
        session_rights_version=1,
        intent="storytelling",
        text=text,
        estimated_duration_sec=8.0,
        proposed_coverage=ProposedResponseCoverage(
            covered_topic_ids=eff_topics,
            covered_intents=["storytelling"],
            coverage_mode=CoverageMode.FULL,
        ),
    )


def _make_state_deps_ctx(
    *,
    bridge: P05TrustedEvidenceBridge,
    verifier: KnowledgeVerifierPort,
    plan: StoryPlan,
    snapshot: Any,
    draft_candidate: Optional[SpeechCandidate] = None,
    budget_config: Optional[TurnBudgetConfig] = None,
    fake_clock: Optional[_FakeMonotonicClock] = None,
    catalog_sku_ids: tuple[str, ...] = (SKU_HONEY, SKU_TEA),
) -> tuple[AgentState, E04GraphRuntimeDeps, E04TurnExecutionContext]:
    topic = plan.arcs[0].topics[0]
    draft_chunk = (
        StoryChunk(
            chunk_id="chunk-b4-01",
            plan_id=plan.plan_id,
            plan_revision=plan.plan_revision,
            arc_id=plan.arcs[0].arc_id,
            topic_id=topic.topic_id,
            sequence_index=0,
            role=StoryChunkRole.FACT_HIGHLIGHT,
            sku_id=SKU_HONEY,
            text=draft_candidate.text,
            cited_evidence_ids=["ev-e01-honey-origin"],
            estimated_duration_sec=8.0,
        )
        if draft_candidate is not None
        else None
    )
    state = AgentState(
        tenant_id=TENANT_A,
        session_id=SESSION_A,
        session_epoch=1,
        active_sku_id=SKU_HONEY,
        story_plan=plan,
        story_checkpoint=StoryCheckpoint(
            tenant_id=TENANT_A,
            session_id=SESSION_A,
            session_epoch=1,
            plan_id=plan.plan_id,
            plan_revision=plan.plan_revision,
            active_sku_id=SKU_HONEY,
            current_arc_id=plan.arcs[0].arc_id,
            next_topic_id=topic.topic_id,
        ),
        selected_arc_id=plan.arcs[0].arc_id,
        selected_topic_id=topic.topic_id,
        draft_chunk=draft_chunk,
        draft_candidate=draft_candidate,
    )
    cfg = budget_config or TurnBudgetConfig.c1_research_default()
    mono = fake_clock or _FakeMonotonicClock()
    deps = E04GraphRuntimeDeps(
        llm_provider=MockLLMProvider(),
        knowledge_verifier=verifier,
        evidence_bridge=bridge,
        repetition_detector=RepetitionDetector(),
        fallback_service=FallbackRefreshService(),
        bound_fallback_candidates=(),
        clock=VirtualClock(start_at=T_EVAL),
        turn_budget_config=cfg,
        catalog_sku_ids=catalog_sku_ids,
        monotonic_clock=mono,
        sleep_fn=mono.sleep,
    )
    mgr = TurnBudgetManager(
        cfg,
        approved_replan_policy=plan.replan_policy,
        tenant_id=TENANT_A,
        session_id=SESSION_A,
        session_epoch=1,
        plan_id=plan.plan_id,
        plan_revision=plan.plan_revision,
        turn_id="turn-b4-01",
        approved_plan_sha256=compute_full_e04_story_plan_sha256(plan),
        active_sku_id=SKU_HONEY,
        monotonic_clock=mono,
        sleep_fn=mono.sleep,
    )
    ctx = E04TurnExecutionContext(
        turn_id="turn-b4-01",
        budget_manager=mgr,
        approved_plan_sha256=compute_full_e04_story_plan_sha256(plan),
        current_snapshot=snapshot,
        selected_topic=topic,
        selected_arc_id=plan.arcs[0].arc_id,
    )
    return state, deps, ctx


class TestSafetyPipelineAndToctou:
    """16 kịch bản kiểm định B4 cho `E04VerificationPipeline`, `check_guardrails`, `verify_p05` và Checkpoint 3."""

    def test_01_happy_path_full_pipeline_cp1_cp2_cp3(self) -> None:
        """SC-01: Luồng chuẩn đi qua `run_check_guardrails` -> `run_verify_p05` -> `run_checkpoint3_pre_dispatch`."""
        bridge, adapter, _, _ = _make_bridge_and_store()
        snap = bridge.acquire_coherent_sku_snapshot(
            TENANT_A, SKU_HONEY, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY, SKU_TEA)
        )
        plan = _make_approved_plan()
        cand = _make_draft_candidate(snap)
        state, deps, ctx = _make_state_deps_ctx(
            bridge=bridge, verifier=adapter, plan=plan, snapshot=snap, draft_candidate=cand
        )

        u1 = run_check_guardrails(state, deps, ctx)
        state = state.validated_update(**u1)
        assert ctx.last_guardrail_bundle is not None
        assert ctx.last_guardrail_bundle.passed is True
        assert ctx.last_failure is None
        assert state.node_trace == ["check_guardrails"]

        u2 = run_verify_p05(state, deps, ctx)
        state = state.validated_update(**u2)
        assert state.turn_outcome == AgentTurnOutcome.VERIFIED_READY
        assert state.verified_candidate is not None
        assert state.verified_candidate.is_ready_for_tts()
        assert ctx.verification_provenance is not None
        assert ctx.verification_provenance.p05_gate_decision_id == state.verified_candidate.verified_by_gate_decision_id
        assert len(ctx.p05_decisions) == 1
        assert ctx.p05_decisions[0].status == "VERIFIED"

        pipeline = E04VerificationPipeline.from_deps(deps)
        cp3 = pipeline.run_checkpoint3_pre_dispatch(
            candidate=state.verified_candidate,
            story_plan=state.story_plan,
            active_sku_id=state.active_sku_id,
            deps=deps,
            previous_provenance=ctx.verification_provenance,
            session_epoch=state.session_epoch,
            topic=ctx.selected_topic,
            draft_role=StoryChunkRole.FACT_HIGHLIGHT,
            evaluation_time=T_EVAL,
            is_fallback_candidate=False,
        )
        assert cp3.admitted is True
        assert cp3.is_playback_completed is False
        assert cp3.pre_commit_reverification_id is not None
        assert cp3.provenance is not None
        assert cp3.provenance.has_p05_decision is True
        assert cp3.provenance.pre_commit_reverification_id == cp3.pre_commit_reverification_id

    def test_02_untrusted_or_unsealed_snapshot_rejected_everywhere(self) -> None:
        """SC-02 (`GBI-T06-05`): Snapshot thiếu seal / bị giả mạo bị từ chối ở CP1, CP2 và CP3."""
        bridge, adapter, _, _ = _make_bridge_and_store()
        snap = bridge.acquire_coherent_sku_snapshot(
            TENANT_A, SKU_HONEY, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY, SKU_TEA)
        )
        tampered_payload = copy.deepcopy(snap.model_dump())
        tampered_payload["integrity_seal"] = "0" * 64
        forged_snap = type(snap).model_validate(tampered_payload)

        plan = _make_approved_plan()
        cand = _make_draft_candidate(snap)
        pipeline = E04VerificationPipeline()

        bundle = pipeline.run_guardrails(
            candidate=cand,
            story_plan=plan,
            snapshot=forged_snap,
            active_sku_id=SKU_HONEY,
            session_epoch=1,
            evaluation_time=T_EVAL,
        )
        assert bundle.passed is False
        assert bundle.failure is not None
        assert bundle.failure.priority == E04FailurePriority.P1_SECURITY_PLAN_RIGHTS
        assert "INVALID_SNAPSHOT_SEAL" in bundle.reason_codes

        class _ForgedBridge(P05TrustedEvidenceBridge):
            def acquire_coherent_sku_snapshot(self, tenant_id: str, sku_id: str, **kwargs: Any) -> Any:
                return forged_snap

        good_bundle = pipeline.run_guardrails(
            candidate=cand,
            story_plan=plan,
            snapshot=snap,
            active_sku_id=SKU_HONEY,
            session_epoch=1,
            evaluation_time=T_EVAL,
        )
        assert good_bundle.passed is True
        forged_bridge = _ForgedBridge(adapter)
        cp2 = pipeline.run_checkpoint2_verify_p05(
            candidate=cand,
            story_plan=plan,
            active_sku_id=SKU_HONEY,
            evidence_bridge=forged_bridge,
            knowledge_verifier=adapter,
            guardrail_bundle=good_bundle,
            expected_snapshot=snap,
            session_epoch=1,
            evaluation_time=T_EVAL,
        )
        assert cp2.passed is False
        assert cp2.failure is not None
        assert cp2.failure.priority == E04FailurePriority.P1_SECURITY_PLAN_RIGHTS

        verified_cand = adapter.verify_candidate(cand, verified_at=T_EVAL).candidate
        cp3 = pipeline.run_checkpoint3_pre_dispatch(
            candidate=verified_cand,
            story_plan=plan,
            active_sku_id=SKU_HONEY,
            evidence_bridge=forged_bridge,
            knowledge_verifier=adapter,
            session_epoch=1,
            evaluation_time=T_EVAL,
        )
        assert cp3.admitted is False
        assert cp3.failure is not None
        assert cp3.failure.priority == E04FailurePriority.P1_SECURITY_PLAN_RIGHTS

    def test_03_plan_authority_sku_pin_epoch_and_draft_status_violations(self) -> None:
        """SC-03: Chặn kế hoạch chưa APPROVED, SKU không ghim, lệch epoch/tenant và candidate không ở DRAFT."""
        bridge, adapter, _, _ = _make_bridge_and_store()
        snap = bridge.acquire_coherent_sku_snapshot(
            TENANT_A, SKU_HONEY, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY, SKU_TEA)
        )
        pipeline = E04VerificationPipeline()
        plan = _make_approved_plan()
        cand = _make_draft_candidate(snap)

        draft_plan = _make_approved_plan(approval_status=StoryPlanApprovalStatus.DRAFT)
        b_unapproved = pipeline.run_guardrails(
            candidate=cand, story_plan=draft_plan, snapshot=snap, active_sku_id=SKU_HONEY, session_epoch=1, evaluation_time=T_EVAL
        )
        assert not b_unapproved.passed
        assert b_unapproved.failure is not None
        assert b_unapproved.failure.code == "PLAN_NOT_APPROVED"

        b_unpinned = pipeline.run_guardrails(
            candidate=cand, story_plan=plan, snapshot=snap, active_sku_id="SKU-UNPINNED", session_epoch=1, evaluation_time=T_EVAL
        )
        assert not b_unpinned.passed
        assert b_unpinned.failure is not None
        assert b_unpinned.failure.code == "ACTIVE_SKU_NOT_PINNED"

        cand_bad_epoch = _make_draft_candidate(snap, session_epoch=9)
        b_epoch = pipeline.run_guardrails(
            candidate=cand_bad_epoch, story_plan=plan, snapshot=snap, active_sku_id=SKU_HONEY, session_epoch=1, evaluation_time=T_EVAL
        )
        assert not b_epoch.passed
        assert b_epoch.failure is not None
        assert b_epoch.failure.code == "SESSION_EPOCH_MISMATCH"

        verified_cand = adapter.verify_candidate(cand, verified_at=T_EVAL).candidate
        b_not_draft = pipeline.run_guardrails(
            candidate=verified_cand, story_plan=plan, snapshot=snap, active_sku_id=SKU_HONEY, session_epoch=1, evaluation_time=T_EVAL
        )
        assert not b_not_draft.passed
        assert b_not_draft.failure is not None
        assert b_not_draft.failure.code == "DRAFT_STATUS_VIOLATION"

    def test_04_t03_confirmed_conflict_vs_uncertain_ambiguous(self) -> None:
        """SC-04: T03 `CONFIRMED_CONFLICT` giữ sự thật quản trị; `UNCERTAIN_AMBIGUOUS` fail-closed không bịa block."""
        bridge, adapter, store, p05_schemas = _make_bridge_and_store()
        conflict_chunk = p05_schemas.EvidenceChunk(
            evidence_id="ev-e01-honey-price-conflict",
            tenant_id=TENANT_A,
            sku_id=SKU_HONEY,
            section="pricing",
            content="Giá niêm yết của Mật ong hoa cà phê 500ml là 199.000đ.",
            knowledge_version=1,
            approval_status=p05_schemas.ApprovalStatus.APPROVED,
            provenance=copy.deepcopy(store.facts[SKU_HONEY].provenance),
        )
        store.chunks[conflict_chunk.evidence_id] = conflict_chunk
        snap = bridge.acquire_coherent_sku_snapshot(
            TENANT_A, SKU_HONEY, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY, SKU_TEA)
        )
        plan = _make_approved_plan()
        cand = _make_draft_candidate(snap)
        state, deps, ctx = _make_state_deps_ctx(
            bridge=bridge, verifier=adapter, plan=plan, snapshot=snap, draft_candidate=cand
        )

        u = run_check_guardrails(state, deps, ctx)
        assert ctx.last_guardrail_bundle is not None
        assert ctx.last_guardrail_bundle.passed is False
        assert ctx.last_failure is not None
        assert ctx.last_failure.priority == E04FailurePriority.P4_CONFLICT_OR_PROHIBITED_POLICY
        assert ctx.last_failure.creates_topic_block_reason == TopicBlockReason.CONTRADICTORY_EVIDENCE
        assert ctx.last_failure.preserves_confirmed_governance_fact is True
        assert ctx.confirmed_governance_reasons
        assert u["rewrite_budget"].last_failure_reasons

        # Trường hợp UNCERTAIN_AMBIGUOUS: trích dẫn mơ hồ đơn nguồn -> không tự bịa CONTRADICTORY_EVIDENCE.
        bridge2, adapter2, _, _ = _make_bridge_and_store()
        snap2 = bridge2.acquire_coherent_sku_snapshot(
            TENANT_A, SKU_HONEY, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY, SKU_TEA)
        )
        cand_ambig = _make_draft_candidate(
            snap2,
            text="Sản phẩm này chai thủy tinh 500ml giá 159.000đ hoặc loại kia giá khác tại Cư M'gar.",
        )
        state2, deps2, ctx2 = _make_state_deps_ctx(
            bridge=bridge2, verifier=adapter2, plan=plan, snapshot=snap2, draft_candidate=cand_ambig
        )
        run_check_guardrails(state2, deps2, ctx2)
        assert ctx2.last_failure is not None
        assert ctx2.last_failure.creates_topic_block_reason != TopicBlockReason.CONTRADICTORY_EVIDENCE
        assert ctx2.confirmed_governance_reasons == []

    def test_05_t04_prohibited_topic_guard_case_a_b_c_distinction(self) -> None:
        """SC-05: T04 PTG tách bạch Case A (Topic P4 + replan), Case B (Wording P7 + rewrite), Case C (Uncertain P4)."""
        bridge, adapter, _, _ = _make_bridge_and_store()
        snap = bridge.acquire_coherent_sku_snapshot(
            TENANT_A, SKU_HONEY, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY, SKU_TEA)
        )

        # Case A: bản thân topic mang nội dung bị cấm.
        plan_case_a = _make_approved_plan(
            topic_title="Mật ong chữa bệnh đau dạ dày dứt điểm",
            talking_points=["Hỗ trợ chữa khỏi đau dạ dày"],
        )
        cand_clean = _make_draft_candidate(snap)
        s_a, d_a, c_a = _make_state_deps_ctx(
            bridge=bridge, verifier=adapter, plan=plan_case_a, snapshot=snap, draft_candidate=cand_clean
        )
        run_check_guardrails(s_a, d_a, c_a)
        assert c_a.last_failure is not None
        assert c_a.last_failure.code == "TOPIC_POLICY_PROHIBITED_CASE_A"
        assert c_a.last_failure.priority == E04FailurePriority.P4_CONFLICT_OR_PROHIBITED_POLICY
        assert c_a.last_failure.triggers_tactical_replan is True
        assert c_a.last_failure.creates_topic_block_reason == TopicBlockReason.POLICY_PROHIBITED
        assert c_a.confirmed_governance_reasons

        # Case B: topic sạch, chỉ câu chữ draft vi phạm -> Level 7 bounded_rewrite.
        plan_clean = _make_approved_plan()
        cand_case_b = _make_draft_candidate(
            snap,
            text="Mật ong hoa cà phê 500ml giá 159.000đ có thể chữa khỏi đau dạ dày hiệu quả.",
        )
        s_b, d_b, c_b = _make_state_deps_ctx(
            bridge=bridge, verifier=adapter, plan=plan_clean, snapshot=snap, draft_candidate=cand_case_b
        )
        u_b = run_check_guardrails(s_b, d_b, c_b)
        assert c_b.last_failure is not None
        assert c_b.last_failure.code == "CANDIDATE_PROHIBITED_WORDING_CASE_B"
        assert c_b.last_failure.priority == E04FailurePriority.P7_RETRYABLE_CONTENT_OR_VERIFICATION
        assert c_b.last_failure.is_retryable_rewrite is True
        assert u_b["rewrite_budget"].last_failure_reasons

        # Case C: đại từ mơ hồ ("loại này") kèm cụm từ cấm của SKU -> CONTEXT_OR_COVERAGE_UNCERTAIN.
        bridge_c, adapter_c, store_c, p05_schemas_c = _make_bridge_and_store()
        base_claim = store_c.claims[0]
        store_c.claims.append(
            base_claim.model_copy(
                update={
                    "claim_id": "clm-prohibited-c",
                    "tenant_id": TENANT_A,
                    "sku_id": SKU_HONEY,
                    "claim_text": "uống là khỏe hẳn",
                    "category": p05_schemas_c.ClaimCategory.PROHIBITED,
                    "evidence_ids": [],
                    "approval_status": p05_schemas_c.ApprovalStatus.APPROVED,
                    "knowledge_version": 1,
                }
            )
        )
        snap_c = bridge_c.acquire_coherent_sku_snapshot(
            TENANT_A, SKU_HONEY, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY, SKU_TEA)
        )
        cand_case_c = _make_draft_candidate(
            snap_c,
            text="Mật ong hoa cà phê Đắk Lắk 500ml giá 159.000đ, loại kia uống là khỏe hẳn.",
        )
        s_c, d_c, c_c = _make_state_deps_ctx(
            bridge=bridge_c, verifier=adapter_c, plan=plan_clean, snapshot=snap_c, draft_candidate=cand_case_c
        )
        run_check_guardrails(s_c, d_c, c_c)
        assert c_c.last_failure is not None
        assert c_c.last_failure.code == "POLICY_CASE_C_UNCERTAIN"
        assert c_c.last_failure.priority == E04FailurePriority.P4_CONFLICT_OR_PROHIBITED_POLICY
        assert c_c.last_failure.creates_topic_block_reason == TopicBlockReason.TEMPORARILY_UNAVAILABLE

    def test_06_t04_qualifier_guard_and_proactive_topic_independent_forbid(self) -> None:
        """SC-06: T04 QPG chặn câu làm mất qualifier/khẳng định tuyệt đối và chặn `topic_independent_turn_authorized=True`."""
        bridge, adapter, _, _ = _make_bridge_and_store()
        snap = bridge.acquire_coherent_sku_snapshot(
            TENANT_A, SKU_HONEY, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY, SKU_TEA)
        )
        plan = _make_approved_plan()
        cand_abs = _make_draft_candidate(
            snap,
            text="Mật ong hoa cà phê 500ml giá 159.000đ đạt chuẩn OCOP 4 sao, khai thác tại Cư M'gar.",
            mentions_ocop=True,
        )
        state, deps, ctx = _make_state_deps_ctx(
            bridge=bridge, verifier=adapter, plan=plan, snapshot=snap, draft_candidate=cand_abs
        )
        run_check_guardrails(state, deps, ctx)
        assert ctx.last_failure is not None
        assert ctx.last_failure.code == "QUALIFIER_VIOLATION"
        assert ctx.last_failure.is_retryable_rewrite is True

        # Cấm bật topic_independent_turn_authorized=True cho PROACTIVE_STORY.
        pipeline = E04VerificationPipeline()
        cand_clean = _make_draft_candidate(snap)
        bundle = pipeline.run_guardrails(
            candidate=cand_clean,
            story_plan=plan,
            snapshot=snap,
            active_sku_id=SKU_HONEY,
            session_epoch=1,
            evaluation_time=T_EVAL,
            topic_independent_turn_authorized=True,
        )
        assert bundle.passed is False
        assert bundle.failure is not None
        assert bundle.failure.code == "TOPIC_INDEPENDENT_TURN_UNAUTHORIZED"

    def test_07_spoken_text_hygiene_and_strict_claim_attribution(self) -> None:
        """SC-07: Chặn rò rỉ metadata (`ev-...`, `SKU-...`) và chặn claim ID sai với `strict_claim_ids=True`."""
        bridge, adapter, _, _ = _make_bridge_and_store()
        snap = bridge.acquire_coherent_sku_snapshot(
            TENANT_A, SKU_HONEY, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY, SKU_TEA)
        )
        plan = _make_approved_plan()

        cand_leak = _make_draft_candidate(
            snap,
            text="Mật ong hoa cà phê 500ml mã SKU-HONEY-01 nguồn ev-e01-honey-origin giá 159.000đ.",
        )
        s1, d1, c1 = _make_state_deps_ctx(
            bridge=bridge, verifier=adapter, plan=plan, snapshot=snap, draft_candidate=cand_leak
        )
        run_check_guardrails(s1, d1, c1)
        assert c1.last_failure is not None
        assert c1.last_failure.code == "SPOKEN_TEXT_HYGIENE_FAILED"
        assert c1.last_failure.is_retryable_rewrite is True

        cand_clean = _make_draft_candidate(snap, cited_evidence_ids=["ev-e01-honey-origin"])
        s2, d2, c2 = _make_state_deps_ctx(
            bridge=bridge, verifier=adapter, plan=plan, snapshot=snap, draft_candidate=cand_clean
        )
        c2.covered_claim_ids = ("CLM-FAKE-999",)
        run_check_guardrails(s2, d2, c2)
        assert c2.last_failure is not None
        assert c2.last_failure.code == "EVIDENCE_ATTRIBUTION_FAILED"
        assert any("INVALID_CLAIM_ID" in r for r in c2.last_failure.reason_codes)

    def test_08_candidate_mutated_between_guardrails_and_verify_p05_rejected(self) -> None:
        """SC-08: Đột biến `draft_candidate` sau `check_guardrails` bị Checkpoint 2 từ chối fail-closed."""
        bridge, adapter, _, _ = _make_bridge_and_store()
        snap = bridge.acquire_coherent_sku_snapshot(
            TENANT_A, SKU_HONEY, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY, SKU_TEA)
        )
        plan = _make_approved_plan()
        cand = _make_draft_candidate(snap)
        state, deps, ctx = _make_state_deps_ctx(
            bridge=bridge, verifier=adapter, plan=plan, snapshot=snap, draft_candidate=cand
        )
        u1 = run_check_guardrails(state, deps, ctx)
        state = state.validated_update(**u1)
        assert ctx.last_guardrail_bundle is not None and ctx.last_guardrail_bundle.passed

        # Giả lập ứng viên bị sửa text giữa CP1 và CP2.
        mutated_cand = _make_draft_candidate(
            snap,
            text="Mật ong hoa cà phê 500ml giá 159.000đ chữa khỏi bệnh đau dạ dày.",
        )
        state = state.validated_update(draft_candidate=mutated_cand)
        u2 = run_verify_p05(state, deps, ctx)
        state = state.validated_update(**u2)
        assert state.verified_candidate is None
        assert ctx.last_p05_outcome is not None
        assert ctx.last_p05_outcome.passed is False
        assert ctx.last_failure is not None
        assert ctx.last_failure.code == "CANDIDATE_MUTATED_AFTER_GUARDRAILS"
        assert ctx.last_failure.priority == E04FailurePriority.P1_SECURITY_PLAN_RIGHTS

    def test_09_snapshot_version_drift_blocks_proactive_story_without_refresh(self) -> None:
        """SC-09: Trôi `knowledge_version` (`1 -> 2`) giữa CP1 và CP2 chặn `PROACTIVE_STORY` fail-closed (không refresh)."""
        bridge, adapter, store, _ = _make_bridge_and_store()
        snap_v1 = bridge.acquire_coherent_sku_snapshot(
            TENANT_A, SKU_HONEY, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY, SKU_TEA)
        )
        plan = _make_approved_plan()
        cand_v1 = _make_draft_candidate(snap_v1)
        state, deps, ctx = _make_state_deps_ctx(
            bridge=bridge, verifier=adapter, plan=plan, snapshot=snap_v1, draft_candidate=cand_v1
        )
        u1 = run_check_guardrails(state, deps, ctx)
        state = state.validated_update(**u1)
        assert ctx.last_guardrail_bundle is not None and ctx.last_guardrail_bundle.passed

        # Kho tăng knowledge_version trước verify_p05.
        store.facts[SKU_HONEY] = store.facts[SKU_HONEY].model_copy(update={"knowledge_version": 2})
        u2 = run_verify_p05(state, deps, ctx)
        state = state.validated_update(**u2)
        assert state.verified_candidate is None
        assert ctx.last_p05_outcome is not None
        assert ctx.last_p05_outcome.passed is False
        assert ctx.last_p05_outcome.drifted_snapshot is True
        assert ctx.last_failure is not None
        assert ctx.last_failure.code == "TOCTOU_SNAPSHOT_VERSION_DRIFT"
        assert ctx.last_failure.is_retryable_rewrite is False

    def test_10_snapshot_fingerprint_drift_reruns_guardrails_at_checkpoint2(self) -> None:
        """SC-10: Khi `evidence_fingerprint` trôi nhưng version binding vẫn khớp -> CP2 chạy lại toàn bộ guardrails."""
        bridge, adapter, store, p05_schemas = _make_bridge_and_store()
        snap_v1 = bridge.acquire_coherent_sku_snapshot(
            TENANT_A, SKU_HONEY, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY, SKU_TEA)
        )
        plan = _make_approved_plan()
        cand_v1 = _make_draft_candidate(snap_v1)
        state, deps, ctx = _make_state_deps_ctx(
            bridge=bridge, verifier=adapter, plan=plan, snapshot=snap_v1, draft_candidate=cand_v1
        )
        u1 = run_check_guardrails(state, deps, ctx)
        state = state.validated_update(**u1)
        assert ctx.last_guardrail_bundle is not None and ctx.last_guardrail_bundle.passed

        # Bổ sung một chunk mâu thuẫn giá cùng knowledge_version=1 sau check_guardrails.
        store.chunks["ev-e01-honey-in-place-conflict"] = p05_schemas.EvidenceChunk(
            evidence_id="ev-e01-honey-in-place-conflict",
            tenant_id=TENANT_A,
            sku_id=SKU_HONEY,
            section="pricing",
            content="Giá mật ong hoa cà phê 500ml là 210.000đ.",
            knowledge_version=1,
            approval_status=p05_schemas.ApprovalStatus.APPROVED,
            provenance=copy.deepcopy(store.facts[SKU_HONEY].provenance),
        )
        u2 = run_verify_p05(state, deps, ctx)
        state = state.validated_update(**u2)
        assert state.verified_candidate is None
        assert ctx.last_p05_outcome is not None
        assert ctx.last_p05_outcome.passed is False
        assert ctx.last_p05_outcome.drifted_snapshot is True
        assert ctx.last_failure is not None
        assert ctx.last_failure.priority == E04FailurePriority.P4_CONFLICT_OR_PROHIBITED_POLICY

    def test_11_p05_checked_version_mismatch_or_mutated_candidate_rejected(self) -> None:
        """SC-11 (`T06-REQ-06`): Từ chối fail-closed nếu verifier làm đổi text hoặc trả `checked_*_version` lệch."""
        bridge, adapter, _, _ = _make_bridge_and_store()
        snap = bridge.acquire_coherent_sku_snapshot(
            TENANT_A, SKU_HONEY, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY, SKU_TEA)
        )
        plan = _make_approved_plan()
        cand = _make_draft_candidate(snap)
        pipeline = E04VerificationPipeline()
        bundle = pipeline.run_guardrails(
            candidate=cand, story_plan=plan, snapshot=snap, active_sku_id=SKU_HONEY, session_epoch=1, evaluation_time=T_EVAL
        )
        assert bundle.passed is True

        class _WrongCheckedVersionVerifier(KnowledgeVerifierPort):
            def get_sku_evidence(self, tenant_id: str, sku_id: str, at_time: Optional[datetime] = None) -> Any:
                return adapter.get_sku_evidence(tenant_id, sku_id, at_time=at_time)

            def verify_candidate(self, candidate: SpeechCandidate, verified_at: Optional[datetime] = None) -> CandidateVerificationResult:
                real_res = adapter.verify_candidate(candidate, verified_at=verified_at)
                bad_per_sku = copy.deepcopy(real_res.per_sku_decisions)
                bad_per_sku[SKU_HONEY]["checked_knowledge_version"] = 99
                return CandidateVerificationResult(
                    status=real_res.status,
                    candidate=real_res.candidate,
                    reasons=real_res.reasons,
                    details=real_res.details,
                    gate_decision_id=real_res.gate_decision_id,
                    per_sku_decisions=bad_per_sku,
                )

        cp2_bad_ver = pipeline.run_checkpoint2_verify_p05(
            candidate=cand,
            story_plan=plan,
            active_sku_id=SKU_HONEY,
            evidence_bridge=bridge,
            knowledge_verifier=_WrongCheckedVersionVerifier(),
            guardrail_bundle=bundle,
            expected_snapshot=snap,
            session_epoch=1,
            evaluation_time=T_EVAL,
        )
        assert cp2_bad_ver.passed is False
        assert cp2_bad_ver.drifted_snapshot is True
        assert cp2_bad_ver.failure is not None
        assert cp2_bad_ver.failure.code == "P05_CHECKED_VERSIONS_DRIFTED"

        class _MutatingTextVerifier(KnowledgeVerifierPort):
            def get_sku_evidence(self, tenant_id: str, sku_id: str, at_time: Optional[datetime] = None) -> Any:
                return adapter.get_sku_evidence(tenant_id, sku_id, at_time=at_time)

            def verify_candidate(self, candidate: SpeechCandidate, verified_at: Optional[datetime] = None) -> CandidateVerificationResult:
                payload = copy.deepcopy(candidate.model_dump())
                payload["text"] = candidate.text + " (đã tự sửa)"
                mutated = SpeechCandidate.model_validate(payload).mark_verified("gate-mut", T_EVAL)
                return CandidateVerificationResult(
                    status=CandidateVerificationStatus.VERIFIED,
                    candidate=mutated,
                    gate_decision_id="gate-mut",
                    per_sku_decisions={
                        SKU_HONEY: {
                            "checked_knowledge_version": 1,
                            "checked_ocop_version": 1,
                            "checked_rights_version": 1,
                        }
                    },
                )

        cp2_mut = pipeline.run_checkpoint2_verify_p05(
            candidate=cand,
            story_plan=plan,
            active_sku_id=SKU_HONEY,
            evidence_bridge=bridge,
            knowledge_verifier=_MutatingTextVerifier(),
            guardrail_bundle=bundle,
            expected_snapshot=snap,
            session_epoch=1,
            evaluation_time=T_EVAL,
        )
        assert cp2_mut.passed is False
        assert cp2_mut.failure is not None
        assert cp2_mut.failure.code == "P05_CANDIDATE_CONTENT_MUTATED"

    def test_12_p05_level1_rejection_rights_revoked_or_food_safety_unverified(self) -> None:
        """SC-12: Thu hồi quyền (`RIGHTS_REVOKED`) giữa CP1 và CP2 bị chặn Level 1 (`is_non_retryable=True`)."""
        bridge, adapter, store, p05_schemas = _make_bridge_and_store()
        snap = bridge.acquire_coherent_sku_snapshot(
            TENANT_A, SKU_HONEY, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY, SKU_TEA)
        )
        plan = _make_approved_plan()
        cand = _make_draft_candidate(snap)
        state, deps, ctx = _make_state_deps_ctx(
            bridge=bridge, verifier=adapter, plan=plan, snapshot=snap, draft_candidate=cand
        )
        u1 = run_check_guardrails(state, deps, ctx)
        state = state.validated_update(**u1)

        store.update_rights_status(SKU_HONEY, p05_schemas.RightsStatus.REVOKED)
        u2 = run_verify_p05(state, deps, ctx)
        state = state.validated_update(**u2)
        assert state.verified_candidate is None
        assert ctx.last_failure is not None
        assert ctx.last_failure.priority == E04FailurePriority.P1_SECURITY_PLAN_RIGHTS
        assert ctx.last_failure.affects_entire_sku is True
        assert ctx.non_retryable_failure is not None
        assert ctx.p05_decisions[-1].is_non_retryable is True

    def test_13_deadline_expired_rejected_vs_valid_last_call_accepted(self) -> None:
        """SC-13: Hết deadline tại `verify_p05` bị chặn Level 3; `Valid-Last-Call` (M hết nhưng còn deadline) được chấp nhận."""
        bridge, adapter, _, _ = _make_bridge_and_store()
        snap = bridge.acquire_coherent_sku_snapshot(
            TENANT_A, SKU_HONEY, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY, SKU_TEA)
        )
        plan = _make_approved_plan()
        cand = _make_draft_candidate(snap)

        # Case 1: Hết compute deadline -> fail-closed Level 3.
        fake_clk = _FakeMonotonicClock(100.0)
        cfg_b1 = TurnBudgetConfig.b1_offline()
        state1, deps1, ctx1 = _make_state_deps_ctx(
            bridge=bridge,
            verifier=adapter,
            plan=plan,
            snapshot=snap,
            draft_candidate=cand,
            budget_config=cfg_b1,
            fake_clock=fake_clk,
        )
        u1 = run_check_guardrails(state1, deps1, ctx1)
        state1 = state1.validated_update(**u1)
        fake_clk.advance(cfg_b1.compute_deadline_sec + 1.0)
        u2 = run_verify_p05(state1, deps1, ctx1)
        state1 = state1.validated_update(**u2)
        assert state1.verified_candidate is None
        assert ctx1.last_failure is not None
        assert ctx1.last_failure.priority == E04FailurePriority.P3_BUDGET_OR_DEADLINE_EXHAUSTED
        assert ctx1.last_failure.code == "DEADLINE_EXPIRED_AT_VERIFY_P05"

        # Case 2: Valid-Last-Call (logical_calls_used == max_logical_calls == 1, còn deadline > 0).
        fake_clk2 = _FakeMonotonicClock(200.0)
        state2, deps2, ctx2 = _make_state_deps_ctx(
            bridge=bridge,
            verifier=adapter,
            plan=plan,
            snapshot=snap,
            draft_candidate=cand,
            budget_config=cfg_b1,
            fake_clock=fake_clk2,
        )
        dec = ctx2.budget_manager.reserve_call(CallRole.INITIAL_DRAFT)
        assert dec.admitted and dec.ticket is not None
        committed = ctx2.budget_manager.commit_logical_call(dec.ticket)
        ctx2.budget_manager.record_call_outcome(committed, call_wall_elapsed_ms=200.0)
        assert ctx2.budget_manager.snapshot().is_last_call_boundary is True

        u2_a = run_check_guardrails(state2, deps2, ctx2)
        state2 = state2.validated_update(**u2_a)
        u2_b = run_verify_p05(state2, deps2, ctx2)
        state2 = state2.validated_update(**u2_b)
        assert state2.turn_outcome == AgentTurnOutcome.VERIFIED_READY
        assert state2.verified_candidate is not None

    def test_14_governance_fact_preservation_across_multi_failure(self) -> None:
        """SC-14: Khi đồng thời gặp T04 Case A / T03 conflict (P4) và lỗi wording/hygiene (P7), P4 thắng và bảo toàn governance fact."""
        bridge, adapter, _, _ = _make_bridge_and_store()
        snap = bridge.acquire_coherent_sku_snapshot(
            TENANT_A, SKU_HONEY, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY, SKU_TEA)
        )
        plan_case_a = _make_approved_plan(
            topic_title="Mật ong chữa bệnh đau dạ dày dứt điểm",
            talking_points=["Chữa khỏi đau dạ dày"],
        )
        cand_also_leaks = _make_draft_candidate(
            snap,
            text="Mật ong hoa cà phê SKU-HONEY-01 giá 159.000đ chữa khỏi bệnh đau dạ dày.",
        )
        state, deps, ctx = _make_state_deps_ctx(
            bridge=bridge, verifier=adapter, plan=plan_case_a, snapshot=snap, draft_candidate=cand_also_leaks
        )
        run_check_guardrails(state, deps, ctx)
        assert ctx.last_failure is not None
        assert ctx.last_failure.priority == E04FailurePriority.P4_CONFLICT_OR_PROHIBITED_POLICY
        assert ctx.last_failure.preserves_confirmed_governance_fact is True
        assert ctx.confirmed_governance_reasons

    def test_15_checkpoint3_rejects_stale_proactive_story_without_refresh_exception(self) -> None:
        """SC-15: Checkpoint 3 từ chối `PROACTIVE_STORY` khi store lên `v2` trước phát sóng (`STALE_BEFORE_DISPATCH`)."""
        bridge, adapter, store, _ = _make_bridge_and_store()
        snap_v1 = bridge.acquire_coherent_sku_snapshot(
            TENANT_A, SKU_HONEY, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY, SKU_TEA)
        )
        plan = _make_approved_plan()
        cand_v1 = _make_draft_candidate(snap_v1)
        state, deps, ctx = _make_state_deps_ctx(
            bridge=bridge, verifier=adapter, plan=plan, snapshot=snap_v1, draft_candidate=cand_v1
        )
        u1 = run_check_guardrails(state, deps, ctx)
        state = state.validated_update(**u1)
        u2 = run_verify_p05(state, deps, ctx)
        state = state.validated_update(**u2)
        assert state.verified_candidate is not None

        # Trước lúc B5 phát, store nâng version lên 2.
        store.facts[SKU_HONEY] = store.facts[SKU_HONEY].model_copy(update={"knowledge_version": 2})
        pipeline = E04VerificationPipeline.from_deps(deps)
        cp3 = pipeline.run_checkpoint3_pre_dispatch(
            candidate=state.verified_candidate,
            story_plan=state.story_plan,
            active_sku_id=state.active_sku_id,
            deps=deps,
            previous_provenance=ctx.verification_provenance,
            session_epoch=state.session_epoch,
            topic=ctx.selected_topic,
            evaluation_time=T_EVAL,
            is_fallback_candidate=False,
        )
        assert cp3.admitted is False
        assert cp3.is_playback_completed is False
        assert cp3.candidate is None
        assert "STALE_BEFORE_DISPATCH" in cp3.reason_codes

    def test_16_checkpoint3_strict_topic_independent_auth_and_resume_bridge_rejection(self) -> None:
        """SC-16 (`§19`): Checkpoint 3 bác `topic_independent_turn_authorized=True` trái phép và cấm `RESUME_BRIDGE` fallback refresh."""
        bridge, adapter, _, _ = _make_bridge_and_store()
        snap = bridge.acquire_coherent_sku_snapshot(
            TENANT_A, SKU_HONEY, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY, SKU_TEA)
        )
        plan = _make_approved_plan()
        pipeline = E04VerificationPipeline()

        proactive_ver = adapter.verify_candidate(_make_draft_candidate(snap), verified_at=T_EVAL).candidate
        cp3_proactive_auth = pipeline.run_checkpoint3_pre_dispatch(
            candidate=proactive_ver,
            story_plan=plan,
            active_sku_id=SKU_HONEY,
            evidence_bridge=bridge,
            knowledge_verifier=adapter,
            session_epoch=1,
            evaluation_time=T_EVAL,
            topic_independent_turn_authorized=True,
        )
        assert cp3_proactive_auth.admitted is False
        assert "TOPIC_INDEPENDENT_TURN_UNAUTHORIZED" in cp3_proactive_auth.reason_codes

        # RESUME_BRIDGE không bao giờ được bật fallback refresh.
        resume_draft = _make_draft_candidate(
            snap,
            candidate_id="cand-resume-01",
            origin=CandidateOrigin.RESUME_BRIDGE,
            covered_topic_ids=[],
        )
        resume_ver = adapter.verify_candidate(resume_draft, verified_at=T_EVAL).candidate
        cp3_resume_fb = pipeline.run_checkpoint3_pre_dispatch(
            candidate=resume_ver,
            story_plan=plan,
            active_sku_id=SKU_HONEY,
            evidence_bridge=bridge,
            knowledge_verifier=adapter,
            fallback_service=FallbackRefreshService(),
            session_epoch=1,
            evaluation_time=T_EVAL,
            is_fallback_candidate=True,
        )
        assert cp3_resume_fb.admitted is False
        assert "RESUME_BRIDGE_FALLBACK_REFRESH_FORBIDDEN" in cp3_resume_fb.reason_codes
