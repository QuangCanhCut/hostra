"""Kiểm thử tích hợp `safe_fallback`, `FallbackRefreshService` và Checkpoint 3 (`§27` Scenarios 17..28).

1. File này giải quyết vấn đề gì?
   Xác minh đầy đủ 12 kịch bản tích hợp `safe_fallback` (0-LLM, loại trừ lặp từ `played_history`,
   chọn trực tiếp vs làm mới an toàn qua `P05KnowledgeAdapter` thật, bảo toàn `confirmed_governance_reasons`,
   không phát `DegradationType.FALLBACK_USED` sớm), cùng chuỗi trôi nhiều phiên bản `v10 -> v11 -> v12`,
   từ chối `RESUME_BRIDGE` hưởng ngoại lệ refresh, giới hạn `max_refresh_attempts`, và kiểm định
   provenance baseline (`CAPTURED_AT_APPROVAL` vs `RECONSTRUCTED_FROM_AUTHORITATIVE_HISTORY`).
2. Trách nhiệm chính của module là gì?
   Kiểm thử `run_safe_fallback` (`src/p06/agent/e04/nodes/safe_fallback.py`) và nhánh fallback của
   `E04VerificationPipeline.run_checkpoint3_pre_dispatch(...)`.
3. Module này liên kết với các thành phần nào?
   Sử dụng `P05KnowledgeAdapter`, `P05TrustedEvidenceBridge`, `FallbackRefreshService`,
   `E04VerificationPipeline`, `run_safe_fallback`, `TurnBudgetManager`, và `VirtualClock`.
4. Input và output chính là gì?
   Input là `VersionedKnowledgeStore`, `BoundFallbackCandidate`, `AgentState`, `E04GraphRuntimeDeps`;
   Output là kết quả kiểm thử pytest tất định 100% offline.
5. Có những constraints hoặc invariants quan trọng nào?
   - `run_safe_fallback` tuyệt đối không gọi LLM (`0` LLM calls).
   - Luôn bảo toàn `is_playback_completed=False`, không ghi `DegradationType.FALLBACK_USED` trước ACK,
     và giữ nguyên từng byte `candidate.text` khi làm mới `PREAPPROVED_FALLBACK`.
"""

from __future__ import annotations

import copy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from p06.adapters import (
    CoherentRuntimeEvidenceSnapshot,
    P05KnowledgeAdapter,
    P05TrustedEvidenceBridge,
)
from p06.adapters.p05_knowledge_adapter import _load_p05_modules
from p06.agent.e04.budget_manager import TurnBudgetManager
from p06.agent.e04.deps import E04GraphRuntimeDeps, E04TurnExecutionContext
from p06.agent.e04.nodes.safe_fallback import run_safe_fallback
from p06.agent.e04.recovery_state import compute_full_e04_story_plan_sha256
from p06.agent.e04.verification_pipeline import E04VerificationPipeline
from p06.guardrails import (
    BoundFallbackCandidate,
    FallbackRefreshService,
    compute_candidate_content_hash,
)
from p06.memory.repetition_detector import RepetitionDetector
from p06.providers.base import GenerationRequest, GenerationResult, LLMProvider, ProviderCapabilities, ProviderTier
from p06.schemas import (
    AgentState,
    AgentTurnOutcome,
    CandidateOrigin,
    CoverageMode,
    DegradationType,
    PlayedTurnSummary,
    ProposedResponseCoverage,
    ReplanFlexibilityPolicy,
    SnapshotVersions,
    SpeechCandidate,
    StoryArc,
    StoryCheckpoint,
    StoryChunk,
    StoryChunkRole,
    StoryPlan,
    StoryPlanApprovalStatus,
    StoryTopic,
    TargetScopeMode,
    TurnBudgetConfig,
    VerificationProvenanceRecord,
)
from p06.simulation.virtual_clock import VirtualClock

P06_ROOT: Path = Path(__file__).resolve().parents[3]
E01_SEED_PATH: Path = P06_ROOT / "data" / "products" / "e01_verified_skus.json"
P05_DIR: Path = P06_ROOT.parent / "knowledge-verification"

TENANT_A = "tenant-p06-poc-01"
SESSION_A = "sess-b4-fb-01"
PLAN_A = "plan-b4-fb-01"
SKU_HONEY = "SKU-HONEY-01"
SKU_TEA = "SKU-TEA-02"
T_APPROVED = datetime(2026, 11, 27, 9, 0, tzinfo=timezone.utc)
T_EVAL = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)


class _PoisonedZeroLlmProvider(LLMProvider):
    """Provider giả lập ném lỗi ngay lập tức nếu bị gọi (chứng minh `safe_fallback` dùng 0 LLM)."""

    @property
    def provider_name(self) -> str:
        return "poisoned-zero-llm"

    @property
    def model_id(self) -> str:
        return "poisoned-zero-llm"

    @property
    def tier(self) -> ProviderTier:
        return ProviderTier.OFFLINE_MOCK

    def provider_capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(uses_http=False, supports_e04_execution=True)

    def generate_structured(self, request: GenerationRequest, output_schema: type[Any]) -> GenerationResult[Any]:
        raise AssertionError("safe_fallback tuyệt đối không được gọi LLMProvider.")

    def generate_structured_e04(self, *args: Any, **kwargs: Any) -> GenerationResult[Any]:
        raise AssertionError("safe_fallback tuyệt đối không được gọi LLMProvider.")


def _make_bridge_and_store() -> tuple[P05TrustedEvidenceBridge, P05KnowledgeAdapter, Any, Any]:
    p05_schemas, p05_gate = _load_p05_modules(P05_DIR)
    store = p05_gate.VersionedKnowledgeStore.from_seed_file(E01_SEED_PATH).clone()
    adapter = P05KnowledgeAdapter(store=store, p05_dir=P05_DIR)
    bridge = P05TrustedEvidenceBridge(adapter)
    return bridge, adapter, store, p05_schemas


def _bump_all_active_knowledge_version(store: Any, sku_id: str, new_kv: int) -> None:
    store.facts[sku_id] = store.facts[sku_id].model_copy(update={"knowledge_version": new_kv})
    for eid, ch in list(store.chunks.items()):
        if ch.sku_id == sku_id and ch.approval_status.value == "APPROVED":
            store.chunks[eid] = ch.model_copy(update={"knowledge_version": new_kv})
    for idx, cl in enumerate(list(store.claims)):
        if cl.sku_id == sku_id and cl.approval_status.value == "APPROVED":
            store.claims[idx] = cl.model_copy(update={"knowledge_version": new_kv})


def _make_approved_plan(*, pinned_sku_ids: list[str] | None = None) -> StoryPlan:
    skus = [SKU_HONEY, SKU_TEA] if pinned_sku_ids is None else pinned_sku_ids
    topic = StoryTopic(
        topic_id="topic-honey-intro",
        title="Giới thiệu mật ong hoa cà phê",
        sku_id=SKU_HONEY,
        is_mandatory=True,
        fact_refs=["ev-e01-honey-origin"],
        allowed_claim_ids=[],
        talking_points=["Mật ong hoa cà phê Đắk Lắk nguyên chất"],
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
        plan_revision=1,
        approval_status=StoryPlanApprovalStatus.APPROVED,
        approved_by="owner-01",
        approved_at=T_APPROVED,
        session_goal="Giới thiệu mật ong hoa cà phê rõ ràng và an toàn.",
        pinned_sku_ids=skus,
        mandatory_messages=[],
        prohibited_topics=[],
        knowledge_versions_by_sku={s: 1 for s in skus},
        arcs=[arc],
        is_synthetic=True,
        replan_policy=ReplanFlexibilityPolicy(),
    )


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
    origin: CandidateOrigin = CandidateOrigin.PREAPPROVED_FALLBACK,
    covered_topic_ids: list[str] | None = None,
) -> SpeechCandidate:
    binding = snapshot.view.to_version_binding(
        cited_evidence_ids=(
            ["ev-e01-honey-origin"] if cited_evidence_ids is None else cited_evidence_ids
        ),
        stated_price_vnd=stated_price_vnd,
        mentions_ocop=False,
    )
    return SpeechCandidate(
        candidate_id=candidate_id,
        tenant_id=snapshot.tenant_id,
        session_id=SESSION_A,
        session_epoch=1,
        origin=origin,
        source_chunk_id="chunk-src-01" if origin == CandidateOrigin.PROACTIVE_STORY else None,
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


def _make_state_deps_ctx(
    *,
    bridge: P05TrustedEvidenceBridge,
    adapter: P05KnowledgeAdapter,
    plan: StoryPlan,
    bound_fallbacks: tuple[BoundFallbackCandidate, ...],
    played_history: list[PlayedTurnSummary] | None = None,
    max_refresh_per_boundary: int = 1,
    topic_independent_authorized: bool = False,
    active_sku_id: str = SKU_HONEY,
) -> tuple[AgentState, E04GraphRuntimeDeps, E04TurnExecutionContext]:
    topic = plan.arcs[0].topics[0]
    draft_chunk = StoryChunk(
        chunk_id="chunk-main-01",
        plan_id=plan.plan_id,
        plan_revision=plan.plan_revision,
        arc_id=plan.arcs[0].arc_id,
        topic_id=topic.topic_id,
        sequence_index=0,
        role=StoryChunkRole.FACT_HIGHLIGHT,
        sku_id=active_sku_id,
        text="Mật ong hoa cà phê Đắk Lắk chai thủy tinh 500ml.",
        cited_evidence_ids=["ev-e01-honey-origin"],
        estimated_duration_sec=8.0,
    )
    state = AgentState(
        tenant_id=TENANT_A,
        session_id=SESSION_A,
        session_epoch=1,
        active_sku_id=active_sku_id,
        story_plan=plan,
        story_checkpoint=StoryCheckpoint(
            tenant_id=TENANT_A,
            session_id=SESSION_A,
            session_epoch=1,
            plan_id=plan.plan_id,
            plan_revision=plan.plan_revision,
            active_sku_id=active_sku_id,
            current_arc_id=plan.arcs[0].arc_id,
            next_topic_id=topic.topic_id,
        ),
        played_history=played_history or [],
        selected_arc_id=plan.arcs[0].arc_id,
        selected_topic_id=topic.topic_id,
        draft_chunk=draft_chunk,
    )
    cfg = TurnBudgetConfig.c1_research_default()
    deps = E04GraphRuntimeDeps(
        llm_provider=_PoisonedZeroLlmProvider(),
        knowledge_verifier=adapter,
        evidence_bridge=bridge,
        repetition_detector=RepetitionDetector(),
        fallback_service=FallbackRefreshService(),
        bound_fallback_candidates=bound_fallbacks,
        clock=VirtualClock(start_at=T_EVAL),
        turn_budget_config=cfg,
        catalog_sku_ids=(SKU_HONEY, SKU_TEA),
        max_fallback_refreshes_per_boundary=max_refresh_per_boundary,
        topic_independent_fallback_authorized=topic_independent_authorized,
    )
    mgr = TurnBudgetManager(
        cfg,
        approved_replan_policy=plan.replan_policy,
        tenant_id=TENANT_A,
        session_id=SESSION_A,
        session_epoch=1,
        plan_id=plan.plan_id,
        plan_revision=plan.plan_revision,
        turn_id="turn-fb-01",
        approved_plan_sha256=compute_full_e04_story_plan_sha256(plan),
        active_sku_id=active_sku_id,
    )
    ctx = E04TurnExecutionContext(
        turn_id="turn-fb-01",
        budget_manager=mgr,
        approved_plan_sha256=compute_full_e04_story_plan_sha256(plan),
        selected_topic=topic,
        selected_arc_id=plan.arcs[0].arc_id,
        next_topic_id_hint="topic-next",
        next_arc_id_hint="arc-next",
        covered_claim_ids=("clm-some-01",),
    )
    return state, deps, ctx


class TestFallbackRefreshIntegration:
    """12 kịch bản tích hợp B4 (`17..28`) cho `run_safe_fallback` và Checkpoint 3 fallback."""

    def test_17_safe_fallback_zero_llm_verified_direct_no_premature_degradation(self) -> None:
        """SC-17: `run_safe_fallback` dùng 0 LLM, chọn trực tiếp `VERIFIED_DIRECT`, không phát `FALLBACK_USED` sớm."""
        bridge, adapter, _, _ = _make_bridge_and_store()
        service = FallbackRefreshService()
        snap = bridge.acquire_coherent_sku_snapshot(
            TENANT_A, SKU_HONEY, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY, SKU_TEA)
        )
        plan = _make_approved_plan()
        bound = service.capture_baseline(
            _make_fallback_candidate(snap),
            snap,
            story_plan=plan,
            verifier=adapter,
            evaluation_time=T_EVAL,
        )
        state, deps, ctx = _make_state_deps_ctx(
            bridge=bridge, adapter=adapter, plan=plan, bound_fallbacks=(bound,)
        )

        u = run_safe_fallback(state, deps, ctx)
        final_state = state.validated_update(**u)
        assert final_state.turn_outcome == AgentTurnOutcome.FALLBACK_PREAPPROVED
        assert final_state.verified_candidate is not None
        assert final_state.draft_chunk is None
        assert final_state.draft_candidate is None
        assert final_state.completed_topic_ids == frozenset()
        assert final_state.verified_candidate.proposed_coverage.covered_topic_ids == []
        assert all(
            sig.degradation_type != DegradationType.FALLBACK_USED
            for sig in final_state.degradation_signals
        )
        assert all(
            sig.degradation_type != DegradationType.FALLBACK_USED
            for sig in ctx.degradation_signals
        )
        assert ctx.used_fallback is True
        assert ctx.fallback_outcome is not None
        assert ctx.fallback_outcome.status == "VERIFIED_DIRECT"
        assert ctx.fallback_outcome.is_playback_completed is False
        assert ctx.covered_claim_ids == ()
        assert ctx.next_topic_id_hint is None
        assert ctx.next_arc_id_hint is None
        assert ctx.verification_provenance is not None

    def test_18_safe_fallback_benign_real_p05_adapter_static_refresh(self) -> None:
        """SC-18: `run_safe_fallback` làm mới thành công câu dự phòng qua `P05KnowledgeAdapter` thật khi thêm chunk vô hại (`v1 -> v2`)."""
        bridge, adapter, store, p05_schemas = _make_bridge_and_store()
        service = FallbackRefreshService()
        snap_v1 = bridge.acquire_coherent_sku_snapshot(
            TENANT_A, SKU_HONEY, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY, SKU_TEA)
        )
        plan = _make_approved_plan()
        cand_v1 = _make_fallback_candidate(snap_v1)
        bound = service.capture_baseline(
            cand_v1, snap_v1, story_plan=plan, verifier=adapter, evaluation_time=T_EVAL
        )

        _bump_all_active_knowledge_version(store, SKU_HONEY, 2)
        store.chunks["ev-e01-honey-benign-box"] = p05_schemas.EvidenceChunk(
            evidence_id="ev-e01-honey-benign-box",
            tenant_id=TENANT_A,
            sku_id=SKU_HONEY,
            section="packaging",
            content="Thùng carton giao hàng được đóng gói gọn gàng.",
            knowledge_version=2,
            approval_status=p05_schemas.ApprovalStatus.APPROVED,
            provenance=copy.deepcopy(store.facts[SKU_HONEY].provenance),
        )

        state, deps, ctx = _make_state_deps_ctx(
            bridge=bridge, adapter=adapter, plan=plan, bound_fallbacks=(bound,)
        )
        u = run_safe_fallback(state, deps, ctx)
        final_state = state.validated_update(**u)
        assert final_state.turn_outcome == AgentTurnOutcome.FALLBACK_PREAPPROVED
        assert final_state.verified_candidate is not None
        assert final_state.verified_candidate.text == cand_v1.text
        assert final_state.verified_candidate.sku_bindings[0].knowledge_version == 2
        assert ctx.fallback_outcome is not None
        assert ctx.fallback_outcome.status == "REFRESHED_AND_VERIFIED"
        assert ctx.fallback_outcome.is_playback_completed is False
        assert ctx.verification_provenance is not None
        assert ctx.verification_provenance.snapshot_versions.knowledge_version == 2

    def test_19_safe_fallback_excludes_played_history_spoken_texts(self) -> None:
        """SC-19: `run_safe_fallback` bỏ qua fallback có lời thoại trùng `played_history` và abort nếu hết ứng viên."""
        bridge, adapter, _, _ = _make_bridge_and_store()
        service = FallbackRefreshService()
        snap = bridge.acquire_coherent_sku_snapshot(
            TENANT_A, SKU_HONEY, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY, SKU_TEA)
        )
        plan = _make_approved_plan()
        fb1 = service.capture_baseline(
            _make_fallback_candidate(snap, candidate_id="fb-01"),
            snap,
            story_plan=plan,
            verifier=adapter,
            evaluation_time=T_EVAL,
        )
        fb2 = service.capture_baseline(
            _make_fallback_candidate(
                snap,
                candidate_id="fb-02",
                text="Mật ong hoa cà phê Đắk Lắk khai thác chính vụ tại Cư M'gar, quy cách 500ml giá 159.000đ.",
            ),
            snap,
            story_plan=plan,
            verifier=adapter,
            evaluation_time=T_EVAL,
        )
        played = [
            PlayedTurnSummary(
                playback_event_id="pb-01",
                turn_id="turn-prev",
                candidate_id="fb-01",
                sku_refs=[SKU_HONEY],
                topic_ids=[],
                intent="FALLBACK_SAFE_INFO",
                spoken_text="Mật ong hoa cà phê Đắk Lắk chai thủy tinh 500ml giá niêm yết 159.000đ, khai thác chính vụ tại Cư M'gar",
                occurred_at=T_EVAL,
                is_simulated=True,
            )
        ]
        state, deps, ctx = _make_state_deps_ctx(
            bridge=bridge,
            adapter=adapter,
            plan=plan,
            bound_fallbacks=(fb1, fb2),
            played_history=played,
        )
        u = run_safe_fallback(state, deps, ctx)
        final_state = state.validated_update(**u)
        assert final_state.turn_outcome == AgentTurnOutcome.FALLBACK_PREAPPROVED
        assert final_state.verified_candidate is not None
        assert final_state.verified_candidate.candidate_id == "fb-02"

        # Nếu cả fb1 và fb2 đều nằm trong played_history -> SAFE_ABORT_NO_CANDIDATE.
        played.append(
            PlayedTurnSummary(
                playback_event_id="pb-02",
                turn_id="turn-prev-2",
                candidate_id="fb-02",
                sku_refs=[SKU_HONEY],
                topic_ids=[],
                intent="FALLBACK_SAFE_INFO",
                spoken_text=fb2.candidate.text,
                occurred_at=T_EVAL,
                is_simulated=True,
            )
        )
        state2, deps2, ctx2 = _make_state_deps_ctx(
            bridge=bridge,
            adapter=adapter,
            plan=plan,
            bound_fallbacks=(fb1, fb2),
            played_history=played,
        )
        u2 = run_safe_fallback(state2, deps2, ctx2)
        final_state2 = state2.validated_update(**u2)
        assert final_state2.turn_outcome == AgentTurnOutcome.SAFE_ABORT_NO_CANDIDATE
        assert final_state2.verified_candidate is None
        assert ctx2.used_fallback is False

    def test_20_safe_fallback_rejects_when_no_bound_baselines_for_active_sku(self) -> None:
        """SC-20: Khi không có `BoundFallbackCandidate` cho `active_sku_id` -> `SAFE_ABORT_NO_CANDIDATE`."""
        bridge, adapter, _, _ = _make_bridge_and_store()
        service = FallbackRefreshService()
        snap_tea = bridge.acquire_coherent_sku_snapshot(
            TENANT_A, SKU_TEA, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY, SKU_TEA)
        )
        plan = _make_approved_plan()
        tea_cand = _make_fallback_candidate(
            snap_tea,
            candidate_id="fb-tea-01",
            text="Trà Shan Tuyết cổ thụ Hà Giang hộp thiếc 200g giá niêm yết 245.000đ.",
            cited_evidence_ids=["ev-e01-tea-origin"],
            stated_price_vnd=245000,
        )
        bound_tea = service.capture_baseline(
            tea_cand, snap_tea, story_plan=plan, verifier=adapter, evaluation_time=T_EVAL
        )
        state, deps, ctx = _make_state_deps_ctx(
            bridge=bridge,
            adapter=adapter,
            plan=plan,
            bound_fallbacks=(bound_tea,),
            active_sku_id=SKU_HONEY,
        )
        u = run_safe_fallback(state, deps, ctx)
        final_state = state.validated_update(**u)
        assert final_state.turn_outcome == AgentTurnOutcome.SAFE_ABORT_NO_CANDIDATE
        assert final_state.verified_candidate is None
        assert ctx.used_fallback is False
        assert ctx.fallback_outcome is not None
        assert "NO_FALLBACK_CANDIDATES" in ctx.fallback_outcome.failure_reasons

    def test_21_safe_fallback_rejects_material_fact_delta_or_revoked_rights(self) -> None:
        """SC-21: Thay đổi giá / thêm cảnh báo an toàn mới / thu hồi quyền khiến `run_safe_fallback` từ chối fail-closed."""
        bridge, adapter, store, p05_schemas = _make_bridge_and_store()
        service = FallbackRefreshService()
        snap_v1 = bridge.acquire_coherent_sku_snapshot(
            TENANT_A, SKU_HONEY, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY, SKU_TEA)
        )
        plan = _make_approved_plan()
        cand_no_price = _make_fallback_candidate(
            snap_v1,
            text="Mật ong hoa cà phê Đắk Lắk khai thác chính vụ tại Cư M'gar, hương thơm dịu tự nhiên.",
            cited_evidence_ids=["ev-e01-honey-origin"],
            stated_price_vnd=None,
        )
        bound = service.capture_baseline(
            cand_no_price, snap_v1, story_plan=plan, verifier=adapter, evaluation_time=T_EVAL
        )

        # Thêm safety warning mới ở v2 -> MATERIAL_FACT_DELTA_SAFETY_SLOTS.
        _bump_all_active_knowledge_version(store, SKU_HONEY, 2)
        store.chunks["ev-e01-honey-safety-new"] = p05_schemas.EvidenceChunk(
            evidence_id="ev-e01-honey-safety-new",
            tenant_id=TENANT_A,
            sku_id=SKU_HONEY,
            section="safety",
            content="Cảnh báo mới: người dị ứng phấn hoa cần thận trọng khi dùng.",
            knowledge_version=2,
            approval_status=p05_schemas.ApprovalStatus.APPROVED,
            provenance=copy.deepcopy(store.facts[SKU_HONEY].provenance),
        )
        state, deps, ctx = _make_state_deps_ctx(
            bridge=bridge, adapter=adapter, plan=plan, bound_fallbacks=(bound,)
        )
        u = run_safe_fallback(state, deps, ctx)
        final_state = state.validated_update(**u)
        assert final_state.turn_outcome == AgentTurnOutcome.SAFE_ABORT_NO_CANDIDATE
        assert final_state.verified_candidate is None
        assert ctx.used_fallback is False
        assert ctx.fallback_outcome is not None
        assert "MATERIAL_FACT_DELTA_SAFETY_SLOTS" in ctx.fallback_outcome.failure_reasons

    def test_22_safe_fallback_preserves_confirmed_governance_reasons_and_no_rewrite_loop(self) -> None:
        """SC-22: `run_safe_fallback` giữ nguyên `ctx.confirmed_governance_reasons` và kết thúc thẳng, không vòng về draft/rewrite."""
        bridge, adapter, _, _ = _make_bridge_and_store()
        service = FallbackRefreshService()
        snap = bridge.acquire_coherent_sku_snapshot(
            TENANT_A, SKU_HONEY, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY, SKU_TEA)
        )
        plan = _make_approved_plan()
        bound = service.capture_baseline(
            _make_fallback_candidate(snap), snap, story_plan=plan, verifier=adapter, evaluation_time=T_EVAL
        )
        state, deps, ctx = _make_state_deps_ctx(
            bridge=bridge, adapter=adapter, plan=plan, bound_fallbacks=(bound,)
        )
        ctx.confirmed_governance_reasons.append("PROHIBITED_POLICY_VIOLATION_CASE_A")

        u = run_safe_fallback(state, deps, ctx)
        final_state = state.validated_update(**u)
        assert final_state.turn_outcome == AgentTurnOutcome.FALLBACK_PREAPPROVED
        assert final_state.draft_chunk is None
        assert final_state.draft_candidate is None
        assert ctx.confirmed_governance_reasons == ["PROHIBITED_POLICY_VIOLATION_CASE_A"]

    def test_23_safe_fallback_topic_independent_authorization_strict(self) -> None:
        """SC-23: `topic_independent_fallback_authorized=True` hợp lệ cho `PREAPPROVED_FALLBACK` rỗng `covered_topic_ids`."""
        bridge, adapter, _, _ = _make_bridge_and_store()
        service = FallbackRefreshService()
        snap = bridge.acquire_coherent_sku_snapshot(
            TENANT_A, SKU_HONEY, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY, SKU_TEA)
        )
        plan = _make_approved_plan()
        bound = service.capture_baseline(
            _make_fallback_candidate(snap, covered_topic_ids=[]),
            snap,
            story_plan=plan,
            verifier=adapter,
            evaluation_time=T_EVAL,
        )
        state, deps, ctx = _make_state_deps_ctx(
            bridge=bridge,
            adapter=adapter,
            plan=plan,
            bound_fallbacks=(bound,),
            topic_independent_authorized=True,
        )
        u = run_safe_fallback(state, deps, ctx)
        final_state = state.validated_update(**u)
        assert final_state.turn_outcome == AgentTurnOutcome.FALLBACK_PREAPPROVED
        assert ctx.used_fallback is True

        # Nếu cố gán covered_topic_ids khác rỗng với topic_independent_authorized=True -> từ chối.
        bound_bad = service.capture_baseline(
            _make_fallback_candidate(snap, candidate_id="fb-bad-cov", covered_topic_ids=["topic-honey-intro"]),
            snap,
            story_plan=plan,
            verifier=adapter,
            evaluation_time=T_EVAL,
        )
        state2, deps2, ctx2 = _make_state_deps_ctx(
            bridge=bridge,
            adapter=adapter,
            plan=plan,
            bound_fallbacks=(bound_bad,),
            topic_independent_authorized=True,
        )
        u2 = run_safe_fallback(state2, deps2, ctx2)
        final_state2 = state2.validated_update(**u2)
        assert final_state2.turn_outcome == AgentTurnOutcome.SAFE_ABORT_NO_CANDIDATE
        assert ctx2.used_fallback is False

    def test_24_checkpoint3_pre_dispatch_fallback_direct_and_refreshed_provenance(self) -> None:
        """SC-24: Checkpoint 3 xác thực fallback và gắn đủ `pre_commit_reverification_id` + `p05_gate_decision_id`."""
        bridge, adapter, _, _ = _make_bridge_and_store()
        service = FallbackRefreshService()
        snap = bridge.acquire_coherent_sku_snapshot(
            TENANT_A, SKU_HONEY, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY, SKU_TEA)
        )
        plan = _make_approved_plan()
        bound = service.capture_baseline(
            _make_fallback_candidate(snap), snap, story_plan=plan, verifier=adapter, evaluation_time=T_EVAL
        )
        state, deps, ctx = _make_state_deps_ctx(
            bridge=bridge,
            adapter=adapter,
            plan=plan,
            bound_fallbacks=(bound,),
            topic_independent_authorized=True,
        )
        u = run_safe_fallback(state, deps, ctx)
        state = state.validated_update(**u)
        assert state.verified_candidate is not None

        pipeline = E04VerificationPipeline.from_deps(deps)
        cp3 = pipeline.run_checkpoint3_pre_dispatch(
            candidate=state.verified_candidate,
            story_plan=state.story_plan,
            active_sku_id=state.active_sku_id,
            deps=deps,
            previous_provenance=ctx.verification_provenance,
            session_epoch=state.session_epoch,
            evaluation_time=T_EVAL,
            is_fallback_candidate=True,
            topic_independent_turn_authorized=True,
        )
        assert cp3.admitted is True
        assert cp3.is_playback_completed is False
        assert cp3.p05_gate_decision_id is not None
        assert cp3.pre_commit_reverification_id is not None
        assert cp3.provenance is not None
        assert cp3.provenance.p05_gate_decision_id == cp3.p05_gate_decision_id
        assert cp3.provenance.pre_commit_reverification_id == cp3.pre_commit_reverification_id
        assert cp3.provenance.snapshot_versions == snap.snapshot_versions

    def test_25_multi_version_drift_v10_v11_v12_benign_refresh_end_to_end(self) -> None:
        """SC-25: Trôi nhiều phiên bản `v10 -> v11 -> v12` vô hại qua `P05KnowledgeAdapter` thật vẫn làm mới an toàn."""
        bridge, adapter, store, p05_schemas = _make_bridge_and_store()
        service = FallbackRefreshService()
        _bump_all_active_knowledge_version(store, SKU_HONEY, 10)
        snap_v10 = bridge.acquire_coherent_sku_snapshot(
            TENANT_A, SKU_HONEY, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY, SKU_TEA)
        )
        assert snap_v10.snapshot_versions.knowledge_version == 10

        plan = _make_approved_plan()
        cand_v10 = _make_fallback_candidate(snap_v10)
        bound_v10 = service.capture_baseline(
            cand_v10, snap_v10, story_plan=plan, verifier=adapter, evaluation_time=T_EVAL
        )

        # Trôi v10 -> v11 (thêm chunk đóng gói vô hại) trước safe_fallback.
        _bump_all_active_knowledge_version(store, SKU_HONEY, 11)
        store.chunks["ev-e01-honey-benign-v11"] = p05_schemas.EvidenceChunk(
            evidence_id="ev-e01-honey-benign-v11",
            tenant_id=TENANT_A,
            sku_id=SKU_HONEY,
            section="packaging",
            content="Thùng giao hàng bọc chống sốc cẩn thận.",
            knowledge_version=11,
            approval_status=p05_schemas.ApprovalStatus.APPROVED,
            provenance=copy.deepcopy(store.facts[SKU_HONEY].provenance),
        )
        state, deps, ctx = _make_state_deps_ctx(
            bridge=bridge, adapter=adapter, plan=plan, bound_fallbacks=(bound_v10,)
        )
        u = run_safe_fallback(state, deps, ctx)
        state = state.validated_update(**u)
        assert state.turn_outcome == AgentTurnOutcome.FALLBACK_PREAPPROVED
        assert state.verified_candidate is not None
        assert state.verified_candidate.sku_bindings[0].knowledge_version == 11
        assert ctx.verification_provenance is not None
        assert ctx.verification_provenance.snapshot_versions.knowledge_version == 11

        # Trôi tiếp v11 -> v12 (thêm chunk giao nhận vô hại) ngay trước Checkpoint 3 B5.
        _bump_all_active_knowledge_version(store, SKU_HONEY, 12)
        store.chunks["ev-e01-honey-benign-v12"] = p05_schemas.EvidenceChunk(
            evidence_id="ev-e01-honey-benign-v12",
            tenant_id=TENANT_A,
            sku_id=SKU_HONEY,
            section="delivery",
            content="Đơn hàng được đóng gói trong ngày làm việc.",
            knowledge_version=12,
            approval_status=p05_schemas.ApprovalStatus.APPROVED,
            provenance=copy.deepcopy(store.facts[SKU_HONEY].provenance),
        )
        pipeline = E04VerificationPipeline.from_deps(deps)
        cp3 = pipeline.run_checkpoint3_pre_dispatch(
            candidate=state.verified_candidate,
            story_plan=state.story_plan,
            active_sku_id=state.active_sku_id,
            deps=deps,
            previous_provenance=ctx.verification_provenance,
            session_epoch=state.session_epoch,
            evaluation_time=T_EVAL,
            is_fallback_candidate=True,
        )
        assert cp3.admitted is True
        assert cp3.is_playback_completed is False
        assert cp3.candidate is not None
        assert cp3.candidate.text == cand_v10.text
        assert cp3.candidate.sku_bindings[0].knowledge_version == 12
        assert cp3.snapshot_versions == SnapshotVersions(
            knowledge_version=12, ocop_version=1, rights_version=1
        )
        assert cp3.provenance is not None
        assert cp3.provenance.snapshot_versions.knowledge_version == 12
        assert cp3.provenance.pre_commit_reverification_id is not None

    def test_26_multi_version_drift_v10_v11_v12_material_delta_at_cp3_rejected(self) -> None:
        """SC-26: Sau khi làm mới `v10 -> v11`, nếu `v11 -> v12` đổi giá hoặc thêm cảnh báo an toàn -> CP3 chặn."""
        bridge, adapter, store, _ = _make_bridge_and_store()
        service = FallbackRefreshService()
        _bump_all_active_knowledge_version(store, SKU_HONEY, 10)
        snap_v10 = bridge.acquire_coherent_sku_snapshot(
            TENANT_A, SKU_HONEY, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY, SKU_TEA)
        )
        plan = _make_approved_plan()
        cand_v10 = _make_fallback_candidate(
            snap_v10,
            text="Mật ong hoa cà phê Đắk Lắk khai thác chính vụ tại Cư M'gar, hương thơm dịu tự nhiên.",
            cited_evidence_ids=["ev-e01-honey-origin"],
            stated_price_vnd=None,
        )
        bound_v10 = service.capture_baseline(
            cand_v10, snap_v10, story_plan=plan, verifier=adapter, evaluation_time=T_EVAL
        )

        _bump_all_active_knowledge_version(store, SKU_HONEY, 11)
        state, deps, ctx = _make_state_deps_ctx(
            bridge=bridge, adapter=adapter, plan=plan, bound_fallbacks=(bound_v10,)
        )
        u = run_safe_fallback(state, deps, ctx)
        state = state.validated_update(**u)
        assert state.verified_candidate is not None

        # v11 -> v12 đổi price_vnd so với baseline v10 -> Checkpoint 3 phải từ chối.
        _bump_all_active_knowledge_version(store, SKU_HONEY, 12)
        store.facts[SKU_HONEY] = store.facts[SKU_HONEY].model_copy(update={"price_vnd": 199000})
        pipeline = E04VerificationPipeline.from_deps(deps)
        cp3 = pipeline.run_checkpoint3_pre_dispatch(
            candidate=state.verified_candidate,
            story_plan=state.story_plan,
            active_sku_id=state.active_sku_id,
            deps=deps,
            previous_provenance=ctx.verification_provenance,
            session_epoch=state.session_epoch,
            evaluation_time=T_EVAL,
            is_fallback_candidate=True,
        )
        assert cp3.admitted is False
        assert cp3.candidate is None
        assert "MATERIAL_FACT_DELTA_PRICE" in cp3.reason_codes

    def test_27_resume_bridge_rejected_from_static_fallback_refresh_across_drift(self) -> None:
        """SC-27 (`§19`): `CandidateOrigin.RESUME_BRIDGE` bị từ chối khi snapshot trôi, không được hưởng ngoại lệ refresh."""
        bridge, adapter, store, _ = _make_bridge_and_store()
        snap_v1 = bridge.acquire_coherent_sku_snapshot(
            TENANT_A, SKU_HONEY, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY, SKU_TEA)
        )
        plan = _make_approved_plan()
        resume_draft = _make_fallback_candidate(
            snap_v1,
            candidate_id="cand-resume-bridge-01",
            origin=CandidateOrigin.RESUME_BRIDGE,
            covered_topic_ids=[],
        )
        resume_ver = adapter.verify_candidate(resume_draft, verified_at=T_EVAL).candidate
        prev_prov = VerificationProvenanceRecord(
            candidate_id=resume_ver.candidate_id,
            candidate_content_hash=compute_candidate_content_hash(resume_ver),
            tenant_id=TENANT_A,
            session_id=SESSION_A,
            session_epoch=1,
            plan_id=PLAN_A,
            plan_revision=1,
            sku_id=SKU_HONEY,
            snapshot_versions=snap_v1.snapshot_versions,
            guardrail_decision_ids=("t03:ok",),
            p05_gate_decision_id=resume_ver.verified_by_gate_decision_id,
        )

        _bump_all_active_knowledge_version(store, SKU_HONEY, 2)
        pipeline = E04VerificationPipeline()
        cp3_normal = pipeline.run_checkpoint3_pre_dispatch(
            candidate=resume_ver,
            story_plan=plan,
            active_sku_id=SKU_HONEY,
            evidence_bridge=bridge,
            knowledge_verifier=adapter,
            fallback_service=FallbackRefreshService(),
            previous_provenance=prev_prov,
            session_epoch=1,
            evaluation_time=T_EVAL,
            is_fallback_candidate=False,
        )
        assert cp3_normal.admitted is False
        assert "STALE_BEFORE_DISPATCH" in cp3_normal.reason_codes

        cp3_forced_fb = pipeline.run_checkpoint3_pre_dispatch(
            candidate=resume_ver,
            story_plan=plan,
            active_sku_id=SKU_HONEY,
            evidence_bridge=bridge,
            knowledge_verifier=adapter,
            fallback_service=FallbackRefreshService(),
            previous_provenance=prev_prov,
            session_epoch=1,
            evaluation_time=T_EVAL,
            is_fallback_candidate=True,
        )
        assert cp3_forced_fb.admitted is False
        assert "RESUME_BRIDGE_FALLBACK_REFRESH_FORBIDDEN" in cp3_forced_fb.reason_codes

    def test_28_bounded_refresh_attempts_and_baseline_provenance_integrity(self) -> None:
        """SC-28: Giới hạn `max_refresh_attempts` và kiểm chứng provenance baseline (tampered seal bị chặn, reconstructed hợp lệ)."""
        bridge, adapter, store, _ = _make_bridge_and_store()
        service = FallbackRefreshService()
        snap_v1 = bridge.acquire_coherent_sku_snapshot(
            TENANT_A, SKU_HONEY, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY, SKU_TEA)
        )
        plan = _make_approved_plan()
        cand_v1 = _make_fallback_candidate(snap_v1)
        bound = service.capture_baseline(
            cand_v1, snap_v1, story_plan=plan, verifier=adapter, evaluation_time=T_EVAL
        )
        assert bound.baseline.provenance_kind == "CAPTURED_AT_APPROVAL"

        # 1. Tampered baseline seal bị từ chối ở safe_fallback và Checkpoint 3.
        tampered_b = copy.deepcopy(bound.baseline.model_dump())
        tampered_b["integrity_seal"] = "f" * 64
        forged_bound = BoundFallbackCandidate.model_validate(
            {"candidate": bound.candidate.model_dump(), "baseline": tampered_b}
        )
        s_tamper, d_tamper, c_tamper = _make_state_deps_ctx(
            bridge=bridge, adapter=adapter, plan=plan, bound_fallbacks=(forged_bound,)
        )
        u_tamper = run_safe_fallback(s_tamper, d_tamper, c_tamper)
        assert s_tamper.validated_update(**u_tamper).turn_outcome == AgentTurnOutcome.SAFE_ABORT_NO_CANDIDATE
        assert c_tamper.fallback_outcome is not None
        assert "UNTRUSTED_BASELINE_SEAL" in c_tamper.fallback_outcome.failure_reasons

        # 2. Reconstructed baseline từ snapshot lịch sử (không tin seal cũ) hoạt động hợp lệ sau restart.
        hist_payload = copy.deepcopy(snap_v1.model_dump())
        hist_payload["integrity_seal"] = None
        hist_snap = CoherentRuntimeEvidenceSnapshot.model_validate(hist_payload)
        reconstructed = service.reconstruct_baseline_from_historical_snapshot(
            cand_v1,
            hist_snap,
            story_plan=plan,
            verifier=adapter,
            historical_evaluation_time=T_EVAL,
        )
        assert reconstructed.baseline.provenance_kind == "RECONSTRUCTED_FROM_AUTHORITATIVE_HISTORY"

        # 3. max_refresh_attempts=0 chặn làm mới khi store lên v2.
        _bump_all_active_knowledge_version(store, SKU_HONEY, 2)
        s_zero, d_zero, c_zero = _make_state_deps_ctx(
            bridge=bridge,
            adapter=adapter,
            plan=plan,
            bound_fallbacks=(reconstructed,),
            max_refresh_per_boundary=0,
        )
        u_zero = run_safe_fallback(s_zero, d_zero, c_zero)
        assert s_zero.validated_update(**u_zero).turn_outcome == AgentTurnOutcome.SAFE_ABORT_NO_CANDIDATE
        assert c_zero.fallback_outcome is not None
        assert "FALLBACK_REFRESH_LIMIT_EXCEEDED" in c_zero.fallback_outcome.failure_reasons

        # 4. Với max_refresh_per_boundary=1, safe_fallback và Checkpoint 3 đều bounded <= 1 lần thử.
        s_one, d_one, c_one = _make_state_deps_ctx(
            bridge=bridge,
            adapter=adapter,
            plan=plan,
            bound_fallbacks=(reconstructed,),
            max_refresh_per_boundary=1,
        )
        u_one = run_safe_fallback(s_one, d_one, c_one)
        s_one = s_one.validated_update(**u_one)
        assert s_one.turn_outcome == AgentTurnOutcome.FALLBACK_PREAPPROVED
        assert c_one.fallback_refresh_attempts_used == 1
        assert s_one.verified_candidate is not None

        pipeline = E04VerificationPipeline.from_deps(d_one)
        cp3 = pipeline.run_checkpoint3_pre_dispatch(
            candidate=s_one.verified_candidate,
            story_plan=s_one.story_plan,
            active_sku_id=s_one.active_sku_id,
            deps=d_one,
            previous_provenance=c_one.verification_provenance,
            session_epoch=s_one.session_epoch,
            evaluation_time=T_EVAL,
            is_fallback_candidate=True,
            max_refresh_attempts=1,
        )
        assert cp3.admitted is True
        assert cp3.refresh_attempts_used <= 1
