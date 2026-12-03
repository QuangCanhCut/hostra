"""Bộ lập nháp kế hoạch kể chuyện (`StoryPlanner`) và ranh giới phê duyệt mô phỏng (`Gate G6`).

1. File này giải quyết vấn đề gì?
   Chuyển đổi mục tiêu bán hàng của merchant (`MerchantGoalInput`) và tri thức sản phẩm đã kiểm chứng
   từ P05 (`SkuEvidenceView`) thành bản nháp `StoryPlan` ở trạng thái `DRAFT`, đồng thời ở chế độ
   cứng hóa `E04_HARDENED` thực thi đầy đủ kiểm định mâu thuẫn bằng chứng (`T03`), chính sách chủ đề
   cấm tầng bản nháp (`T04`/`CR-T05-01`), cô lập global topic (`GA-FIX-14`), và quản lý ngân sách/
   timeout hữu hạn (`GA-FIX-02`), tách biệt rành mạch với cổng phê duyệt `SimulatedMerchantApprovalBoundary`.
2. Trách nhiệm chính của module là gì?
   - Định nghĩa `MerchantGoalInput`, `PlannerExecutionMode`, `StoryPlannerHardeningConfig`,
     `StoryPlannerRunResult` và lớp `StoryPlanner` (hỗ trợ song song `LEGACY_E01_B0` và `E04_HARDENED`).
   - Ở chế độ `E04_HARDENED`: yêu cầu nguồn bằng chứng tin cậy T03 cho mọi `pinned_sku_ids`, chạy
     `EvidenceConflictDetector` + `ProhibitedTopicGuard.validate_draft_story_plan()`, kiểm tra
     grounding theo từng SKU/global topic, và điều phối retry qua `PlannerBudgetTracker` +
     `BoundedPlannerCallRunner`.
   - Mở rộng `SimulatedMerchantApprovalBoundary.approve_plan()` với xác thực tùy chọn
     `approved_replan_policy` và `draft_policy_validation` gắn digest bản nháp.
3. Module này liên kết với các thành phần nào?
   Liên kết với `prompt_loader.py`, `draft_dtos.py`, `planner_budget.py`, `p06.adapters.interfaces`,
   `p06.providers.base`, `p06.guardrails.evidence_conflict_detector`, `p06.guardrails.evidence_normalization`,
   `p06.guardrails.prohibited_topic_guard`, `p06.schemas.resilience`, và `p06.schemas.story`.
4. Input và output chính là gì?
   Input là `MerchantGoalInput` + cổng P05 + `LLMProvider` (và ngữ cảnh T03/T04 khi bật `E04_HARDENED`);
   Output là `(StoryPlan[DRAFT], ProviderTelemetry)` hoặc `StoryPlannerRunResult`, và `StoryPlan[APPROVED]`
   sau ranh giới phê duyệt merchant.
5. Có những constraints hoặc invariants quan trọng nào?
   - `StoryPlanner` CHỈ trả về `StoryPlan` ở trạng thái `DRAFT` (`approved_by=None`, `approved_at=None`).
   - Khi `hardening_config is None` hoặc `LEGACY_E01_B0`: bảo toàn 100% hành vi E01 B0 gốc.
   - Ở `E04_HARDENED`: tuyệt đối không tự tạo `TrustedViewMetadata` từ `SkuEvidenceView`, không
     dùng union cross-SKU cho topic, không cho global topic chứa `fact_refs`/`allowed_claim_ids`
     hoặc nhắc SKU/assertion sản phẩm, và luôn check deadline trước khi trả về.
   - Cấm tuyệt đối dùng `model_copy(update=...)`.
"""

from __future__ import annotations

import copy
import json
import re
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator

from p06.adapters.interfaces import KnowledgeVerifierPort, SkuEvidenceView
from p06.guardrails.evidence_conflict_detector import (
    ApprovalMetadataKind,
    ConflictDetectionScope,
    CurrentEvidenceContext,
    EvidenceConflictDetectionError,
    EvidenceConflictDetector,
    EvidenceConflictInput,
    EvidenceScopeMismatchError,
    MetadataProjectionMode,
    PreparedEvidence,
    StalePreparedEvidenceError,
    TrustedViewMetadata,
    UnverifiableEvidenceContextError,
    ValidityBoundKind,
    compute_sku_evidence_view_sha256,
)
from p06.guardrails.evidence_normalization import (
    CatalogEntityMetadata,
    EntityBindingStatus,
    EntityMatcher,
    build_entity_matchers,
    extract_assertions_from_text,
    normalize_unicode_clean,
    strip_vietnamese_accents,
)
from p06.guardrails.prohibited_topic_guard import (
    DraftPolicyValidationResult,
    ProhibitedCheckStatus,
    ProhibitedTopicGuard,
    verify_draft_policy_validation_seal,
)
from p06.planning.draft_dtos import StoryPlanDraftLLMOutput
from p06.planning.planner_budget import (
    BoundedPlannerCallRunner,
    PlannerBudgetExhaustedError,
    PlannerBudgetSnapshot,
    PlannerBudgetTracker,
    PlannerCallerTimeoutError,
    PlannerCallRole,
    PlannerFailureDisposition,
    classify_planner_provider_error,
)
from p06.planning.prompt_loader import load_prompt_template, render_prompt_template
from p06.providers.base import (
    GenerationRequest,
    LLMProvider,
    ProviderError,
    ProviderTelemetry,
)
from p06.schemas.primitives import (
    StrictAwareDatetime,
    StrictPositiveFloat,
)
from p06.schemas.resilience import (
    DEFAULT_MIN_CALL_TIMEOUT_SEC,
    ConflictStatus,
    DegradationType,
    EvidenceConflictGroup,
    EvidenceConflictReport,
    PlannerBudgetConfig,
    ReplanFlexibilityPolicy,
)
from p06.schemas.story import (
    MAX_PINNED_SKUS,
    MIN_PINNED_SKUS,
    NonBlankStr,
    StoryArc,
    StoryPlan,
    StoryPlanApprovalStatus,
    StoryTopic,
    StrictPositiveInt,
)


class MerchantGoalInput(BaseModel):
    """Đầu vào mục tiêu phiên livestream do merchant cung cấp để lập bản nháp `StoryPlan`.

    Attributes:
        tenant_id: Mã tenant sở hữu phiên (cô lập R10).
        session_id: Mã phiên livestream.
        plan_id: Mã định danh dự kiến cho `StoryPlan`.
        plan_revision: Số phiên bản kế hoạch (`>= 1`).
        session_goal: Mục tiêu bán hàng hoặc truyền tải thông điệp của phiên.
        pinned_sku_ids: Danh sách 1–5 `sku_id` được ghim cho phiên (không trùng lặp).
        target_duration_sec: Thời lượng mục tiêu toàn phiên tính bằng giây (`>= 1`).
        mandatory_messages: Danh sách thông điệp bắt buộc merchant yêu cầu đưa vào kế hoạch.
        prohibited_topics: Danh sách chủ đề bị cấm đề cập trong phiên.
        is_synthetic: Cờ đánh dấu dữ liệu tổng hợp phục vụ PoC hay dữ liệu thực.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    tenant_id: NonBlankStr
    session_id: NonBlankStr
    plan_id: NonBlankStr
    plan_revision: StrictPositiveInt = 1
    session_goal: NonBlankStr
    pinned_sku_ids: list[NonBlankStr] = Field(min_length=MIN_PINNED_SKUS, max_length=MAX_PINNED_SKUS)
    target_duration_sec: StrictPositiveInt = 600
    mandatory_messages: list[NonBlankStr] = Field(default_factory=list)
    prohibited_topics: list[NonBlankStr] = Field(default_factory=list)
    is_synthetic: StrictBool = True

    @field_validator("pinned_sku_ids")
    @classmethod
    def validate_unique_pinned_skus(cls, value: list[str]) -> list[str]:
        """Bảo đảm danh sách `pinned_sku_ids` không chứa mã SKU trùng lặp."""
        seen: set[str] = set()
        for sku_id in value:
            if sku_id in seen:
                raise ValueError(f"pinned_sku_ids chứa sku_id trùng lặp: '{sku_id}'.")
            seen.add(sku_id)
        return value


def _serialize_untrusted_knowledge_block(
    evidence_by_sku: dict[str, SkuEvidenceView],
) -> str:
    """Tuần tự hóa ảnh chụp tri thức P05 thành khối JSON đặt trong thẻ `<untrusted_knowledge_data>`."""
    payload: list[dict[str, Any]] = []
    for sku_id, view in evidence_by_sku.items():
        payload.append(
            {
                "sku_id": sku_id,
                "sku_name": view.sku_name,
                "price_vnd": view.price_vnd,
                "weight_display": view.weight_display,
                "expiry_display": view.expiry_display,
                "origin": view.origin,
                "ingredients": list(view.ingredients),
                "storage_instructions": view.storage_instructions,
                "ocop_status": view.ocop_status,
                "ocop_code": view.ocop_code,
                "knowledge_version": view.knowledge_version,
                "approved_chunks": [dict(chunk) for chunk in view.approved_chunks],
                "allowed_claims": [dict(claim) for claim in view.allowed_claims],
                "prohibited_claims": list(view.prohibited_claims),
            }
        )
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _extract_valid_evidence_and_claim_ids(
    evidence_by_sku: dict[str, SkuEvidenceView],
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """Trích xuất tập `evidence_id` và `claim_id` hợp lệ theo từng SKU từ kho P05 live."""
    evidence_ids_by_sku: dict[str, set[str]] = {}
    claim_ids_by_sku: dict[str, set[str]] = {}
    for sku_id, view in evidence_by_sku.items():
        evidence_ids_by_sku[sku_id] = {
            chunk["evidence_id"].strip()
            for chunk in view.approved_chunks
            if isinstance(chunk.get("evidence_id"), str) and chunk["evidence_id"].strip()
        }
        claim_ids_by_sku[sku_id] = {
            claim["claim_id"].strip()
            for claim in view.allowed_claims
            if isinstance(claim.get("claim_id"), str) and claim["claim_id"].strip()
        }
    return evidence_ids_by_sku, claim_ids_by_sku


class PlannerExecutionMode(str, Enum):
    """Chế độ thực thi của `StoryPlanner` (bảo toàn B0 tương thích ngược vs E04 hardened)."""

    LEGACY_E01_B0 = "LEGACY_E01_B0"
    E04_HARDENED = "E04_HARDENED"


class StoryPlannerHardeningConfig(BaseModel):
    """Cấu hình cứng hóa E04 cho `StoryPlanner` (`GA-FIX-02/03/14`; provenance phê duyệt ở `SimulatedMerchantApprovalBoundary` `GA-FIX-04`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    execution_mode: PlannerExecutionMode = PlannerExecutionMode.E04_HARDENED
    budget_config: PlannerBudgetConfig = Field(default_factory=PlannerBudgetConfig)
    min_call_timeout_sec: StrictPositiveFloat = DEFAULT_MIN_CALL_TIMEOUT_SEC
    allow_global_topics: StrictBool = True
    extra_system_prohibited_phrases: tuple[NonBlankStr, ...] = ()


class StoryPlannerRunResult(BaseModel):
    """Kết quả bất biến của một lượt chạy `StoryPlanner.draft_plan_hardened()`."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    plan: StoryPlan
    telemetry: ProviderTelemetry
    budget_snapshot: PlannerBudgetSnapshot
    conflict_reports_by_sku: tuple[tuple[NonBlankStr, EvidenceConflictReport], ...]
    draft_policy_validation: DraftPolicyValidationResult
    evaluation_time: StrictAwareDatetime
    degradation_type: DegradationType = DegradationType.NONE

    @property
    def logical_calls_used(self) -> int:
        """Tổng số logical provider calls đã sử dụng trong lượt lập kế hoạch."""
        return self.budget_snapshot.logical_calls_used

    def conflict_report_for_sku(self, sku_id: str) -> Optional[EvidenceConflictReport]:
        """Truy xuất báo cáo kiểm tra mâu thuẫn T03 cho một `sku_id` cụ thể."""
        for sid, report in self.conflict_reports_by_sku:
            if sid == sku_id:
                return report
        return None


class _RetryableDraftValidationError(ValueError):
    """Lỗi kiểm định bản nháp tất định có thể khắc phục bằng rewrite (`RETRYABLE_REWRITE`)."""


_PRODUCT_SPECIFIC_ASSERTION_GROUPS: frozenset[EvidenceConflictGroup] = frozenset(
    {
        EvidenceConflictGroup.PRICE,
        EvidenceConflictGroup.WEIGHT_SPEC,
        EvidenceConflictGroup.EXPIRY,
        EvidenceConflictGroup.OCOP_CERTIFICATION,
        EvidenceConflictGroup.SAFETY_AND_USAGE,
    }
)


def _contains_whole_phrase_ci(haystack: str, phrase: str) -> bool:
    if not phrase:
        return False
    return re.search(rf"(?<!\w){re.escape(phrase)}(?!\w)", haystack, flags=re.IGNORECASE) is not None


def _match_skus_in_text_strict(text: str, matchers: tuple[EntityMatcher, ...]) -> tuple[str, ...]:
    """Phát hiện toàn bộ `sku_id` được nhắc rõ trong văn bản dựa trên `EntityMatcher` của T03."""
    lower = " ".join(normalize_unicode_clean(text).lower().split())
    unaccented = strip_vietnamese_accents(lower)
    matched: list[str] = []
    for matcher in matchers:
        found = any(_contains_whole_phrase_ci(lower, pat) for pat in matcher.accented_patterns)
        if not found:
            found = any(_contains_whole_phrase_ci(unaccented, pat) for pat in matcher.unaccented_patterns)
        if found:
            matched.append(matcher.sku_id)
    return tuple(matched)


def _is_authoritative_full_record(
    rec: Any,
    view: SkuEvidenceView,
    evaluation_time: datetime,
) -> bool:
    """Kiểm định quyền hạn, phạm vi tenant/SKU, phiên bản và cửa sổ hiệu lực cho bản ghi `FULL_RECORDS` (`FINAL-02`)."""
    if rec.tenant_id != view.tenant_id or rec.sku_id != view.sku_id:
        return False
    if rec.approval_kind != ApprovalMetadataKind.EXPLICIT:
        return False
    if (rec.approval_status or "").strip().upper() != "APPROVED":
        return False
    if rec.knowledge_version != view.knowledge_version:
        return False
    if rec.validity_kind == ValidityBoundKind.UNKNOWN_DROPPED_BY_PROJECTION:
        return False
    if rec.validity_kind in (
        ValidityBoundKind.EXPLICIT_BOUNDED,
        ValidityBoundKind.EXPLICIT_UNBOUNDED_END,
    ):
        if rec.valid_from is not None and evaluation_time < rec.valid_from:
            return False
        if rec.valid_until is not None and evaluation_time > rec.valid_until:
            return False
    return True


def _verify_conflict_input_matches_evidence_view(
    raw_ci: EvidenceConflictInput,
    view: SkuEvidenceView,
    *,
    evaluation_time: datetime,
) -> None:
    """Đối chiếu nhất quán nội dung và thẩm quyền giữa `EvidenceConflictInput` và `SkuEvidenceView` P05 (`GB-REV-07`, `FINAL-02`)."""
    if raw_ci.trusted_view_metadata is not None:
        live_digest = compute_sku_evidence_view_sha256(view)
        if raw_ci.trusted_view_metadata.view_content_sha256 != live_digest:
            raise EvidenceScopeMismatchError(
                f"view_content_sha256 của '{view.sku_id}' lệch với SkuEvidenceView P05 live.",
                code="EVIDENCE_CONTENT_DIVERGENCE",
            )

    is_full_records = raw_ci.projection_mode != MetadataProjectionMode.LOSSY_VIEW
    fact = raw_ci.fact
    if is_full_records and not _is_authoritative_full_record(fact, view, evaluation_time):
        raise EvidenceScopeMismatchError(
            f"FactRecord của '{view.sku_id}' trong FULL_RECORDS không đạt kiểm định thẩm quyền/hiệu lực.",
            code="EVIDENCE_CONTENT_DIVERGENCE",
        )
    if (
        normalize_unicode_clean(fact.sku_name) != normalize_unicode_clean(view.sku_name)
        or fact.price_vnd != view.price_vnd
        or normalize_unicode_clean(fact.weight_display) != normalize_unicode_clean(view.weight_display)
        or normalize_unicode_clean(fact.expiry_display) != normalize_unicode_clean(view.expiry_display)
        or normalize_unicode_clean(fact.origin) != normalize_unicode_clean(view.origin)
        or tuple(normalize_unicode_clean(i) for i in fact.ingredients)
        != tuple(normalize_unicode_clean(i) for i in view.ingredients)
        or normalize_unicode_clean(fact.storage_instructions)
        != normalize_unicode_clean(view.storage_instructions)
    ):
        raise EvidenceScopeMismatchError(
            f"Nội dung FactRecord của '{view.sku_id}' phân kỳ so với SkuEvidenceView P05 live.",
            code="EVIDENCE_CONTENT_DIVERGENCE",
        )

    elig = raw_ci.eligibility
    if (
        elig.ocop_status != view.ocop_status
        or elig.ocop_code != view.ocop_code
        or elig.food_safety_verified != view.food_safety_verified
        or elig.rights_status != view.rights_status
    ):
        raise EvidenceScopeMismatchError(
            f"Nội dung EligibilityRecord của '{view.sku_id}' phân kỳ so với SkuEvidenceView P05 live.",
            code="EVIDENCE_CONTENT_DIVERGENCE",
        )

    def _chunk_applicable(c: Any) -> bool:
        if is_full_records:
            return _is_authoritative_full_record(c, view, evaluation_time)
        return (c.tenant_id is None or c.tenant_id == view.tenant_id) and (
            c.sku_id is None or c.sku_id == view.sku_id
        )

    def _claim_applicable(c: Any) -> bool:
        if is_full_records:
            return _is_authoritative_full_record(c, view, evaluation_time)
        return (c.tenant_id is None or c.tenant_id == view.tenant_id) and (
            c.sku_id is None or c.sku_id == view.sku_id
        )

    ci_chunks_by_id = {
        c.evidence_id: normalize_unicode_clean(c.content)
        for c in raw_ci.chunks
        if _chunk_applicable(c)
    }
    for v_chunk in view.approved_chunks:
        ev_id = str(v_chunk["evidence_id"])
        v_content = normalize_unicode_clean(str(v_chunk["content"]))
        if ev_id not in ci_chunks_by_id or ci_chunks_by_id[ev_id] != v_content:
            raise EvidenceScopeMismatchError(
                f"Evidence chunk '{ev_id}' của '{view.sku_id}' bị thiếu hoặc phân kỳ nội dung so với P05 live.",
                code="EVIDENCE_CONTENT_DIVERGENCE",
            )

    ci_allowed_by_id = {
        c.claim_id: normalize_unicode_clean(c.claim_text)
        for c in raw_ci.claims
        if c.category.upper() != "PROHIBITED" and _claim_applicable(c)
    }
    for v_claim in view.allowed_claims:
        cid = str(v_claim["claim_id"])
        v_text = normalize_unicode_clean(str(v_claim.get("claim_text", "")))
        if cid not in ci_allowed_by_id or (v_text and ci_allowed_by_id[cid] != v_text):
            raise EvidenceScopeMismatchError(
                f"Allowed claim '{cid}' của '{view.sku_id}' bị thiếu hoặc phân kỳ nội dung so với P05 live.",
                code="EVIDENCE_CONTENT_DIVERGENCE",
            )

    if is_full_records:
        ci_prohibited_texts = {
            normalize_unicode_clean(c.claim_text).lower()
            for c in raw_ci.claims
            if c.category.upper() == "PROHIBITED" and _claim_applicable(c)
        }
        for p_phrase in view.prohibited_claims:
            norm_p = normalize_unicode_clean(p_phrase).lower()
            if norm_p not in ci_prohibited_texts:
                raise EvidenceScopeMismatchError(
                    f"Prohibited claim '{p_phrase}' trong SkuEvidenceView P05 live bị thiếu hoặc không hợp lệ thẩm quyền trong EvidenceConflictInput.",
                    code="EVIDENCE_CONTENT_DIVERGENCE",
                )


class StoryPlanner:
    """Bộ lập bản nháp `StoryPlan` bám chặt tri thức P05 đã kiểm chứng và bất biến Gate G6.

    Lý do thiết kế:
        `StoryPlanner` chỉ dùng DTO đầu ra thô (`StoryPlanDraftLLMOutput`) cho LLM để model
        không thể tự điền `approval_status=APPROVED` hoặc thay đổi `knowledge_versions_by_sku`;
        toàn bộ metadata thẩm quyền được hydrate từ nguồn P05 live với trạng thái cứng `DRAFT`.
    """

    def __init__(
        self,
        llm_provider: LLMProvider,
        knowledge_verifier: KnowledgeVerifierPort,
        prompts_dir: Optional[Path] = None,
        hardening_config: Optional[StoryPlannerHardeningConfig] = None,
        monotonic_clock: Callable[[], float] = time.monotonic,
        prohibited_topic_guard: Optional[ProhibitedTopicGuard] = None,
        conflict_detector: Optional[EvidenceConflictDetector] = None,
        call_runner: Optional[BoundedPlannerCallRunner] = None,
    ) -> None:
        """Khởi tạo `StoryPlanner` với provider LLM, cổng P05 và cấu hình cứng hóa E04 tùy chọn.

        Args:
            llm_provider: Nhà cung cấp LLM trừu tượng (Mock, Ollama hoặc Gemini).
            knowledge_verifier: Cổng truy xuất tri thức và điều kiện SKU từ P05.
            prompts_dir: Thư mục chứa prompt templates tùy chọn (mặc định `DEFAULT_PROMPTS_DIR`).
            hardening_config: Cấu hình E04 (`None` hoặc `LEGACY_E01_B0` giữ 100% hành vi E01 B0).
            monotonic_clock: Đồng hồ đơn điệu tiêm được phục vụ kiểm thử budget/deadline tất định.
            prohibited_topic_guard: Bộ bảo vệ chủ đề cấm T04 tùy chọn (dùng kiểm định tầng draft).
            conflict_detector: Bộ phát hiện mâu thuẫn bằng chứng T03 tùy chọn.
            call_runner: Bộ thực thi worker gắn vòng đời `StoryPlanner` (chống vượt qua khóa in-flight xuyên lượt).
        """
        self._llm_provider: LLMProvider = llm_provider
        self._knowledge_verifier: KnowledgeVerifierPort = knowledge_verifier
        self._prompts_dir: Optional[Path] = prompts_dir
        self._hardening_config: Optional[StoryPlannerHardeningConfig] = hardening_config
        self._monotonic_clock: Callable[[], float] = monotonic_clock
        extra_phrases = (
            hardening_config.extra_system_prohibited_phrases
            if hardening_config is not None
            else ()
        )
        self._prohibited_topic_guard: ProhibitedTopicGuard = (
            prohibited_topic_guard
            if prohibited_topic_guard is not None
            else ProhibitedTopicGuard(extra_system_prohibited_phrases=extra_phrases)
        )
        self._conflict_detector: EvidenceConflictDetector = (
            conflict_detector if conflict_detector is not None else EvidenceConflictDetector()
        )
        self._runner_lock = threading.RLock()
        self._hung_runners: list[BoundedPlannerCallRunner] = []
        self._external_call_runner: bool = call_runner is not None
        self._call_runner: Optional[BoundedPlannerCallRunner] = call_runner

    def close(self, wait: bool = False) -> None:
        """Đóng runner nội bộ của `StoryPlanner` (vẫn giữ chốt chặn nếu còn hung worker sống)."""
        with self._runner_lock:
            self._hung_runners = [r for r in self._hung_runners if r.has_live_hung_worker]
            if not self._external_call_runner and self._call_runner is not None:
                self._call_runner.close(wait=wait)
                if self._call_runner.has_live_hung_worker:
                    self._hung_runners.append(self._call_runner)
                self._call_runner = None

    def _acquire_call_runner(self) -> BoundedPlannerCallRunner:
        """Lấy runner gắn vòng đời `StoryPlanner`, fail-closed nếu còn worker timeout chưa thoát."""
        with self._runner_lock:
            self._hung_runners = [r for r in self._hung_runners if r.has_live_hung_worker]
            if self._hung_runners:
                raise PlannerCallerTimeoutError(
                    "Từ chối thực thi lượt mới vì worker từ lượt timeout trước trên StoryPlanner này vẫn đang treo.",
                    code="UNRESOLVED_IN_FLIGHT_ATTEMPT",
                    timeout_sec=0.0,
                )
            if self._call_runner is not None:
                if self._call_runner.has_live_hung_worker:
                    raise PlannerCallerTimeoutError(
                        "Từ chối thực thi lượt mới vì worker từ lượt timeout trước trên StoryPlanner này vẫn đang treo.",
                        code="UNRESOLVED_IN_FLIGHT_ATTEMPT",
                        timeout_sec=0.0,
                    )
                if self._external_call_runner:
                    if self._call_runner.has_unresolved_in_flight_attempt:
                        raise PlannerCallerTimeoutError(
                            "Runner được tiêm vào StoryPlanner đã bị khóa sau caller timeout.",
                            code="UNRESOLVED_IN_FLIGHT_ATTEMPT",
                            timeout_sec=0.0,
                        )
                    return self._call_runner
                if self._call_runner.has_unresolved_in_flight_attempt:
                    # Worker cũ đã thoát hoàn toàn sau timeout -> thay runner mới an toàn.
                    self._call_runner.close(wait=False)
                    self._call_runner = BoundedPlannerCallRunner()
                return self._call_runner
            self._call_runner = BoundedPlannerCallRunner()
            return self._call_runner

    def _fetch_eligible_evidence(
        self,
        goal: MerchantGoalInput,
        at_time: Optional[datetime],
    ) -> dict[str, SkuEvidenceView]:
        """Nạp và kiểm tra điều kiện `is_eligible` cho toàn bộ SKU ghim trong `goal`."""
        evidence_by_sku: dict[str, SkuEvidenceView] = {}
        for sku_id in goal.pinned_sku_ids:
            view = self._knowledge_verifier.get_sku_evidence(
                goal.tenant_id,
                sku_id,
                at_time=at_time,
            )
            # Phòng thủ chiều sâu: đảm bảo adapter không trả về bản chụp thuộc tenant khác.
            if view.tenant_id != goal.tenant_id:
                raise PermissionError(
                    f"Vi phạm cô lập tenant: nhận được tenant_id='{view.tenant_id}' "
                    f"cho yêu cầu '{goal.tenant_id}'."
                )
            if not view.is_eligible:
                raise ValueError(
                    f"SKU '{sku_id}' không đủ điều kiện lập kế hoạch StoryPlan: "
                    f"{list(view.ineligible_reasons)}."
                )
            evidence_by_sku[sku_id] = view
        return evidence_by_sku

    @staticmethod
    def _validate_draft_grounding(
        draft: StoryPlanDraftLLMOutput,
        pinned_sku_ids: list[str],
        evidence_by_sku: dict[str, SkuEvidenceView],
    ) -> None:
        """Đối chiếu chặt mọi `sku_id`, `fact_refs` và `allowed_claim_ids` của bản nháp với P05 live."""
        pinned_set = set(pinned_sku_ids)
        evidence_ids_by_sku, claim_ids_by_sku = _extract_valid_evidence_and_claim_ids(evidence_by_sku)
        all_valid_evidence_ids = {
            ev_id for ev_set in evidence_ids_by_sku.values() for ev_id in ev_set
        }
        all_valid_claim_ids = {
            clm_id for clm_set in claim_ids_by_sku.values() for clm_id in clm_set
        }

        for arc_draft in draft.arcs:
            if arc_draft.sku_id is not None and arc_draft.sku_id not in pinned_set:
                raise ValueError(
                    f"Arc nháp '{arc_draft.arc_id}' tham chiếu sku_id='{arc_draft.sku_id}' "
                    f"nằm ngoài pinned_sku_ids={pinned_sku_ids}."
                )

            for topic_draft in arc_draft.topics:
                if topic_draft.sku_id is not None and topic_draft.sku_id not in pinned_set:
                    raise ValueError(
                        f"Topic nháp '{topic_draft.topic_id}' tham chiếu sku_id='{topic_draft.sku_id}' "
                        f"nằm ngoài pinned_sku_ids={pinned_sku_ids}."
                    )

                effective_sku_id = (
                    topic_draft.sku_id if topic_draft.sku_id is not None else arc_draft.sku_id
                )
                allowed_ev_ids = (
                    evidence_ids_by_sku[effective_sku_id]
                    if effective_sku_id is not None
                    else all_valid_evidence_ids
                )
                allowed_clm_ids = (
                    claim_ids_by_sku[effective_sku_id]
                    if effective_sku_id is not None
                    else all_valid_claim_ids
                )

                unknown_refs = [ref for ref in topic_draft.fact_refs if ref not in allowed_ev_ids]
                if unknown_refs:
                    raise ValueError(
                        f"Topic nháp '{topic_draft.topic_id}' chứa fact_refs không hợp lệ hoặc "
                        f"bịa đặt cho SKU '{effective_sku_id}': {unknown_refs}."
                    )

                unknown_claims = [
                    clm for clm in topic_draft.allowed_claim_ids if clm not in allowed_clm_ids
                ]
                if unknown_claims:
                    raise ValueError(
                        f"Topic nháp '{topic_draft.topic_id}' chứa allowed_claim_ids không hợp lệ "
                        f"hoặc bịa đặt cho SKU '{effective_sku_id}': {unknown_claims}."
                    )

    @staticmethod
    def _validate_draft_grounding_hardened(
        draft: StoryPlanDraftLLMOutput,
        *,
        tenant_id: str,
        pinned_sku_ids: list[str],
        evidence_by_sku: dict[str, SkuEvidenceView],
        matchers: tuple[EntityMatcher, ...],
        allow_global_topics: bool,
    ) -> None:
        """Đối chiếu chặt phạm vi SKU và cô lập global topic theo `GA-FIX-14`."""
        pinned_set = set(pinned_sku_ids)
        evidence_ids_by_sku, claim_ids_by_sku = _extract_valid_evidence_and_claim_ids(evidence_by_sku)

        for arc_draft in draft.arcs:
            if arc_draft.sku_id is not None and arc_draft.sku_id not in pinned_set:
                raise _RetryableDraftValidationError(
                    f"Arc nháp '{arc_draft.arc_id}' tham chiếu sku_id='{arc_draft.sku_id}' "
                    f"nằm ngoài pinned_sku_ids={pinned_sku_ids}."
                )

            arc_texts = [arc_draft.title]
            if arc_draft.preview_text is not None:
                arc_texts.append(arc_draft.preview_text)
            if arc_draft.sku_id is not None:
                for arc_text in arc_texts:
                    mentioned_skus = _match_skus_in_text_strict(arc_text, matchers)
                    foreign_mentions = [s for s in mentioned_skus if s != arc_draft.sku_id]
                    if foreign_mentions:
                        raise _RetryableDraftValidationError(
                            f"Arc '{arc_draft.arc_id}' gắn SKU '{arc_draft.sku_id}' nhưng trộn "
                            f"nhắc tên SKU khác ({foreign_mentions})."
                        )
                    arc_assertions = extract_assertions_from_text(
                        arc_text,
                        target_sku_id=arc_draft.sku_id,
                        matchers=matchers,
                        allow_single_sku_default=True,
                    )
                    for assertion in arc_assertions:
                        if assertion.entity_binding_status in {
                            EntityBindingStatus.EXACT_OTHER_SKU,
                            EntityBindingStatus.AMBIGUOUS_ENTITY,
                        } or (assertion.entity_id is not None and assertion.entity_id != arc_draft.sku_id):
                            raise _RetryableDraftValidationError(
                                f"Arc '{arc_draft.arc_id}' gắn SKU '{arc_draft.sku_id}' nhưng chứa "
                                f"assertion lệch hoặc mơ hồ thực thể ({assertion.entity_binding_status.value})."
                            )
            else:
                topic_skus_in_arc = {t.sku_id for t in arc_draft.topics if t.sku_id is not None}
                for arc_text in arc_texts:
                    mentioned_skus = _match_skus_in_text_strict(arc_text, matchers)
                    if not topic_skus_in_arc and mentioned_skus:
                        raise _RetryableDraftValidationError(
                            f"Global arc '{arc_draft.arc_id}' không được nhắc tên SKU cụ thể "
                            f"({list(mentioned_skus)})."
                        )
                    foreign_arc_mentions = [s for s in mentioned_skus if s not in topic_skus_in_arc]
                    if topic_skus_in_arc and foreign_arc_mentions:
                        raise _RetryableDraftValidationError(
                            f"Arc '{arc_draft.arc_id}' (sku_id=None) nhắc SKU ngoài danh sách topic của arc "
                            f"({foreign_arc_mentions})."
                        )
                    arc_assertions = extract_assertions_from_text(
                        arc_text,
                        target_sku_id=f"__GLOBAL_UNSCOPED_{tenant_id}__",
                        matchers=matchers,
                        allow_single_sku_default=False,
                    )
                    for assertion in arc_assertions:
                        if (
                            assertion.group in _PRODUCT_SPECIFIC_ASSERTION_GROUPS
                            or (not topic_skus_in_arc and assertion.entity_id is not None)
                        ):
                            raise _RetryableDraftValidationError(
                                f"Arc '{arc_draft.arc_id}' (sku_id=None) chứa assertion sản phẩm "
                                f"({assertion.group.value}: '{assertion.source_span}') khi chưa gắn SKU."
                            )

            for topic_draft in arc_draft.topics:
                if topic_draft.sku_id is not None and topic_draft.sku_id not in pinned_set:
                    raise _RetryableDraftValidationError(
                        f"Topic nháp '{topic_draft.topic_id}' tham chiếu sku_id='{topic_draft.sku_id}' "
                        f"nằm ngoài pinned_sku_ids={pinned_sku_ids}."
                    )

                effective_sku_id = (
                    topic_draft.sku_id if topic_draft.sku_id is not None else arc_draft.sku_id
                )
                if effective_sku_id is not None:
                    # Khóa cứng fact_refs và allowed_claim_ids về đúng SKU hiệu lực (cấm cross-SKU union).
                    allowed_ev_ids = evidence_ids_by_sku[effective_sku_id]
                    allowed_clm_ids = claim_ids_by_sku[effective_sku_id]

                    unknown_refs = [ref for ref in topic_draft.fact_refs if ref not in allowed_ev_ids]
                    if unknown_refs:
                        raise _RetryableDraftValidationError(
                            f"Topic nháp '{topic_draft.topic_id}' chứa fact_refs không hợp lệ cho "
                            f"SKU '{effective_sku_id}': {unknown_refs}."
                        )

                    unknown_claims = [
                        clm for clm in topic_draft.allowed_claim_ids if clm not in allowed_clm_ids
                    ]
                    if unknown_claims:
                        raise _RetryableDraftValidationError(
                            f"Topic nháp '{topic_draft.topic_id}' chứa allowed_claim_ids không hợp lệ "
                            f"cho SKU '{effective_sku_id}': {unknown_claims}."
                        )

                    # Chặn trộn nhiều SKU khác nhau hoặc thực thể mơ hồ trong cùng một topic SKU-scoped.
                    for field_text in (topic_draft.title, *topic_draft.talking_points):
                        mentioned_skus = _match_skus_in_text_strict(field_text, matchers)
                        foreign_mentions = [s for s in mentioned_skus if s != effective_sku_id]
                        if foreign_mentions:
                            raise _RetryableDraftValidationError(
                                f"Topic '{topic_draft.topic_id}' gắn SKU '{effective_sku_id}' nhưng trộn "
                                f"nhắc tên SKU khác ({foreign_mentions})."
                            )
                        assertions = extract_assertions_from_text(
                            field_text,
                            target_sku_id=effective_sku_id,
                            matchers=matchers,
                            allow_single_sku_default=True,
                        )
                        for assertion in assertions:
                            if assertion.entity_binding_status in {
                                EntityBindingStatus.EXACT_OTHER_SKU,
                                EntityBindingStatus.AMBIGUOUS_ENTITY,
                            } or (
                                assertion.entity_id is not None and assertion.entity_id != effective_sku_id
                            ):
                                raise _RetryableDraftValidationError(
                                    f"Topic '{topic_draft.topic_id}' gắn SKU '{effective_sku_id}' nhưng chứa "
                                    f"assertion lệch hoặc mơ hồ thực thể ({assertion.entity_binding_status.value}, "
                                    f"entity_id='{assertion.entity_id}')."
                                )
                else:
                    # Global topic (arc.sku_id is None and topic.sku_id is None).
                    if not allow_global_topics:
                        raise _RetryableDraftValidationError(
                            f"Global topic '{topic_draft.topic_id}' bị từ chối vì allow_global_topics=False."
                        )
                    if topic_draft.fact_refs:
                        raise _RetryableDraftValidationError(
                            f"Global topic '{topic_draft.topic_id}' (sku_id=None) không được phép chứa "
                            f"fact_refs={topic_draft.fact_refs}."
                        )
                    if topic_draft.allowed_claim_ids:
                        raise _RetryableDraftValidationError(
                            f"Global topic '{topic_draft.topic_id}' (sku_id=None) không được phép chứa "
                            f"allowed_claim_ids={topic_draft.allowed_claim_ids}."
                        )

                    for field_text in (topic_draft.title, *topic_draft.talking_points):
                        mentioned_skus = _match_skus_in_text_strict(field_text, matchers)
                        if mentioned_skus:
                            raise _RetryableDraftValidationError(
                                f"Global topic '{topic_draft.topic_id}' không được nhắc tên SKU cụ thể "
                                f"({list(mentioned_skus)})."
                            )
                        assertions = extract_assertions_from_text(
                            field_text,
                            target_sku_id=f"__GLOBAL_UNSCOPED_{tenant_id}__",
                            matchers=matchers,
                            allow_single_sku_default=False,
                        )
                        for assertion in assertions:
                            if (
                                assertion.group in _PRODUCT_SPECIFIC_ASSERTION_GROUPS
                                or assertion.entity_id is not None
                            ):
                                raise _RetryableDraftValidationError(
                                    f"Global topic '{topic_draft.topic_id}' chứa assertion sản phẩm "
                                    f"({assertion.group.value}: '{assertion.source_span}') khi chưa gắn SKU."
                                )

    @staticmethod
    def _hydrate_draft_plan(
        *,
        goal: MerchantGoalInput,
        draft: StoryPlanDraftLLMOutput,
        knowledge_versions_by_sku: dict[str, int],
    ) -> StoryPlan:
        """Chuyển đổi `StoryPlanDraftLLMOutput` thành `StoryPlan` ở trạng thái cứng `DRAFT`."""
        hydrated_arcs = [
            StoryArc(
                arc_id=arc_draft.arc_id,
                position=position,
                title=arc_draft.title,
                sku_id=arc_draft.sku_id,
                target_duration_sec=arc_draft.target_duration_sec,
                topics=[
                    StoryTopic(
                        topic_id=topic_draft.topic_id,
                        title=topic_draft.title,
                        sku_id=topic_draft.sku_id,
                        is_mandatory=topic_draft.is_mandatory,
                        fact_refs=list(topic_draft.fact_refs),
                        allowed_claim_ids=list(topic_draft.allowed_claim_ids),
                        talking_points=list(topic_draft.talking_points),
                    )
                    for topic_draft in arc_draft.topics
                ],
                breakpoint_hint=arc_draft.breakpoint_hint,
                preview_text=arc_draft.preview_text,
                reviewed_by_merchant=False,
            )
            for position, arc_draft in enumerate(draft.arcs, start=1)
        ]

        # Luôn khóa trạng thái khởi tạo là DRAFT (Gate G6); tuyệt đối không tự duyệt trong planner.
        return StoryPlan(
            plan_id=goal.plan_id,
            tenant_id=goal.tenant_id,
            session_id=goal.session_id,
            plan_revision=goal.plan_revision,
            approval_status=StoryPlanApprovalStatus.DRAFT,
            approved_by=None,
            approved_at=None,
            session_goal=goal.session_goal,
            pinned_sku_ids=list(goal.pinned_sku_ids),
            mandatory_messages=list(goal.mandatory_messages),
            prohibited_topics=list(goal.prohibited_topics),
            knowledge_versions_by_sku=knowledge_versions_by_sku,
            arcs=hydrated_arcs,
            is_synthetic=goal.is_synthetic,
        )

    def _draft_plan_legacy_b0(
        self,
        goal: MerchantGoalInput,
        *,
        request_id: str,
        at_time: Optional[datetime] = None,
        seed: Optional[int] = None,
        data_classification: str = "SYNTHETIC",
    ) -> tuple[StoryPlan, ProviderTelemetry]:
        """Thực thi lập nháp theo hợp đồng E01 B0 gốc (100% tương thích ngược)."""
        if not isinstance(request_id, str) or not request_id.strip():
            raise ValueError("request_id không được rỗng khi gọi StoryPlanner.draft_plan().")

        evidence_by_sku = self._fetch_eligible_evidence(goal, at_time=at_time)
        knowledge_versions_by_sku = {
            sku_id: view.knowledge_version for sku_id, view in evidence_by_sku.items()
        }

        template = load_prompt_template("story_planner.txt", prompts_dir=self._prompts_dir)
        rendered_prompt = render_prompt_template(
            template,
            {
                "session_goal": goal.session_goal,
                "pinned_skus": ", ".join(goal.pinned_sku_ids),
                "mandatory_messages": json.dumps(goal.mandatory_messages, ensure_ascii=False),
                "prohibited_topics": json.dumps(goal.prohibited_topics, ensure_ascii=False),
                "target_duration_sec": str(goal.target_duration_sec),
                "untrusted_knowledge_block": _serialize_untrusted_knowledge_block(evidence_by_sku),
            },
        )

        request = GenerationRequest(
            request_id=request_id.strip(),
            system_prompt=rendered_prompt,
            user_prompt=(
                f"Hãy lập StoryPlanDraftLLMOutput dạng JSON cho mục tiêu '{goal.session_goal}' "
                f"với các SKU được ghim {goal.pinned_sku_ids}."
            ),
            prompt_version=template.version,
            data_classification=data_classification,
            seed=seed,
            metadata={
                "plan_id": goal.plan_id,
                "plan_revision": goal.plan_revision,
                "prompt_name": template.name,
                "prompt_sha256": template.sha256,
            },
        )
        gen_result = self._llm_provider.generate_structured(request, StoryPlanDraftLLMOutput)
        draft = gen_result.parsed_output

        self._validate_draft_grounding(draft, goal.pinned_sku_ids, evidence_by_sku)
        draft_plan = self._hydrate_draft_plan(
            goal=goal,
            draft=draft,
            knowledge_versions_by_sku=knowledge_versions_by_sku,
        )
        return draft_plan, gen_result.telemetry

    def draft_plan_hardened(
        self,
        goal: MerchantGoalInput,
        *,
        request_id: str,
        evaluation_time: StrictAwareDatetime,
        conflict_inputs_by_sku: Optional[Mapping[str, EvidenceConflictInput]] = None,
        trusted_view_metadata_by_sku: Optional[Mapping[str, TrustedViewMetadata]] = None,
        catalog_entities: Sequence[CatalogEntityMetadata] = (),
        at_time: Optional[datetime] = None,
        seed: Optional[int] = None,
        data_classification: str = "SYNTHETIC",
    ) -> StoryPlannerRunResult:
        """Lập bản nháp `StoryPlan` (`DRAFT`) ở chế độ E04 cứng hóa (T03 + T04 + GA-FIX-02/14)."""
        if self._hardening_config is not None and (
            self._hardening_config.execution_mode == PlannerExecutionMode.LEGACY_E01_B0
        ):
            raise ValueError(
                "Không thể gọi draft_plan_hardened() khi StoryPlanner đang cấu hình mode LEGACY_E01_B0."
            )
        cfg = (
            self._hardening_config
            if self._hardening_config is not None
            else StoryPlannerHardeningConfig()
        )
        tracker = PlannerBudgetTracker(
            config=cfg.budget_config,
            monotonic_clock=self._monotonic_clock,
            min_call_timeout_sec=cfg.min_call_timeout_sec,
        )

        if not isinstance(request_id, str) or not request_id.strip():
            raise ValueError("request_id không được rỗng khi gọi StoryPlanner.draft_plan_hardened().")
        if (
            not isinstance(evaluation_time, datetime)
            or evaluation_time.tzinfo is None
            or evaluation_time.utcoffset() is None
        ):
            raise UnverifiableEvidenceContextError(
                "evaluation_time bắt buộc phải là timezone-aware datetime tường minh.",
                code="UNVERIFIED_EVALUATION_TIME",
            )

        # Kiểm tra khóa worker còn treo từ lượt gọi timeout trước ngay đầu draft_plan_hardened (`GB-REV-02`).
        runner = self._acquire_call_runner()

        effective_at_time = at_time if at_time is not None else evaluation_time
        evidence_by_sku = self._fetch_eligible_evidence(goal, at_time=effective_at_time)
        knowledge_versions_by_sku = {
            sku_id: view.knowledge_version for sku_id, view in evidence_by_sku.items()
        }

        # GA-FIX-03: Bắt buộc đủ nguồn T03 tin cậy cho MỌI pinned_sku_ids (cấm tự tạo TrustedViewMetadata).
        tenant_catalog_arg = tuple(
            sorted(
                (ent for ent in catalog_entities if ent.tenant_id == goal.tenant_id),
                key=lambda e: e.sku_id,
            )
        )
        ev_inputs_by_sku: dict[str, EvidenceConflictInput] = {}
        prepared_by_sku: dict[str, PreparedEvidence] = {}
        cur_ctx_by_sku: dict[str, CurrentEvidenceContext] = {}
        conflict_reports: list[tuple[str, EvidenceConflictReport]] = []

        for sku_id in goal.pinned_sku_ids:
            view = evidence_by_sku[sku_id]
            raw_ci = conflict_inputs_by_sku.get(sku_id) if conflict_inputs_by_sku is not None else None
            if raw_ci is not None:
                if raw_ci.target_tenant_id != goal.tenant_id or raw_ci.target_sku_id != sku_id:
                    raise EvidenceScopeMismatchError(
                        f"EvidenceConflictInput cho '{sku_id}' lệch tenant_id hoặc sku_id mục tiêu.",
                        code="CONFLICT_INPUT_SCOPE_MISMATCH",
                    )
                if (
                    raw_ci.snapshot_versions.knowledge_version != view.knowledge_version
                    or raw_ci.snapshot_versions.ocop_version != view.ocop_version
                    or raw_ci.snapshot_versions.rights_version != view.rights_version
                ):
                    raise StalePreparedEvidenceError(
                        f"EvidenceConflictInput của '{sku_id}' lệch snapshot_versions với kho P05 live.",
                        code="STALE_PINNED_SKU_CONFLICT_INPUT",
                    )
                _verify_conflict_input_matches_evidence_view(
                    raw_ci,
                    view,
                    evaluation_time=evaluation_time,
                )
                ev_input = raw_ci
            else:
                tm = (
                    trusted_view_metadata_by_sku.get(sku_id)
                    if trusted_view_metadata_by_sku is not None
                    else None
                )
                if tm is None:
                    raise UnverifiableEvidenceContextError(
                        f"Thiếu nguồn T03 tin cậy (conflict_inputs_by_sku hoặc trusted_view_metadata_by_sku) "
                        f"cho SKU '{sku_id}'.",
                        code="MISSING_TRUSTED_T03_INPUT",
                    )
                if not tm.claims_certified_approved:
                    raise UnverifiableEvidenceContextError(
                        f"TrustedViewMetadata cho '{sku_id}' chưa chứng thực claims_certified_approved=True.",
                        code="UNVERIFIED_VIEW_PROHIBITED_CLAIMS",
                    )
                ev_input = EvidenceConflictInput.from_sku_evidence_view(view, trusted_metadata=tm)

            prep = self._conflict_detector.prepare_evidence(
                ev_input,
                evaluation_time=evaluation_time,
                catalog_entities=tenant_catalog_arg,
            )
            cur_ctx = CurrentEvidenceContext.from_evidence_input(
                ev_input,
                evaluation_time=evaluation_time,
                catalog_entities=tenant_catalog_arg,
                plan_revision=goal.plan_revision,
            )
            scope = ConflictDetectionScope(
                tenant_id=goal.tenant_id,
                session_id=goal.session_id,
                plan_id=goal.plan_id,
                sku_id=sku_id,
                plan_revision=goal.plan_revision,
            )
            outcome = self._conflict_detector.detect_with_diagnostics(
                prep,
                scope=scope,
                current_context=cur_ctx,
            )
            if outcome.report.overall_status != ConflictStatus.NO_CONFLICT:
                if outcome.report.overall_status == ConflictStatus.UNCERTAIN_AMBIGUOUS:
                    raise UnverifiableEvidenceContextError(
                        f"Bằng chứng của SKU '{sku_id}' ở trạng thái bất định ({outcome.report.overall_status.value}).",
                        code="UNCERTAIN_SKU_EVIDENCE_CONFLICT",
                    )
                raise EvidenceConflictDetectionError(
                    f"Phát hiện mâu thuẫn bằng chứng cho SKU '{sku_id}': {outcome.report.overall_status.value}.",
                    code="CONFIRMED_SKU_EVIDENCE_CONFLICT",
                )

            ev_inputs_by_sku[sku_id] = ev_input
            prepared_by_sku[sku_id] = prep
            cur_ctx_by_sku[sku_id] = cur_ctx
            conflict_reports.append((sku_id, outcome.report))

        # Hợp nhất danh mục thực thể cho toàn bộ pinned SKUs để kiểm soát GA-FIX-14 & T04.
        merged_catalog_map: dict[str, CatalogEntityMetadata] = {
            ent.sku_id: ent for ent in tenant_catalog_arg
        }
        for sku_id, prep in prepared_by_sku.items():
            for ent in prep.catalog_entities:
                if ent.tenant_id == goal.tenant_id and ent.sku_id not in merged_catalog_map:
                    merged_catalog_map[ent.sku_id] = ent
            if sku_id not in merged_catalog_map:
                merged_catalog_map[sku_id] = CatalogEntityMetadata(
                    tenant_id=goal.tenant_id,
                    sku_id=sku_id,
                    sku_name=evidence_by_sku[sku_id].sku_name,
                )
        merged_catalog = tuple(sorted(merged_catalog_map.values(), key=lambda e: e.sku_id))
        matchers = build_entity_matchers(
            tenant_id=goal.tenant_id,
            target_sku_id=goal.pinned_sku_ids[0],
            target_sku_name=evidence_by_sku[goal.pinned_sku_ids[0]].sku_name,
            catalog_entities=merged_catalog,
        )

        template = load_prompt_template("story_planner.txt", prompts_dir=self._prompts_dir)
        rendered_prompt = render_prompt_template(
            template,
            {
                "session_goal": goal.session_goal,
                "pinned_skus": ", ".join(goal.pinned_sku_ids),
                "mandatory_messages": json.dumps(goal.mandatory_messages, ensure_ascii=False),
                "prohibited_topics": json.dumps(goal.prohibited_topics, ensure_ascii=False),
                "target_duration_sec": str(goal.target_duration_sec),
                "untrusted_knowledge_block": _serialize_untrusted_knowledge_block(evidence_by_sku),
            },
        )
        base_user_prompt = (
            f"Hãy lập StoryPlanDraftLLMOutput dạng JSON cho mục tiêu '{goal.session_goal}' "
            f"với các SKU được ghim {goal.pinned_sku_ids}."
        )

        # Đồng bộ overhead preflight (nạp P05, chạy T03, dựng prompt) vào compute & wall-clock.
        tracker.record_local_overhead()

        effective_logical_role = PlannerCallRole.INITIAL
        next_attempt_role = PlannerCallRole.INITIAL
        rewrite_feedback: Optional[str] = None
        last_error: Optional[BaseException] = None
        base_request_id = request_id.strip()

        while True:
            timeout_sec = tracker.prepare_dispatch(next_attempt_role, last_error=last_error)
            attempt_seq = tracker.logical_calls_used + 1
            attempt_req_id = (
                base_request_id if attempt_seq == 1 else f"{base_request_id}#attempt-{attempt_seq}"
            )
            user_prompt = (
                f"{base_user_prompt}\n\n[YÊU CẦU SỬA BẢN NHÁP]: {rewrite_feedback}"
                if rewrite_feedback is not None
                else base_user_prompt
            )
            request = GenerationRequest(
                request_id=attempt_req_id,
                system_prompt=rendered_prompt,
                user_prompt=user_prompt,
                prompt_version=template.version,
                data_classification=data_classification,
                seed=seed,
                metadata={
                    "plan_id": goal.plan_id,
                    "plan_revision": goal.plan_revision,
                    "prompt_name": template.name,
                    "prompt_sha256": template.sha256,
                    "attempt_seq": attempt_seq,
                    "call_role": next_attempt_role.value,
                    "effective_logical_role": effective_logical_role.value,
                },
            )

            call_start_ts = tracker.begin_call()
            try:
                gen_result = runner.run(
                    lambda req=request: self._llm_provider.generate_structured(
                        req,
                        StoryPlanDraftLLMOutput,
                    ),
                    timeout_sec=timeout_sec,
                )
            except PlannerCallerTimeoutError as exc:
                tracker.record_caller_timeout(
                    call_role=next_attempt_role,
                    effective_logical_role=effective_logical_role,
                    request_id=attempt_req_id,
                    call_start_ts=call_start_ts,
                    error=exc,
                )
                raise PlannerCallerTimeoutError(
                    str(exc),
                    code=exc.code,
                    timeout_sec=exc.timeout_sec,
                    snapshot=tracker.snapshot(),
                ) from exc
            except ProviderError as exc:
                disposition = classify_planner_provider_error(exc)
                tracker.record_attempt_failure(
                    call_role=next_attempt_role,
                    effective_logical_role=effective_logical_role,
                    request_id=attempt_req_id,
                    call_start_ts=call_start_ts,
                    disposition=disposition,
                    error=exc,
                    telemetry=exc.telemetry,
                )
                if tracker.is_deadline_exceeded():
                    raise PlannerBudgetExhaustedError(
                        "Quá hạn compute hoặc wall-clock của planner ngay khi xử lý lỗi provider.",
                        code="DEADLINE_EXCEEDED_ON_PROVIDER_ERROR",
                        snapshot=tracker.snapshot(),
                        last_error=exc,
                    ) from exc
                if disposition == PlannerFailureDisposition.NON_RETRYABLE_TERMINAL:
                    raise
                last_error = exc
                if disposition == PlannerFailureDisposition.RETRYABLE_TRANSIENT:
                    # Giữ nguyên effective_logical_role qua các lần TRANSIENT_RETRY (`GA-FIX-02`).
                    next_attempt_role = PlannerCallRole.TRANSIENT_RETRY
                else:
                    effective_logical_role = PlannerCallRole.REWRITE
                    next_attempt_role = PlannerCallRole.REWRITE
                    rewrite_feedback = f"Lỗi định dạng/schema đầu ra JSON: {exc}"
                continue
            except Exception as exc:
                tracker.record_attempt_failure(
                    call_role=next_attempt_role,
                    effective_logical_role=effective_logical_role,
                    request_id=attempt_req_id,
                    call_start_ts=call_start_ts,
                    disposition=PlannerFailureDisposition.NON_RETRYABLE_TERMINAL,
                    error=exc,
                    telemetry=None,
                )
                raise

            tracker.record_attempt_success(
                call_role=next_attempt_role,
                effective_logical_role=effective_logical_role,
                request_id=attempt_req_id,
                call_start_ts=call_start_ts,
                telemetry=gen_result.telemetry,
            )

            # Kiểm định bản nháp tất định sau gọi provider: GA-FIX-14 -> Hydrate DRAFT -> T04 -> T03 topic.
            try:
                self._validate_draft_grounding_hardened(
                    gen_result.parsed_output,
                    tenant_id=goal.tenant_id,
                    pinned_sku_ids=goal.pinned_sku_ids,
                    evidence_by_sku=evidence_by_sku,
                    matchers=matchers,
                    allow_global_topics=cfg.allow_global_topics,
                )
                draft_plan = self._hydrate_draft_plan(
                    goal=goal,
                    draft=gen_result.parsed_output,
                    knowledge_versions_by_sku=knowledge_versions_by_sku,
                )
                policy_tm_by_sku: dict[str, TrustedViewMetadata] = (
                    dict(trusted_view_metadata_by_sku)
                    if trusted_view_metadata_by_sku is not None
                    else {}
                )
                policy_evidence_inputs: list[EvidenceConflictInput | SkuEvidenceView] = []
                for sku_id, ev_input in ev_inputs_by_sku.items():
                    if ev_input.projection_mode == MetadataProjectionMode.LOSSY_VIEW:
                        if sku_id not in policy_tm_by_sku and ev_input.trusted_view_metadata is not None:
                            policy_tm_by_sku[sku_id] = ev_input.trusted_view_metadata
                        policy_evidence_inputs.append(evidence_by_sku[sku_id])
                    else:
                        policy_evidence_inputs.append(ev_input)
                draft_policy_validation = self._prohibited_topic_guard.validate_draft_story_plan(
                    draft_plan=draft_plan,
                    sku_evidence_inputs=policy_evidence_inputs,
                    evaluation_time=evaluation_time,
                    catalog_entities=merged_catalog,
                    trusted_view_metadata_by_sku=policy_tm_by_sku or None,
                )
                if not draft_policy_validation.passed:
                    violation_summary = ", ".join(
                        v.matched_phrase for v in draft_policy_validation.violations
                    ) or ", ".join(draft_policy_validation.uncertain_reasons)
                    raise _RetryableDraftValidationError(
                        f"Bản nháp vi phạm hoặc bất định theo ProhibitedTopicGuard: {violation_summary}."
                    )

                for arc in draft_plan.arcs:
                    for topic in arc.topics:
                        eff_sku = topic.sku_id if topic.sku_id is not None else arc.sku_id
                        if eff_sku is None:
                            continue
                        t_scope = ConflictDetectionScope(
                            tenant_id=goal.tenant_id,
                            session_id=goal.session_id,
                            plan_id=goal.plan_id,
                            sku_id=eff_sku,
                            plan_revision=goal.plan_revision,
                            topic_id=topic.topic_id,
                        )
                        t_outcome = self._conflict_detector.detect_with_diagnostics(
                            prepared_by_sku[eff_sku],
                            scope=t_scope,
                            current_context=cur_ctx_by_sku[eff_sku],
                            topic=topic,
                        )
                        if t_outcome.report.overall_status != ConflictStatus.NO_CONFLICT:
                            raise _RetryableDraftValidationError(
                                f"Topic '{topic.topic_id}' (SKU '{eff_sku}') mâu thuẫn bằng chứng T03: "
                                f"{t_outcome.report.overall_status.value}."
                            )
            except _RetryableDraftValidationError as val_exc:
                if tracker.is_deadline_exceeded():
                    raise PlannerBudgetExhaustedError(
                        "Quá hạn compute hoặc wall-clock trong lúc kiểm định bản nháp.",
                        code="DEADLINE_EXCEEDED_DURING_VALIDATION",
                        snapshot=tracker.snapshot(),
                        last_error=val_exc,
                    ) from val_exc
                last_error = val_exc
                effective_logical_role = PlannerCallRole.REWRITE
                next_attempt_role = PlannerCallRole.REWRITE
                rewrite_feedback = str(val_exc)
                continue

            if tracker.is_deadline_exceeded():
                raise PlannerBudgetExhaustedError(
                    "Quá hạn compute hoặc wall-clock trước khi trả kết quả bản nháp.",
                    code="DEADLINE_EXCEEDED_BEFORE_RETURN",
                    snapshot=tracker.snapshot(),
                )

            budget_snapshot = tracker.snapshot()
            degradation = (
                DegradationType.TRANSIENT_RECOVERED
                if budget_snapshot.transient_retries_used > 0
                else DegradationType.NONE
            )
            return StoryPlannerRunResult(
                plan=draft_plan,
                telemetry=gen_result.telemetry,
                budget_snapshot=budget_snapshot,
                conflict_reports_by_sku=tuple(sorted(conflict_reports, key=lambda pair: pair[0])),
                draft_policy_validation=draft_policy_validation,
                evaluation_time=evaluation_time,
                degradation_type=degradation,
            )

    def draft_plan(
        self,
        goal: MerchantGoalInput,
        *,
        request_id: str,
        at_time: Optional[datetime] = None,
        seed: Optional[int] = None,
        data_classification: str = "SYNTHETIC",
        evaluation_time: Optional[datetime] = None,
        conflict_inputs_by_sku: Optional[Mapping[str, EvidenceConflictInput]] = None,
        trusted_view_metadata_by_sku: Optional[Mapping[str, TrustedViewMetadata]] = None,
        catalog_entities: Sequence[CatalogEntityMetadata] = (),
    ) -> tuple[StoryPlan, ProviderTelemetry]:
        """Lập bản nháp `StoryPlan` (`DRAFT`) từ mục tiêu merchant và tri thức P05 hiện hành.

        Khi `hardening_config` đặt `E04_HARDENED`, phương thức ủy quyền sang `draft_plan_hardened()`
        và trả về `(result.plan, result.telemetry)`. Khi `hardening_config is None` hoặc
        `LEGACY_E01_B0`, bảo toàn 100% hành vi E01 B0 gốc.
        """
        if (
            self._hardening_config is None
            or self._hardening_config.execution_mode == PlannerExecutionMode.LEGACY_E01_B0
        ):
            return self._draft_plan_legacy_b0(
                goal,
                request_id=request_id,
                at_time=at_time,
                seed=seed,
                data_classification=data_classification,
            )

        if evaluation_time is None:
            raise UnverifiableEvidenceContextError(
                "Chế độ E04_HARDENED bắt buộc truyền evaluation_time timezone-aware tường minh.",
                code="UNVERIFIED_EVALUATION_TIME",
            )
        run_result = self.draft_plan_hardened(
            goal,
            request_id=request_id,
            evaluation_time=evaluation_time,
            conflict_inputs_by_sku=conflict_inputs_by_sku,
            trusted_view_metadata_by_sku=trusted_view_metadata_by_sku,
            catalog_entities=catalog_entities,
            at_time=at_time,
            seed=seed,
            data_classification=data_classification,
        )
        return run_result.plan, run_result.telemetry


class SimulatedMerchantApprovalBoundary:
    """Ranh giới mô phỏng hành động merchant/Owner phê duyệt `StoryPlan` (Gate G6).

    Lý do tách riêng khỏi `StoryPlanner`:
        Trong kiến trúc HOSTRA, LLM/P06 chỉ tạo bản nháp (`DRAFT`), còn quyền chuyển sang
        `APPROVED` thuộc về merchant/Owner thông qua giao diện kiểm duyệt (P10/P08). Lớp này
        mô phỏng rõ ràng cổng chuyển trạng thái đó cho kiểm thử và thí nghiệm PoC.
    """

    _APPROVABLE_STATUSES: frozenset[StoryPlanApprovalStatus] = frozenset(
        {
            StoryPlanApprovalStatus.DRAFT,
            StoryPlanApprovalStatus.REVIEW_REQUIRED,
        }
    )

    @staticmethod
    def approve_plan(
        draft_plan: StoryPlan,
        approved_by: str,
        approved_at: datetime,
        *,
        approved_replan_policy: Optional[ReplanFlexibilityPolicy] = None,
        draft_policy_validation: Optional[DraftPolicyValidationResult] = None,
        require_draft_policy_validation: bool = False,
    ) -> StoryPlan:
        """Phê duyệt một `StoryPlan` từ trạng thái `DRAFT` hoặc `REVIEW_REQUIRED` sang `APPROVED`.

        Bất biến an toàn (`GA-FIX-04`, `GB-REV-03`):
            - Khi kích hoạt `approved_replan_policy` (luồng E04 hardened) hoặc đặt
              `require_draft_policy_validation=True`, bắt buộc phải có `draft_policy_validation`
              còn nguyên chữ ký HMAC nội tại (`verify_draft_policy_validation_seal`), `passed=True`
              và khớp digest với `draft_plan`.
            - Khi `approved_replan_policy is None`, luôn ép `replan_policy` về mặc định
              deny-by-default `ReplanFlexibilityPolicy()`, tuyệt đối không kế thừa policy chưa
              được phê duyệt từ bản nháp `DRAFT`.
        """
        if draft_plan.approval_status not in SimulatedMerchantApprovalBoundary._APPROVABLE_STATUSES:
            raise ValueError(
                f"Chỉ có thể phê duyệt StoryPlan từ trạng thái DRAFT hoặc REVIEW_REQUIRED; "
                f"trạng thái hiện tại là '{draft_plan.approval_status.value}'."
            )
        if draft_plan.approved_by is not None or draft_plan.approved_at is not None:
            raise ValueError(
                "Bản nháp StoryPlan không được mang sẵn metadata approved_by hoặc approved_at trước khi duyệt."
            )
        must_validate_draft = require_draft_policy_validation or (approved_replan_policy is not None)
        if must_validate_draft and draft_policy_validation is None:
            raise UnverifiableEvidenceContextError(
                "Không thể phê duyệt kế hoạch E04 hardened khi thiếu draft_policy_validation hợp lệ từ ProhibitedTopicGuard.",
                code="MISSING_DRAFT_POLICY_VALIDATION",
            )
        if draft_policy_validation is not None:
            if not isinstance(draft_policy_validation, DraftPolicyValidationResult):
                raise ValueError(
                    "draft_policy_validation bắt buộc phải là thực thể DraftPolicyValidationResult hợp lệ."
                )
            if not verify_draft_policy_validation_seal(draft_policy_validation):
                raise UnverifiableEvidenceContextError(
                    "draft_policy_validation thiếu hoặc sai chữ ký niêm phong HMAC của ProhibitedTopicGuard.",
                    code="FORGED_OR_UNSEALED_DRAFT_POLICY_VALIDATION",
                )
            if (
                not draft_policy_validation.passed
                or draft_policy_validation.status != ProhibitedCheckStatus.PASS
            ):
                raise ValueError(
                    f"Không thể phê duyệt kế hoạch khi draft_policy_validation chưa PASS "
                    f"(status={draft_policy_validation.status.value})."
                )
            if not draft_policy_validation.matches_draft_plan(draft_plan):
                raise ValueError(
                    "draft_policy_validation không khớp với draft_plan hiện tại (bản nháp đã bị chỉnh sửa hoặc lệch phạm vi)."
                )

        if approved_replan_policy is not None:
            if not isinstance(approved_replan_policy, ReplanFlexibilityPolicy):
                raise ValueError(
                    "approved_replan_policy bắt buộc phải là thực thể ReplanFlexibilityPolicy hợp lệ."
                )
            validated_policy = ReplanFlexibilityPolicy.model_validate(
                copy.deepcopy(approved_replan_policy.model_dump())
            )
        else:
            # Deny-by-default: không bao giờ kế thừa replan_policy chưa được phê duyệt trên bản nháp DRAFT.
            validated_policy = ReplanFlexibilityPolicy()

        payload = copy.deepcopy(draft_plan.model_dump())
        payload["approval_status"] = StoryPlanApprovalStatus.APPROVED
        payload["approved_by"] = approved_by
        payload["approved_at"] = approved_at
        payload["replan_policy"] = copy.deepcopy(validated_policy.model_dump())
        return StoryPlan.model_validate(payload)

    @classmethod
    def approve_hardened_plan(
        cls,
        draft_plan: StoryPlan,
        approved_by: str,
        approved_at: datetime,
        *,
        draft_policy_validation: DraftPolicyValidationResult,
        approved_replan_policy: Optional[ReplanFlexibilityPolicy] = None,
    ) -> StoryPlan:
        """Điểm vào phê duyệt cứng hóa E04 luôn yêu cầu `draft_policy_validation` đã niêm phong HMAC."""
        return cls.approve_plan(
            draft_plan,
            approved_by=approved_by,
            approved_at=approved_at,
            approved_replan_policy=approved_replan_policy,
            draft_policy_validation=draft_policy_validation,
            require_draft_policy_validation=True,
        )
