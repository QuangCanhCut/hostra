"""Kiểm thử tích hợp nền tảng chéo luồng `B1 + B2` (`E04-T06` Phase B-I — `FI-01..FI-10`).

1. File này giải quyết vấn đề gì?
   Xác minh sự phối hợp chuẩn xác giữa luồng thực thi/ngân sách (`B1`: `TurnBudgetManager`,
   `SessionBudgetCoordinator`, `E04ProviderCallExecutor`, `CR-T06-03`) và luồng tri thức/phục hồi/
   fallback (`B2`: `P05TrustedEvidenceBridge`, `E04RecoveryStateManager`, `FallbackRefreshService`)
   cùng toàn bộ hợp đồng T03/T04/T05 trước khi mở khóa tích hợp đồ thị ở Phase B-II.
2. Trách nhiệm chính của module là gì?
   Thực thi 10 kịch bản tích hợp nền tảng bắt buộc `FI-01..FI-10` cộng với kiểm thử nhập vòng
   đa thứ tự qua subprocess và `check_call_admission` chỉ-đọc (`T-1`).
3. Module này liên kết với các thành phần nào?
   Kiểm thử `p06.agent.e04`, `p06.providers`, `p06.adapters`, `p06.guardrails`,
   `p06.planning.bounded_replanner`, và `p06.simulation.playback_harness`.
4. Input và output chính là gì?
   Input là `StoryPlan`, `VersionedKnowledgeStore`, `MockLLMProvider`/stub chặn luồng,
   `SimulatedPlaybackHarness`/`MockPlaybackAckBus` và `FakeClock`;
   Output là kết quả `pytest` tất định 100% offline.
5. Có những constraints hoặc invariants quan trọng nào?
   - Tuyệt đối không tạo đồ thị thay thế giả lập `B3`, không gọi mạng thật, luôn dọn sạch
     mọi thread qua `finally: release.set()`.
   - Bảo toàn ranh giới thẩm quyền (`I-E04-01..12`): không hàm nền tảng nào tự duyệt plan,
     tự cấp `VERIFIED`, tự đổi `active_sku_id`, tự đánh dấu topic hoàn tất hay phát lệnh live.
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict

from p06.adapters import (
    AckApplyStatus,
    P05KnowledgeAdapter,
    P05TrustedEvidenceBridge,
)
from p06.adapters.mocks.playback_bus import MockPlaybackAckBus
from p06.adapters.p05_knowledge_adapter import _load_p05_modules
from p06.agent.e04 import (
    E04CallerTimeoutError,
    E04ExecutionRejectedError,
    E04ProviderCallExecutor,
    E04RecoveryStateManager,
    E04SessionRecoveryState,
    ScopedAttemptIdentity,
    SessionBudgetConfig,
    SessionBudgetCoordinator,
    TurnBudgetManager,
    WorkerPoolBudget,
    compute_full_e04_story_plan_sha256,
)
from p06.guardrails import (
    ConflictDetectionScope,
    EvidenceConflictDetector,
    FallbackRefreshService,
    ProhibitedTopicGuard,
    QualifierPreservationGuard,
    SafeFallbackSelector,
    compute_candidate_content_hash,
)
from p06.guardrails.prohibited_topic_guard import CurrentPolicyContext
from p06.planning.blocked_topic_registry import TopicBlockRequest
from p06.planning.bounded_replanner import ReplanTransitionAccountingIntent
from p06.providers.base import (
    GenerationRequest,
    GenerationResult,
    LLMProvider,
    ProviderCapabilities,
    ProviderConfigError,
    ProviderExecutionConfig,
    ProviderExecutionControl,
    ProviderTelemetry,
    ProviderTier,
    ProviderTransportError,
    TokenUsageSource,
    TransportDispatchState,
)
from p06.providers.mock_provider import MockBehavior, MockLLMProvider, MockResponseStep
from p06.schemas import (
    BlockKey,
    CandidateOrigin,
    CandidateVerificationStatus,
    CoverageMode,
    PlaybackOutcomeStatus,
    ProposedResponseCoverage,
    ReplanFlexibilityPolicy,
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
from p06.simulation.playback_harness import SimulatedPlaybackHarness
from p06.simulation.virtual_clock import VirtualClock

P06_ROOT: Path = Path(__file__).resolve().parents[3]
E01_SEED_PATH: Path = P06_ROOT / "data" / "products" / "e01_verified_skus.json"
P05_DIR: Path = P06_ROOT.parent / "knowledge-verification"

TENANT_A = "tenant-p06-poc-01"
SESSION_A = "sess-fi-01"
PLAN_A = "plan-fi-01"
SKU_HONEY = "SKU-HONEY-01"
SKU_TEA = "SKU-TEA-02"
T_APPROVED = datetime(2026, 11, 27, 9, 0, tzinfo=timezone.utc)
T_EVAL = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)


class _DummyOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    sku_id: str
    pitch_text: str


class _FakeClock:
    def __init__(self, initial: float = 100.0) -> None:
        self._now = initial

    def __call__(self) -> float:
        return self._now

    def advance(self, sec: float) -> None:
        self._now += sec

    def sleep(self, sec: float) -> None:
        if sec > 0.0:
            self._now += sec


class _PacingBlockedHttpProvider(LLMProvider):
    """Provider HTTP giả lập kiểm soát bước pacing và sự kiện chặn để test FI-02/FI-03."""

    def __init__(
        self,
        *,
        entered_event: threading.Event,
        release_event: threading.Event,
        uses_http: bool = True,
    ) -> None:
        self._entered = entered_event
        self._release = release_event
        self._uses_http = uses_http
        self.transport_called = False

    @property
    def provider_name(self) -> str:
        return "gemini"

    @property
    def model_id(self) -> str:
        return "gemini-stub-e04"

    @property
    def tier(self) -> ProviderTier:
        return ProviderTier.FORMAL_EXPERIMENT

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
        return 0.0

    def generate_structured(
        self,
        request: GenerationRequest,
        output_schema: type[_DummyOutput],
    ) -> GenerationResult[_DummyOutput]:
        raise AssertionError("Không được gọi đường legacy trong bài test E04.")

    def generate_structured_e04(
        self,
        request: GenerationRequest,
        output_schema: type[_DummyOutput],
        *,
        execution_config: ProviderExecutionConfig,
        execution_control: ProviderExecutionControl,
    ) -> GenerationResult[_DummyOutput]:
        self._entered.set()
        self._release.wait(timeout=5.0)
        if not execution_control.fence.try_commit_dispatch():
            from p06.providers.base import ProviderAttemptFencedError

            raise ProviderAttemptFencedError(
                "Đã bị fence trong lúc pacing trước khi chạm transport.",
                dispatch_state=TransportDispatchState.NOT_DISPATCHED_CONFIRMED,
                attempt_id=execution_config.attempt_id,
            )
        self.transport_called = True
        if execution_control.on_dispatch_committed is not None:
            execution_control.on_dispatch_committed()
        parsed = output_schema(sku_id=SKU_HONEY, pitch_text="Mật ong hoa cà phê 159.000đ.")
        return GenerationResult(
            parsed_output=parsed,
            raw_text='{"sku_id": "SKU-HONEY-01", "pitch_text": "Mật ong hoa cà phê 159.000đ."}',
            telemetry=ProviderTelemetry(
                provider_name=self.provider_name,
                model_id=self.model_id,
                tier=self.tier,
                latency_ms=10.0,
                is_simulated_metric=False,
                token_usage_source=TokenUsageSource.UNAVAILABLE,
                finish_reason="STOP",
                raw_response_valid=True,
                prompt_version=request.prompt_version,
                call_seq_id=execution_config.call_seq_id,
                pacing_sleep_ms=5.0,
                provider_call_excluding_pacing_ms=5.0,
                is_injected_fault=False,
                is_actual_http_request=True,
                late_result_discarded=execution_control.fence.is_fenced,
                call_role=execution_config.call_role,
            ),
        )


def _make_request(req_id: str = "req-fi-01") -> GenerationRequest:
    return GenerationRequest(
        request_id=req_id,
        system_prompt="Giới thiệu trung thực sản phẩm OCOP.",
        user_prompt="Hãy giới thiệu SKU-HONEY-01.",
        prompt_version="v0.2.1",
        data_classification="SYNTHETIC",
    )


def _make_approved_plan(*, allow_replan: bool = True, plan_revision: int = 1) -> StoryPlan:
    policy = (
        ReplanFlexibilityPolicy(
            allow_tactical_replan=True,
            allow_reorder_within_arc=True,
            allow_cross_arc_same_sku=True,
            max_replans_per_turn=2,
        )
        if allow_replan
        else ReplanFlexibilityPolicy()
    )
    t1 = StoryTopic(
        topic_id="topic-honey-intro",
        title="Giới thiệu mật ong",
        sku_id=SKU_HONEY,
        is_mandatory=True,
        fact_refs=["ev-e01-honey-shipping"],
        allowed_claim_ids=[],
        talking_points=["Mật ong hoa cà phê Đắk Lắk"],
    )
    t2 = StoryTopic(
        topic_id="topic-honey-usage",
        title="Hướng dẫn bảo quản mật ong",
        sku_id=SKU_HONEY,
        is_mandatory=False,
        fact_refs=["ev-e01-honey-shipping"],
        allowed_claim_ids=[],
        talking_points=["Đậy kín nắp sau khi dùng"],
    )
    arc = StoryArc(
        arc_id="arc-honey-01",
        position=1,
        title="Mật ong hoa cà phê Đắk Lắk",
        sku_id=SKU_HONEY,
        target_duration_sec=120,
        topics=[t1, t2],
    )
    return StoryPlan(
        plan_id=PLAN_A,
        tenant_id=TENANT_A,
        session_id=SESSION_A,
        plan_revision=plan_revision,
        approval_status=StoryPlanApprovalStatus.APPROVED,
        approved_by="owner-fi-01",
        approved_at=T_APPROVED,
        session_goal="Giới thiệu mật ong hoa cà phê đúng quy cách và giá.",
        pinned_sku_ids=[SKU_HONEY, SKU_TEA],
        mandatory_messages=[],
        prohibited_topics=[],
        knowledge_versions_by_sku={SKU_HONEY: 1, SKU_TEA: 1},
        arcs=[arc],
        is_synthetic=True,
        replan_policy=policy,
    )


def _make_bridge_and_store() -> tuple[P05TrustedEvidenceBridge, P05KnowledgeAdapter, Any, Any]:
    p05_schemas, p05_gate = _load_p05_modules(P05_DIR)
    store = p05_gate.VersionedKnowledgeStore.from_seed_file(E01_SEED_PATH).clone()
    adapter = P05KnowledgeAdapter(store=store, p05_dir=P05_DIR)
    bridge = P05TrustedEvidenceBridge(adapter)
    return bridge, adapter, store, p05_schemas


def _make_fallback_candidate(
    snapshot: Any,
    *,
    candidate_id: str = "fb-fi-01",
    text: str = (
        "Mật ong hoa cà phê Đắk Lắk chai thủy tinh 500ml giá niêm yết 159.000đ, "
        "khai thác chính vụ tại Cư M'gar."
    ),
    stated_price_vnd: int | None = None,
    use_snapshot_price: bool = True,
) -> SpeechCandidate:
    resolved_price = snapshot.view.price_vnd if use_snapshot_price else stated_price_vnd
    binding = snapshot.view.to_version_binding(
        cited_evidence_ids=["ev-e01-honey-origin"],
        stated_price_vnd=resolved_price,
        mentions_ocop=False,
    )
    return SpeechCandidate(
        candidate_id=candidate_id,
        tenant_id=TENANT_A,
        session_id=SESSION_A,
        session_epoch=1,
        origin=CandidateOrigin.PREAPPROVED_FALLBACK,
        scope_mode=TargetScopeMode.SINGLE_SKU,
        sku_refs=[SKU_HONEY],
        sku_bindings=[binding],
        session_rights_version=1,
        intent="FALLBACK_SAFE_INFO",
        text=text,
        estimated_duration_sec=5.0,
        proposed_coverage=ProposedResponseCoverage(
            covered_topic_ids=[],
            covered_intents=["Thông tin sản phẩm an toàn"],
            coverage_mode=CoverageMode.FULL,
            is_authoritative=False,
        ),
        verification_status=CandidateVerificationStatus.DRAFT,
    )


# ---------------------------------------------------------------------------
# FI-01..FI-04: Stream B1 Cross-Component Execution, Concurrency & Tactical Admission
# ---------------------------------------------------------------------------


def test_fi01_exactly_once_execution_and_read_only_t1_check() -> None:
    """FI-01: Kết nối TurnBudgetManager + SessionBudgetCoordinator + Executor + MockLLMProvider E04."""
    clock = _FakeClock()
    sess = SessionBudgetCoordinator(
        SessionBudgetConfig(max_logical_calls=4, max_actual_http_requests=2)
    )
    turn_mgr = TurnBudgetManager(
        TurnBudgetConfig.c1_research_default(),
        approved_replan_policy=_make_approved_plan().replan_policy,
        session_coordinator=sess,
        tenant_id=TENANT_A,
        session_id=SESSION_A,
        plan_id=PLAN_A,
        turn_id="turn-fi-01",
        monotonic_clock=clock,
        sleep_fn=clock.sleep,
    )

    # T-1 read-only check sau khi clock tiến không làm đổi bộ đếm committed hay _last_mark_ts.
    clock.advance(0.1)
    ro = turn_mgr.check_call_admission(CallRole.INITIAL_DRAFT, requires_http=False)
    assert ro.admitted is True
    assert ro.reason_code == "READ_ONLY_ADMITTED"
    assert turn_mgr.state.logical_calls_used == 0
    assert sess.snapshot().logical_calls_accounted == 0
    assert turn_mgr._wall_elapsed_ms == 0.0
    assert turn_mgr._compute_elapsed_ms == 0.0
    assert turn_mgr.snapshot().wall_elapsed_ms == pytest.approx(100.0)

    provider = MockLLMProvider(
        response_sequence=[
            MockResponseStep(
                behavior=MockBehavior.VALID_JSON,
                payload={"sku_id": SKU_HONEY, "pitch_text": "Mật ong nguyên chất 159.000đ."},
                latency_ms=12.0,
                is_injected_fault=False,
            ),
            MockResponseStep(
                behavior=MockBehavior.PROVIDER_FAILURE,
                error_message="HTTP 503 injected",
                is_injected_fault=True,
            ),
            MockResponseStep(
                behavior=MockBehavior.VALID_JSON,
                payload={"sku_id": SKU_HONEY, "pitch_text": "Mật ong 500g nguyên chất."},
                latency_ms=8.0,
                is_injected_fault=False,
            ),
        ]
    )

    with E04ProviderCallExecutor(session_coordinator=sess, monotonic_clock=clock, sleep_fn=clock.sleep) as exe:
        res1 = exe.execute_call(
            provider=provider,
            request=_make_request("req-1"),
            output_schema=_DummyOutput,
            budget_manager=turn_mgr,
            call_role=CallRole.INITIAL_DRAFT,
        )
        assert res1.telemetry.is_actual_http_request is False
        assert res1.telemetry.call_role == CallRole.INITIAL_DRAFT

        with pytest.raises(ProviderTransportError, match="HTTP 503 injected"):
            exe.execute_call(
                provider=provider,
                request=_make_request("req-2"),
                output_schema=_DummyOutput,
                budget_manager=turn_mgr,
                call_role=CallRole.BOUNDED_REWRITE,
            )

        res3 = exe.execute_call(
            provider=provider,
            request=_make_request("req-3"),
            output_schema=_DummyOutput,
            budget_manager=turn_mgr,
            call_role=CallRole.TRANSIENT_RETRY,
        )
        assert res3.parsed_output.sku_id == SKU_HONEY

    t_state = turn_mgr.state
    assert t_state.initial_draft_calls == 1
    assert t_state.rewrite_retries_used == 1
    assert t_state.transient_retries_used == 1
    assert t_state.logical_calls_used == 3

    s_snap = sess.snapshot()
    assert s_snap.logical_calls_committed == 3
    assert s_snap.logical_reservations_pending == 0
    assert s_snap.actual_http_confirmed == 0
    assert s_snap.http_quota_used_conservative == 0


def test_fi02_concurrent_final_session_slot_race() -> None:
    """FI-02: Hai luồng tranh chấp slot session cuối cùng -> chỉ đúng 1 luồng được commit."""
    sess = SessionBudgetCoordinator(
        SessionBudgetConfig(max_logical_calls=1, max_actual_http_requests=1)
    )
    entered = threading.Event()
    release = threading.Event()
    provider = _PacingBlockedHttpProvider(entered_event=entered, release_event=release, uses_http=True)
    pool_budget = WorkerPoolBudget(max_total_outstanding_workers=4)

    mgr1 = TurnBudgetManager(
        TurnBudgetConfig.c1_research_default(),
        session_coordinator=sess,
        tenant_id=TENANT_A,
        session_id=SESSION_A,
        plan_id=PLAN_A,
        turn_id="turn-race-1",
    )
    mgr2 = TurnBudgetManager(
        TurnBudgetConfig.c1_research_default(),
        session_coordinator=sess,
        tenant_id=TENANT_A,
        session_id=SESSION_A,
        plan_id=PLAN_A,
        turn_id="turn-race-2",
    )

    outcomes: list[str] = []
    out_lock = threading.Lock()
    barrier = threading.Barrier(2)

    def _run_worker(mgr: TurnBudgetManager, req_id: str) -> None:
        with E04ProviderCallExecutor(
            worker_pool_budget=pool_budget,
            session_coordinator=sess,
        ) as exe:
            barrier.wait(timeout=3.0)
            try:
                exe.execute_call(
                    provider=provider,
                    request=_make_request(req_id),
                    output_schema=_DummyOutput,
                    budget_manager=mgr,
                    call_role=CallRole.INITIAL_DRAFT,
                )
                with out_lock:
                    outcomes.append("OK")
            except E04ExecutionRejectedError as exc:
                with out_lock:
                    outcomes.append(f"REJECTED:{exc.reason_code}")

    t1 = threading.Thread(target=_run_worker, args=(mgr1, "req-r1"))
    t2 = threading.Thread(target=_run_worker, args=(mgr2, "req-r2"))
    t1.start()
    t2.start()
    try:
        assert entered.wait(timeout=3.0)
        release.set()
        t1.join(timeout=3.0)
        t2.join(timeout=3.0)
    finally:
        release.set()
        t1.join(timeout=1.0)
        t2.join(timeout=1.0)

    assert sorted(outcomes) == ["OK", "REJECTED:SESSION_LOGICAL_BUDGET_EXHAUSTED"]
    assert mgr1.state.logical_calls_used + mgr2.state.logical_calls_used == 1
    assert sess.snapshot().logical_calls_committed == 1
    assert sess.snapshot().actual_http_confirmed == 1


def test_fi03_fenced_during_pacing_never_reaches_transport() -> None:
    """FI-03: Bị fence khi đang pacing -> worker tỉnh dậy không chạm transport và HTTP confirmed = 0."""
    entered = threading.Event()
    release = threading.Event()
    provider = _PacingBlockedHttpProvider(entered_event=entered, release_event=release, uses_http=True)
    sess = SessionBudgetCoordinator(
        SessionBudgetConfig(max_logical_calls=2, max_actual_http_requests=1)
    )
    clock = _FakeClock()
    turn_mgr = TurnBudgetManager(
        TurnBudgetConfig.c1_research_default(),
        session_coordinator=sess,
        tenant_id=TENANT_A,
        session_id=SESSION_A,
        plan_id=PLAN_A,
        turn_id="turn-fi-03",
        monotonic_clock=clock,
        sleep_fn=clock.sleep,
    )
    pool_budget = WorkerPoolBudget(max_total_outstanding_workers=2)
    late_done = threading.Event()
    late_states: list[TransportDispatchState] = []

    def _on_late(ds: TransportDispatchState, exc: BaseException | None) -> None:
        late_states.append(ds)
        late_done.set()

    exe = E04ProviderCallExecutor(
        worker_pool_budget=pool_budget,
        session_coordinator=sess,
        monotonic_clock=clock,
        sleep_fn=clock.sleep,
    )
    try:
        with pytest.raises(E04CallerTimeoutError) as exc_info:
            exe.execute_call(
                provider=provider,
                request=_make_request("req-fence-pacing"),
                output_schema=_DummyOutput,
                budget_manager=turn_mgr,
                call_role=CallRole.INITIAL_DRAFT,
                provider_timeout_sec=0.05,
                on_late_reconciliation=_on_late,
            )
        assert exc_info.value.dispatch_state == TransportDispatchState.NOT_DISPATCHED_CONFIRMED
        assert entered.is_set()
        release.set()
        assert late_done.wait(timeout=3.0)
    finally:
        release.set()
        exe.close(wait=False)

    assert provider.transport_called is False
    assert late_states == [TransportDispatchState.NOT_DISPATCHED_CONFIRMED]
    snap = sess.snapshot()
    assert snap.logical_calls_committed == 1
    assert snap.actual_http_confirmed == 0
    assert snap.http_quota_used_conservative == 0
    assert pool_budget.unresolved_hung_workers == 0


def test_fi04_tactical_prospective_admission_and_intent_replay_conflict() -> None:
    """FI-04: Tích hợp ReplanTransitionAccountingIntent với prospective admission, replay và conflict."""
    turn_mgr = TurnBudgetManager(
        TurnBudgetConfig.c1_research_default(),
        approved_replan_policy=_make_approved_plan(allow_replan=True).replan_policy,
        tenant_id=TENANT_A,
        session_id=SESSION_A,
        plan_id=PLAN_A,
        plan_revision=1,
        turn_id="turn-fi-04",
    )
    t_init = turn_mgr.reserve_call(CallRole.INITIAL_DRAFT)
    assert t_init.admitted and t_init.ticket is not None
    turn_mgr.commit_logical_call(t_init.ticket)
    turn_mgr.record_call_outcome(t_init.ticket, call_wall_elapsed_ms=20.0)

    # Trước khi tiêu thụ R, REPLAN_DRAFT thông thường bị từ chối.
    assert turn_mgr.check_call_admission(CallRole.REPLAN_DRAFT).admitted is False

    intent = ReplanTransitionAccountingIntent(
        transition_id="tr-001",
        from_topic_id="topic-honey-intro",
        to_topic_id="topic-honey-usage",
        consume_replan_credit=True,
        already_accounted=False,
        idempotency_key="turn-fi-04:tr-001:step1",
    )
    prosp = turn_mgr.check_prospective_replan_admission(
        intent,
        tenant_id=TENANT_A,
        session_id=SESSION_A,
        plan_id=PLAN_A,
        plan_revision=1,
    )
    assert prosp.admitted is True
    assert turn_mgr.state.replans_used == 0  # Không đột biến trước apply

    st_after = turn_mgr.apply_replan_intent(
        intent,
        tenant_id=TENANT_A,
        session_id=SESSION_A,
        plan_id=PLAN_A,
        plan_revision=1,
    )
    assert st_after.replans_used == 1

    # Replay giống hệt phải idempotent (không tăng R lần 2).
    st_replay = turn_mgr.apply_replan_intent(
        intent,
        tenant_id=TENANT_A,
        session_id=SESSION_A,
        plan_id=PLAN_A,
        plan_revision=1,
    )
    assert st_replay.replans_used == 1

    # Xung đột idempotency_key cho cùng transition_id phải fail-closed.
    conflict_intent = ReplanTransitionAccountingIntent(
        transition_id="tr-001",
        from_topic_id="topic-honey-intro",
        to_topic_id="topic-honey-usage",
        consume_replan_credit=True,
        already_accounted=False,
        idempotency_key="turn-fi-04:tr-001:DIFFERENT",
    )
    with pytest.raises(ValueError):
        turn_mgr.apply_replan_intent(conflict_intent)

    # Sau khi commit R, REPLAN_DRAFT mới được phép cấp.
    replan_draft = turn_mgr.reserve_call(CallRole.REPLAN_DRAFT)
    assert replan_draft.admitted is True and replan_draft.ticket is not None
    turn_mgr.commit_logical_call(replan_draft.ticket)
    assert turn_mgr.state.replan_draft_calls == 1
    assert turn_mgr.state.logical_calls_used == 2


# ---------------------------------------------------------------------------
# FI-05..FI-10: Stream B2 Trusted Evidence, Recovery, Fallback Refresh & Isolation
# ---------------------------------------------------------------------------


def test_fi05_trusted_evidence_producer_feeds_t03_and_t04() -> None:
    """FI-05: Đầu ra P05TrustedEvidenceBridge nuôi trực tiếp T03 Detector và T04 PTG/QPG."""
    bridge, _, _, _ = _make_bridge_and_store()
    plan = _make_approved_plan()
    snap = bridge.acquire_coherent_sku_snapshot(
        TENANT_A,
        SKU_HONEY,
        at_time=T_EVAL,
        catalog_sku_ids=[SKU_HONEY, SKU_TEA],
    )

    detector = EvidenceConflictDetector()
    prepared_t03 = detector.prepare_evidence(
        snap.conflict_input,
        evaluation_time=T_EVAL,
        catalog_entities=snap.catalog_entities,
    )
    outcome_t03 = detector.detect_with_diagnostics(
        prepared_t03,
        scope=ConflictDetectionScope(
            tenant_id=TENANT_A,
            session_id=SESSION_A,
            plan_id=PLAN_A,
            sku_id=SKU_HONEY,
            plan_revision=1,
            session_epoch=1,
            topic_id="topic-honey-intro",
        ),
        current_context=snap.to_current_evidence_context(
            evaluation_time=T_EVAL,
            plan_revision=1,
            session_epoch=1,
        ),
        topic=plan.arcs[0].topics[0],
    )
    assert outcome_t03.report.overall_status.value == "NO_CONFLICT"

    ptg = ProhibitedTopicGuard()
    policy_ctx = ptg.prepare_policy_context(
        story_plan=plan,
        sku_evidence_inputs=[snap.conflict_input],
        evaluation_time=T_EVAL,
        catalog_entities=snap.catalog_entities,
        session_epoch=1,
    )
    topic_check = ptg.check_topic(
        plan.arcs[0].topics[0],
        policy_context=policy_ctx,
        current_context=CurrentPolicyContext.from_sources(
            story_plan=plan,
            sku_evidence_inputs=[snap.conflict_input],
            evaluation_time=T_EVAL,
            catalog_entities=snap.catalog_entities,
            session_epoch=1,
        ),
    )
    assert topic_check.passed is True

    qpg = QualifierPreservationGuard()
    prep_qpg = qpg.prepare_requirements(
        story_plan=plan,
        sku_evidence_inputs=[snap.conflict_input],
        evaluation_time=T_EVAL,
        catalog_entities=snap.catalog_entities,
        session_epoch=1,
    )
    assert prep_qpg.tenant_id == TENANT_A


def test_fi06_recovery_state_roundtrip_and_ack_persistence() -> None:
    """FI-06: Tuần tự hóa JSON & khôi phục E04SessionRecoveryState bảo toàn toàn bộ 4 snapshot T05."""
    plan = _make_approved_plan()
    mgr = E04RecoveryStateManager.initialize(
        plan,
        session_epoch=1,
        active_sku_id=SKU_HONEY,
        window_size=2,
    )
    mgr.registry.register_block(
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
            blocking_turn_ids=("turn-0",),
            details="Ghi block quản trị thử nghiệm FI-06.",
        )
    )

    clock = VirtualClock(start_at=T_EVAL)
    bus = MockPlaybackAckBus(clock=clock, simulation_run_id="sim-t06-fi-06")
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
        expected_simulation_run_id="sim-t06-fi-06",
        played_history_window_size=2,
        story_plan=plan,
    )
    _, _, store, _ = _make_bridge_and_store()
    adapter = P05KnowledgeAdapter(store=store, p05_dir=P05_DIR)
    ev = adapter.get_sku_evidence(TENANT_A, SKU_HONEY, at_time=T_EVAL)

    # Phát 3 lượt hợp lệ vượt cửa sổ W=2 để tạo truncated history cần đầy đủ cặp event-turn.
    for idx in range(3):
        cand = SpeechCandidate(
            candidate_id=f"cand-fi-{idx}",
            tenant_id=TENANT_A,
            session_id=SESSION_A,
            session_epoch=1,
            origin=CandidateOrigin.PROACTIVE_STORY,
            source_chunk_id=f"chk-fi-{idx}",
            scope_mode=TargetScopeMode.SINGLE_SKU,
            sku_refs=[SKU_HONEY],
            sku_bindings=[
                ev.to_version_binding(
                    cited_evidence_ids=["ev-e01-honey-shipping"],
                    stated_price_vnd=ev.price_vnd,
                )
            ],
            session_rights_version=1,
            intent="INTRO",
            text="Mật ong hoa cà phê giá 159.000đ, giao toàn quốc.",
            estimated_duration_sec=4.0,
            proposed_coverage=ProposedResponseCoverage(
                covered_topic_ids=["topic-honey-usage"],
                covered_intents=["Giới thiệu"],
                coverage_mode=CoverageMode.FULL,
                is_authoritative=False,
            ),
            verification_status=CandidateVerificationStatus.DRAFT,
        )
        ver = adapter.verify_candidate(cand, verified_at=clock.now())
        assert ver.status == CandidateVerificationStatus.VERIFIED
        turn_id = f"turn-fi-ack-{idx}"
        harness.register_pending_turn(
            turn_id=turn_id,
            candidate=ver.candidate,
            plan_revision=1,
        )
        ack_res = bus.dispatch_turn(
            candidate=ver.candidate,
            turn_id=turn_id,
            plan_revision=1,
            outcome_override=PlaybackOutcomeStatus.COMPLETED,
        )
        apply_res = harness.apply_ack(ack_res)
        assert apply_res.status == AckApplyStatus.APPLIED
        mgr.apply_authoritative_playback_ack(ack_res, apply_res, attempted_turn_index=idx)

    raw_json = mgr.to_state().model_dump_json()
    restored_dto = E04SessionRecoveryState.model_validate_json(raw_json)
    restored_mgr = E04RecoveryStateManager.restore(restored_dto, approved_story_plan=plan)
    restored_state = restored_mgr.to_state()
    assert restored_state.approved_plan_sha256 == compute_full_e04_story_plan_sha256(plan)
    assert len(restored_state.blocked_ledger.entries) == 1
    assert restored_state.ack_history.total_completed_playbacks == 3
    assert len(restored_state.ack_history.completed_event_turn_pairs) == 3


def test_fi07_and_fi08_benign_vs_unsafe_fallback_refresh() -> None:
    """FI-07 & FI-08: Benign unrelated chunk bump -> REFRESHED_AND_VERIFIED; material delta -> REJECTED."""
    bridge, adapter, store, p05_schemas = _make_bridge_and_store()
    plan = _make_approved_plan(allow_replan=False)
    service = FallbackRefreshService()

    snap_v1 = bridge.acquire_coherent_sku_snapshot(
        TENANT_A,
        SKU_HONEY,
        at_time=T_EVAL,
        catalog_sku_ids=[SKU_HONEY, SKU_TEA],
    )
    cand = _make_fallback_candidate(snap_v1)
    cand_silent_price = _make_fallback_candidate(
        snap_v1,
        candidate_id="fb-fi-02-noprice",
        text="Mật ong hoa cà phê Đắk Lắk khai thác chính vụ tại Cư M'gar, hương thơm dịu tự nhiên.",
        use_snapshot_price=False,
        stated_price_vnd=None,
    )
    bound_silent = service.capture_baseline(
        cand_silent_price,
        snap_v1,
        story_plan=plan,
        verifier=adapter,
        evaluation_time=T_EVAL,
    )
    bound = service.capture_baseline(
        cand,
        snap_v1,
        story_plan=plan,
        verifier=adapter,
        evaluation_time=T_EVAL,
    )

    # FI-07: Đồng bộ nâng kv=1 -> 2 cho fact + active chunks/claims và thêm chunk phụ không liên quan;
    # thông số vật chất của câu fallback giữ nguyên.
    fact_v1 = store.facts[SKU_HONEY]
    store.facts[SKU_HONEY] = fact_v1.model_copy(update={"knowledge_version": 2})
    for eid, ch in list(store.chunks.items()):
        if ch.sku_id == SKU_HONEY and ch.approval_status.value == "APPROVED":
            store.chunks[eid] = ch.model_copy(update={"knowledge_version": 2})
    for idx, cl in enumerate(list(store.claims)):
        if cl.sku_id == SKU_HONEY and cl.approval_status.value == "APPROVED":
            store.claims[idx] = cl.model_copy(update={"knowledge_version": 2})
    extra_chunk = p05_schemas.EvidenceChunk(
        evidence_id="ev-e01-honey-extra-note",
        tenant_id=TENANT_A,
        sku_id=SKU_HONEY,
        section="packaging",
        content="Thùng carton giao hàng được dán băng keo niêm phong logo cửa hàng sạch sẽ.",
        knowledge_version=2,
        approval_status=p05_schemas.ApprovalStatus.APPROVED,
        provenance=copy.deepcopy(fact_v1.provenance),
    )
    store.chunks[extra_chunk.evidence_id] = extra_chunk

    snap_v2 = bridge.acquire_coherent_sku_snapshot(
        TENANT_A,
        SKU_HONEY,
        at_time=T_EVAL + timedelta(seconds=10),
        catalog_sku_ids=[SKU_HONEY, SKU_TEA],
    )
    benign_out = service.select_or_refresh_fallback(
        [bound],
        fresh_snapshot=snap_v2,
        story_plan=plan,
        verifier=adapter,
        evaluation_time=T_EVAL + timedelta(seconds=10),
        evidence_bridge=bridge,
        topic_independent_turn_authorized=True,
    )
    assert benign_out.status == "REFRESHED_AND_VERIFIED"
    assert benign_out.refresh_succeeded is True
    assert benign_out.candidate is not None
    assert benign_out.candidate.text == cand.text
    assert benign_out.candidate.verification_status == CandidateVerificationStatus.VERIFIED
    assert benign_out.is_playback_completed is False
    assert benign_out.final_candidate_content_hash == compute_candidate_content_hash(benign_out.candidate)

    # FI-08: Đổi giá bán vật chất (159k -> 179k) ở kv=3 -> BẮT BUỘC từ chối refresh:
    # (a) Câu nêu giá bị P05 từ chối trực tiếp PRICE_MISMATCH (không thử refresh);
    # (b) Câu không nêu giá vẫn bị Bước 4 Material Fact Delta Guard chặn MATERIAL_FACT_DELTA_PRICE.
    store.facts[SKU_HONEY] = store.facts[SKU_HONEY].model_copy(
        update={"price_vnd": 179_000, "knowledge_version": 3}
    )
    for eid, ch in list(store.chunks.items()):
        if ch.sku_id == SKU_HONEY and ch.approval_status.value == "APPROVED":
            store.chunks[eid] = ch.model_copy(update={"knowledge_version": 3})
    for idx, cl in enumerate(list(store.claims)):
        if cl.sku_id == SKU_HONEY and cl.approval_status.value == "APPROVED":
            store.claims[idx] = cl.model_copy(update={"knowledge_version": 3})
    snap_v3 = bridge.acquire_coherent_sku_snapshot(
        TENANT_A,
        SKU_HONEY,
        at_time=T_EVAL + timedelta(seconds=20),
        catalog_sku_ids=[SKU_HONEY, SKU_TEA],
    )
    unsafe_out = service.select_or_refresh_fallback(
        [bound],
        fresh_snapshot=snap_v3,
        story_plan=plan,
        verifier=adapter,
        evaluation_time=T_EVAL + timedelta(seconds=20),
        evidence_bridge=bridge,
        topic_independent_turn_authorized=True,
    )
    assert unsafe_out.status == "REJECTED"
    assert unsafe_out.refresh_attempted is False
    assert unsafe_out.refresh_succeeded is False
    assert unsafe_out.candidate is None
    assert unsafe_out.is_playback_completed is False
    assert "PRICE_MISMATCH" in unsafe_out.failure_reasons

    unsafe_silent_out = service.select_or_refresh_fallback(
        [bound_silent],
        fresh_snapshot=snap_v3,
        story_plan=plan,
        verifier=adapter,
        evaluation_time=T_EVAL + timedelta(seconds=20),
        evidence_bridge=bridge,
        topic_independent_turn_authorized=True,
    )
    assert unsafe_silent_out.status == "REJECTED"
    assert unsafe_silent_out.refresh_attempted is True
    assert unsafe_silent_out.refresh_succeeded is False
    assert unsafe_silent_out.candidate is None
    assert unsafe_silent_out.is_playback_completed is False
    assert "MATERIAL_FACT_DELTA_PRICE" in unsafe_silent_out.failure_reasons


def test_fi09_authority_isolation_invariants() -> None:
    """FI-09: Không thành phần nền tảng nào tự duyệt plan, tự cấp VERIFIED, tự đổi SKU hay tự hoàn tất topic."""
    plan_draft = _make_approved_plan().model_copy(
        update={
            "approval_status": StoryPlanApprovalStatus.DRAFT,
            "approved_by": None,
            "approved_at": None,
        }
    )
    with pytest.raises(ValueError, match="APPROVED"):
        E04RecoveryStateManager.initialize(plan_draft, session_epoch=1, active_sku_id=SKU_HONEY)

    bridge, adapter, _, _ = _make_bridge_and_store()
    snap = bridge.acquire_coherent_sku_snapshot(TENANT_A, SKU_HONEY, at_time=T_EVAL)
    cand = _make_fallback_candidate(snap)
    with pytest.raises(ValueError, match="APPROVED"):
        FallbackRefreshService().capture_baseline(
            cand,
            snap,
            story_plan=plan_draft,
            verifier=adapter,
            evaluation_time=T_EVAL,
        )

    plan_ok = _make_approved_plan()
    mgr = E04RecoveryStateManager.initialize(plan_ok, session_epoch=1, active_sku_id=SKU_HONEY)
    # Candidate VERIFIED chưa phát không được phép tự đẩy tracker hoàn tất topic.
    assert mgr.ack_tracker.total_completed_playbacks == 0
    assert mgr.active_sku_id == SKU_HONEY


def test_fi10_legacy_provider_adapter_fallback_isolation_and_no_circular_imports() -> None:
    """FI-10: Legacy MockLLMProvider, P05KnowledgeAdapter.get_sku_evidence, SafeFallbackSelector & import DAG."""
    # 1. Legacy MockLLMProvider giữ nguyên telemetry None/UNKNOWN.
    mock_p = MockLLMProvider(
        response_sequence=[
            MockResponseStep(
                behavior=MockBehavior.VALID_JSON,
                payload={"sku_id": SKU_HONEY, "pitch_text": "Legacy B0 giữ nguyên."},
                latency_ms=4.0,
            )
        ]
    )
    req = _make_request("req-legacy-b0")
    req_dump_keys = set(req.model_dump().keys())
    assert req_dump_keys == {
        "request_id",
        "system_prompt",
        "user_prompt",
        "prompt_version",
        "data_classification",
        "temperature",
        "max_tokens",
        "seed",
        "metadata",
    }
    legacy_res = mock_p.generate_structured(req, _DummyOutput)
    assert legacy_res.telemetry.pacing_sleep_ms is None
    assert legacy_res.telemetry.is_actual_http_request is None
    assert legacy_res.telemetry.call_role == CallRole.UNKNOWN

    # 2. Legacy adapter + SafeFallbackSelector giữ nguyên hành vi B0.
    _, adapter, store, _ = _make_bridge_and_store()
    view = adapter.get_sku_evidence(TENANT_A, SKU_HONEY, at_time=T_EVAL)
    cand = SpeechCandidate(
        candidate_id="fb-legacy-01",
        tenant_id=TENANT_A,
        session_id=SESSION_A,
        session_epoch=1,
        origin=CandidateOrigin.PREAPPROVED_FALLBACK,
        scope_mode=TargetScopeMode.SINGLE_SKU,
        sku_refs=[SKU_HONEY],
        sku_bindings=[
            view.to_version_binding(
                cited_evidence_ids=["ev-e01-honey-shipping"],
                stated_price_vnd=view.price_vnd,
            )
        ],
        session_rights_version=1,
        intent="FALLBACK_SAFE_INFO",
        text="Mật ong hoa cà phê giá 159.000đ giao toàn quốc.",
        estimated_duration_sec=3.0,
        proposed_coverage=ProposedResponseCoverage(
            covered_topic_ids=[],
            covered_intents=["Thông tin an toàn"],
            coverage_mode=CoverageMode.FULL,
            is_authoritative=False,
        ),
        verification_status=CandidateVerificationStatus.DRAFT,
    )
    selected = SafeFallbackSelector.select_safe_fallback(
        adapter,
        [cand],
        verified_at=T_EVAL,
        tenant_id=TENANT_A,
        session_id=SESSION_A,
        session_epoch=1,
        require_empty_covered_topics=True,
    )
    assert selected is not None and selected.verification_status == CandidateVerificationStatus.VERIFIED

    # Khi stale version, SafeFallbackSelector cũ (B0) fail-closed ngay mà không tự refresh.
    store.update_price(SKU_HONEY, 165_000)
    stale_selected = SafeFallbackSelector.select_safe_fallback(
        adapter,
        [cand],
        verified_at=T_EVAL,
        tenant_id=TENANT_A,
        session_id=SESSION_A,
        session_epoch=1,
        require_empty_covered_topics=True,
    )
    assert stale_selected is None

    # 3. Kiểm tra không có vòng phụ thuộc khi import theo nhiều thứ tự qua subprocess.
    import_orders = [
        ("p06.agent.e04", "p06.providers", "p06.adapters", "p06.guardrails"),
        ("p06.guardrails.fallback_refresh", "p06.adapters.trusted_evidence_bridge", "p06.agent.e04"),
        ("p06.providers.base", "p06.adapters.interfaces", "p06.guardrails.evidence_conflict_detector"),
    ]
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": str(P06_ROOT / "src")}
    for order in import_orders:
        code = "; ".join(f"import {mod}" for mod in order)
        proc = subprocess.run(
            [sys.executable, "-B", "-c", code],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"Lỗi circular import với thứ tự {order}: {proc.stderr}"
