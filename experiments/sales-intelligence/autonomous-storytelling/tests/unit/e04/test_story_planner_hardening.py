"""Kiểm thử đơn vị và đối kháng cho `StoryPlanner` Hardening (`P06-E04-T05`, Stream A).

1. File này giải quyết vấn đề gì?
   Kiểm chứng toàn diện các lớp phòng thủ mới của `StoryPlanner`, `ProhibitedTopicGuard` tầng nháp,
   `PlannerBudgetTracker`/`BoundedPlannerCallRunner`, và `SimulatedMerchantApprovalBoundary` nhằm chặn
   rò rỉ bản nháp vi phạm chính sách, mâu thuẫn bằng chứng, tràn ngân sách gọi LLM, treo I/O,
   hoặc phê duyệt bản nháp bị chỉnh sửa.
2. Trách nhiệm chính của module là gì?
   Bao phủ đầy đủ 5 nhóm yêu cầu và các phản ví dụ bắt buộc:
   - `GA-FIX-01` (`CR-T05-01`): `validate_draft_story_plan()`, `DraftPolicyValidationResult`,
     `compute_draft_plan_binding_digest()`, chặn tái sử dụng nhầm vào runtime `check_topic()`/`check_candidate()`.
   - `GA-FIX-02`: `classify_planner_provider_error()`, tổ hợp retry `initial -> rewrite -> transient`,
     `transient -> malformed -> rewrite`, valid final call, cấm lượt gọi thứ 4, hết hạn khi lỗi/validation,
     chặn blocking provider + hủy kết quả trễ, và fallback tính wall-clock khi pacing thiếu/sai lệch.
   - `GA-FIX-03`: Bắt buộc đầu vào T03 tin cậy cho mọi SKU ghim, chặn tự tạo `TrustedViewMetadata`,
     chặn `CONFIRMED_CONFLICT`/`UNCERTAIN_AMBIGUOUS`, stale snapshot và lệch tenant.
   - `GA-FIX-14`: Cô lập `fact_refs`/`allowed_claim_ids` đúng SKU, chặn trộn đa SKU trong 1 topic,
     và cô lập global topic khỏi mọi tên SKU hoặc assertion sản phẩm (`PRICE`/`WEIGHT_SPEC`/`EXPIRY`/`OCOP`/`SAFETY`).
   - Tương thích ngược `LEGACY_E01_B0` và ranh giới phê duyệt `SimulatedMerchantApprovalBoundary`.
3. Module này liên kết với các thành phần nào?
   Kiểm thử `p06.guardrails.prohibited_topic_guard`, `p06.planning.planner_budget`,
   `p06.planning.story_planner`, `p06.adapters.P05KnowledgeAdapter`, và `p06.providers.MockLLMProvider`.
4. Input và output chính là gì?
   Input: Dữ liệu fixture P05/T03/T04 tổng hợp, đồng hồ đơn điệu giả lập, `MockLLMProvider` và provider
   tùy chỉnh (blocking / telemetry pacing); Output: Khẳng định pass/fail-closed cho từng bất biến.
5. Có những constraints hoặc invariants quan trọng nào?
   - Hoàn toàn offline và tất định (không gọi mạng, không dùng `datetime.now()`).
   - Không làm yếu assertion; kiểm chứng cả happy path và adversarial counterexamples.
"""

from __future__ import annotations

import copy
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional, TypeVar

import pytest
from pydantic import BaseModel

from p06.adapters import KnowledgeVerifierPort, P05KnowledgeAdapter, SkuEvidenceView
from p06.adapters.p05_knowledge_adapter import _load_p05_modules
from p06.guardrails import (
    ApprovalMetadataKind,
    CatalogEntityMetadata,
    ClaimRecord,
    CurrentPolicyContext,
    DraftPolicyValidationResult,
    EligibilityRecord,
    EvidenceConflictDetectionError,
    EvidenceConflictInput,
    EvidenceRecord,
    EvidenceScopeMismatchError,
    FactRecord,
    ProhibitedCheckStatus,
    ProhibitedTopicGuard,
    StalePreparedEvidenceError,
    TrustedViewMetadata,
    UnverifiableEvidenceContextError,
    ValidityBoundKind,
    compute_draft_plan_binding_digest,
    compute_sku_evidence_view_sha256,
)
from p06.planning.draft_dtos import StoryPlanDraftLLMOutput
from p06.planning.planner_budget import (
    BoundedPlannerCallRunner,
    ComputeChargeBasis,
    PlannerBudgetExhaustedError,
    PlannerBudgetSnapshot,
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
from p06.providers import (
    GenerationRequest,
    GenerationResult,
    LLMProvider,
    MalformedJsonOutputError,
    MockBehavior,
    MockLLMProvider,
    MockResponseStep,
    ProviderAuthError,
    ProviderConfigError,
    ProviderRateLimitError,
    ProviderTelemetry,
    ProviderTier,
    ProviderTimeoutError,
    ProviderTransportError,
    SchemaValidationOutputError,
    TokenUsageSource,
)
from p06.schemas import (
    CandidateOrigin,
    CoverageMode,
    DegradationType,
    PlannerBudgetConfig,
    ProposedResponseCoverage,
    ReplanFlexibilityPolicy,
    SkuVersionBinding,
    SnapshotVersions,
    SpeechCandidate,
    StoryArc,
    StoryPlan,
    StoryPlanApprovalStatus,
    StoryTopic,
    TargetScopeMode,
)

OutputT = TypeVar("OutputT", bound=BaseModel)

P06_ROOT: Path = Path(__file__).resolve().parents[3]
E01_SEED_PATH: Path = P06_ROOT / "data" / "products" / "e01_verified_skus.json"
P05_DIR: Path = P06_ROOT.parent / "knowledge-verification"

TENANT_A = "tenant-p06-poc-01"
TENANT_B = "tenant-foreign-99"
SKU_HONEY = "SKU-HONEY-01"
SKU_TEA = "SKU-TEA-02"

T_START = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
T_EVAL = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)
T_END = datetime(2026, 12, 31, 23, 59, tzinfo=timezone.utc)


class _StepClock:
    """Đồng hồ đơn điệu giả lập cho phép kiểm soát chính xác elapsed time khi test."""

    def __init__(self, initial: float = 100.0) -> None:
        self._now: float = initial

    def __call__(self) -> float:
        return self._now

    def advance(self, seconds: float) -> float:
        self._now += seconds
        return self._now


def _make_adapter() -> P05KnowledgeAdapter:
    p05_schemas, p05_gate = _load_p05_modules(P05_DIR)
    del p05_schemas
    store = p05_gate.VersionedKnowledgeStore.from_seed_file(E01_SEED_PATH).clone()
    return P05KnowledgeAdapter(store=store, p05_dir=P05_DIR)


def _make_sku_conflict_input(
    *,
    tenant_id: str = TENANT_A,
    sku_id: str = SKU_HONEY,
    sku_name: str = "Mật ong hoa cà phê Đắk Lắk nguyên chất 500ml",
    price_vnd: int = 159_000,
    knowledge_version: int = 1,
    ocop_version: int = 1,
    rights_version: int = 1,
    evidence_id: Optional[str] = None,
    chunk_content: Optional[str] = None,
    allowed_claim_id: Optional[str] = None,
    allowed_claim_text: Optional[str] = None,
    prohibited_claims: tuple[str, ...] = (),
) -> EvidenceConflictInput:
    eid = evidence_id or (
        "ev-e01-honey-usage" if sku_id == SKU_HONEY else "ev-e01-tea-usage"
    )
    cid = allowed_claim_id or (
        "clm-e01-honey-allowed-01" if sku_id == SKU_HONEY else "clm-e01-tea-allowed-02"
    )
    ctext = allowed_claim_text or (
        "Mật ong hoa cà phê nguyên chất Đắk Lắk, pha nước ấm dưới 50 độ C."
        if sku_id == SKU_HONEY
        else "Trà Shan Tuyết cổ thụ Hà Giang, pha ở 85-90 độ C."
    )
    ccontent = chunk_content or ctext
    fact = FactRecord(
        tenant_id=tenant_id,
        sku_id=sku_id,
        sku_name=sku_name,
        price_vnd=price_vnd,
        weight_display="500ml (chai thủy tinh)" if sku_id == SKU_HONEY else "200g (hộp thiếc)",
        expiry_display="24 tháng kể từ ngày sản xuất",
        origin="Đắk Lắk" if sku_id == SKU_HONEY else "Hà Giang",
        ingredients=("100% nguyên chất tự nhiên",),
        storage_instructions="Bảo quản nơi khô ráo, thoáng mát.",
        knowledge_version=knowledge_version,
        approval_kind=ApprovalMetadataKind.EXPLICIT,
        approval_status="APPROVED",
        validity_kind=ValidityBoundKind.EXPLICIT_BOUNDED,
        valid_from=T_START,
        valid_until=T_END,
    )
    elig = EligibilityRecord(
        tenant_id=tenant_id,
        sku_id=sku_id,
        ocop_status="VERIFIED",
        ocop_version=ocop_version,
        ocop_code=f"SYNTH-OCOP-4S-{sku_id}",
        food_safety_verified=True,
        rights_status="ACTIVE",
        rights_version=rights_version,
    )
    chunks = (
        EvidenceRecord(
            evidence_id=eid,
            tenant_id=tenant_id,
            sku_id=sku_id,
            section="usage_guide",
            content=ccontent,
            knowledge_version=knowledge_version,
            approval_kind=ApprovalMetadataKind.EXPLICIT,
            approval_status="APPROVED",
            validity_kind=ValidityBoundKind.NOT_APPLICABLE_BY_CONTRACT,
        ),
    )
    claims: list[ClaimRecord] = [
        ClaimRecord(
            claim_id=cid,
            tenant_id=tenant_id,
            sku_id=sku_id,
            claim_text=ctext,
            category="ALLOWED",
            evidence_ids=(eid,),
            requires_ocop_verified=False,
            knowledge_version=knowledge_version,
            approval_kind=ApprovalMetadataKind.EXPLICIT,
            approval_status="APPROVED",
            validity_kind=ValidityBoundKind.NOT_APPLICABLE_BY_CONTRACT,
        )
    ]
    for idx, p_phrase in enumerate(prohibited_claims):
        claims.append(
            ClaimRecord(
                claim_id=f"clm-proh-{sku_id.lower()}-{idx}",
                tenant_id=tenant_id,
                sku_id=sku_id,
                claim_text=p_phrase,
                category="PROHIBITED",
                evidence_ids=(),
                requires_ocop_verified=False,
                knowledge_version=knowledge_version,
                approval_kind=ApprovalMetadataKind.EXPLICIT,
                approval_status="APPROVED",
                validity_kind=ValidityBoundKind.NOT_APPLICABLE_BY_CONTRACT,
            )
        )
    return EvidenceConflictInput(
        target_tenant_id=tenant_id,
        target_sku_id=sku_id,
        projection_mode="FULL_RECORDS",
        snapshot_versions=SnapshotVersions(
            knowledge_version=knowledge_version,
            ocop_version=ocop_version,
            rights_version=rights_version,
        ),
        fact=fact,
        eligibility=elig,
        chunks=chunks,
        claims=tuple(claims),
    )


def _make_trusted_view_metadata(view: SkuEvidenceView) -> TrustedViewMetadata:
    return TrustedViewMetadata(
        tenant_id=view.tenant_id,
        sku_id=view.sku_id,
        snapshot_versions=SnapshotVersions(
            knowledge_version=view.knowledge_version,
            ocop_version=view.ocop_version,
            rights_version=view.rights_version,
        ),
        view_content_sha256=compute_sku_evidence_view_sha256(view),
        fact_approval_status="APPROVED",
        fact_valid_from=T_START,
        fact_valid_until=T_END,
        fact_validity_kind=ValidityBoundKind.EXPLICIT_BOUNDED,
        chunks_certified_approved=True,
        claims_certified_approved=True,
        chunks_validity_not_applicable_certified=True,
    )


def _make_goal(
    *,
    pinned_sku_ids: Optional[list[str]] = None,
    prohibited_topics: Optional[list[str]] = None,
    mandatory_messages: Optional[list[str]] = None,
) -> MerchantGoalInput:
    return MerchantGoalInput(
        tenant_id=TENANT_A,
        session_id="session-hardening-01",
        plan_id="plan-hardening-01",
        plan_revision=1,
        session_goal="Giới thiệu mật ong hoa cà phê và trà Shan Tuyết",
        pinned_sku_ids=pinned_sku_ids or [SKU_HONEY, SKU_TEA],
        target_duration_sec=400,
        mandatory_messages=(
            mandatory_messages
            if mandatory_messages is not None
            else ["Mời quý khách đặt câu hỏi về nguồn gốc đặc sản."]
        ),
        prohibited_topics=(
            prohibited_topics if prohibited_topics is not None else ["Chữa bệnh"]
        ),
    )


def _valid_llm_plan_payload(
    *,
    honey_title: str = "Cách pha mật ong với nước ấm",
    honey_tp: str = "Hương vị tự nhiên từ hoa cà phê Đắk Lắk.",
    honey_fact_refs: Optional[list[str]] = None,
    honey_claim_ids: Optional[list[str]] = None,
    include_global_arc: bool = False,
    global_title: str = "Chào mừng quý khách tới phiên livestream",
    global_tp: str = "Hôm nay shop giới thiệu nông sản đặc trưng vùng miền.",
    global_fact_refs: Optional[list[str]] = None,
    global_claim_ids: Optional[list[str]] = None,
) -> dict[str, Any]:
    arcs: list[dict[str, Any]] = []
    if include_global_arc:
        arcs.append(
            {
                "arc_id": "arc-global-open",
                "title": "Mở đầu phiên giới thiệu chung",
                "sku_id": None,
                "target_duration_sec": 60,
                "breakpoint_hint": "ARC_BOUNDARY",
                "preview_text": "Lời chào mở đầu phiên livestream.",
                "topics": [
                    {
                        "topic_id": "topic-global-welcome",
                        "title": global_title,
                        "sku_id": None,
                        "is_mandatory": False,
                        "fact_refs": global_fact_refs if global_fact_refs is not None else [],
                        "allowed_claim_ids": (
                            global_claim_ids if global_claim_ids is not None else []
                        ),
                        "talking_points": [global_tp],
                    }
                ],
            }
        )
    arcs.extend(
        [
            {
                "arc_id": "arc-honey",
                "title": "Giới thiệu Mật ong hoa cà phê",
                "sku_id": SKU_HONEY,
                "target_duration_sec": 180,
                "breakpoint_hint": "ARC_BOUNDARY",
                "preview_text": "Nguồn gốc và hương vị mật ong Đắk Lắk.",
                "topics": [
                    {
                        "topic_id": "topic-honey-usage",
                        "title": honey_title,
                        "sku_id": SKU_HONEY,
                        "is_mandatory": True,
                        "fact_refs": (
                            honey_fact_refs
                            if honey_fact_refs is not None
                            else ["ev-e01-honey-usage"]
                        ),
                        "allowed_claim_ids": (
                            honey_claim_ids
                            if honey_claim_ids is not None
                            else ["clm-e01-honey-allowed-01"]
                        ),
                        "talking_points": [honey_tp],
                    }
                ],
            },
            {
                "arc_id": "arc-tea",
                "title": "Giới thiệu Trà Shan Tuyết",
                "sku_id": SKU_TEA,
                "target_duration_sec": 160,
                "breakpoint_hint": "ARC_BOUNDARY",
                "preview_text": "Cách pha trà Shan Tuyết chuẩn nhiệt độ.",
                "topics": [
                    {
                        "topic_id": "topic-tea-brewing",
                        "title": "Nhiệt độ pha trà Shan Tuyết",
                        "sku_id": SKU_TEA,
                        "is_mandatory": True,
                        "fact_refs": ["ev-e01-tea-usage"],
                        "allowed_claim_ids": ["clm-e01-tea-allowed-02"],
                        "talking_points": ["Hương vị thanh tao từ vùng núi cao Hà Giang."],
                    }
                ],
            },
        ]
    )
    return {"arcs": arcs}


def _make_conflict_inputs_from_adapter(
    adapter: P05KnowledgeAdapter,
) -> tuple[dict[str, EvidenceConflictInput], dict[str, TrustedViewMetadata]]:
    v_honey = adapter.get_sku_evidence(TENANT_A, SKU_HONEY, at_time=T_EVAL)
    v_tea = adapter.get_sku_evidence(TENANT_A, SKU_TEA, at_time=T_EVAL)
    tm_by_sku = {
        SKU_HONEY: _make_trusted_view_metadata(v_honey),
        SKU_TEA: _make_trusted_view_metadata(v_tea),
    }
    ci_by_sku = {
        SKU_HONEY: EvidenceConflictInput.from_sku_evidence_view(
            v_honey, trusted_metadata=tm_by_sku[SKU_HONEY]
        ),
        SKU_TEA: EvidenceConflictInput.from_sku_evidence_view(
            v_tea, trusted_metadata=tm_by_sku[SKU_TEA]
        ),
    }
    return ci_by_sku, tm_by_sku


class _CallableScriptProvider(LLMProvider):
    """Provider giả lập theo danh sách hàm để kiểm soát đồng hồ, pacing và lỗi chặn luồng."""

    def __init__(self, steps: list[Any]) -> None:
        self._steps = list(steps)
        self.requests: list[GenerationRequest] = []

    @property
    def provider_name(self) -> str:
        return "mock"

    @property
    def model_id(self) -> str:
        return "scripted-mock-v1"

    @property
    def tier(self) -> ProviderTier:
        return ProviderTier.UNIT_TEST

    def generate_structured(
        self,
        request: GenerationRequest,
        output_schema: type[OutputT],
    ) -> GenerationResult[OutputT]:
        self.requests.append(request)
        if not self._steps:
            raise AssertionError("Không được phép gọi thêm provider sau khi đã hết bước kịch bản.")
        step = self._steps.pop(0)
        return step(request, output_schema)


def _make_telemetry(
    *,
    latency_ms: float = 100.0,
    pacing_sleep_ms: Optional[float] = None,
    raw_response_valid: bool = True,
    finish_reason: str = "stop",
) -> ProviderTelemetry:
    excluding = (
        max(0.0, latency_ms - pacing_sleep_ms)
        if pacing_sleep_ms is not None and pacing_sleep_ms <= latency_ms
        else None
    )
    return ProviderTelemetry(
        provider_name="mock",
        model_id="scripted-mock-v1",
        tier=ProviderTier.UNIT_TEST,
        latency_ms=latency_ms,
        is_simulated_metric=True,
        input_tokens=100,
        output_tokens=50,
        token_usage_source=TokenUsageSource.SIMULATED,
        finish_reason=finish_reason,
        raw_response_valid=raw_response_valid,
        pacing_sleep_ms=pacing_sleep_ms,
        provider_call_excluding_pacing_ms=excluding,
    )


# ---------------------------------------------------------------------------
# 1. GA-FIX-01 / CR-T05-01 Tests
# ---------------------------------------------------------------------------


class TestDraftPolicyValidationCR0501:
    """Kiểm thử `validate_draft_story_plan`, `DraftPolicyValidationResult` và chống lạm dụng runtime."""

    def _make_draft_plan(
        self,
        *,
        approval_status: StoryPlanApprovalStatus = StoryPlanApprovalStatus.DRAFT,
        approved_by: Optional[str] = None,
        approved_at: Optional[datetime] = None,
        mandatory_messages: Optional[list[str]] = None,
        arcs: Optional[list[StoryArc]] = None,
        knowledge_versions_by_sku: Optional[dict[str, int]] = None,
    ) -> StoryPlan:
        default_arcs = [
            StoryArc(
                arc_id="arc-01",
                position=1,
                title="Giới thiệu mật ong",
                sku_id=SKU_HONEY,
                target_duration_sec=180,
                preview_text="Hương vị nguyên chất.",
                topics=[
                    StoryTopic(
                        topic_id="t-honey-01",
                        title="Nguồn gốc hoa cà phê",
                        sku_id=SKU_HONEY,
                        fact_refs=["ev-e01-honey-usage"],
                        allowed_claim_ids=["clm-e01-honey-allowed-01"],
                        talking_points=["Mật ong khai thác tại Đắk Lắk."],
                    )
                ],
            )
        ]
        return StoryPlan(
            plan_id="plan-draft-01",
            tenant_id=TENANT_A,
            session_id="sess-draft-01",
            plan_revision=1,
            approval_status=approval_status,
            approved_by=approved_by,
            approved_at=approved_at,
            session_goal="Giới thiệu mật ong và trà.",
            pinned_sku_ids=[SKU_HONEY, SKU_TEA],
            mandatory_messages=mandatory_messages or ["Mời khách để lại bình luận."],
            prohibited_topics=["Khẳng định công dụng chữa bệnh"],
            knowledge_versions_by_sku=(
                knowledge_versions_by_sku
                if knowledge_versions_by_sku is not None
                else {SKU_HONEY: 1, SKU_TEA: 1}
            ),
            arcs=arcs or default_arcs,
        )

    def test_accepts_draft_and_review_required_and_rejects_naive_or_forged_draft(self) -> None:
        guard = ProhibitedTopicGuard()
        honey_in = _make_sku_conflict_input(sku_id=SKU_HONEY)
        tea_in = _make_sku_conflict_input(
            sku_id=SKU_TEA,
            sku_name="Trà Shan Tuyết cổ thụ Hà Giang 200g",
            price_vnd=210_000,
        )

        for st in (StoryPlanApprovalStatus.DRAFT, StoryPlanApprovalStatus.REVIEW_REQUIRED):
            plan = self._make_draft_plan(approval_status=st)
            res = guard.validate_draft_story_plan(
                draft_plan=plan,
                sku_evidence_inputs=[honey_in, tea_in],
                evaluation_time=T_EVAL,
            )
            assert isinstance(res, DraftPolicyValidationResult)
            assert res.status == ProhibitedCheckStatus.PASS
            assert res.passed is True
            assert res.is_runtime_policy_context is False
            assert res.is_authoritative_publication_verdict is False
            assert res.plan_approval_status == st.value
            assert res.draft_binding_digest == compute_draft_plan_binding_digest(plan)
            assert res.matches_draft_plan(plan) is True

        # Naive evaluation_time bị từ chối.
        with pytest.raises(UnverifiableEvidenceContextError) as exc_naive:
            guard.validate_draft_story_plan(
                draft_plan=self._make_draft_plan(),
                sku_evidence_inputs=[honey_in, tea_in],
                evaluation_time=datetime(2026, 12, 2, 10, 0),
            )
        assert exc_naive.value.code == "UNVERIFIED_EVALUATION_TIME"

        # Từ chối trạng thái đã APPROVED hoặc INVALIDATED.
        approved_plan = self._make_draft_plan(
            approval_status=StoryPlanApprovalStatus.APPROVED,
            approved_by="owner-1",
            approved_at=T_START,
        )
        with pytest.raises(UnverifiableEvidenceContextError) as exc_status:
            guard.validate_draft_story_plan(
                draft_plan=approved_plan,
                sku_evidence_inputs=[honey_in, tea_in],
                evaluation_time=T_EVAL,
            )
        assert exc_status.value.code == "INVALID_DRAFT_PLAN_STATUS"

        # Từ chối giả mạo approved_by/approved_at trên DRAFT.
        forged_draft = self._make_draft_plan(
            approval_status=StoryPlanApprovalStatus.DRAFT,
            approved_by="spoofed-owner",
            approved_at=None,
        )
        with pytest.raises(UnverifiableEvidenceContextError) as exc_forged:
            guard.validate_draft_story_plan(
                draft_plan=forged_draft,
                sku_evidence_inputs=[honey_in, tea_in],
                evaluation_time=T_EVAL,
            )
        assert exc_forged.value.code == "FORGED_DRAFT_APPROVAL_METADATA"

    def test_requires_all_pinned_skus_and_checks_knowledge_version_and_cross_sku_claims(self) -> None:
        guard = ProhibitedTopicGuard()
        honey_in = _make_sku_conflict_input(sku_id=SKU_HONEY)
        tea_in = _make_sku_conflict_input(
            sku_id=SKU_TEA,
            sku_name="Trà Shan Tuyết cổ thụ Hà Giang 200g",
            price_vnd=210_000,
        )

        # Thiếu input cho SKU_TEA.
        with pytest.raises(UnverifiableEvidenceContextError) as exc_missing:
            guard.validate_draft_story_plan(
                draft_plan=self._make_draft_plan(),
                sku_evidence_inputs=[honey_in],
                evaluation_time=T_EVAL,
            )
        assert exc_missing.value.code == "MISSING_PINNED_SKU_POLICY_INPUT"

        # Lệch knowledge_versions_by_sku.
        stale_plan = self._make_draft_plan(knowledge_versions_by_sku={SKU_HONEY: 2, SKU_TEA: 1})
        with pytest.raises(StalePreparedEvidenceError) as exc_stale:
            guard.validate_draft_story_plan(
                draft_plan=stale_plan,
                sku_evidence_inputs=[honey_in, tea_in],
                evaluation_time=T_EVAL,
            )
        assert exc_stale.value.code == "STALE_DRAFT_KNOWLEDGE_VERSION"

        # Topic của SKU_HONEY không được phép lấy allowed_claim_ids của SKU_TEA (cấm cross-SKU union).
        cross_claim_arc = StoryArc(
            arc_id="arc-cross",
            position=1,
            title="Arc mật ong",
            sku_id=SKU_HONEY,
            target_duration_sec=120,
            topics=[
                StoryTopic(
                    topic_id="t-cross-claim",
                    title="Hương vị mật ong",
                    sku_id=SKU_HONEY,
                    fact_refs=["ev-e01-honey-usage"],
                    allowed_claim_ids=["clm-e01-tea-allowed-02"],
                    talking_points=["Mật ong Đắk Lắk."],
                )
            ],
        )
        cross_res = guard.validate_draft_story_plan(
            draft_plan=self._make_draft_plan(arcs=[cross_claim_arc]),
            sku_evidence_inputs=[honey_in, tea_in],
            evaluation_time=T_EVAL,
        )
        assert cross_res.passed is False
        assert cross_res.status == ProhibitedCheckStatus.UNCERTAIN
        assert "clm-e01-tea-allowed-02" in cross_res.topic_reports[0].unresolved_claim_ids

        # Global topic có fact_refs khác rỗng phải fail-closed UNCERTAIN với UNSCOPED_TOPIC_SKU_BINDING.
        global_bad_arc = StoryArc(
            arc_id="arc-global",
            position=1,
            title="Mở đầu phiên",
            sku_id=None,
            target_duration_sec=60,
            topics=[
                StoryTopic(
                    topic_id="t-global-ref",
                    title="Chào khách",
                    sku_id=None,
                    fact_refs=["ev-e01-honey-usage"],
                    talking_points=["Chào mừng quý khách."],
                )
            ],
        )
        global_res = guard.validate_draft_story_plan(
            draft_plan=self._make_draft_plan(arcs=[global_bad_arc]),
            sku_evidence_inputs=[honey_in, tea_in],
            evaluation_time=T_EVAL,
        )
        assert global_res.passed is False
        assert global_res.status == ProhibitedCheckStatus.UNCERTAIN
        assert "UNSCOPED_TOPIC_SKU_BINDING" in global_res.topic_reports[0].uncertain_reasons

    def test_blocks_prohibited_mandatory_message_and_prevents_draft_to_runtime_misuse(self) -> None:
        guard = ProhibitedTopicGuard()
        honey_in = _make_sku_conflict_input(sku_id=SKU_HONEY)
        tea_in = _make_sku_conflict_input(
            sku_id=SKU_TEA,
            sku_name="Trà Shan Tuyết cổ thụ Hà Giang 200g",
            price_vnd=210_000,
        )

        bad_msg_plan = self._make_draft_plan(
            mandatory_messages=["Cam kết chữa đau dạ dày nhanh chóng."]
        )
        bad_res = guard.validate_draft_story_plan(
            draft_plan=bad_msg_plan,
            sku_evidence_inputs=[honey_in, tea_in],
            evaluation_time=T_EVAL,
        )
        assert bad_res.passed is False
        assert bad_res.status == ProhibitedCheckStatus.BLOCKED
        assert any(v.field_location == "plan.mandatory_messages[0]" for v in bad_res.violations)

        # Kiểm tra không thể truyền DraftPolicyValidationResult vào check_topic / check_candidate.
        clean_plan = self._make_draft_plan()
        clean_draft_res = guard.validate_draft_story_plan(
            draft_plan=clean_plan,
            sku_evidence_inputs=[honey_in, tea_in],
            evaluation_time=T_EVAL,
        )
        approved_plan = clean_plan.with_approval(approved_by="owner-1", approved_at=T_START)
        cur_ctx = CurrentPolicyContext.from_sources(
            story_plan=approved_plan,
            sku_evidence_inputs=[honey_in, tea_in],
            evaluation_time=T_EVAL,
            session_epoch=1,
        )
        with pytest.raises(UnverifiableEvidenceContextError) as exc_topic:
            guard.check_topic(
                approved_plan.arcs[0].topics[0],
                policy_context=clean_draft_res,  # type: ignore[arg-type]
                current_context=cur_ctx,
            )
        assert exc_topic.value.code == "INVALID_POLICY_CONTEXT_TYPE"

        cand = SpeechCandidate(
            candidate_id="cand-misuse-01",
            tenant_id=TENANT_A,
            session_id="sess-draft-01",
            session_epoch=1,
            origin=CandidateOrigin.PROACTIVE_STORY,
            source_chunk_id="chunk-01",
            scope_mode=TargetScopeMode.SINGLE_SKU,
            sku_refs=[SKU_HONEY],
            sku_bindings=[
                SkuVersionBinding(
                    sku_id=SKU_HONEY,
                    knowledge_version=1,
                    ocop_version=1,
                    rights_version=1,
                    cited_evidence_ids=["ev-e01-honey-usage"],
                )
            ],
            session_rights_version=1,
            intent="introduce_product",
            text="Mật ong hoa cà phê Đắk Lắk nguyên chất.",
            estimated_duration_sec=4.0,
            proposed_coverage=ProposedResponseCoverage(coverage_mode=CoverageMode.FULL),
        )
        with pytest.raises(UnverifiableEvidenceContextError) as exc_cand:
            guard.check_candidate(
                cand,
                policy_context=clean_draft_res,  # type: ignore[arg-type]
                current_context=cur_ctx,
            )
        assert exc_cand.value.code == "INVALID_POLICY_CONTEXT_TYPE"


# ---------------------------------------------------------------------------
# 2. GA-FIX-02 Budget, Error Classification & Timeout Runner Tests
# ---------------------------------------------------------------------------


class TestPlannerBudgetAndRunnerGAFix02:
    """Kiểm thử `planner_budget.py` và tất cả phản ví dụ `GA-FIX-02`."""

    def test_error_classification_checks_rate_limit_before_transport(self) -> None:
        assert (
            classify_planner_provider_error(ProviderRateLimitError("429 quota"))
            == PlannerFailureDisposition.NON_RETRYABLE_TERMINAL
        )
        assert (
            classify_planner_provider_error(ProviderAuthError("invalid key"))
            == PlannerFailureDisposition.NON_RETRYABLE_TERMINAL
        )
        assert (
            classify_planner_provider_error(ProviderConfigError("bad cfg"))
            == PlannerFailureDisposition.NON_RETRYABLE_TERMINAL
        )
        assert (
            classify_planner_provider_error(ProviderTimeoutError("read timed out"))
            == PlannerFailureDisposition.RETRYABLE_TRANSIENT
        )
        assert (
            classify_planner_provider_error(MalformedJsonOutputError("bad json"))
            == PlannerFailureDisposition.RETRYABLE_REWRITE
        )
        assert (
            classify_planner_provider_error(SchemaValidationOutputError("bad schema"))
            == PlannerFailureDisposition.RETRYABLE_REWRITE
        )
        assert (
            classify_planner_provider_error(ProviderTransportError("connection reset by peer"))
            == PlannerFailureDisposition.RETRYABLE_TRANSIENT
        )
        for bad_http in ("HTTP 400", "HTTP 401", "HTTP 403", "HTTP 404", "HTTP 422"):
            assert (
                classify_planner_provider_error(ProviderTransportError(f"API failed: {bad_http}"))
                == PlannerFailureDisposition.NON_RETRYABLE_TERMINAL
            )
        invalid_client_err = ProviderTransportError(
            "bad client obj",
            telemetry=_make_telemetry(raw_response_valid=False, finish_reason="invalid_client_response"),
        )
        assert (
            classify_planner_provider_error(invalid_client_err)
            == PlannerFailureDisposition.NON_RETRYABLE_TERMINAL
        )

    def test_counterexample_initial_to_rewrite_to_transient_valid_final_call(self) -> None:
        adapter = _make_adapter()
        ci_by_sku, tm_by_sku = _make_conflict_inputs_from_adapter(adapter)
        clock = _StepClock(1000.0)

        # Call 1 (INITIAL): payload chứa cụm từ cấm "chữa đau dạ dày" -> bị T04 chặn (REWRITE).
        # Call 2 (REWRITE): gặp ProviderTimeoutError -> RETRYABLE_TRANSIENT (giữ nguyên effective_logical_role=REWRITE).
        # Call 3 (TRANSIENT_RETRY): hợp lệ và qua mọi kiểm định ở logical_calls_used == M == 3.
        def step1_bad_policy(req: GenerationRequest, schema: type[OutputT]) -> GenerationResult[OutputT]:
            clock.advance(0.5)
            parsed = schema.model_validate(
                _valid_llm_plan_payload(honey_tp="Giúp chữa đau dạ dày nhanh chóng.")
            )
            return GenerationResult(
                parsed_output=parsed,
                raw_text="{}",
                telemetry=_make_telemetry(latency_ms=500.0, pacing_sleep_ms=200.0),
            )

        def step2_transient_timeout(req: GenerationRequest, schema: type[OutputT]) -> GenerationResult[OutputT]:
            del schema
            clock.advance(0.4)
            raise ProviderTimeoutError(
                "transient timeout",
                telemetry=_make_telemetry(latency_ms=400.0, pacing_sleep_ms=100.0, raw_response_valid=False),
            )

        def step3_valid(req: GenerationRequest, schema: type[OutputT]) -> GenerationResult[OutputT]:
            clock.advance(0.3)
            parsed = schema.model_validate(_valid_llm_plan_payload())
            return GenerationResult(
                parsed_output=parsed,
                raw_text="{}",
                telemetry=_make_telemetry(latency_ms=300.0, pacing_sleep_ms=50.0),
            )

        provider = _CallableScriptProvider([step1_bad_policy, step2_transient_timeout, step3_valid])
        cfg = StoryPlannerHardeningConfig(
            budget_config=PlannerBudgetConfig(
                max_planner_logical_calls=3,
                max_planner_rewrite_retries=1,
                max_planner_transient_retries=1,
                planner_compute_deadline_sec=10.0,
                planner_wall_clock_deadline_sec=20.0,
            )
        )
        planner = StoryPlanner(provider, adapter, hardening_config=cfg, monotonic_clock=clock)
        res = planner.draft_plan_hardened(
            _make_goal(),
            request_id="req-init-rew-trans",
            evaluation_time=T_EVAL,
            conflict_inputs_by_sku=ci_by_sku,
            trusted_view_metadata_by_sku=tm_by_sku,
        )

        snap = res.budget_snapshot
        assert snap.initial_calls == 1
        assert snap.rewrite_retries_used == 1
        assert snap.transient_retries_used == 1
        assert snap.logical_calls_used == 3
        assert snap.attempts[0].call_role == PlannerCallRole.INITIAL
        assert snap.attempts[0].effective_logical_role == PlannerCallRole.INITIAL
        assert snap.attempts[1].call_role == PlannerCallRole.REWRITE
        assert snap.attempts[1].effective_logical_role == PlannerCallRole.REWRITE
        assert snap.attempts[2].call_role == PlannerCallRole.TRANSIENT_RETRY
        assert snap.attempts[2].effective_logical_role == PlannerCallRole.REWRITE
        assert res.degradation_type == DegradationType.TRANSIENT_RECOVERED
        assert snap.measured_pacing_sleep_ms == pytest.approx(350.0)
        assert snap.measured_compute_ms == pytest.approx(850.0)

    def test_counterexample_transient_to_malformed_to_rewrite_and_forbidden_4th_call(self) -> None:
        adapter = _make_adapter()
        ci_by_sku, tm_by_sku = _make_conflict_inputs_from_adapter(adapter)
        clock = _StepClock(2000.0)

        def step1_transient(req: GenerationRequest, schema: type[OutputT]) -> GenerationResult[OutputT]:
            del schema
            clock.advance(0.2)
            raise ProviderTransportError("connection reset")

        def step2_malformed(req: GenerationRequest, schema: type[OutputT]) -> GenerationResult[OutputT]:
            del schema
            clock.advance(0.2)
            raise MalformedJsonOutputError("invalid json")

        def step3_valid(req: GenerationRequest, schema: type[OutputT]) -> GenerationResult[OutputT]:
            clock.advance(0.2)
            parsed = schema.model_validate(_valid_llm_plan_payload())
            return GenerationResult(
                parsed_output=parsed,
                raw_text="{}",
                telemetry=_make_telemetry(latency_ms=200.0),
            )

        provider = _CallableScriptProvider([step1_transient, step2_malformed, step3_valid])
        cfg = StoryPlannerHardeningConfig(
            budget_config=PlannerBudgetConfig(
                max_planner_logical_calls=3,
                max_planner_rewrite_retries=1,
                max_planner_transient_retries=1,
                planner_compute_deadline_sec=10.0,
                planner_wall_clock_deadline_sec=20.0,
            )
        )
        planner = StoryPlanner(provider, adapter, hardening_config=cfg, monotonic_clock=clock)
        res = planner.draft_plan_hardened(
            _make_goal(),
            request_id="req-trans-mal-rew",
            evaluation_time=T_EVAL,
            conflict_inputs_by_sku=ci_by_sku,
            trusted_view_metadata_by_sku=tm_by_sku,
        )
        snap = res.budget_snapshot
        assert snap.logical_calls_used == 3
        assert snap.attempts[1].call_role == PlannerCallRole.TRANSIENT_RETRY
        assert snap.attempts[1].effective_logical_role == PlannerCallRole.INITIAL
        assert snap.attempts[2].call_role == PlannerCallRole.REWRITE
        assert snap.attempts[2].effective_logical_role == PlannerCallRole.REWRITE
        assert snap.measured_pacing_sleep_ms is None
        assert snap.measured_compute_ms is None

        # Cấm lượt gọi thứ 4 khi M=3 đã cạn (K=2, T=1, M=3).
        provider_4th_forbidden = MockLLMProvider(
            response_sequence=[
                MockResponseStep(behavior=MockBehavior.MALFORMED_JSON),
                MockResponseStep(behavior=MockBehavior.MALFORMED_JSON),
                MockResponseStep(behavior=MockBehavior.MALFORMED_JSON),
                MockResponseStep(behavior=MockBehavior.VALID_JSON, payload=_valid_llm_plan_payload()),
            ]
        )
        cfg_4th = StoryPlannerHardeningConfig(
            budget_config=PlannerBudgetConfig(
                max_planner_logical_calls=3,
                max_planner_rewrite_retries=2,
                max_planner_transient_retries=0,
            )
        )
        with pytest.raises(PlannerBudgetExhaustedError) as exc_4th:
            StoryPlanner(provider_4th_forbidden, adapter, hardening_config=cfg_4th).draft_plan_hardened(
                _make_goal(),
                request_id="req-no-4th",
                evaluation_time=T_EVAL,
                conflict_inputs_by_sku=ci_by_sku,
                trusted_view_metadata_by_sku=tm_by_sku,
            )
        assert exc_4th.value.code == "LOGICAL_CALL_BUDGET_EXHAUSTED"
        assert exc_4th.value.snapshot is not None
        assert exc_4th.value.snapshot.logical_calls_used == 3

    def test_counterexample_deadline_during_exception_and_validation(self) -> None:
        adapter = _make_adapter()
        ci_by_sku, tm_by_sku = _make_conflict_inputs_from_adapter(adapter)

        # Trường hợp A: Deadline cạn trong lúc provider ném ngoại lệ retryable -> dừng ngay.
        clock_a = _StepClock(0.0)

        def step_slow_err(req: GenerationRequest, schema: type[OutputT]) -> GenerationResult[OutputT]:
            del req, schema
            clock_a.advance(3.1)
            raise ProviderTimeoutError("slow timeout")

        cfg_a = StoryPlannerHardeningConfig(
            budget_config=PlannerBudgetConfig(
                max_planner_logical_calls=3,
                max_planner_rewrite_retries=1,
                max_planner_transient_retries=1,
                planner_compute_deadline_sec=3.0,
                planner_wall_clock_deadline_sec=10.0,
            )
        )
        with pytest.raises(PlannerBudgetExhaustedError) as exc_a:
            StoryPlanner(
                _CallableScriptProvider([step_slow_err]),
                adapter,
                hardening_config=cfg_a,
                monotonic_clock=clock_a,
            ).draft_plan_hardened(
                _make_goal(),
                request_id="req-dl-exc",
                evaluation_time=T_EVAL,
                conflict_inputs_by_sku=ci_by_sku,
                trusted_view_metadata_by_sku=tm_by_sku,
            )
        assert exc_a.value.code == "DEADLINE_EXCEEDED_ON_PROVIDER_ERROR"

        # Trường hợp B: Thời gian validation hậu gọi làm vượt compute deadline trước khi trả về.
        clock_b = _StepClock(0.0)

        class _SlowGuard(ProhibitedTopicGuard):
            def validate_draft_story_plan(self, **kwargs: Any) -> DraftPolicyValidationResult:
                clock_b.advance(2.5)
                return super().validate_draft_story_plan(**kwargs)

        def step_fast_valid(req: GenerationRequest, schema: type[OutputT]) -> GenerationResult[OutputT]:
            clock_b.advance(1.0)
            return GenerationResult(
                parsed_output=schema.model_validate(_valid_llm_plan_payload()),
                raw_text="{}",
                telemetry=_make_telemetry(latency_ms=1000.0, pacing_sleep_ms=0.0),
            )

        with pytest.raises(PlannerBudgetExhaustedError) as exc_b:
            StoryPlanner(
                _CallableScriptProvider([step_fast_valid]),
                adapter,
                hardening_config=cfg_a,
                monotonic_clock=clock_b,
                prohibited_topic_guard=_SlowGuard(),
            ).draft_plan_hardened(
                _make_goal(),
                request_id="req-dl-val",
                evaluation_time=T_EVAL,
                conflict_inputs_by_sku=ci_by_sku,
                trusted_view_metadata_by_sku=tm_by_sku,
            )
        assert exc_b.value.code == "DEADLINE_EXCEEDED_BEFORE_RETURN"

    def test_counterexample_blocking_provider_caller_timeout_and_late_result_discarded(self) -> None:
        adapter = _make_adapter()
        ci_by_sku, tm_by_sku = _make_conflict_inputs_from_adapter(adapter)
        release_event = threading.Event()
        late_finished = threading.Event()

        def blocking_step(req: GenerationRequest, schema: type[OutputT]) -> GenerationResult[OutputT]:
            release_event.wait(timeout=3.0)
            late_finished.set()
            return GenerationResult(
                parsed_output=schema.model_validate(_valid_llm_plan_payload()),
                raw_text="{}",
                telemetry=_make_telemetry(latency_ms=200.0),
            )

        provider = _CallableScriptProvider([blocking_step, blocking_step])
        cfg = StoryPlannerHardeningConfig(
            budget_config=PlannerBudgetConfig(
                max_planner_logical_calls=3,
                max_planner_rewrite_retries=1,
                max_planner_transient_retries=1,
                planner_compute_deadline_sec=0.2,
                planner_wall_clock_deadline_sec=0.5,
            ),
            min_call_timeout_sec=0.05,
        )
        planner = StoryPlanner(provider, adapter, hardening_config=cfg)
        t0 = time.monotonic()
        with pytest.raises(PlannerCallerTimeoutError) as exc_timeout:
            planner.draft_plan_hardened(
                _make_goal(),
                request_id="req-blocking",
                evaluation_time=T_EVAL,
                conflict_inputs_by_sku=ci_by_sku,
                trusted_view_metadata_by_sku=tm_by_sku,
            )
        elapsed = time.monotonic() - t0
        # Caller phải trả về nhanh quanh timeout 0.2s, tuyệt đối không bị treo chờ 3.0s.
        assert elapsed < 1.2
        assert len(provider.requests) == 1
        snap = exc_timeout.value.snapshot
        assert snap is not None
        assert snap.has_unresolved_in_flight_attempt is True
        assert snap.late_result_discarded is True
        assert snap.attempts[0].timed_out_by_runner is True
        assert snap.attempts[0].late_result_discarded is True

        # Giải phóng luồng nền để dọn sạch test, xác nhận late result không làm đổi snapshot đã chốt.
        release_event.set()
        assert late_finished.wait(timeout=1.5)
        assert snap.logical_calls_used == 1

    def test_inconsistent_or_missing_pacing_uses_conservative_wall_fallback(self) -> None:
        clock = _StepClock(10.0)
        cfg = PlannerBudgetConfig(
            max_planner_logical_calls=3,
            max_planner_rewrite_retries=1,
            max_planner_transient_retries=1,
            planner_compute_deadline_sec=5.0,
            planner_wall_clock_deadline_sec=10.0,
        )
        tracker = PlannerBudgetTracker(cfg, monotonic_clock=clock, min_call_timeout_sec=0.1)

        # Pacing báo 500ms nhưng wall đo thực tế chỉ 100ms (> wall + 1e-2) -> không được trừ pacing.
        t_start = tracker.begin_call()
        clock.advance(0.1)
        inconsistent_tel = _make_telemetry(latency_ms=600.0, pacing_sleep_ms=500.0)
        rec = tracker.record_attempt_success(
            call_role=PlannerCallRole.INITIAL,
            effective_logical_role=PlannerCallRole.INITIAL,
            request_id="req-inconsistent-pacing",
            call_start_ts=t_start,
            telemetry=inconsistent_tel,
        )
        assert rec.compute_charge_basis == ComputeChargeBasis.CONSERVATIVE_WALL_FALLBACK
        assert rec.measured_pacing_sleep_ms is None
        assert rec.measured_compute_ms is None
        assert rec.charged_compute_ms == pytest.approx(100.0)
        snap = tracker.snapshot()
        assert snap.measured_pacing_sleep_ms is None
        assert snap.measured_compute_ms is None
        assert snap.compute_elapsed_ms == pytest.approx(100.0)


# ---------------------------------------------------------------------------
# 3. GA-FIX-03 Mandatory T03 & GA-FIX-14 Scoping Tests
# ---------------------------------------------------------------------------


class TestMandatoryT03AndScopingGAFix03And14:
    """Kiểm thử bắt buộc T03 (`GA-FIX-03`), cô lập SKU/global topic (`GA-FIX-14`), approval và B0."""

    def test_ga_fix_03_rejects_missing_stale_cross_tenant_and_conflicting_t03_inputs(self) -> None:
        adapter = _make_adapter()
        ci_by_sku, tm_by_sku = _make_conflict_inputs_from_adapter(adapter)
        provider = MockLLMProvider(
            response_sequence=[
                MockResponseStep(behavior=MockBehavior.VALID_JSON, payload=_valid_llm_plan_payload())
            ]
        )
        cfg = StoryPlannerHardeningConfig()
        planner = StoryPlanner(provider, adapter, hardening_config=cfg)

        # 1. Thiếu T03 input cho SKU_TEA -> fail-closed trước khi gọi LLM (không tự tạo TrustedViewMetadata).
        with pytest.raises(UnverifiableEvidenceContextError) as exc_miss:
            planner.draft_plan_hardened(
                _make_goal(),
                request_id="req-miss-t03",
                evaluation_time=T_EVAL,
                conflict_inputs_by_sku={SKU_HONEY: ci_by_sku[SKU_HONEY]},
            )
        assert exc_miss.value.code == "MISSING_TRUSTED_T03_INPUT"

        # 2. Stale EvidenceConflictInput (kv=2 vs P05 live kv=1).
        stale_ci = _make_sku_conflict_input(sku_id=SKU_HONEY, knowledge_version=2)
        with pytest.raises(StalePreparedEvidenceError) as exc_stale:
            planner.draft_plan_hardened(
                _make_goal(),
                request_id="req-stale-t03",
                evaluation_time=T_EVAL,
                conflict_inputs_by_sku={SKU_HONEY: stale_ci, SKU_TEA: ci_by_sku[SKU_TEA]},
            )
        assert exc_stale.value.code == "STALE_PINNED_SKU_CONFLICT_INPUT"

        # 3. Cross-tenant EvidenceConflictInput.
        foreign_ci = _make_sku_conflict_input(tenant_id=TENANT_B, sku_id=SKU_HONEY)
        with pytest.raises(EvidenceScopeMismatchError) as exc_tenant:
            planner.draft_plan_hardened(
                _make_goal(),
                request_id="req-foreign-t03",
                evaluation_time=T_EVAL,
                conflict_inputs_by_sku={SKU_HONEY: foreign_ci, SKU_TEA: ci_by_sku[SKU_TEA]},
            )
        assert exc_tenant.value.code == "CONFLICT_INPUT_SCOPE_MISMATCH"

        # 4a. EvidenceConflictInput phân kỳ nội dung chunk so với P05 live (`GB-REV-07`) -> EVIDENCE_CONTENT_DIVERGENCE.
        divergent_ci = _make_sku_conflict_input(
            sku_id=SKU_HONEY,
            price_vnd=159_000,
            chunk_content="Mật ong hoa cà phê bán với giá 199.000đ mỗi chai 500ml.",
        )
        with pytest.raises(EvidenceScopeMismatchError) as exc_div:
            planner.draft_plan_hardened(
                _make_goal(),
                request_id="req-diverge-t03",
                evaluation_time=T_EVAL,
                conflict_inputs_by_sku={SKU_HONEY: divergent_ci, SKU_TEA: ci_by_sku[SKU_TEA]},
            )
        assert exc_div.value.code == "EVIDENCE_CONTENT_DIVERGENCE"

        # 4b. CONFIRMED_CONFLICT đồng nhất giữa P05 view và corpus T03 của SKU_HONEY (fact 159k vs chunk 199k).
        clean_honey_view = adapter.get_sku_evidence(TENANT_A, SKU_HONEY, at_time=T_EVAL)
        mutated_chunks = tuple(
            (
                {**dict(ch), "content": "Mật ong hoa cà phê bán với giá 199.000đ mỗi chai 500ml."}
                if ch.get("evidence_id") == "ev-e01-honey-usage"
                else dict(ch)
            )
            for ch in clean_honey_view.approved_chunks
        )
        conflicting_honey_view = SkuEvidenceView(
            tenant_id=clean_honey_view.tenant_id,
            sku_id=clean_honey_view.sku_id,
            sku_name=clean_honey_view.sku_name,
            price_vnd=clean_honey_view.price_vnd,
            weight_display=clean_honey_view.weight_display,
            expiry_display=clean_honey_view.expiry_display,
            origin=clean_honey_view.origin,
            ingredients=clean_honey_view.ingredients,
            storage_instructions=clean_honey_view.storage_instructions,
            ocop_status=clean_honey_view.ocop_status,
            ocop_code=clean_honey_view.ocop_code,
            food_safety_verified=clean_honey_view.food_safety_verified,
            rights_status=clean_honey_view.rights_status,
            is_eligible=clean_honey_view.is_eligible,
            ineligible_reasons=clean_honey_view.ineligible_reasons,
            knowledge_version=clean_honey_view.knowledge_version,
            ocop_version=clean_honey_view.ocop_version,
            rights_version=clean_honey_view.rights_version,
            approved_chunks=mutated_chunks,
            allowed_claims=clean_honey_view.allowed_claims,
            prohibited_claims=clean_honey_view.prohibited_claims,
        )

        class _ConflictingViewPort(KnowledgeVerifierPort):
            def get_sku_evidence(
                self,
                tenant_id: str,
                sku_id: str,
                at_time: Optional[datetime] = None,
            ) -> SkuEvidenceView:
                if sku_id == SKU_HONEY and tenant_id == TENANT_A:
                    return conflicting_honey_view
                return adapter.get_sku_evidence(tenant_id, sku_id, at_time=at_time)

            def verify_candidate(
                self,
                candidate: Any,
                verified_at: Optional[datetime] = None,
            ) -> Any:
                return adapter.verify_candidate(candidate, verified_at=verified_at)

        conflicting_planner = StoryPlanner(provider, _ConflictingViewPort(), hardening_config=cfg)
        conflicting_ci = EvidenceConflictInput.from_sku_evidence_view(
            conflicting_honey_view,
            trusted_metadata=_make_trusted_view_metadata(conflicting_honey_view),
        )
        with pytest.raises(EvidenceConflictDetectionError) as exc_conf:
            conflicting_planner.draft_plan_hardened(
                _make_goal(),
                request_id="req-conflict-t03",
                evaluation_time=T_EVAL,
                conflict_inputs_by_sku={SKU_HONEY: conflicting_ci, SKU_TEA: ci_by_sku[SKU_TEA]},
            )
        assert exc_conf.value.code == "CONFIRMED_SKU_EVIDENCE_CONFLICT"

        # 5. Dùng TrustedViewMetadata thay cho conflict_inputs_by_sku phải chạy thành công.
        res_ok = planner.draft_plan_hardened(
            _make_goal(),
            request_id="req-tm-ok",
            evaluation_time=T_EVAL,
            trusted_view_metadata_by_sku=tm_by_sku,
        )
        assert res_ok.plan.approval_status == StoryPlanApprovalStatus.DRAFT
        assert res_ok.conflict_report_for_sku(SKU_HONEY) is not None

    @pytest.mark.parametrize(
        "bad_global_title,bad_global_tp",
        [
            ("Chào mừng mở đầu", "Sản phẩm có giá ưu đãi chỉ 159.000đ hôm nay."),
            ("Quy cách đóng gói", "Mỗi chai dung tích 500ml tiện lợi."),
            ("Thông tin bảo quản", "Hạn sử dụng 24 tháng kể từ ngày sản xuất."),
            ("Chất lượng kiểm định", "Đạt chứng nhận OCOP 4 sao địa phương."),
            ("Lưu ý sử dụng", "Không dùng cho trẻ dưới 1 tuổi."),
            ("Giới thiệu Trà Shan Tuyết", "Mời anh chị xem sản phẩm mới."),
        ],
    )
    def test_ga_fix_14_blocks_unscoped_sku_mentions_and_product_assertions_in_global_topics(
        self,
        bad_global_title: str,
        bad_global_tp: str,
    ) -> None:
        adapter = _make_adapter()
        ci_by_sku, tm_by_sku = _make_conflict_inputs_from_adapter(adapter)
        bad_payload = _valid_llm_plan_payload(
            include_global_arc=True,
            global_title=bad_global_title,
            global_tp=bad_global_tp,
        )
        provider = MockLLMProvider(
            response_sequence=[
                MockResponseStep(behavior=MockBehavior.VALID_JSON, payload=bad_payload),
                MockResponseStep(behavior=MockBehavior.VALID_JSON, payload=_valid_llm_plan_payload(include_global_arc=True)),
            ]
        )
        cfg = StoryPlannerHardeningConfig(
            budget_config=PlannerBudgetConfig(
                max_planner_logical_calls=2,
                max_planner_rewrite_retries=1,
                max_planner_transient_retries=0,
            )
        )
        planner = StoryPlanner(provider, adapter, hardening_config=cfg)
        res = planner.draft_plan_hardened(
            _make_goal(),
            request_id="req-global-rewrite",
            evaluation_time=T_EVAL,
            conflict_inputs_by_sku=ci_by_sku,
            trusted_view_metadata_by_sku=tm_by_sku,
        )
        assert res.budget_snapshot.rewrite_retries_used == 1
        assert res.budget_snapshot.logical_calls_used == 2

    def test_ga_fix_14_blocks_global_refs_disabled_global_and_cross_sku_topic_mixing(self) -> None:
        adapter = _make_adapter()
        ci_by_sku, tm_by_sku = _make_conflict_inputs_from_adapter(adapter)

        # Global topic có fact_refs khác rỗng bị từ chối (kể cả khi allow_global_topics=True).
        global_with_refs = _valid_llm_plan_payload(
            include_global_arc=True,
            global_fact_refs=["ev-e01-honey-usage"],
        )
        # SKU-scoped topic trộn nhắc SKU khác ("Trà Shan Tuyết" trong topic của SKU_HONEY).
        mixed_sku_topic = _valid_llm_plan_payload(
            honey_tp="Kết hợp mật ong cùng Trà Shan Tuyết Hà Giang rất ngon."
        )
        cfg_no_retry = StoryPlannerHardeningConfig(
            budget_config=PlannerBudgetConfig(
                max_planner_logical_calls=1,
                max_planner_rewrite_retries=0,
                max_planner_transient_retries=0,
            )
        )
        for bad_payload in (global_with_refs, mixed_sku_topic):
            provider = MockLLMProvider(
                response_sequence=[
                    MockResponseStep(behavior=MockBehavior.VALID_JSON, payload=bad_payload)
                ]
            )
            with pytest.raises(PlannerBudgetExhaustedError) as exc_fail:
                StoryPlanner(provider, adapter, hardening_config=cfg_no_retry).draft_plan_hardened(
                    _make_goal(),
                    request_id="req-ga14-fail",
                    evaluation_time=T_EVAL,
                    conflict_inputs_by_sku=ci_by_sku,
                    trusted_view_metadata_by_sku=tm_by_sku,
                )
            assert exc_fail.value.code == "LOGICAL_CALL_BUDGET_EXHAUSTED"
            assert exc_fail.value.last_error is not None

        # Khi còn logical calls (M=2, T=1, K=0) nhưng K=0 -> phải chặn bằng REWRITE_BUDGET_EXHAUSTED.
        cfg_zero_rewrite = StoryPlannerHardeningConfig(
            budget_config=PlannerBudgetConfig(
                max_planner_logical_calls=2,
                max_planner_rewrite_retries=0,
                max_planner_transient_retries=1,
            )
        )
        with pytest.raises(PlannerBudgetExhaustedError) as exc_rew_cap:
            StoryPlanner(
                MockLLMProvider(
                    response_sequence=[
                        MockResponseStep(behavior=MockBehavior.VALID_JSON, payload=mixed_sku_topic)
                    ]
                ),
                adapter,
                hardening_config=cfg_zero_rewrite,
            ).draft_plan_hardened(
                _make_goal(),
                request_id="req-ga14-rew-cap",
                evaluation_time=T_EVAL,
                conflict_inputs_by_sku=ci_by_sku,
                trusted_view_metadata_by_sku=tm_by_sku,
            )
        assert exc_rew_cap.value.code == "REWRITE_BUDGET_EXHAUSTED"

        # allow_global_topics=False từ chối global topic sạch.
        cfg_no_global = StoryPlannerHardeningConfig(
            allow_global_topics=False,
            budget_config=PlannerBudgetConfig(
                max_planner_logical_calls=1,
                max_planner_rewrite_retries=0,
                max_planner_transient_retries=0,
            ),
        )
        clean_with_global = _valid_llm_plan_payload(include_global_arc=True)
        with pytest.raises(PlannerBudgetExhaustedError):
            StoryPlanner(
                MockLLMProvider(
                    response_sequence=[
                        MockResponseStep(behavior=MockBehavior.VALID_JSON, payload=clean_with_global)
                    ]
                ),
                adapter,
                hardening_config=cfg_no_global,
            ).draft_plan_hardened(
                _make_goal(),
                request_id="req-no-global",
                evaluation_time=T_EVAL,
                conflict_inputs_by_sku=ci_by_sku,
                trusted_view_metadata_by_sku=tm_by_sku,
            )

    def test_approval_boundary_rejects_forged_mutated_draft_or_policy_and_preserves_legacy_b0(self) -> None:
        adapter = _make_adapter()
        ci_by_sku, tm_by_sku = _make_conflict_inputs_from_adapter(adapter)
        provider = MockLLMProvider(
            response_sequence=[
                MockResponseStep(behavior=MockBehavior.VALID_JSON, payload=_valid_llm_plan_payload())
            ]
        )
        planner = StoryPlanner(
            provider,
            adapter,
            hardening_config=StoryPlannerHardeningConfig(),
        )
        run_res = planner.draft_plan_hardened(
            _make_goal(),
            request_id="req-approve-hardened",
            evaluation_time=T_EVAL,
            conflict_inputs_by_sku=ci_by_sku,
            trusted_view_metadata_by_sku=tm_by_sku,
        )
        assert isinstance(run_res, StoryPlannerRunResult)

        # Từ chối bản nháp bị sửa sau bước validate_draft_story_plan (kể cả arc.preview_text).
        mutated_payload = copy.deepcopy(run_res.plan.model_dump())
        mutated_payload["arcs"][0]["preview_text"] = "Nội dung sửa lén sau khi kiểm định."
        mutated_plan = StoryPlan.model_validate(mutated_payload)
        with pytest.raises(ValueError, match="không khớp với draft_plan"):
            SimulatedMerchantApprovalBoundary.approve_plan(
                mutated_plan,
                approved_by="owner-01",
                approved_at=T_EVAL,
                draft_policy_validation=run_res.draft_policy_validation,
            )

        # Từ chối ReplanFlexibilityPolicy giả mạo bằng model_construct.
        forged_policy = ReplanFlexibilityPolicy.model_construct(
            allow_tactical_replan=False,
            allow_reorder_within_arc=True,
            allow_cross_arc_same_sku=False,
            allow_defer_mandatory_within_sku=False,
            allow_optional_fill_when_mandatory_blocked=False,
            max_replans_per_turn=2,
        )
        with pytest.raises(ValueError):
            SimulatedMerchantApprovalBoundary.approve_plan(
                run_res.plan,
                approved_by="owner-01",
                approved_at=T_EVAL,
                approved_replan_policy=forged_policy,
                draft_policy_validation=run_res.draft_policy_validation,
            )

        # Phê duyệt hợp lệ với ReplanFlexibilityPolicy và draft_policy_validation khớp digest.
        valid_policy = ReplanFlexibilityPolicy(
            allow_tactical_replan=True,
            allow_reorder_within_arc=True,
            max_replans_per_turn=1,
        )
        approved = SimulatedMerchantApprovalBoundary.approve_plan(
            run_res.plan,
            approved_by="owner-01",
            approved_at=T_EVAL,
            approved_replan_policy=valid_policy,
            draft_policy_validation=run_res.draft_policy_validation,
        )
        assert approved.approval_status == StoryPlanApprovalStatus.APPROVED
        assert approved.replan_policy == valid_policy

        # Kiểm chứng tương thích 100% chế độ LEGACY_E01_B0 (không cần evaluation_time hay T03 inputs).
        legacy_provider = MockLLMProvider(
            response_sequence=[
                MockResponseStep(behavior=MockBehavior.VALID_JSON, payload=_valid_llm_plan_payload())
            ]
        )
        legacy_planner = StoryPlanner(
            legacy_provider,
            adapter,
            hardening_config=StoryPlannerHardeningConfig(
                execution_mode=PlannerExecutionMode.LEGACY_E01_B0
            ),
        )
        legacy_plan, legacy_tel = legacy_planner.draft_plan(
            _make_goal(),
            request_id="req-legacy-b0",
        )
        assert legacy_plan.approval_status == StoryPlanApprovalStatus.DRAFT
        assert legacy_tel.raw_response_valid is True
