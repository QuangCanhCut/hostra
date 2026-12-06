"""Phụ thuộc runtime, DTO kiểm chứng chia sẻ B3<->B4 và ngữ cảnh từng lượt cho đồ thị `P06-E04`.

1. File này giải quyết vấn đề gì?
   Cung cấp giao diện phụ thuộc (`E04GraphRuntimeDeps`), ngữ cảnh tạm thời từng lượt
   (`E04TurnExecutionContext`) và các DTO giao tiếp chuẩn giữa luồng đồ thị `B3` với
   pipeline an toàn `B4`, giữ toàn bộ object thực thi (lock, executor, budget manager,
   bridge, P05 verifier) nằm hoàn toàn NGOÀI `AgentState` (`extra="forbid"`).
2. Trách nhiệm chính của module là gì?
   - Định nghĩa `E04GraphRuntimeDeps` bất biến kiểm định tham số chặt chẽ.
   - Định nghĩa `PendingRetryRequest` khóa chặt yêu cầu gọi provider khi qua `transient_retry`.
   - Định nghĩa `E04GuardrailCheckBundle`, `E04P05VerificationOutcome`, `E04PreDispatchOutcome`
     làm hợp đồng chia sẻ cố định giữa `B3` và `B4`.
   - Định nghĩa `E04TurnExecutionContext` mang `TurnBudgetManager`, `CoherentRuntimeEvidenceSnapshot`,
     `VerificationProvenanceRecord` và trace từng lượt (không bao giờ tuần tự hóa vào `AgentState`).
3. Module này liên kết với các thành phần nào?
   Sử dụng `AgentTurnResult`, `DraftAttemptTrace`, `RepetitionAttemptTrace`, `P05AttemptTrace`
   từ `p06.agent.deps`; `TurnBudgetManager`, `SessionBudgetCoordinator`, `E04ProviderCallExecutor`,
   `E04RecoveryStateManager`, `E04FailureClassifier` từ `p06.agent.e04`; `P05TrustedEvidenceBridge`
   (`p06.adapters`); `FallbackRefreshService` (`p06.guardrails`); và các DTO `p06.schemas`.
4. Input và output chính là gì?
   Input là cấu hình phiên & bộ phụ thuộc do `SessionRunner` hoặc caller tạo;
   Output là `E04TurnExecutionContext` chạy trong lượt và `AgentTurnResult` cuối lượt.
5. Có những constraints hoặc invariants quan trọng nào?
   - Không đưa `E04GraphRuntimeDeps`, `TurnBudgetManager`, `E04ProviderCallExecutor`, hay lock
     vào `AgentState` đã tuần tự hóa.
   - `E04GuardrailCheckBundle`, `E04P05VerificationOutcome`, `E04PreDispatchOutcome` dùng
     `ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")`.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, StrictBool

from p06.adapters.interfaces import KnowledgeVerifierPort
from p06.adapters.trusted_evidence_bridge import (
    CoherentRuntimeEvidenceSnapshot,
    P05TrustedEvidenceBridge,
)
from p06.agent.deps import (
    DraftAttemptTrace,
    P05AttemptTrace,
    RepetitionAttemptTrace,
)
from p06.agent.e04.budget_manager import (
    SessionBudgetCoordinator,
    TurnBudgetManager,
)
from p06.agent.e04.failure_routing import E04ClassifiedFailure
from p06.agent.e04.provider_executor import E04ProviderCallExecutor
from p06.agent.e04.recovery_state import E04RecoveryStateManager
from p06.guardrails.evidence_conflict_detector import EvidenceConflictDetector
from p06.guardrails.fallback_refresh import (
    BoundFallbackCandidate,
    FallbackRefreshService,
    FallbackSelectionOutcome,
)
from p06.guardrails.prohibited_topic_guard import ProhibitedTopicGuard
from p06.guardrails.qualifier_preservation_guard import QualifierPreservationGuard
from p06.memory.repetition_detector import RepetitionCheckResult, RepetitionDetector
from p06.memory.topic_coverage import TopicCoverageSnapshot
from p06.planning.bounded_replanner import ReplanDecision
from p06.providers.base import GenerationRequest, LLMProvider, ProviderTelemetry
from p06.schemas.candidate import CandidateVerificationStatus, SpeechCandidate
from p06.schemas.primitives import NonBlankStr, OptionalNonBlankStr, Sha256HexStr, StrictAwareDatetime
from p06.schemas.resilience import (
    BlockedTopicDelta,
    CallRole,
    DegradationSignal,
    EvidenceConflictReport,
    QualifierCheckResult,
    SnapshotVersions,
    StoryReplanProposal,
    TurnBudgetConfig,
    VerificationProvenanceRecord,
)
from p06.schemas.story import MAX_CHUNK_DURATION_SEC, StoryTopic
from p06.simulation.virtual_clock import VirtualClock


class PendingRetryRequest(BaseModel):
    """Bản sao bất biến yêu cầu gọi LLM cần phát lại nguyên trạng trong `transient_retry`."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    caller_node: Literal["draft_chunk", "bounded_rewrite"]
    generation_request: GenerationRequest
    effective_caller_role: CallRole
    topic_id: NonBlankStr
    arc_id: NonBlankStr
    rewrite_attempt: int
    request_digest: Sha256HexStr
    tenant_id: NonBlankStr
    session_id: NonBlankStr
    session_epoch: int
    plan_id: NonBlankStr
    plan_revision: int
    approved_plan_sha256: Sha256HexStr
    active_sku_id: NonBlankStr
    snapshot_versions: SnapshotVersions
    evidence_fingerprint: Sha256HexStr


class E04GuardrailCheckBundle(BaseModel):
    """Kết quả trọn bộ kiểm định nội dung T03 + T04 + hygiene + attribution tại `check_guardrails`."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    passed: StrictBool
    candidate_id: NonBlankStr
    candidate_content_hash: Sha256HexStr
    snapshot_versions: SnapshotVersions
    evidence_fingerprint: Sha256HexStr
    evaluation_time: StrictAwareDatetime
    guardrail_decision_ids: tuple[NonBlankStr, ...]
    conflict_report: Optional[EvidenceConflictReport] = None
    qualifier_result: Optional[QualifierCheckResult] = None
    failure: Optional[E04ClassifiedFailure] = None
    reason_codes: tuple[NonBlankStr, ...] = ()


class E04P05VerificationOutcome(BaseModel):
    """Kết quả Checkpoint 2 (`verify_p05`) kèm đối khớp hash và provenance `VerificationProvenanceRecord`."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    passed: StrictBool
    verified_candidate: Optional[SpeechCandidate] = None
    candidate_content_hash: Sha256HexStr
    snapshot_versions: SnapshotVersions
    evidence_fingerprint: Sha256HexStr
    p05_gate_decision_id: OptionalNonBlankStr = None
    checked_sku_versions: Optional[SnapshotVersions] = None
    provenance: Optional[VerificationProvenanceRecord] = None
    failure: Optional[E04ClassifiedFailure] = None
    reason_codes: tuple[NonBlankStr, ...] = ()
    drifted_snapshot: StrictBool = False

    def assert_valid_verified(self) -> SpeechCandidate:
        """Trả về ứng viên `VERIFIED` chỉ khi mọi ràng buộc Checkpoint 2 đều thỏa mãn."""
        if (
            not self.passed
            or self.verified_candidate is None
            or self.verified_candidate.verification_status != CandidateVerificationStatus.VERIFIED
            or not self.verified_candidate.is_ready_for_tts()
            or self.p05_gate_decision_id is None
            or self.provenance is None
        ):
            raise ValueError("E04P05VerificationOutcome không đạt VERIFIED hợp lệ.")
        return self.verified_candidate


class E04PreDispatchOutcome(BaseModel):
    """Kết quả Checkpoint 3 trước khi B5 gửi ứng viên tới playback harness/bus."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    admitted: StrictBool
    candidate: Optional[SpeechCandidate] = None
    candidate_content_hash: Optional[Sha256HexStr] = None
    snapshot_versions: Optional[SnapshotVersions] = None
    evidence_fingerprint: Optional[Sha256HexStr] = None
    p05_gate_decision_id: OptionalNonBlankStr = None
    pre_commit_reverification_id: OptionalNonBlankStr = None
    provenance: Optional[VerificationProvenanceRecord] = None
    fallback_outcome: Optional[FallbackSelectionOutcome] = None
    failure: Optional[E04ClassifiedFailure] = None
    reason_codes: tuple[NonBlankStr, ...] = ()
    refresh_attempts_used: int = 0
    is_playback_completed: StrictBool = False


@dataclass(frozen=True)
class E04GraphRuntimeDeps:
    """Tập hợp phụ thuộc runtime bất biến cho đồ thị 12-node `P06-E04` (nằm ngoài `AgentState`)."""

    llm_provider: LLMProvider
    knowledge_verifier: KnowledgeVerifierPort
    evidence_bridge: P05TrustedEvidenceBridge
    repetition_detector: RepetitionDetector
    fallback_service: FallbackRefreshService
    bound_fallback_candidates: Sequence[BoundFallbackCandidate]
    clock: VirtualClock
    turn_budget_config: TurnBudgetConfig
    session_coordinator: Optional[SessionBudgetCoordinator] = None
    provider_executor: Optional[E04ProviderCallExecutor] = None
    recovery_manager: Optional[E04RecoveryStateManager] = None
    conflict_detector: Optional[EvidenceConflictDetector] = None
    prohibited_guard: Optional[ProhibitedTopicGuard] = None
    qualifier_guard: Optional[QualifierPreservationGuard] = None
    prompts_dir: Optional[Path] = None
    max_chunk_duration_sec: float = 8.0
    session_rights_version: int = 1
    data_classification: str = "SYNTHETIC"
    seed: Optional[int] = None
    min_chunks_per_topic: int = 1
    catalog_sku_ids: tuple[str, ...] = ()
    monotonic_clock: Callable[[], float] = time.monotonic
    sleep_fn: Callable[[float], None] = time.sleep
    provider_timeout_sec: Optional[float] = None
    max_fallback_refreshes_per_boundary: int = 1
    topic_independent_fallback_authorized: bool = False

    def __post_init__(self) -> None:
        if (
            isinstance(self.max_chunk_duration_sec, bool)
            or not isinstance(self.max_chunk_duration_sec, (int, float))
            or not math.isfinite(float(self.max_chunk_duration_sec))
        ):
            raise ValueError(
                f"max_chunk_duration_sec phải là số thực hữu hạn, nhận được {self.max_chunk_duration_sec!r}."
            )
        numeric_dur = float(self.max_chunk_duration_sec)
        if not (0.0 < numeric_dur <= MAX_CHUNK_DURATION_SEC):
            raise ValueError(
                f"max_chunk_duration_sec phải trong (0.0, {MAX_CHUNK_DURATION_SEC}], nhận được {numeric_dur}."
            )
        if isinstance(self.session_rights_version, bool) or not isinstance(
            self.session_rights_version, int
        ) or self.session_rights_version < 1:
            raise ValueError("session_rights_version phải là số nguyên >= 1.")
        if isinstance(self.min_chunks_per_topic, bool) or self.min_chunks_per_topic < 1:
            raise ValueError("min_chunks_per_topic phải là số nguyên >= 1.")
        if (
            isinstance(self.max_fallback_refreshes_per_boundary, bool)
            or self.max_fallback_refreshes_per_boundary < 0
        ):
            raise ValueError("max_fallback_refreshes_per_boundary phải >= 0.")
        if not isinstance(self.data_classification, str) or not self.data_classification.strip():
            raise ValueError("data_classification không được rỗng.")
        if self.provider_timeout_sec is not None and (
            isinstance(self.provider_timeout_sec, bool)
            or not isinstance(self.provider_timeout_sec, (int, float))
            or not math.isfinite(float(self.provider_timeout_sec))
            or float(self.provider_timeout_sec) <= 0.0
        ):
            raise ValueError("provider_timeout_sec phải là số thực dương hữu hạn hoặc None.")

        object.__setattr__(self, "bound_fallback_candidates", tuple(self.bound_fallback_candidates))
        object.__setattr__(self, "catalog_sku_ids", tuple(self.catalog_sku_ids))
        object.__setattr__(self, "max_chunk_duration_sec", numeric_dur)
        object.__setattr__(self, "data_classification", self.data_classification.strip())


@dataclass
class E04TurnExecutionContext:
    """Ngữ cảnh chạy tạm thời trong một lượt đồ thị 12-node E04 (không tuần tự hóa vào `AgentState`)."""

    turn_id: str
    budget_manager: TurnBudgetManager
    sequence_index: int = 0
    approved_plan_sha256: str = ""
    current_snapshot: Optional[CoherentRuntimeEvidenceSnapshot] = None
    selected_topic: Optional[StoryTopic] = None
    selected_arc_id: Optional[str] = None
    is_replan_draft: bool = False
    replan_transition_id: Optional[str] = None
    excluded_topic_ids: set[str] = field(default_factory=set)
    pending_retry_request: Optional[PendingRetryRequest] = None
    transient_retry_active: bool = False
    last_repetition_result: Optional[RepetitionCheckResult] = None
    last_guardrail_bundle: Optional[E04GuardrailCheckBundle] = None
    last_p05_outcome: Optional[E04P05VerificationOutcome] = None
    last_failure: Optional[E04ClassifiedFailure] = None
    last_replan_decision: Optional[ReplanDecision] = None
    pending_advisory_decision: Optional[ReplanDecision] = None
    fallback_outcome: Optional[FallbackSelectionOutcome] = None
    last_failed_draft_text: Optional[str] = None
    original_draft_candidate: Optional[SpeechCandidate] = None
    non_retryable_failure: Optional[str] = None
    should_terminate: bool = False
    termination_reason: Optional[str] = None
    clean_exhausted: bool = False
    blocked_incomplete: bool = False
    used_fallback: bool = False
    telemetry_records: list[ProviderTelemetry] = field(default_factory=list)
    prompt_hashes: dict[str, str] = field(default_factory=dict)
    covered_claim_ids: tuple[str, ...] = ()
    next_topic_id_hint: Optional[str] = None
    next_arc_id_hint: Optional[str] = None
    draft_attempts: list[DraftAttemptTrace] = field(default_factory=list)
    repetition_checks: list[RepetitionAttemptTrace] = field(default_factory=list)
    p05_decisions: list[P05AttemptTrace] = field(default_factory=list)
    advisory_proposals: list[StoryReplanProposal] = field(default_factory=list)
    degradation_signals: list[DegradationSignal] = field(default_factory=list)
    verification_provenance: Optional[VerificationProvenanceRecord] = None
    blocked_topic_deltas: list[BlockedTopicDelta] = field(default_factory=list)
    confirmed_governance_reasons: list[str] = field(default_factory=list)
    node_visit_counts: dict[str, int] = field(default_factory=dict)
    turn_start_monotonic: float = 0.0
    retry_rewrite_replan_overhead_ms: float = 0.0
    recursion_limit_exceeded: bool = False
    topic_coverage_snapshot: Optional[TopicCoverageSnapshot] = None
    infra_abort_threshold_reached: bool = False
    transition_counter: int = 0
    fallback_refresh_attempts_used: int = 0
    pre_entry_p5_retries_used: int = 0
    last_p5_was_pre_entry: bool = False

    def record_node_visit(self, node_name: str) -> None:
        """Ghi nhận số lần bước vào mỗi node để chứng minh chặn lặp/node bound."""
        self.node_visit_counts[node_name] = self.node_visit_counts.get(node_name, 0) + 1


__all__ = [
    "E04GraphRuntimeDeps",
    "E04GuardrailCheckBundle",
    "E04P05VerificationOutcome",
    "E04PreDispatchOutcome",
    "E04TurnExecutionContext",
    "PendingRetryRequest",
]
