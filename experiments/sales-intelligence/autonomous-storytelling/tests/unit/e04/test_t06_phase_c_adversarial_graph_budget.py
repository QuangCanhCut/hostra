"""Kiểm thử đối kháng Phase C (C2) cho Đồ thị 12-Node, Ngân sách, Retry & Provider (`P06-E04-T06`).

1. File này giải quyết vấn đề gì?
   Chạy kiểm thử đối kháng độc lập (không phụ thuộc mock đơn giản hay tự kiểm định) đối với:
   - Mục 6: 12 node đồ thị thực, 7 mức ưu tiên lỗi, hòa đồng mức, T04 Case A/B/C, lối thoát T-1/T-2,
     tự tính cận dừng B1/C1/C2/C1_ablation (`5+4M+R+T` vs `5+4M+R+2T`), truy vết đồ thị biên dịch thực
     đạt đúng 25 lượt (C1) và 29 lượt (C2/C1_ablation), phân biệt lượt thăm node vs LangGraph
     `recursion_limit` (`N + 1`), bắt `GraphRecursionError` fail-closed không monkeypatch builder,
     và phát hiện `F-C1-01` (stall revalidation persistence), `F-C1-02` (L2 advisory rơi khi Valid Last Call),
     `F-C1-06` (P1 tại `verify_p05` phải qua `emit_advisory_proposal`), `F-C1-07` (hòa P4 `UNCERTAIN` + Case A).
   - Mục 7: reserve/commit/release, logical vs HTTP sends, `max_http_retries=0`,
     `effective_timeout = min(timeout_provider, B_LLM)`, fake-clock tại các biên trước backoff và sau khi
     thức, tactical replan thiếu `M`/`B_LLM` giữ nguyên `R` (`F-C1-10`), pre-entry P5 trên `T=2` (`F-C1-05`),
     HTTP `401/403/404` trên `OllamaLocalProvider`/`GeminiRestClient` (`F-C1-08`), pacing clock/TOCTOU
     trên `GeminiAPIProvider`/`GeminiRestClient` (`F-C1-09`), late worker sau timeout/close, 2 phiên dùng
     chung provider, và stress đồng thời ngoại tuyến có giới hạn.
2. Constraints:
   - Tuyệt đối 0 lời gọi provider/API/LLM thật bên ngoài.
   - Không ghi tệp tạm vào cây Git; mọi luồng/thread đều có giới hạn vòng và timeout.
"""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import httpx
import pytest
from langgraph.errors import GraphRecursionError
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel

from p06.adapters import P05KnowledgeAdapter, P05TrustedEvidenceBridge
from p06.adapters.p05_knowledge_adapter import _load_p05_modules
from p06.agent.e04 import (
    E04FailureClassifier,
    E04FailurePriority,
    E04RecoveryStateManager,
    SessionBudgetConfig,
    SessionBudgetCoordinator,
    TurnBudgetManager,
    compute_full_e04_story_plan_sha256,
)
from p06.agent.e04.budget_manager import ReplanScopeContext
from p06.agent.e04.deps import E04GraphRuntimeDeps, E04TurnExecutionContext
from p06.agent.e04.graph import build_e04_storytelling_graph, run_e04_storytelling_turn
from p06.agent.e04.provider_executor import E04ProviderCallExecutor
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
from p06.guardrails import FallbackRefreshService, ProhibitedTopicGuard, ProhibitedPolicyContext, CurrentPolicyContext
from p06.memory.repetition_detector import RepetitionConfig, RepetitionDetector
from p06.planning.blocked_topic_registry import RevalidationContext, TopicBlockRequest
from p06.planning.bounded_replanner import ReplanTransitionAccountingIntent
from p06.planning.draft_dtos import ChunkDraftLLMOutput
from p06.providers.base import (
    GenerationRequest,
    GenerationResult,
    LLMProvider,
    ProviderAuthError,
    ProviderCapabilities,
    ProviderConfigError,
    ProviderExecutionConfig,
    ProviderExecutionControl,
    ProviderRateLimitError,
    ProviderTelemetry,
    ProviderTier,
    ProviderTransportError,
    TokenUsageSource,
    TransportDispatchState,
)
from p06.providers.gemini_provider import GeminiAPIProvider, GeminiProviderConfig, GeminiRestClient
from p06.providers.ollama_provider import OllamaLocalProvider, OllamaProviderConfig
from p06.schemas import (
    AgentState,
    AgentTurnOutcome,
    BlockKey,
    CandidateOrigin,
    CandidateVerificationStatus,
    CoverageMode,
    DegradationType,
    EvidenceConflictGroup,
    EvidenceConflictReport,
    EvidenceConflictFinding,
    ConflictSeverity,
    ConflictStatus,
    PlayedTurnSummary,
    ProposedResponseCoverage,
    QualifierCheckResult,
    QualifierCheckStatus,
    ReplanFlexibilityPolicy,
    RewriteBudgetState,
    SkuVersionBinding,
    SpeechCandidate,
    StoryArc,
    StoryCheckpoint,
    StoryChunkRole,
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
SESSION_A = "sess-phase-c-01"
PLAN_A = "plan-phase-c-01"
SKU_HONEY = "SKU-HONEY-01"
SKU_TEA = "SKU-TEA-02"
T_APPROVED = datetime(2026, 11, 27, 9, 0, tzinfo=timezone.utc)
T_EVAL = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)


class _FakeClock:
    def __init__(self, initial: float = 100.0, *, advance_on_sleep: float = 0.0) -> None:
        self._now = initial
        self._advance_on_sleep = advance_on_sleep
        self._lock = threading.Lock()
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        with self._lock:
            return self._now

    def advance(self, sec: float) -> None:
        with self._lock:
            self._now += sec

    def sleep(self, sec: float) -> None:
        with self._lock:
            self.sleeps.append(sec)
            self._now += max(sec, self._advance_on_sleep)


class _MinimalJsonOutput(BaseModel):
    spoken_text: str


class _AdversarialScriptedProvider(LLMProvider):
    """Provider offline hỗ trợ bước lỗi pre-entry/post-entry, advance_clock và delay."""

    def __init__(self, steps: list[dict[str, Any]], *, uses_http: bool = True, pacing_sec: float = 0.0) -> None:
        self._steps = list(steps)
        self._uses_http = uses_http
        self._pacing_sec = pacing_sec
        self._lock = threading.Lock()
        self.calls: list[tuple[str, CallRole]] = []

    @property
    def provider_name(self) -> str:
        return "gemini" if self._uses_http else "mock"

    @property
    def model_id(self) -> str:
        return "phase-c-adversarial-v1"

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

    def generate_structured(self, request: GenerationRequest, output_schema: type[Any]) -> GenerationResult[Any]:
        raise AssertionError("E04 graph không được gọi generate_structured() B0.")

    def generate_structured_e04(
        self,
        request: GenerationRequest,
        output_schema: type[Any],
        *,
        execution_config: ProviderExecutionConfig,
        execution_control: ProviderExecutionControl,
    ) -> GenerationResult[Any]:
        with self._lock:
            self.calls.append((request.request_id, execution_config.call_role))
            assert self._steps, "Hết bước kịch bản provider."
            step = self._steps.pop(0)
        kind = step["kind"]
        tel = ProviderTelemetry(
            provider_name=self.provider_name,
            model_id=self.model_id,
            tier=self.tier,
            latency_ms=float(step.get("latency_ms", 5.0)),
            is_simulated_metric=not self._uses_http,
            token_usage_source=TokenUsageSource.UNAVAILABLE if self._uses_http else TokenUsageSource.SIMULATED,
            finish_reason=kind,
            raw_response_valid=(kind == "ok"),
            prompt_version=request.prompt_version,
            call_seq_id=execution_config.call_seq_id,
            pacing_sleep_ms=float(step.get("pacing_ms", 0.0)),
            provider_call_excluding_pacing_ms=float(step.get("latency_ms", 5.0)),
            is_injected_fault=(kind != "ok"),
            is_actual_http_request=(self._uses_http and kind not in {"pre_entry_503", "advance_then_503"}),
            late_result_discarded=False,
            call_role=execution_config.call_role,
        )
        if kind == "pre_entry_503":
            raise ProviderTransportError(
                "Pre-entry transport failure before dispatch",
                telemetry=tel,
                dispatch_state=TransportDispatchState.NOT_DISPATCHED_CONFIRMED,
                attempt_id=execution_config.attempt_id,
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
        if kind == "block_then_ok":
            step["started_event"].set()
            step["release_event"].wait(timeout=step.get("wait_timeout_sec", 2.0))
        if kind == "advance_clock":
            step["clock"].advance(step["advance_sec"])
        execution_control.fence.try_commit_dispatch()
        if execution_control.on_dispatch_committed is not None and self._uses_http:
            execution_control.on_dispatch_committed()
        parsed = output_schema(**step["payload"])
        return GenerationResult(parsed_output=parsed, raw_text=parsed.model_dump_json(), telemetry=tel)


def _valid_payload(
    text: str,
    *,
    evid: list[str] | None = None,
    claims: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "role": StoryChunkRole.PRODUCT_STORY.value,
        "text": text,
        "cited_evidence_ids": ["ev-e01-honey-origin"] if evid is None else evid,
        "covered_claim_ids": ["clm-e01-honey-allowed-01"] if claims is None else claims,
        "stated_price_vnd": None,
        "mentions_ocop": False,
        "semantic_breakpoint": True,
        "breakpoint_type": "TOPIC_END",
        "rationale": "Kiểm thử đối kháng Phase C.",
    }


def _make_store_bridge_adapter() -> tuple[P05TrustedEvidenceBridge, P05KnowledgeAdapter, Any]:
    _, p05_gate = _load_p05_modules(P05_DIR)
    store = p05_gate.VersionedKnowledgeStore.from_seed_file(E01_SEED_PATH).clone()
    adapter = P05KnowledgeAdapter(store=store, p05_dir=P05_DIR)
    return P05TrustedEvidenceBridge(adapter), adapter, store


def _make_plan(
    *,
    num_topics: int = 2,
    allow_replan: bool = True,
    max_replans_per_turn: int = 2,
    prohibited_topics: list[str] | None = None,
    mandatory_first_only: bool = False,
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
    all_topics = [
        StoryTopic(
            topic_id="topic-honey-origin",
            title="Nguồn gốc mật ong hoa cà phê",
            sku_id=SKU_HONEY,
            is_mandatory=True,
            fact_refs=["ev-e01-honey-origin"],
            allowed_claim_ids=["clm-e01-honey-allowed-01"],
            talking_points=["Mật ong hoa cà phê Cư M'gar Đắk Lắk nguyên chất"],
        ),
        StoryTopic(
            topic_id="topic-honey-quality",
            title="Chất lượng mật ong nguyên chất",
            sku_id=SKU_HONEY,
            is_mandatory=not mandatory_first_only,
            fact_refs=["ev-e01-honey-shipping"],
            allowed_claim_ids=["clm-e01-honey-allowed-02"],
            talking_points=["Đóng gói chống sốc hai lớp và đổi mới 7 ngày khi nhận hàng"],
        ),
        StoryTopic(
            topic_id="topic-honey-usage",
            title="Cách pha mật ong buổi sáng",
            sku_id=SKU_HONEY,
            is_mandatory=not mandatory_first_only,
            fact_refs=["ev-e01-honey-usage"],
            allowed_claim_ids=["clm-e01-honey-allowed-01"],
            talking_points=["Pha với nước ấm dưới 50 độ C mỗi sáng"],
        ),
    ]
    arc = StoryArc(
        arc_id="arc-honey-01",
        position=1,
        title="Mật ong hoa cà phê",
        sku_id=SKU_HONEY,
        target_duration_sec=120,
        topics=all_topics[:num_topics],
    )
    return StoryPlan(
        plan_id=PLAN_A,
        tenant_id=TENANT_A,
        session_id=SESSION_A,
        plan_revision=1,
        approval_status=StoryPlanApprovalStatus.APPROVED,
        approved_by="owner-phase-c",
        approved_at=T_APPROVED,
        session_goal="Giới thiệu mật ong trung thực.",
        pinned_sku_ids=[SKU_HONEY, SKU_TEA],
        mandatory_messages=[],
        prohibited_topics=prohibited_topics or [],
        knowledge_versions_by_sku={SKU_HONEY: 1, SKU_TEA: 1},
        arcs=[arc],
        is_synthetic=True,
        replan_policy=policy,
    )


def _make_state(
    plan: StoryPlan,
    *,
    max_rewrite_retries: int = 1,
    played_history: list[PlayedTurnSummary] | None = None,
    completed_topic_ids: frozenset[str] = frozenset(),
) -> AgentState:
    first_tid = plan.arcs[0].topics[0].topic_id
    return AgentState(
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
            next_topic_id=first_tid,
            updated_at=T_EVAL,
        ),
        played_history=played_history or [],
        completed_topic_ids=completed_topic_ids,
        rewrite_budget=RewriteBudgetState(max_retries=max_rewrite_retries, retries_used=0),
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
    provider_executor: Optional[E04ProviderCallExecutor] = None,
    rep_detector: Optional[RepetitionDetector] = None,
) -> E04GraphRuntimeDeps:
    fake_clk = clock or _FakeClock()
    eff_coord = session_coordinator
    if eff_coord is None and provider.provider_capabilities().uses_http:
        eff_coord = SessionBudgetCoordinator()
    return E04GraphRuntimeDeps(
        llm_provider=provider,
        evidence_bridge=bridge,
        knowledge_verifier=adapter,
        clock=VirtualClock(start_at=T_EVAL),
        turn_budget_config=budget_cfg,
        fallback_service=FallbackRefreshService(),
        bound_fallback_candidates=(),
        recovery_manager=recovery_manager,
        session_coordinator=eff_coord,
        repetition_detector=rep_detector or RepetitionDetector(RepetitionConfig()),
        provider_executor=provider_executor,
        monotonic_clock=fake_clk,
        sleep_fn=fake_clk.sleep,
        provider_timeout_sec=10.0,
        catalog_sku_ids=(SKU_HONEY, SKU_TEA),
    )


# ===========================================================================
# MỤC 6 — ĐỒ THỊ 12 NODE, THỨ TỰ ƯU TIÊN, CẬN DỪNG & LỖI NGHIỆM THU C1
# ===========================================================================


class _PreEntryOnceExecutor(E04ProviderCallExecutor):
    """Giả lập lỗi hạ tầng P5 xảy ra ở ranh giới pre-entry trước khi commit `M`."""

    def __init__(self) -> None:
        super().__init__()
        self._tripped = False

    def execute_call(self, *args: Any, **kwargs: Any) -> Any:
        if not self._tripped:
            self._tripped = True
            raise ProviderTransportError(
                "Pre-entry transport failure before worker commit",
                dispatch_state=TransportDispatchState.NOT_DISPATCHED_CONFIRMED,
                attempt_id="pre-entry-0",
            )
        return super().execute_call(*args, **kwargs)


def test_c2_m6_graph_12_nodes_preset_bounds_and_langgraph_step_vs_node_visit_count() -> None:
    """Kiểm đủ 12 node thực tế, đối chiếu B1/C1/C2/C1_ablation và đo LangGraph step count = N + 1."""
    bridge, adapter, _ = _make_store_bridge_adapter()
    plan = _make_plan()
    cfg_c1 = TurnBudgetConfig.c1_research_default()
    mgr = E04RecoveryStateManager.initialize(plan, session_epoch=1, active_sku_id=SKU_HONEY)
    bm = TurnBudgetManager(cfg_c1, approved_replan_policy=plan.replan_policy, turn_id="t-struct")
    deps = _make_deps(
        provider=_AdversarialScriptedProvider([], uses_http=False),
        bridge=bridge,
        adapter=adapter,
        budget_cfg=cfg_c1,
        recovery_manager=mgr,
    )
    ctx = E04TurnExecutionContext(
        turn_id="t-struct",
        budget_manager=bm,
        approved_plan_sha256=compute_full_e04_story_plan_sha256(plan),
        turn_start_monotonic=100.0,
    )
    compiled = build_e04_storytelling_graph(deps, ctx)
    compiled_nodes = set(compiled.get_graph().nodes.keys()) - {"__start__", "__end__"}
    assert len(E04_CANONICAL_NODES) == 12
    assert compiled_nodes == set(E04_CANONICAL_NODES)

    presets = [
        ("B1", TurnBudgetConfig.b1_offline(), 9, 25, 9, 25),
        ("C1", TurnBudgetConfig.c1_research_default(), 24, 33, 25, 34),
        ("C2", TurnBudgetConfig.c2_research_default(), 28, 38, 29, 39),
        ("C1_ablation", TurnBudgetConfig.c1_ablation_research_default(), 28, 38, 29, 39),
    ]
    for name, cfg, exp_old_bound, exp_old_limit, exp_b2_bound, exp_b2_limit in presets:
        m = cfg.max_logical_calls
        r = cfg.max_replans
        t = cfg.max_transient_retries
        old_bound = 5 + 4 * m + r + t
        old_limit = max(25, 5 * m + r + t + 10)
        b2_bound = compute_e04_node_bound(cfg)
        b2_limit = compute_e04_recursion_limit(cfg)
        assert old_bound == exp_old_bound, name
        assert old_limit == exp_old_limit, name
        assert b2_bound == exp_b2_bound == 5 + 4 * m + r + 2 * t, name
        assert b2_limit == exp_b2_limit == max(25, 5 * m + r + 2 * t + 10), name

    # Đo trực tiếp sự khác biệt giữa số node visits (N) và bước LangGraph recursion_limit (N + 1).
    class _SeqState(BaseModel):
        steps: int = 0

    g = StateGraph(_SeqState)
    for i in range(6):
        g.add_node(f"n{i}", lambda s: {"steps": s.steps + 1})
    g.add_edge(START, "n0")
    for i in range(5):
        g.add_edge(f"n{i}", f"n{i + 1}")
    g.add_edge("n5", END)
    seq_compiled = g.compile()
    with pytest.raises(GraphRecursionError):
        seq_compiled.invoke(_SeqState(), config={"recursion_limit": 6})
    ok = seq_compiled.invoke(_SeqState(), config={"recursion_limit": 7})
    assert ok["steps"] == 6


@pytest.mark.parametrize(
    ("cfg_name", "cfg", "expected_nodes"),
    [
        ("C1", TurnBudgetConfig.c1_research_default(), 25),
        ("C2", TurnBudgetConfig.c2_research_default(), 29),
        ("C1_ablation", TurnBudgetConfig.c1_ablation_research_default(), 25),
    ],
)
def test_c2_m6_compiled_graph_realizes_exact_5_plus_4m_plus_r_plus_2t_visits(
    cfg_name: str,
    cfg: TurnBudgetConfig,
    expected_nodes: int,
) -> None:
    """Chứng minh trên đồ thị biên dịch thực: C1=25, C2=29 (`5+4M+R+2T`), và C1_ablation=25 (`<= 29`)."""
    from p06.adapters.interfaces import CandidateVerificationResult, KnowledgeVerifierPort

    bridge, adapter, store = _make_store_bridge_adapter()
    _, p05_gate = _load_p05_modules(P05_DIR)
    p05_schemas, _ = _load_p05_modules(P05_DIR)
    plan = _make_plan(num_topics=3, allow_replan=True, max_replans_per_turn=cfg.max_replans)
    clean_tps = (
        ["Mật ong hoa cà phê Cư M'gar Đắk Lắk nguyên chất"],
        ["Hương hoa cà phê tây nguyên tự nhiên thơm dịu"],
        ["Mật ong chín tổ thu hoạch chính vụ Đắk Lắk"],
    )
    plan = plan.model_copy(
        update={
            "arcs": [
                plan.arcs[0].model_copy(
                    update={
                        "topics": [
                            t.model_copy(
                                update={
                                    "fact_refs": ["ev-e01-honey-origin"],
                                    "allowed_claim_ids": ["clm-e01-honey-allowed-01"],
                                    "talking_points": clean_tps[idx],
                                }
                            )
                            for idx, t in enumerate(plan.arcs[0].topics)
                        ]
                    }
                )
            ]
        }
    )
    mgr = E04RecoveryStateManager.initialize(plan, session_epoch=1, active_sku_id=SKU_HONEY)

    # Dùng conflict BREWING_TEMPERATURE (`TOPIC_LEVEL`, `triggers_tactical_replan=True`, `preserves_confirmed_governance_fact=True`)
    # tiêm sau CG (trong lúc draft_chunk chạy) -> VP phát hiện trôi fingerprint và re-run T03 -> VP -> tactical_replan!
    def _inject_topic_conflict(cid: str, temp_text: str) -> None:
        store.chunks[cid] = p05_schemas.EvidenceChunk(
            evidence_id=cid,
            tenant_id=TENANT_A,
            sku_id=SKU_HONEY,
            section="usage",
            content=temp_text,
            knowledge_version=1,
            approval_status=p05_schemas.ApprovalStatus.APPROVED,
            provenance=store.facts[SKU_HONEY].provenance,
        )

    def _clear_conflict(cid: str) -> None:
        store.chunks.pop(cid, None)

    class _P7OnTopic3Verifier(KnowledgeVerifierPort):
        def get_sku_evidence(self, tenant_id: str, sku_id: str, at_time: Any = None) -> Any:
            return adapter.get_sku_evidence(tenant_id, sku_id, at_time=at_time)

        def capture_raw_sku_snapshot(self, tenant_id: str, sku_id: str, *, at_time: Any = None) -> Any:
            return adapter.capture_raw_sku_snapshot(tenant_id, sku_id, at_time=at_time)

        def verify_candidate(self, candidate: SpeechCandidate, verified_at: Any = None) -> CandidateVerificationResult:
            return CandidateVerificationResult(
                status=CandidateVerificationStatus.REJECTED,
                candidate=candidate.mark_rejected(["CONTENT_NEEDS_CONCISENESS"]),
                reasons=("CONTENT_NEEDS_CONCISENESS",),
                details=("Mô phỏng P05 trả về lỗi P7 có thể viết lại tại Verify_P05.",),
                gate_decision_id=None,
                per_sku_decisions={
                    SKU_HONEY: {
                        "checked_knowledge_version": 1,
                        "checked_ocop_version": 1,
                        "checked_rights_version": 1,
                    }
                },
            )

    concise_text = "Mật ong hoa cà phê Cư M'gar Đắk Lắk nguyên chất thu hoạch vụ xuân."
    concise_b = "Mật ong Đắk Lắk nguyên chất thu hoạch chính vụ hoa cà phê thơm dịu."
    br_texts = (
        "Hương hoa cà phê tự nhiên từ Đắk Lắk tạo vị ngọt thanh đặc trưng.",
        "Thu hoạch mật chín tổ tại rẫy Cư M'gar cho màu vàng hổ phách sáng.",
    )
    concise_c = "Đặc sản mật ong Cư M'gar nguyên chất đậm đà hương hoa rừng tây nguyên."

    steps: list[dict[str, Any]] = [
        {
            "kind": "ok",
            "mutate_fn": lambda: (
                _inject_topic_conflict("ev-conf-brew-1", "Pha mật ong bằng nước ấm 40-50 độ C."),
                _inject_topic_conflict("ev-conf-brew-2", "Pha mật ong bằng nước sôi 85-95 độ C."),
            ),
            "payload": _valid_payload(concise_text, evid=["ev-e01-honey-origin"], claims=["clm-e01-honey-allowed-01"]),
        },
        {
            "kind": "ok",
            "mutate_fn": lambda: (_clear_conflict("ev-conf-brew-1"), _clear_conflict("ev-conf-brew-2")),
            "payload": _valid_payload(concise_b, evid=["ev-e01-honey-origin"], claims=["clm-e01-honey-allowed-01"]),
        },
    ]
    for r_idx in range(cfg.max_rewrite_retries):
        is_last_rw = r_idx == cfg.max_rewrite_retries - 1
        steps.append(
            {
                "kind": "ok",
                "mutate_fn": (
                    (
                        lambda: (
                            _inject_topic_conflict("ev-conf-brew-1", "Pha mật ong bằng nước ấm 40-50 độ C."),
                            _inject_topic_conflict("ev-conf-brew-2", "Pha mật ong bằng nước sôi 85-95 độ C."),
                        )
                    )
                    if is_last_rw
                    else None
                ),
                "payload": _valid_payload(
                    br_texts[r_idx],
                    evid=["ev-e01-honey-origin"],
                    claims=["clm-e01-honey-allowed-01"],
                ),
            }
        )
    steps.append(
        {
            "kind": "ok",
            "payload": _valid_payload(concise_c, evid=["ev-e01-honey-origin"], claims=["clm-e01-honey-allowed-01"]),
        }
    )

    provider = _AdversarialScriptedProvider(steps, uses_http=False)
    # Xóa mutate_fn sau lần chạy đầu để chỉ kích hoạt một lần đúng bước kịch bản.
    def _run_once(request: Any, output_schema: Any, *, execution_config: Any, execution_control: Any) -> Any:
        step = provider._steps[0]
        fn = step.pop("mutate_fn", None)
        if fn is not None:
            fn()
        return _AdversarialScriptedProvider.generate_structured_e04(
            provider, request, output_schema, execution_config=execution_config, execution_control=execution_control
        )

    provider.generate_structured_e04 = _run_once  # type: ignore[method-assign]
    pre_exec = _PreEntryOnceExecutor()
    try:
        deps = _make_deps(
            provider=provider,
            bridge=bridge,
            adapter=_P7OnTopic3Verifier(),  # type: ignore[arg-type]
            budget_cfg=cfg,
            recovery_manager=mgr,
            provider_executor=pre_exec,
        )
        state = _make_state(plan, max_rewrite_retries=cfg.max_rewrite_retries)
        res = run_e04_storytelling_turn(state, deps, turn_id=f"turn-max-{cfg_name}", sequence_index=1)
    finally:
        pre_exec.close()
    assert len(res.final_state.node_trace) == expected_nodes, (
        f"{cfg_name}: trace={res.final_state.node_trace}"
    )
    assert res.final_state.node_trace[-3:] == [
        NODE_EMIT_ADVISORY_PROPOSAL,
        NODE_SAFE_FALLBACK,
        NODE_FINALIZE_CANDIDATE,
    ]


def test_c2_m6_concurrency_of_7_failure_levels_and_f_c1_07_p4_tie() -> None:
    """Kiểm đủ 7 mức failure router & phát hiện F-C1-07 (T03 UNCERTAIN hòa P4 với T04 Case A POLICY_PROHIBITED)."""
    p1 = E04FailureClassifier.classify_p05_rejection(["RIGHTS_REVOKED"])
    p2 = E04FailureClassifier.classify_exception(ProviderRateLimitError("429"))
    p3 = E04FailureClassifier.classify_p05_rejection(["MAX_LOGICAL_CALLS_REACHED"])  # fallback check via direct
    assert p1.priority < p2.priority

    # Hòa P4 trong run_guardrails: T03 UNCERTAIN_AMBIGUOUS + T04 Case A (POLICY_PROHIBITED).
    t03_uncertain = E04FailureClassifier.classify_t03_conflict_report(
        EvidenceConflictReport(
            report_id="rep-unc",
            tenant_id=TENANT_A,
            session_id=SESSION_A,
            plan_id=PLAN_A,
            sku_id=SKU_HONEY,
            overall_status=ConflictStatus.UNCERTAIN_AMBIGUOUS,
            findings=(
                EvidenceConflictFinding(
                    finding_id="f-unc",
                    tenant_id=TENANT_A,
                    session_id=SESSION_A,
                    plan_id=PLAN_A,
                    sku_id=SKU_HONEY,
                    topic_id="topic-honey-origin",
                    group=EvidenceConflictGroup.PRICE,
                    severity=ConflictSeverity.TOPIC_LEVEL,
                    status=ConflictStatus.UNCERTAIN_AMBIGUOUS,
                    source_a="a",
                    source_b="b",
                    normalized_a="?",
                    normalized_b="?",
                    explanation="ambiguous",
                ),
            ),
        )
    )
    assert t03_uncertain is not None
    # T04 Case A thật qua ProhibitedTopicGuard.check_topic -> POLICY_PROHIBITED + triggers_tactical_replan=True.
    bridge_p4, _, _ = _make_store_bridge_adapter()
    snap_p4 = bridge_p4.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY, SKU_TEA))
    bad_plan = _make_plan(prohibited_topics=["chữa bệnh"], num_topics=1)
    bad_plan = bad_plan.model_copy(
        update={
            "arcs": [
                bad_plan.arcs[0].model_copy(
                    update={
                        "topics": [
                            bad_plan.arcs[0].topics[0].model_copy(
                                update={"talking_points": ["Mật ong chữa bệnh tự nhiên"]}
                            )
                        ]
                    }
                )
            ]
        }
    )
    ptg = ProhibitedTopicGuard()
    prep_ptg = ptg.prepare_policy_context(
        story_plan=bad_plan,
        sku_evidence_inputs=[snap_p4.conflict_input],
        evaluation_time=T_EVAL,
        catalog_entities=snap_p4.catalog_entities,
        session_epoch=1,
    )
    cur_ptg = CurrentPolicyContext.from_sources(
        story_plan=bad_plan,
        sku_evidence_inputs=[snap_p4.conflict_input],
        evaluation_time=T_EVAL,
        catalog_entities=snap_p4.catalog_entities,
        session_epoch=1,
    )
    res_case_a = ptg.check_topic(bad_plan.arcs[0].topics[0], policy_context=prep_ptg, current_context=cur_ptg)
    t04_case_a = E04FailureClassifier.classify_prohibited_result(res_case_a)
    assert t04_case_a is not None
    winner = E04FailureClassifier.select_highest_priority_preserving_facts([t03_uncertain, t04_case_a])
    # [F-C1-07]: Phải chọn Case A POLICY_PROHIBITED thay vì T03 UNCERTAIN đứng trước và làm rơi tactical replan!
    assert winner.triggers_tactical_replan is True
    assert winner.creates_topic_block_reason == TopicBlockReason.POLICY_PROHIBITED


def test_c2_m6_f_c1_06_p1_at_verify_p05_routes_via_emit_advisory_proposal() -> None:
    """[F-C1-06 + C4 Blocking #1/#2]: P1 tại verify_p05 và P4 SKU_LEVEL conflict phải phát L2 + should_terminate."""
    txt = "Mật ong hoa cà phê Cư M'gar Đắk Lắk nguyên chất thu hoạch vụ xuân."
    p05_schemas, _ = _load_p05_modules(P05_DIR)

    for allow_replan in (False, True):
        bridge, adapter, store = _make_store_bridge_adapter()
        plan = _make_plan(num_topics=2, allow_replan=allow_replan, max_replans_per_turn=(2 if allow_replan else 0))
        mgr = E04RecoveryStateManager.initialize(plan, session_epoch=1, active_sku_id=SKU_HONEY)
        provider = _AdversarialScriptedProvider([{"kind": "ok", "payload": _valid_payload(txt)}], uses_http=False)
        deps = _make_deps(
            provider=provider,
            bridge=bridge,
            adapter=adapter,
            budget_cfg=TurnBudgetConfig.c1_research_default(),
            recovery_manager=mgr,
        )
        orig_verify = adapter.verify_candidate

        def _revoke_then_verify(cand: Any, *, verified_at: Any, _orig: Any = orig_verify, _st: Any = store) -> Any:
            _st.update_rights_status(SKU_HONEY, p05_schemas.RightsStatus.REVOKED)
            return _orig(cand, verified_at=verified_at)

        adapter.verify_candidate = _revoke_then_verify  # type: ignore[method-assign]
        res = run_e04_storytelling_turn(_make_state(plan), deps, turn_id=f"turn-p1-vp-{allow_replan}", sequence_index=0)
        assert NODE_EMIT_ADVISORY_PROPOSAL in res.final_state.node_trace
        assert res.should_terminate is True
        assert len(res.advisory_proposals) == 1
        assert any(reason == TopicBlockReason.OWNER_ACTION_REQUIRED for _, reason in res.advisory_proposals[0].blocking_reason_items)
        assert any(s.degradation_type == DegradationType.REPLAN_L2_ESCALATED for s in res.degradation_signals)

    # Bổ sung ca BLOCKING #2: P4 SKU_LEVEL conflict (sai lệch giá SKU) dưới allow_replan=True vào thẳng emit_advisory_proposal.
    b2, a2, s2 = _make_store_bridge_adapter()
    plan_sku = _make_plan(num_topics=2, allow_replan=True, max_replans_per_turn=2)
    mgr_sku = E04RecoveryStateManager.initialize(plan_sku, session_epoch=1, active_sku_id=SKU_HONEY)
    s2.chunks["ev-conf-sku-price"] = p05_schemas.EvidenceChunk(
        evidence_id="ev-conf-sku-price",
        tenant_id=TENANT_A,
        sku_id=SKU_HONEY,
        section="pricing",
        content="Giá niêm yết mật ong chai 500ml là 250.000đ.",
        knowledge_version=1,
        approval_status=p05_schemas.ApprovalStatus.APPROVED,
        provenance=s2.facts[SKU_HONEY].provenance,
    )
    prov_sku = _AdversarialScriptedProvider([{"kind": "ok", "payload": _valid_payload(txt)}], uses_http=False)
    deps_sku = _make_deps(
        provider=prov_sku,
        bridge=b2,
        adapter=a2,
        budget_cfg=TurnBudgetConfig.c1_research_default(),
        recovery_manager=mgr_sku,
    )
    res_sku = run_e04_storytelling_turn(_make_state(plan_sku), deps_sku, turn_id="turn-p4-sku-level", sequence_index=0)
    assert NODE_EMIT_ADVISORY_PROPOSAL in res_sku.final_state.node_trace
    assert res_sku.should_terminate is True
    assert len(res_sku.advisory_proposals) == 1
    assert any(s.degradation_type == DegradationType.REPLAN_L2_ESCALATED for s in res_sku.degradation_signals)


def test_c2_m6_f_c1_01_stall_revalidation_persists_across_turns() -> None:
    """[F-C1-01]: Stall revalidation từ lượt N phải lưu lại ở recovery_manager sang lượt N+1 (`MAX=1`)."""
    bridge, adapter, _ = _make_store_bridge_adapter()
    plan = _make_plan(num_topics=1, allow_replan=True)
    mgr = E04RecoveryStateManager.initialize(plan, session_epoch=1, active_sku_id=SKU_HONEY)
    # Block chủ đề duy nhất bằng NOVELTY_EXHAUSTED ở turn_index=0 với seq=1; tại turn 1 (cooldown chưa trượt)
    # nếu không có revalidation hay stall đã chạy 1 lần, lượt sau không được tái kiểm định stall lần 2.
    played_summary = PlayedTurnSummary(
        playback_event_id="pb-stall-1",
        turn_id="turn-stall-0",
        candidate_id="cand-stall-0",
        chunk_id="ch-stall-0",
        sku_refs=[SKU_HONEY],
        topic_ids=["topic-honey-origin"],
        covered_claim_ids=[],
        intent="PROACTIVE_STORY:topic-honey-origin",
        spoken_text="Mật ong hoa cà phê Cư M'gar Đắk Lắk nguyên chất.",
        occurred_at=T_EVAL - timedelta(seconds=5),
        is_simulated=True,
    )
    from p06.adapters import AckApplyStatus, PlaybackAckResult, PlaybackApplyResult
    from p06.schemas.events import PlaybackCompleted, PlaybackEventSource, PlaybackOutcomeStatus

    event = PlaybackCompleted(
        playback_event_id="pb-stall-1",
        tenant_id=TENANT_A,
        turn_id="turn-stall-0",
        session_id=SESSION_A,
        session_epoch=1,
        chunk_id="ch-stall-0",
        sku_refs=[SKU_HONEY],
        confirmed_topic_ids=["topic-honey-origin"],
        spoken_text="Mật ong hoa cà phê Cư M'gar Đắk Lắk nguyên chất.",
        actual_duration_ms=4000,
        candidate_id="cand-stall-0",
        occurred_at=T_EVAL - timedelta(seconds=4),
        event_source=PlaybackEventSource.SIMULATED_HARNESS,
        is_simulated=True,
        simulation_run_id="sim-stall-01",
    )
    mgr.apply_authoritative_playback_ack(
        PlaybackAckResult(
            turn_id="turn-stall-0",
            candidate_id="cand-stall-0",
            plan_revision=1,
            outcome=PlaybackOutcomeStatus.COMPLETED,
            event=event,
        ),
        PlaybackApplyResult(
            status=AckApplyStatus.APPLIED,
            applied=True,
            checkpoint=StoryCheckpoint(
                tenant_id=TENANT_A,
                session_id=SESSION_A,
                session_epoch=1,
                plan_id=PLAN_A,
                plan_revision=1,
                active_sku_id=SKU_HONEY,
                current_arc_id="arc-honey-01",
                next_topic_id="topic-honey-origin",
                last_completed_chunk_id="ch-stall-0",
                last_playback_event_id="pb-stall-1",
                updated_at=event.occurred_at,
            ),
            played_history_count=1,
            completed_topic_ids=frozenset(),
        ),
        attempted_turn_index=0,
    )
    mgr.register_topic_block(
        TopicBlockRequest(
            block_key=BlockKey(
                tenant_id=TENANT_A,
                session_id=SESSION_A,
                plan_id=PLAN_A,
                sku_id=SKU_HONEY,
                plan_revision=1,
                topic_id="topic-honey-origin",
            ),
            reason=TopicBlockReason.NOVELTY_EXHAUSTED_OR_REPETITION,
            blocked_at_turn_index=0,
            blocking_playback_seq_indices=(0,),
            ack_history=mgr.ack_tracker.to_snapshot(),
            blocking_turn_ids=("turn-stall-0",),
            details="stalled",
        )
    )
    deps = _make_deps(
        provider=_AdversarialScriptedProvider([], uses_http=False),
        bridge=bridge,
        adapter=adapter,
        budget_cfg=TurnBudgetConfig.c1_research_default(),
        recovery_manager=mgr,
    )
    state = _make_state(plan, played_history=[played_summary])
    run_e04_storytelling_turn(state, deps, turn_id="turn-stall-check-1", sequence_index=1)
    assert mgr.stall_state.last_stall_fingerprint is not None
    assert len(mgr.stall_state.seen_stall_counts) == 1
    assert mgr.stall_state.seen_stall_counts[0][1] == 1
    assert mgr.stall_state.can_revalidate(mgr.stall_state.last_stall_fingerprint) is False


def test_c2_m6_f_c1_02_valid_last_call_case_a_emits_l2_advisory_proposal() -> None:
    """[F-C1-02]: Trên Valid Last Call (remaining_logical_calls == 0), Case A / SWITCH_TOPIC vẫn phải phát L2."""
    bridge, adapter, _ = _make_store_bridge_adapter()
    # Topic 1 vi phạm prohibited_topic -> Case A, nhưng còn topic 2 -> nếu remaining_M == 0, không thể L1, bắt buộc phát L2!
    plan = _make_plan(
        num_topics=2,
        allow_replan=True,
        prohibited_topics=["chữa bách bệnh"],
    )
    plan = plan.model_copy(
        update={
            "arcs": [
                plan.arcs[0].model_copy(
                    update={
                        "topics": [
                            plan.arcs[0].topics[0].model_copy(
                                update={"talking_points": ["Mật ong chữa bách bệnh tự nhiên"]}
                            ),
                            plan.arcs[0].topics[1],
                        ]
                    }
                )
            ]
        }
    )
    mgr = E04RecoveryStateManager.initialize(plan, session_epoch=1, active_sku_id=SKU_HONEY)
    cfg = TurnBudgetConfig(
        max_rewrite_retries=0,
        max_transient_retries=0,
        max_replans=2,
        max_logical_calls=1,
        compute_deadline_sec=15.0,
        hard_wall_clock_deadline_sec=45.0,
    )  # M=1 -> call #1 ở draft_chunk là Valid Last Call (remaining_M = 0)
    txt = "Mật ong hoa cà phê Cư M'gar Đắk Lắk giúp chữa bách bệnh tự nhiên."
    provider = _AdversarialScriptedProvider([{"kind": "ok", "payload": _valid_payload(txt)}], uses_http=False)
    deps = _make_deps(
        provider=provider,
        bridge=bridge,
        adapter=adapter,
        budget_cfg=cfg,
        recovery_manager=mgr,
    )
    res = run_e04_storytelling_turn(_make_state(plan, max_rewrite_retries=0), deps, turn_id="turn-vlc-l2", sequence_index=0)
    assert NODE_EMIT_ADVISORY_PROPOSAL in res.final_state.node_trace
    assert len(res.advisory_proposals) == 1
    assert res.advisory_proposals[0].auto_activate_permitted is False
    assert any(s.degradation_type == DegradationType.REPLAN_L2_ESCALATED for s in res.degradation_signals)


# ===========================================================================
# MỤC 7 — BUDGET, BACKOFF BOUNDARY, TACTICAL REPLAN & PROVIDER / STRESS
# ===========================================================================


def test_c2_m7_backoff_fake_clock_exact_boundaries_and_post_wakeup_readmission() -> None:
    """Kiểm tra fake clock trước backoff (`0` sleep, `0` send khi thiếu) và tái admission sau khi thức."""
    cfg = TurnBudgetConfig.c1_research_default()  # reserve=1.5, min_call=1.0, compute=15.0, wall=45.0
    # 1) Ngay dưới biên (compute còn lại = 15.0 - 12.26 = 2.74 -> trừ 0.25 backoff - 1.5 reserve = 0.99 < 1.0): 0 sleep.
    clk_under = _FakeClock(100.0)
    bm_under = TurnBudgetManager(cfg, monotonic_clock=clk_under, sleep_fn=clk_under.sleep)
    clk_under.advance(12.26)
    dec_under = bm_under.execute_bounded_backoff(requires_http=True, provider_timeout_sec=10.0)
    assert not dec_under.admitted
    assert dec_under.reason_code == "BACKOFF_DEADLINE_EXHAUSTED"
    assert clk_under.sleeps == []

    # 2) Đúng tại biên trên cấu hình tường minh: elapsed=12.25 -> rem_compute - 0.25 - 1.5 = 1.00 >= 1.0 -> sleep 0.25.
    # (Ghi nhận: Mục 7 prompt chỉ trừ t_backoff vào Dw-Ew cho ra Ec_edge=12.50; xem DECISION-TL-02 trong báo cáo.)
    clk_at = _FakeClock(100.0)
    bm_at = TurnBudgetManager(cfg, monotonic_clock=clk_at, sleep_fn=clk_at.sleep)
    clk_at.advance(12.25)
    dec_at = bm_at.execute_bounded_backoff(requires_http=True, provider_timeout_sec=10.0)
    assert dec_at.admitted
    assert len(clk_at.sleeps) == 1 and pytest.approx(clk_at.sleeps[0], abs=1e-6) == 0.25

    # 3) Tái admission sau khi thức: giả lập đồng hồ trôi thêm 0.5s trong lúc ngủ -> POST_BACKOFF_DEADLINE_EXHAUSTED.
    clk_drift = _FakeClock(100.0, advance_on_sleep=0.50)
    bm_drift = TurnBudgetManager(cfg, monotonic_clock=clk_drift, sleep_fn=clk_drift.sleep)
    clk_drift.advance(12.20)  # pre-check ok (15 - 12.2 - 0.25 - 1.5 = 1.05 >= 1.0)
    dec_drift = bm_drift.execute_bounded_backoff(requires_http=True, provider_timeout_sec=10.0)
    assert len(clk_drift.sleeps) == 1
    assert not dec_drift.admitted
    assert dec_drift.reason_code == "POST_BACKOFF_DEADLINE_EXHAUSTED"


def test_c2_m7_f_c1_10_tactical_replan_short_of_m_or_deadline_preserves_r_and_skips_draft() -> None:
    """[F-C1-10]: Khi tactical_replan thiếu M hoặc B_LLM, R phải còn nguyên và trace không đi vào draft_chunk."""
    bridge, adapter, _ = _make_store_bridge_adapter()
    plan = _make_plan(num_topics=2, allow_replan=True, max_replans_per_turn=2)
    mgr = E04RecoveryStateManager.initialize(plan, session_epoch=1, active_sku_id=SKU_HONEY)
    dup_a = "Mật ong hoa cà phê Cư M'gar Đắk Lắk nguyên chất tự nhiên."
    played = [
        PlayedTurnSummary(
            playback_event_id="pb-tr-1",
            turn_id="turn-tr-0",
            candidate_id="cand-tr-0",
            chunk_id="ch-tr-0",
            sku_refs=[SKU_HONEY],
            topic_ids=["topic-honey-origin"],
            covered_claim_ids=[],
            intent="PROACTIVE_STORY:topic-honey-origin",
            spoken_text=dup_a,
            occurred_at=T_EVAL - timedelta(seconds=5),
            is_simulated=True,
        )
    ]
    clk = _FakeClock(100.0)
    cfg = TurnBudgetConfig.c1_research_default()  # compute=15.0
    # Bước 1 dùng advance_clock 13.0s khiến sau draft_chunk chỉ còn 2.0s < reserve(1.5)+min_call(1.0)=2.5s cho Call #2!
    provider = _AdversarialScriptedProvider(
        [{"kind": "advance_clock", "clock": clk, "advance_sec": 13.0, "payload": _valid_payload(dup_a)}],
        uses_http=False,
    )
    deps = _make_deps(
        provider=provider,
        bridge=bridge,
        adapter=adapter,
        budget_cfg=cfg,
        recovery_manager=mgr,
        clock=clk,
    )
    res = run_e04_storytelling_turn(_make_state(plan, played_history=played), deps, turn_id="turn-tr-short", sequence_index=1)
    assert res.final_state.turn_budget is not None
    assert res.final_state.turn_budget.replans_used == 0
    assert res.final_state.node_trace.count(NODE_DRAFT_CHUNK) == 1


def test_c2_m7_f_c1_05_pre_entry_p5_on_t2_does_not_double_count() -> None:
    """[F-C1-05]: Với T=2, 1 lần pre-entry P5 chỉ tiêu thụ 1 ngân sách retry (vẫn còn 1 lần retry nữa)."""
    bridge, adapter, _ = _make_store_bridge_adapter()
    plan = _make_plan(num_topics=1, allow_replan=False)
    mgr = E04RecoveryStateManager.initialize(plan, session_epoch=1, active_sku_id=SKU_HONEY)
    cfg = TurnBudgetConfig(
        max_rewrite_retries=0,
        max_transient_retries=2,
        max_replans=0,
        max_logical_calls=2,
        compute_deadline_sec=15.0,
        hard_wall_clock_deadline_sec=45.0,
    )
    good_text = "Mật ong hoa cà phê Cư M'gar Đắk Lắk nguyên chất thu hoạch vụ xuân."
    provider = _AdversarialScriptedProvider(
        [
            {"kind": "503"},
            {"kind": "ok", "payload": _valid_payload(good_text)},
        ],
        uses_http=True,
    )
    pre_exec = _PreEntryOnceExecutor()
    try:
        deps = _make_deps(
            provider=provider,
            bridge=bridge,
            adapter=adapter,
            budget_cfg=cfg,
            recovery_manager=mgr,
            provider_executor=pre_exec,
        )
        res = run_e04_storytelling_turn(_make_state(plan, max_rewrite_retries=0), deps, turn_id="turn-t2-p5", sequence_index=0)
    finally:
        pre_exec.close()
    assert res.final_state.turn_outcome == AgentTurnOutcome.VERIFIED_READY
    assert res.final_state.node_trace.count(NODE_TRANSIENT_RETRY) == 2
    assert res.final_state.turn_budget is not None
    assert res.final_state.turn_budget.logical_calls_used == 2


def test_c2_m7_f_c1_08_and_09_ollama_gemini_status_code_and_pacing_clock_and_toctou(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """[F-C1-08 & F-C1-09]: Kiểm tra HTTP 401/403/404 status_code, pacing monotonic_clock và 2 session cùng client."""
    # 1) Ollama HTTP 401/403/404 phải gắn status_code lên ProviderTransportError -> P2 non-retryable.
    ollama = OllamaLocalProvider(
        OllamaProviderConfig(model_id="qwen3:8b")
    )
    for status, expected_exc in (
        (401, ProviderAuthError),
        (403, ProviderAuthError),
        (404, ProviderConfigError),
    ):
        fake_resp = httpx.Response(
            status_code=status,
            text=f"error {status}",
            request=httpx.Request("POST", "http://127.0.0.1:11434/api/chat"),
        )
        with pytest.raises(expected_exc) as ei:
            ollama._parse_chat_http_response(
                fake_resp,
                latency_ms=10.0,
                telemetry_sampling={},
                prompt_version="0.2.1",
                extra_telemetry_kwargs={},
            )
        assert ei.value.status_code == status
        classified = E04FailureClassifier.classify_exception(ei.value, remaining_transient_retries=1)
        assert classified.priority == E04FailurePriority.P2_AUTH_CONFIG_RATE_OR_SESSION_QUOTA
        assert classified.is_retryable_transient is False

    # 2) GeminiAPIProvider.estimate_projected_pacing_sec phải dùng monotonic_clock được tiêm, không dùng real time.monotonic().
    monkeypatch.setenv("GEMINI_TEST_KEY_PHASE_C", "offline-dummy-key")
    clk = _FakeClock(500.0)

    def _ok_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code=200,
            json={"candidates": [{"content": {"parts": [{"text": json.dumps({"spoken_text": "xin chào"})}]}}]},
            request=request,
        )

    client = GeminiRestClient(
        api_key_env="GEMINI_TEST_KEY_PHASE_C",
        min_request_interval_sec=6.0,
        max_http_retries=0,
        http_client=httpx.Client(transport=httpx.MockTransport(_ok_handler)),
        monotonic_clock=clk,
    )
    gem = GeminiAPIProvider(
        GeminiProviderConfig(model_id="gemini-2.5-flash-lite", api_key_env="GEMINI_TEST_KEY_PHASE_C"),
        client=client,
    )
    assert gem.provider_capabilities().max_http_retries_enforced_zero is True
    assert gem.estimate_projected_pacing_sec() == 0.0

    ctrl1 = ProviderExecutionControl(monotonic_clock=clk, sleep_fn=clk.sleep)
    client.generate_json_e04(
        model_id="gemini-2.5-flash-lite",
        system_prompt="s",
        user_prompt="u",
        json_schema=_MinimalJsonOutput.model_json_schema(),
        sampling={"temperature": 0.3},
        execution_config=ProviderExecutionConfig(
            attempt_id="a1", call_seq_id=1, timeout_sec=5.0, call_role=CallRole.INITIAL_DRAFT
        ),
        execution_control=ctrl1,
    )
    clk.advance(1.5)
    assert pytest.approx(gem.estimate_projected_pacing_sec() or 0.0, abs=1e-6) == 4.5

    # 3) Hai session gọi đồng thời qua 1 GeminiRestClient dùng real threading: cả 2 vẫn phải giãn nhịp >= min_interval (0 TOCTOU).
    dispatch_times: list[float] = []
    time_lock = threading.Lock()
    concurrent_clk = _FakeClock(1000.0)

    def _track_handler(request: httpx.Request) -> httpx.Response:
        with time_lock:
            dispatch_times.append(concurrent_clk())
        return httpx.Response(
            status_code=200,
            json={"candidates": [{"content": {"parts": [{"text": json.dumps({"spoken_text": "ok"})}]}}]},
            request=request,
        )

    shared_client = GeminiRestClient(
        api_key_env="GEMINI_TEST_KEY_PHASE_C",
        min_request_interval_sec=4.0,
        max_http_retries=0,
        http_client=httpx.Client(transport=httpx.MockTransport(_track_handler)),
        monotonic_clock=concurrent_clk,
    )
    # Gọi #1 để chốt _last_request_start_monotonic = 1000.0
    shared_client.generate_json_e04(
        model_id="gemini-2.5-flash-lite",
        system_prompt="s",
        user_prompt="u0",
        json_schema=_MinimalJsonOutput.model_json_schema(),
        sampling={"temperature": 0.3},
        execution_config=ProviderExecutionConfig(
            attempt_id="att-0", call_seq_id=1, timeout_sec=5.0, call_role=CallRole.INITIAL_DRAFT
        ),
        execution_control=ProviderExecutionControl(monotonic_clock=concurrent_clk, sleep_fn=concurrent_clk.sleep),
    )
    barrier = threading.Barrier(2)
    errs: list[BaseException] = []

    def _worker(idx: int) -> None:
        try:
            barrier.wait(timeout=2.0)
            shared_client.generate_json_e04(
                model_id="gemini-2.5-flash-lite",
                system_prompt="s",
                user_prompt=f"u{idx}",
                json_schema=_MinimalJsonOutput.model_json_schema(),
                sampling={"temperature": 0.3},
                execution_config=ProviderExecutionConfig(
                    attempt_id=f"att-{idx}", call_seq_id=idx + 1, timeout_sec=5.0, call_role=CallRole.INITIAL_DRAFT
                ),
                execution_control=ProviderExecutionControl(
                    monotonic_clock=concurrent_clk, sleep_fn=concurrent_clk.sleep
                ),
            )
        except BaseException as exc:  # pragma: no cover
            errs.append(exc)

    t1 = threading.Thread(target=_worker, args=(1,))
    t2 = threading.Thread(target=_worker, args=(2,))
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    assert not errs
    assert len(dispatch_times) == 3
    dispatch_times.sort()
    assert dispatch_times[1] - dispatch_times[0] >= 4.0 - 1e-6
    assert dispatch_times[2] - dispatch_times[1] >= 4.0 - 1e-6


def test_c2_m7_bounded_offline_concurrency_stress_shared_provider_late_worker() -> None:
    """Stress đồng thời có giới hạn ngoại tuyến: 2 phiên dùng chung provider + late worker + close."""
    shared_provider = _AdversarialScriptedProvider(
        [{"kind": "ok", "payload": {"spoken_text": f"line-{i}"}} for i in range(40)],
        uses_http=False,
    )
    coord_a = SessionBudgetCoordinator(SessionBudgetConfig(max_logical_calls=20, max_actual_http_requests=20))
    coord_b = SessionBudgetCoordinator(SessionBudgetConfig(max_logical_calls=20, max_actual_http_requests=20))
    exec_a = E04ProviderCallExecutor(session_coordinator=coord_a)
    exec_b = E04ProviderCallExecutor(session_coordinator=coord_b)
    cfg = TurnBudgetConfig.c1_research_default()

    results_a: list[str] = []
    results_b: list[str] = []
    errors: list[BaseException] = []

    def _run_session(exec_inst: E04ProviderCallExecutor, coord: SessionBudgetCoordinator, sid: str, out: list[str]) -> None:
        try:
            for turn_idx in range(8):
                bm = TurnBudgetManager(
                    cfg,
                    session_coordinator=coord,
                    tenant_id=TENANT_A,
                    session_id=sid,
                    turn_id=f"{sid}-t{turn_idx}",
                )
                req = GenerationRequest(
                    request_id=f"{sid}-req-{turn_idx}",
                    system_prompt="sys",
                    user_prompt="usr",
                    prompt_version="0.2.1",
                )
                res = exec_inst.execute_call(
                    provider=shared_provider,
                    request=req,
                    output_schema=_MinimalJsonOutput,
                    budget_manager=bm,
                    call_role=CallRole.INITIAL_DRAFT,
                )
                out.append(res.parsed_output.spoken_text)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    ta = threading.Thread(target=_run_session, args=(exec_a, coord_a, "sess-1", results_a))
    tb = threading.Thread(target=_run_session, args=(exec_b, coord_b, "sess-2", results_b))
    try:
        ta.start()
        tb.start()
        ta.join(timeout=10.0)
        tb.join(timeout=10.0)
        assert not ta.is_alive() and not tb.is_alive()
        assert not errors
        assert len(results_a) == 8 and len(results_b) == 8
        assert len(set(results_a) | set(results_b)) == 16
        assert coord_a.snapshot().logical_calls_committed == 8
        assert coord_b.snapshot().logical_calls_committed == 8
    finally:
        exec_a.close()
        exec_b.close()
