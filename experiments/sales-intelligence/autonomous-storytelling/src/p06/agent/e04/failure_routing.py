"""Bộ phân loại lỗi 7 mức ưu tiên và giữ sự thật quản trị cho đồ thị `P06-E04` (`E04-T06`).

1. File này giải quyết vấn đề gì?
   Chuẩn hóa toàn bộ nhánh xử lý lỗi của đồ thị E04 theo đúng 7 mức ưu tiên đặc tả v1.2,
   đồng thời tách rạch ròi:
   - Mức 1: Vô hiệu hóa bảo mật/cô lập/plan/quyền (`SECURITY_PLAN_RIGHTS_INVALID`).
   - Mức 2: Lỗi auth/config/HTTP 401/403/404/429/cạn quota phiên (`AUTH_CONFIG_RATE_OR_SESSION_QUOTA`).
   - Mức 3: Cạn ngân sách lượt `M` hoặc deadline (`TURN_BUDGET_OR_DEADLINE_EXHAUSTED`, có xét `Valid-Last-Call`).
   - Mức 4: Xung đột tri thức T03 hoặc chính sách cấm T04 Case A/B/C (`TOPIC_CONFLICT_OR_PROHIBITED_POLICY`).
   - Mức 5: Lỗi hạ tầng nhất thời được phép retry có giới hạn (`TRANSIENT_PROVIDER_FAILURE`).
   - Mức 6: Lặp nội dung `RepetitionAction.SWITCH_TOPIC` (`REPETITION_SWITCH_TOPIC`).
   - Mức 7: Lỗi nội dung có thể viết lại trong ngân sách `K` (`RETRYABLE_CONTENT_OR_VERIFICATION`).
2. Trách nhiệm chính của module là gì?
   Cung cấp `E04FailurePriority`, `E04ClassifiedFailure`, và `E04FailureClassifier` thuần
   tất định để B3 (graph/routing) và B4 (verification_pipeline) giao tiếp qua một chuẩn duy nhất.
3. Module này liên kết với các thành phần nào?
   Nhập các ngoại lệ typed từ `p06.providers.base`, `p06.agent.e04.provider_executor`,
   `p06.adapters.trusted_evidence_bridge`, T03/T04 guardrails, và enums `TopicBlockReason`/`ConflictStatus`.
4. Input và output chính là gì?
   Input là ngoại lệ typed hoặc kết quả T03/T04/hygiene/attribution/P05/RepetitionDetector;
   Output là `E04ClassifiedFailure` bất biến kèm sự thật quản trị cần bảo toàn (`preserves_confirmed_governance_fact`).
5. Có những constraints hoặc invariants quan trọng nào?
   - Phân loại theo kiểu ngoại lệ và mã lỗi chuẩn hóa, không suy đoán mọi thứ chỉ bằng chuỗi thông điệp.
   - Lỗi hạ tầng đơn lẻ (503/timeout/cạn ngân sách cục bộ lượt) tuyệt đối không biến thành `OWNER_ACTION_REQUIRED`.
   - Ưu tiên điều hướng (ví dụ hết `M`) tuyệt đối không xóa sổ sự thật quản trị đã xác nhận trên candidate cuối.
"""

from __future__ import annotations

from collections.abc import Sequence
from enum import IntEnum
from typing import Final, Optional

from pydantic import BaseModel, ConfigDict, StrictBool

from p06.adapters.trusted_evidence_bridge import IncoherentEvidenceSnapshotError
from p06.agent.e04.provider_executor import E04CallerTimeoutError, E04ExecutionRejectedError
from p06.guardrails.evidence_conflict_detector import (
    EvidenceConflictDetectionError,
    EvidenceConflictReport,
    EvidenceScopeMismatchError,
    StalePreparedEvidenceError,
    UnverifiableEvidenceContextError,
)
from p06.guardrails.prohibited_topic_guard import (
    PolicyFailureClassification,
    ProhibitedCheckStatus,
    ProhibitedTopicCheckResult,
)
from p06.providers.base import (
    MalformedJsonOutputError,
    ProviderAttemptFencedError,
    ProviderAuthError,
    ProviderConfigError,
    ProviderError,
    ProviderRateLimitError,
    ProviderTimeoutError,
    ProviderTransportError,
    SchemaValidationOutputError,
)
from p06.schemas.primitives import NonBlankStr, OptionalNonBlankStr
from p06.schemas.resilience import (
    ConflictSeverity,
    ConflictStatus,
    QualifierCheckResult,
    QualifierCheckStatus,
    TopicBlockReason,
)

# Các mã từ chối P05 mang tính bất khả hồi ở mức kế hoạch/SKU/quyền/bảo mật.
_P05_LEVEL1_SECURITY_PLAN_RIGHTS_REASONS: Final[frozenset[str]] = frozenset(
    {
        "TENANT_ISOLATION_VIOLATION",
        "TENANT_MISMATCH",
        "PLAN_NOT_APPROVED",
        "UNAPPROVED_PLAN",
        "PLAN_OR_SCOPE_MISMATCH",
        "RIGHTS_REVOKED",
        "RIGHTS_EXPIRED",
        "RIGHTS_INACTIVE",
        "INELIGIBLE_RIGHTS",
        "PRESENTER_RIGHTS_REVOKED",
        "CONSENT_REVOKED",
        "FOOD_SAFETY_UNVERIFIED",
        "OCOP_UNVERIFIED",
        "SKU_INELIGIBLE",
        "PROHIBITED_CLAIM",
        "CROSS_TENANT_FORBIDDEN",
    }
)

# Các mã liên quan tới lỗi nhất thời / deadline từ E04ExecutionRejectedError.
_BUDGET_OR_DEADLINE_REJECTION_CODES: Final[frozenset[str]] = frozenset(
    {
        "TURN_LOGICAL_CALL_BUDGET_EXHAUSTED",
        "ROLE_BUDGET_EXHAUSTED",
        "COMPUTE_DEADLINE_EXHAUSTED",
        "WALL_CLOCK_DEADLINE_EXHAUSTED",
        "DUAL_DEADLINE_INSUFFICIENT_TIME",
        "BACKOFF_DEADLINE_EXHAUSTED",
        "POST_BACKOFF_DEADLINE_EXHAUSTED",
        "REPLAN_DEADLINE_INSUFFICIENT_TIME",
        "REPLAN_BUDGET_EXHAUSTED",
        "REPLAN_POLICY_DENIED",
        "REPLAN_DRAFT_WITHOUT_APPLIED_REPLAN",
    }
)

_SESSION_QUOTA_OR_UNAVAILABLE_CODES: Final[frozenset[str]] = frozenset(
    {
        "SESSION_RATE_LIMITED_429",
        "SESSION_LOGICAL_BUDGET_EXHAUSTED",
        "SESSION_HTTP_QUOTA_EXHAUSTED",
        "WORKER_POOL_BUDGET_EXHAUSTED",
        "EXECUTOR_CLOSED",
        "MISSING_SESSION_HTTP_COORDINATOR",
        "UNSUPPORTED_E04_HTTP_PROVIDER",
    }
)


class E04FailurePriority(IntEnum):
    """7 mức ưu tiên phân loại lỗi bất biến theo đặc tả `P06-E04 v1.2`."""

    P1_SECURITY_PLAN_RIGHTS = 1
    P2_AUTH_CONFIG_RATE_OR_SESSION_QUOTA = 2
    P3_BUDGET_OR_DEADLINE_EXHAUSTED = 3
    P4_CONFLICT_OR_PROHIBITED_POLICY = 4
    P5_TRANSIENT_PROVIDER = 5
    P6_REPETITION_SWITCH_TOPIC = 6
    P7_RETRYABLE_CONTENT_OR_VERIFICATION = 7


class E04ClassifiedFailure(BaseModel):
    """Kết quả phân loại chuẩn xác một sự cố hoặc vi phạm trong đồ thị E04."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    priority: E04FailurePriority
    code: NonBlankStr
    reason_codes: tuple[NonBlankStr, ...] = ()
    source_stage: NonBlankStr
    details: NonBlankStr
    is_infra_fault: StrictBool = False
    is_retryable_transient: StrictBool = False
    is_retryable_rewrite: StrictBool = False
    triggers_tactical_replan: StrictBool = False
    triggers_advisory_proposal: StrictBool = False
    affects_entire_sku: StrictBool = False
    creates_topic_block_reason: Optional[TopicBlockReason] = None
    topic_block_details: OptionalNonBlankStr = None
    preserves_confirmed_governance_fact: StrictBool = False
    confirmed_governance_reasons: tuple[NonBlankStr, ...] = ()


class E04FailureClassifier:
    """Bộ phân loại lỗi tập trung, tất định theo chuẩn 7 mức ưu tiên cho B3 & B4."""

    @staticmethod
    def classify_exception(
        exc: BaseException,
        *,
        source_stage: str = "provider_execution",
        remaining_transient_retries: int = 0,
    ) -> E04ClassifiedFailure:
        """Phân loại một ngoại lệ typed phát sinh ở context/provider/adapter."""
        msg = str(exc).strip() or type(exc).__name__

        # Level 1: Security, Tenant Isolation, Plan, Coherent Evidence Seal / Rights invalidation.
        if isinstance(
            exc,
            (
                PermissionError,
                IncoherentEvidenceSnapshotError,
                EvidenceScopeMismatchError,
            ),
        ):
            code = getattr(exc, "code", None) or type(exc).__name__.upper()
            return E04ClassifiedFailure(
                priority=E04FailurePriority.P1_SECURITY_PLAN_RIGHTS,
                code=code,
                reason_codes=(code,),
                source_stage=source_stage,
                details=msg,
                is_infra_fault=False,
                triggers_advisory_proposal=False,
                affects_entire_sku=isinstance(exc, IncoherentEvidenceSnapshotError),
            )

        if isinstance(exc, (StalePreparedEvidenceError, UnverifiableEvidenceContextError)):
            code = getattr(exc, "code", None) or "UNVERIFIABLE_EVIDENCE_CONTEXT"
            return E04ClassifiedFailure(
                priority=E04FailurePriority.P4_CONFLICT_OR_PROHIBITED_POLICY,
                code=code,
                reason_codes=(code,),
                source_stage=source_stage,
                details=msg,
                is_infra_fault=False,
                triggers_tactical_replan=False,
                creates_topic_block_reason=TopicBlockReason.TEMPORARILY_UNAVAILABLE,
                topic_block_details=msg,
            )

        if isinstance(exc, EvidenceConflictDetectionError):
            code = getattr(exc, "code", None) or "EVIDENCE_CONFLICT_DETECTION_ERROR"
            return E04ClassifiedFailure(
                priority=E04FailurePriority.P1_SECURITY_PLAN_RIGHTS,
                code=code,
                reason_codes=(code,),
                source_stage=source_stage,
                details=msg,
                is_infra_fault=False,
            )

        # Level 2: Auth / Config / Rate-Limit 429 / Session Quota / Executor Misconfig.
        if isinstance(exc, (ProviderAuthError, ProviderConfigError, ProviderRateLimitError)):
            code = (
                "HTTP_429_RATE_LIMITED"
                if isinstance(exc, ProviderRateLimitError)
                else (
                    "PROVIDER_AUTH_ERROR"
                    if isinstance(exc, ProviderAuthError)
                    else "PROVIDER_CONFIG_ERROR"
                )
            )
            return E04ClassifiedFailure(
                priority=E04FailurePriority.P2_AUTH_CONFIG_RATE_OR_SESSION_QUOTA,
                code=code,
                reason_codes=(code,),
                source_stage=source_stage,
                details=msg,
                is_infra_fault=True,
                is_retryable_transient=False,
            )

        if isinstance(exc, E04ExecutionRejectedError):
            rej_code = exc.reason_code
            if rej_code in _SESSION_QUOTA_OR_UNAVAILABLE_CODES:
                return E04ClassifiedFailure(
                    priority=E04FailurePriority.P2_AUTH_CONFIG_RATE_OR_SESSION_QUOTA,
                    code=rej_code,
                    reason_codes=(rej_code,),
                    source_stage=source_stage,
                    details=msg,
                    is_infra_fault=(
                        rej_code
                        in {
                            "SESSION_RATE_LIMITED_429",
                            "WORKER_POOL_BUDGET_EXHAUSTED",
                            "EXECUTOR_CLOSED",
                            "UNSUPPORTED_E04_HTTP_PROVIDER",
                        }
                    ),
                )
            return E04ClassifiedFailure(
                priority=E04FailurePriority.P3_BUDGET_OR_DEADLINE_EXHAUSTED,
                code=rej_code,
                reason_codes=(rej_code,),
                source_stage=source_stage,
                details=msg,
                is_infra_fault=False,
            )

        # Level 7: Retryable malformed JSON / Pydantic schema validation errors from LLM.
        if isinstance(exc, (MalformedJsonOutputError, SchemaValidationOutputError)):
            code = (
                "MALFORMED_JSON_OUTPUT"
                if isinstance(exc, MalformedJsonOutputError)
                else "SCHEMA_VALIDATION_OUTPUT_ERROR"
            )
            return E04ClassifiedFailure(
                priority=E04FailurePriority.P7_RETRYABLE_CONTENT_OR_VERIFICATION,
                code=code,
                reason_codes=(code,),
                source_stage=source_stage,
                details=msg,
                is_infra_fault=False,
                is_retryable_rewrite=True,
            )

        # Level 5: Transient provider failures (503 / timeout / caller timeout / pre-entry fence).
        if isinstance(
            exc,
            (
                E04CallerTimeoutError,
                ProviderTimeoutError,
                ProviderTransportError,
                ProviderAttemptFencedError,
            ),
        ):
            code = (
                "CALLER_TIMEOUT_FENCED"
                if isinstance(exc, E04CallerTimeoutError)
                else (
                    "PROVIDER_TIMEOUT"
                    if isinstance(exc, ProviderTimeoutError)
                    else (
                        "PROVIDER_ATTEMPT_FENCED"
                        if isinstance(exc, ProviderAttemptFencedError)
                        else "PROVIDER_TRANSPORT_ERROR"
                    )
                )
            )
            # Kiểm tra HTTP 401/403/404/429 qua telemetry hoặc thuộc tính status_code nếu có (không phụ thuộc đoán text).
            http_status = getattr(exc, "status_code", None)
            if http_status in {401, 403, 404, 429}:
                return E04ClassifiedFailure(
                    priority=E04FailurePriority.P2_AUTH_CONFIG_RATE_OR_SESSION_QUOTA,
                    code=f"HTTP_{http_status}_NON_RETRYABLE",
                    reason_codes=(f"HTTP_{http_status}_NON_RETRYABLE",),
                    source_stage=source_stage,
                    details=msg,
                    is_infra_fault=True,
                )
            return E04ClassifiedFailure(
                priority=E04FailurePriority.P5_TRANSIENT_PROVIDER,
                code=code,
                reason_codes=(code,),
                source_stage=source_stage,
                details=msg,
                is_infra_fault=True,
                is_retryable_transient=(remaining_transient_retries > 0),
                creates_topic_block_reason=TopicBlockReason.TEMPORARILY_UNAVAILABLE,
                topic_block_details=msg,
            )

        if isinstance(exc, ProviderError):
            return E04ClassifiedFailure(
                priority=E04FailurePriority.P2_AUTH_CONFIG_RATE_OR_SESSION_QUOTA,
                code=f"PROVIDER_ERROR_{type(exc).__name__.upper()}",
                reason_codes=(type(exc).__name__.upper(),),
                source_stage=source_stage,
                details=msg,
                is_infra_fault=True,
            )

        # Fallback an toàn cho ValueError/RuntimeError cấp cấu trúc/ngữ cảnh.
        return E04ClassifiedFailure(
            priority=E04FailurePriority.P1_SECURITY_PLAN_RIGHTS,
            code=f"UNEXPECTED_{type(exc).__name__.upper()}",
            reason_codes=(type(exc).__name__.upper(),),
            source_stage=source_stage,
            details=msg,
            is_infra_fault=False,
        )

    @staticmethod
    def classify_t03_conflict_report(
        report: EvidenceConflictReport,
        *,
        source_stage: str = "verify_conflict",
    ) -> Optional[E04ClassifiedFailure]:
        """Phân loại `EvidenceConflictReport` theo Level 4 hoặc UNC_FAIL_CLOSED."""
        if report.overall_status == ConflictStatus.NO_CONFLICT:
            return None

        reason_codes = tuple(
            dict.fromkeys(f.finding_id for f in report.findings)
        ) or (report.overall_status.value,)

        if report.overall_status == ConflictStatus.CONFIRMED_CONFLICT:
            sku_wide = any(f.severity == ConflictSeverity.SKU_LEVEL for f in report.findings)
            return E04ClassifiedFailure(
                priority=E04FailurePriority.P4_CONFLICT_OR_PROHIBITED_POLICY,
                code="CONFIRMED_EVIDENCE_CONFLICT",
                reason_codes=reason_codes,
                source_stage=source_stage,
                details=f"T03 phát hiện mâu thuẫn bằng chứng xác nhận ({len(report.findings)} findings).",
                is_infra_fault=False,
                triggers_tactical_replan=not sku_wide,
                triggers_advisory_proposal=sku_wide,
                affects_entire_sku=sku_wide,
                creates_topic_block_reason=TopicBlockReason.CONTRADICTORY_EVIDENCE,
                topic_block_details=", ".join(reason_codes),
                preserves_confirmed_governance_fact=True,
                confirmed_governance_reasons=reason_codes,
            )

        # UNCERTAIN_AMBIGUOUS -> fail-closed nhưng tuyệt đối không tạo governance block giả (T04/T03 uncertainty rule).
        return E04ClassifiedFailure(
            priority=E04FailurePriority.P4_CONFLICT_OR_PROHIBITED_POLICY,
            code="UNCERTAIN_EVIDENCE_CONFLICT",
            reason_codes=reason_codes,
            source_stage=source_stage,
            details="T03 kết luận UNCERTAIN_AMBIGUOUS (fail-closed, không tự bịa CONTRADICTORY_EVIDENCE).",
            is_infra_fault=False,
            triggers_tactical_replan=False,
            creates_topic_block_reason=TopicBlockReason.TEMPORARILY_UNAVAILABLE,
            topic_block_details="Mơ hồ bằng chứng T03 (UNCERTAIN_AMBIGUOUS).",
        )

    @staticmethod
    def classify_prohibited_result(
        res: ProhibitedTopicCheckResult,
        *,
        source_stage: str = "check_guardrails",
    ) -> Optional[E04ClassifiedFailure]:
        """Phân loại kết quả `ProhibitedTopicGuard` theo T04 Case A / Case B / Case C."""
        if res.status == ProhibitedCheckStatus.PASS and res.passed:
            return None

        if res.status == ProhibitedCheckStatus.UNCERTAIN or (
            res.failure_classification == PolicyFailureClassification.CONTEXT_OR_COVERAGE_UNCERTAIN
        ):
            # Case C: Mơ hồ ngữ cảnh hoặc coverage -> fail-closed nhưng không ghi POLICY_PROHIBITED.
            reasons = tuple(res.uncertain_reasons) or ("POLICY_CONTEXT_OR_COVERAGE_UNCERTAIN",)
            return E04ClassifiedFailure(
                priority=E04FailurePriority.P4_CONFLICT_OR_PROHIBITED_POLICY,
                code="POLICY_CASE_C_UNCERTAIN",
                reason_codes=reasons,
                source_stage=source_stage,
                details="; ".join(reasons),
                is_infra_fault=False,
                triggers_tactical_replan=False,
                creates_topic_block_reason=TopicBlockReason.TEMPORARILY_UNAVAILABLE,
                topic_block_details="; ".join(reasons),
            )

        violation_codes = tuple(
            dict.fromkeys(f"PROHIBITED_{v.kind.value}" for v in res.violations)
        ) or ("PROHIBITED_POLICY_BLOCKED",)

        if res.failure_classification == PolicyFailureClassification.TOPIC_POLICY_PROHIBITED:
            # Case A: Chủ đề tự thân vi phạm chính sách cấm -> Level 4 + ghi POLICY_PROHIBITED + tactical replan.
            return E04ClassifiedFailure(
                priority=E04FailurePriority.P4_CONFLICT_OR_PROHIBITED_POLICY,
                code="TOPIC_POLICY_PROHIBITED_CASE_A",
                reason_codes=violation_codes,
                source_stage=source_stage,
                details=f"T04 Case A: chủ đề bị chặn bởi chính sách cấm ({violation_codes}).",
                is_infra_fault=False,
                triggers_tactical_replan=True,
                creates_topic_block_reason=TopicBlockReason.POLICY_PROHIBITED,
                topic_block_details=", ".join(violation_codes),
                preserves_confirmed_governance_fact=True,
                confirmed_governance_reasons=violation_codes,
            )

        # Case B: Chỉ câu chữ nháp của candidate vi phạm, bản thân chủ đề không cấm -> Level 7 bounded_rewrite.
        return E04ClassifiedFailure(
            priority=E04FailurePriority.P7_RETRYABLE_CONTENT_OR_VERIFICATION,
            code="CANDIDATE_PROHIBITED_WORDING_CASE_B",
            reason_codes=violation_codes,
            source_stage=source_stage,
            details=f"T04 Case B: chỉ câu chữ ứng viên vi phạm ({violation_codes}), giữ topic để viết lại.",
            is_infra_fault=False,
            is_retryable_rewrite=True,
            preserves_confirmed_governance_fact=True,
            confirmed_governance_reasons=violation_codes,
        )

    @staticmethod
    def classify_qualifier_result(
        res: QualifierCheckResult,
        *,
        source_stage: str = "check_guardrails",
    ) -> Optional[E04ClassifiedFailure]:
        """Phân loại kết quả `QualifierPreservationGuard`."""
        if res.status == QualifierCheckStatus.PASS and res.passed:
            return None
        if res.status == QualifierCheckStatus.UNCERTAIN:
            notes = res.uncertain_notes or ("QUALIFIER_UNCERTAIN",)
            return E04ClassifiedFailure(
                priority=E04FailurePriority.P4_CONFLICT_OR_PROHIBITED_POLICY,
                code="QUALIFIER_UNCERTAIN",
                reason_codes=notes,
                source_stage=source_stage,
                details="; ".join(notes),
                is_infra_fault=False,
                creates_topic_block_reason=TopicBlockReason.TEMPORARILY_UNAVAILABLE,
                topic_block_details="; ".join(notes),
            )
        reasons = res.missing_or_violated or ("QUALIFIER_PRESERVATION_FAILED",)
        return E04ClassifiedFailure(
            priority=E04FailurePriority.P7_RETRYABLE_CONTENT_OR_VERIFICATION,
            code="QUALIFIER_VIOLATION",
            reason_codes=reasons,
            source_stage=source_stage,
            details="; ".join(reasons),
            is_infra_fault=False,
            is_retryable_rewrite=True,
        )

    @staticmethod
    def classify_p05_rejection(
        reasons: Sequence[str],
        *,
        source_stage: str = "verify_p05",
    ) -> E04ClassifiedFailure:
        """Phân loại các mã từ chối từ `P05KnowledgeAdapter.verify_candidate()`."""
        cleaned = tuple(dict.fromkeys(r.strip() for r in reasons if r.strip())) or (
            "P05_VERIFICATION_REJECTED",
        )
        upper_set = {r.upper() for r in cleaned}
        if upper_set & _P05_LEVEL1_SECURITY_PLAN_RIGHTS_REASONS or any(
            code.startswith(("TENANT_", "RIGHTS_", "OCOP_", "FOOD_SAFETY_", "CROSS_TENANT_"))
            for code in upper_set
        ):
            return E04ClassifiedFailure(
                priority=E04FailurePriority.P1_SECURITY_PLAN_RIGHTS,
                code="P05_SECURITY_OR_ELIGIBILITY_REJECTED",
                reason_codes=cleaned,
                source_stage=source_stage,
                details=f"P05 từ chối bất khả hồi ở mức kế hoạch/quyền/điều kiện: {list(cleaned)}.",
                is_infra_fault=False,
                triggers_advisory_proposal=True,
                affects_entire_sku=any(
                    k in upper_set
                    for k in (
                        "RIGHTS_REVOKED",
                        "RIGHTS_EXPIRED",
                        "RIGHTS_INACTIVE",
                        "INELIGIBLE_RIGHTS",
                        "PRESENTER_RIGHTS_REVOKED",
                        "CONSENT_REVOKED",
                        "FOOD_SAFETY_UNVERIFIED",
                        "OCOP_UNVERIFIED",
                        "SKU_INELIGIBLE",
                    )
                ),
                preserves_confirmed_governance_fact="PROHIBITED_CLAIM" in upper_set,
                confirmed_governance_reasons=tuple(
                    c for c in cleaned if "PROHIBITED" in c.upper()
                ),
            )

        if any(c.startswith("STALE_") for c in upper_set):
            return E04ClassifiedFailure(
                priority=E04FailurePriority.P4_CONFLICT_OR_PROHIBITED_POLICY,
                code="P05_STALE_SNAPSHOT_VERSION",
                reason_codes=cleaned,
                source_stage=source_stage,
                details=f"Phiên bản snapshot vừa cũ trong lúc kiểm chứng P05: {list(cleaned)}.",
                is_infra_fault=False,
                is_retryable_rewrite=False,
                affects_entire_sku=True,
            )

        return E04ClassifiedFailure(
            priority=E04FailurePriority.P7_RETRYABLE_CONTENT_OR_VERIFICATION,
            code="P05_RETRYABLE_CONTENT_REJECTED",
            reason_codes=cleaned,
            source_stage=source_stage,
            details=f"P05 từ chối nội dung ứng viên: {list(cleaned)}.",
            is_infra_fault=False,
            is_retryable_rewrite=True,
        )

    @staticmethod
    def select_highest_priority_preserving_facts(
        failures: Sequence[E04ClassifiedFailure],
    ) -> E04ClassifiedFailure:
        """Chọn sự cố ưu tiên cao nhất (kèm phá hòa đồng mức theo mức độ quản trị) và bảo toàn sự thật."""
        if not failures:
            raise ValueError("failures không được rỗng.")
        _block_rank = {
            TopicBlockReason.OWNER_ACTION_REQUIRED: 0,
            TopicBlockReason.POLICY_PROHIBITED: 1,
            TopicBlockReason.CONTRADICTORY_EVIDENCE: 2,
            TopicBlockReason.NOVELTY_EXHAUSTED_OR_REPETITION: 3,
            TopicBlockReason.TEMPORARILY_UNAVAILABLE: 4,
            None: 5,
        }
        ordered = sorted(
            failures,
            key=lambda f: (
                int(f.priority),
                _block_rank.get(f.creates_topic_block_reason, 5),
                0 if f.triggers_tactical_replan else 1,
                0 if f.triggers_advisory_proposal else 1,
            ),
        )
        winner = ordered[0]
        same_prio_replan = any(
            f.priority == winner.priority and f.triggers_tactical_replan for f in failures
        )
        any_advisory = any(f.triggers_advisory_proposal for f in failures)
        all_gov_reasons = tuple(
            dict.fromkeys(
                r
                for f in failures
                if f.preserves_confirmed_governance_fact
                for r in (f.confirmed_governance_reasons or f.reason_codes)
            )
        )
        updates: dict[str, object] = {}
        if same_prio_replan and not winner.triggers_tactical_replan:
            updates["triggers_tactical_replan"] = True
        if any_advisory and not winner.triggers_advisory_proposal:
            updates["triggers_advisory_proposal"] = True
        if all_gov_reasons and (
            not winner.preserves_confirmed_governance_fact
            or tuple(winner.confirmed_governance_reasons) != all_gov_reasons
        ):
            updates["preserves_confirmed_governance_fact"] = True
            updates["confirmed_governance_reasons"] = all_gov_reasons
        if updates:
            return winner.model_copy(update=updates)
        return winner


def is_sku_ineligibility_failure(
    failure: Optional[E04ClassifiedFailure],
) -> bool:
    """Kiểm tra `failure` có phản ánh mất điều kiện SKU/quyền (P1) làm `sku_is_eligible=False` hay không."""
    if failure is None or failure.priority != E04FailurePriority.P1_SECURITY_PLAN_RIGHTS:
        return False
    if failure.affects_entire_sku:
        return True
    upper_reasons = {code.strip().upper() for code in failure.reason_codes if code and code.strip()}
    return bool(
        upper_reasons
        & {
            "RIGHTS_REVOKED",
            "RIGHTS_EXPIRED",
            "RIGHTS_INACTIVE",
            "INELIGIBLE_RIGHTS",
            "PRESENTER_RIGHTS_REVOKED",
            "CONSENT_REVOKED",
            "FOOD_SAFETY_UNVERIFIED",
            "OCOP_UNVERIFIED",
            "SKU_INELIGIBLE",
        }
        or any(
            code.startswith(("RIGHTS_", "OCOP_", "FOOD_SAFETY_"))
            for code in upper_reasons
        )
    )


__all__ = [
    "E04ClassifiedFailure",
    "E04FailureClassifier",
    "E04FailurePriority",
]
