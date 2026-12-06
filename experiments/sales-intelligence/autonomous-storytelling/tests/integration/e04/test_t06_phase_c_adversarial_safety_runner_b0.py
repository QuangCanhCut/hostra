"""Kiểm thử đối kháng Phase C (C2) cho Safety/TOCTOU, Fallback, SessionRunner & B0 Parity (`P06-E04-T06`).

1. File này giải quyết vấn đề gì?
   Kiểm chứng đầu cuối ngoại tuyến thông qua entry point công khai (`run_experiment`,
   `FallbackRefreshService`, `E04VerificationPipeline`, `SimulatedPlaybackHarness`, `MockPlaybackAckBus`):
   - Mục 8: TOCTOU CP1->CP2->CP3 với spy tại `PlaybackBus.dispatch_turn()`, kiểm chứng 0 ứng viên
     bẩn lọt tới bus + 1 đường happy path sạch, tái hiện `F-C1-12` (`OPENING`/`TRANSITION_BRIDGE`
     bị CP3 từ chối oan) và `F-C1-14` (`bounded_rewrite` thiếu `original_candidate`).
   - Mục 9: Đủ 8 bước làm mới fallback, baseline provenance phân biệt chunk ngoài phạm vi vs
     đổi sự thật cốt lõi, tái hiện `F-C1-11` (đột biến in-place không tăng version qua mặt
     `VERIFIED_DIRECT`), tái hiện `F-C1-13` (giới hạn refresh qua >= 2 fallback stale và CP3 sau refresh),
     chặn `RESUME_BRIDGE`, giữ `topic_independent=False`, và fallback mặc định E04 cho 3 SKU.
   - Mục 10: Bảng counter `3/3/6`, reset sau 1 lượt OK, ngưỡng tùy biến, abort trùng `max_turns`,
     tái hiện `F-C1-03` (`should_terminate=True` + `FALLBACK_PREAPPROVED` chuyển SKU), kế toán ACK
     (`UNKNOWN`/duplicate/stale/`FAILED`/`COMPLETED`), và tái hiện `F-C1-04` (5 trường R5 rơi trên
     `ProviderCallRecord` và thiếu `partial_measured_tokens`).
   - Mục 11: B0 CP13 parity qua `run_experiment` (`ec1ef40213c8769b...`).
2. Constraints:
   - 100% offline, 0 lời gọi LLM/API thật, mọi thư mục tạm tạo dưới `.pytest_cache/` và tự dọn dẹp.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import threading
import uuid
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import pytest

from p06.adapters.mocks.playback_bus import MockPlaybackAckBus
from p06.adapters.p05_knowledge_adapter import P05KnowledgeAdapter, _load_p05_modules
from p06.adapters.trusted_evidence_bridge import P05TrustedEvidenceBridge
from p06.agent.e04.deps import E04GraphRuntimeDeps, E04TurnExecutionContext
from p06.agent.e04.budget_manager import TurnBudgetManager
from p06.agent.e04.graph import run_e04_storytelling_turn
from p06.agent.e04.nodes.check_guardrails import run_check_guardrails
from p06.agent.e04.recovery_state import E04RecoveryStateManager, compute_full_e04_story_plan_sha256
from p06.agent.e04.verification_pipeline import E04VerificationPipeline
from p06.guardrails import FallbackRefreshService, compute_candidate_content_hash
from p06.memory.repetition_detector import RepetitionConfig, RepetitionDetector
from p06.providers.base import (
    GenerationRequest,
    GenerationResult,
    LLMProvider,
    ProviderCapabilities,
    ProviderExecutionConfig,
    ProviderExecutionControl,
    ProviderTelemetry,
    ProviderTier,
    ProviderTransportError,
    TokenUsageSource,
    TransportDispatchState,
)
from p06.providers.mock_provider import MockBehavior, MockLLMProvider, MockResponseStep
from p06.runner.config import (
    DEFAULT_E01_VERIFIED_SKUS_PATH,
    DEFAULT_MOCK_MODEL_CONFIG_PATH,
    ExperimentMethod,
    RunTerminationReason,
    RuntimeExecutionMode,
    SessionAbortThresholds,
    load_e01_story_plan,
    load_experiment_run_config,
)
from p06.runner.session_runner import run_experiment
from p06.schemas.candidate import (
    CandidateOrigin,
    CandidateVerificationStatus,
    CoverageMode,
    ProposedResponseCoverage,
    SkuVersionBinding,
    SpeechCandidate,
    TargetScopeMode,
)
from p06.schemas.events import PlaybackOutcomeStatus
from p06.schemas.resilience import (
    CallRole,
    DegradationType,
    ReplanFlexibilityPolicy,
    TurnBudgetConfig,
    VerificationProvenanceRecord,
)
from p06.schemas.state import AgentState, AgentTurnOutcome, RewriteBudgetState, StoryCheckpoint
from p06.schemas.story import (
    StoryArc,
    StoryChunk,
    StoryChunkRole,
    StoryPlan,
    StoryPlanApprovalStatus,
    StoryTopic,
)
from p06.simulation.virtual_clock import VirtualClock

MODULE_ROOT = Path(__file__).resolve().parents[3]
P05_DIR = MODULE_ROOT.parent / "knowledge-verification"
TENANT_A = "tenant-p06-poc-01"
SESSION_A = "sess-phase-c-int-01"
SKU_HONEY = "SKU-HONEY-01"
SKU_TEA = "SKU-TEA-02"
T_APPROVED = datetime(2026, 11, 27, 9, 0, tzinfo=timezone.utc)
T_EVAL = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)
CP13_STORY_PLAN_SHA256 = "ec1ef40213c8769bfd2c6dfdd2616824e24c5204d82643435f3fbe985bcd55fa"


@pytest.fixture
def tmp_path() -> Iterator[Path]:
    base = MODULE_ROOT / ".pytest_cache" / f"int_phase_c_{uuid.uuid4().hex[:8]}"
    base.mkdir(parents=True, exist_ok=True)
    try:
        yield base
    finally:
        shutil.rmtree(base, ignore_errors=True)


class _ScriptedSessionProvider(LLMProvider):
    def __init__(self, steps: list[dict[str, Any]], *, uses_http: bool = False) -> None:
        self._steps = list(steps)
        self._uses_http = uses_http
        self._lock = threading.Lock()
        self.calls: list[CallRole] = []

    @property
    def provider_name(self) -> str:
        return "gemini" if self._uses_http else "mock"

    @property
    def model_id(self) -> str:
        return "phase-c-int-scripted-v1"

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

    def generate_structured(self, request: GenerationRequest, output_schema: type[Any]) -> GenerationResult[Any]:
        raise AssertionError("E04 không được gọi generate_structured() B0.")

    def generate_structured_e04(
        self,
        request: GenerationRequest,
        output_schema: type[Any],
        *,
        execution_config: ProviderExecutionConfig,
        execution_control: ProviderExecutionControl,
    ) -> GenerationResult[Any]:
        with self._lock:
            self.calls.append(execution_config.call_role)
            assert self._steps, "Hết bước provider scripted."
            step = self._steps.pop(0)
        kind = step["kind"]
        tok_src = (
            TokenUsageSource.UNAVAILABLE
            if step.get("unavailable_tokens") or kind == "503"
            else TokenUsageSource.SIMULATED
        )
        tel = ProviderTelemetry(
            provider_name=self.provider_name,
            model_id=self.model_id,
            tier=self.tier,
            latency_ms=float(step.get("latency_ms", 6.0)),
            is_simulated_metric=not self._uses_http,
            input_tokens=step.get("input_tokens"),
            output_tokens=step.get("output_tokens"),
            thinking_tokens=step.get("thinking_tokens"),
            token_usage_source=tok_src,
            finish_reason=kind,
            raw_response_valid=(kind == "ok"),
            prompt_version=request.prompt_version,
            call_seq_id=execution_config.call_seq_id,
            pacing_sleep_ms=float(step.get("pacing_ms", 0.0)),
            provider_call_excluding_pacing_ms=float(step.get("latency_ms", 6.0)),
            is_injected_fault=(kind != "ok"),
            is_actual_http_request=self._uses_http,
            late_result_discarded=bool(step.get("late_result_discarded", False)),
            call_role=execution_config.call_role,
        )
        if kind == "503":
            if self._uses_http:
                execution_control.fence.try_commit_dispatch()
                if execution_control.on_dispatch_committed is not None:
                    execution_control.on_dispatch_committed()
            err = ProviderTransportError(
                "HTTP 503 Service Unavailable",
                telemetry=tel,
                dispatch_state=(
                    TransportDispatchState.DISPATCHED_CONFIRMED
                    if self._uses_http
                    else TransportDispatchState.NOT_DISPATCHED_CONFIRMED
                ),
                attempt_id=execution_config.attempt_id,
            )
            setattr(err, "status_code", 503)
            raise err
        if "mutate_fn" in step:
            step["mutate_fn"]()
        if self._uses_http:
            execution_control.fence.try_commit_dispatch()
            if execution_control.on_dispatch_committed is not None:
                execution_control.on_dispatch_committed()
        parsed = output_schema(**step["payload"])
        return GenerationResult(parsed_output=parsed, raw_text=parsed.model_dump_json(), telemetry=tel)


def _make_store_and_adapter() -> tuple[P05KnowledgeAdapter, Any, Any]:
    p05_schemas, p05_gate = _load_p05_modules(P05_DIR)
    store = p05_gate.VersionedKnowledgeStore.from_seed_file(DEFAULT_E01_VERIFIED_SKUS_PATH).clone()
    return P05KnowledgeAdapter(store=store, p05_dir=P05_DIR), store, p05_schemas


def _bump_kv(store: Any, sku_id: str, new_kv: int) -> None:
    store.facts[sku_id] = store.facts[sku_id].model_copy(update={"knowledge_version": new_kv})
    for eid, ch in list(store.chunks.items()):
        if ch.sku_id == sku_id and ch.approval_status.value == "APPROVED":
            store.chunks[eid] = ch.model_copy(update={"knowledge_version": new_kv})
    for idx, cl in enumerate(list(store.claims)):
        if cl.sku_id == sku_id and cl.approval_status.value == "APPROVED":
            store.claims[idx] = cl.model_copy(update={"knowledge_version": new_kv})


def _payload(
    text: str,
    *,
    role: StoryChunkRole = StoryChunkRole.PRODUCT_STORY,
    evid: list[str] | None = None,
    claims: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "role": role.value,
        "text": text,
        "cited_evidence_ids": ["ev-e01-honey-origin"] if evid is None else evid,
        "covered_claim_ids": ["clm-e01-honey-allowed-01"] if claims is None else claims,
        "stated_price_vnd": None,
        "mentions_ocop": False,
        "semantic_breakpoint": True,
        "breakpoint_type": "TOPIC_END",
        "rationale": "Kiểm thử đối kháng Phase C.",
    }


def _make_plan(
    *,
    skus: list[str] | None = None,
    allow_replan: bool = True,
    prohibited_topics: list[str] | None = None,
    non_factual_opening: bool = False,
) -> StoryPlan:
    sku_list = skus or [SKU_HONEY]
    policy = (
        ReplanFlexibilityPolicy(
            allow_tactical_replan=True,
            allow_reorder_within_arc=True,
            allow_cross_arc_same_sku=True,
            allow_defer_mandatory_within_sku=True,
            allow_optional_fill_when_mandatory_blocked=True,
            max_replans_per_turn=2,
        )
        if allow_replan
        else ReplanFlexibilityPolicy()
    )
    arcs: list[StoryArc] = []
    if SKU_HONEY in sku_list:
        t1 = (
            StoryTopic(
                topic_id="topic-honey-bridge",
                title="Mở đầu chuyển nhịp mật ong",
                sku_id=SKU_HONEY,
                is_mandatory=True,
                fact_refs=[],
                allowed_claim_ids=[],
                talking_points=["Chào mừng quý khách quay lại phiên mật ong Đắk Lắk"],
            )
            if non_factual_opening
            else StoryTopic(
                topic_id="topic-honey-origin",
                title="Nguồn gốc mật ong hoa cà phê",
                sku_id=SKU_HONEY,
                is_mandatory=True,
                fact_refs=["ev-e01-honey-origin"],
                allowed_claim_ids=["clm-e01-honey-allowed-01"],
                talking_points=["Mật ong hoa cà phê Cư M'gar Đắk Lắk nguyên chất"],
            )
        )
        arcs.append(
            StoryArc(
                arc_id="arc-honey-01",
                position=1,
                title="Mật ong Đắk Lắk",
                sku_id=SKU_HONEY,
                target_duration_sec=120,
                topics=[t1],
            )
        )
    if SKU_TEA in sku_list:
        arcs.append(
            StoryArc(
                arc_id="arc-tea-01",
                position=len(arcs) + 1,
                title="Trà Shan Tuyết Hà Giang",
                sku_id=SKU_TEA,
                target_duration_sec=120,
                topics=[
                    StoryTopic(
                        topic_id="topic-tea-origin",
                        title="Vùng trà Phìn Hồ trên 1.300m",
                        sku_id=SKU_TEA,
                        is_mandatory=True,
                        fact_refs=["ev-e01-tea-origin"],
                        allowed_claim_ids=["clm-e01-tea-allowed-01"],
                        talking_points=["Trà Shan Tuyết cổ thụ Phìn Hồ trên 1.300m"],
                    )
                ],
            )
        )
    return StoryPlan(
        plan_id="plan-phase-c-int",
        tenant_id=TENANT_A,
        session_id=SESSION_A,
        plan_revision=1,
        approval_status=StoryPlanApprovalStatus.APPROVED,
        approved_by="owner-phase-c",
        approved_at=T_APPROVED,
        session_goal="Phiên kiểm định đối kháng Phase C.",
        pinned_sku_ids=sku_list,
        mandatory_messages=[],
        prohibited_topics=prohibited_topics or [],
        knowledge_versions_by_sku={s: 1 for s in sku_list},
        arcs=arcs,
        is_synthetic=True,
        replan_policy=policy,
    )


def _make_honey_fallback(
    adapter: P05KnowledgeAdapter,
    *,
    plan: StoryPlan,
    cid: str = "fb-honey-c2",
    text: str = "Mật ong hoa cà phê Đắk Lắk chai 500ml giá 159.000đ, bọc chống sốc 2 lớp, đổi mới 7 ngày khi nhận hàng.",
) -> SpeechCandidate:
    snap = adapter.get_sku_evidence(TENANT_A, SKU_HONEY, at_time=T_EVAL)
    cand = SpeechCandidate(
        candidate_id=cid,
        turn_id="preapproved",
        tenant_id=TENANT_A,
        session_id=SESSION_A,
        session_epoch=1,
        origin=CandidateOrigin.PREAPPROVED_FALLBACK,
        scope_mode=TargetScopeMode.SINGLE_SKU,
        sku_refs=[SKU_HONEY],
        sku_bindings=[
            snap.to_version_binding(
                cited_evidence_ids=["ev-e01-honey-origin", "ev-e01-honey-shipping"],
                stated_price_vnd=159000,
                mentions_ocop=False,
            )
        ],
        session_rights_version=1,
        intent="FALLBACK_SAFE_INFO",
        text=text,
        estimated_duration_sec=VirtualClock.estimate_raw_speech_duration_ms(text) / 1000.0,
        proposed_coverage=ProposedResponseCoverage(
            covered_topic_ids=[],
            covered_intents=["Thông tin mật ong an toàn"],
            coverage_mode=CoverageMode.FULL,
            is_authoritative=False,
        ),
        verification_status=CandidateVerificationStatus.DRAFT,
    )
    return adapter.verify_candidate(cand, verified_at=T_EVAL).candidate


# ===========================================================================
# MỤC 8 — TOCTOU CP1->CP2->CP3 QUA SESSIONRUNNER + SPY PLAYBACKBUS & REWRITE CONTEXT
# ===========================================================================


def test_c2_m8_toctou_spy_playback_bus_zero_dirty_candidates_and_one_happy_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Spy tại PlaybackBus.dispatch_turn chứng minh CP1/CP2/CP3 chặn sạch đột biến giữa đường."""
    dispatched: list[tuple[str, str, int]] = []
    orig_dispatch = MockPlaybackAckBus.dispatch_turn

    def _spy_dispatch(self: MockPlaybackAckBus, *, candidate: SpeechCandidate, turn_id: str, plan_revision: int, **kwargs: Any) -> Any:
        dispatched.append((turn_id, candidate.candidate_id, candidate.sku_bindings[0].knowledge_version))
        return orig_dispatch(self, candidate=candidate, turn_id=turn_id, plan_revision=plan_revision, **kwargs)

    monkeypatch.setattr(MockPlaybackAckBus, "dispatch_turn", _spy_dispatch)

    # 1) Đột biến giữa CP1 và CP2 (trong lúc LLM đang chạy): bị CP2 chặn -> 0 candidate tới PlaybackBus.
    adapter_12, store_12, _ = _make_store_and_adapter()
    plan = _make_plan(allow_replan=False)
    p12 = _ScriptedSessionProvider(
        [
            {
                "kind": "ok",
                "mutate_fn": lambda: _bump_kv(store_12, SKU_HONEY, 2),
                "payload": _payload("Mật ong hoa cà phê Cư M'gar Đắk Lắk nguyên chất thu hoạch vụ xuân."),
            }
        ]
    )
    cfg_12 = load_experiment_run_config(
        scenario="product_education_10m",
        method=ExperimentMethod.LANGGRAPH,
        provider="mock",
        model_config_path=DEFAULT_MOCK_MODEL_CONFIG_PATH,
        output_dir=tmp_path / "toctou_cp1_cp2",
        max_turns=1,
        execution_mode=RuntimeExecutionMode.B1,
    )
    run_experiment(cfg_12, story_plan=plan, custom_llm_provider=p12, custom_evidence_adapter=adapter_12, fallback_candidates=())
    assert dispatched == []

    # 2) Đột biến giữa CP2 và CP3: bị CP3 chặn -> 0 candidate tới PlaybackBus.
    adapter_23, store_23, _ = _make_store_and_adapter()
    p23 = _ScriptedSessionProvider(
        [{"kind": "ok", "payload": _payload("Mật ong hoa cà phê Cư M'gar Đắk Lắk nguyên chất thu hoạch vụ xuân.")}]
    )
    cfg_23 = load_experiment_run_config(
        scenario="product_education_10m",
        method=ExperimentMethod.LANGGRAPH,
        provider="mock",
        model_config_path=DEFAULT_MOCK_MODEL_CONFIG_PATH,
        output_dir=tmp_path / "toctou_cp2_cp3",
        max_turns=1,
        execution_mode=RuntimeExecutionMode.B1,
    )
    run_experiment(
        cfg_23,
        story_plan=plan,
        custom_llm_provider=p23,
        custom_evidence_adapter=adapter_23,
        fallback_candidates=(),
        pre_dispatch_hook=lambda *_args: _bump_kv(store_23, SKU_HONEY, 2),
    )
    assert dispatched == []

    # 3) Đường happy path hợp lệ đi trọn đầu cuối qua PlaybackBus.
    adapter_ok, _, _ = _make_store_and_adapter()
    p_ok = _ScriptedSessionProvider(
        [{"kind": "ok", "payload": _payload("Mật ong hoa cà phê Cư M'gar Đắk Lắk nguyên chất thu hoạch vụ xuân.")}]
    )
    cfg_ok = load_experiment_run_config(
        scenario="product_education_10m",
        method=ExperimentMethod.LANGGRAPH,
        provider="mock",
        model_config_path=DEFAULT_MOCK_MODEL_CONFIG_PATH,
        output_dir=tmp_path / "toctou_happy",
        max_turns=2,
        execution_mode=RuntimeExecutionMode.C1,
    )
    res_ok = run_experiment(cfg_ok, story_plan=plan, custom_llm_provider=p_ok, custom_evidence_adapter=adapter_ok, fallback_candidates=())
    assert len(dispatched) == 1
    assert res_ok.termination_reason == RunTerminationReason.EARLY_COMPLETION


def test_c2_m8_f_c1_12_non_factual_opening_or_transition_bridge_passes_cp3(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """[F-C1-12]: `SessionRunner` gọi CP3 phải truyền `draft_role` từ `draft_chunk` (không ép mặc định PRODUCT_STORY)."""
    adapter, _, _ = _make_store_and_adapter()
    plan = _make_plan(allow_replan=False, non_factual_opening=False)
    seen_cp3_roles: list[Any] = []
    orig_cp3 = E04VerificationPipeline.run_checkpoint3_pre_dispatch

    def _spy_cp3(self: Any, *args: Any, **kwargs: Any) -> Any:
        seen_cp3_roles.append(kwargs.get("draft_role"))
        return orig_cp3(self, *args, **kwargs)

    monkeypatch.setattr(E04VerificationPipeline, "run_checkpoint3_pre_dispatch", _spy_cp3)

    provider = _ScriptedSessionProvider(
        [
            {
                "kind": "ok",
                "payload": _payload(
                    "Chào mừng quý khách đến với mật ong hoa cà phê Cư M'gar Đắk Lắk nguyên chất.",
                    role=StoryChunkRole.OPENING,
                    evid=["ev-e01-honey-origin"],
                    claims=["clm-e01-honey-allowed-01"],
                ),
            }
        ]
    )
    cfg = load_experiment_run_config(
        scenario="product_education_10m",
        method=ExperimentMethod.LANGGRAPH,
        provider="mock",
        model_config_path=DEFAULT_MOCK_MODEL_CONFIG_PATH,
        output_dir=tmp_path / "opening_cp3",
        max_turns=2,
        execution_mode=RuntimeExecutionMode.B1,
    )
    res = run_experiment(cfg, story_plan=plan, custom_llm_provider=provider, custom_evidence_adapter=adapter, fallback_candidates=())
    assert len(res.evidence.transcript) == 1
    assert seen_cp3_roles == [StoryChunkRole.OPENING]


def test_c2_m8_f_c1_14_bounded_rewrite_passes_original_candidate_to_guardrails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """[F-C1-14 + Minor #6.4]: Chạy thật draft_chunk (OVER_MAX_DURATION_SEC) -> bounded_rewrite -> check_guardrails."""
    adapter, _, _ = _make_store_and_adapter()
    bridge = P05TrustedEvidenceBridge(adapter)
    plan = _make_plan(allow_replan=False)
    topic = plan.arcs[0].topics[0]
    seen_originals: list[Optional[SpeechCandidate]] = []
    orig_run_guardrails = E04VerificationPipeline.run_guardrails

    def _spy_run_guardrails(self: Any, *, original_candidate: Any = None, **kwargs: Any) -> Any:
        seen_originals.append(original_candidate)
        return orig_run_guardrails(self, original_candidate=original_candidate, **kwargs)

    monkeypatch.setattr(E04VerificationPipeline, "run_guardrails", _spy_run_guardrails)

    long_text = (
        "Mật ong hoa cà phê Cư M'gar Đắk Lắk nguyên chất thu hoạch vụ xuân thơm dịu "
        + " ".join(["rất ngon"] * 12)
        + "."
    )
    very_long_text = (
        "Mật ong hoa cà phê Cư M'gar Đắk Lắk nguyên chất thu hoạch vụ xuân thơm dịu "
        + " ".join(["rất ngon"] * 45)
        + "."
    )
    concise_text = "Mật ong hoa cà phê Cư M'gar Đắk Lắk nguyên chất thu hoạch vụ xuân."
    for idx, initial_text in enumerate((long_text, very_long_text)):
        seen_originals.clear()
        provider = _ScriptedSessionProvider(
            [
                {"kind": "ok", "payload": _payload(initial_text)},
                {"kind": "ok", "payload": _payload(concise_text)},
            ],
            uses_http=False,
        )
        mgr = E04RecoveryStateManager.initialize(plan, session_epoch=1, active_sku_id=SKU_HONEY)
        deps = E04GraphRuntimeDeps(
            llm_provider=provider,
            evidence_bridge=bridge,
            knowledge_verifier=adapter,
            clock=VirtualClock(start_at=T_EVAL),
            turn_budget_config=TurnBudgetConfig.c1_research_default(),
            recovery_manager=mgr,
            fallback_service=FallbackRefreshService(),
            bound_fallback_candidates=(),
            repetition_detector=RepetitionDetector(),
            catalog_sku_ids=(SKU_HONEY,),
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
                plan_revision=1,
                active_sku_id=SKU_HONEY,
                current_arc_id=plan.arcs[0].arc_id,
                next_topic_id=topic.topic_id,
                updated_at=T_EVAL,
            ),
            rewrite_budget=RewriteBudgetState(max_retries=1, retries_used=0),
        )
        res = run_e04_storytelling_turn(state, deps, turn_id=f"turn-rw-e2e-{idx}", sequence_index=idx)
        assert res.final_state.turn_outcome == AgentTurnOutcome.VERIFIED_READY
        assert seen_originals and seen_originals[-1] is not None
        assert seen_originals[-1].text == initial_text
        assert seen_originals[-1].estimated_duration_sec <= 30.0


# ===========================================================================
# MỤC 9 — FALLBACK REFRESH 8 BƯỚC, IN-PLACE MUTATION & MULTI-CANDIDATE CAP
# ===========================================================================


def test_c2_m9_f_c1_11_verified_direct_catches_in_place_material_mutation_without_version_bump() -> None:
    """[F-C1-11]: Đột biến in-place (đổi price_vnd/weight_display không tăng kv) KHÔNG được lọt VERIFIED_DIRECT."""
    adapter, store, _ = _make_store_and_adapter()
    bridge = P05TrustedEvidenceBridge(adapter)
    plan = _make_plan(allow_replan=False)
    fb_svc = FallbackRefreshService()

    snap_v1 = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY,))
    cand = SpeechCandidate(
        candidate_id="fb-no-price",
        turn_id="pre",
        tenant_id=TENANT_A,
        session_id=SESSION_A,
        session_epoch=1,
        origin=CandidateOrigin.PREAPPROVED_FALLBACK,
        scope_mode=TargetScopeMode.SINGLE_SKU,
        sku_refs=[SKU_HONEY],
        sku_bindings=[
            snap_v1.view.to_version_binding(
                cited_evidence_ids=["ev-e01-honey-origin"],
                stated_price_vnd=None,
                mentions_ocop=False,
            )
        ],
        session_rights_version=1,
        intent="FALLBACK_SAFE_INFO",
        text="Mật ong hoa cà phê Đắk Lắk nguyên chất thu hoạch vụ xuân từ vườn Cư M'gar.",
        estimated_duration_sec=5.5,
        proposed_coverage=ProposedResponseCoverage(
            covered_topic_ids=[],
            covered_intents=["Thông tin nguồn gốc"],
            coverage_mode=CoverageMode.FULL,
            is_authoritative=False,
        ),
        verification_status=CandidateVerificationStatus.DRAFT,
    )
    bound = fb_svc.capture_baseline(cand, snapshot=snap_v1, story_plan=plan, verifier=adapter, evaluation_time=T_EVAL)

    # Sửa in-place weight_display không tăng knowledge_version (chunk origin vẫn APPROVED & không xung đột trực tiếp).
    store.facts[SKU_HONEY] = store.facts[SKU_HONEY].model_copy(update={"weight_display": "250ml"})
    fresh_snap = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY,))
    outcome = fb_svc.select_or_refresh_fallback(
        (bound,),
        fresh_snapshot=fresh_snap,
        story_plan=plan,
        verifier=adapter,
        evaluation_time=T_EVAL,
        evidence_bridge=bridge,
        topic_independent_turn_authorized=True,
    )
    assert outcome.status == "REJECTED"
    assert any(r.startswith("MATERIAL_FACT_DELTA_") for r in outcome.failure_reasons)


def test_c2_m9_f_c1_13_multi_fallback_refresh_cap_and_cp3_post_refresh_with_zero_budget() -> None:
    """[F-C1-13]: Không refresh vượt cap qua >=2 fallback stale, và CP3 không từ chối fallback đã refresh v11."""
    adapter, store, _ = _make_store_and_adapter()
    bridge = P05TrustedEvidenceBridge(adapter)
    plan = _make_plan(allow_replan=False)
    fb_svc = FallbackRefreshService()

    snap_v1 = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY,))
    fb1 = _make_honey_fallback(
        adapter,
        plan=plan,
        cid="fb-stale-1",
        text="Mật ong hoa cà phê Đắk Lắk 500ml giá 159.000đ, đổi mới 7 ngày khi mở hộp.",
    )
    fb2 = _make_honey_fallback(
        adapter,
        plan=plan,
        cid="fb-stale-2",
        text="Mật ong hoa cà phê Đắk Lắk chai thủy tinh 500ml giá 159.000đ, bọc chống sốc 2 lớp.",
    )
    b1 = fb_svc.capture_baseline(fb1, snapshot=snap_v1, story_plan=plan, verifier=adapter, evaluation_time=T_EVAL)
    b2 = fb_svc.capture_baseline(fb2, snapshot=snap_v1, story_plan=plan, verifier=adapter, evaluation_time=T_EVAL)

    # Bump kv -> 2 và thêm chunk ngoài phạm vi (benign), nhưng ép b1 thất bại ở Bước 4 bằng sai lệch trọng lượng riêng hoặc hỏng hash b1.
    _bump_kv(store, SKU_HONEY, 2)
    # Làm b1 bị trích dẫn một chunk mới đánh dấu sửa text (không dùng nữa) hay đánh dấu deprecated:
    ch_ship = store.chunks["ev-e01-honey-shipping"]
    store.chunks["ev-e01-honey-shipping"] = ch_ship.model_copy(
        update={"content": ch_ship.content + " Cập nhật đóng gói."}
    )
    fresh_snap = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY,))
    # Nếu max_refresh_attempts=1: thử refresh b1 thất bại ở Step 4 -> PHẢI DỪNG, không refresh thêm b2!
    verify_calls: list[str] = []
    orig_verify = adapter.verify_candidate

    def _count_verify(c: SpeechCandidate, *, verified_at: Any) -> Any:
        verify_calls.append(c.candidate_id)
        return orig_verify(c, verified_at=verified_at)

    adapter.verify_candidate = _count_verify  # type: ignore[method-assign]
    out_capped = fb_svc.select_or_refresh_fallback(
        (b1, b2),
        fresh_snapshot=fresh_snap,
        story_plan=plan,
        verifier=adapter,
        evaluation_time=T_EVAL,
        evidence_bridge=bridge,
        topic_independent_turn_authorized=True,
        max_refresh_attempts=1,
    )
    assert out_capped.status == "REJECTED"
    assert verify_calls == ["fb-stale-1"]  # Chỉ 1 fallback được phép refresh attempt!

    # Phần 2: Một fallback đã được safe_fallback refresh lên v2 sạch phải qua được CP3 ngay cả khi CP3 đặt max_refresh_attempts=0.
    adapter2, store2, _ = _make_store_and_adapter()
    bridge2 = P05TrustedEvidenceBridge(adapter2)
    snap2_v1 = bridge2.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY,))
    fb_ok = _make_honey_fallback(
        adapter2,
        plan=plan,
        cid="fb-ok-v1v2",
        text="Mật ong hoa cà phê Đắk Lắk chai 500ml giá 159.000đ nguyên chất Cư M'gar.",
    )
    cand_origin_only = fb_ok.model_copy(
        update={
            "sku_bindings": [
                snap2_v1.view.to_version_binding(
                    cited_evidence_ids=["ev-e01-honey-origin"],
                    stated_price_vnd=159000,
                )
            ]
        }
    )
    cand_origin_only = adapter2.verify_candidate(cand_origin_only.model_copy(update={"verification_status": CandidateVerificationStatus.DRAFT}), verified_at=T_EVAL).candidate
    b_ok = fb_svc.capture_baseline(cand_origin_only, snapshot=snap2_v1, story_plan=plan, verifier=adapter2, evaluation_time=T_EVAL)
    # Bump kv -> 2 bằng thêm chunk phụ không ảnh hưởng dữ kiện gốc.
    p05_schemas, _ = _load_p05_modules(P05_DIR)
    store2.chunks["ev-extra-benign"] = store2.chunks["ev-e01-honey-origin"].model_copy(
        update={
            "evidence_id": "ev-extra-benign",
            "knowledge_version": 2,
            "content": "Thông tin bổ sung bao bì phụ ngoài phạm vi.",
        }
    )
    _bump_kv(store2, SKU_HONEY, 2)
    snap2_v2 = bridge2.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY,))
    refreshed = fb_svc.select_or_refresh_fallback(
        (b_ok,),
        fresh_snapshot=snap2_v2,
        story_plan=plan,
        verifier=adapter2,
        evaluation_time=T_EVAL,
        evidence_bridge=bridge2,
        topic_independent_turn_authorized=True,
    )
    assert refreshed.status == "REFRESHED_AND_VERIFIED" and refreshed.candidate is not None
    assert refreshed.final_candidate_content_hash is not None
    assert refreshed.gate_decision_id is not None

    deps = E04GraphRuntimeDeps(
        llm_provider=_ScriptedSessionProvider([]),
        evidence_bridge=bridge2,
        knowledge_verifier=adapter2,
        clock=VirtualClock(start_at=T_EVAL),
        turn_budget_config=TurnBudgetConfig.c1_research_default(),
        repetition_detector=RepetitionDetector(RepetitionConfig()),
        fallback_service=fb_svc,
        bound_fallback_candidates=(b_ok,),
        catalog_sku_ids=(SKU_HONEY,),
    )
    prev_prov = VerificationProvenanceRecord(
        candidate_id=refreshed.candidate.candidate_id,
        candidate_content_hash=refreshed.final_candidate_content_hash,
        tenant_id=TENANT_A,
        session_id=SESSION_A,
        session_epoch=1,
        plan_id=plan.plan_id,
        plan_revision=plan.plan_revision,
        sku_id=SKU_HONEY,
        snapshot_versions=snap2_v2.snapshot_versions,
        guardrail_decision_ids=("gr-phase-c-fb-ok",),
        p05_gate_decision_id=refreshed.gate_decision_id,
    )
    cp3 = E04VerificationPipeline.from_deps(deps).run_checkpoint3_pre_dispatch(
        candidate=refreshed.candidate,
        story_plan=plan,
        active_sku_id=SKU_HONEY,
        deps=deps,
        previous_provenance=prev_prov,
        is_fallback_candidate=True,
        topic_independent_turn_authorized=True,
        max_refresh_attempts=0,
    )
    assert cp3.admitted is True, cp3.reason_codes


# ===========================================================================
# MỤC 10 — SESSIONRUNNER LIFECYCLE, ACK ACCOUNTING & R5 TELEMETRY
# ===========================================================================


def test_c2_m10_f_c1_03_should_terminate_with_fallback_switches_sku_cleanly(tmp_path: Path) -> None:
    """[F-C1-03]: SKU #1 kết thúc non-clean nhưng xuất FALLBACK_PREAPPROVED phải phát 1 lượt rồi chuyển SKU #2."""
    adapter, _, _ = _make_store_and_adapter()
    # SKU 1 có 1 topic vi phạm chính sách -> turn 0 Case A + no L1 -> should_terminate=True + FALLBACK_PREAPPROVED!
    # SKU 2 hoàn toàn sạch -> turn 1 phải chạy SKU-TEA-02, KHÔNG lặp lại SKU-HONEY-01!
    plan = _make_plan(
        skus=[SKU_HONEY, SKU_TEA],
        allow_replan=False,
        prohibited_topics=["chữa bách bệnh"],
    )
    plan = plan.model_copy(
        update={
            "arcs": [
                plan.arcs[0].model_copy(
                    update={
                        "topics": [
                            plan.arcs[0].topics[0].model_copy(
                                update={"talking_points": ["chữa bách bệnh tự nhiên"]}
                            )
                        ]
                    }
                ),
                plan.arcs[1],
            ]
        }
    )
    import p06.runner.session_runner as sr_mod

    fbs_map = sr_mod._build_e04_default_fallbacks_by_sku(
        story_plan=plan,
        evidence_adapter=adapter,
        at_time=T_EVAL,
        session_epoch=1,
    )
    fb_honey = fbs_map[SKU_HONEY][0]
    # Gắn topic-free? Chú ý: SKU-HONEY-01 không có CRITICAL_SAFETY nên fallback này hợp lệ với topic_independent=False.
    provider = _ScriptedSessionProvider(
        [
            {"kind": "ok", "payload": _payload("Mật ong hoa cà phê Đắk Lắk chữa bách bệnh tự nhiên.")},
            {
                "kind": "ok",
                "payload": _payload(
                    "Trà Shan Tuyết cổ thụ Phìn Hồ trên 1.300m hương cốm thanh nhẹ.",
                    evid=["ev-e01-tea-origin"],
                    claims=["clm-e01-tea-allowed-01"],
                ),
            },
        ]
    )
    cfg = load_experiment_run_config(
        scenario="product_education_10m",
        method=ExperimentMethod.LANGGRAPH,
        provider="mock",
        model_config_path=DEFAULT_MOCK_MODEL_CONFIG_PATH,
        output_dir=tmp_path / "sku_switch_fb",
        max_turns=4,
        execution_mode=RuntimeExecutionMode.C1,
    )
    res = run_experiment(
        cfg,
        story_plan=plan,
        custom_llm_provider=provider,
        custom_evidence_adapter=adapter,
        fallback_candidates=[fb_honey],
    )
    skus_spoken = [t.sku_id for t in res.evidence.transcript]
    assert skus_spoken == [SKU_HONEY, SKU_TEA], f"Lặp SKU-1 sai: {skus_spoken}"
    assert res.manifest["session_abort_summary"]["total_aborts"] == 0
    assert res.evidence.graph_traces[0].degradation_type == DegradationType.FALLBACK_USED


def test_c2_m10_f_c1_04_r5_telemetry_fields_and_partial_measured_tokens(tmp_path: Path) -> None:
    """[F-C1-04]: `ProviderCallRecord` phải giữ đủ 5 trường R5 và tính `partial_measured_tokens` khi có UNAVAILABLE."""
    adapter, _, _ = _make_store_and_adapter()
    plan = _make_plan(allow_replan=False)
    provider = _ScriptedSessionProvider(
        [
            {"kind": "503"},
            {
                "kind": "ok",
                "input_tokens": 120,
                "output_tokens": 45,
                "thinking_tokens": 10,
                "payload": _payload("Mật ong hoa cà phê Cư M'gar Đắk Lắk nguyên chất thu hoạch vụ xuân."),
            },
        ],
        uses_http=False,
    )
    cfg = load_experiment_run_config(
        scenario="product_education_10m",
        method=ExperimentMethod.LANGGRAPH,
        provider="mock",
        model_config_path=DEFAULT_MOCK_MODEL_CONFIG_PATH,
        output_dir=tmp_path / "telemetry_r5",
        max_turns=2,
        execution_mode=RuntimeExecutionMode.C1,
    )
    res = run_experiment(cfg, story_plan=plan, custom_llm_provider=provider, custom_evidence_adapter=adapter, fallback_candidates=())
    calls = res.evidence.provider_calls
    assert len(calls) == 2
    assert calls[0].call_seq_id == 0
    assert calls[0].call_role == CallRole.INITIAL_DRAFT
    assert calls[0].is_injected_fault is True
    assert calls[0].is_actual_http_request is False
    assert calls[0].late_result_discarded is False

    assert calls[1].call_seq_id == 1
    assert calls[1].call_role == CallRole.TRANSIENT_RETRY
    assert calls[1].is_injected_fault is False
    assert res.evidence.graph_traces[0].degradation_type == DegradationType.TRANSIENT_RECOVERED
    assert res.evidence.partial_measured_tokens is not None
    assert res.evidence.partial_measured_tokens.partial_input_tokens == 120
    assert res.evidence.partial_measured_tokens.partial_output_tokens == 45
    assert res.evidence.partial_measured_tokens.unavailable_calls_count == 1


def test_c2_m10_ack_unknown_and_collision_with_max_turns(tmp_path: Path) -> None:
    """Kiểm chứng ACK status `UNKNOWN` không được tính `completed_topic_ids` và abort trùng `max_turns`."""
    adapter, _, _ = _make_store_and_adapter()
    plan = _make_plan(allow_replan=False)
    provider = _ScriptedSessionProvider(
        [{"kind": "ok", "payload": _payload("Mật ong hoa cà phê Cư M'gar Đắk Lắk nguyên chất thu hoạch vụ xuân.")}]
    )
    cfg = load_experiment_run_config(
        scenario="product_education_10m",
        method=ExperimentMethod.LANGGRAPH,
        provider="mock",
        model_config_path=DEFAULT_MOCK_MODEL_CONFIG_PATH,
        output_dir=tmp_path / "ack_unknown",
        max_turns=1,
        execution_mode=RuntimeExecutionMode.B1,
    )
    res = run_experiment(
        cfg,
        story_plan=plan,
        custom_llm_provider=provider,
        custom_evidence_adapter=adapter,
        fallback_candidates=(),
        outcome_overrides={0: PlaybackOutcomeStatus.UNKNOWN},
    )
    assert res.evidence.transcript == ()
    assert res.report.coverage["mandatory_topic_coverage"].value == 0.0
    assert res.manifest["session_abort_summary"]["total_aborts"] == 1
    assert res.termination_reason == RunTerminationReason.MAX_TURNS_REACHED


def test_c2_m9_e04_default_fallbacks_3_e01_skus_and_formal_v1_probe(tmp_path: Path) -> None:
    """Kiểm chứng fallback mặc định E04 cho 3 SKU E01 qua runner và ghi nhận probe `e01_formal_v1`."""
    import p06.runner.session_runner as sr_mod
    from p06.runner.config import DEFAULT_E01_FORMAL_V1_STORY_PLANS_PATH, DEFAULT_E01_FORMAL_V1_VERIFIED_SKUS_PATH

    e01_plan, _, _ = load_e01_story_plan("product_education_10m")
    adapter_e01, _, _ = _make_store_and_adapter()
    e04_fbs = sr_mod._build_e04_default_fallbacks_by_sku(
        story_plan=e01_plan,
        evidence_adapter=adapter_e01,
        at_time=T_EVAL,
        session_epoch=1,
    )
    assert set(e04_fbs.keys()) == {"SKU-HONEY-01", "SKU-TEA-02", "SKU-MACADAMIA-03"}
    for sku, cands in e04_fbs.items():
        assert len(cands) >= 1, f"Thiếu E04 default fallback cho {sku}"
        for c in cands:
            assert len(c.text.split()) <= 20
            assert c.estimated_duration_sec <= 8.0

    # Kiểm thử đường chạy E2E với fallback_candidates=None trên SKU đầu tiên khi gặp 503.
    p_3sku = _ScriptedSessionProvider(
        [{"kind": "503"}, {"kind": "503"}, {"kind": "503"}],
        uses_http=False,
    )
    cfg = load_experiment_run_config(
        scenario="product_education_10m",
        method=ExperimentMethod.LANGGRAPH,
        provider="mock",
        model_config_path=DEFAULT_MOCK_MODEL_CONFIG_PATH,
        output_dir=tmp_path / "default_fb_3sku",
        max_turns=1,
        execution_mode=RuntimeExecutionMode.B1,
    )
    res = run_experiment(
        cfg,
        story_plan=e01_plan,
        custom_llm_provider=p_3sku,
        custom_evidence_adapter=adapter_e01,
        fallback_candidates=None,
    )
    assert res.manifest["session_abort_summary"]["fallback_played_count"] == 1
    assert len(res.evidence.provider_calls) == 1
    assert res.evidence.transcript[0].is_fallback is True
    assert res.evidence.graph_traces[0].degradation_type == DegradationType.FALLBACK_USED

    # Probe diagnostic `e01_formal_v1` (window_stress_12lag_3sku) cho DECISION-TL-04:
    formal_plan, _, _ = load_e01_story_plan(
        "window_stress_12lag_3sku",
        story_plans_path=DEFAULT_E01_FORMAL_V1_STORY_PLANS_PATH,
    )
    _, p05_gate = _load_p05_modules(P05_DIR)
    formal_store = p05_gate.VersionedKnowledgeStore.from_seed_file(DEFAULT_E01_FORMAL_V1_VERIFIED_SKUS_PATH).clone()
    formal_adapter = P05KnowledgeAdapter(store=formal_store, p05_dir=P05_DIR)
    formal_fbs = sr_mod._build_e04_default_fallbacks_by_sku(
        story_plan=formal_plan,
        evidence_adapter=formal_adapter,
        at_time=T_EVAL,
        session_epoch=1,
    )
    assert isinstance(formal_fbs, dict) and set(formal_fbs.keys()) == {"SKU-HONEY-01", "SKU-TEA-02", "SKU-MACADAMIA-03"}


# ===========================================================================
# MỤC 11 — B0 ISOLATION & CP13 GOLDEN HASH PARITY
# ===========================================================================


def test_c2_m11_b0_public_run_matches_cp13_hash_and_writes_legacy_artifacts(tmp_path: Path) -> None:
    """Chạy `run_experiment` B0 công khai, đối khớp mã băm CP13 độc lập và tệp artifact trên đĩa."""
    plan, _, _ = load_e01_story_plan("product_education_10m")
    dumped = plan.model_dump(mode="json")
    dumped.pop("replan_policy", None)
    calc_cp13 = hashlib.sha256(
        json.dumps(dumped, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    assert calc_cp13 == CP13_STORY_PLAN_SHA256

    cfg = load_experiment_run_config(
        scenario="product_education_10m",
        method=ExperimentMethod.LANGGRAPH,
        provider="mock",
        model_config_path=DEFAULT_MOCK_MODEL_CONFIG_PATH,
        output_dir=tmp_path / "b0_cp13_run",
        max_turns=10,
    )
    res = run_experiment(cfg, story_plan=plan)
    assert res.manifest["story_plan_sha256"] == CP13_STORY_PLAN_SHA256
    assert "execution_mode" not in res.manifest
    # Toàn bộ graph trace của B0 chạy qua đồ thị 8 node cũ (không chứa node riêng của E04).
    for tr in res.evidence.graph_traces:
        assert "check_guardrails" not in tr.node_trace
        assert "transient_retry" not in tr.node_trace
        assert "tactical_replan" not in tr.node_trace
        assert "emit_advisory_proposal" not in tr.node_trace
        assert tr.degradation_type is None
    # Các dòng provider_calls.jsonl trên đĩa trong chế độ B0 được tuần tự hóa đúng định dạng tương thích.
    raw_calls = (res.run_dir / "provider_calls.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert raw_calls
    first_call = json.loads(raw_calls[0])
    assert first_call["call_seq_id"] is None
    assert first_call["call_role"] == "UNKNOWN"
