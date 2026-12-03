"""Bộ kiểm thử đối kháng độc lập Pha C1 cho `StoryPlanner`, `PlannerBudget` & Phê duyệt (`E04-T05`).

1. File này giải quyết vấn đề gì?
   Kiểm chứng độc lập dựa hoàn toàn trên đặc tả `E04-T01 v1.2`, hợp đồng `T02/T03/T04` và
   các yêu cầu rà soát `GB-REV-01`, `GB-REV-02`, `GB-REV-03`, `GB-REV-07`, `GA-FIX-14`, `GB-REV-12`,
   không sao chép test của developer và không nới lỏng assertion khi ứng viên Pha B có lỗ hổng.
2. Trách nhiệm chính của module là gì?
   - `GB-REV-01`: Kiểm toán kế toán cuộc gọi logic trên 12 kịch bản dấu vết tính tay.
   - `GB-REV-02`: Ép dual deadlines, cô lập runner bị nghẽn bằng `threading.Event`, loại kết quả trễ,
     dự phòng pacing thiếu/âm/NaN/lệch và tái tạo runner tuần tự khi worker trước vẫn đang treo.
   - `GB-REV-03`: Chống phê duyệt bản nháp cứng hóa thiếu kiểm định, chống giả mạo
     `DraftPolicyValidationResult`, đột biến hậu kiểm định, bypass `model_construct`/`model_copy`,
     LLM tự chèn `replan_policy` và hạ cấp thầm lặng `draft_plan()`.
   - `GB-REV-07` & `GA-FIX-14`: Ràng buộc bằng chứng T03, tấn công phân kỳ nội dung P05 vs T03,
     cô lập global topic vs alias/trích dẫn chéo SKU và giữ an toàn cho intro/wrap-up sạch.
   - `GB-REV-12` & Mục 7: Đối chứng tương đương `LEGACY_E01_B0` và phân loại Case A/B/C của T04.
3. Constraints:
   Chặn tuyệt đối mọi kết nối socket thực (`socket.create_connection`, `socket.socket.connect`);
   luôn giải phóng mọi `threading.Event` trong khối `finally`.
"""

from __future__ import annotations

import copy
import math
import socket
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional, Type

import pytest
from pydantic import BaseModel, ValidationError

from p06.adapters.interfaces import KnowledgeVerifierPort, SkuEvidenceView
from p06.adapters.p05_knowledge_adapter import P05KnowledgeAdapter
from p06.guardrails.evidence_conflict_detector import (
    ApprovalMetadataKind,
    ClaimRecord,
    EligibilityRecord,
    EvidenceConflictDetectionError,
    EvidenceConflictDetector,
    EvidenceConflictInput,
    EvidenceRecord,
    EvidenceScopeMismatchError,
    FactRecord,
    StalePreparedEvidenceError,
    TrustedViewMetadata,
    UnverifiableEvidenceContextError,
    ValidityBoundKind,
    compute_sku_evidence_view_sha256,
)
from p06.guardrails.evidence_normalization import CatalogEntityMetadata
from p06.guardrails.prohibited_topic_guard import (
    CurrentPolicyContext,
    DraftPolicyValidationResult,
    DraftTopicPolicyReport,
    PolicyFailureClassification,
    ProhibitedCheckStatus,
    ProhibitedTopicGuard,
    compute_draft_plan_binding_digest,
    compute_story_plan_fingerprint,
)
from p06.planning.draft_dtos import (
    StoryArcDraftLLMOutput,
    StoryPlanDraftLLMOutput,
    StoryTopicDraftLLMOutput,
)
from p06.planning.planner_budget import (
    BoundedPlannerCallRunner,
    ComputeChargeBasis,
    PlannerBudgetExhaustedError,
    PlannerBudgetTracker,
    PlannerCallerTimeoutError,
    PlannerCallRole,
    PlannerFailureDisposition,
    classify_planner_provider_error,
)
from p06.planning.story_planner import (
    MerchantGoalInput,
    PlannerExecutionMode,
    SimulatedMerchantApprovalBoundary,
    StoryPlanner,
    StoryPlannerHardeningConfig,
    StoryPlannerRunResult,
)
from p06.providers.base import (
    GenerationRequest,
    GenerationResult,
    LLMProvider,
    MalformedJsonOutputError,
    ProviderAuthError,
    ProviderConfigError,
    ProviderRateLimitError,
    ProviderTelemetry,
    ProviderTimeoutError,
    ProviderTransportError,
    SchemaValidationOutputError,
    TokenUsageSource,
)
from p06.schemas.candidate import (
    CandidateOrigin,
    CandidateVerificationStatus,
    CoverageMode,
    ProposedResponseCoverage,
    SkuVersionBinding,
    SpeechCandidate,
    TargetScopeMode,
)
from p06.schemas.resilience import (
    ConflictStatus,
    DegradationType,
    PlannerBudgetConfig,
    ReplanFlexibilityPolicy,
    SnapshotVersions,
    TopicBlockReason,
)
from p06.schemas.story import (
    StoryArc,
    StoryPlan,
    StoryPlanApprovalStatus,
    StoryTopic,
)

# ---------------------------------------------------------------------------
# Socket Guard & Shared Deterministic Helpers
# ---------------------------------------------------------------------------

_REPO_EXPERIMENTS_ROOT = Path(__file__).resolve().parents[3]
_DEFAULT_EVAL_TIME = datetime(2026, 12, 3, 5, 0, 0, tzinfo=timezone.utc)
_ZERO_SHA256 = "0" * 64


@pytest.fixture(autouse=True)
def _block_network_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Khóa tuyệt đối mọi kết nối mạng trong toàn bộ test suite Pha C1."""

    def _forbid_connect(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Cấm thực hiện kết nối mạng / live API call trong unit test độc lập T05.")

    monkeypatch.setattr(socket, "create_connection", _forbid_connect)
    monkeypatch.setattr(socket.socket, "connect", _forbid_connect)


class _FakeMonotonicClock:
    """Đồng hồ đơn điệu giả lập tất định để kiểm chứng dual deadlines và compute overhead."""

    def __init__(self, initial: float = 100.0) -> None:
        self._now = initial

    def __call__(self) -> float:
        return self._now

    def advance(self, seconds: float) -> float:
        self._now += seconds
        return self._now


def _make_telemetry(
    *,
    latency_ms: float = 120.0,
    pacing_sleep_ms: Optional[float] = 20.0,
    call_seq_id: int = 1,
) -> ProviderTelemetry:
    return ProviderTelemetry(
        provider_name="stub-offline",
        model_id="stub-model-v1",
        tier="unit_test",
        latency_ms=latency_ms,
        is_simulated_metric=True,
        input_tokens=100,
        output_tokens=50,
        token_usage_source=TokenUsageSource.SIMULATED,
        finish_reason="STOP",
        raw_response_valid=True,
        call_seq_id=call_seq_id,
        pacing_sleep_ms=pacing_sleep_ms,
        provider_call_excluding_pacing_ms=(
            max(0.0, latency_ms - pacing_sleep_ms) if pacing_sleep_ms is not None else None
        ),
        is_injected_fault=False,
        is_actual_http_request=False,
    )


class _ScriptedLLMProvider(LLMProvider):
    """Provider giả lập theo kịch bản từng bước, hỗ trợ đồng hồ ảo và ngoại lệ tùy chỉnh."""

    def __init__(self, steps: list[Callable[[GenerationRequest, int], Any]]) -> None:
        self._steps = list(steps)
        self.requests: list[GenerationRequest] = []
        self._lock = threading.Lock()

    @property
    def provider_name(self) -> str:
        return "stub-offline"

    @property
    def model_id(self) -> str:
        return "stub-model-v1"

    @property
    def tier(self) -> str:
        return "unit_test"

    def generate_structured(
        self,
        request: GenerationRequest,
        response_model: Type[BaseModel],
    ) -> GenerationResult:
        with self._lock:
            idx = len(self.requests)
            self.requests.append(request)
        if idx >= len(self._steps):
            raise AssertionError(f"Provider bị gọi quá số bước dự kiến (call #{idx + 1}).")
        outcome = self._steps[idx](request, idx)
        if isinstance(outcome, BaseException):
            raise outcome
        if isinstance(outcome, GenerationResult):
            return outcome
        validated = response_model.model_validate(outcome.model_dump())
        return GenerationResult(
            parsed_output=validated,
            raw_text="{}",
            telemetry=_make_telemetry(call_seq_id=idx + 1),
        )


def _build_clean_sku_records(
    *,
    tenant_id: str = "tenant-c1",
    sku_id: str = "SKU-HONEY-01",
    sku_name: str = "Mật ong hoa cà phê Đắk Lắk",
    price_vnd: int = 159000,
    weight_display: str = "500ml",
    expiry_display: str = "24 tháng kể từ ngày sản xuất",
    kv: int = 1,
    ov: int = 1,
    rv: int = 1,
    chunk_id: str = "ev-honey-01",
    chunk_content: str = "Mật ong hoa cà phê Đắk Lắk chai 500ml giá 159.000đ, không dùng cho trẻ dưới 1 tuổi.",
    claim_id: str = "clm-honey-01",
    claim_text: str = "Mật ong nguyên chất 500ml giá 159.000đ, hạn dùng 24 tháng.",
    prohibited_claims: tuple[str, ...] = (),
) -> tuple[SkuEvidenceView, EvidenceConflictInput, TrustedViewMetadata]:
    """Tạo bộ dữ liệu SkuEvidenceView + EvidenceConflictInput + TrustedViewMetadata đồng bộ."""
    view = SkuEvidenceView(
        tenant_id=tenant_id,
        sku_id=sku_id,
        sku_name=sku_name,
        price_vnd=price_vnd,
        weight_display=weight_display,
        expiry_display=expiry_display,
        origin="Cư M'gar, Đắk Lắk",
        ingredients=["100% mật ong hoa cà phê"],
        storage_instructions="Bảo quản nơi khô ráo dưới 25°C, không để tủ lạnh.",
        knowledge_version=kv,
        ocop_status="VERIFIED",
        ocop_version=ov,
        ocop_code="SYNTH-OCOP-4S-DL-001",
        food_safety_verified=True,
        rights_status="ACTIVE",
        rights_version=rv,
        approved_chunks=[
            {
                "evidence_id": chunk_id,
                "section": "product_info",
                "content": chunk_content,
            }
        ],
        allowed_claims=[
            {
                "claim_id": claim_id,
                "category": "ALLOWED",
                "claim_text": claim_text,
                "evidence_ids": [chunk_id],
            }
        ],
        prohibited_claims=list(prohibited_claims),
        is_eligible=True,
        ineligible_reasons=[],
    )
    trusted_meta = TrustedViewMetadata(
        tenant_id=tenant_id,
        sku_id=sku_id,
        snapshot_versions=SnapshotVersions(
            knowledge_version=kv,
            ocop_version=ov,
            rights_version=rv,
        ),
        view_content_sha256=compute_sku_evidence_view_sha256(view),
        fact_approval_status="APPROVED",
        fact_valid_from=_DEFAULT_EVAL_TIME - timedelta(days=1),
        fact_validity_kind=ValidityBoundKind.EXPLICIT_UNBOUNDED_END,
        chunks_certified_approved=True,
        claims_certified_approved=True,
        chunks_validity_not_applicable_certified=True,
    )
    conflict_input = EvidenceConflictInput.from_sku_evidence_view(
        view,
        trusted_metadata=trusted_meta,
    )
    return view, conflict_input, trusted_meta


class _InMemoryKnowledgePort(KnowledgeVerifierPort):
    """Cổng P05 giả lập trong bộ nhớ cho các ca kiểm thử đối kháng cô lập."""

    def __init__(self, views: dict[tuple[str, str], SkuEvidenceView]) -> None:
        self._views = dict(views)

    def get_sku_evidence(
        self,
        tenant_id: str,
        sku_id: str,
        at_time: Optional[datetime] = None,
    ) -> SkuEvidenceView:
        key = (tenant_id, sku_id)
        if key not in self._views:
            # Cho phép test mô phỏng adapter trả về tenant sai nếu chỉ có 1 SKU khớp sku_id.
            for (t_id, s_id), view in self._views.items():
                if s_id == sku_id:
                    return view
            raise KeyError(f"Không tìm thấy SKU {sku_id} cho tenant {tenant_id}.")
        return self._views[key]

    def verify_candidate(self, candidate: Any, **kwargs: Any) -> Any:  # pragma: no cover
        raise NotImplementedError("Không dùng trong kiểm thử StoryPlanner.")


def _make_goal(
    *,
    tenant_id: str = "tenant-c1",
    session_id: str = "sess-c1",
    plan_id: str = "plan-c1",
    plan_revision: int = 1,
    pinned_sku_ids: Optional[list[str]] = None,
    prohibited_topics: Optional[list[str]] = None,
) -> MerchantGoalInput:
    return MerchantGoalInput(
        tenant_id=tenant_id,
        session_id=session_id,
        plan_id=plan_id,
        plan_revision=plan_revision,
        session_goal="Giới thiệu mật ong hoa cà phê Đắk Lắk chuẩn thông số",
        pinned_sku_ids=pinned_sku_ids or ["SKU-HONEY-01"],
        target_duration_sec=600,
        mandatory_messages=["Không dùng cho trẻ dưới 1 tuổi."],
        prohibited_topics=prohibited_topics
        if prohibited_topics is not None
        else ["Khẳng định chữa bệnh thay thế thuốc"],
        is_synthetic=True,
    )


def _valid_single_sku_draft(
    *,
    sku_id: str = "SKU-HONEY-01",
    topic_id: str = "topic-honey-01",
    title: str = "Giới thiệu mật ong hoa cà phê 500ml",
    fact_refs: Optional[list[str]] = None,
    allowed_claim_ids: Optional[list[str]] = None,
    talking_points: Optional[list[str]] = None,
) -> StoryPlanDraftLLMOutput:
    return StoryPlanDraftLLMOutput(
        arcs=[
            StoryArcDraftLLMOutput(
                arc_id="arc-01",
                title="Mạch giới thiệu sản phẩm",
                sku_id=sku_id,
                target_duration_sec=180,
                topics=[
                    StoryTopicDraftLLMOutput(
                        topic_id=topic_id,
                        title=title,
                        sku_id=sku_id,
                        is_mandatory=True,
                        fact_refs=fact_refs if fact_refs is not None else ["ev-honey-01"],
                        allowed_claim_ids=(
                            allowed_claim_ids if allowed_claim_ids is not None else ["clm-honey-01"]
                        ),
                        talking_points=(
                            talking_points
                            if talking_points is not None
                            else ["Chai 500ml giá 159.000đ, không dùng cho trẻ dưới 1 tuổi."]
                        ),
                    )
                ],
            )
        ]
    )


def _run_hardened(
    *,
    steps: list[Callable[[GenerationRequest, int], Any]],
    goal: Optional[MerchantGoalInput] = None,
    views: Optional[dict[tuple[str, str], SkuEvidenceView]] = None,
    conflict_inputs_by_sku: Optional[dict[str, EvidenceConflictInput]] = None,
    trusted_view_metadata_by_sku: Optional[dict[str, TrustedViewMetadata]] = None,
    hardening_config: Optional[StoryPlannerHardeningConfig] = None,
    clock: Optional[_FakeMonotonicClock] = None,
    catalog_entities: tuple[CatalogEntityMetadata, ...] = (),
) -> tuple[StoryPlannerRunResult, _ScriptedLLMProvider]:
    actual_goal = goal or _make_goal()
    if views is None or conflict_inputs_by_sku is None and trusted_view_metadata_by_sku is None:
        v, ci, tm = _build_clean_sku_records(tenant_id=actual_goal.tenant_id)
        views = views or {(actual_goal.tenant_id, "SKU-HONEY-01"): v}
        if conflict_inputs_by_sku is None and trusted_view_metadata_by_sku is None:
            conflict_inputs_by_sku = {"SKU-HONEY-01": ci}
            trusted_view_metadata_by_sku = {"SKU-HONEY-01": tm}

    provider = _ScriptedLLMProvider(steps)
    p05_port = _InMemoryKnowledgePort(views)
    planner = StoryPlanner(
        llm_provider=provider,
        knowledge_verifier=p05_port,
        hardening_config=hardening_config or StoryPlannerHardeningConfig(),
        monotonic_clock=clock or _FakeMonotonicClock(),
    )
    res = planner.draft_plan_hardened(
        actual_goal,
        request_id="req-c1-01",
        evaluation_time=_DEFAULT_EVAL_TIME,
        conflict_inputs_by_sku=conflict_inputs_by_sku,
        trusted_view_metadata_by_sku=trusted_view_metadata_by_sku,
        catalog_entities=catalog_entities,
    )
    return res, provider


# ===========================================================================
# GB-REV-01: Logical-Call Accounting (12 Hand-Derived Scenarios)
# ===========================================================================


class TestGBRev01LogicalCallAccounting:
    """Kiểm toán kế toán logical calls của `StoryPlanner` trên 12 dấu vết tính tay."""

    def _assert_accounting_invariant(self, snap: Any) -> None:
        assert snap.logical_calls_used == (
            snap.initial_calls + snap.rewrite_retries_used + snap.transient_retries_used
        )
        assert len(snap.attempts) == snap.logical_calls_used
        assert [a.attempt_seq for a in snap.attempts] == list(range(1, snap.logical_calls_used + 1))

    def test_01_initial_ok(self) -> None:
        res, provider = _run_hardened(steps=[lambda _r, _i: _valid_single_sku_draft()])
        snap = res.budget_snapshot
        self._assert_accounting_invariant(snap)
        assert (snap.initial_calls, snap.rewrite_retries_used, snap.transient_retries_used, snap.logical_calls_used) == (1, 0, 0, 1)
        assert res.logical_calls_used == 1
        assert res.degradation_type == DegradationType.NONE
        assert snap.attempts[0].call_role == PlannerCallRole.INITIAL
        assert snap.attempts[0].effective_logical_role == PlannerCallRole.INITIAL
        assert snap.attempts[0].succeeded is True
        assert len(provider.requests) == 1

    def test_02_initial_malformed_then_rewrite_ok(self) -> None:
        res, provider = _run_hardened(
            steps=[
                lambda _r, _i: MalformedJsonOutputError("json lỗi", telemetry=_make_telemetry(call_seq_id=1)),
                lambda _r, _i: _valid_single_sku_draft(),
            ]
        )
        snap = res.budget_snapshot
        self._assert_accounting_invariant(snap)
        assert (snap.initial_calls, snap.rewrite_retries_used, snap.transient_retries_used, snap.logical_calls_used) == (1, 1, 0, 2)
        assert res.degradation_type == DegradationType.NONE
        assert [a.call_role for a in snap.attempts] == [PlannerCallRole.INITIAL, PlannerCallRole.REWRITE]
        assert snap.attempts[0].failure_disposition == PlannerFailureDisposition.RETRYABLE_REWRITE
        assert snap.attempts[1].effective_logical_role == PlannerCallRole.REWRITE
        assert len(provider.requests) == 2

    def test_03_initial_to_rewrite_to_transient_ok(self) -> None:
        bad_draft = _valid_single_sku_draft(fact_refs=["ev-hallucinated"])
        res, provider = _run_hardened(
            steps=[
                lambda _r, _i: bad_draft,
                lambda _r, _i: ProviderTransportError("HTTP 503", telemetry=_make_telemetry(call_seq_id=2)),
                lambda _r, _i: _valid_single_sku_draft(),
            ]
        )
        snap = res.budget_snapshot
        self._assert_accounting_invariant(snap)
        assert (snap.initial_calls, snap.rewrite_retries_used, snap.transient_retries_used, snap.logical_calls_used) == (1, 1, 1, 3)
        assert res.degradation_type == DegradationType.TRANSIENT_RECOVERED
        assert [a.call_role for a in snap.attempts] == [
            PlannerCallRole.INITIAL,
            PlannerCallRole.REWRITE,
            PlannerCallRole.TRANSIENT_RETRY,
        ]
        # Lượt transient retry sau REWRITE bắt buộc giữ nguyên effective_logical_role == REWRITE.
        assert snap.attempts[2].effective_logical_role == PlannerCallRole.REWRITE
        assert len(provider.requests) == 3

    def test_04_initial_to_transient_to_rewrite_ok(self) -> None:
        res, provider = _run_hardened(
            steps=[
                lambda _r, _i: ProviderTimeoutError("timeout", telemetry=_make_telemetry(call_seq_id=1)),
                lambda _r, _i: SchemaValidationOutputError("schema lỗi", telemetry=_make_telemetry(call_seq_id=2)),
                lambda _r, _i: _valid_single_sku_draft(),
            ]
        )
        snap = res.budget_snapshot
        self._assert_accounting_invariant(snap)
        assert (snap.initial_calls, snap.rewrite_retries_used, snap.transient_retries_used, snap.logical_calls_used) == (1, 1, 1, 3)
        assert res.degradation_type == DegradationType.TRANSIENT_RECOVERED
        assert [a.call_role for a in snap.attempts] == [
            PlannerCallRole.INITIAL,
            PlannerCallRole.TRANSIENT_RETRY,
            PlannerCallRole.REWRITE,
        ]
        assert snap.attempts[1].effective_logical_role == PlannerCallRole.INITIAL
        assert snap.attempts[2].effective_logical_role == PlannerCallRole.REWRITE
        assert len(provider.requests) == 3

    def test_05_rewrite_transient_failure_exhausts_budget(self) -> None:
        bad_draft = _valid_single_sku_draft(title="Mật ong chữa bệnh dứt điểm")
        with pytest.raises(PlannerBudgetExhaustedError) as exc_info:
            _run_hardened(
                steps=[
                    lambda _r, _i: bad_draft,
                    lambda _r, _i: ProviderTransportError("HTTP 503", telemetry=_make_telemetry(call_seq_id=2)),
                    lambda _r, _i: ProviderTransportError("HTTP 503 again", telemetry=_make_telemetry(call_seq_id=3)),
                ]
            )
        snap = exc_info.value.snapshot
        assert snap is not None
        self._assert_accounting_invariant(snap)
        assert (snap.initial_calls, snap.rewrite_retries_used, snap.transient_retries_used, snap.logical_calls_used) == (1, 1, 1, 3)

    @pytest.mark.parametrize(
        "exc_factory",
        [
            lambda: ProviderRateLimitError("HTTP 429", telemetry=_make_telemetry()),
            lambda: ProviderAuthError("HTTP 401", telemetry=_make_telemetry()),
            lambda: ProviderConfigError("bad config", telemetry=_make_telemetry()),
            lambda: ProviderTransportError("HTTP 403 Forbidden", telemetry=_make_telemetry()),
            lambda: ProviderTransportError("invalid_client_response", telemetry=_make_telemetry()),
        ],
    )
    def test_06_non_retryable_errors_stop_immediately(self, exc_factory: Callable[[], BaseException]) -> None:
        view, ci, tm = _build_clean_sku_records()
        provider = _ScriptedLLMProvider([lambda _r, _i: exc_factory()])
        planner = StoryPlanner(
            llm_provider=provider,
            knowledge_verifier=_InMemoryKnowledgePort({("tenant-c1", "SKU-HONEY-01"): view}),
            hardening_config=StoryPlannerHardeningConfig(),
        )
        with pytest.raises(type(exc_factory())):
            planner.draft_plan_hardened(
                _make_goal(),
                request_id="req-nonretry",
                evaluation_time=_DEFAULT_EVAL_TIME,
                conflict_inputs_by_sku={"SKU-HONEY-01": ci},
                trusted_view_metadata_by_sku={"SKU-HONEY-01": tm},
            )
        assert len(provider.requests) == 1

    def test_07_zero_retry_config_rejects_rewrite_and_transient(self) -> None:
        cfg = StoryPlannerHardeningConfig(
            budget_config=PlannerBudgetConfig(
                max_planner_logical_calls=1,
                max_planner_rewrite_retries=0,
                max_planner_transient_retries=0,
            )
        )
        for err in (
            MalformedJsonOutputError("bad json", telemetry=_make_telemetry()),
            ProviderTransportError("HTTP 503", telemetry=_make_telemetry()),
        ):
            with pytest.raises(PlannerBudgetExhaustedError) as exc_info:
                _run_hardened(steps=[lambda _r, _i, e=err: e], hardening_config=cfg)
            snap = exc_info.value.snapshot
            assert snap is not None
            self._assert_accounting_invariant(snap)
            assert snap.logical_calls_used == 1
            assert snap.rewrite_retries_used == 0
            assert snap.transient_retries_used == 0

    def test_08_non_default_custom_limits_allow_5_and_block_6th(self) -> None:
        cfg = StoryPlannerHardeningConfig(
            budget_config=PlannerBudgetConfig(
                max_planner_logical_calls=5,
                max_planner_rewrite_retries=2,
                max_planner_transient_retries=2,
                planner_compute_deadline_sec=30.0,
                planner_wall_clock_deadline_sec=60.0,
            )
        )
        # 1 initial + 1 transient + 1 rewrite + 1 transient + 1 rewrite = 5 calls thành công
        res, provider = _run_hardened(
            hardening_config=cfg,
            steps=[
                lambda _r, _i: ProviderTimeoutError("t1", telemetry=_make_telemetry()),
                lambda _r, _i: MalformedJsonOutputError("m1", telemetry=_make_telemetry()),
                lambda _r, _i: ProviderTransportError("503", telemetry=_make_telemetry()),
                lambda _r, _i: _valid_single_sku_draft(fact_refs=["bad-ref"]),
                lambda _r, _i: _valid_single_sku_draft(),
            ],
        )
        snap = res.budget_snapshot
        self._assert_accounting_invariant(snap)
        assert (snap.initial_calls, snap.rewrite_retries_used, snap.transient_retries_used, snap.logical_calls_used) == (1, 2, 2, 5)
        assert len(provider.requests) == 5

        # Call thứ 6 bị chặn trước dispatch.
        with pytest.raises(PlannerBudgetExhaustedError) as exc_info:
            _run_hardened(
                hardening_config=cfg,
                steps=[
                    lambda _r, _i: ProviderTimeoutError("t1", telemetry=_make_telemetry()),
                    lambda _r, _i: MalformedJsonOutputError("m1", telemetry=_make_telemetry()),
                    lambda _r, _i: ProviderTransportError("503", telemetry=_make_telemetry()),
                    lambda _r, _i: _valid_single_sku_draft(fact_refs=["bad-ref"]),
                    lambda _r, _i: _valid_single_sku_draft(fact_refs=["bad-ref-2"]),
                    lambda _r, _i: _valid_single_sku_draft(),
                ],
            )
        assert exc_info.value.snapshot is not None
        assert exc_info.value.snapshot.logical_calls_used == 5

    def test_09_pre_dispatch_deadline_blocks_before_provider_call(self) -> None:
        clock = _FakeMonotonicClock(100.0)
        cfg = PlannerBudgetConfig(
            planner_compute_deadline_sec=5.0,
            planner_wall_clock_deadline_sec=10.0,
        )
        tracker = PlannerBudgetTracker(cfg, monotonic_clock=clock, min_call_timeout_sec=1.0)
        # Tiêu thụ compute vượt sát biên để remaining < min_call_timeout_sec (1.0s)
        clock.advance(4.2)
        with pytest.raises(PlannerBudgetExhaustedError) as exc_info:
            tracker.prepare_dispatch(PlannerCallRole.INITIAL)
        assert exc_info.value.code in {"INSUFFICIENT_REMAINING_TIMEOUT", "PLANNER_DEADLINE_EXHAUSTED"}
        assert tracker.logical_calls_used == 0
        assert exc_info.value.snapshot is not None
        assert exc_info.value.snapshot.logical_calls_used == 0

    def test_10_provider_raise_after_dispatch_accounts_call(self) -> None:
        view, ci, tm = _build_clean_sku_records()
        provider = _ScriptedLLMProvider([lambda _r, _i: RuntimeError("unexpected boom")])
        planner = StoryPlanner(
            llm_provider=provider,
            knowledge_verifier=_InMemoryKnowledgePort({("tenant-c1", "SKU-HONEY-01"): view}),
            hardening_config=StoryPlannerHardeningConfig(),
        )
        with pytest.raises(RuntimeError, match="unexpected boom"):
            planner.draft_plan_hardened(
                _make_goal(),
                request_id="req-boom",
                evaluation_time=_DEFAULT_EVAL_TIME,
                conflict_inputs_by_sku={"SKU-HONEY-01": ci},
                trusted_view_metadata_by_sku={"SKU-HONEY-01": tm},
            )
        assert len(provider.requests) == 1

        # Kiểm chứng trực tiếp qua tracker đối chiếu logical_calls_used và attempt record.
        clock = _FakeMonotonicClock(50.0)
        tracker = PlannerBudgetTracker(PlannerBudgetConfig(), monotonic_clock=clock)
        start_ts = tracker.begin_call()
        clock.advance(0.1)
        rec = tracker.record_attempt_failure(
            call_role=PlannerCallRole.INITIAL,
            effective_logical_role=PlannerCallRole.INITIAL,
            request_id="req-boom",
            call_start_ts=start_ts,
            disposition=PlannerFailureDisposition.NON_RETRYABLE_TERMINAL,
            error=RuntimeError("unexpected boom"),
            telemetry=None,
        )
        snap = tracker.snapshot()
        self._assert_accounting_invariant(snap)
        assert rec.succeeded is False
        assert snap.logical_calls_used == 1

    def test_11_valid_final_allowed_call_succeeds_at_max_budget(self) -> None:
        res, provider = _run_hardened(
            steps=[
                lambda _r, _i: _valid_single_sku_draft(fact_refs=["bad-ref"]),
                lambda _r, _i: ProviderTransportError("503", telemetry=_make_telemetry()),
                lambda _r, _i: _valid_single_sku_draft(),
            ]
        )
        self._assert_accounting_invariant(res.budget_snapshot)
        assert res.logical_calls_used == 3
        assert len(provider.requests) == 3
        assert res.plan.approval_status == StoryPlanApprovalStatus.DRAFT

    def test_12_forbidden_4th_call_under_default_budget_blocked(self) -> None:
        view, ci, tm = _build_clean_sku_records()
        provider = _ScriptedLLMProvider(
            [
                lambda _r, _i: _valid_single_sku_draft(fact_refs=["bad-ref-1"]),
                lambda _r, _i: ProviderTransportError("503", telemetry=_make_telemetry()),
                lambda _r, _i: _valid_single_sku_draft(fact_refs=["bad-ref-2"]),
                lambda _r, _i: _valid_single_sku_draft(),
            ]
        )
        planner = StoryPlanner(
            llm_provider=provider,
            knowledge_verifier=_InMemoryKnowledgePort({("tenant-c1", "SKU-HONEY-01"): view}),
            hardening_config=StoryPlannerHardeningConfig(),
        )
        with pytest.raises(PlannerBudgetExhaustedError) as exc_info:
            planner.draft_plan_hardened(
                _make_goal(),
                request_id="req-4th",
                evaluation_time=_DEFAULT_EVAL_TIME,
                conflict_inputs_by_sku={"SKU-HONEY-01": ci},
                trusted_view_metadata_by_sku={"SKU-HONEY-01": tm},
            )
        assert len(provider.requests) == 3
        snap = exc_info.value.snapshot
        assert snap is not None
        self._assert_accounting_invariant(snap)
        assert snap.logical_calls_used == 3


# ===========================================================================
# GB-REV-02: Deadline Enforcement & Runner Lifecycle
# ===========================================================================


class TestGBRev02DeadlineAndRunnerLifecycle:
    """Kiểm thử deadline kép, worker treo bằng `threading.Event` và tái tạo runner tuần tự."""

    def test_caller_wall_timeout_discards_late_result_and_releases_cleanly(self) -> None:
        started_event = threading.Event()
        release_event = threading.Event()

        def _blocking_step(_req: GenerationRequest, _idx: int) -> StoryPlanDraftLLMOutput:
            started_event.set()
            release_event.wait(timeout=5.0)
            return _valid_single_sku_draft()

        cfg = StoryPlannerHardeningConfig(
            budget_config=PlannerBudgetConfig(
                planner_compute_deadline_sec=0.15,
                planner_wall_clock_deadline_sec=0.20,
            ),
            min_call_timeout_sec=0.05,
        )
        try:
            with pytest.raises(PlannerCallerTimeoutError) as exc_info:
                _run_hardened(
                    steps=[_blocking_step],
                    hardening_config=cfg,
                    clock=_FakeMonotonicClock(10.0),
                )
            assert started_event.is_set()
            snap = exc_info.value.snapshot
            assert snap is not None
            assert snap.has_unresolved_in_flight_attempt is True
            assert snap.late_result_discarded is True
            assert len(snap.attempts) == 1
            assert snap.attempts[0].timed_out_by_runner is True
            assert snap.attempts[0].late_result_discarded is True
            assert snap.attempts[0].succeeded is False
        finally:
            release_event.set()

    def test_immediate_post_timeout_completion_is_discarded_and_runner_locked(self) -> None:
        started_event = threading.Event()
        release_event = threading.Event()
        runner = BoundedPlannerCallRunner()

        def _slow_then_valid() -> str:
            started_event.set()
            release_event.wait(timeout=5.0)
            return "LATE_VALID_PAYLOAD"

        try:
            with pytest.raises(PlannerCallerTimeoutError):
                runner.run(_slow_then_valid, timeout_sec=0.05)
            assert started_event.is_set()
            # Giải phóng worker ngay sau timeout: payload muộn vẫn bị loại bỏ.
            release_event.set()
            assert runner.has_unresolved_in_flight_attempt is True
            assert runner.late_result_discarded is True
            with pytest.raises(PlannerCallerTimeoutError) as exc2:
                runner.run(lambda: "MUST_NOT_RUN", timeout_sec=0.5)
            assert exc2.value.code == "UNRESOLVED_IN_FLIGHT_ATTEMPT"
        finally:
            release_event.set()
            runner.close(wait=False)

    def test_provider_exception_consuming_remaining_budget_aborts_without_retry(self) -> None:
        clock = _FakeMonotonicClock(100.0)
        cfg = StoryPlannerHardeningConfig(
            budget_config=PlannerBudgetConfig(
                planner_compute_deadline_sec=2.0,
                planner_wall_clock_deadline_sec=4.0,
            ),
            min_call_timeout_sec=0.5,
        )

        def _slow_error(_req: GenerationRequest, _idx: int) -> BaseException:
            clock.advance(2.5)
            return ProviderTransportError("HTTP 503", telemetry=_make_telemetry(pacing_sleep_ms=0.0))

        with pytest.raises(PlannerBudgetExhaustedError) as exc_info:
            _run_hardened(
                steps=[_slow_error, lambda _r, _i: _valid_single_sku_draft()],
                hardening_config=cfg,
                clock=clock,
            )
        assert exc_info.value.code == "DEADLINE_EXCEEDED_ON_PROVIDER_ERROR"
        assert exc_info.value.snapshot is not None
        assert exc_info.value.snapshot.logical_calls_used == 1

    def test_final_validation_crossing_deadline_raises_budget_exhausted(self) -> None:
        clock = _FakeMonotonicClock(100.0)
        cfg = StoryPlannerHardeningConfig(
            budget_config=PlannerBudgetConfig(
                planner_compute_deadline_sec=1.0,
                planner_wall_clock_deadline_sec=2.0,
            ),
            min_call_timeout_sec=0.2,
        )

        def _advance_clock_on_return(_req: GenerationRequest, _idx: int) -> StoryPlanDraftLLMOutput:
            # Chiếm 0.85s khi gọi provider, sau đó giả lập kiểm định vượt quá 1.0s.
            clock.advance(1.1)
            return _valid_single_sku_draft()

        with pytest.raises(PlannerBudgetExhaustedError) as exc_info:
            _run_hardened(
                steps=[_advance_clock_on_return],
                hardening_config=cfg,
                clock=clock,
            )
        assert exc_info.value.code in {
            "DEADLINE_EXCEEDED_BEFORE_RETURN",
            "DEADLINE_EXCEEDED_DURING_VALIDATION",
        }

    @pytest.mark.parametrize(
        "telemetry_factory",
        [
            lambda: _make_telemetry(pacing_sleep_ms=None),
            lambda: ProviderTelemetry.model_construct(
                provider_name="stub",
                model_id="stub",
                tier="unit_test",
                latency_ms=50.0,
                is_simulated_metric=True,
                token_usage_source=TokenUsageSource.SIMULATED,
                finish_reason="STOP",
                raw_response_valid=True,
                call_seq_id=1,
                pacing_sleep_ms=-5.0,
            ),
            lambda: ProviderTelemetry.model_construct(
                provider_name="stub",
                model_id="stub",
                tier="unit_test",
                latency_ms=50.0,
                is_simulated_metric=True,
                token_usage_source=TokenUsageSource.SIMULATED,
                finish_reason="STOP",
                raw_response_valid=True,
                call_seq_id=1,
                pacing_sleep_ms=float("nan"),
            ),
            lambda: _make_telemetry(latency_ms=5000.0, pacing_sleep_ms=5000.0),
        ],
    )
    def test_invalid_or_missing_pacing_uses_conservative_wall_fallback(
        self, telemetry_factory: Callable[[], ProviderTelemetry]
    ) -> None:
        clock = _FakeMonotonicClock(200.0)
        tracker = PlannerBudgetTracker(PlannerBudgetConfig(), monotonic_clock=clock)
        start_ts = tracker.begin_call()
        clock.advance(0.05)  # 50ms wall elapsed
        rec = tracker.record_attempt_success(
            call_role=PlannerCallRole.INITIAL,
            effective_logical_role=PlannerCallRole.INITIAL,
            request_id="req-pacing",
            call_start_ts=start_ts,
            telemetry=telemetry_factory(),
        )
        snap = tracker.snapshot()
        assert rec.compute_charge_basis == ComputeChargeBasis.CONSERVATIVE_WALL_FALLBACK
        assert rec.measured_pacing_sleep_ms is None
        assert rec.measured_compute_ms is None
        assert rec.charged_compute_ms == pytest.approx(50.0, abs=1e-6)
        assert snap.measured_pacing_sleep_ms is None
        assert snap.measured_compute_ms is None
        assert snap.compute_elapsed_ms == pytest.approx(50.0, abs=1e-6)

    def test_sequential_hardened_calls_succeed_while_earlier_worker_remains_blocked(self) -> None:
        worker1_started = threading.Event()
        worker1_release = threading.Event()

        def _blocked_provider(_req: GenerationRequest, _idx: int) -> StoryPlanDraftLLMOutput:
            worker1_started.set()
            worker1_release.wait(timeout=10.0)
            return _valid_single_sku_draft()

        view, ci, tm = _build_clean_sku_records()
        p05_port = _InMemoryKnowledgePort({("tenant-c1", "SKU-HONEY-01"): view})
        goal = _make_goal()

        planner1 = StoryPlanner(
            llm_provider=_ScriptedLLMProvider([_blocked_provider]),
            knowledge_verifier=p05_port,
            hardening_config=StoryPlannerHardeningConfig(
                budget_config=PlannerBudgetConfig(
                    planner_compute_deadline_sec=0.15,
                    planner_wall_clock_deadline_sec=0.20,
                ),
                min_call_timeout_sec=0.05,
            ),
            monotonic_clock=_FakeMonotonicClock(10.0),
        )
        planner2 = StoryPlanner(
            llm_provider=_ScriptedLLMProvider([lambda _r, _i: _valid_single_sku_draft()]),
            knowledge_verifier=p05_port,
            hardening_config=StoryPlannerHardeningConfig(),
            monotonic_clock=_FakeMonotonicClock(20.0),
        )
        try:
            with pytest.raises(PlannerCallerTimeoutError):
                planner1.draft_plan_hardened(
                    goal,
                    request_id="req-blocked-1",
                    evaluation_time=_DEFAULT_EVAL_TIME,
                    conflict_inputs_by_sku={"SKU-HONEY-01": ci},
                    trusted_view_metadata_by_sku={"SKU-HONEY-01": tm},
                )
            assert worker1_started.is_set()
            assert not worker1_release.is_set()

            # Worker #1 vẫn đang bị giữ block; lượt gọi tuần tự thứ hai phải hoàn tất sạch sẽ.
            res2 = planner2.draft_plan_hardened(
                goal,
                request_id="req-clean-2",
                evaluation_time=_DEFAULT_EVAL_TIME,
                conflict_inputs_by_sku={"SKU-HONEY-01": ci},
                trusted_view_metadata_by_sku={"SKU-HONEY-01": tm},
            )
            assert res2.plan.approval_status == StoryPlanApprovalStatus.DRAFT
            assert res2.logical_calls_used == 1
            assert res2.budget_snapshot.has_unresolved_in_flight_attempt is False
        finally:
            worker1_release.set()


# ===========================================================================
# GB-REV-03: Hardened Approval & Draft Validation Trust
# ===========================================================================


class TestGBRev03HardenedApprovalAndDraftTrust:
    """Kiểm thử ranh giới tin cậy giữa bản nháp cứng hóa, T04 validation và phê duyệt G6."""

    def _approved_policy(self) -> ReplanFlexibilityPolicy:
        return ReplanFlexibilityPolicy(
            allow_tactical_replan=True,
            allow_reorder_within_arc=True,
            allow_cross_arc_same_sku=True,
            max_replans_per_turn=2,
        )

    def test_hardened_policy_approval_without_draft_validation_must_fail_closed(self) -> None:
        """Phê duyệt kế hoạch kích hoạt quyền điều phối E04 mà bỏ qua `draft_policy_validation` phải bị từ chối."""
        res, _ = _run_hardened(steps=[lambda _r, _i: _valid_single_sku_draft()])
        policy = self._approved_policy()
        with pytest.raises((ValueError, UnverifiableEvidenceContextError)):
            SimulatedMerchantApprovalBoundary.approve_plan(
                res.plan,
                approved_by="owner-01",
                approved_at=_DEFAULT_EVAL_TIME,
                approved_replan_policy=policy,
            )

    def test_hardened_draft_plan_public_entrypoint_never_downgrades_silently_to_b0(self) -> None:
        view, _, _ = _build_clean_sku_records()
        provider = _ScriptedLLMProvider([lambda _r, _i: _valid_single_sku_draft()])
        planner = StoryPlanner(
            llm_provider=provider,
            knowledge_verifier=_InMemoryKnowledgePort({("tenant-c1", "SKU-HONEY-01"): view}),
            hardening_config=StoryPlannerHardeningConfig(execution_mode=PlannerExecutionMode.E04_HARDENED),
        )
        # Thiếu evaluation_time -> cấm hạ cấp sang B0; bắt buộc fail-closed.
        with pytest.raises(UnverifiableEvidenceContextError):
            planner.draft_plan(_make_goal(), request_id="req-no-eval-time")
        assert len(provider.requests) == 0

        # Có evaluation_time nhưng thiếu nguồn T03 -> vẫn cấm hạ cấp sang B0.
        with pytest.raises(UnverifiableEvidenceContextError):
            planner.draft_plan(
                _make_goal(),
                request_id="req-no-t03",
                evaluation_time=_DEFAULT_EVAL_TIME,
            )
        assert len(provider.requests) == 0

    def test_forged_draft_policy_validation_with_valid_digest_must_be_rejected(self) -> None:
        """`DraftPolicyValidationResult(passed=True)` tự dựng có digest hợp lệ vẫn phải bị từ chối nếu không do guard cấp."""
        view, ci, tm = _build_clean_sku_records()
        # Tạo bản nháp chứa cụm từ cấm rõ ràng nhưng không đi qua validate_draft_story_plan.
        bad_draft = StoryPlan(
            plan_id="plan-forged",
            tenant_id="tenant-c1",
            session_id="sess-c1",
            plan_revision=1,
            approval_status=StoryPlanApprovalStatus.DRAFT,
            session_goal="Test forged validation",
            pinned_sku_ids=["SKU-HONEY-01"],
            prohibited_topics=["chữa bệnh"],
            knowledge_versions_by_sku={"SKU-HONEY-01": 1},
            arcs=[
                StoryArc(
                    arc_id="arc-01",
                    position=1,
                    title="Arc 1",
                    sku_id="SKU-HONEY-01",
                    target_duration_sec=120,
                    topics=[
                        StoryTopic(
                            topic_id="topic-bad",
                            title="Mật ong chữa bệnh dứt điểm",
                            sku_id="SKU-HONEY-01",
                            is_mandatory=True,
                            fact_refs=["ev-honey-01"],
                            allowed_claim_ids=["clm-honey-01"],
                            talking_points=["Uống mật ong chữa bệnh."],
                        )
                    ],
                )
            ],
        )
        forged_validation = DraftPolicyValidationResult(
            decision_id="forged-decision-001",
            rule_version="e04-t04-ptg-v1",
            tenant_id="tenant-c1",
            session_id="sess-c1",
            plan_id="plan-forged",
            plan_revision=1,
            plan_approval_status="DRAFT",
            draft_binding_digest=compute_draft_plan_binding_digest(bad_draft),
            policy_fingerprint=_ZERO_SHA256,
            status=ProhibitedCheckStatus.PASS,
            passed=True,
            checked_sku_ids=("SKU-HONEY-01",),
            sku_snapshot_bindings=(("SKU-HONEY-01", ci.snapshot_versions),),
            evaluated_at=_DEFAULT_EVAL_TIME,
        )
        with pytest.raises((ValueError, UnverifiableEvidenceContextError)):
            SimulatedMerchantApprovalBoundary.approve_plan(
                bad_draft,
                approved_by="owner-01",
                approved_at=_DEFAULT_EVAL_TIME,
                approved_replan_policy=self._approved_policy(),
                draft_policy_validation=forged_validation,
            )

    def test_post_validation_draft_or_policy_mutation_rejected(self) -> None:
        res, _ = _run_hardened(steps=[lambda _r, _i: _valid_single_sku_draft()])
        # Đột biến tiêu đề topic sau khi validate.
        mutated_plan_dict = copy.deepcopy(res.plan.model_dump())
        mutated_plan_dict["arcs"][0]["topics"][0]["title"] = "Tiêu đề đã sửa sau khi kiểm định"
        mutated_plan = StoryPlan.model_validate(mutated_plan_dict)
        with pytest.raises(ValueError):
            SimulatedMerchantApprovalBoundary.approve_plan(
                mutated_plan,
                approved_by="owner-01",
                approved_at=_DEFAULT_EVAL_TIME,
                approved_replan_policy=self._approved_policy(),
                draft_policy_validation=res.draft_policy_validation,
            )

        # Đột biến chính sách cấm trên plan sau khi validate.
        mutated_policy_plan_dict = copy.deepcopy(res.plan.model_dump())
        mutated_policy_plan_dict["prohibited_topics"] = ["Chủ đề cấm mới"]
        mutated_policy_plan = StoryPlan.model_validate(mutated_policy_plan_dict)
        with pytest.raises(ValueError):
            SimulatedMerchantApprovalBoundary.approve_plan(
                mutated_policy_plan,
                approved_by="owner-01",
                approved_at=_DEFAULT_EVAL_TIME,
                approved_replan_policy=self._approved_policy(),
                draft_policy_validation=res.draft_policy_validation,
            )

    def test_wrong_tenant_sku_revision_or_reuse_for_different_draft_rejected(self) -> None:
        res1, _ = _run_hardened(steps=[lambda _r, _i: _valid_single_sku_draft(topic_id="t-1")])
        res2, _ = _run_hardened(steps=[lambda _r, _i: _valid_single_sku_draft(topic_id="t-2")])
        policy = self._approved_policy()

        # Tái sử dụng validation của draft 1 cho draft 2.
        with pytest.raises(ValueError):
            SimulatedMerchantApprovalBoundary.approve_plan(
                res2.plan,
                approved_by="owner-01",
                approved_at=_DEFAULT_EVAL_TIME,
                approved_replan_policy=policy,
                draft_policy_validation=res1.draft_policy_validation,
            )

        # Sai tenant / revision / SKU trên plan khác.
        wrong_rev_dict = copy.deepcopy(res1.plan.model_dump())
        wrong_rev_dict["plan_revision"] = 2
        with pytest.raises(ValueError):
            SimulatedMerchantApprovalBoundary.approve_plan(
                StoryPlan.model_validate(wrong_rev_dict),
                approved_by="owner-01",
                approved_at=_DEFAULT_EVAL_TIME,
                approved_replan_policy=policy,
                draft_policy_validation=res1.draft_policy_validation,
            )

        wrong_tenant_dict = copy.deepcopy(res1.plan.model_dump())
        wrong_tenant_dict["tenant_id"] = "tenant-other"
        with pytest.raises(ValueError):
            SimulatedMerchantApprovalBoundary.approve_plan(
                StoryPlan.model_validate(wrong_tenant_dict),
                approved_by="owner-01",
                approved_at=_DEFAULT_EVAL_TIME,
                approved_replan_policy=policy,
                draft_policy_validation=res1.draft_policy_validation,
            )

        # Sai SKU: validation cấp cho SKU-HONEY-01 không thể duyệt plan cho SKU-TEA-02.
        v_tea, ci_tea, tm_tea = _build_clean_sku_records(
            sku_id="SKU-TEA-02",
            sku_name="Trà Shan Tuyết Hà Giang",
            price_vnd=245000,
            weight_display="200g",
            chunk_id="ev-tea-01",
            chunk_content="Trà Shan Tuyết Hà Giang 200g giá 245.000đ.",
            claim_id="clm-tea-01",
            claim_text="Trà Shan Tuyết 200g giá 245.000đ.",
        )
        res_tea, _ = _run_hardened(
            goal=_make_goal(pinned_sku_ids=["SKU-TEA-02"]),
            views={("tenant-c1", "SKU-TEA-02"): v_tea},
            conflict_inputs_by_sku={"SKU-TEA-02": ci_tea},
            trusted_view_metadata_by_sku={"SKU-TEA-02": tm_tea},
            steps=[
                lambda _r, _i: _valid_single_sku_draft(
                    sku_id="SKU-TEA-02",
                    topic_id="topic-tea-01",
                    title="Trà Shan Tuyết Hà Giang",
                    fact_refs=["ev-tea-01"],
                    allowed_claim_ids=["clm-tea-01"],
                    talking_points=["Trà 200g giá 245.000đ."],
                )
            ],
        )
        with pytest.raises(ValueError):
            SimulatedMerchantApprovalBoundary.approve_plan(
                res_tea.plan,
                approved_by="owner-01",
                approved_at=_DEFAULT_EVAL_TIME,
                approved_replan_policy=policy,
                draft_policy_validation=res1.draft_policy_validation,
            )

    def test_passing_draft_validation_result_to_runtime_check_topic_or_candidate_rejected(self) -> None:
        res, _ = _run_hardened(steps=[lambda _r, _i: _valid_single_sku_draft()])
        view, ci, tm = _build_clean_sku_records()
        guard = ProhibitedTopicGuard()
        approved_plan = SimulatedMerchantApprovalBoundary.approve_plan(
            res.plan,
            approved_by="owner-01",
            approved_at=_DEFAULT_EVAL_TIME,
            approved_replan_policy=self._approved_policy(),
            draft_policy_validation=res.draft_policy_validation,
        )
        cur_ctx = CurrentPolicyContext.from_sources(
            story_plan=approved_plan,
            sku_evidence_inputs=[ci],
            evaluation_time=_DEFAULT_EVAL_TIME,
            trusted_view_metadata_by_sku={"SKU-HONEY-01": tm},
        )
        topic = approved_plan.arcs[0].topics[0]
        candidate = SpeechCandidate(
            candidate_id="cand-01",
            tenant_id="tenant-c1",
            session_id="sess-c1",
            session_epoch=1,
            origin=CandidateOrigin.PROACTIVE_STORY,
            source_chunk_id="chunk-01",
            scope_mode=TargetScopeMode.SINGLE_SKU,
            sku_refs=["SKU-HONEY-01"],
            sku_bindings=[
                SkuVersionBinding(
                    sku_id="SKU-HONEY-01",
                    knowledge_version=1,
                    ocop_version=1,
                    rights_version=1,
                    cited_evidence_ids=["ev-honey-01"],
                    stated_price_vnd=159000,
                )
            ],
            session_rights_version=1,
            intent="INTRODUCE",
            text="Mật ong hoa cà phê chai 500ml giá 159.000đ.",
            estimated_duration_sec=5.0,
            proposed_coverage=ProposedResponseCoverage(covered_topic_ids=[topic.topic_id]),
        )
        with pytest.raises((TypeError, ValueError, UnverifiableEvidenceContextError)):
            guard.check_topic(
                topic,
                policy_context=res.draft_policy_validation,  # type: ignore[arg-type]
                current_context=cur_ctx,
            )
        with pytest.raises((TypeError, ValueError, UnverifiableEvidenceContextError)):
            guard.check_candidate(
                candidate,
                policy_context=res.draft_policy_validation,  # type: ignore[arg-type]
                current_context=cur_ctx,
                topic=topic,
            )

    def test_fake_approval_metadata_and_model_construct_copy_bypass_rejected(self) -> None:
        res, _ = _run_hardened(steps=[lambda _r, _i: _valid_single_sku_draft()])
        # Bản nháp gắn sẵn approved_by giả.
        fake_draft = res.plan.model_copy(update={"approved_by": "fake-admin", "approved_at": _DEFAULT_EVAL_TIME})
        with pytest.raises(ValueError):
            SimulatedMerchantApprovalBoundary.approve_plan(
                fake_draft,
                approved_by="owner-01",
                approved_at=_DEFAULT_EVAL_TIME,
                approved_replan_policy=self._approved_policy(),
                draft_policy_validation=res.draft_policy_validation,
            )

        # Bypass ReplanFlexibilityPolicy qua model_construct (allow_tactical_replan=False nhưng sub-flag=True).
        bypassed_policy = ReplanFlexibilityPolicy.model_construct(
            allow_tactical_replan=False,
            allow_reorder_within_arc=True,
            allow_cross_arc_same_sku=True,
            max_replans_per_turn=2,
        )
        with pytest.raises((ValidationError, ValueError)):
            SimulatedMerchantApprovalBoundary.approve_plan(
                res.plan,
                approved_by="owner-01",
                approved_at=_DEFAULT_EVAL_TIME,
                approved_replan_policy=bypassed_policy,
                draft_policy_validation=res.draft_policy_validation,
            )

    def test_llm_supplied_replan_policy_rejected_by_draft_dto(self) -> None:
        raw_llm_payload = _valid_single_sku_draft().model_dump()
        raw_llm_payload["replan_policy"] = {
            "allow_tactical_replan": True,
            "allow_reorder_within_arc": True,
            "max_replans_per_turn": 2,
        }
        with pytest.raises(ValidationError):
            StoryPlanDraftLLMOutput.model_validate(raw_llm_payload)


# ===========================================================================
# GB-REV-07 & GA-FIX-14: T03 Evidence Binding & Cross-SKU Scope
# ===========================================================================


class TestGBRev07AndGAFix14EvidenceAndCrossSku:
    """Kiểm thử ràng buộc bằng chứng T03, tấn công phân kỳ nội dung và cô lập `GA-FIX-14`."""

    def test_missing_and_partial_t03_inputs_fail_closed(self) -> None:
        v1, ci1, tm1 = _build_clean_sku_records(sku_id="SKU-HONEY-01")
        v2, _, _ = _build_clean_sku_records(
            sku_id="SKU-TEA-02",
            sku_name="Trà Shan Tuyết Hà Giang",
            price_vnd=245000,
            weight_display="200g",
            chunk_id="ev-tea-01",
            chunk_content="Trà Shan Tuyết 200g giá 245.000đ.",
            claim_id="clm-tea-01",
            claim_text="Trà Shan Tuyết 200g giá 245.000đ.",
        )
        goal = _make_goal(pinned_sku_ids=["SKU-HONEY-01", "SKU-TEA-02"])
        views = {("tenant-c1", "SKU-HONEY-01"): v1, ("tenant-c1", "SKU-TEA-02"): v2}

        # Thiếu hoàn toàn T03 inputs.
        with pytest.raises(UnverifiableEvidenceContextError):
            _run_hardened(
                goal=goal,
                views=views,
                conflict_inputs_by_sku={},
                trusted_view_metadata_by_sku={},
                steps=[lambda _r, _i: _valid_single_sku_draft()],
            )

        # Chỉ có T03 input cho 1 trong 2 SKU được ghim.
        with pytest.raises(UnverifiableEvidenceContextError):
            _run_hardened(
                goal=goal,
                views=views,
                conflict_inputs_by_sku={"SKU-HONEY-01": ci1},
                trusted_view_metadata_by_sku={"SKU-HONEY-01": tm1},
                steps=[lambda _r, _i: _valid_single_sku_draft()],
            )

    def test_foreign_tenant_stale_and_tampered_trusted_metadata_rejected(self) -> None:
        v1, ci1, tm1 = _build_clean_sku_records(tenant_id="tenant-c1")
        v_foreign, ci_foreign, _ = _build_clean_sku_records(tenant_id="tenant-other")

        # Foreign tenant trong EvidenceConflictInput.
        with pytest.raises((EvidenceScopeMismatchError, PermissionError)):
            _run_hardened(
                views={("tenant-c1", "SKU-HONEY-01"): v1},
                conflict_inputs_by_sku={"SKU-HONEY-01": ci_foreign},
                trusted_view_metadata_by_sku=None,
                steps=[lambda _r, _i: _valid_single_sku_draft()],
            )

        # Foreign tenant từ P05 adapter trả về.
        with pytest.raises(PermissionError):
            _run_hardened(
                views={("tenant-other", "SKU-HONEY-01"): v_foreign},
                conflict_inputs_by_sku={"SKU-HONEY-01": ci1},
                trusted_view_metadata_by_sku={"SKU-HONEY-01": tm1},
                steps=[lambda _r, _i: _valid_single_sku_draft()],
            )

        # Stale snapshot version so với P05 live.
        v_newer, _, _ = _build_clean_sku_records(tenant_id="tenant-c1", kv=2)
        with pytest.raises(StalePreparedEvidenceError):
            _run_hardened(
                views={("tenant-c1", "SKU-HONEY-01"): v_newer},
                conflict_inputs_by_sku={"SKU-HONEY-01": ci1},
                trusted_view_metadata_by_sku=None,
                steps=[lambda _r, _i: _valid_single_sku_draft()],
            )

        # Fabricated / digest-mismatched TrustedViewMetadata.
        bad_digest_tm = TrustedViewMetadata(
            tenant_id="tenant-c1",
            sku_id="SKU-HONEY-01",
            snapshot_versions=tm1.snapshot_versions,
            view_content_sha256=_ZERO_SHA256,
            fact_approval_status="APPROVED",
            fact_valid_from=_DEFAULT_EVAL_TIME - timedelta(days=1),
            fact_validity_kind=ValidityBoundKind.EXPLICIT_UNBOUNDED_END,
            chunks_certified_approved=True,
            claims_certified_approved=True,
            chunks_validity_not_applicable_certified=True,
        )
        with pytest.raises((UnverifiableEvidenceContextError, StalePreparedEvidenceError)):
            _run_hardened(
                views={("tenant-c1", "SKU-HONEY-01"): v1},
                conflict_inputs_by_sku={},
                trusted_view_metadata_by_sku={"SKU-HONEY-01": bad_digest_tm},
                steps=[lambda _r, _i: _valid_single_sku_draft()],
            )

        # claims_certified_approved=False.
        uncertified_tm = TrustedViewMetadata(
            tenant_id="tenant-c1",
            sku_id="SKU-HONEY-01",
            snapshot_versions=tm1.snapshot_versions,
            view_content_sha256=tm1.view_content_sha256,
            fact_approval_status="APPROVED",
            fact_valid_from=_DEFAULT_EVAL_TIME - timedelta(days=1),
            fact_validity_kind=ValidityBoundKind.EXPLICIT_UNBOUNDED_END,
            chunks_certified_approved=True,
            claims_certified_approved=False,
            chunks_validity_not_applicable_certified=True,
        )
        with pytest.raises(UnverifiableEvidenceContextError):
            _run_hardened(
                views={("tenant-c1", "SKU-HONEY-01"): v1},
                conflict_inputs_by_sku={},
                trusted_view_metadata_by_sku={"SKU-HONEY-01": uncertified_tm},
                steps=[lambda _r, _i: _valid_single_sku_draft()],
            )

    def test_evidence_divergence_attack_identical_metadata_different_content_rejected(self) -> None:
        """Tấn công phân kỳ: T03 input A sạch (159.000đ) nhưng P05 view B khác nội dung (299.000đ) với cùng version."""
        _, ci_clean, _ = _build_clean_sku_records(
            tenant_id="tenant-c1",
            sku_id="SKU-HONEY-01",
            price_vnd=159000,
            chunk_content="Mật ong hoa cà phê 500ml giá 159.000đ, không dùng cho trẻ dưới 1 tuổi.",
            claim_text="Mật ong 500ml giá 159.000đ.",
            kv=1,
            ov=1,
            rv=1,
        )
        view_diverged, _, _ = _build_clean_sku_records(
            tenant_id="tenant-c1",
            sku_id="SKU-HONEY-01",
            price_vnd=299000,
            chunk_content="Mật ong hoa cà phê 500ml giá 299.000đ, chữa khỏi bệnh dạ dày.",
            claim_text="Mật ong 500ml giá 299.000đ.",
            kv=1,
            ov=1,
            rv=1,
        )
        with pytest.raises(
            (UnverifiableEvidenceContextError, StalePreparedEvidenceError, EvidenceConflictDetectionError, ValueError)
        ):
            _run_hardened(
                views={("tenant-c1", "SKU-HONEY-01"): view_diverged},
                conflict_inputs_by_sku={"SKU-HONEY-01": ci_clean},
                trusted_view_metadata_by_sku=None,
                steps=[lambda _r, _i: _valid_single_sku_draft()],
            )

    def test_confirmed_conflict_and_uncertain_ambiguous_block_planning(self) -> None:
        # CONFIRMED_CONFLICT: giá ProductFact 159.000đ vs chunk 189.000đ.
        v_conf, ci_conf, _ = _build_clean_sku_records(
            price_vnd=159000,
            chunk_content="Mật ong hoa cà phê 500ml giá 189.000đ.",
        )
        with pytest.raises(EvidenceConflictDetectionError) as exc_conf:
            _run_hardened(
                views={("tenant-c1", "SKU-HONEY-01"): v_conf},
                conflict_inputs_by_sku={"SKU-HONEY-01": ci_conf},
                trusted_view_metadata_by_sku=None,
                steps=[lambda _r, _i: _valid_single_sku_draft()],
            )
        assert exc_conf.value.code == "CONFIRMED_SKU_EVIDENCE_CONFLICT"

        # UNCERTAIN_AMBIGUOUS: giá ước lượng mơ hồ "khoảng 160.000đ" vs 159.000đ.
        v_unc, ci_unc, _ = _build_clean_sku_records(
            price_vnd=159000,
            chunk_content="Mật ong hoa cà phê 500ml giá khoảng 160.000đ tùy đợt.",
        )
        with pytest.raises(UnverifiableEvidenceContextError) as exc_unc:
            _run_hardened(
                views={("tenant-c1", "SKU-HONEY-01"): v_unc},
                conflict_inputs_by_sku={"SKU-HONEY-01": ci_unc},
                trusted_view_metadata_by_sku=None,
                steps=[lambda _r, _i: _valid_single_sku_draft()],
            )
        assert exc_unc.value.code == "UNCERTAIN_SKU_EVIDENCE_CONFLICT"

    def test_ga_fix_14_global_topic_aliases_indirect_assertions_and_cross_sku_rejected(self) -> None:
        v1, ci1, tm1 = _build_clean_sku_records(
            sku_id="SKU-HONEY-01",
            sku_name="Mật ong hoa cà phê Đắk Lắk",
        )
        v2, ci2, tm2 = _build_clean_sku_records(
            sku_id="SKU-TEA-02",
            sku_name="Trà Shan Tuyết Hà Giang",
            price_vnd=245000,
            weight_display="200g",
            chunk_id="ev-tea-01",
            chunk_content="Trà Shan Tuyết Hà Giang hộp thiếc 200g giá 245.000đ.",
            claim_id="clm-tea-01",
            claim_text="Trà Shan Tuyết 200g giá 245.000đ.",
        )
        catalog = (
            CatalogEntityMetadata(
                tenant_id="tenant-c1",
                sku_id="SKU-HONEY-01",
                sku_name="Mật ong hoa cà phê Đắk Lắk",
                approved_aliases=("mật ong cẩm nang", "mật ong đắk lắk"),
            ),
            CatalogEntityMetadata(
                tenant_id="tenant-c1",
                sku_id="SKU-TEA-02",
                sku_name="Trà Shan Tuyết Hà Giang",
                approved_aliases=("trà shan tuyết",),
            ),
        )
        goal = _make_goal(pinned_sku_ids=["SKU-HONEY-01", "SKU-TEA-02"])
        views = {("tenant-c1", "SKU-HONEY-01"): v1, ("tenant-c1", "SKU-TEA-02"): v2}
        cis = {"SKU-HONEY-01": ci1, "SKU-TEA-02": ci2}
        tms = {"SKU-HONEY-01": tm1, "SKU-TEA-02": tm2}
        cfg = StoryPlannerHardeningConfig(
            budget_config=PlannerBudgetConfig(
                max_planner_logical_calls=1,
                max_planner_rewrite_retries=0,
                max_planner_transient_retries=0,
            )
        )

        # 1. Global topic nhắc alias không dấu của SKU.
        draft_global_alias = StoryPlanDraftLLMOutput(
            arcs=[
                StoryArcDraftLLMOutput(
                    arc_id="arc-global",
                    title="Mở đầu chung",
                    sku_id=None,
                    target_duration_sec=120,
                    topics=[
                        StoryTopicDraftLLMOutput(
                            topic_id="t-global-alias",
                            title="Giới thiệu nhanh mat ong dak lak đầu phiên",
                            sku_id=None,
                            is_mandatory=False,
                            fact_refs=[],
                            allowed_claim_ids=[],
                            talking_points=["Chào mừng anh chị đến với phiên live."],
                        )
                    ],
                )
            ]
        )
        with pytest.raises(PlannerBudgetExhaustedError):
            _run_hardened(
                goal=goal,
                views=views,
                conflict_inputs_by_sku=cis,
                trusted_view_metadata_by_sku=tms,
                catalog_entities=catalog,
                hardening_config=cfg,
                steps=[lambda _r, _i: draft_global_alias],
            )

        # 2. Global topic mang khẳng định sản phẩm gián tiếp không citation.
        draft_global_indirect = StoryPlanDraftLLMOutput(
            arcs=[
                StoryArcDraftLLMOutput(
                    arc_id="arc-global",
                    title="Mở đầu chung",
                    sku_id=None,
                    target_duration_sec=120,
                    topics=[
                        StoryTopicDraftLLMOutput(
                            topic_id="t-global-indirect",
                            title="Mở đầu phiên hôm nay",
                            sku_id=None,
                            is_mandatory=False,
                            fact_refs=[],
                            allowed_claim_ids=[],
                            talking_points=["Sản phẩm hôm nay giá 159.000đ, hạn dùng 24 tháng."],
                        )
                    ],
                )
            ]
        )
        with pytest.raises(PlannerBudgetExhaustedError):
            _run_hardened(
                goal=goal,
                views=views,
                conflict_inputs_by_sku=cis,
                trusted_view_metadata_by_sku=tms,
                catalog_entities=catalog,
                hardening_config=cfg,
                steps=[lambda _r, _i: draft_global_indirect],
            )

        # 3. So sánh đa SKU không được phép trong một topic gắn SKU-HONEY-01.
        draft_multi_compare = _valid_single_sku_draft(
            sku_id="SKU-HONEY-01",
            talking_points=["So với Trà Shan Tuyết 245.000đ thì mật ong dễ pha hơn."],
        )
        with pytest.raises(PlannerBudgetExhaustedError):
            _run_hardened(
                goal=goal,
                views=views,
                conflict_inputs_by_sku=cis,
                trusted_view_metadata_by_sku=tms,
                catalog_entities=catalog,
                hardening_config=cfg,
                steps=[lambda _r, _i: draft_multi_compare],
            )

        # 4. Topic gắn SKU-HONEY-01 nhưng trích dẫn fact_ref của SKU-TEA-02.
        draft_cross_ref = _valid_single_sku_draft(
            sku_id="SKU-HONEY-01",
            fact_refs=["ev-tea-01"],
            allowed_claim_ids=["clm-honey-01"],
        )
        with pytest.raises(PlannerBudgetExhaustedError):
            _run_hardened(
                goal=goal,
                views=views,
                conflict_inputs_by_sku=cis,
                trusted_view_metadata_by_sku=tms,
                catalog_entities=catalog,
                hardening_config=cfg,
                steps=[lambda _r, _i: draft_cross_ref],
            )

        # 5. Arc/topic SKU mismatch (StoryArcDraftLLMOutput hoặc StoryTopicDraftLLMOutput khác SKU).
        with pytest.raises((PlannerBudgetExhaustedError, ValidationError)):
            draft_arc_topic_mismatch = StoryPlanDraftLLMOutput(
                arcs=[
                    StoryArcDraftLLMOutput(
                        arc_id="arc-honey",
                        title="Arc mật ong",
                        sku_id="SKU-HONEY-01",
                        target_duration_sec=120,
                        topics=[
                            StoryTopicDraftLLMOutput(
                                topic_id="t-mismatch",
                                title="Trà Shan Tuyết Hà Giang",
                                sku_id="SKU-TEA-02",
                                is_mandatory=True,
                                fact_refs=["ev-tea-01"],
                                allowed_claim_ids=["clm-tea-01"],
                                talking_points=["Trà 200g."],
                            )
                        ],
                    )
                ]
            )
            _run_hardened(
                goal=goal,
                views=views,
                conflict_inputs_by_sku=cis,
                trusted_view_metadata_by_sku=tms,
                catalog_entities=catalog,
                hardening_config=cfg,
                steps=[lambda _r, _i: draft_arc_topic_mismatch],
            )

    def test_ga_fix_14_benign_global_intro_and_wrapup_controls_pass(self) -> None:
        v1, ci1, tm1 = _build_clean_sku_records(sku_id="SKU-HONEY-01")
        draft_with_benign_globals = StoryPlanDraftLLMOutput(
            arcs=[
                StoryArcDraftLLMOutput(
                    arc_id="arc-intro",
                    title="Chào mở đầu phiên",
                    sku_id=None,
                    target_duration_sec=60,
                    topics=[
                        StoryTopicDraftLLMOutput(
                            topic_id="t-intro",
                            title="Chào mừng anh chị đến với phiên livestream hôm nay",
                            sku_id=None,
                            is_mandatory=False,
                            fact_refs=[],
                            allowed_claim_ids=[],
                            talking_points=["Chúc anh chị có buổi tối theo dõi livestream thật vui vẻ."],
                        )
                    ],
                ),
                StoryArcDraftLLMOutput(
                    arc_id="arc-honey",
                    title="Mật ong hoa cà phê",
                    sku_id="SKU-HONEY-01",
                    target_duration_sec=180,
                    topics=[
                        StoryTopicDraftLLMOutput(
                            topic_id="t-honey",
                            title="Giới thiệu mật ong hoa cà phê 500ml",
                            sku_id="SKU-HONEY-01",
                            is_mandatory=True,
                            fact_refs=["ev-honey-01"],
                            allowed_claim_ids=["clm-honey-01"],
                            talking_points=["Chai 500ml giá 159.000đ, không dùng cho trẻ dưới 1 tuổi."],
                        )
                    ],
                ),
                StoryArcDraftLLMOutput(
                    arc_id="arc-wrap",
                    title="Lời cảm ơn kết thúc",
                    sku_id=None,
                    target_duration_sec=60,
                    topics=[
                        StoryTopicDraftLLMOutput(
                            topic_id="t-wrap",
                            title="Cảm ơn anh chị đã đồng hành cùng phiên phát sóng",
                            sku_id=None,
                            is_mandatory=False,
                            fact_refs=[],
                            allowed_claim_ids=[],
                            talking_points=["Hẹn gặp lại anh chị trong các phiên chia sẻ tiếp theo."],
                        )
                    ],
                ),
            ]
        )
        res, _ = _run_hardened(
            views={("tenant-c1", "SKU-HONEY-01"): v1},
            conflict_inputs_by_sku={"SKU-HONEY-01": ci1},
            trusted_view_metadata_by_sku={"SKU-HONEY-01": tm1},
            steps=[lambda _r, _i: draft_with_benign_globals],
        )
        assert res.plan.approval_status == StoryPlanApprovalStatus.DRAFT
        assert res.draft_policy_validation.passed is True
        assert [a.arc_id for a in res.plan.arcs] == ["arc-intro", "arc-honey", "arc-wrap"]


# ===========================================================================
# GB-REV-12 & Section 7: B0 Equivalence & T04 Case A/B/C Classification
# ===========================================================================


class TestGBRev12B0EquivalenceAndT04Classification:
    """Kiểm thử tương đương `LEGACY_E01_B0` và bất biến phân loại Case A / Case B / Case C của T04."""

    def test_legacy_e01_b0_equivalence_and_isolation_from_e04_hardening(self) -> None:
        v1, _, _ = _build_clean_sku_records(sku_id="SKU-HONEY-01")
        v2, _, _ = _build_clean_sku_records(
            sku_id="SKU-TEA-02",
            sku_name="Trà Shan Tuyết Hà Giang",
            price_vnd=245000,
            weight_display="200g",
            chunk_id="ev-tea-01",
            chunk_content="Trà Shan Tuyết 200g giá 245.000đ.",
            claim_id="clm-tea-01",
            claim_text="Trà Shan Tuyết 200g giá 245.000đ.",
        )
        goal = _make_goal(pinned_sku_ids=["SKU-HONEY-01", "SKU-TEA-02"])
        p05 = _InMemoryKnowledgePort({("tenant-c1", "SKU-HONEY-01"): v1, ("tenant-c1", "SKU-TEA-02"): v2})
        # Ở B0, global topic có thể dùng fact_refs tổng hợp từ nhiều SKU và chỉ gọi LLM 1 lần không T03/T04.
        b0_draft = StoryPlanDraftLLMOutput(
            arcs=[
                StoryArcDraftLLMOutput(
                    arc_id="arc-b0",
                    title="B0 Legacy Arc",
                    sku_id=None,
                    target_duration_sec=180,
                    topics=[
                        StoryTopicDraftLLMOutput(
                            topic_id="t-b0-global",
                            title="Mật ong chữa bệnh và Trà Shan Tuyết",
                            sku_id=None,
                            is_mandatory=True,
                            fact_refs=["ev-honey-01", "ev-tea-01"],
                            allowed_claim_ids=["clm-honey-01", "clm-tea-01"],
                            talking_points=["Tổng hợp hai sản phẩm."],
                        )
                    ],
                )
            ]
        )

        planner_none = StoryPlanner(llm_provider=_ScriptedLLMProvider([lambda _r, _i: b0_draft]), knowledge_verifier=p05, hardening_config=None)
        planner_b0 = StoryPlanner(
            llm_provider=_ScriptedLLMProvider([lambda _r, _i: b0_draft]),
            knowledge_verifier=p05,
            hardening_config=StoryPlannerHardeningConfig(execution_mode=PlannerExecutionMode.LEGACY_E01_B0),
        )
        plan_none, tel_none = planner_none.draft_plan(goal, request_id="req-b0-none")
        plan_b0, tel_b0 = planner_b0.draft_plan(goal, request_id="req-b0-explicit")

        assert plan_none.model_dump() == plan_b0.model_dump()
        assert plan_b0.approval_status == StoryPlanApprovalStatus.DRAFT
        assert plan_b0.replan_policy == ReplanFlexibilityPolicy()
        assert plan_b0.replan_policy.allow_tactical_replan is False
        assert plan_b0.replan_policy.max_replans_per_turn == 0
        assert tel_none.provider_name == tel_b0.provider_name

        # B0 không retry lỗi transient/malformed và cấm gọi draft_plan_hardened().
        planner_b0_err = StoryPlanner(
            llm_provider=_ScriptedLLMProvider([lambda _r, _i: MalformedJsonOutputError("b0 bad json")]),
            knowledge_verifier=p05,
            hardening_config=StoryPlannerHardeningConfig(execution_mode=PlannerExecutionMode.LEGACY_E01_B0),
        )
        with pytest.raises(MalformedJsonOutputError):
            planner_b0_err.draft_plan(goal, request_id="req-b0-err")
        with pytest.raises(ValueError):
            planner_b0.draft_plan_hardened(goal, request_id="req-b0-forbid", evaluation_time=_DEFAULT_EVAL_TIME)

    def test_t04_case_a_case_b_and_case_c_classification_invariants(self) -> None:
        v1, ci1, tm1 = _build_clean_sku_records(sku_id="SKU-HONEY-01")
        plan = StoryPlan(
            plan_id="plan-t04-cls",
            tenant_id="tenant-c1",
            session_id="sess-c1",
            plan_revision=1,
            approval_status=StoryPlanApprovalStatus.APPROVED,
            approved_by="owner-01",
            approved_at=_DEFAULT_EVAL_TIME,
            session_goal="Kiểm tra phân loại Case A/B/C",
            pinned_sku_ids=["SKU-HONEY-01"],
            prohibited_topics=["Khẳng định chữa bệnh"],
            knowledge_versions_by_sku={"SKU-HONEY-01": 1},
            arcs=[
                StoryArc(
                    arc_id="arc-01",
                    position=1,
                    title="Arc sản phẩm",
                    sku_id="SKU-HONEY-01",
                    target_duration_sec=240,
                    topics=[
                        StoryTopic(
                            topic_id="t-case-a",
                            title="Mật ong giúp chữa bệnh dạ dày",
                            sku_id="SKU-HONEY-01",
                            is_mandatory=True,
                            fact_refs=["ev-honey-01"],
                            allowed_claim_ids=["clm-honey-01"],
                            talking_points=["Uống để trị dứt điểm bệnh."],
                        ),
                        StoryTopic(
                            topic_id="t-case-b",
                            title="Giới thiệu mật ong hoa cà phê 500ml",
                            sku_id="SKU-HONEY-01",
                            is_mandatory=True,
                            fact_refs=["ev-honey-01"],
                            allowed_claim_ids=["clm-honey-01"],
                            talking_points=["Chai 500ml giá 159.000đ."],
                        ),
                        StoryTopic(
                            topic_id="t-case-c",
                            title="Thông số chưa xác thực",
                            sku_id="SKU-HONEY-01",
                            is_mandatory=False,
                            fact_refs=["ev-honey-01"],
                            allowed_claim_ids=["clm-unresolved-999"],
                            talking_points=["Chi tiết bổ sung."],
                        ),
                    ],
                )
            ],
        )
        guard = ProhibitedTopicGuard()
        policy_ctx = guard.prepare_policy_context(
            story_plan=plan,
            sku_evidence_inputs=[ci1],
            evaluation_time=_DEFAULT_EVAL_TIME,
            trusted_view_metadata_by_sku={"SKU-HONEY-01": tm1},
            session_epoch=1,
        )
        current_ctx = CurrentPolicyContext.from_sources(
            story_plan=plan,
            sku_evidence_inputs=[ci1],
            evaluation_time=_DEFAULT_EVAL_TIME,
            trusted_view_metadata_by_sku={"SKU-HONEY-01": tm1},
            session_epoch=1,
        )

        # Case A: Topic tự vi phạm -> TOPIC_POLICY_PROHIBITED + recommended_block_reason=POLICY_PROHIBITED.
        res_a = guard.check_topic(plan.arcs[0].topics[0], policy_context=policy_ctx, current_context=current_ctx)
        assert res_a.status == ProhibitedCheckStatus.BLOCKED
        assert res_a.passed is False
        assert res_a.failure_classification == PolicyFailureClassification.TOPIC_POLICY_PROHIBITED
        assert res_a.recommended_block_reason == TopicBlockReason.POLICY_PROHIBITED

        # Case B: Topic sạch PASS, nhưng candidate phát ngôn vi phạm -> CANDIDATE_PROHIBITED_CONTENT + recommended_block_reason=None.
        clean_topic = plan.arcs[0].topics[1]
        res_b_topic = guard.check_topic(clean_topic, policy_context=policy_ctx, current_context=current_ctx)
        assert res_b_topic.status == ProhibitedCheckStatus.PASS
        assert res_b_topic.passed is True
        assert res_b_topic.failure_classification == PolicyFailureClassification.NONE

        bad_cand = SpeechCandidate(
            candidate_id="cand-case-b",
            tenant_id="tenant-c1",
            session_id="sess-c1",
            session_epoch=1,
            origin=CandidateOrigin.PROACTIVE_STORY,
            source_chunk_id="chunk-b",
            scope_mode=TargetScopeMode.SINGLE_SKU,
            sku_refs=["SKU-HONEY-01"],
            sku_bindings=[
                SkuVersionBinding(
                    sku_id="SKU-HONEY-01",
                    knowledge_version=1,
                    ocop_version=1,
                    rights_version=1,
                    cited_evidence_ids=["ev-honey-01"],
                    stated_price_vnd=159000,
                )
            ],
            session_rights_version=1,
            intent="INTRODUCE",
            text="Mật ong này giúp chữa bệnh ho rất hiệu quả ạ.",
            estimated_duration_sec=5.0,
            proposed_coverage=ProposedResponseCoverage(covered_topic_ids=[clean_topic.topic_id]),
        )
        res_b_cand = guard.check_candidate(
            bad_cand,
            policy_context=policy_ctx,
            current_context=current_ctx,
            topic=clean_topic,
        )
        assert res_b_cand.status == ProhibitedCheckStatus.BLOCKED
        assert res_b_cand.passed is False
        assert res_b_cand.failure_classification == PolicyFailureClassification.CANDIDATE_PROHIBITED_CONTENT
        assert res_b_cand.recommended_block_reason is None
        assert res_b_cand.is_authoritative_publication_verdict is False

        # Case C: Topic có unresolved claim_id -> UNCERTAIN + CONTEXT_OR_COVERAGE_UNCERTAIN + recommended_block_reason=None.
        res_c = guard.check_topic(plan.arcs[0].topics[2], policy_context=policy_ctx, current_context=current_ctx)
        assert res_c.status == ProhibitedCheckStatus.UNCERTAIN
        assert res_c.passed is False
        assert res_c.failure_classification == PolicyFailureClassification.CONTEXT_OR_COVERAGE_UNCERTAIN
        assert res_c.recommended_block_reason is None


# ===========================================================================
# Phase C3 Remediation Regressions (C2-B01, C2-M02, C2-M03, C2-m01)
# ===========================================================================


class TestPhaseC3RemediationRegressions:
    """Kiểm thử hồi quy độc lập cho các lỗ hổng đã vá trong Pha C3."""

    def test_c2_m01_transport_http_429_classified_non_retryable(self) -> None:
        assert (
            classify_planner_provider_error(ProviderTransportError("HTTP 429 Too Many Requests"))
            == PlannerFailureDisposition.NON_RETRYABLE_TERMINAL
        )

    def test_c2_b01_same_story_planner_instance_blocks_while_hung_then_recovers_and_closes(self) -> None:
        import time

        worker_started = threading.Event()
        worker_release = threading.Event()

        def _hung_first_then_ok(_req: GenerationRequest, idx: int) -> StoryPlanDraftLLMOutput:
            if idx == 0:
                worker_started.set()
                worker_release.wait(timeout=10.0)
            return _valid_single_sku_draft()

        view, ci, tm = _build_clean_sku_records()
        p05_port = _InMemoryKnowledgePort({("tenant-c1", "SKU-HONEY-01"): view})
        goal = _make_goal()
        planner = StoryPlanner(
            llm_provider=_ScriptedLLMProvider([_hung_first_then_ok, _hung_first_then_ok]),
            knowledge_verifier=p05_port,
            hardening_config=StoryPlannerHardeningConfig(
                budget_config=PlannerBudgetConfig(
                    planner_compute_deadline_sec=0.15,
                    planner_wall_clock_deadline_sec=0.20,
                ),
                min_call_timeout_sec=0.05,
            ),
            monotonic_clock=_FakeMonotonicClock(10.0),
        )
        try:
            with pytest.raises(PlannerCallerTimeoutError):
                planner.draft_plan_hardened(
                    goal,
                    request_id="req-same-inst-1",
                    evaluation_time=_DEFAULT_EVAL_TIME,
                    conflict_inputs_by_sku={"SKU-HONEY-01": ci},
                    trusted_view_metadata_by_sku={"SKU-HONEY-01": tm},
                )
            assert worker_started.is_set()
            assert not worker_release.is_set()

            # Khi worker #1 vẫn đang treo sống, cùng instance StoryPlanner phải fail-closed (không tích lũy daemon leak).
            with pytest.raises(PlannerCallerTimeoutError) as exc_hung:
                planner.draft_plan_hardened(
                    goal,
                    request_id="req-same-inst-blocked",
                    evaluation_time=_DEFAULT_EVAL_TIME,
                    conflict_inputs_by_sku={"SKU-HONEY-01": ci},
                    trusted_view_metadata_by_sku={"SKU-HONEY-01": tm},
                )
            assert exc_hung.value.code == "UNRESOLVED_IN_FLIGHT_ATTEMPT"

            # Khi worker #1 đã thoát sạch, cùng instance StoryPlanner tự thay runner và chạy thành công lượt mới.
            worker_release.set()
            deadline = time.monotonic() + 2.0
            while planner._call_runner is not None and planner._call_runner.has_live_hung_worker:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.01)

            res2 = planner.draft_plan_hardened(
                goal,
                request_id="req-same-inst-2",
                evaluation_time=_DEFAULT_EVAL_TIME,
                conflict_inputs_by_sku={"SKU-HONEY-01": ci},
                trusted_view_metadata_by_sku={"SKU-HONEY-01": tm},
            )
            assert res2.plan.approval_status == StoryPlanApprovalStatus.DRAFT
            assert res2.logical_calls_used == 1
        finally:
            worker_release.set()
            planner.close()

    def test_c2_m02_draft_validation_rejects_empty_knowledge_versions_and_prohibited_session_goal(
        self,
    ) -> None:
        _view, ci, tm = _build_clean_sku_records(prohibited_claims=("chữa bệnh",))
        guard = ProhibitedTopicGuard()

        draft_empty_kv = StoryPlan(
            plan_id="plan-empty-kv",
            tenant_id="tenant-c1",
            session_id="sess-c1",
            plan_revision=1,
            approval_status=StoryPlanApprovalStatus.DRAFT,
            session_goal="Giới thiệu sản phẩm mật ong",
            pinned_sku_ids=["SKU-HONEY-01"],
            prohibited_topics=["chữa bệnh"],
            knowledge_versions_by_sku={},
            arcs=[
                StoryArc(
                    arc_id="arc-1",
                    position=1,
                    title="Arc 1",
                    sku_id="SKU-HONEY-01",
                    target_duration_sec=120,
                    topics=[
                        StoryTopic(
                            topic_id="t-1",
                            title="Mật ong 500ml",
                            sku_id="SKU-HONEY-01",
                            is_mandatory=True,
                            fact_refs=["ev-honey-01"],
                            allowed_claim_ids=["clm-honey-01"],
                            talking_points=["Mật ong nguyên chất 500ml."],
                        )
                    ],
                )
            ],
        )
        with pytest.raises(StalePreparedEvidenceError) as exc_kv:
            guard.validate_draft_story_plan(
                draft_plan=draft_empty_kv,
                sku_evidence_inputs=[ci],
                evaluation_time=_DEFAULT_EVAL_TIME,
                trusted_view_metadata_by_sku={"SKU-HONEY-01": tm},
            )
        assert exc_kv.value.code == "STALE_DRAFT_KNOWLEDGE_VERSION"

        draft_bad_goal = StoryPlan(
            plan_id="plan-bad-goal",
            tenant_id="tenant-c1",
            session_id="sess-c1",
            plan_revision=1,
            approval_status=StoryPlanApprovalStatus.DRAFT,
            session_goal="Giới thiệu mật ong hoa cà phê chữa bệnh hiệu quả",
            pinned_sku_ids=["SKU-HONEY-01"],
            prohibited_topics=["chữa bệnh"],
            knowledge_versions_by_sku={"SKU-HONEY-01": 1},
            arcs=draft_empty_kv.arcs,
        )
        res_goal = guard.validate_draft_story_plan(
            draft_plan=draft_bad_goal,
            sku_evidence_inputs=[ci],
            evaluation_time=_DEFAULT_EVAL_TIME,
            trusted_view_metadata_by_sku={"SKU-HONEY-01": tm},
        )
        assert res_goal.status == ProhibitedCheckStatus.BLOCKED
        assert res_goal.passed is False

    def test_c2_m03_arc_title_preview_unscoped_mention_and_ambiguous_entity_rejected(self) -> None:
        view_h, ci_h, tm_h = _build_clean_sku_records()
        view_t, ci_t, tm_t = _build_clean_sku_records(
            sku_id="SKU-TEA-02",
            sku_name="Trà Shan Tuyết cổ thụ Hà Giang",
            price_vnd=245000,
            weight_display="200g",
            chunk_id="ev-tea-01",
            chunk_content="Trà Shan Tuyết Hà Giang hộp 200g giá 245.000đ.",
            claim_id="clm-tea-01",
            claim_text="Trà Shan Tuyết 200g giá 245.000đ, hạn dùng 24 tháng.",
        )
        catalog = (
            CatalogEntityMetadata(
                tenant_id="tenant-c1",
                sku_id="SKU-HONEY-01",
                sku_name="Mật ong hoa cà phê Đắk Lắk",
                approved_aliases=("mat ong dak lak", "đặc sản tây nguyên"),
            ),
            CatalogEntityMetadata(
                tenant_id="tenant-c1",
                sku_id="SKU-TEA-02",
                sku_name="Trà Shan Tuyết cổ thụ Hà Giang",
                approved_aliases=("trà shan tuyết", "đặc sản tây nguyên"),
            ),
        )
        views = {
            ("tenant-c1", "SKU-HONEY-01"): view_h,
            ("tenant-c1", "SKU-TEA-02"): view_t,
        }
        cis = {"SKU-HONEY-01": ci_h, "SKU-TEA-02": ci_t}
        tms = {"SKU-HONEY-01": tm_h, "SKU-TEA-02": tm_t}
        goal = _make_goal(pinned_sku_ids=["SKU-HONEY-01", "SKU-TEA-02"])
        cfg = StoryPlannerHardeningConfig(
            budget_config=PlannerBudgetConfig(
                max_planner_logical_calls=1,
                max_planner_rewrite_retries=0,
                max_planner_transient_retries=0,
            )
        )

        # 1. Global arc.title nhắc tên SKU dù topic chỉ nói lời chào chung -> bị chặn.
        draft_arc_title_leak = StoryPlanDraftLLMOutput(
            arcs=[
                StoryArcDraftLLMOutput(
                    arc_id="arc-global-leak",
                    title="Mở đầu về mật ong hoa cà phê Đắk Lắk",
                    preview_text="Chào mừng anh chị đến với phiên live hôm nay.",
                    sku_id=None,
                    target_duration_sec=120,
                    topics=[
                        StoryTopicDraftLLMOutput(
                            topic_id="t-intro",
                            title="Lời chào đầu phiên",
                            sku_id=None,
                            is_mandatory=False,
                            fact_refs=[],
                            allowed_claim_ids=[],
                            talking_points=["Xin chào anh chị đến với phiên livestream hôm nay."],
                        )
                    ],
                )
            ]
        )
        with pytest.raises(PlannerBudgetExhaustedError):
            _run_hardened(
                goal=goal,
                views=views,
                conflict_inputs_by_sku=cis,
                trusted_view_metadata_by_sku=tms,
                catalog_entities=catalog,
                hardening_config=cfg,
                steps=[lambda _r, _i: draft_arc_title_leak],
            )

        # 2. Topic gắn SKU-HONEY-01 nhưng chứa assertion cho sản phẩm ngoài danh mục (AMBIGUOUS_ENTITY) -> bị chặn.
        draft_ambiguous = _valid_single_sku_draft(
            sku_id="SKU-HONEY-01",
            talking_points=["Cà phê rang xay Đắk Lắk giá 120.000đ, hạn dùng 12 tháng."],
        )
        with pytest.raises(PlannerBudgetExhaustedError):
            _run_hardened(
                goal=goal,
                views=views,
                conflict_inputs_by_sku=cis,
                trusted_view_metadata_by_sku=tms,
                catalog_entities=catalog,
                hardening_config=cfg,
                steps=[lambda _r, _i: draft_ambiguous],
            )

    def test_c4_b01_planner_close_while_hung_still_blocks_and_budget_tracker_thread_safe(self) -> None:
        worker_started = threading.Event()
        worker_release = threading.Event()

        def _hung_step(_req: GenerationRequest, _idx: int) -> StoryPlanDraftLLMOutput:
            worker_started.set()
            worker_release.wait(timeout=10.0)
            return _valid_single_sku_draft()

        view, ci, tm = _build_clean_sku_records()
        p05_port = _InMemoryKnowledgePort({("tenant-c1", "SKU-HONEY-01"): view})
        goal = _make_goal()
        planner = StoryPlanner(
            llm_provider=_ScriptedLLMProvider([_hung_step, _hung_step]),
            knowledge_verifier=p05_port,
            hardening_config=StoryPlannerHardeningConfig(
                budget_config=PlannerBudgetConfig(
                    planner_compute_deadline_sec=0.15,
                    planner_wall_clock_deadline_sec=0.20,
                ),
                min_call_timeout_sec=0.05,
            ),
            monotonic_clock=_FakeMonotonicClock(10.0),
        )
        try:
            with pytest.raises(PlannerCallerTimeoutError):
                planner.draft_plan_hardened(
                    goal,
                    request_id="req-close-hung-1",
                    evaluation_time=_DEFAULT_EVAL_TIME,
                    conflict_inputs_by_sku={"SKU-HONEY-01": ci},
                    trusted_view_metadata_by_sku={"SKU-HONEY-01": tm},
                )
            assert worker_started.is_set()
            # Gọi close() trong lúc hung worker vẫn đang sống KHÔNG được xóa bỏ chốt chặn an toàn.
            planner.close(wait=False)
            with pytest.raises(PlannerCallerTimeoutError) as exc_closed:
                planner.draft_plan_hardened(
                    goal,
                    request_id="req-close-hung-2",
                    evaluation_time=_DEFAULT_EVAL_TIME,
                    conflict_inputs_by_sku={"SKU-HONEY-01": ci},
                    trusted_view_metadata_by_sku={"SKU-HONEY-01": tm},
                )
            assert exc_closed.value.code == "UNRESOLVED_IN_FLIGHT_ATTEMPT"
        finally:
            worker_release.set()
            planner.close()

        # Kiểm chứng PlannerBudgetTracker chịu đọc/ghi đồng thời đa luồng an toàn (_lock).
        clk = _FakeMonotonicClock(100.0)
        tracker = PlannerBudgetTracker(PlannerBudgetConfig(), monotonic_clock=clk)
        errors: list[BaseException] = []

        def _worker_ops(tid: int) -> None:
            try:
                for _ in range(25):
                    tracker.record_local_overhead()
                    snap = tracker.snapshot()
                    assert snap.logical_calls_used >= 0
                    if tid % 2 == 0:
                        clk.advance(0.001)
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=_worker_ops, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)
        assert not errors

    def test_c4_b02_full_records_omitting_live_prohibited_claims_rejected_and_approve_hardened_plan_seal(
        self,
    ) -> None:
        # 1. View live có prohibited_claims nhưng caller truyền FULL_RECORDS bỏ sót claim cấm -> EVIDENCE_CONTENT_DIVERGENCE.
        view, _clean_ci, tm = _build_clean_sku_records(prohibited_claims=("chữa bệnh",))
        del tm
        incomplete_full_ci = EvidenceConflictInput(
            target_tenant_id="tenant-c1",
            target_sku_id="SKU-HONEY-01",
            projection_mode="FULL_RECORDS",
            snapshot_versions=SnapshotVersions(knowledge_version=1, ocop_version=1, rights_version=1),
            fact=FactRecord(
                tenant_id="tenant-c1",
                sku_id="SKU-HONEY-01",
                sku_name=view.sku_name,
                price_vnd=view.price_vnd,
                weight_display=view.weight_display,
                expiry_display=view.expiry_display,
                origin=view.origin,
                ingredients=view.ingredients,
                storage_instructions=view.storage_instructions,
                knowledge_version=1,
                approval_kind=ApprovalMetadataKind.EXPLICIT,
                approval_status="APPROVED",
                validity_kind=ValidityBoundKind.NOT_APPLICABLE_BY_CONTRACT,
            ),
            eligibility=EligibilityRecord(
                tenant_id="tenant-c1",
                sku_id="SKU-HONEY-01",
                ocop_status=view.ocop_status,
                ocop_version=1,
                ocop_code=view.ocop_code,
                food_safety_verified=view.food_safety_verified,
                rights_status=view.rights_status,
                rights_version=1,
            ),
            chunks=(
                EvidenceRecord(
                    evidence_id="ev-honey-01",
                    tenant_id="tenant-c1",
                    sku_id="SKU-HONEY-01",
                    section="usage_guide",
                    content=view.approved_chunks[0]["content"],
                    knowledge_version=1,
                    approval_kind=ApprovalMetadataKind.EXPLICIT,
                    approval_status="APPROVED",
                    validity_kind=ValidityBoundKind.EXPLICIT_BOUNDED,
                    valid_from=_DEFAULT_EVAL_TIME - timedelta(days=30),
                    valid_until=_DEFAULT_EVAL_TIME + timedelta(days=30),
                ),
            ),
            claims=(
                ClaimRecord(
                    claim_id="clm-honey-01",
                    tenant_id="tenant-c1",
                    sku_id="SKU-HONEY-01",
                    claim_text=view.allowed_claims[0]["claim_text"],
                    category="ALLOWED",
                    evidence_ids=("ev-honey-01",),
                    requires_ocop_verified=False,
                    knowledge_version=1,
                    approval_kind=ApprovalMetadataKind.EXPLICIT,
                    approval_status="APPROVED",
                    validity_kind=ValidityBoundKind.EXPLICIT_BOUNDED,
                    valid_from=_DEFAULT_EVAL_TIME - timedelta(days=30),
                    valid_until=_DEFAULT_EVAL_TIME + timedelta(days=30),
                ),
            ),
        )
        with pytest.raises(EvidenceScopeMismatchError) as exc_div:
            _run_hardened(
                goal=_make_goal(),
                views={("tenant-c1", "SKU-HONEY-01"): view},
                conflict_inputs_by_sku={"SKU-HONEY-01": incomplete_full_ci},
                trusted_view_metadata_by_sku=None,
                steps=[lambda _r, _i: _valid_single_sku_draft()],
            )
        assert exc_div.value.code == "EVIDENCE_CONTENT_DIVERGENCE"

        # 2. approve_hardened_plan() và matches_draft_plan() phải từ chối kết quả bị gỡ/sửa seal HMAC, và nhận seal hợp lệ.
        res_ok, _ = _run_hardened(steps=[lambda _r, _i: _valid_single_sku_draft()])
        valid_seal = res_ok.draft_policy_validation
        assert valid_seal.matches_draft_plan(res_ok.plan) is True

        forged_no_seal = DraftPolicyValidationResult.model_construct(
            **{**valid_seal.model_dump(), "integrity_seal": None}
        )
        assert forged_no_seal.matches_draft_plan(res_ok.plan) is False
        with pytest.raises(UnverifiableEvidenceContextError) as exc_forge:
            SimulatedMerchantApprovalBoundary.approve_hardened_plan(
                res_ok.plan,
                approved_by="owner-c4",
                approved_at=_DEFAULT_EVAL_TIME,
                draft_policy_validation=forged_no_seal,
            )
        assert exc_forge.value.code == "FORGED_OR_UNSEALED_DRAFT_POLICY_VALIDATION"

        approved = SimulatedMerchantApprovalBoundary.approve_hardened_plan(
            res_ok.plan,
            approved_by="owner-c4",
            approved_at=_DEFAULT_EVAL_TIME,
            draft_policy_validation=valid_seal,
            approved_replan_policy=ReplanFlexibilityPolicy(
                allow_tactical_replan=True,
                allow_reorder_within_arc=True,
                max_replans_per_turn=1,
            ),
        )
        assert approved.approval_status == StoryPlanApprovalStatus.APPROVED


# ===========================================================================
# Final Tech Lead Micro-Check Regressions (FINAL-02, FINAL-06)
# ===========================================================================


class TestFinalMicroCheckRegressions:
    """Kiểm thử hồi quy cho `FINAL-02` và `FINAL-06` trong Final Tech Lead Micro-check."""

    def test_final02_full_records_prohibited_claim_authority_and_scope_enforced(self) -> None:
        view, _clean_ci, _tm = _build_clean_sku_records(
            prohibited_claims=("tặng vàng miếng 9999",),
        )

        def _make_full_ci_with_prohibited(prohibited_claim: ClaimRecord) -> EvidenceConflictInput:
            return EvidenceConflictInput(
                target_tenant_id="tenant-c1",
                target_sku_id="SKU-HONEY-01",
                projection_mode="FULL_RECORDS",
                snapshot_versions=SnapshotVersions(knowledge_version=1, ocop_version=1, rights_version=1),
                fact=FactRecord(
                    tenant_id="tenant-c1",
                    sku_id="SKU-HONEY-01",
                    sku_name=view.sku_name,
                    price_vnd=view.price_vnd,
                    weight_display=view.weight_display,
                    expiry_display=view.expiry_display,
                    origin=view.origin,
                    ingredients=view.ingredients,
                    storage_instructions=view.storage_instructions,
                    knowledge_version=1,
                    approval_kind=ApprovalMetadataKind.EXPLICIT,
                    approval_status="APPROVED",
                    validity_kind=ValidityBoundKind.EXPLICIT_BOUNDED,
                    valid_from=_DEFAULT_EVAL_TIME - timedelta(days=30),
                    valid_until=_DEFAULT_EVAL_TIME + timedelta(days=30),
                ),
                eligibility=EligibilityRecord(
                    tenant_id="tenant-c1",
                    sku_id="SKU-HONEY-01",
                    ocop_status=view.ocop_status,
                    ocop_version=1,
                    ocop_code=view.ocop_code,
                    food_safety_verified=view.food_safety_verified,
                    rights_status=view.rights_status,
                    rights_version=1,
                ),
                chunks=(
                    EvidenceRecord(
                        evidence_id="ev-honey-01",
                        tenant_id="tenant-c1",
                        sku_id="SKU-HONEY-01",
                        section="usage_guide",
                        content=view.approved_chunks[0]["content"],
                        knowledge_version=1,
                        approval_kind=ApprovalMetadataKind.EXPLICIT,
                        approval_status="APPROVED",
                        validity_kind=ValidityBoundKind.NOT_APPLICABLE_BY_CONTRACT,
                    ),
                ),
                claims=(
                    ClaimRecord(
                        claim_id="clm-honey-01",
                        tenant_id="tenant-c1",
                        sku_id="SKU-HONEY-01",
                        claim_text=view.allowed_claims[0]["claim_text"],
                        category="ALLOWED",
                        evidence_ids=("ev-honey-01",),
                        requires_ocop_verified=False,
                        knowledge_version=1,
                        approval_kind=ApprovalMetadataKind.EXPLICIT,
                        approval_status="APPROVED",
                        validity_kind=ValidityBoundKind.NOT_APPLICABLE_BY_CONTRACT,
                    ),
                    prohibited_claim,
                ),
            )

        base_kw: dict[str, Any] = {
            "claim_id": "clm-proh-custom",
            "tenant_id": "tenant-c1",
            "sku_id": "SKU-HONEY-01",
            "claim_text": "tặng vàng miếng 9999",
            "category": "PROHIBITED",
            "evidence_ids": (),
            "requires_ocop_verified": False,
            "knowledge_version": 1,
            "approval_kind": ApprovalMetadataKind.EXPLICIT,
            "approval_status": "APPROVED",
            "validity_kind": ValidityBoundKind.NOT_APPLICABLE_BY_CONTRACT,
        }

        # 5 biến thể giả mạo thẩm quyền/phạm vi dù giữ nguyên text tương đương -> đều phải bị chặn fail-closed.
        tampered_variants = [
            ("wrong_sku", {**base_kw, "sku_id": "SKU-TEA-02"}),
            ("missing_sku", {**base_kw, "sku_id": None}),
            ("wrong_tenant", {**base_kw, "tenant_id": "tenant-OTHER"}),
            ("missing_tenant", {**base_kw, "tenant_id": None}),
            ("stale_kv", {**base_kw, "knowledge_version": 99}),
            ("draft_status", {**base_kw, "approval_status": "DRAFT"}),
            (
                "expired_validity",
                {
                    **base_kw,
                    "validity_kind": ValidityBoundKind.EXPLICIT_BOUNDED,
                    "valid_from": _DEFAULT_EVAL_TIME - timedelta(days=10),
                    "valid_until": _DEFAULT_EVAL_TIME - timedelta(days=1),
                },
            ),
        ]
        for label, kw in tampered_variants:
            bad_ci = _make_full_ci_with_prohibited(ClaimRecord(**kw))
            with pytest.raises((EvidenceScopeMismatchError, StalePreparedEvidenceError, UnverifiableEvidenceContextError), match=".*") as exc_t:
                _run_hardened(
                    goal=_make_goal(prohibited_topics=[]),
                    views={("tenant-c1", "SKU-HONEY-01"): view},
                    conflict_inputs_by_sku={"SKU-HONEY-01": bad_ci},
                    trusted_view_metadata_by_sku=None,
                    steps=[lambda _r, _i: _valid_single_sku_draft()],
                )
            assert exc_t.value.code in {
                "EVIDENCE_CONTENT_DIVERGENCE",
                "FOREIGN_TENANT_EVIDENCE_FORBIDDEN",
                "UNVERIFIED_TENANT_SCOPE",
            }, f"Biến thể {label} trả mã bất ngờ: {exc_t.value.code}"

        # Biến thể tamper approval_kind (kể cả qua model_construct) bị chặn fail-closed.
        tampered_claim = ClaimRecord.model_construct(
            claim_id="clm-proh-custom",
            tenant_id="tenant-c1",
            sku_id="SKU-HONEY-01",
            claim_text="tặng vàng miếng 9999",
            category="PROHIBITED",
            evidence_ids=(),
            requires_ocop_verified=False,
            knowledge_version=1,
            approval_kind=ApprovalMetadataKind.UNKNOWN_DROPPED_BY_PROJECTION,
            approval_status="APPROVED",
            validity_kind=ValidityBoundKind.NOT_APPLICABLE_BY_CONTRACT,
            valid_from=None,
            valid_until=None,
            topic_id=None,
        )
        with pytest.raises((EvidenceScopeMismatchError, UnverifiableEvidenceContextError, ValidationError)):
            _run_hardened(
                goal=_make_goal(prohibited_topics=[]),
                views={("tenant-c1", "SKU-HONEY-01"): view},
                conflict_inputs_by_sku={"SKU-HONEY-01": _make_full_ci_with_prohibited(tampered_claim)},
                trusted_view_metadata_by_sku=None,
                steps=[lambda _r, _i: _valid_single_sku_draft()],
            )

        # Đối chứng hợp lệ đủ thẩm quyền -> pass sạch và phát hiện đúng nếu draft dùng cụm từ cấm tùy chỉnh.
        good_ci = _make_full_ci_with_prohibited(ClaimRecord(**base_kw))
        ok_res, _ = _run_hardened(
            goal=_make_goal(prohibited_topics=[]),
            views={("tenant-c1", "SKU-HONEY-01"): view},
            conflict_inputs_by_sku={"SKU-HONEY-01": good_ci},
            trusted_view_metadata_by_sku=None,
            steps=[lambda _r, _i: _valid_single_sku_draft()],
        )
        assert ok_res.draft_policy_validation.passed is True

        cfg_no_retry = StoryPlannerHardeningConfig(
            budget_config=PlannerBudgetConfig(
                max_planner_logical_calls=1,
                max_planner_rewrite_retries=0,
                max_planner_transient_retries=0,
            )
        )
        bad_full_draft = _valid_single_sku_draft(
            talking_points=["Mật ong 500ml giá 159.000đ, hôm nay tặng vàng miếng 9999."],
        )
        with pytest.raises(PlannerBudgetExhaustedError):
            _run_hardened(
                goal=_make_goal(prohibited_topics=[]),
                views={("tenant-c1", "SKU-HONEY-01"): view},
                conflict_inputs_by_sku={"SKU-HONEY-01": good_ci},
                trusted_view_metadata_by_sku=None,
                hardening_config=cfg_no_retry,
                steps=[lambda _r, _i: bad_full_draft],
            )

    def test_final02_lossy_view_enforces_custom_merchant_prohibited_phrase_with_benign_control(
        self,
    ) -> None:
        # Cụm từ cấm tùy chỉnh hoàn toàn vắng mặt trong SYSTEM_DEFAULT_PROHIBITED_PHRASES.
        custom_phrase = "bốc thăm trúng thưởng xe máy"
        view, ci, tm = _build_clean_sku_records(prohibited_claims=(custom_phrase,))
        goal = _make_goal(prohibited_topics=[])

        cfg_no_retry = StoryPlannerHardeningConfig(
            budget_config=PlannerBudgetConfig(
                max_planner_logical_calls=1,
                max_planner_rewrite_retries=0,
                max_planner_transient_retries=0,
            )
        )
        bad_draft = _valid_single_sku_draft(
            talking_points=[f"Mật ong 500ml giá 159.000đ, mua hôm nay {custom_phrase}."],
        )
        with pytest.raises(PlannerBudgetExhaustedError):
            _run_hardened(
                goal=goal,
                views={("tenant-c1", "SKU-HONEY-01"): view},
                conflict_inputs_by_sku={"SKU-HONEY-01": ci},
                trusted_view_metadata_by_sku={"SKU-HONEY-01": tm},
                hardening_config=cfg_no_retry,
                steps=[lambda _r, _i: bad_draft],
            )

        # Kiểm chứng benign control vẫn chạy thành công với LOSSY_VIEW + TrustedViewMetadata.
        benign_res, _ = _run_hardened(
            goal=goal,
            views={("tenant-c1", "SKU-HONEY-01"): view},
            conflict_inputs_by_sku={"SKU-HONEY-01": ci},
            trusted_view_metadata_by_sku={"SKU-HONEY-01": tm},
            hardening_config=cfg_no_retry,
            steps=[lambda _r, _i: _valid_single_sku_draft()],
        )
        assert benign_res.plan.approval_status == StoryPlanApprovalStatus.DRAFT
        assert benign_res.draft_policy_validation.passed is True

    def test_final06_planner_budget_static_type_hints_resolve_cleanly(self) -> None:
        import typing

        hints = typing.get_type_hints(BoundedPlannerCallRunner._on_timed_out_future_done)
        assert "done_future" in hints
