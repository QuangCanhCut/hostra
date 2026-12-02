"""Phụ thuộc runtime và ngữ cảnh thực thi từng lượt cho đồ thị LangGraph P06 (`agent/`).

1. File này giải quyết vấn đề gì?
   Giữ toàn bộ phụ thuộc hạ tầng (LLMProvider, KnowledgeVerifierPort, RepetitionDetector, VirtualClock)
   và dữ liệu trung gian của một lượt chạy nằm NGOÀI `AgentState` (`extra="forbid"`).
2. Trách nhiệm chính của module là gì?
   Định nghĩa `GraphRuntimeDeps` (bất biến, kiểm định tham số cấu hình), `TurnExecutionContext`
   (scratchpad nội bộ cho một lượt) và `AgentTurnResult` (DTO đầu ra chuẩn hóa sau `from_graph_result`).
3. Module này liên kết với các thành phần nào?
   Sử dụng `AgentState` (`schemas/state.py`), `SkuEvidenceView` / `CandidateVerificationResult`
   (`adapters/interfaces.py`), `RepetitionCheckResult` (`memory/repetition_detector.py`),
   `ProviderTelemetry` (`providers/base.py`), và được dùng bởi tất cả các node trong `agent/nodes/`.
4. Input và output chính là gì?
   Input là các cổng phụ thuộc tiêm vào từ tầng điều phối/thí nghiệm;
   Output là `AgentTurnResult` gồm `final_state` đã tái kiểm định cùng telemetry và gợi ý chuyển tiếp.
5. Có những constraints hoặc invariants quan trọng nào?
   - Tuyệt đối không đưa client/adapter/clock hay scratchpad vào `AgentState`.
   - `max_chunk_duration_sec` phải hữu hạn, không phải `bool`, nằm trong `(0.0, MAX_CHUNK_DURATION_SEC]`.
   - `AgentTurnResult` dùng `ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")`.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from p06.adapters.interfaces import (
    CandidateVerificationResult,
    KnowledgeVerifierPort,
    SkuEvidenceView,
)
from p06.memory.repetition_detector import RepetitionCheckResult, RepetitionDetector, StrictUnitScore
from p06.providers.base import LLMProvider, ProviderTelemetry, StrictNonNegFloat
from p06.schemas.candidate import SpeechCandidate
from p06.schemas.primitives import OptionalStrictNonNegFloat
from p06.schemas.resilience import (
    BlockedTopicDelta,
    DegradationSignal,
    StoryReplanProposal,
    VerificationProvenanceRecord,
)
from p06.schemas.state import AgentState
from p06.schemas.story import (
    MAX_CHUNK_DURATION_SEC,
    NonBlankStr,
    OptionalNonBlankStr,
    StoryTopic,
    StrictNonNegInt,
)
from p06.simulation.virtual_clock import VirtualClock


class DraftAttemptTrace(BaseModel):
    """Dấu vết bất biến của một lần thử sinh/viết lại ứng viên trong nội bộ lượt LangGraph."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    attempt: StrictNonNegInt
    candidate_id: OptionalNonBlankStr = None
    chunk_id: OptionalNonBlankStr = None
    topic_id: NonBlankStr
    text: Optional[str] = None
    cited_evidence_ids: tuple[NonBlankStr, ...] = ()
    estimated_duration_sec: Optional[StrictNonNegFloat] = None
    succeeded: StrictBool
    is_retryable: StrictBool = True
    failure_reasons: tuple[NonBlankStr, ...] = ()


class RepetitionAttemptTrace(BaseModel):
    """Dấu vết bất biến của một lần chạy `RepetitionDetector` trong lượt LangGraph."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    attempt: StrictNonNegInt
    candidate_id: NonBlankStr
    category: NonBlankStr
    recommended_action: NonBlankStr
    word_jaccard: StrictUnitScore
    ngram_jaccard: StrictUnitScore
    fact_overlap_ratio: StrictUnitScore
    reasons: tuple[NonBlankStr, ...] = ()


class P05AttemptTrace(BaseModel):
    """Dấu vết bất biến của một lần gọi cổng kiểm chứng P05 trong lượt LangGraph."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    attempt: StrictNonNegInt
    candidate_id: NonBlankStr
    status: NonBlankStr
    gate_decision_id: OptionalNonBlankStr = None
    reasons: tuple[NonBlankStr, ...] = ()
    is_non_retryable: StrictBool = False


@dataclass(frozen=True)
class GraphRuntimeDeps:
    """Tập hợp các phụ thuộc runtime tiêm vào đồ thị LangGraph (nằm ngoài `AgentState`)."""

    llm_provider: LLMProvider
    knowledge_verifier: KnowledgeVerifierPort
    repetition_detector: RepetitionDetector
    fallback_candidates: Sequence[SpeechCandidate]
    clock: VirtualClock
    prompts_dir: Optional[Path] = None
    max_chunk_duration_sec: float = 8.0
    session_rights_version: int = 1
    data_classification: str = "SYNTHETIC"
    seed: Optional[int] = None

    def __post_init__(self) -> None:
        """Kiểm định tính hợp lệ của các tham số cấu hình ngay khi khởi tạo."""
        if (
            isinstance(self.max_chunk_duration_sec, bool)
            or not isinstance(self.max_chunk_duration_sec, (int, float))
            or not math.isfinite(float(self.max_chunk_duration_sec))
        ):
            raise ValueError(
                f"max_chunk_duration_sec phải là số thực hữu hạn, nhận được {self.max_chunk_duration_sec!r}."
            )
        numeric_duration = float(self.max_chunk_duration_sec)
        if not (0.0 < numeric_duration <= MAX_CHUNK_DURATION_SEC):
            raise ValueError(
                f"max_chunk_duration_sec phải nằm trong (0.0, {MAX_CHUNK_DURATION_SEC}], "
                f"nhận được {numeric_duration}."
            )
        if isinstance(self.session_rights_version, bool) or not isinstance(
            self.session_rights_version, int
        ) or self.session_rights_version < 1:
            raise ValueError(
                f"session_rights_version phải là số nguyên >= 1, nhận được {self.session_rights_version!r}."
            )
        if not isinstance(self.data_classification, str) or not self.data_classification.strip():
            raise ValueError("data_classification không được rỗng.")
        if self.seed is not None and (isinstance(self.seed, bool) or not isinstance(self.seed, int)):
            raise ValueError("seed phải là số nguyên hoặc None.")
        # Khóa bản sao tuple bất biến để caller bên ngoài không sửa đổi danh sách fallback giữa chừng.
        object.__setattr__(self, "fallback_candidates", tuple(self.fallback_candidates))
        object.__setattr__(self, "max_chunk_duration_sec", numeric_duration)
        object.__setattr__(self, "data_classification", self.data_classification.strip())


@dataclass
class TurnExecutionContext:
    """Ngữ cảnh chạy tạm thời trong nội bộ một lượt đồ thị, tách rời khỏi `AgentState`."""

    turn_id: str
    sequence_index: int = 0
    active_sku_evidence: Optional[SkuEvidenceView] = None
    selected_topic: Optional[StoryTopic] = None
    excluded_topic_ids: set[str] = field(default_factory=set)
    last_repetition_result: Optional[RepetitionCheckResult] = None
    last_verification_result: Optional[CandidateVerificationResult] = None
    last_failed_draft_text: Optional[str] = None
    non_retryable_failure: Optional[str] = None
    should_terminate: bool = False
    termination_reason: Optional[str] = None
    used_fallback: bool = False
    telemetry_records: list[ProviderTelemetry] = field(default_factory=list)
    prompt_hashes: dict[str, str] = field(default_factory=dict)
    covered_claim_ids: tuple[str, ...] = ()
    next_topic_id_hint: Optional[str] = None
    next_arc_id_hint: Optional[str] = None
    draft_attempts: list[DraftAttemptTrace] = field(default_factory=list)
    repetition_checks: list[RepetitionAttemptTrace] = field(default_factory=list)
    p05_decisions: list[P05AttemptTrace] = field(default_factory=list)


class AgentTurnResult(BaseModel):
    """Kết quả hoàn chỉnh sau một lượt thực thi LangGraph qua cổng `AgentState.from_graph_result()`.

    Attributes:
        final_state: Trạng thái `AgentState` cuối lượt đã tái kiểm định toàn vẹn.
        should_terminate: `True` khi không còn chủ đề hợp lệ cho `active_sku_id`.
        termination_reason: Lý do kết thúc sạch nếu `should_terminate=True`.
        telemetry_records: Chuỗi `ProviderTelemetry` của mọi lần gọi LLM trong lượt.
        prompt_hashes: Bảng mã SHA-256 chuẩn hóa LF của các prompt đã dùng trong lượt.
        covered_claim_ids: Danh sách `claim_id` gắn với ứng viên thành công (nếu không fallback).
        next_topic_id_hint: Gợi ý `topic_id` cho lượt tiếp theo (chỉ dùng khi harness nhận ACK).
        next_arc_id_hint: Gợi ý `arc_id` tương ứng cho lượt tiếp theo.
        draft_attempts: Lịch sử đầy đủ các lần thử sinh/viết lại trong lượt.
        repetition_checks: Lịch sử đầy đủ các lần kiểm tra `RepetitionDetector` trong lượt.
        p05_decisions: Lịch sử đầy đủ các quyết định P05 trong lượt.
        non_retryable_failure: Lý do lỗi không thể retry (nếu xảy ra trong lượt).
        excluded_topic_ids: Danh sách `topic_id` bị loại tạm trong lượt do `SWITCH_TOPIC`.
        graph_execution_latency_ms: Tổng thời gian đồng hồ tường cấp lượt (`per-turn wall-clock`, §10.1 #4),
            tách biệt với `invocation_compute_latency_ms` (trừ pacing) và `RunEvidence.wall_clock_elapsed_ms` (cấp phiên).
        invocation_compute_latency_ms: Độ trễ thực thi cấp lượt không tính `pacing_sleep_ms`.
        retry_rewrite_replan_overhead_ms: Tổng chi phí thời gian phát sinh từ retry/rewrite/replan trong lượt.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    final_state: AgentState
    should_terminate: StrictBool
    termination_reason: OptionalNonBlankStr = None
    telemetry_records: tuple[ProviderTelemetry, ...] = ()
    prompt_hashes: dict[str, NonBlankStr] = Field(default_factory=dict)
    covered_claim_ids: tuple[NonBlankStr, ...] = ()
    next_topic_id_hint: OptionalNonBlankStr = None
    next_arc_id_hint: OptionalNonBlankStr = None
    draft_attempts: tuple[DraftAttemptTrace, ...] = ()
    repetition_checks: tuple[RepetitionAttemptTrace, ...] = ()
    p05_decisions: tuple[P05AttemptTrace, ...] = ()
    non_retryable_failure: OptionalNonBlankStr = None
    excluded_topic_ids: tuple[NonBlankStr, ...] = ()
    # Các trường mở rộng cấp lượt cho E04 giữ mặc định None/rỗng để bảo toàn tương thích E01.
    graph_execution_latency_ms: OptionalStrictNonNegFloat = None
    invocation_compute_latency_ms: OptionalStrictNonNegFloat = None
    retry_rewrite_replan_overhead_ms: OptionalStrictNonNegFloat = None
    blocked_topic_delta: Optional[BlockedTopicDelta] = None
    advisory_proposals: tuple[StoryReplanProposal, ...] = ()
    degradation_signals: tuple[DegradationSignal, ...] = ()
    verification_provenance: Optional[VerificationProvenanceRecord] = None

    @model_validator(mode="after")
    def validate_e04_turn_result_consistency(self) -> AgentTurnResult:
        """Kiểm định tính nhất quán scope và độ trễ của các trường E04 với `final_state`."""
        if (
            self.invocation_compute_latency_ms is not None
            and self.graph_execution_latency_ms is not None
            and self.invocation_compute_latency_ms > self.graph_execution_latency_ms + 1e-6
        ):
            raise ValueError(
                f"invocation_compute_latency_ms ({self.invocation_compute_latency_ms}) không được vượt quá "
                f"graph_execution_latency_ms ({self.graph_execution_latency_ms})."
            )
        if (
            self.retry_rewrite_replan_overhead_ms is not None
            and self.invocation_compute_latency_ms is not None
            and self.retry_rewrite_replan_overhead_ms > self.invocation_compute_latency_ms + 1e-6
        ):
            raise ValueError(
                f"retry_rewrite_replan_overhead_ms ({self.retry_rewrite_replan_overhead_ms}) không được vượt quá "
                f"invocation_compute_latency_ms ({self.invocation_compute_latency_ms})."
            )

        state = self.final_state
        pinned_set = set(state.story_plan.pinned_sku_ids)

        if self.blocked_topic_delta is not None:
            delta = self.blocked_topic_delta
            if (
                delta.tenant_id != state.tenant_id
                or delta.session_id != state.session_id
                or delta.plan_id != state.story_plan.plan_id
            ):
                raise ValueError(
                    "blocked_topic_delta không khớp (tenant_id, session_id, plan_id) với final_state."
                )
            if delta.plan_revision is not None and delta.plan_revision != state.story_plan.plan_revision:
                raise ValueError(
                    "blocked_topic_delta.plan_revision không khớp với final_state.story_plan.plan_revision."
                )

        for proposal in self.advisory_proposals:
            if (
                proposal.tenant_id != state.tenant_id
                or proposal.session_id != state.session_id
                or proposal.plan_id != state.story_plan.plan_id
                or proposal.base_plan_revision != state.story_plan.plan_revision
            ):
                raise ValueError(
                    f"AgentTurnResult.advisory_proposals '{proposal.proposal_id}' lệch scope hoặc revision với final_state."
                )
            if proposal.active_sku_id not in pinned_set:
                raise ValueError(
                    f"AgentTurnResult.advisory_proposals '{proposal.proposal_id}' chứa SKU ngoài pinned_sku_ids."
                )

        for signal in self.degradation_signals:
            if (
                signal.tenant_id != state.tenant_id
                or signal.session_id != state.session_id
                or signal.plan_id != state.story_plan.plan_id
            ):
                raise ValueError(
                    f"AgentTurnResult.degradation_signals '{signal.signal_id}' lệch scope với final_state."
                )
            if signal.active_sku_id not in pinned_set:
                raise ValueError(
                    f"AgentTurnResult.degradation_signals '{signal.signal_id}' chứa SKU ngoài pinned_sku_ids."
                )

        if self.verification_provenance is not None:
            prov = self.verification_provenance
            if (
                prov.tenant_id != state.tenant_id
                or prov.session_id != state.session_id
                or prov.session_epoch != state.session_epoch
                or prov.plan_id != state.story_plan.plan_id
                or prov.plan_revision != state.story_plan.plan_revision
            ):
                raise ValueError(
                    "AgentTurnResult.verification_provenance lệch binding ngữ cảnh với final_state."
                )
            if prov.sku_id != state.active_sku_id:
                raise ValueError(
                    f"verification_provenance.sku_id='{prov.sku_id}' không khớp với active_sku_id='{state.active_sku_id}'."
                )
            if state.verified_candidate is not None:
                if prov.candidate_id != state.verified_candidate.candidate_id:
                    raise ValueError(
                        f"verification_provenance.candidate_id='{prov.candidate_id}' không khớp với "
                        f"verified_candidate.candidate_id='{state.verified_candidate.candidate_id}'."
                    )
                if (
                    prov.p05_gate_decision_id is not None
                    and prov.p05_gate_decision_id != state.verified_candidate.verified_by_gate_decision_id
                ):
                    raise ValueError(
                        "verification_provenance.p05_gate_decision_id không khớp với "
                        "verified_candidate.verified_by_gate_decision_id."
                    )
        return self
