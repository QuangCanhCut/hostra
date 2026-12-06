"""Kiểm thử đơn vị và chứng minh dừng đồ thị 12-node `P06-E04` (Workstream B3, `GBI-T06-07`).

1. File này giải quyết vấn đề gì?
   Kiểm định toàn bộ luồng thực thi LangGraph 12 node (`build_e04_storytelling_graph`,
   `run_e04_storytelling_turn`), các hàm định tuyến `T-1`/`T-2` (`routing.py`), bộ phân loại 7 mức
   ưu tiên, phát lại `PendingRetryRequest`, không trừ trùng `K` khi `transient_retry` quay về
   `bounded_rewrite`, xử lý `GraphRecursionError` fail-closed, kiểm tra deadline cuối tại
   `finalize_candidate`, và chứng minh cận trên `5 + 4*M + R + 2*T` qua vét cạn đồ thị trạng thái.
2. Trách nhiệm chính của module là gì?
   - Kiểm tra hằng số 12 node, `compute_e04_node_bound` (`B1=9, C1=25, C2=29, C1_ablation=29`),
     `compute_e04_recursion_limit` (`B1=25, C1=34, C2=39, C1_ablation=39`).
   - Kiểm tra end-to-end các kịch bản: happy path, `L1_TACTICAL_REPLAN` không kế thừa text cũ,
     `CLEAN_SKU_EXHAUSTED`, lỗi đầu lượt (`load_context` ineligible / `PermissionError` /
     `IncoherentEvidenceSnapshotError` / `SKU_LEVEL` conflict), `T04 Case A` vs `T04 Case B`,
     `RepetitionAction.REWRITE` / `SWITCH_TOPIC`, `503` + `transient_retry` (trên cả `draft_chunk`
     lẫn `bounded_rewrite` không double-charge `K`), HTTP `429`/`401` non-retryable, lỗi
     cô lập hạ tầng không sinh L2 governance proposal, `PendingRetryRequest` stale, `BACKOFF_DEADLINE_EXHAUSTED` /
     `POST_BACKOFF_DEADLINE_EXHAUSTED`, `finalize_candidate` cắt ứng viên quá deadline, và
     `GraphRecursionError` -> `SHG_08_GRAPH_RECURSION_LIMIT_EXCEEDED`.
   - Vét cạn không gian trạng thái hữu hạn (`B1`, `C1`, `C2`, `C1_ablation`) chứng minh mọi đường đi
     khả đạt (bao gồm nhánh bị từ chối và chạy đua deadline) đều dừng với tổng node `<= 5 + 4*M + R + 2*T`.
3. Module này liên kết với các thành phần nào?
   Kiểm thử `p06.agent.e04.graph`, `p06.agent.e04.routing`, toàn bộ `p06.agent.e04.nodes.*`,
   tích hợp thật với `B4` (`check_guardrails`, `verify_p05`, `safe_fallback`), `P05TrustedEvidenceBridge`,
   `E04RecoveryStateManager`, `FallbackRefreshService`, `RepetitionDetector`, và `MockLLMProvider`.
4. Input và output chính là gì?
   Input là `StoryPlan`, `VersionedKnowledgeStore`, `MockLLMProvider`/provider stub có kiểm soát;
   Output là `pytest` tất định 100% offline.
5. Có những constraints hoặc invariants quan trọng nào?
   - Không sửa bất kỳ file E01, `schemas/*`, `deps.py`, `failure_routing.py`, hay B4 nào.
   - Không bao giờ để `played_history`, `completed_topic_ids`, `story_checkpoint`, `active_sku_id`
     bị đột biến bởi đồ thị.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import pytest
from langgraph.errors import GraphRecursionError

from p06.adapters import (
    AckApplyStatus,
    P05KnowledgeAdapter,
    P05TrustedEvidenceBridge,
    PlaybackAckResult,
    PlaybackApplyResult,
)
from p06.adapters.p05_knowledge_adapter import _load_p05_modules
from p06.adapters.trusted_evidence_bridge import IncoherentEvidenceSnapshotError
from p06.agent.e04 import (
    E04RecoveryStateManager,
    SessionBudgetConfig,
    SessionBudgetCoordinator,
    TurnBudgetManager,
    compute_full_e04_story_plan_sha256,
)
from p06.agent.e04.deps import E04GraphRuntimeDeps, E04TurnExecutionContext
from p06.agent.e04.graph import build_e04_storytelling_graph, run_e04_storytelling_turn
from p06.agent.e04.nodes.finalize_candidate import run_finalize_candidate
from p06.agent.e04.routing import (
    E04_CANONICAL_NODES,
    NODE_BOUNDED_REWRITE,
    NODE_CHECK_GUARDRAILS,
    NODE_CHECK_REPETITION,
    NODE_DRAFT_CHUNK,
    NODE_EMIT_ADVISORY_PROPOSAL,
    NODE_FINALIZE_CANDIDATE,
    NODE_LOAD_CONTEXT,
    NODE_PLAN_CHUNK,
    NODE_SAFE_FALLBACK,
    NODE_TACTICAL_REPLAN,
    NODE_TRANSIENT_RETRY,
    NODE_VERIFY_P05,
    compute_e04_node_bound,
    compute_e04_recursion_limit,
)
from p06.guardrails import (
    FallbackRefreshService,
    compute_candidate_content_hash,
)
from p06.memory.repetition_detector import RepetitionConfig, RepetitionDetector
from p06.planning.blocked_topic_registry import TopicBlockRequest
from p06.planning.draft_dtos import ChunkDraftLLMOutput
from p06.providers.base import (
    GenerationRequest,
    GenerationResult,
    LLMProvider,
    ProviderCapabilities,
    ProviderExecutionConfig,
    ProviderExecutionControl,
    ProviderRateLimitError,
    ProviderTelemetry,
    ProviderTier,
    ProviderTransportError,
    TokenUsageSource,
    TransportDispatchState,
)
from p06.providers.mock_provider import MockBehavior, MockLLMProvider, MockResponseStep
from p06.schemas import (
    AgentState,
    AgentTurnOutcome,
    BlockKey,
    CandidateOrigin,
    CandidateVerificationStatus,
    CoverageMode,
    DegradationType,
    PlaybackCompleted,
    PlaybackEventSource,
    PlaybackOutcomeStatus,
    PlayedTurnSummary,
    ProposedResponseCoverage,
    ReplanFlexibilityPolicy,
    RewriteBudgetState,
    SkuVersionBinding,
    SpeechCandidate,
    StoryArc,
    StoryCheckpoint,
    StoryPlan,
    StoryPlanApprovalStatus,
    StoryTopic,
    TargetScopeMode,
    TopicBlockReason,
    TurnBudgetConfig,
)
from p06.schemas.resilience import CallRole
from p06.simulation.virtual_clock import VirtualClock

P06_ROOT: Path = Path(__file__).resolve().parents[3]
E01_SEED_PATH: Path = P06_ROOT / "data" / "products" / "e01_verified_skus.json"
P05_DIR: Path = P06_ROOT.parent / "knowledge-verification"

TENANT_A = "tenant-p06-poc-01"
SESSION_A = "sess-b3-01"
PLAN_A = "plan-b3-01"
SKU_HONEY = "SKU-HONEY-01"
SKU_TEA = "SKU-TEA-02"
T_APPROVED = datetime(2026, 11, 27, 9, 0, tzinfo=timezone.utc)
T_EVAL = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)


class _FakeClock:
    """Đồng hồ đơn điệu giả lập cho backoff và kiểm tra deadline tất định."""

    def __init__(self, initial: float = 100.0, *, advance_on_sleep: float = 0.0) -> None:
        self._now = initial
        self._advance_on_sleep = advance_on_sleep
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self._now

    def advance(self, sec: float) -> None:
        self._now += sec

    def sleep(self, sec: float) -> None:
        self.sleeps.append(sec)
        self._now += max(sec, self._advance_on_sleep)


class _RecordingHttpScriptedProvider(LLMProvider):
    """Provider E04 hỗ trợ kịch bản hỗn hợp 503/429/401/thành công và ghi lại mọi request nhận được."""

    def __init__(
        self,
        steps: list[dict[str, Any]],
        *,
        uses_http: bool = True,
        pacing_sec: float = 0.0,
    ) -> None:
        self._steps = list(steps)
        self._uses_http = uses_http
        self._pacing_sec = pacing_sec
        self.received_requests: list[tuple[GenerationRequest, CallRole]] = []

    @property
    def provider_name(self) -> str:
        return "gemini" if self._uses_http else "mock"

    @property
    def model_id(self) -> str:
        return "gemini-b3-scripted"

    @property
    def tier(self) -> ProviderTier:
        return ProviderTier.FORMAL_EXPERIMENT if self._uses_http else ProviderTier.UNIT_TEST

    def provider_capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            uses_http=self._uses_http,
            supports_e04_execution=True,
            supports_per_call_timeout=True,
            supports_transport_fencing=True,
            supports_dispatch_observation=True,
            supports_pacing_telemetry=True,
            max_http_retries_enforced_zero=True,
        )

    def estimate_projected_pacing_sec(self) -> float:
        return self._pacing_sec

    def generate_structured(
        self,
        request: GenerationRequest,
        output_schema: type[Any],
    ) -> GenerationResult[Any]:
        raise AssertionError("B3 tuyệt đối không được gọi generate_structured() cũ của E01.")

    def generate_structured_e04(
        self,
        request: GenerationRequest,
        output_schema: type[Any],
        *,
        execution_config: ProviderExecutionConfig,
        execution_control: ProviderExecutionControl,
    ) -> GenerationResult[Any]:
        self.received_requests.append((request, execution_config.call_role))
        if not self._steps:
            raise AssertionError("Hết bước kịch bản provider.")
        step = self._steps.pop(0)
        kind = step["kind"]
        tel = ProviderTelemetry(
            provider_name=self.provider_name,
            model_id=self.model_id,
            tier=self.tier,
            latency_ms=5.0,
            is_simulated_metric=not self._uses_http,
            token_usage_source=(
                TokenUsageSource.UNAVAILABLE if self._uses_http else TokenUsageSource.SIMULATED
            ),
            finish_reason=kind,
            raw_response_valid=(kind == "ok"),
            prompt_version=request.prompt_version,
            call_seq_id=execution_config.call_seq_id,
            pacing_sleep_ms=0.0,
            provider_call_excluding_pacing_ms=5.0,
            is_injected_fault=(kind != "ok"),
            is_actual_http_request=self._uses_http,
            late_result_discarded=False,
            call_role=execution_config.call_role,
        )
        if kind == "503":
            execution_control.fence.try_commit_dispatch()
            if execution_control.on_dispatch_committed is not None and self._uses_http:
                execution_control.on_dispatch_committed()
            err = ProviderTransportError(
                "HTTP 503 Service Unavailable",
                telemetry=tel,
                dispatch_state=TransportDispatchState.DISPATCHED_CONFIRMED,
                attempt_id=execution_config.attempt_id,
            )
            setattr(err, "status_code", 503)
            raise err
        if kind == "401":
            err = ProviderTransportError(
                "HTTP 401 Unauthorized",
                telemetry=tel,
                dispatch_state=TransportDispatchState.NOT_DISPATCHED_CONFIRMED,
                attempt_id=execution_config.attempt_id,
            )
            setattr(err, "status_code", 401)
            raise err
        if kind == "429":
            raise ProviderRateLimitError(
                "HTTP 429 Too Many Requests",
                telemetry=tel,
                dispatch_state=TransportDispatchState.DISPATCHED_CONFIRMED,
                attempt_id=execution_config.attempt_id,
            )
        if kind == "advance_clock":
            step["clock"].advance(step["advance_sec"])
        execution_control.fence.try_commit_dispatch()
        if execution_control.on_dispatch_committed is not None and self._uses_http:
            execution_control.on_dispatch_committed()
        parsed = output_schema(**step["payload"])
        return GenerationResult(
            parsed_output=parsed,
            raw_text=parsed.model_dump_json(),
            telemetry=tel,
        )


def _make_store_bridge_adapter() -> tuple[P05TrustedEvidenceBridge, P05KnowledgeAdapter, Any, Any]:
    p05_schemas, p05_gate = _load_p05_modules(P05_DIR)
    store = p05_gate.VersionedKnowledgeStore.from_seed_file(E01_SEED_PATH).clone()
    adapter = P05KnowledgeAdapter(store=store, p05_dir=P05_DIR)
    bridge = P05TrustedEvidenceBridge(adapter)
    return bridge, adapter, store, p05_schemas


def _make_plan(
    *,
    allow_replan: bool = True,
    max_replans_per_turn: int = 2,
    plan_revision: int = 1,
    prohibited_topics: list[str] | None = None,
    t1_talking_points: list[str] | None = None,
    with_third_topic: bool = False,
) -> StoryPlan:
    policy = (
        ReplanFlexibilityPolicy(
            allow_tactical_replan=True,
            allow_reorder_within_arc=True,
            allow_cross_arc_same_sku=True,
            allow_defer_mandatory_within_sku=True,
            allow_optional_fill_when_mandatory_blocked=True,
            max_replans_per_turn=max_replans_per_turn,
        )
        if allow_replan
        else ReplanFlexibilityPolicy()
    )
    t1 = StoryTopic(
        topic_id="topic-honey-origin",
        title="Nguồn gốc mật ong hoa cà phê",
        sku_id=SKU_HONEY,
        is_mandatory=True,
        fact_refs=["ev-e01-honey-origin"],
        allowed_claim_ids=["clm-e01-honey-allowed-01"],
        talking_points=t1_talking_points or ["Mật ong hoa cà phê Cư M'gar Đắk Lắk tự nhiên"],
    )
    t2 = StoryTopic(
        topic_id="topic-honey-shipping",
        title="Chất lượng mật ong nguyên chất",
        sku_id=SKU_HONEY,
        is_mandatory=False,
        fact_refs=["ev-e01-honey-quality"],
        allowed_claim_ids=["clm-e01-honey-allowed-01"],
        talking_points=["Không pha đường tinh luyện, không chất bảo quản"],
    )
    topics = [t1, t2]
    if with_third_topic:
        topics.append(
            StoryTopic(
                topic_id="topic-honey-quality",
                title="Chất lượng và bảo quản mật ong",
                sku_id=SKU_HONEY,
                is_mandatory=False,
                fact_refs=["ev-e01-honey-quality"],
                allowed_claim_ids=["clm-e01-honey-allowed-01"],
                talking_points=["Không pha đường, không chất bảo quản, không để tủ lạnh"],
            )
        )
    arc = StoryArc(
        arc_id="arc-honey-01",
        position=1,
        title="Mật ong hoa cà phê Đắk Lắk",
        sku_id=SKU_HONEY,
        target_duration_sec=120,
        topics=topics,
    )
    return StoryPlan(
        plan_id=PLAN_A,
        tenant_id=TENANT_A,
        session_id=SESSION_A,
        plan_revision=plan_revision,
        approval_status=StoryPlanApprovalStatus.APPROVED,
        approved_by="owner-b3-01",
        approved_at=T_APPROVED,
        session_goal="Giới thiệu trung thực mật ong hoa cà phê Đắk Lắk.",
        pinned_sku_ids=[SKU_HONEY, SKU_TEA],
        mandatory_messages=[],
        prohibited_topics=prohibited_topics or [],
        knowledge_versions_by_sku={SKU_HONEY: 1, SKU_TEA: 1},
        arcs=[arc],
        is_synthetic=True,
        replan_policy=policy,
    )


def _make_initial_state(
    plan: StoryPlan,
    *,
    max_rewrite_retries: int = 1,
    completed_topic_ids: frozenset[str] = frozenset(),
    played_history: list[PlayedTurnSummary] | None = None,
    next_topic_id: str | None = "topic-honey-origin",
) -> AgentState:
    cp = StoryCheckpoint(
        tenant_id=TENANT_A,
        session_id=SESSION_A,
        session_epoch=1,
        plan_id=plan.plan_id,
        plan_revision=plan.plan_revision,
        active_sku_id=SKU_HONEY,
        current_arc_id="arc-honey-01",
        next_topic_id=next_topic_id,
        updated_at=T_EVAL,
    )
    return AgentState(
        tenant_id=TENANT_A,
        session_id=SESSION_A,
        session_epoch=1,
        active_sku_id=SKU_HONEY,
        story_plan=plan,
        story_checkpoint=cp,
        played_history=played_history or [],
        completed_topic_ids=completed_topic_ids,
        rewrite_budget=RewriteBudgetState(max_retries=max_rewrite_retries, retries_used=0),
    )


def _make_bound_fallback(snapshot: Any, *, verifier: Any, cid: str = "fb-b3-01") -> Any:
    text = (
        "Mật ong hoa cà phê Đắk Lắk chai thủy tinh 500ml giá 159.000đ, "
        "bọc chống sốc hai lớp khi vận chuyển."
    )
    cand = SpeechCandidate(
        candidate_id=cid,
        turn_id="preapproved-turn",
        tenant_id=TENANT_A,
        session_id=SESSION_A,
        session_epoch=1,
        origin=CandidateOrigin.PREAPPROVED_FALLBACK,
        scope_mode=TargetScopeMode.SINGLE_SKU,
        sku_refs=[SKU_HONEY],
        sku_bindings=[
            SkuVersionBinding(
                sku_id=SKU_HONEY,
                knowledge_version=snapshot.snapshot_versions.knowledge_version,
                ocop_version=snapshot.snapshot_versions.ocop_version,
                rights_version=snapshot.snapshot_versions.rights_version,
                cited_evidence_ids=["ev-e01-honey-shipping"],
                stated_price_vnd=159000,
                mentions_ocop=False,
            )
        ],
        session_rights_version=1,
        intent="FALLBACK_SAFE_INFO",
        text=text,
        safe_summary="Fallback an toàn mật ong",
        semantic_breakpoint=True,
        estimated_duration_sec=5.0,
        proposed_coverage=ProposedResponseCoverage(
            covered_topic_ids=[],
            covered_intents=["FALLBACK_SAFE_INFO"],
            uncovered_intents=["topic-honey-origin"],
            coverage_mode=CoverageMode.PARTIAL,
            is_authoritative=False,
        ),
        verification_status=CandidateVerificationStatus.DRAFT,
        created_at=T_EVAL,
    )
    return FallbackRefreshService().capture_baseline(
        cand,
        snapshot=snapshot,
        story_plan=_make_plan(),
        verifier=verifier,
        evaluation_time=T_EVAL,
    )


def _make_deps(
    *,
    provider: LLMProvider,
    bridge: P05TrustedEvidenceBridge,
    adapter: P05KnowledgeAdapter,
    budget_cfg: TurnBudgetConfig,
    recovery_manager: Optional[E04RecoveryStateManager] = None,
    session_coordinator: Optional[SessionBudgetCoordinator] = None,
    clock: Optional[_FakeClock] = None,
    bound_fallbacks: tuple[Any, ...] = (),
    topic_independent_fallback_authorized: bool = False,
    repetition_config: Optional[RepetitionConfig] = None,
) -> E04GraphRuntimeDeps:
    fake_clk = clock or _FakeClock()
    return E04GraphRuntimeDeps(
        llm_provider=provider,
        knowledge_verifier=adapter,
        evidence_bridge=bridge,
        repetition_detector=RepetitionDetector(repetition_config),
        fallback_service=FallbackRefreshService(),
        bound_fallback_candidates=bound_fallbacks,
        clock=VirtualClock(start_at=T_EVAL),
        turn_budget_config=budget_cfg,
        session_coordinator=session_coordinator,
        recovery_manager=recovery_manager,
        catalog_sku_ids=(SKU_HONEY, SKU_TEA),
        monotonic_clock=fake_clk,
        sleep_fn=fake_clk.sleep,
        topic_independent_fallback_authorized=topic_independent_fallback_authorized,
    )


def _valid_origin_payload(text: str | None = None) -> dict[str, Any]:
    return {
        "text": text or "Mật ong hoa cà phê Cư M'gar Đắk Lắk chín tự nhiên, hương thơm dịu.",
        "role": "PRODUCT_STORY",
        "cited_evidence_ids": ["ev-e01-honey-origin"],
        "stated_price_vnd": None,
        "mentions_ocop": False,
        "semantic_breakpoint": True,
        "breakpoint_type": "TOPIC_END",
        "covered_claim_ids": ["clm-e01-honey-allowed-01"],
        "rationale": "Nêu đúng nguồn gốc Cư M'gar Đắk Lắk theo ev-e01-honey-origin.",
    }


def _valid_shipping_payload(text: str | None = None) -> dict[str, Any]:
    return {
        "text": text or "Mật ong hoa cà phê nguyên chất không pha đường tinh luyện, không chất bảo quản.",
        "role": "PRODUCT_STORY",
        "cited_evidence_ids": ["ev-e01-honey-quality"],
        "stated_price_vnd": None,
        "mentions_ocop": False,
        "semantic_breakpoint": True,
        "breakpoint_type": "TOPIC_END",
        "covered_claim_ids": ["clm-e01-honey-allowed-01"],
        "rationale": "Nêu chất lượng nguyên chất không pha đường theo ev-e01-honey-quality.",
    }


# ---------------------------------------------------------------------------
# 1. Node Bounds, Recursion Limits & Graph Topology
# ---------------------------------------------------------------------------


def test_canonical_nodes_and_bounds_match_spec() -> None:
    assert len(E04_CANONICAL_NODES) == 12
    assert len(set(E04_CANONICAL_NODES)) == 12
    assert compute_e04_node_bound(TurnBudgetConfig.b1_offline()) == 9
    assert compute_e04_node_bound(TurnBudgetConfig.c1_research_default()) == 25
    assert compute_e04_node_bound(TurnBudgetConfig.c2_research_default()) == 29
    assert compute_e04_node_bound(TurnBudgetConfig.c1_ablation_research_default()) == 29

    assert compute_e04_recursion_limit(TurnBudgetConfig.b1_offline()) == 25
    assert compute_e04_recursion_limit(TurnBudgetConfig.c1_research_default()) == 34
    assert compute_e04_recursion_limit(TurnBudgetConfig.c2_research_default()) == 39
    assert compute_e04_recursion_limit(TurnBudgetConfig.c1_ablation_research_default()) == 39


# ---------------------------------------------------------------------------
# 2. Happy Path, CONTINUE_NATURAL, L1 Replan & Clean Exhaustion
# ---------------------------------------------------------------------------


def test_happy_path_verified_ready_consumes_zero_r_and_one_m() -> None:
    bridge, adapter, _, _ = _make_store_bridge_adapter()
    plan = _make_plan(allow_replan=True)
    mgr = E04RecoveryStateManager.initialize(plan, session_epoch=1, active_sku_id=SKU_HONEY)
    provider = MockLLMProvider(
        response_sequence=[MockResponseStep(behavior=MockBehavior.VALID_JSON, payload=_valid_origin_payload())]
    )
    deps = _make_deps(
        provider=provider,
        bridge=bridge,
        adapter=adapter,
        budget_cfg=TurnBudgetConfig.c1_research_default(),
        recovery_manager=mgr,
    )
    state = _make_initial_state(plan, max_rewrite_retries=1)
    res = run_e04_storytelling_turn(state, deps, turn_id="turn-happy-01", sequence_index=0)

    assert res.final_state.turn_outcome == AgentTurnOutcome.VERIFIED_READY
    assert res.final_state.verified_candidate is not None
    assert res.final_state.verified_candidate.verification_status == CandidateVerificationStatus.VERIFIED
    assert res.final_state.turn_budget is not None
    assert res.final_state.turn_budget.logical_calls_used == 1
    assert res.final_state.turn_budget.replans_used == 0
    assert res.final_state.completed_topic_ids == frozenset()
    assert res.final_state.played_history == []
    assert res.final_state.active_sku_id == SKU_HONEY
    assert res.final_state.node_trace == [
        NODE_LOAD_CONTEXT,
        NODE_PLAN_CHUNK,
        NODE_DRAFT_CHUNK,
        NODE_CHECK_REPETITION,
        NODE_CHECK_GUARDRAILS,
        NODE_VERIFY_P05,
        NODE_FINALIZE_CANDIDATE,
    ]
    assert len(res.final_state.node_trace) <= compute_e04_node_bound(deps.turn_budget_config)
    assert res.verification_provenance is not None


def test_plan_chunk_l1_replan_when_natural_cursor_blocked_uses_replan_draft() -> None:
    bridge, adapter, _, _ = _make_store_bridge_adapter()
    plan = _make_plan(allow_replan=True)
    mgr = E04RecoveryStateManager.initialize(plan, session_epoch=1, active_sku_id=SKU_HONEY)
    mgr.register_topic_block(
        TopicBlockRequest(
            block_key=BlockKey(
                tenant_id=TENANT_A,
                session_id=SESSION_A,
                plan_id=plan.plan_id,
                sku_id=SKU_HONEY,
                plan_revision=plan.plan_revision,
                topic_id="topic-honey-origin",
            ),
            reason=TopicBlockReason.POLICY_PROHIBITED,
            blocked_at_turn_index=0,
            details="Chủ đề gốc đã bị khóa chính sách từ lượt trước.",
        )
    )
    provider = _RecordingHttpScriptedProvider(
        [{"kind": "ok", "payload": _valid_shipping_payload()}],
        uses_http=False,
    )
    deps = _make_deps(
        provider=provider,
        bridge=bridge,
        adapter=adapter,
        budget_cfg=TurnBudgetConfig.c1_research_default(),
        recovery_manager=mgr,
    )
    state = _make_initial_state(plan, max_rewrite_retries=1)
    res = run_e04_storytelling_turn(state, deps, turn_id="turn-l1-plan-01", sequence_index=1)

    assert res.final_state.turn_outcome == AgentTurnOutcome.VERIFIED_READY
    assert res.final_state.selected_topic_id == "topic-honey-shipping"
    assert res.final_state.turn_budget is not None
    assert res.final_state.turn_budget.replans_used == 1
    assert res.final_state.turn_budget.replan_draft_calls == 1
    assert res.final_state.turn_budget.initial_draft_calls == 0
    assert provider.received_requests[0][1] == CallRole.REPLAN_DRAFT
    assert any(s.degradation_type == DegradationType.REPLAN_L1_APPLIED for s in res.degradation_signals)


def test_clean_sku_exhausted_terminates_without_llm_or_fallback() -> None:
    bridge, adapter, _, _ = _make_store_bridge_adapter()
    plan = _make_plan(allow_replan=True)
    mgr = E04RecoveryStateManager.initialize(plan, session_epoch=1, active_sku_id=SKU_HONEY)
    provider = MockLLMProvider(response_sequence=[])
    deps = _make_deps(
        provider=provider,
        bridge=bridge,
        adapter=adapter,
        budget_cfg=TurnBudgetConfig.c1_research_default(),
        recovery_manager=mgr,
    )
    state = _make_initial_state(
        plan,
        completed_topic_ids=frozenset({"topic-honey-origin", "topic-honey-shipping"}),
        next_topic_id=None,
    )
    res = run_e04_storytelling_turn(state, deps, turn_id="turn-clean-end", sequence_index=2)

    assert res.should_terminate is True
    assert res.final_state.turn_outcome == AgentTurnOutcome.SAFE_ABORT_NO_CANDIDATE
    assert res.final_state.verified_candidate is None
    assert res.final_state.node_trace == [
        NODE_LOAD_CONTEXT,
        NODE_PLAN_CHUNK,
        NODE_FINALIZE_CANDIDATE,
    ]
    assert res.final_state.turn_budget is not None
    assert res.final_state.turn_budget.logical_calls_used == 0


# ---------------------------------------------------------------------------
# 3. Load Context Fail-Closed & No LLM Calls
# ---------------------------------------------------------------------------


def test_load_context_ineligible_sku_prevents_llm_and_emits_l2_proposal() -> None:
    bridge, adapter, store, p05_schemas = _make_store_bridge_adapter()
    # Thu hồi OCOP để SKU mất điều kiện.
    non_verified_ocop = next(s for s in p05_schemas.OcopStatus if s.value != "VERIFIED")
    store.update_ocop_status(SKU_HONEY, non_verified_ocop)

    plan = _make_plan(allow_replan=True)
    mgr = E04RecoveryStateManager.initialize(plan, session_epoch=1, active_sku_id=SKU_HONEY)
    provider = _RecordingHttpScriptedProvider([], uses_http=False)
    deps = _make_deps(
        provider=provider,
        bridge=bridge,
        adapter=adapter,
        budget_cfg=TurnBudgetConfig.c1_research_default(),
        recovery_manager=mgr,
    )
    state = _make_initial_state(plan)
    res = run_e04_storytelling_turn(state, deps, turn_id="turn-ineligible-01", sequence_index=0)

    assert len(provider.received_requests) == 0
    assert res.final_state.turn_outcome == AgentTurnOutcome.SAFE_ABORT_NO_CANDIDATE
    assert res.final_state.verified_candidate is None
    assert NODE_EMIT_ADVISORY_PROPOSAL in res.final_state.node_trace
    assert NODE_DRAFT_CHUNK not in res.final_state.node_trace
    assert len(res.advisory_proposals) == 1
    assert res.advisory_proposals[0].auto_activate_permitted is False
    assert res.advisory_proposals[0].approval_status == "REVIEW_REQUIRED"


def test_load_context_incoherent_snapshot_prevents_llm_and_safely_aborts() -> None:
    _, adapter, _, _ = _make_store_bridge_adapter()

    class _FailingBridge:
        def acquire_coherent_sku_snapshot(self, tenant_id: str, sku_id: str, **kwargs: Any) -> Any:
            raise IncoherentEvidenceSnapshotError(
                "Dữ liệu trôi giữa hai lần đọc.",
                code="SNAPSHOT_INCOHERENT_AFTER_BOUNDED_RETRIES",
            )

    plan = _make_plan(allow_replan=True)
    provider = _RecordingHttpScriptedProvider([], uses_http=False)
    deps = _make_deps(
        provider=provider,
        bridge=_FailingBridge(),  # type: ignore[arg-type]
        adapter=adapter,
        budget_cfg=TurnBudgetConfig.c1_research_default(),
    )
    state = _make_initial_state(plan)
    res = run_e04_storytelling_turn(state, deps, turn_id="turn-incoh-01", sequence_index=0)

    assert len(provider.received_requests) == 0
    assert res.final_state.turn_outcome == AgentTurnOutcome.SAFE_ABORT_NO_CANDIDATE
    assert NODE_DRAFT_CHUNK not in res.final_state.node_trace
    assert res.advisory_proposals == ()


# ---------------------------------------------------------------------------
# 4. Guardrails T04 Case A / Case B & Repetition REWRITE / SWITCH_TOPIC
# ---------------------------------------------------------------------------


def test_guardrails_t04_case_a_triggers_tactical_replan_fresh_draft_without_old_text() -> None:
    bridge, adapter, _, _ = _make_store_bridge_adapter()
    # Topic 1 chứa cụm cấm trong StoryPlan.prohibited_topics -> T04 Case A khi check_topic!
    plan = _make_plan(
        allow_replan=True,
        prohibited_topics=["chữa bách bệnh"],
        t1_talking_points=["chữa bách bệnh tự nhiên"],
    )
    mgr = E04RecoveryStateManager.initialize(plan, session_epoch=1, active_sku_id=SKU_HONEY)
    provider = _RecordingHttpScriptedProvider(
        [
            {"kind": "ok", "payload": _valid_origin_payload()},
            {"kind": "ok", "payload": _valid_shipping_payload()},
        ],
        uses_http=False,
    )
    deps = _make_deps(
        provider=provider,
        bridge=bridge,
        adapter=adapter,
        budget_cfg=TurnBudgetConfig.c1_research_default(),
        recovery_manager=mgr,
    )
    state = _make_initial_state(plan, max_rewrite_retries=1)
    res = run_e04_storytelling_turn(state, deps, turn_id="turn-case-a-01", sequence_index=0)

    assert res.final_state.turn_outcome == AgentTurnOutcome.VERIFIED_READY
    assert res.final_state.selected_topic_id == "topic-honey-shipping"
    assert NODE_TACTICAL_REPLAN in res.final_state.node_trace
    assert res.final_state.turn_budget is not None
    assert res.final_state.turn_budget.replans_used == 1
    assert res.final_state.turn_budget.replan_draft_calls == 1
    # Prompt của lượt REPLAN_DRAFT không bao giờ chứa previous_draft_text của topic cũ.
    replan_req, replan_role = provider.received_requests[1]
    assert replan_role == CallRole.REPLAN_DRAFT
    assert "previous_draft_text" not in replan_req.user_prompt
    assert "topic-honey-origin" in mgr.registry.active_blocked_ids(SKU_HONEY)


def test_guardrails_t04_case_b_wording_triggers_bounded_rewrite_same_topic() -> None:
    bridge, adapter, _, _ = _make_store_bridge_adapter()
    plan = _make_plan(allow_replan=True)
    mgr = E04RecoveryStateManager.initialize(plan, session_epoch=1, active_sku_id=SKU_HONEY)
    bad_wording = _valid_origin_payload(
        "Mật ong hoa cà phê Đắk Lắk giúp chữa khỏi đau dạ dày ngay."
    )
    provider = _RecordingHttpScriptedProvider(
        [
            {"kind": "ok", "payload": bad_wording},
            {"kind": "ok", "payload": _valid_origin_payload()},
        ],
        uses_http=False,
    )
    deps = _make_deps(
        provider=provider,
        bridge=bridge,
        adapter=adapter,
        budget_cfg=TurnBudgetConfig.c1_research_default(),
        recovery_manager=mgr,
    )
    state = _make_initial_state(plan, max_rewrite_retries=1)
    res = run_e04_storytelling_turn(state, deps, turn_id="turn-case-b-01", sequence_index=0)

    assert res.final_state.turn_outcome == AgentTurnOutcome.VERIFIED_READY
    assert res.final_state.selected_topic_id == "topic-honey-origin"
    assert NODE_BOUNDED_REWRITE in res.final_state.node_trace
    assert NODE_TACTICAL_REPLAN not in res.final_state.node_trace
    assert res.final_state.turn_budget is not None
    assert res.final_state.turn_budget.rewrite_retries_used == 1
    assert res.final_state.turn_budget.replans_used == 0
    assert "topic-honey-origin" not in mgr.registry.active_blocked_ids(SKU_HONEY)


def test_repetition_switch_topic_blocks_novelty_and_replans_without_completing_topic() -> None:
    bridge, adapter, _, _ = _make_store_bridge_adapter()
    plan = _make_plan(allow_replan=True)
    mgr = E04RecoveryStateManager.initialize(plan, session_epoch=1, active_sku_id=SKU_HONEY)

    # Ghi nhận 1 lượt đã phát thật qua ACK cho topic-honey-origin với claim-01.
    prev_cp = StoryCheckpoint(
        tenant_id=TENANT_A,
        session_id=SESSION_A,
        session_epoch=1,
        plan_id=plan.plan_id,
        plan_revision=plan.plan_revision,
        active_sku_id=SKU_HONEY,
        current_arc_id="arc-honey-01",
        next_topic_id="topic-honey-origin",
        last_completed_chunk_id="chunk-prev-0",
        last_playback_event_id="pb-prev-0",
        updated_at=T_EVAL - timedelta(seconds=10),
    )
    ev = PlaybackCompleted(
        playback_event_id="pb-prev-0",
        tenant_id=TENANT_A,
        session_id=SESSION_A,
        session_epoch=1,
        turn_id="turn-prev-0",
        candidate_id="cand-prev-0",
        chunk_id="chunk-prev-0",
        sku_refs=[SKU_HONEY],
        confirmed_topic_ids=["topic-honey-origin"],
        spoken_text="Mật ong hoa cà phê thu hoạch chính vụ từ vùng cao nguyên Đắk Lắk.",
        actual_duration_ms=4000,
        occurred_at=T_EVAL - timedelta(seconds=10),
        event_source=PlaybackEventSource.SIMULATED_HARNESS,
        is_simulated=True,
        simulation_run_id="sim-b3-01",
    )
    mgr.apply_authoritative_playback_ack(
        PlaybackAckResult(
            outcome=PlaybackOutcomeStatus.COMPLETED,
            event=ev,
            plan_revision=1,
            turn_id="turn-prev-0",
            candidate_id="cand-prev-0",
        ),
        PlaybackApplyResult(
            applied=True,
            status=AckApplyStatus.APPLIED,
            checkpoint=prev_cp,
            played_history_count=1,
            completed_topic_ids=frozenset(),
        ),
        attempted_turn_index=0,
    )
    played_summary = PlayedTurnSummary.from_playback_completed(
        ev,
        intent="PROACTIVE_STORY:topic-honey-origin",
        covered_claim_ids=["clm-e01-honey-allowed-01"],
    )

    # Lần 1 nói lại đúng claim-01 trên cùng topic với từ ngữ khác (dưới ngưỡng lexical, trên fact_overlap -> SWITCH_TOPIC).
    provider = _RecordingHttpScriptedProvider(
        [
            {
                "kind": "ok",
                "payload": _valid_origin_payload(
                    "Mùa hoa nở rộ ở buôn làng cho ra giọt ngọt thanh tự nhiên."
                ),
            },
            {"kind": "ok", "payload": _valid_shipping_payload()},
        ],
        uses_http=False,
    )
    deps = _make_deps(
        provider=provider,
        bridge=bridge,
        adapter=adapter,
        budget_cfg=TurnBudgetConfig.c1_research_default(),
        recovery_manager=mgr,
    )
    state = _make_initial_state(plan, played_history=[played_summary])
    res = run_e04_storytelling_turn(state, deps, turn_id="turn-switch-01", sequence_index=1)

    assert res.final_state.turn_outcome == AgentTurnOutcome.VERIFIED_READY
    assert res.final_state.selected_topic_id == "topic-honey-shipping"
    assert "topic-honey-origin" in res.excluded_topic_ids
    assert "topic-honey-origin" in mgr.registry.active_blocked_ids(SKU_HONEY)
    assert "topic-honey-origin" not in res.final_state.completed_topic_ids
    assert NODE_TACTICAL_REPLAN in res.final_state.node_trace


# ---------------------------------------------------------------------------
# 5. Transient Retry, No Double-Charge K, 401/429, Backoff & Deadline Races
# ---------------------------------------------------------------------------


def test_transient_retry_replays_exact_request_and_never_double_charges_k() -> None:
    bridge, adapter, _, _ = _make_store_bridge_adapter()
    plan = _make_plan(allow_replan=True)
    mgr = E04RecoveryStateManager.initialize(plan, session_epoch=1, active_sku_id=SKU_HONEY)
    fake_clock = _FakeClock(initial=100.0)
    sess_coord = SessionBudgetCoordinator(
        SessionBudgetConfig(max_logical_calls=10, max_actual_http_requests=10)
    )

    # Bước 1: initial draft bị lỗi hygiene (rò ID ev-...) -> check_guardrails -> bounded_rewrite
    # Bước 2: bounded_rewrite gọi HTTP bị 503 -> transient_retry -> quay lại bounded_rewrite
    # Bước 3: bounded_rewrite phát lại đúng request với CallRole.TRANSIENT_RETRY -> VERIFIED!
    leaked_payload = _valid_origin_payload(
        "Mật ong hoa cà phê Đắk Lắk mã ev-e01-honey-origin rất thơm ngon."
    )
    provider = _RecordingHttpScriptedProvider(
        [
            {"kind": "ok", "payload": leaked_payload},
            {"kind": "503"},
            {"kind": "ok", "payload": _valid_origin_payload()},
        ],
        uses_http=True,
    )
    deps = _make_deps(
        provider=provider,
        bridge=bridge,
        adapter=adapter,
        budget_cfg=TurnBudgetConfig.c1_research_default(),  # K=1, T=1, R=2, M=4
        recovery_manager=mgr,
        session_coordinator=sess_coord,
        clock=fake_clock,
    )
    state = _make_initial_state(plan, max_rewrite_retries=1)
    res = run_e04_storytelling_turn(state, deps, turn_id="turn-tr-k-01", sequence_index=0)

    assert res.final_state.turn_outcome == AgentTurnOutcome.VERIFIED_READY
    assert res.final_state.rewrite_budget.retries_used == 1
    assert res.final_state.turn_budget is not None
    assert res.final_state.turn_budget.initial_draft_calls == 1
    assert res.final_state.turn_budget.rewrite_retries_used == 1
    assert res.final_state.turn_budget.transient_retries_used == 1
    assert res.final_state.turn_budget.logical_calls_used == 3
    assert NODE_TRANSIENT_RETRY in res.final_state.node_trace
    assert len(fake_clock.sleeps) == 1 and fake_clock.sleeps[0] == pytest.approx(0.25)

    # Phát lại phải dùng y hệt prompt & request_id của bounded_rewrite, nhưng với CallRole.TRANSIENT_RETRY.
    req_rewrite, role_rewrite = provider.received_requests[1]
    req_retry, role_retry = provider.received_requests[2]
    assert role_rewrite == CallRole.BOUNDED_REWRITE
    assert role_retry == CallRole.TRANSIENT_RETRY
    assert req_retry.request_id == req_rewrite.request_id
    assert req_retry.user_prompt == req_rewrite.user_prompt


def test_http_401_and_429_are_non_retryable_and_never_fabricate_l2_proposal() -> None:
    for err_kind in ("401", "429"):
        bridge, adapter, _, _ = _make_store_bridge_adapter()
        plan = _make_plan(allow_replan=True)
        sess_coord = SessionBudgetCoordinator(
            SessionBudgetConfig(max_logical_calls=10, max_actual_http_requests=10)
        )
        provider = _RecordingHttpScriptedProvider([{"kind": err_kind}], uses_http=True)
        deps = _make_deps(
            provider=provider,
            bridge=bridge,
            adapter=adapter,
            budget_cfg=TurnBudgetConfig.c1_research_default(),
            session_coordinator=sess_coord,
        )
        state = _make_initial_state(plan, max_rewrite_retries=1)
        res = run_e04_storytelling_turn(state, deps, turn_id=f"turn-{err_kind}", sequence_index=0)

        assert res.final_state.turn_outcome == AgentTurnOutcome.SAFE_ABORT_NO_CANDIDATE
        assert NODE_TRANSIENT_RETRY not in res.final_state.node_trace
        assert NODE_BOUNDED_REWRITE not in res.final_state.node_trace
        assert res.advisory_proposals == ()


def test_post_backoff_deadline_exhausted_exits_acyclic_without_provider_call() -> None:
    bridge, adapter, _, _ = _make_store_bridge_adapter()
    plan = _make_plan(allow_replan=True)
    # Khi sleep 0.25s, clock nhảy vọt thêm 15s làm hết compute_deadline_sec (15s) sau backoff.
    fake_clock = _FakeClock(initial=100.0, advance_on_sleep=15.0)
    sess_coord = SessionBudgetCoordinator(
        SessionBudgetConfig(max_logical_calls=10, max_actual_http_requests=10)
    )
    provider = _RecordingHttpScriptedProvider([{"kind": "503"}], uses_http=True)
    deps = _make_deps(
        provider=provider,
        bridge=bridge,
        adapter=adapter,
        budget_cfg=TurnBudgetConfig.c1_research_default(),
        session_coordinator=sess_coord,
        clock=fake_clock,
    )
    state = _make_initial_state(plan)
    res = run_e04_storytelling_turn(state, deps, turn_id="turn-post-backoff", sequence_index=0)

    assert len(provider.received_requests) == 1  # Không gọi lại provider sau POST_BACKOFF_DEADLINE_EXHAUSTED
    assert NODE_TRANSIENT_RETRY in res.final_state.node_trace
    assert res.final_state.turn_outcome == AgentTurnOutcome.SAFE_ABORT_NO_CANDIDATE
    assert res.non_retryable_failure is not None
    assert "POST_BACKOFF_DEADLINE_EXHAUSTED" in res.non_retryable_failure
    assert res.advisory_proposals == ()


def test_pending_retry_request_stale_snapshot_rejected() -> None:
    bridge, adapter, _, _ = _make_store_bridge_adapter()
    plan = _make_plan(allow_replan=True)
    snap = bridge.acquire_coherent_sku_snapshot(
        TENANT_A, SKU_HONEY, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY, SKU_TEA)
    )
    fb = _make_bound_fallback(snap, verifier=adapter)
    provider = _RecordingHttpScriptedProvider([{"kind": "503"}], uses_http=False)
    fake_clock = _FakeClock(initial=100.0)
    deps = _make_deps(
        provider=provider,
        bridge=bridge,
        adapter=adapter,
        budget_cfg=TurnBudgetConfig.c1_research_default(),
        clock=fake_clock,
        bound_fallbacks=(fb,),
    )
    state = _make_initial_state(plan)
    bm = TurnBudgetManager(
        deps.turn_budget_config,
        approved_replan_policy=plan.replan_policy,
        tenant_id=TENANT_A,
        session_id=SESSION_A,
        session_epoch=1,
        plan_id=plan.plan_id,
        plan_revision=plan.plan_revision,
        turn_id="turn-stale-retry",
        approved_plan_sha256=compute_full_e04_story_plan_sha256(plan),
        active_sku_id=SKU_HONEY,
        monotonic_clock=fake_clock,
        sleep_fn=fake_clock.sleep,
    )
    ctx = E04TurnExecutionContext(
        turn_id="turn-stale-retry",
        budget_manager=bm,
        approved_plan_sha256=compute_full_e04_story_plan_sha256(plan),
    )

    from p06.agent.e04.nodes.draft_chunk import run_draft_chunk
    from p06.agent.e04.nodes.load_context import run_load_context
    from p06.agent.e04.nodes.plan_chunk import run_plan_chunk
    from p06.agent.e04.nodes.transient_retry import run_transient_retry

    s1 = state.validated_update(**run_load_context(state, deps, ctx))
    s2 = s1.validated_update(**run_plan_chunk(s1, deps, ctx))
    s3 = s2.validated_update(**run_draft_chunk(s2, deps, ctx))
    assert ctx.pending_retry_request is not None

    # Giả lập snapshot mới trôi ở giữa trước khi vào transient_retry.
    _, _, store2, _ = _make_store_bridge_adapter()
    store2.update_price(SKU_HONEY, 165000)
    adapter2 = P05KnowledgeAdapter(store=store2, p05_dir=P05_DIR)
    bridge2 = P05TrustedEvidenceBridge(adapter2)
    ctx.current_snapshot = bridge2.acquire_coherent_sku_snapshot(
        TENANT_A, SKU_HONEY, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY, SKU_TEA)
    )
    run_transient_retry(s3, deps, ctx)
    assert ctx.transient_retry_active is False
    assert ctx.non_retryable_failure is not None
    assert "STALE_PENDING_RETRY_REQUEST" in ctx.non_retryable_failure


def test_finalize_candidate_strips_verified_candidate_after_hard_deadline() -> None:
    bridge, adapter, _, _ = _make_store_bridge_adapter()
    plan = _make_plan(allow_replan=True)
    snap = bridge.acquire_coherent_sku_snapshot(
        TENANT_A, SKU_HONEY, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY, SKU_TEA)
    )
    fake_clock = _FakeClock(initial=100.0)
    cfg = TurnBudgetConfig.c1_research_default()  # wall=45.0s
    bm = TurnBudgetManager(
        cfg,
        approved_replan_policy=plan.replan_policy,
        tenant_id=TENANT_A,
        session_id=SESSION_A,
        session_epoch=1,
        plan_id=plan.plan_id,
        plan_revision=plan.plan_revision,
        turn_id="turn-hard-deadline",
        approved_plan_sha256=compute_full_e04_story_plan_sha256(plan),
        active_sku_id=SKU_HONEY,
        monotonic_clock=fake_clock,
        sleep_fn=fake_clock.sleep,
    )
    ctx = E04TurnExecutionContext(
        turn_id="turn-hard-deadline",
        budget_manager=bm,
        approved_plan_sha256=compute_full_e04_story_plan_sha256(plan),
        current_snapshot=snap,
    )
    verified_cand = SpeechCandidate(
        candidate_id="cand-late-01",
        turn_id="turn-hard-deadline",
        tenant_id=TENANT_A,
        session_id=SESSION_A,
        session_epoch=1,
        origin=CandidateOrigin.PROACTIVE_STORY,
        source_chunk_id="chunk-late-01",
        scope_mode=TargetScopeMode.SINGLE_SKU,
        sku_refs=[SKU_HONEY],
        sku_bindings=[snap.view.to_version_binding(["ev-e01-honey-origin"])],
        session_rights_version=1,
        intent="PROACTIVE_STORY:topic-honey-origin",
        text="Mật ong hoa cà phê Cư M'gar Đắk Lắk thu hoạch chính vụ.",
        safe_summary="Late verified",
        semantic_breakpoint=True,
        estimated_duration_sec=4.0,
        proposed_coverage=ProposedResponseCoverage(
            covered_topic_ids=["topic-honey-origin"],
            covered_intents=["Nguồn gốc"],
            coverage_mode=CoverageMode.FULL,
            is_authoritative=False,
        ),
        verification_status=CandidateVerificationStatus.VERIFIED,
        verified_by_gate_decision_id="gate-late-01",
        verified_at=T_EVAL,
        created_at=T_EVAL,
    )
    state = _make_initial_state(plan).validated_update(verified_candidate=verified_cand)
    deps = _make_deps(
        provider=_RecordingHttpScriptedProvider([], uses_http=False),
        bridge=bridge,
        adapter=adapter,
        budget_cfg=cfg,
        clock=fake_clock,
    )

    # Vượt quá hard_wall_clock_deadline_sec=45.0s trước khi finalize_candidate chạy.
    fake_clock.advance(46.0)
    updates = run_finalize_candidate(state, deps, ctx)
    final_s = state.validated_update(**updates)

    assert final_s.turn_outcome == AgentTurnOutcome.SAFE_ABORT_NO_CANDIDATE
    assert final_s.verified_candidate is None
    assert ctx.non_retryable_failure == "TIME_BUDGET_EXHAUSTED"


def test_graph_recursion_error_fails_closed_with_shg_08(monkeypatch: pytest.MonkeyPatch) -> None:
    bridge, adapter, _, _ = _make_store_bridge_adapter()
    plan = _make_plan(allow_replan=True)
    provider = _RecordingHttpScriptedProvider([], uses_http=False)
    deps = _make_deps(
        provider=provider,
        bridge=bridge,
        adapter=adapter,
        budget_cfg=TurnBudgetConfig.b1_offline(),
    )

    class _LoopingGraph:
        def invoke(self, state: Any, config: Any = None) -> Any:
            raise GraphRecursionError("Simulated recursion limit exceeded")

    monkeypatch.setattr(
        "p06.agent.e04.graph.build_e04_storytelling_graph",
        lambda *_args, **_kwargs: _LoopingGraph(),
    )
    state = _make_initial_state(plan, max_rewrite_retries=0)
    res = run_e04_storytelling_turn(state, deps, turn_id="turn-recursion-01", sequence_index=0)

    assert res.final_state.turn_outcome == AgentTurnOutcome.SAFE_ABORT_NO_CANDIDATE
    assert res.final_state.verified_candidate is None
    assert res.non_retryable_failure == "SHG_08_GRAPH_RECURSION_LIMIT_EXCEEDED"


def test_b1_counterexample_t04_case_a_respects_nine_node_bound_and_preserves_governance() -> None:
    bridge, adapter, _, _ = _make_store_bridge_adapter()
    plan = _make_plan(
        allow_replan=False,
        prohibited_topics=["chữa bách bệnh"],
        t1_talking_points=["chữa bách bệnh tự nhiên"],
    )
    mgr = E04RecoveryStateManager.initialize(plan, session_epoch=1, active_sku_id=SKU_HONEY)
    provider = _RecordingHttpScriptedProvider(
        [{"kind": "ok", "payload": _valid_origin_payload()}],
        uses_http=False,
    )
    deps = _make_deps(
        provider=provider,
        bridge=bridge,
        adapter=adapter,
        budget_cfg=TurnBudgetConfig.b1_offline(),
        recovery_manager=mgr,
    )
    state = _make_initial_state(plan, max_rewrite_retries=0)
    res = run_e04_storytelling_turn(state, deps, turn_id="turn-b1-case-a", sequence_index=0)

    assert len(res.final_state.node_trace) <= 9
    assert NODE_TACTICAL_REPLAN not in res.final_state.node_trace
    assert NODE_BOUNDED_REWRITE not in res.final_state.node_trace
    assert NODE_TRANSIENT_RETRY not in res.final_state.node_trace
    assert NODE_EMIT_ADVISORY_PROPOSAL in res.final_state.node_trace
    assert len(res.advisory_proposals) == 1
    assert res.advisory_proposals[0].auto_activate_permitted is False
    assert "topic-honey-origin" in mgr.registry.active_blocked_ids(SKU_HONEY)


def test_pre_backoff_deadline_exhausted_skips_sleep_and_exits_acyclic() -> None:
    bridge, adapter, _, _ = _make_store_bridge_adapter()
    plan = _make_plan(allow_replan=True)
    fake_clock = _FakeClock(initial=100.0)
    sess_coord = SessionBudgetCoordinator(
        SessionBudgetConfig(max_logical_calls=10, max_actual_http_requests=10)
    )
    cfg = TurnBudgetConfig.c1_research_default()  # compute_deadline=15s, reserve=1.5s, min_call=1s
    # Khi gọi provider lần 1, clock nhảy 12.4s -> còn lại 1.1s cho LLM (< min_call + 0.25 backoff = 1.25s)
    provider = _RecordingHttpScriptedProvider(
        [{"kind": "503"}],
        uses_http=True,
    )
    # Bọc provider để đẩy clock ngay lúc xảy ra 503
    orig_exec = provider.generate_structured_e04

    def _wrapped_exec(*args: Any, **kwargs: Any) -> Any:
        fake_clock.advance(12.4)
        return orig_exec(*args, **kwargs)

    provider.generate_structured_e04 = _wrapped_exec  # type: ignore[method-assign]
    deps = _make_deps(
        provider=provider,
        bridge=bridge,
        adapter=adapter,
        budget_cfg=cfg,
        session_coordinator=sess_coord,
        clock=fake_clock,
    )
    state = _make_initial_state(plan)
    res = run_e04_storytelling_turn(state, deps, turn_id="turn-pre-backoff", sequence_index=0)

    assert len(provider.received_requests) == 1
    assert fake_clock.sleeps == []
    assert NODE_TRANSIENT_RETRY not in res.final_state.node_trace
    assert res.final_state.turn_outcome == AgentTurnOutcome.SAFE_ABORT_NO_CANDIDATE


def test_execution_rejected_pre_invocation_t2_consumes_zero_budget() -> None:
    bridge, adapter, _, _ = _make_store_bridge_adapter()
    plan = _make_plan(allow_replan=True)
    # Phiên đã cạn HTTP quota (0 request cho phép) -> E04ExecutionRejectedError trước khi gọi provider.
    sess_coord = SessionBudgetCoordinator(
        SessionBudgetConfig(max_logical_calls=10, max_actual_http_requests=0)
    )
    provider = _RecordingHttpScriptedProvider(
        [{"kind": "ok", "payload": _valid_origin_payload()}],
        uses_http=True,
    )
    deps = _make_deps(
        provider=provider,
        bridge=bridge,
        adapter=adapter,
        budget_cfg=TurnBudgetConfig.c1_research_default(),
        session_coordinator=sess_coord,
    )
    state = _make_initial_state(plan)
    res = run_e04_storytelling_turn(state, deps, turn_id="turn-exec-rej", sequence_index=0)

    assert len(provider.received_requests) == 0
    assert res.final_state.turn_budget is not None
    assert res.final_state.turn_budget.logical_calls_used == 0
    assert res.final_state.turn_outcome == AgentTurnOutcome.SAFE_ABORT_NO_CANDIDATE


def test_repetition_rewrite_triggers_bounded_rewrite_and_verifies() -> None:
    bridge, adapter, _, _ = _make_store_bridge_adapter()
    plan = _make_plan(allow_replan=True)
    mgr = E04RecoveryStateManager.initialize(plan, session_epoch=1, active_sku_id=SKU_HONEY)
    dup_text = "Mật ong hoa cà phê Cư M'gar Đắk Lắk chín tự nhiên, hương thơm dịu."
    played_summary = PlayedTurnSummary(
        playback_event_id="pb-rep-0",
        turn_id="turn-rep-0",
        candidate_id="cand-rep-0",
        chunk_id="chunk-rep-0",
        sku_refs=[SKU_HONEY],
        topic_ids=["topic-honey-shipping"],
        covered_claim_ids=["clm-e01-honey-allowed-02"],
        intent="PROACTIVE_STORY:topic-honey-shipping",
        spoken_text=dup_text,
        occurred_at=T_EVAL - timedelta(seconds=10),
        is_simulated=True,
    )
    fresh_text = "Đặc sản cao nguyên Cư M'gar có sắc vàng hổ phách và vị thanh tự nhiên."
    provider = _RecordingHttpScriptedProvider(
        [
            {"kind": "ok", "payload": _valid_origin_payload(dup_text)},
            {"kind": "ok", "payload": _valid_origin_payload(fresh_text)},
        ],
        uses_http=False,
    )
    deps = _make_deps(
        provider=provider,
        bridge=bridge,
        adapter=adapter,
        budget_cfg=TurnBudgetConfig.c1_research_default(),
        recovery_manager=mgr,
    )
    state = _make_initial_state(plan, max_rewrite_retries=1, played_history=[played_summary])
    res = run_e04_storytelling_turn(state, deps, turn_id="turn-rep-rw-01", sequence_index=1)

    assert res.final_state.turn_outcome == AgentTurnOutcome.VERIFIED_READY
    assert NODE_BOUNDED_REWRITE in res.final_state.node_trace
    assert res.final_state.turn_budget is not None
    assert res.final_state.turn_budget.rewrite_retries_used == 1
    assert res.final_state.turn_budget.logical_calls_used == 2


def test_l2_advisory_proposal_deduplicated_across_turns() -> None:
    bridge, adapter, _, _ = _make_store_bridge_adapter()
    plan = _make_plan(
        allow_replan=False,
        prohibited_topics=["chữa bách bệnh"],
        t1_talking_points=["chữa bách bệnh tự nhiên"],
    )
    mgr = E04RecoveryStateManager.initialize(plan, session_epoch=1, active_sku_id=SKU_HONEY)
    provider = _RecordingHttpScriptedProvider(
        [
            {"kind": "ok", "payload": _valid_origin_payload()},
        ],
        uses_http=False,
    )
    deps = _make_deps(
        provider=provider,
        bridge=bridge,
        adapter=adapter,
        budget_cfg=TurnBudgetConfig.c1_research_default(),
        recovery_manager=mgr,
    )
    state = _make_initial_state(plan, max_rewrite_retries=0)
    res1 = run_e04_storytelling_turn(state, deps, turn_id="turn-l2-dedup-1", sequence_index=0)
    assert len(res1.advisory_proposals) == 1
    prop_id = res1.advisory_proposals[0].proposal_id

    # Lượt 2: cùng blocker trên cùng plan_revision -> suppressed_duplicate_proposal=True, giữ nguyên existing_proposal_id thật.
    res2 = run_e04_storytelling_turn(state, deps, turn_id="turn-l2-dedup-2", sequence_index=1)
    assert res2.advisory_proposals == ()
    assert any(
        s.suppressed_duplicate_proposal and s.existing_proposal_id == prop_id
        for s in res2.degradation_signals
    )


# ---------------------------------------------------------------------------
# 6. Programmatic Finite-State Enumeration Proving Node Bound (GBI-T06-07)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("preset_name", "cfg"),
    [
        ("B1", TurnBudgetConfig.b1_offline()),
        ("C1", TurnBudgetConfig.c1_research_default()),
        ("C2", TurnBudgetConfig.c2_research_default()),
        ("C1_ablation", TurnBudgetConfig.c1_ablation_research_default()),
    ],
)
def test_finite_state_enumeration_proves_node_bound_across_all_presets(
    preset_name: str,
    cfg: TurnBudgetConfig,
) -> None:
    """Vét cạn toàn bộ đường đi hợp lệ trên đồ thị 12-node theo luật `T-1`/`T-2` cho từng preset."""
    max_m = cfg.max_logical_calls
    max_k = cfg.max_rewrite_retries
    max_r = cfg.max_replans
    max_t = cfg.max_transient_retries
    node_bound = compute_e04_node_bound(cfg)
    rec_limit = compute_e04_recursion_limit(cfg)

    # State tuple: (node, m_used, init_used, replan_draft_used, k_used, t_used, r_used, caller_node)
    # Bảo toàn bất biến T-1 & T-2 trên tất cả cạnh chuyển đổi, bao gồm nhánh từ chối và chạy đua deadline.
    max_len_observed = 0
    terminal_paths = 0
    worst_counts: Counter[str] = Counter()

    def _dfs(
        node: str,
        m: int,
        init_u: int,
        rep_d: int,
        k: int,
        t: int,
        r: int,
        caller: str,
        trace: list[str],
    ) -> None:
        nonlocal max_len_observed, terminal_paths, worst_counts
        trace.append(node)
        assert len(trace) <= node_bound, (
            f"{preset_name}: vượt cận trên {node_bound} với trace={trace}"
        )

        # Kiểm chứng bất biến đếm cục bộ trên từng nhóm node.
        counts = Counter(trace)
        assert counts[NODE_LOAD_CONTEXT] <= 1
        assert counts[NODE_PLAN_CHUNK] <= 1
        assert counts[NODE_TACTICAL_REPLAN] <= max_r
        assert counts[NODE_TRANSIENT_RETRY] <= max_t
        assert counts[NODE_EMIT_ADVISORY_PROPOSAL] <= 1
        assert counts[NODE_SAFE_FALLBACK] <= 1
        assert counts[NODE_FINALIZE_CANDIDATE] <= 1

        if node == NODE_FINALIZE_CANDIDATE:
            terminal_paths += 1
            if len(trace) > max_len_observed:
                max_len_observed = len(trace)
                worst_counts = counts
            trace.pop()
            return

        if node == NODE_LOAD_CONTEXT:
            _dfs(NODE_PLAN_CHUNK, m, init_u, rep_d, k, t, r, caller, trace)
            _dfs(NODE_EMIT_ADVISORY_PROPOSAL, m, init_u, rep_d, k, t, r, caller, trace)
            _dfs(NODE_SAFE_FALLBACK, m, init_u, rep_d, k, t, r, caller, trace)
        elif node == NODE_PLAN_CHUNK:
            # Clean exhaustion
            _dfs(NODE_FINALIZE_CANDIDATE, m, init_u, rep_d, k, t, r, caller, trace)
            # L2 escalation / T-1 denied
            _dfs(NODE_EMIT_ADVISORY_PROPOSAL, m, init_u, rep_d, k, t, r, caller, trace)
            _dfs(NODE_SAFE_FALLBACK, m, init_u, rep_d, k, t, r, caller, trace)
            # CONTINUE_NATURAL (0 R) nếu T-1 cho phép INITIAL_DRAFT
            if m < max_m and init_u < 1:
                _dfs(NODE_DRAFT_CHUNK, m, init_u, rep_d, k, t, r, NODE_DRAFT_CHUNK, trace)
            # L1_TACTICAL_REPLAN trong plan_chunk (1 R) nếu T-1 cho phép REPLAN_DRAFT
            if r < max_r and m < max_m and rep_d < r + 1:
                _dfs(NODE_DRAFT_CHUNK, m, init_u, rep_d, k, t, r + 1, NODE_DRAFT_CHUNK, trace)
        elif node in (NODE_DRAFT_CHUNK, NODE_BOUNDED_REWRITE):
            # Nhánh từ chối pre-invocation T-2 (0 M tiêu thụ): buộc đi thẳng đuôi DAG.
            _dfs(NODE_EMIT_ADVISORY_PROPOSAL, m, init_u, rep_d, k, t, r, caller, trace)
            _dfs(NODE_SAFE_FALLBACK, m, init_u, rep_d, k, t, r, caller, trace)

            # Các nhánh sau commit đúng 1 logical call (T-1 đã bảo đảm trước khi vào node này,
            # hoặc caller=draft_chunk/bounded_rewrite khi chưa chạm trần M).
            if m < max_m:
                if node == NODE_DRAFT_CHUNK:
                    next_init = min(1, init_u + 1) if (caller != NODE_TRANSIENT_RETRY and r == 0) else init_u
                    next_rep_d = rep_d + 1 if (caller != NODE_TRANSIENT_RETRY and r > rep_d) else rep_d
                    next_k = k
                    next_t = t + 1 if caller == NODE_TRANSIENT_RETRY else t
                else:
                    next_init = init_u
                    next_rep_d = rep_d
                    next_k = k + 1 if caller != NODE_TRANSIENT_RETRY else k
                    next_t = t + 1 if caller == NODE_TRANSIENT_RETRY else t
                next_m = m + 1
                if next_k <= max_k and next_t <= max_t:
                    # 1) Sinh nháp hợp lệ -> check_repetition
                    _dfs(
                        NODE_CHECK_REPETITION,
                        next_m,
                        next_init,
                        next_rep_d,
                        next_k,
                        next_t,
                        r,
                        node,
                        trace,
                    )
                    # 2) Lỗi transient -> transient_retry nếu T-1 pre-backoff đạt
                    if next_t < max_t and next_m < max_m:
                        _dfs(
                            NODE_TRANSIENT_RETRY,
                            next_m,
                            next_init,
                            next_rep_d,
                            next_k,
                            next_t,
                            r,
                            node,
                            trace,
                        )
                    # 3) Lỗi JSON/duration -> bounded_rewrite nếu K & T-1 đạt
                    if next_k < max_k and next_m < max_m:
                        _dfs(
                            NODE_BOUNDED_REWRITE,
                            next_m,
                            next_init,
                            next_rep_d,
                            next_k,
                            next_t,
                            r,
                            NODE_BOUNDED_REWRITE,
                            trace,
                        )
                    # 4) Lỗi non-retryable / cạn budget -> đuôi DAG
                    _dfs(
                        NODE_EMIT_ADVISORY_PROPOSAL,
                        next_m,
                        next_init,
                        next_rep_d,
                        next_k,
                        next_t,
                        r,
                        node,
                        trace,
                    )
                    _dfs(
                        NODE_SAFE_FALLBACK,
                        next_m,
                        next_init,
                        next_rep_d,
                        next_k,
                        next_t,
                        r,
                        node,
                        trace,
                    )
        elif node == NODE_TRANSIENT_RETRY:
            # T-2: bị từ chối pre/post-backoff hoặc stale -> thoát DAG không quay lại caller.
            _dfs(NODE_EMIT_ADVISORY_PROPOSAL, m, init_u, rep_d, k, t, r, caller, trace)
            _dfs(NODE_SAFE_FALLBACK, m, init_u, rep_d, k, t, r, caller, trace)
            # Admitted -> quay về caller gốc với cờ TRANSIENT_RETRY (nếu M còn slot).
            if m < max_m and t < max_t:
                _dfs(caller, m, init_u, rep_d, k, t, r, NODE_TRANSIENT_RETRY, trace)
        elif node == NODE_CHECK_REPETITION:
            _dfs(NODE_CHECK_GUARDRAILS, m, init_u, rep_d, k, t, r, caller, trace)
            if k < max_k and m < max_m:
                _dfs(NODE_BOUNDED_REWRITE, m, init_u, rep_d, k, t, r, NODE_BOUNDED_REWRITE, trace)
            if r < max_r and m < max_m:
                _dfs(NODE_TACTICAL_REPLAN, m, init_u, rep_d, k, t, r, caller, trace)
            _dfs(NODE_EMIT_ADVISORY_PROPOSAL, m, init_u, rep_d, k, t, r, caller, trace)
            _dfs(NODE_SAFE_FALLBACK, m, init_u, rep_d, k, t, r, caller, trace)
        elif node == NODE_CHECK_GUARDRAILS:
            _dfs(NODE_VERIFY_P05, m, init_u, rep_d, k, t, r, caller, trace)
            if k < max_k and m < max_m:
                _dfs(NODE_BOUNDED_REWRITE, m, init_u, rep_d, k, t, r, NODE_BOUNDED_REWRITE, trace)
            if r < max_r and m < max_m:
                _dfs(NODE_TACTICAL_REPLAN, m, init_u, rep_d, k, t, r, caller, trace)
            _dfs(NODE_EMIT_ADVISORY_PROPOSAL, m, init_u, rep_d, k, t, r, caller, trace)
            _dfs(NODE_SAFE_FALLBACK, m, init_u, rep_d, k, t, r, caller, trace)
        elif node == NODE_VERIFY_P05:
            _dfs(NODE_FINALIZE_CANDIDATE, m, init_u, rep_d, k, t, r, caller, trace)
            if k < max_k and m < max_m:
                _dfs(NODE_BOUNDED_REWRITE, m, init_u, rep_d, k, t, r, NODE_BOUNDED_REWRITE, trace)
            if r < max_r and m < max_m:
                _dfs(NODE_TACTICAL_REPLAN, m, init_u, rep_d, k, t, r, caller, trace)
            _dfs(NODE_EMIT_ADVISORY_PROPOSAL, m, init_u, rep_d, k, t, r, caller, trace)
            _dfs(NODE_SAFE_FALLBACK, m, init_u, rep_d, k, t, r, caller, trace)
        elif node == NODE_TACTICAL_REPLAN:
            # T-2: L2 escalation hoặc denied -> thoát DAG
            _dfs(NODE_EMIT_ADVISORY_PROPOSAL, m, init_u, rep_d, k, t, r, caller, trace)
            _dfs(NODE_SAFE_FALLBACK, m, init_u, rep_d, k, t, r, caller, trace)
            # Admitted -> tiêu thụ 1 R và T-1 kiểm tra M còn slot cho REPLAN_DRAFT -> draft_chunk
            if r < max_r and m < max_m:
                _dfs(NODE_DRAFT_CHUNK, m, init_u, rep_d, k, t, r + 1, NODE_DRAFT_CHUNK, trace)
        elif node == NODE_EMIT_ADVISORY_PROPOSAL:
            _dfs(NODE_SAFE_FALLBACK, m, init_u, rep_d, k, t, r, caller, trace)
            _dfs(NODE_FINALIZE_CANDIDATE, m, init_u, rep_d, k, t, r, caller, trace)
        elif node == NODE_SAFE_FALLBACK:
            _dfs(NODE_FINALIZE_CANDIDATE, m, init_u, rep_d, k, t, r, caller, trace)

        trace.pop()

    _dfs(NODE_LOAD_CONTEXT, 0, 0, 0, 0, 0, 0, NODE_LOAD_CONTEXT, [])
    assert terminal_paths > 0
    assert max_len_observed <= node_bound
    assert max_len_observed < rec_limit
    assert sum(worst_counts.values()) <= node_bound


def test_pre_entry_fenced_p5_retries_bounded_without_recursion_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`MAJOR-1`: Lỗi fenced `P5` lặp lại trước entry (`logical_calls_used == 0`) phải bị chặn bởi `T`, không `GraphRecursionError`."""
    from p06.agent.e04.provider_executor import E04ProviderCallExecutor
    from p06.providers.base import (
        ProviderAttemptFencedError,
        ProviderTelemetry,
        TokenUsageSource,
        TransportDispatchState,
    )

    bridge, adapter, _, _ = _make_store_bridge_adapter()
    plan = _make_plan(allow_replan=True)
    fake_clock = _FakeClock(initial=100.0)
    sess_coord = SessionBudgetCoordinator(
        SessionBudgetConfig(max_logical_calls=10, max_actual_http_requests=10)
    )
    provider = _RecordingHttpScriptedProvider([], uses_http=True)
    executor_calls = 0

    def _fenced_before_entry(
        self: E04ProviderCallExecutor,
        *,
        provider: Any,
        request: Any,
        output_schema: type[Any],
        call_role: CallRole,
        budget_manager: Any = None,
        attempt_id: Optional[str] = None,
        call_seq_id: Optional[int] = None,
        **_kwargs: Any,
    ) -> Any:
        nonlocal executor_calls
        executor_calls += 1
        tel = ProviderTelemetry(
            provider_name=provider.provider_name,
            model_id=provider.model_id,
            tier=provider.tier,
            latency_ms=0.5,
            is_simulated_metric=False,
            token_usage_source=TokenUsageSource.UNAVAILABLE,
            finish_reason="pre_entry_fenced",
            raw_response_valid=False,
            prompt_version=request.prompt_version,
            call_seq_id=call_seq_id if call_seq_id is not None else executor_calls,
            pacing_sleep_ms=0.0,
            provider_call_excluding_pacing_ms=0.5,
            is_injected_fault=True,
            is_actual_http_request=False,
            late_result_discarded=False,
            call_role=call_role,
        )
        raise ProviderAttemptFencedError(
            "Hàng rào đóng trước khi vào execute_call.",
            telemetry=tel,
            dispatch_state=TransportDispatchState.NOT_DISPATCHED_CONFIRMED,
            attempt_id=attempt_id or f"att-{executor_calls}",
        )

    monkeypatch.setattr(E04ProviderCallExecutor, "execute_call", _fenced_before_entry)

    deps = _make_deps(
        provider=provider,
        bridge=bridge,
        adapter=adapter,
        budget_cfg=TurnBudgetConfig.c1_research_default(),  # T=1
        session_coordinator=sess_coord,
        clock=fake_clock,
    )
    state = _make_initial_state(plan, max_rewrite_retries=1)
    res = run_e04_storytelling_turn(
        state,
        deps,
        turn_id="turn-pre-entry-fenced-bound",
        sequence_index=0,
    )

    assert res.final_state.turn_outcome == AgentTurnOutcome.SAFE_ABORT_NO_CANDIDATE
    assert res.final_state.node_trace.count(NODE_TRANSIENT_RETRY) == 1
    assert len(res.final_state.node_trace) <= compute_e04_node_bound(deps.turn_budget_config)
    assert executor_calls == 2
    assert res.final_state.turn_budget is not None
    assert res.final_state.turn_budget.logical_calls_used == 0
    assert res.final_state.turn_budget.transient_retries_used == 0
    assert sess_coord.snapshot().actual_http_confirmed == 0

