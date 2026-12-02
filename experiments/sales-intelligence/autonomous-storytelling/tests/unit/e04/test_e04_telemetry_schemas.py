"""Kiểm thử đơn vị cho telemetry cộng thêm tương thích ngược E01 trên provider, trace và evidence (`E04-T02`).

1. File này giải quyết vấn đề gì?
   Xác minh các trường telemetry mới trên `ProviderTelemetry`, `ProviderCallRecord`, `GraphTraceRecord`,
   `AgentTurnResult`, `RunEvidence` và `PartialMeasuredTokens` không ngụy tạo giá trị cho dữ liệu lịch sử.
2. Trách nhiệm chính của module là gì?
   - Kiểm tra mặc định `None` / `CallRole.UNKNOWN` khi thiếu dữ liệu đo.
   - Bảo toàn giá trị `0.0` khi thực sự đo được (`0.0` != `None`).
   - Từ chối duration âm, `NaN`, `inf`, `bool` giả dạng số và sai lệch `latency_ms` vs `pacing_sleep_ms`.
   - Kiểm tra `is_injected_fault` độc lập với `is_actual_http_request` và không ép `thinking_tokens=None -> 0`.
3. Module này liên kết với các thành phần nào?
   Kiểm thử `p06.providers.base`, `p06.evaluation.models`, `p06.agent.deps` và `p06.schemas.resilience`.
4. Input và output chính là gì?
   Input là bản ghi telemetry kiểu E01 và kiểu E04 đầy đủ/biên; Output là kết quả pytest tất định.
5. Có những constraints hoặc invariants quan trọng nào?
   Không sửa hành vi thực thi `GeminiAPIProvider` hay chạy aggregation runtime (thuộc T06/T09/T10).
"""

from __future__ import annotations

import math
from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from p06.agent.deps import AgentTurnResult
from p06.evaluation.models import GraphTraceRecord, ProviderCallRecord, RunEvidence
from p06.providers.base import ProviderTelemetry, ProviderTier, TokenUsageSource
from p06.schemas import (
    AgentState,
    AgentTurnOutcome,
    BlockedTopicDelta,
    CallRole,
    CandidateOrigin,
    CandidateVerificationStatus,
    CoverageMode,
    DegradationSignal,
    DegradationType,
    PartialMeasuredTokens,
    ProposedResponseCoverage,
    SkuVersionBinding,
    SnapshotVersions,
    SpeechCandidate,
    StoryArc,
    StoryCheckpoint,
    StoryPlan,
    StoryPlanApprovalStatus,
    StoryReplanProposal,
    StoryTopic,
    TargetScopeMode,
    TopicBlockReason,
    VerificationProvenanceRecord,
)


def _make_sample_state() -> AgentState:
    """Khởi tạo nhanh `AgentState` tối giản cho kiểm thử `AgentTurnResult`."""
    plan = StoryPlan(
        plan_id="plan-tel-01",
        tenant_id="tenant-01",
        session_id="session-01",
        plan_revision=1,
        approval_status=StoryPlanApprovalStatus.APPROVED,
        approved_by="owner-01",
        approved_at=datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
        session_goal="Telemetry test",
        pinned_sku_ids=["SKU-HONEY-01"],
        knowledge_versions_by_sku={"SKU-HONEY-01": 1},
        arcs=[
            StoryArc(
                arc_id="arc-01",
                position=1,
                title="Arc 1",
                sku_id="SKU-HONEY-01",
                target_duration_sec=200,
                topics=[StoryTopic(topic_id="topic-01", title="T1", sku_id="SKU-HONEY-01")],
            )
        ],
    )
    cp = StoryCheckpoint(
        tenant_id="tenant-01",
        session_id="session-01",
        session_epoch=1,
        plan_id="plan-tel-01",
        plan_revision=1,
        active_sku_id="SKU-HONEY-01",
        current_arc_id="arc-01",
        next_topic_id="topic-01",
    )
    return AgentState(
        tenant_id="tenant-01",
        session_id="session-01",
        session_epoch=1,
        active_sku_id="SKU-HONEY-01",
        story_plan=plan,
        story_checkpoint=cp,
    )


class TestProviderAndCallTelemetryContracts:
    """Kiểm định mặc định `None`/`UNKNOWN`, bảo toàn `0.0` thật và kiểm tra độ trễ."""

    def test_legacy_missing_telemetry_defaults_to_none_and_unknown(self) -> None:
        """Dữ liệu E01 thiếu trường mới không được tự điền `0.0`, `False` hay `INITIAL_DRAFT`."""
        tel = ProviderTelemetry(
            provider_name="gemini",
            model_id="gemini-3.5-flash-lite",
            tier=ProviderTier.FORMAL_EXPERIMENT,
            latency_ms=5640.76,
            is_simulated_metric=False,
            token_usage_source=TokenUsageSource.UNAVAILABLE,
            finish_reason="provider_error",
            raw_response_valid=False,
        )
        assert tel.call_seq_id is None
        assert tel.pacing_sleep_ms is None
        assert tel.provider_call_excluding_pacing_ms is None
        assert tel.is_injected_fault is None
        assert tel.is_actual_http_request is None
        assert tel.late_result_discarded is None
        assert tel.call_role == CallRole.UNKNOWN
        assert tel.thinking_tokens is None

        call_rec = ProviderCallRecord(
            call_index=0,
            provider_name="gemini",
            model_id="gemini-3.5-flash-lite",
            tier="formal_experiment",
            latency_ms=5640.76,
            is_simulated_metric=False,
            token_usage_source="UNAVAILABLE",
            finish_reason="provider_error",
            raw_response_valid=False,
        )
        assert call_rec.pacing_sleep_ms is None
        assert call_rec.provider_call_excluding_pacing_ms is None
        assert call_rec.is_injected_fault is None
        assert call_rec.is_actual_http_request is None
        assert call_rec.late_result_discarded is None
        assert call_rec.call_role == CallRole.UNKNOWN

    def test_explicit_measured_zero_preserved_and_latency_consistency_enforced(self) -> None:
        """Giá trị `0.0` đo thật được giữ nguyên (`is not None`) và phát hiện sai lệch trừ pacing."""
        tel = ProviderTelemetry(
            provider_name="gemini",
            model_id="gemini-3.5-flash-lite",
            tier=ProviderTier.FORMAL_EXPERIMENT,
            latency_ms=6500.0,
            is_simulated_metric=False,
            input_tokens=120,
            output_tokens=30,
            thinking_tokens=None,
            token_usage_source=TokenUsageSource.MEASURED,
            finish_reason="STOP",
            raw_response_valid=True,
            call_seq_id=1,
            pacing_sleep_ms=0.0,
            provider_call_excluding_pacing_ms=6500.0,
            is_injected_fault=False,
            is_actual_http_request=True,
            late_result_discarded=False,
            call_role=CallRole.INITIAL_DRAFT,
        )
        assert tel.pacing_sleep_ms == 0.0
        assert tel.thinking_tokens is None
        assert ProviderTelemetry.model_validate_json(tel.model_dump_json()) == tel

        # Cho phép fault tiêm ở tầng mock/wrapper không tự ép is_actual_http_request=False khi chưa kết luận.
        tel_injected_unknown_http = ProviderTelemetry(
            provider_name="gemini",
            model_id="gemini-3.5-flash-lite",
            tier=ProviderTier.FORMAL_EXPERIMENT,
            latency_ms=10.0,
            is_simulated_metric=False,
            token_usage_source=TokenUsageSource.UNAVAILABLE,
            finish_reason="FAULT",
            raw_response_valid=False,
            is_injected_fault=True,
            is_actual_http_request=None,
            call_role=CallRole.BOUNDED_REWRITE,
        )
        assert tel_injected_unknown_http.is_injected_fault is True
        assert tel_injected_unknown_http.is_actual_http_request is None

        with pytest.raises(ValidationError):
            ProviderTelemetry(
                provider_name="gemini",
                model_id="gemini-3.5-flash-lite",
                tier=ProviderTier.FORMAL_EXPERIMENT,
                latency_ms=1000.0,
                is_simulated_metric=False,
                token_usage_source=TokenUsageSource.UNAVAILABLE,
                finish_reason="STOP",
                raw_response_valid=False,
                pacing_sleep_ms=1200.0,
            )

        with pytest.raises(ValidationError):
            ProviderCallRecord(
                call_index=0,
                provider_name="gemini",
                model_id="gemini-3.5-flash-lite",
                tier="formal_experiment",
                latency_ms=1000.0,
                is_simulated_metric=False,
                token_usage_source="UNAVAILABLE",
                finish_reason="STOP",
                raw_response_valid=False,
                pacing_sleep_ms=400.0,
                provider_call_excluding_pacing_ms=500.0,
            )

    @pytest.mark.parametrize("bad_dur", [-1.0, math.nan, math.inf, -math.inf, True])
    def test_invalid_durations_rejected_across_telemetry_models(self, bad_dur: object) -> None:
        """Từ chối mọi thời lượng âm, NaN, inf hoặc bool giả dạng float."""
        with pytest.raises(ValidationError):
            ProviderTelemetry(
                provider_name="mock",
                model_id="mock-v1",
                tier=ProviderTier.UNIT_TEST,
                latency_ms=10.0,
                is_simulated_metric=True,
                token_usage_source=TokenUsageSource.SIMULATED,
                finish_reason="STOP",
                raw_response_valid=True,
                pacing_sleep_ms=bad_dur,  # type: ignore[arg-type]
            )
        with pytest.raises(ValidationError):
            GraphTraceRecord(
                turn_index=0,
                turn_id="turn-0",
                method="langgraph_structured_story",
                active_sku_id="SKU-HONEY-01",
                turn_outcome="VERIFIED_READY",
                graph_execution_latency_ms=bad_dur,  # type: ignore[arg-type]
            )


class TestTurnSessionTelemetryAndPartialTokens:
    """Kiểm định `GraphTraceRecord`, `AgentTurnResult`, `RunEvidence` và `PartialMeasuredTokens`."""

    def test_graph_trace_and_agent_turn_result_e04_fields_and_scope(self) -> None:
        """Kiểm tra JSON round-trip và chặn sai lệch scope/latency trên `AgentTurnResult`."""
        prov = VerificationProvenanceRecord(
            candidate_id="cand-01",
            candidate_content_hash="d" * 64,
            tenant_id="tenant-01",
            session_id="session-01",
            session_epoch=1,
            plan_id="plan-tel-01",
            plan_revision=1,
            sku_id="SKU-HONEY-01",
            snapshot_versions=SnapshotVersions(knowledge_version=1, ocop_version=1, rights_version=1),
            p05_gate_decision_id="p05-01",
        )
        trace = GraphTraceRecord(
            turn_index=0,
            turn_id="turn-01",
            method="langgraph_structured_story",
            active_sku_id="SKU-HONEY-01",
            turn_outcome="VERIFIED_READY",
            candidate_id="cand-01",
            graph_execution_latency_ms=800.0,
            invocation_compute_latency_ms=750.0,
            retry_rewrite_replan_overhead_ms=200.0,
            transient_retries_used=1,
            replans_used=0,
            logical_calls_used=2,
            degradation_type=DegradationType.TRANSIENT_RECOVERED,
            verification_provenance=prov,
        )
        assert GraphTraceRecord.model_validate_json(trace.model_dump_json()) == trace

        state = _make_sample_state()
        turn_result = AgentTurnResult(
            final_state=state,
            should_terminate=False,
            graph_execution_latency_ms=800.0,
            invocation_compute_latency_ms=750.0,
            retry_rewrite_replan_overhead_ms=200.0,
            blocked_topic_delta=BlockedTopicDelta(
                tenant_id="tenant-01",
                session_id="session-01",
                plan_id="plan-tel-01",
                plan_revision=1,
            ),
            advisory_proposals=(
                StoryReplanProposal(
                    proposal_id="prop-01",
                    proposal_signature="e" * 64,
                    tenant_id="tenant-01",
                    session_id="session-01",
                    plan_id="plan-tel-01",
                    base_plan_revision=1,
                    active_sku_id="SKU-HONEY-01",
                    blocking_reason_items=(("topic-01", TopicBlockReason.POLICY_PROHIBITED),),
                ),
            ),
            degradation_signals=(
                DegradationSignal(
                    signal_id="sig-01",
                    tenant_id="tenant-01",
                    plan_id="plan-tel-01",
                    turn_id="turn-01",
                    session_id="session-01",
                    active_sku_id="SKU-HONEY-01",
                    degradation_type=DegradationType.TRANSIENT_RECOVERED,
                    is_infra_fault=True,
                    recommended_action="NONE",
                    details="Recovered on T=1",
                ),
            ),
            verification_provenance=prov,
        )
        assert AgentTurnResult.model_validate_json(turn_result.model_dump_json()) == turn_result

        with pytest.raises(ValidationError):
            AgentTurnResult(
                final_state=state,
                should_terminate=False,
                graph_execution_latency_ms=500.0,
                invocation_compute_latency_ms=600.0,
            )

        with pytest.raises(ValidationError):
            AgentTurnResult(
                final_state=state,
                should_terminate=False,
                blocked_topic_delta=BlockedTopicDelta(
                    tenant_id="tenant-other",
                    session_id="session-01",
                    plan_id="plan-tel-01",
                ),
            )

        # Từ chối proposal lệch base_plan_revision trên cả AgentState lẫn AgentTurnResult.
        stale_proposal = StoryReplanProposal(
            proposal_id="prop-stale-rev",
            proposal_signature="e" * 64,
            tenant_id="tenant-01",
            session_id="session-01",
            plan_id="plan-tel-01",
            base_plan_revision=2,
            active_sku_id="SKU-HONEY-01",
            blocking_reason_items=(("topic-01", TopicBlockReason.POLICY_PROHIBITED),),
        )
        with pytest.raises(ValidationError):
            state.validated_update(advisory_proposals=(stale_proposal,))
        with pytest.raises(ValidationError):
            AgentTurnResult(
                final_state=state,
                should_terminate=False,
                advisory_proposals=(stale_proposal,),
            )

        # Từ chối verification_provenance lệch active_sku_id trên AgentTurnResult.
        bad_sku_prov = VerificationProvenanceRecord(
            candidate_id="cand-01",
            candidate_content_hash="d" * 64,
            tenant_id="tenant-01",
            session_id="session-01",
            session_epoch=1,
            plan_id="plan-tel-01",
            plan_revision=1,
            sku_id="SKU-TEA-02",
            snapshot_versions=SnapshotVersions(knowledge_version=1, ocop_version=1, rights_version=1),
            p05_gate_decision_id="p05-01",
        )
        with pytest.raises(ValidationError):
            AgentTurnResult(
                final_state=state,
                should_terminate=False,
                verification_provenance=bad_sku_prov,
            )

        # Từ chối candidate_id hoặc p05_gate_decision_id lệch với verified_candidate của final_state.
        verified_cand = SpeechCandidate(
            candidate_id="cand-verified-01",
            tenant_id="tenant-01",
            session_id="session-01",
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
                    cited_evidence_ids=["ev-01"],
                )
            ],
            session_rights_version=1,
            intent="product_story",
            text="Mật ong hoa cà phê nguyên chất.",
            estimated_duration_sec=5.0,
            proposed_coverage=ProposedResponseCoverage(
                covered_topic_ids=["topic-01"],
                covered_intents=["product_story"],
                coverage_mode=CoverageMode.FULL,
            ),
            verification_status=CandidateVerificationStatus.VERIFIED,
            verified_by_gate_decision_id="p05-allow-01",
            verified_at=datetime(2026, 12, 1, 9, 5, tzinfo=timezone.utc),
        )
        verified_state = state.validated_update(
            verified_candidate=verified_cand,
            turn_outcome=AgentTurnOutcome.VERIFIED_READY,
        )
        with pytest.raises(ValidationError):
            AgentTurnResult(
                final_state=verified_state,
                should_terminate=False,
                verification_provenance=VerificationProvenanceRecord(
                    candidate_id="cand-other",
                    candidate_content_hash="d" * 64,
                    tenant_id="tenant-01",
                    session_id="session-01",
                    session_epoch=1,
                    plan_id="plan-tel-01",
                    plan_revision=1,
                    sku_id="SKU-HONEY-01",
                    snapshot_versions=SnapshotVersions(knowledge_version=1, ocop_version=1, rights_version=1),
                    p05_gate_decision_id="p05-allow-01",
                ),
            )
        with pytest.raises(ValidationError):
            AgentTurnResult(
                final_state=verified_state,
                should_terminate=False,
                verification_provenance=VerificationProvenanceRecord(
                    candidate_id="cand-verified-01",
                    candidate_content_hash="d" * 64,
                    tenant_id="tenant-01",
                    session_id="session-01",
                    session_epoch=1,
                    plan_id="plan-tel-01",
                    plan_revision=1,
                    sku_id="SKU-HONEY-01",
                    snapshot_versions=SnapshotVersions(knowledge_version=1, ocop_version=1, rights_version=1),
                    p05_gate_decision_id="p05-allow-other",
                ),
            )

    def test_partial_measured_tokens_and_run_evidence_preserve_missingness(self) -> None:
        """`PartialMeasuredTokens` không ép `thinking_tokens=None -> 0` và `RunEvidence` round-trip tốt."""
        partial = PartialMeasuredTokens(
            measured_calls_count=2,
            unavailable_calls_count=1,
            partial_input_tokens=450,
            partial_output_tokens=110,
            partial_thinking_tokens=None,
            thinking_tokens_missing_count=3,
        )
        assert partial.partial_thinking_tokens is None

        with pytest.raises(ValidationError):
            PartialMeasuredTokens(
                measured_calls_count=2,
                unavailable_calls_count=1,
                partial_input_tokens=450,
                partial_output_tokens=110,
                partial_thinking_tokens=0,
                thinking_tokens_missing_count=3,
            )

        with pytest.raises(ValidationError):
            PartialMeasuredTokens(
                measured_calls_count=0,
                unavailable_calls_count=1,
                partial_input_tokens=0,
            )

        state = _make_sample_state()
        evidence = RunEvidence(
            manifest={"run_id": "run-tel-01"},
            story_plan=state.story_plan,
            wall_clock_elapsed_ms=12345.0,
            retry_rewrite_replan_overhead_ms=340.0,
            partial_measured_tokens=partial,
        )
        assert RunEvidence.model_validate_json(evidence.model_dump_json()) == evidence

    def test_agent_turn_result_provenance_rejects_epoch_revision_and_scope_mismatches(self) -> None:
        """`AgentTurnResult` từ chối provenance lệch `session_epoch`, `plan_revision`, `tenant_id`, `session_id`, `plan_id`."""
        state = _make_sample_state()
        base_prov_kwargs: dict[str, object] = {
            "candidate_id": "cand-01",
            "candidate_content_hash": "d" * 64,
            "tenant_id": "tenant-01",
            "session_id": "session-01",
            "session_epoch": 1,
            "plan_id": "plan-tel-01",
            "plan_revision": 1,
            "sku_id": "SKU-HONEY-01",
            "snapshot_versions": SnapshotVersions(knowledge_version=1, ocop_version=1, rights_version=1),
        }
        mismatch_cases: tuple[dict[str, object], ...] = (
            {"session_epoch": 2},
            {"plan_revision": 2},
            {"tenant_id": "tenant-other"},
            {"session_id": "session-other"},
            {"plan_id": "plan-other"},
        )
        for override in mismatch_cases:
            bad_prov = VerificationProvenanceRecord.model_validate({**base_prov_kwargs, **override})
            with pytest.raises(ValidationError):
                AgentTurnResult(
                    final_state=state,
                    should_terminate=False,
                    verification_provenance=bad_prov,
                )

    def test_per_turn_vs_per_session_wall_clock_boundary_and_trace_invariants(self) -> None:
        """Tách rạch ròi wall-clock cấp lượt (`graph_execution_latency_ms`) và cấp phiên (`RunEvidence.wall_clock_elapsed_ms`)."""
        state = _make_sample_state()
        prov = VerificationProvenanceRecord(
            candidate_id="cand-01",
            candidate_content_hash="d" * 64,
            tenant_id="tenant-01",
            session_id="session-01",
            session_epoch=1,
            plan_id="plan-tel-01",
            plan_revision=1,
            sku_id="SKU-HONEY-01",
            snapshot_versions=SnapshotVersions(knowledge_version=1, ocop_version=1, rights_version=1),
        )

        # GraphTraceRecord: từ chối compute > turn wall-clock, overhead > compute, và provenance lệch sku/candidate.
        with pytest.raises(ValidationError):
            GraphTraceRecord(
                turn_index=0,
                turn_id="turn-01",
                method="langgraph_structured_story",
                active_sku_id="SKU-HONEY-01",
                turn_outcome="VERIFIED_READY",
                graph_execution_latency_ms=400.0,
                invocation_compute_latency_ms=450.0,
            )
        with pytest.raises(ValidationError):
            GraphTraceRecord(
                turn_index=0,
                turn_id="turn-01",
                method="langgraph_structured_story",
                active_sku_id="SKU-HONEY-01",
                turn_outcome="VERIFIED_READY",
                invocation_compute_latency_ms=300.0,
                retry_rewrite_replan_overhead_ms=350.0,
            )
        with pytest.raises(ValidationError):
            GraphTraceRecord(
                turn_index=0,
                turn_id="turn-01",
                method="langgraph_structured_story",
                active_sku_id="SKU-TEA-02",
                turn_outcome="VERIFIED_READY",
                verification_provenance=prov,
            )
        with pytest.raises(ValidationError):
            GraphTraceRecord(
                turn_index=0,
                turn_id="turn-01",
                method="langgraph_structured_story",
                active_sku_id="SKU-HONEY-01",
                turn_outcome="VERIFIED_READY",
                candidate_id="cand-other",
                verification_provenance=prov,
            )

        # AgentTurnResult: từ chối overhead > compute.
        with pytest.raises(ValidationError):
            AgentTurnResult(
                final_state=state,
                should_terminate=False,
                invocation_compute_latency_ms=300.0,
                retry_rewrite_replan_overhead_ms=350.0,
            )

        # Cấm trộn trường wall_clock_elapsed_ms (per-session) vào DTO cấp lượt (extra='forbid').
        with pytest.raises(ValidationError):
            GraphTraceRecord(
                turn_index=0,
                turn_id="turn-01",
                method="langgraph_structured_story",
                active_sku_id="SKU-HONEY-01",
                turn_outcome="VERIFIED_READY",
                wall_clock_elapsed_ms=500.0,  # type: ignore[call-arg]
            )
        with pytest.raises(ValidationError):
            AgentTurnResult(
                final_state=state,
                should_terminate=False,
                wall_clock_elapsed_ms=500.0,  # type: ignore[call-arg]
            )

        # RunEvidence.wall_clock_elapsed_ms từ chối giá trị âm, NaN, inf và bool.
        for bad_wall in (-1.0, math.nan, math.inf, True):
            with pytest.raises(ValidationError):
                RunEvidence(
                    manifest={"run_id": "run-bad"},
                    story_plan=state.story_plan,
                    wall_clock_elapsed_ms=bad_wall,  # type: ignore[arg-type]
                )
