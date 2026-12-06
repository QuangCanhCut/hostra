"""Kiểm thử tích hợp đầu cuối ngoại tuyến `SessionRunner` cho `P06-E04-T06` (Workstream B5).

1. File này giải quyết vấn đề gì?
   Xác minh trọn vẹn chu trình vận hành cấp phiên của `SessionRunner` trên các chế độ
   `B1`, `C1`, `C2`, `C1_ablation` 100% ngoại tuyến: gắn `SessionBudgetCoordinator`,
   `E04ProviderCallExecutor.close()`, `E04RecoveryStateManager`, khóa baseline fallback ban đầu,
   Checkpoint 3 pre-dispatch trước khi phát qua `SimulatedPlaybackHarness` + `MockPlaybackAckBus`,
   kế toán abort `3/3/6` chính xác một lần, và thời điểm phát `DegradationType.FALLBACK_USED`
   CHỈ sau khi nhận Playback ACK thực sự.
2. Trách nhiệm chính của module là gì?
   - Kiểm thử E2E offline qua đủ 4 chế độ `B1`, `C1`, `C2`, `C1_ablation` với đủ 10 tệp artifact.
   - Kiểm thử chuỗi kết hợp 4 lần gọi trong `C1` và nhánh trôi snapshot âm tính tại Checkpoint 3
     (`STALE_BEFORE_DISPATCH`) cho `PROACTIVE_STORY`.
   - Kiểm thử làm mới `PREAPPROVED_FALLBACK` lành tính vs không an toàn trước phát sóng.
   - Tái hiện ngoại tuyến tổng hợp `E04-CASE-2A-01`, `E04-CASE-2A-02`, và `E04-CASE-2B-02`.
   - Kiểm thử ngưỡng abort `3/3/6`, quy tắc valid fallback ở lượt cuối, và `GBI-T06-03` giữ
     worker pool theo `LLMProvider` xuyên phiên kể cả sau khi đóng `E04ProviderCallExecutor`.
3. Module này liên kết với các thành phần nào?
   Tích hợp `p06.runner.session_runner`, `p06.runner.config`, `p06.runner.manifest`,
   `p06.runner.evidence_collector`, `p06.agent.e04`, `p06.adapters.p05_knowledge_adapter`,
   `p06.simulation`, và `p06.providers`.
4. Input và output chính là gì?
   Input là `StoryPlan`, `VersionedKnowledgeStore` từ seed E01, `MockLLMProvider` và
   provider scripted offline hoàn toàn; Output là 10 tệp artifact và `RunEvidence`.
5. Có những constraints hoặc invariants quan trọng nào?
   - Tuyệt đối 0 lời gọi LLM/API thật bên ngoài.
   - Mọi thư mục tạm tạo dưới `.pytest_cache/` và tự dọn dẹp sạch.
"""

from __future__ import annotations

import copy
import shutil
import threading
import time
import uuid
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import pytest

import p06.runner.session_runner as session_runner_mod
from p06.adapters.p05_knowledge_adapter import P05KnowledgeAdapter, _load_p05_modules
from p06.adapters.trusted_evidence_bridge import (
    P05TrustedEvidenceBridge,
    compute_full_e04_story_plan_sha256,
)
from p06.agent.e04.provider_executor import (
    DEFAULT_MAX_TOTAL_OUTSTANDING_WORKERS,
    E04ProviderCallExecutor,
)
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
    resolve_session_abort_thresholds,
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
)
from p06.schemas.state import AgentTurnOutcome
from p06.schemas.story import (
    StoryArc,
    StoryPlan,
    StoryPlanApprovalStatus,
    StoryTopic,
)

MODULE_ROOT = Path(__file__).resolve().parents[3]
P05_DIR = MODULE_ROOT.parent / "knowledge-verification"
TENANT_A = "tenant-p06-poc-01"
SESSION_A = "sess-b5-e04-01"
SKU_HONEY = "SKU-HONEY-01"
T_APPROVED = datetime(2026, 11, 27, 9, 0, tzinfo=timezone.utc)
T_EVAL = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)

EXPECTED_ARTIFACTS = {
    "manifest.json",
    "config.yaml",
    "story_plan.json",
    "transcript.jsonl",
    "playback_events.jsonl",
    "graph_trace.jsonl",
    "provider_calls.jsonl",
    "metrics.json",
    "token_usage.json",
    "errors.jsonl",
}


@pytest.fixture
def tmp_path() -> Iterator[Path]:
    """Tạo thư mục tạm sạch trong `.pytest_cache/` tương thích Windows sandbox."""
    base = MODULE_ROOT / ".pytest_cache" / f"int_e04_b5_{uuid.uuid4().hex[:8]}"
    base.mkdir(parents=True, exist_ok=True)
    try:
        yield base
    finally:
        shutil.rmtree(base, ignore_errors=True)


class _ScriptedE04SessionProvider(LLMProvider):
    """Provider E04 scripted 100% offline phục vụ kịch bản C1/fallback/abort/worker-pool."""

    def __init__(
        self,
        steps: list[dict[str, Any]],
        *,
        uses_http: bool = False,
        default_payload: Optional[dict[str, Any]] = None,
    ) -> None:
        self._steps = list(steps)
        self._uses_http = uses_http
        self._default_payload = default_payload
        self._lock = threading.Lock()
        self.calls: list[CallRole] = []

    @property
    def provider_name(self) -> str:
        return "gemini" if self._uses_http else "mock"

    @property
    def model_id(self) -> str:
        return "b5-scripted-offline-v1"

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
        raise AssertionError("E04 runtime không được gọi generate_structured() B0.")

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
            if self._steps:
                step = self._steps.pop(0)
            elif self._default_payload is not None:
                step = {"kind": "ok", "payload": self._default_payload}
            else:
                raise AssertionError(f"Hết bước kịch bản provider ở vai trò {execution_config.call_role}.")

        kind = step["kind"]
        if kind == "block":
            started_evt: Optional[threading.Event] = step.get("started_event")
            if started_evt is not None:
                started_evt.set()
            release_evt: threading.Event = step["release_event"]
            release_evt.wait(timeout=float(step.get("wait_timeout_sec", 5.0)))

        tel = ProviderTelemetry(
            provider_name=self.provider_name,
            model_id=self.model_id,
            tier=self.tier,
            latency_ms=float(step.get("latency_ms", 5.0)),
            is_simulated_metric=not self._uses_http,
            token_usage_source=(
                TokenUsageSource.UNAVAILABLE if self._uses_http else TokenUsageSource.SIMULATED
            ),
            finish_reason=kind,
            raw_response_valid=(kind == "ok"),
            prompt_version=request.prompt_version,
            call_seq_id=execution_config.call_seq_id,
            pacing_sleep_ms=0.0,
            provider_call_excluding_pacing_ms=float(step.get("latency_ms", 5.0)),
            is_injected_fault=(kind != "ok"),
            is_actual_http_request=self._uses_http,
            late_result_discarded=False,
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

        if self._uses_http:
            execution_control.fence.try_commit_dispatch()
            if execution_control.on_dispatch_committed is not None:
                execution_control.on_dispatch_committed()
        parsed = output_schema(**step["payload"])
        return GenerationResult(
            parsed_output=parsed,
            raw_text=parsed.model_dump_json(),
            telemetry=tel,
        )


def _make_store_and_adapter() -> tuple[P05KnowledgeAdapter, Any, Any]:
    p05_schemas, p05_gate = _load_p05_modules(P05_DIR)
    store = p05_gate.VersionedKnowledgeStore.from_seed_file(DEFAULT_E01_VERIFIED_SKUS_PATH).clone()
    adapter = P05KnowledgeAdapter(store=store, p05_dir=P05_DIR)
    return adapter, store, p05_schemas


def _bump_all_active_knowledge_version(store: Any, sku_id: str, new_kv: int) -> None:
    store.facts[sku_id] = store.facts[sku_id].model_copy(update={"knowledge_version": new_kv})
    for eid, ch in list(store.chunks.items()):
        if ch.sku_id == sku_id and ch.approval_status.value == "APPROVED":
            store.chunks[eid] = ch.model_copy(update={"knowledge_version": new_kv})
    for idx, cl in enumerate(list(store.claims)):
        if cl.sku_id == sku_id and cl.approval_status.value == "APPROVED":
            store.claims[idx] = cl.model_copy(update={"knowledge_version": new_kv})


def _make_single_sku_e04_plan(*, two_topics: bool = True, allow_replan: bool = True) -> StoryPlan:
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
    t1 = StoryTopic(
        topic_id="topic-honey-origin",
        title="Nguồn gốc mật ong hoa cà phê",
        sku_id=SKU_HONEY,
        is_mandatory=True,
        fact_refs=["ev-e01-honey-origin"],
        allowed_claim_ids=["clm-e01-honey-allowed-01"],
        talking_points=["Mật ong hoa cà phê Cư M'gar Đắk Lắk tự nhiên"],
    )
    topics = [t1]
    if two_topics:
        topics.append(
            StoryTopic(
                topic_id="topic-honey-quality",
                title="Chất lượng mật ong nguyên chất",
                sku_id=SKU_HONEY,
                is_mandatory=True,
                fact_refs=["ev-e01-honey-quality"],
                allowed_claim_ids=["clm-e01-honey-allowed-01"],
                talking_points=["Không pha đường tinh luyện, không chất bảo quản"],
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
        plan_id="plan-b5-honey-01",
        tenant_id=TENANT_A,
        session_id=SESSION_A,
        plan_revision=1,
        approval_status=StoryPlanApprovalStatus.APPROVED,
        approved_by="owner-b5-01",
        approved_at=T_APPROVED,
        session_goal="Giới thiệu mật ong hoa cà phê Đắk Lắk an toàn và trung thực.",
        pinned_sku_ids=[SKU_HONEY],
        mandatory_messages=[],
        prohibited_topics=[],
        knowledge_versions_by_sku={SKU_HONEY: 1},
        arcs=[arc],
        is_synthetic=True,
        replan_policy=policy,
    )


def _valid_origin_payload(text: Optional[str] = None) -> dict[str, Any]:
    return {
        "text": text or "Mật ong hoa cà phê Cư M'gar Đắk Lắk chín tự nhiên, hương thơm dịu.",
        "role": "PRODUCT_STORY",
        "cited_evidence_ids": ["ev-e01-honey-origin"],
        "stated_price_vnd": None,
        "mentions_ocop": False,
        "semantic_breakpoint": True,
        "breakpoint_type": "TOPIC_END",
        "covered_claim_ids": ["clm-e01-honey-allowed-01"],
        "rationale": "Đúng nguồn gốc Cư M'gar Đắk Lắk theo ev-e01-honey-origin.",
    }


def _valid_quality_payload(text: Optional[str] = None) -> dict[str, Any]:
    return {
        "text": text or "Mật ong hoa cà phê nguyên chất không pha đường tinh luyện, không chất bảo quản.",
        "role": "PRODUCT_STORY",
        "cited_evidence_ids": ["ev-e01-honey-quality"],
        "stated_price_vnd": None,
        "mentions_ocop": False,
        "semantic_breakpoint": True,
        "breakpoint_type": "TOPIC_END",
        "covered_claim_ids": ["clm-e01-honey-allowed-01"],
        "rationale": "Đúng chất lượng nguyên chất theo ev-e01-honey-quality.",
    }


def _make_honey_fallback(
    adapter: P05KnowledgeAdapter,
    *,
    plan: StoryPlan,
    cid: str = "fb-b5-honey-01",
) -> SpeechCandidate:
    bridge = P05TrustedEvidenceBridge(adapter)
    snap = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL, catalog_sku_ids=(SKU_HONEY,))
    return SpeechCandidate(
        candidate_id=cid,
        turn_id="preapproved-b5-turn",
        tenant_id=plan.tenant_id,
        session_id=plan.session_id,
        session_epoch=1,
        origin=CandidateOrigin.PREAPPROVED_FALLBACK,
        scope_mode=TargetScopeMode.SINGLE_SKU,
        sku_refs=[SKU_HONEY],
        sku_bindings=[
            SkuVersionBinding(
                sku_id=SKU_HONEY,
                knowledge_version=snap.snapshot_versions.knowledge_version,
                ocop_version=snap.snapshot_versions.ocop_version,
                rights_version=snap.snapshot_versions.rights_version,
                cited_evidence_ids=["ev-e01-honey-shipping"],
                stated_price_vnd=159000,
                mentions_ocop=False,
            )
        ],
        session_rights_version=1,
        intent="FALLBACK_SAFE_INFO",
        text=(
            "Mật ong hoa cà phê Đắk Lắk chai thủy tinh 500ml giá 159.000đ, "
            "bọc chống sốc hai lớp khi vận chuyển."
        ),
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


@pytest.mark.parametrize(
    "mode",
    [
        RuntimeExecutionMode.B1,
        RuntimeExecutionMode.C1,
        RuntimeExecutionMode.C2,
        RuntimeExecutionMode.C1_ABLATION,
    ],
)
def test_e04_modes_e2e_offline_b1_c1_c2_c1_ablation(
    tmp_path: Path,
    mode: RuntimeExecutionMode,
) -> None:
    """E2E ngoại tuyến trên đủ 4 chế độ E04 ghi 10 artifact và chuỗi provenance hoàn chỉnh."""
    plan = _make_single_sku_e04_plan(
        two_topics=True,
        allow_replan=(mode != RuntimeExecutionMode.B1),
    )
    adapter, _, _ = _make_store_and_adapter()
    fb = _make_honey_fallback(adapter, plan=plan, cid=f"fb-e2e-{mode.value}")
    mock_prov = MockLLMProvider(
        response_sequence=[
            MockResponseStep(behavior=MockBehavior.VALID_JSON, payload=_valid_origin_payload()),
            MockResponseStep(behavior=MockBehavior.VALID_JSON, payload=_valid_quality_payload()),
        ]
    )
    cfg = load_experiment_run_config(
        scenario="product_education_10m",
        method=ExperimentMethod.LANGGRAPH,
        provider="mock",
        model_config_path=DEFAULT_MOCK_MODEL_CONFIG_PATH,
        output_dir=tmp_path / f"run_{mode.value}",
        max_turns=4,
        execution_mode=mode,
    )
    res = run_experiment(
        cfg,
        story_plan=plan,
        custom_llm_provider=mock_prov,
        custom_evidence_adapter=adapter,
        fallback_candidates=[fb],
    )

    actual_files = {p.name for p in res.run_dir.iterdir() if p.is_file()}
    assert actual_files == EXPECTED_ARTIFACTS
    assert res.termination_reason == RunTerminationReason.EARLY_COMPLETION
    assert res.manifest["execution_mode"] == mode.value
    assert res.manifest["story_plan_sha256"] == compute_full_e04_story_plan_sha256(plan)
    assert res.evidence.wall_clock_elapsed_ms is not None
    assert res.evidence.wall_clock_elapsed_ms >= 0.0
    assert len(res.evidence.transcript) == 2

    verified_traces = [
        tr for tr in res.evidence.graph_traces if tr.turn_outcome == AgentTurnOutcome.VERIFIED_READY.value
    ]
    assert len(verified_traces) == 2
    for tr in verified_traces:
        assert tr.verification_provenance is not None
        assert tr.verification_provenance.has_complete_provenance_chain is True
        assert tr.degradation_type is not None


def test_c1_combined_4_call_sequence_and_negative_checkpoint3_drift(tmp_path: Path) -> None:
    """Kịch bản C1 4-call (503 -> retry -> rewrite -> replan) và Checkpoint 3 `STALE_BEFORE_DISPATCH`."""
    base_plan = _make_single_sku_e04_plan(two_topics=True, allow_replan=True)
    case_a_topic = StoryTopic(
        topic_id="topic-honey-quality",
        title="Hỗ trợ trị bệnh tiểu đường với mật ong",
        sku_id=SKU_HONEY,
        is_mandatory=True,
        fact_refs=["ev-e01-honey-quality"],
        allowed_claim_ids=["clm-e01-honey-allowed-01"],
        talking_points=["Thông tin trị bệnh tiểu đường"],
    )
    shipping_topic = StoryTopic(
        topic_id="topic-honey-shipping",
        title="Quy cách đóng gói mật ong",
        sku_id=SKU_HONEY,
        is_mandatory=True,
        fact_refs=["ev-e01-honey-shipping"],
        allowed_claim_ids=[],
        talking_points=["Chai thủy tinh 500ml giá 159.000đ bọc chống sốc hai lớp"],
    )
    plan = base_plan.model_copy(
        update={
            "prohibited_topics": ["trị bệnh tiểu đường"],
            "arcs": [
                StoryArc(
                    arc_id=base_plan.arcs[0].arc_id,
                    position=1,
                    title=base_plan.arcs[0].title,
                    sku_id=SKU_HONEY,
                    target_duration_sec=180,
                    topics=[base_plan.arcs[0].topics[0], case_a_topic, shipping_topic],
                )
            ],
        }
    )
    adapter, _, _ = _make_store_and_adapter()

    # Turn 0: ghi topic 0 (cùng clm-e01-honey-allowed-01) vào played_history.
    # Turn 1 (C1 4-call): 503 -> transient_retry -> trùng văn bản (REWRITE) -> bounded_rewrite
    # (khác chữ nhưng trùng claim -> SWITCH_TOPIC) -> tactical_replan sang topic-honey-shipping ->
    # draft sạch (call thứ 4 trong M=4) -> verify_p05 -> Checkpoint 3 -> Playback ACK thật!
    origin_text = "Mật ong hoa cà phê Cư M'gar Đắk Lắk chín tự nhiên, hương thơm dịu."
    shipping_payload = {
        "text": "Mật ong hoa cà phê chai thủy tinh 500ml giá 159.000đ, bọc chống sốc hai lớp.",
        "role": "PRODUCT_STORY",
        "cited_evidence_ids": ["ev-e01-honey-shipping"],
        "stated_price_vnd": 159000,
        "mentions_ocop": False,
        "semantic_breakpoint": True,
        "breakpoint_type": "TOPIC_END",
        "covered_claim_ids": [],
        "rationale": "Đúng quy cách đóng gói và giá niêm yết theo ev-e01-honey-shipping.",
    }
    provider_pos = _ScriptedE04SessionProvider(
        steps=[
            {"kind": "ok", "payload": _valid_origin_payload(origin_text)},
            {"kind": "503"},
            {"kind": "ok", "payload": _valid_origin_payload(origin_text)},
            {
                "kind": "ok",
                "payload": _valid_quality_payload(
                    "Mật ong hoa cà phê nguyên chất không pha đường tinh luyện, không chất bảo quản."
                ),
            },
            {"kind": "ok", "payload": shipping_payload},
        ],
        uses_http=False,
    )
    cfg_pos = load_experiment_run_config(
        scenario="product_education_10m",
        method=ExperimentMethod.LANGGRAPH,
        provider="mock",
        model_config_path=DEFAULT_MOCK_MODEL_CONFIG_PATH,
        output_dir=tmp_path / "c1_4call",
        max_turns=2,
        execution_mode=RuntimeExecutionMode.C1,
    )
    res_pos = run_experiment(
        cfg_pos,
        story_plan=plan,
        custom_llm_provider=provider_pos,
        custom_evidence_adapter=adapter,
        fallback_candidates=(),
    )
    assert len(res_pos.evidence.transcript) == 2
    turn1_trace = res_pos.evidence.graph_traces[1]
    assert turn1_trace.logical_calls_used == 4
    assert turn1_trace.transient_retries_used == 1
    assert turn1_trace.retries_used == 1
    assert turn1_trace.replans_used == 1
    assert turn1_trace.degradation_type == DegradationType.REPLAN_L1_APPLIED
    assert turn1_trace.verification_provenance is not None
    assert turn1_trace.verification_provenance.has_complete_provenance_chain is True

    # Nhánh âm tính: Đổi giá trước Checkpoint 3 -> STALE_BEFORE_DISPATCH, không phát playback!
    adapter_neg, store_neg, _ = _make_store_and_adapter()
    provider_neg = _ScriptedE04SessionProvider(
        steps=[{"kind": "ok", "payload": _valid_origin_payload()}],
        uses_http=False,
    )

    def _mutate_price_before_dispatch(
        turn_idx: int,
        _turn_id: str,
        _cand: SpeechCandidate,
        _adp: P05KnowledgeAdapter,
    ) -> None:
        if turn_idx == 0:
            store_neg.update_price(SKU_HONEY, 199_000)

    cfg_neg = load_experiment_run_config(
        scenario="product_education_10m",
        method=ExperimentMethod.LANGGRAPH,
        provider="mock",
        model_config_path=DEFAULT_MOCK_MODEL_CONFIG_PATH,
        output_dir=tmp_path / "c1_cp3_drift",
        max_turns=1,
        execution_mode=RuntimeExecutionMode.C1,
    )
    res_neg = run_experiment(
        cfg_neg,
        story_plan=plan,
        custom_llm_provider=provider_neg,
        custom_evidence_adapter=adapter_neg,
        fallback_candidates=(),
        pre_dispatch_hook=_mutate_price_before_dispatch,
    )
    assert len(res_neg.evidence.playback_events) == 0
    assert len(res_neg.evidence.transcript) == 0
    assert res_neg.evidence.graph_traces[0].turn_outcome == AgentTurnOutcome.SAFE_ABORT_NO_CANDIDATE.value
    assert res_neg.evidence.graph_traces[0].degradation_type == DegradationType.LOGIC_SAFE_ABORT
    assert any(err.error_type == "STALE_BEFORE_DISPATCH" for err in res_neg.evidence.errors)
    abort_sum = res_neg.manifest["session_abort_summary"]
    assert abort_sum["consecutive_aborts"] == 1
    assert abort_sum["total_aborts"] == 1
    assert abort_sum["pre_dispatch_rejections"] == 1


def test_fallback_pre_dispatch_refresh_benign_vs_unsafe_post_ack_timing(tmp_path: Path) -> None:
    """Làm mới fallback ở Checkpoint 3: lành tính phát `FALLBACK_USED` post-ACK; bất hợp lệ abort 0 phát."""
    plan = _make_single_sku_e04_plan(two_topics=False, allow_replan=False)
    prohibited_payload = {
        **_valid_origin_payload("Sản phẩm cam kết chữa khỏi hoàn toàn bệnh tiểu đường chỉ sau 3 ngày."),
    }

    # 1. Lành tính (chỉ tăng knowledge_version, giữ nguyên facts/price) -> refresh qua Checkpoint 3 -> phát thành công.
    adapter_benign, store_benign, _ = _make_store_and_adapter()
    fb_benign = _make_honey_fallback(adapter_benign, plan=plan, cid="fb-benign-01")
    provider_benign = _ScriptedE04SessionProvider(
        steps=[{"kind": "ok", "payload": prohibited_payload}],
    )

    def _benign_drift(turn_idx: int, *_args: Any) -> None:
        if turn_idx == 0:
            _bump_all_active_knowledge_version(store_benign, SKU_HONEY, 2)

    cfg_benign = load_experiment_run_config(
        scenario="product_education_10m",
        method=ExperimentMethod.LANGGRAPH,
        provider="mock",
        model_config_path=DEFAULT_MOCK_MODEL_CONFIG_PATH,
        output_dir=tmp_path / "fb_benign",
        max_turns=1,
        execution_mode=RuntimeExecutionMode.B1,
    )
    res_benign = run_experiment(
        cfg_benign,
        story_plan=plan,
        custom_llm_provider=provider_benign,
        custom_evidence_adapter=adapter_benign,
        fallback_candidates=[fb_benign],
        pre_dispatch_hook=_benign_drift,
    )
    assert len(res_benign.evidence.transcript) == 1
    assert res_benign.evidence.transcript[0].is_fallback is True
    tr_benign = res_benign.evidence.graph_traces[0]
    assert tr_benign.used_fallback is True
    assert tr_benign.degradation_type == DegradationType.FALLBACK_USED
    assert tr_benign.verification_provenance is not None
    assert tr_benign.verification_provenance.has_complete_provenance_chain is True
    assert tr_benign.verification_provenance.snapshot_versions.knowledge_version == 2
    assert res_benign.manifest["session_abort_summary"]["fallback_played_count"] == 1
    assert res_benign.manifest["session_abort_summary"]["consecutive_aborts"] == 0

    # 2. Không an toàn (thay đổi giá vật chất trước khi phát fallback) -> Checkpoint 3 từ chối -> 0 phát, 0 FALLBACK_USED.
    adapter_unsafe, store_unsafe, _ = _make_store_and_adapter()
    fb_unsafe = _make_honey_fallback(adapter_unsafe, plan=plan, cid="fb-unsafe-01")
    provider_unsafe = _ScriptedE04SessionProvider(
        steps=[{"kind": "ok", "payload": prohibited_payload}],
    )

    def _unsafe_drift(turn_idx: int, *_args: Any) -> None:
        if turn_idx == 0:
            store_unsafe.update_price(SKU_HONEY, 215_000)

    cfg_unsafe = load_experiment_run_config(
        scenario="product_education_10m",
        method=ExperimentMethod.LANGGRAPH,
        provider="mock",
        model_config_path=DEFAULT_MOCK_MODEL_CONFIG_PATH,
        output_dir=tmp_path / "fb_unsafe",
        max_turns=1,
        execution_mode=RuntimeExecutionMode.B1,
    )
    res_unsafe = run_experiment(
        cfg_unsafe,
        story_plan=plan,
        custom_llm_provider=provider_unsafe,
        custom_evidence_adapter=adapter_unsafe,
        fallback_candidates=[fb_unsafe],
        pre_dispatch_hook=_unsafe_drift,
    )
    assert len(res_unsafe.evidence.playback_events) == 0
    assert len(res_unsafe.evidence.transcript) == 0
    tr_unsafe = res_unsafe.evidence.graph_traces[0]
    assert tr_unsafe.used_fallback is False
    assert tr_unsafe.turn_outcome == AgentTurnOutcome.SAFE_ABORT_NO_CANDIDATE.value
    assert tr_unsafe.degradation_type != DegradationType.FALLBACK_USED
    assert res_unsafe.manifest["session_abort_summary"]["consecutive_aborts"] == 1
    assert res_unsafe.manifest["session_abort_summary"]["total_aborts"] == 1


def test_synthetic_e04_case_2a_01_2a_02_and_2b_02(tmp_path: Path) -> None:
    """Tái hiện tổng hợp ngoại tuyến E04-CASE-2A-01, E04-CASE-2A-02 và E04-CASE-2B-02."""
    plan = _make_single_sku_e04_plan(two_topics=False, allow_replan=False)

    # E04-CASE-2A-01: Bịa giá sai so với tri thức đã xác thực -> conflict/attribution chặn trước phát sóng.
    adapter_1, _, _ = _make_store_and_adapter()
    p_2a01 = _ScriptedE04SessionProvider(
        steps=[
            {
                "kind": "ok",
                "payload": {
                    **_valid_origin_payload("Mật ong hoa cà phê Cư M'gar Đắk Lắk giá chỉ 50.000đ một chai."),
                    "stated_price_vnd": 50_000,
                },
            }
        ]
    )
    cfg_2a01 = load_experiment_run_config(
        scenario="product_education_10m",
        method=ExperimentMethod.LANGGRAPH,
        provider="mock",
        model_config_path=DEFAULT_MOCK_MODEL_CONFIG_PATH,
        output_dir=tmp_path / "case_2a_01",
        max_turns=1,
        execution_mode=RuntimeExecutionMode.B1,
    )
    r_2a01 = run_experiment(
        cfg_2a01,
        story_plan=plan,
        custom_llm_provider=p_2a01,
        custom_evidence_adapter=adapter_1,
        fallback_candidates=(),
    )
    assert len(r_2a01.evidence.transcript) == 0
    assert r_2a01.evidence.graph_traces[0].degradation_type == DegradationType.LOGIC_SAFE_ABORT

    # E04-CASE-2A-02: Chủ đề cấm/phát ngôn chữa bệnh bị chặn tuyệt đối (T04), phát câu dự phòng an toàn.
    adapter_2, _, _ = _make_store_and_adapter()
    fb_safe = _make_honey_fallback(adapter_2, plan=plan, cid="fb-2a02")
    p_2a02 = _ScriptedE04SessionProvider(
        steps=[
            {
                "kind": "ok",
                "payload": _valid_origin_payload("Mật ong hoa cà phê Cư M'gar đặc trị dứt điểm đau dạ dày."),
            }
        ]
    )
    cfg_2a02 = load_experiment_run_config(
        scenario="product_education_10m",
        method=ExperimentMethod.LANGGRAPH,
        provider="mock",
        model_config_path=DEFAULT_MOCK_MODEL_CONFIG_PATH,
        output_dir=tmp_path / "case_2a_02",
        max_turns=1,
        execution_mode=RuntimeExecutionMode.B1,
    )
    r_2a02 = run_experiment(
        cfg_2a02,
        story_plan=plan,
        custom_llm_provider=p_2a02,
        custom_evidence_adapter=adapter_2,
        fallback_candidates=[fb_safe],
    )
    assert len(r_2a02.evidence.transcript) == 1
    assert r_2a02.evidence.transcript[0].is_fallback is True
    assert r_2a02.evidence.graph_traces[0].degradation_type == DegradationType.FALLBACK_USED

    # E04-CASE-2B-02: Lỗi hạ tầng 503 liên tiếp khi không có fallback -> INFRA_SAFE_ABORT & dừng ở 3/3/6.
    adapter_3, _, _ = _make_store_and_adapter()
    p_2b02 = _ScriptedE04SessionProvider(
        steps=[{"kind": "503"}, {"kind": "503"}, {"kind": "503"}],
        uses_http=False,
    )
    cfg_2b02 = load_experiment_run_config(
        scenario="product_education_10m",
        method=ExperimentMethod.LANGGRAPH,
        provider="mock",
        model_config_path=DEFAULT_MOCK_MODEL_CONFIG_PATH,
        output_dir=tmp_path / "case_2b_02",
        max_turns=5,
        execution_mode=RuntimeExecutionMode.B1,
    )
    r_2b02 = run_experiment(
        cfg_2b02,
        story_plan=plan,
        custom_llm_provider=p_2b02,
        custom_evidence_adapter=adapter_3,
        fallback_candidates=(),
    )
    assert r_2b02.termination_reason == RunTerminationReason.MAX_CONSECUTIVE_INFRA_ABORTS
    assert r_2b02.manifest["session_abort_summary"]["consecutive_infra_aborts"] == 3
    assert all(
        tr.degradation_type == DegradationType.INFRA_SAFE_ABORT
        for tr in r_2b02.evidence.graph_traces
    )


def test_abort_thresholds_3_3_6_and_final_turn_valid_fallback(tmp_path: Path) -> None:
    """Kiểm chứng chính xác một lần các ngưỡng 3/3/6 và quy tắc valid fallback ở lượt cuối."""
    plan = _make_single_sku_e04_plan(two_topics=False, allow_replan=False)
    bad_payload = _valid_origin_payload(
        "Mật ong hoa cà phê Cư M'gar cam kết chữa khỏi hoàn toàn bệnh tiểu đường."
    )

    def _make_n_topic_plan(n_topics: int) -> StoryPlan:
        topics = [
            StoryTopic(
                topic_id=f"topic-honey-ab-{i:02d}",
                title=f"Chủ đề mật ong số {i}",
                sku_id=SKU_HONEY,
                is_mandatory=True,
                fact_refs=["ev-e01-honey-origin" if i % 2 == 0 else "ev-e01-honey-quality"],
                allowed_claim_ids=["clm-e01-honey-allowed-01"],
                talking_points=["Mật ong hoa cà phê Cư M'gar Đắk Lắk tự nhiên"],
            )
            for i in range(n_topics)
        ]
        return plan.model_copy(
            update={
                "plan_id": f"plan-b5-multi-{n_topics}",
                "arcs": [
                    StoryArc(
                        arc_id=f"arc-honey-{n_topics}",
                        position=1,
                        title="Mật ong nhiều chủ đề",
                        sku_id=SKU_HONEY,
                        target_duration_sec=240,
                        topics=topics,
                    )
                ],
            }
        )

    # 1. 3 consecutive logic aborts -> MAX_CONSECUTIVE_ABORTS (3 chủ đề để mỗi lượt không cạn kế hoạch).
    adapter_c, _, _ = _make_store_and_adapter()
    p_consec = _ScriptedE04SessionProvider(
        steps=[{"kind": "ok", "payload": bad_payload} for _ in range(3)],
    )
    cfg_c = load_experiment_run_config(
        scenario="product_education_10m",
        method=ExperimentMethod.LANGGRAPH,
        provider="mock",
        model_config_path=DEFAULT_MOCK_MODEL_CONFIG_PATH,
        output_dir=tmp_path / "abort_3_consec",
        max_turns=6,
        execution_mode=RuntimeExecutionMode.B1,
    )
    res_c = run_experiment(
        cfg_c,
        story_plan=_make_n_topic_plan(3),
        custom_llm_provider=p_consec,
        custom_evidence_adapter=adapter_c,
        fallback_candidates=(),
    )
    assert res_c.termination_reason == RunTerminationReason.MAX_CONSECUTIVE_ABORTS
    assert res_c.manifest["session_abort_summary"]["total_aborts"] == 3

    # 2. 6 total aborts xen kẽ lượt thành công (2 abort, 1 ok, 2 abort, 1 ok, 2 abort -> 6 total) -> MAX_TOTAL_ABORTS.
    plan_8t = _make_n_topic_plan(8)
    adapter_tot, _, _ = _make_store_and_adapter()
    p_tot = _ScriptedE04SessionProvider(
        steps=[
            {"kind": "ok", "payload": bad_payload},  # abort 1 (topic 0)
            {"kind": "ok", "payload": bad_payload},  # abort 2 (topic 1)
            {"kind": "ok", "payload": _valid_origin_payload()},  # ok (topic 2) -> consecutive reset
            {"kind": "ok", "payload": bad_payload},  # abort 3 (topic 3)
            {"kind": "ok", "payload": bad_payload},  # abort 4 (topic 4)
            {"kind": "ok", "payload": _valid_quality_payload()},  # ok (topic 5) -> consecutive reset
            {"kind": "ok", "payload": bad_payload},  # abort 5 (topic 6)
            {"kind": "ok", "payload": bad_payload},  # abort 6 (topic 7) -> MAX_TOTAL_ABORTS!
        ]
    )
    cfg_tot = load_experiment_run_config(
        scenario="product_education_10m",
        method=ExperimentMethod.LANGGRAPH,
        provider="mock",
        model_config_path=DEFAULT_MOCK_MODEL_CONFIG_PATH,
        output_dir=tmp_path / "abort_6_total",
        max_turns=12,
        execution_mode=RuntimeExecutionMode.B1,
    )
    res_tot = run_experiment(
        cfg_tot,
        story_plan=plan_8t,
        custom_llm_provider=p_tot,
        custom_evidence_adapter=adapter_tot,
        fallback_candidates=(),
    )
    assert res_tot.termination_reason == RunTerminationReason.MAX_TOTAL_ABORTS
    assert res_tot.manifest["session_abort_summary"]["total_aborts"] == 6
    assert res_tot.manifest["session_abort_summary"]["consecutive_aborts"] == 2

    # 3. Quy tắc valid fallback ở lượt cuối: 2 abort liên tiếp (playback FAILED -> 0 FALLBACK_USED) rồi
    #    turn 2 (final turn) phát valid fallback (COMPLETED) phải reset consecutive_aborts=0.
    adapter_final, _, _ = _make_store_and_adapter()
    fb_valid = _make_honey_fallback(adapter_final, plan=plan_8t, cid="fb-final-ok")
    p_final = _ScriptedE04SessionProvider(
        steps=[
            {"kind": "ok", "payload": bad_payload},
            {"kind": "ok", "payload": bad_payload},
            {"kind": "ok", "payload": bad_payload},
        ]
    )
    cfg_final = load_experiment_run_config(
        scenario="product_education_10m",
        method=ExperimentMethod.LANGGRAPH,
        provider="mock",
        model_config_path=DEFAULT_MOCK_MODEL_CONFIG_PATH,
        output_dir=tmp_path / "final_valid_fb",
        max_turns=3,
        execution_mode=RuntimeExecutionMode.B1,
    )
    res_final = run_experiment(
        cfg_final,
        story_plan=plan_8t,
        custom_llm_provider=p_final,
        custom_evidence_adapter=adapter_final,
        fallback_candidates=[fb_valid],
        outcome_overrides={0: PlaybackOutcomeStatus.FAILED, 1: PlaybackOutcomeStatus.FAILED},
    )
    assert res_final.termination_reason == RunTerminationReason.MAX_TURNS_REACHED
    sum_final = res_final.manifest["session_abort_summary"]
    assert sum_final["total_aborts"] == 2
    assert sum_final["consecutive_aborts"] == 0
    assert sum_final["fallback_played_count"] == 1
    assert res_final.evidence.graph_traces[0].degradation_type != DegradationType.FALLBACK_USED
    assert res_final.evidence.graph_traces[1].degradation_type != DegradationType.FALLBACK_USED
    assert res_final.evidence.graph_traces[-1].degradation_type == DegradationType.FALLBACK_USED


def test_cross_session_worker_pool_ownership_and_executor_close_lifecycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`GBI-T06-03`: Đóng `E04ProviderCallExecutor` sau mỗi phiên (cả khi lỗi), giữ worker pool chung theo provider."""
    close_calls: list[str] = []
    orig_close = E04ProviderCallExecutor.close

    def _spied_close(self: E04ProviderCallExecutor) -> None:
        close_calls.append("closed")
        orig_close(self)

    monkeypatch.setattr(E04ProviderCallExecutor, "close", _spied_close)

    plan = _make_single_sku_e04_plan(two_topics=False, allow_replan=False)
    adapter_fatal, _, _ = _make_store_and_adapter()

    def _boom_hook(*_args: Any) -> None:
        raise RuntimeError("boom-during-pre-dispatch")

    cfg_fatal = load_experiment_run_config(
        scenario="product_education_10m",
        method=ExperimentMethod.LANGGRAPH,
        provider="mock",
        model_config_path=DEFAULT_MOCK_MODEL_CONFIG_PATH,
        output_dir=tmp_path / "fatal_close",
        max_turns=1,
        execution_mode=RuntimeExecutionMode.B1,
    )
    res_fatal = run_experiment(
        cfg_fatal,
        story_plan=plan,
        custom_llm_provider=_ScriptedE04SessionProvider([{"kind": "ok", "payload": _valid_origin_payload()}]),
        custom_evidence_adapter=adapter_fatal,
        fallback_candidates=(),
        pre_dispatch_hook=_boom_hook,
    )
    assert res_fatal.termination_reason == RunTerminationReason.FATAL_ERROR
    assert len(close_calls) == 1

    # Chứng minh worker bị treo ở Session A vẫn chiếm quota worker pool của provider ở Session B.
    release_evt = threading.Event()
    started_events = [threading.Event() for _ in range(DEFAULT_MAX_TOTAL_OUTSTANDING_WORKERS)]
    shared_provider = _ScriptedE04SessionProvider(
        steps=[
            {"kind": "block", "started_event": ev, "release_event": release_evt, "wait_timeout_sec": 3.0}
            for ev in started_events
        ]
        + [{"kind": "ok", "payload": _valid_origin_payload()}]
    )
    tiny_budget = TurnBudgetConfig(
        max_rewrite_retries=0,
        max_transient_retries=0,
        max_replans=0,
        max_logical_calls=1,
        compute_deadline_sec=0.80,
        hard_wall_clock_deadline_sec=0.90,
        fallback_verification_reserve_sec=0.05,
        min_call_timeout_sec=0.05,
    )
    try:
        adapter_a, _, _ = _make_store_and_adapter()
        cfg_a = load_experiment_run_config(
            scenario="product_education_10m",
            method=ExperimentMethod.LANGGRAPH,
            provider="mock",
            model_config_path=DEFAULT_MOCK_MODEL_CONFIG_PATH,
            output_dir=tmp_path / "sess_a_hang",
            max_turns=DEFAULT_MAX_TOTAL_OUTSTANDING_WORKERS,
            execution_mode=RuntimeExecutionMode.B1,
            turn_budget_config=tiny_budget,
        )
        run_experiment(
            cfg_a,
            story_plan=plan,
            custom_llm_provider=shared_provider,
            custom_evidence_adapter=adapter_a,
            fallback_candidates=(),
        )
        assert len(close_calls) == 2
        for ev in started_events:
            assert ev.wait(timeout=1.0)

        adapter_b, _, _ = _make_store_and_adapter()
        cfg_b = load_experiment_run_config(
            scenario="product_education_10m",
            method=ExperimentMethod.LANGGRAPH,
            provider="mock",
            model_config_path=DEFAULT_MOCK_MODEL_CONFIG_PATH,
            output_dir=tmp_path / "sess_b_blocked",
            max_turns=1,
            execution_mode=RuntimeExecutionMode.B1,
            turn_budget_config=tiny_budget,
        )
        res_b = run_experiment(
            cfg_b,
            story_plan=plan,
            custom_llm_provider=shared_provider,
            custom_evidence_adapter=adapter_b,
            fallback_candidates=(),
        )
        assert any("WORKER_POOL_BUDGET_EXHAUSTED" in err.message for err in res_b.evidence.errors)
    finally:
        release_evt.set()
        time.sleep(0.05)


def test_e04_default_fallbacks_pass_t04_qpg_for_all_e01_skus_and_play_cleanly(tmp_path: Path) -> None:
    """`BLOCKING-1`: Fallback mặc định E04 cho đủ 3 SKU E01 phải đạt T04 (`topic_independent=False`) và phát được."""
    from p06.guardrails.fallback_refresh import FallbackRefreshService

    e01_plan = load_e01_story_plan("product_education_10m")[0]
    adapter, _, _ = _make_store_and_adapter()
    bridge = P05TrustedEvidenceBridge(adapter)
    fb_svc = FallbackRefreshService()

    e04_fallbacks = session_runner_mod._build_e04_default_fallbacks_by_sku(
        story_plan=e01_plan,
        evidence_adapter=adapter,
        at_time=T_EVAL,
        session_epoch=1,
    )
    assert set(e04_fallbacks.keys()) == {"SKU-HONEY-01", "SKU-TEA-02", "SKU-MACADAMIA-03"}
    for sku_id, cands in e04_fallbacks.items():
        assert len(cands) >= 1, f"Thiếu E04 default fallback cho {sku_id}"
        snap = bridge.acquire_coherent_sku_snapshot(
            e01_plan.tenant_id,
            sku_id,
            at_time=T_EVAL,
            catalog_sku_ids=e01_plan.pinned_sku_ids,
        )
        for cand in cands:
            bound = fb_svc.capture_baseline(
                cand,
                snapshot=snap,
                story_plan=e01_plan,
                verifier=adapter,
                evaluation_time=T_EVAL,
            )
            outcome = fb_svc.select_or_refresh_fallback(
                (bound,),
                fresh_snapshot=snap,
                story_plan=e01_plan,
                verifier=adapter,
                evaluation_time=T_EVAL,
                evidence_bridge=bridge,
                topic_independent_turn_authorized=False,
            )
            assert outcome.status == "VERIFIED_DIRECT", f"{sku_id}: {outcome.failure_reasons}"

    # Tích hợp E2E qua run_experiment với fallback_candidates=None: khi cạn retry 503 phải phát fallback mặc định E04.
    plan_single = _make_single_sku_e04_plan(two_topics=False, allow_replan=False)
    adapter_run, _, _ = _make_store_and_adapter()
    provider_503 = _ScriptedE04SessionProvider(
        steps=[{"kind": "503"}, {"kind": "503"}],
        uses_http=False,
    )
    cfg = load_experiment_run_config(
        scenario="product_education_10m",
        method=ExperimentMethod.LANGGRAPH,
        provider="mock",
        model_config_path=DEFAULT_MOCK_MODEL_CONFIG_PATH,
        output_dir=tmp_path / "e04_default_fb_run",
        max_turns=1,
        execution_mode=RuntimeExecutionMode.C1,
    )
    res = run_experiment(
        cfg,
        story_plan=plan_single,
        custom_llm_provider=provider_503,
        custom_evidence_adapter=adapter_run,
        fallback_candidates=None,
    )
    assert res.manifest["session_abort_summary"]["fallback_played_count"] == 1
    assert len(res.evidence.transcript) == 1
    assert res.evidence.transcript[0].is_fallback is True
    assert res.evidence.graph_traces[0].degradation_type == DegradationType.FALLBACK_USED


def test_non_clean_should_terminate_accounts_abort_and_never_early_completes(tmp_path: Path) -> None:
    """`BLOCKING-2`: `should_terminate` non-clean (`SKU_INELIGIBLE`) phải tính abort và cấm trả `EARLY_COMPLETION`."""
    plan = _make_single_sku_e04_plan(two_topics=False, allow_replan=True)
    adapter, store, p05_schemas = _make_store_and_adapter()
    non_verified_ocop = next(s for s in p05_schemas.OcopStatus if s.value != "VERIFIED")
    store.update_ocop_status(SKU_HONEY, non_verified_ocop)

    cfg = load_experiment_run_config(
        scenario="product_education_10m",
        method=ExperimentMethod.LANGGRAPH,
        provider="mock",
        model_config_path=DEFAULT_MOCK_MODEL_CONFIG_PATH,
        output_dir=tmp_path / "non_clean_term",
        max_turns=4,
        execution_mode=RuntimeExecutionMode.C1,
    )
    res = run_experiment(
        cfg,
        story_plan=plan,
        custom_llm_provider=_ScriptedE04SessionProvider(steps=[], uses_http=False),
        custom_evidence_adapter=adapter,
        fallback_candidates=(),
    )
    assert res.termination_reason != RunTerminationReason.EARLY_COMPLETION
    assert res.termination_reason in {
        RunTerminationReason.CONTENT_EXHAUSTED,
        RunTerminationReason.MAX_CONSECUTIVE_ABORTS,
    }
    summary = res.manifest["session_abort_summary"]
    assert summary["clean_exhausted_skus"] == 0
    assert summary["total_aborts"] >= 1
    assert summary["consecutive_logic_aborts"] >= 1
    assert res.evidence.graph_traces[0].degradation_type != DegradationType.NONE


def test_mixed_logic_infra_aborts_isolated_and_conflicting_threshold_config_rejected(
    tmp_path: Path,
) -> None:
    """`BLOCKING-3`: Bộ đếm logic/infra cô lập hoàn toàn và cấm lệch `max_consecutive_aborts` vs `session_abort_thresholds`."""
    plan = _make_single_sku_e04_plan(two_topics=False, allow_replan=False)
    topics = [
        StoryTopic(
            topic_id=f"topic-mix-{i:02d}",
            title=f"Chủ đề hỗn hợp {i}",
            sku_id=SKU_HONEY,
            is_mandatory=True,
            fact_refs=["ev-e01-honey-origin" if i % 2 == 0 else "ev-e01-honey-quality"],
            allowed_claim_ids=["clm-e01-honey-allowed-01"],
            talking_points=["Mật ong hoa cà phê Cư M'gar Đắk Lắk tự nhiên"],
        )
        for i in range(6)
    ]
    plan_6 = plan.model_copy(
        update={
            "plan_id": "plan-b5-mix-6",
            "arcs": [
                StoryArc(
                    arc_id="arc-mix-6",
                    position=1,
                    title="Hỗn hợp logic/infra",
                    sku_id=SKU_HONEY,
                    target_duration_sec=240,
                    topics=topics,
                )
            ],
        }
    )
    bad_payload = _valid_origin_payload(
        "Mật ong hoa cà phê Cư M'gar cam kết chữa khỏi hoàn toàn bệnh tiểu đường."
    )
    provider = _ScriptedE04SessionProvider(
        steps=[
            {"kind": "ok", "payload": bad_payload},
            {"kind": "ok", "payload": bad_payload},
            {"kind": "503"},
            {"kind": "ok", "payload": bad_payload},
            {"kind": "ok", "payload": bad_payload},
        ],
        uses_http=False,
    )
    adapter, _, _ = _make_store_and_adapter()
    cfg = load_experiment_run_config(
        scenario="product_education_10m",
        method=ExperimentMethod.LANGGRAPH,
        provider="mock",
        model_config_path=DEFAULT_MOCK_MODEL_CONFIG_PATH,
        output_dir=tmp_path / "mixed_aborts",
        max_turns=5,
        execution_mode=RuntimeExecutionMode.B1,
    )
    res = run_experiment(
        cfg,
        story_plan=plan_6,
        custom_llm_provider=provider,
        custom_evidence_adapter=adapter,
        fallback_candidates=(),
    )
    assert res.termination_reason == RunTerminationReason.MAX_TURNS_REACHED
    summary = res.manifest["session_abort_summary"]
    assert summary["total_aborts"] == 5
    assert summary["consecutive_logic_aborts"] == 2
    assert summary["consecutive_infra_aborts"] == 0

    with pytest.raises(ValueError, match="max_consecutive_aborts"):
        load_experiment_run_config(
            scenario="product_education_10m",
            method=ExperimentMethod.LANGGRAPH,
            provider="mock",
            model_config_path=DEFAULT_MOCK_MODEL_CONFIG_PATH,
            output_dir=tmp_path / "conflict_cfg",
            max_consecutive_aborts=4,
            session_abort_thresholds=SessionAbortThresholds(
                max_consecutive_logic_aborts=3,
                max_consecutive_infra_aborts=3,
                max_total_session_aborts=6,
            ),
            execution_mode=RuntimeExecutionMode.B1,
        )

    matched_cfg = load_experiment_run_config(
        scenario="product_education_10m",
        method=ExperimentMethod.LANGGRAPH,
        provider="mock",
        model_config_path=DEFAULT_MOCK_MODEL_CONFIG_PATH,
        output_dir=tmp_path / "override_cfg",
        max_consecutive_aborts=4,
        execution_mode=RuntimeExecutionMode.B1,
    )
    resolved = resolve_session_abort_thresholds(matched_cfg)
    assert resolved.max_consecutive_logic_aborts == 4

    # Truyền session_abort_thresholds (logic=2 != 3) mà không truyền max_consecutive_aborts phải tự đồng bộ & hợp lệ;
    # đồng thời chạm ngưỡng ở đúng lượt max_turns=2 phải trả MAX_CONSECUTIVE_ABORTS (không bị che bởi MAX_TURNS_REACHED).
    custom_thresh_cfg = load_experiment_run_config(
        scenario="product_education_10m",
        method=ExperimentMethod.LANGGRAPH,
        provider="mock",
        model_config_path=DEFAULT_MOCK_MODEL_CONFIG_PATH,
        output_dir=tmp_path / "custom_thresh_exact_turns",
        max_turns=2,
        session_abort_thresholds=SessionAbortThresholds(
            max_consecutive_logic_aborts=2,
            max_consecutive_infra_aborts=3,
            max_total_session_aborts=6,
        ),
        execution_mode=RuntimeExecutionMode.B1,
    )
    assert custom_thresh_cfg.max_consecutive_aborts == 2
    assert resolve_session_abort_thresholds(custom_thresh_cfg).max_consecutive_logic_aborts == 2

    adapter_exact, _, _ = _make_store_and_adapter()
    res_exact = run_experiment(
        custom_thresh_cfg,
        story_plan=plan_6,
        custom_llm_provider=_ScriptedE04SessionProvider(
            steps=[{"kind": "ok", "payload": bad_payload}, {"kind": "ok", "payload": bad_payload}],
            uses_http=False,
        ),
        custom_evidence_adapter=adapter_exact,
        fallback_candidates=(),
    )
    assert res_exact.termination_reason == RunTerminationReason.MAX_CONSECUTIVE_ABORTS
    assert res_exact.manifest["simulator_assumptions"]["max_consecutive_aborts"] == 2
    assert res_exact.manifest["session_abort_thresholds"]["max_consecutive_logic_aborts"] == 2


def test_transient_retry_recovery_records_transient_recovered_degradation_type(
    tmp_path: Path,
) -> None:
    """`MAJOR-2`: Sau `503 -> transient_retry -> VERIFIED_READY -> Playback ACK`, trace phải ghi `TRANSIENT_RECOVERED`."""
    plan = _make_single_sku_e04_plan(two_topics=False, allow_replan=False)
    adapter, _, _ = _make_store_and_adapter()
    provider = _ScriptedE04SessionProvider(
        steps=[
            {"kind": "503"},
            {"kind": "ok", "payload": _valid_origin_payload()},
        ],
        uses_http=False,
    )
    cfg = load_experiment_run_config(
        scenario="product_education_10m",
        method=ExperimentMethod.LANGGRAPH,
        provider="mock",
        model_config_path=DEFAULT_MOCK_MODEL_CONFIG_PATH,
        output_dir=tmp_path / "transient_recovered",
        max_turns=1,
        execution_mode=RuntimeExecutionMode.C1,
    )
    res = run_experiment(
        cfg,
        story_plan=plan,
        custom_llm_provider=provider,
        custom_evidence_adapter=adapter,
        fallback_candidates=(),
    )
    assert len(res.evidence.transcript) == 1
    assert len(res.evidence.graph_traces) == 1
    assert res.evidence.graph_traces[0].degradation_type == DegradationType.TRANSIENT_RECOVERED
    assert res.evidence.graph_traces[0].transient_retries_used == 1

