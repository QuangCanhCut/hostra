"""Kiểm thử hợp đồng tương thích ngược 3 chiều giữa `E04-T02` và nền `E01` (`p06-mock-v0.1`).

1. File này giải quyết vấn đề gì?
   Kiểm chứng bảo toàn đồng thời 3 chiều tương thích: Schema Compatibility (nạp lại toàn bộ
   `StoryPlan` và log JSON/JSONL E01 lịch sử mà không ngụy tạo telemetry), Behavioral Isolation
   (không kích hoạt runtime mới), và Authorization Compatibility (deny-by-default, không tự duyệt/ra lệnh).
2. Trách nhiệm chính của module là gì?
   - Khóa `CONTRACT_VERSION == "p06-mock-v0.1"` và `RESEARCH_MOCK_CONTRACT`.
   - Kiểm tra toàn bộ public exports E01 trên `p06` và `p06.schemas` vẫn còn nguyên vẹn.
   - Nạp toàn bộ tệp `data/story_plans/e01*.json` và các thư mục `runs/P06-E01/formal_benchmark_v1/*`
     (nếu hiện diện trên đĩa) qua `load_run_evidence()` mà không mất ý nghĩa trường cũ hay bịa giá trị đo.
   - Kiểm tra ranh giới cô lập bất biến với `knowledge-verification/` (`P05`).
3. Module này liên kết với các thành phần nào?
   Kiểm thử `p06`, `p06.schemas`, `p06.providers.base`, `p06.evaluation.models`, `p06.evaluation.evaluator`
   và `p06.agent.deps`.
4. Input và output chính là gì?
   Input là dữ liệu JSON/JSONL chuẩn E01 và bộ fixture thực tế trong repo; Output là kết quả pytest tất định.
5. Có những constraints hoặc invariants quan trọng nào?
   - Không sửa đổi bất kỳ artifact lịch sử E01 hay file của `P05`.
   - Không bỏ qua test (`skip`/`xfail`); chạy 100% offline.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

import p06
import p06.schemas as schemas_pkg
from p06.agent.deps import AgentTurnResult
from p06.evaluation.evaluator import load_run_evidence
from p06.evaluation.models import GraphTraceRecord, ProviderCallRecord, RunEvidence
from p06.providers.base import ProviderTelemetry, ProviderTier, TokenUsageSource
from p06.schemas import (
    CONTRACT_VERSION,
    RESEARCH_MOCK_CONTRACT_MATURITY,
    AgentState,
    CallRole,
    DegradationSignal,
    DegradationType,
    ReplanFlexibilityPolicy,
    StoryCheckpoint,
    StoryPlan,
    StoryReplanProposal,
    TopicBlockReason,
)

_MODULE_ROOT = Path(__file__).resolve().parents[2]
_LEGACY_E01_EXPORTS: tuple[str, ...] = (
    "CONTRACT_VERSION",
    "ContractVersion",
    "DEFAULT_MAX_REWRITE_RETRIES",
    "DEFAULT_PLAYED_HISTORY_WINDOW",
    "MAX_ARC_DURATION_SEC",
    "MAX_CHUNK_DURATION_SEC",
    "MAX_PINNED_SKUS",
    "MAX_PLAYED_HISTORY_WINDOW",
    "MAX_REWRITE_RETRIES_LIMIT",
    "MIN_PINNED_SKUS",
    "NonBlankStr",
    "OptionalNonBlankStr",
    "StrictArcDurationSec",
    "StrictDurationSec",
    "StrictFalse",
    "StrictNonNegInt",
    "StrictPositiveDurationMs",
    "StrictPositiveInt",
    "StrictPositivePriceVnd",
    "AgentTurnOutcome",
    "BreakpointType",
    "CandidateOrigin",
    "CandidateVerificationStatus",
    "CoverageMode",
    "PlaybackEventSource",
    "PlaybackOutcomeStatus",
    "ResumeMode",
    "StoryChunkRole",
    "StoryPlanApprovalStatus",
    "TargetScopeMode",
    "UnresolvedSkuReason",
    "AgentState",
    "PlaybackCompleted",
    "PlayedTurnSummary",
    "ProposedResponseCoverage",
    "RewriteBudgetState",
    "SkuVersionBinding",
    "SpeechCandidate",
    "StoryArc",
    "StoryCheckpoint",
    "StoryChunk",
    "StoryPlan",
    "StoryTopic",
)


class TestE04ContractLocksAndExports:
    """Khóa phiên bản hợp đồng `p06-mock-v0.1`, nhãn research mock và legacy exports."""

    def test_contract_version_and_legacy_exports_preserved(self) -> None:
        """Giữ nguyên `p06-mock-v0.1` và 100% biểu tượng công khai của E01."""
        assert CONTRACT_VERSION == "p06-mock-v0.1"
        assert RESEARCH_MOCK_CONTRACT_MATURITY == "RESEARCH_MOCK_CONTRACT"

        for symbol in _LEGACY_E01_EXPORTS:
            assert symbol in schemas_pkg.__all__
            assert symbol in p06.__all__
            assert hasattr(schemas_pkg, symbol)
            assert hasattr(p06, symbol)

    def test_advisory_and_signal_contracts_enforce_non_authoritative_strict_false(self) -> None:
        """Khóa `StrictFalse` chống ép kiểu ngầm trên `StoryReplanProposal` và `DegradationSignal`."""
        proposal = StoryReplanProposal(
            proposal_id="prop-contract-01",
            proposal_signature="f" * 64,
            tenant_id="tenant-01",
            session_id="session-01",
            plan_id="plan-01",
            base_plan_revision=1,
            active_sku_id="SKU-HONEY-01",
            blocking_reason_items=(("t1", TopicBlockReason.POLICY_PROHIBITED),),
        )
        assert proposal.contract_version == CONTRACT_VERSION
        assert proposal.contract_maturity == RESEARCH_MOCK_CONTRACT_MATURITY
        assert proposal.auto_activate_permitted is False

        signal = DegradationSignal(
            signal_id="sig-contract-01",
            tenant_id="tenant-01",
            plan_id="plan-01",
            turn_id="turn-01",
            session_id="session-01",
            active_sku_id="SKU-HONEY-01",
            degradation_type=DegradationType.FALLBACK_USED,
            is_infra_fault=False,
            recommended_action="USE_FALLBACK",
            details="Dùng câu dự phòng đã kiểm định.",
        )
        assert signal.contract_version == CONTRACT_VERSION
        assert signal.contract_maturity == RESEARCH_MOCK_CONTRACT_MATURITY
        assert signal.is_authoritative_command is False

        for bad in (True, 0, "false"):
            with pytest.raises(ValidationError):
                StoryReplanProposal.model_validate(
                    {**proposal.model_dump(), "auto_activate_permitted": bad}
                )
            with pytest.raises(ValidationError):
                DegradationSignal.model_validate(
                    {**signal.model_dump(), "is_authoritative_command": bad}
                )


class TestE01HistoricalArtifactCompatibility:
    """Kiểm chứng tương thích ngược 3 chiều khi nạp fixture và artifact E01 thực tế."""

    @pytest.mark.parametrize(
        "plan_file",
        (
            "data/story_plans/e01_story_plans.json",
            "data/story_plans/e01_ext_v1_story_plans.json",
            "data/story_plans/e01_formal_v1_story_plans.json",
        ),
    )
    def test_all_e01_story_plan_fixtures_load_with_deny_by_default(self, plan_file: str) -> None:
        """Toàn bộ `StoryPlan` của E01 phải nạp hợp lệ và giữ `allow_tactical_replan=False`."""
        full_path = _MODULE_ROOT / plan_file
        raw: dict[str, Any] = json.loads(full_path.read_text(encoding="utf-8"))
        plans_map: dict[str, Any] = raw["plans"]
        assert len(plans_map) >= 1

        for key, plan_dict in plans_map.items():
            assert "replan_policy" not in plan_dict, f"{plan_file}:{key} không được chứa trường E04."
            plan = StoryPlan.model_validate(plan_dict)
            assert plan.replan_policy == ReplanFlexibilityPolicy()
            assert plan.replan_policy.allow_tactical_replan is False
            assert plan.replan_policy.max_replans_per_turn == 0
            assert plan.replan_policy.effective_max_replans(2) == 0

            # Bảo toàn 100% giá trị trường E01 đã khai báo khi round-trip qua JSON.
            dumped = json.loads(plan.model_dump_json())
            assert StoryPlan.model_validate(dumped) == plan
            for legacy_key, legacy_val in plan_dict.items():
                if legacy_key == "approved_at":
                    assert datetime.fromisoformat(dumped[legacy_key]) == datetime.fromisoformat(legacy_val)
                elif legacy_key == "arcs":
                    assert len(dumped["arcs"]) == len(legacy_val)
                    for dumped_arc, legacy_arc in zip(dumped["arcs"], legacy_val, strict=True):
                        for arc_k, arc_v in legacy_arc.items():
                            if arc_k == "topics":
                                assert len(dumped_arc["topics"]) == len(arc_v)
                                for dumped_t, legacy_t in zip(dumped_arc["topics"], arc_v, strict=True):
                                    for t_k, t_v in legacy_t.items():
                                        assert dumped_t[t_k] == t_v
                            else:
                                assert dumped_arc[arc_k] == arc_v
                else:
                    assert dumped[legacy_key] == legacy_val

    def test_inline_legacy_e01_jsonl_and_state_load_without_telemetry_fabrication(self) -> None:
        """Bản ghi JSONL và state kiểu E01 không bị điền giả `0.0`, `False` hay `INITIAL_DRAFT`."""
        raw_call_json = json.dumps(
            {
                "call_index": 0,
                "turn_id": "turn-plan-e01-0000",
                "request_id": None,
                "provider_name": "gemini",
                "model_id": "gemini-3.5-flash-lite",
                "tier": "formal_experiment",
                "latency_ms": 5640.765599906445,
                "is_simulated_metric": False,
                "input_tokens": None,
                "output_tokens": None,
                "thinking_tokens": None,
                "token_usage_source": "UNAVAILABLE",
                "finish_reason": "provider_error",
                "raw_response_valid": False,
                "is_wasted": True,
                "error_type": "INVALID_OR_FAILED_CALL",
                "error_message": None,
            }
        )
        call_rec = ProviderCallRecord.model_validate_json(raw_call_json)
        assert call_rec.call_seq_id is None
        assert call_rec.pacing_sleep_ms is None
        assert call_rec.provider_call_excluding_pacing_ms is None
        assert call_rec.is_injected_fault is None
        assert call_rec.is_actual_http_request is None
        assert call_rec.late_result_discarded is None
        assert call_rec.call_role == CallRole.UNKNOWN

        raw_trace_json = json.dumps(
            {
                "turn_index": 0,
                "turn_id": "turn-plan-e01-0000",
                "method": "langgraph_structured_story",
                "active_sku_id": "SKU-HONEY-01",
                "selected_arc_id": "arc-01",
                "selected_topic_id": "topic-01",
                "node_trace": ["load_context", "plan_chunk", "draft_chunk", "safe_fallback", "finalize_candidate"],
                "turn_outcome": "FALLBACK_PREAPPROVED",
                "retries_used": 0,
                "max_retries": 2,
                "used_fallback": True,
                "should_terminate": False,
                "termination_reason": None,
                "non_retryable_failure": "ProviderTransportError: HTTP 503",
                "invocation_latency_ms": 5659.3,
                "draft_attempts": [],
                "repetition_checks": [],
                "p05_decisions": [],
                "proposed_topic_ids": [],
                "verified_topic_ids": [],
                "covered_claim_ids": [],
                "candidate_id": "fb-01",
                "chunk_id": None,
            }
        )
        trace_rec = GraphTraceRecord.model_validate_json(raw_trace_json)
        assert trace_rec.graph_execution_latency_ms is None
        assert trace_rec.invocation_compute_latency_ms is None
        assert trace_rec.retry_rewrite_replan_overhead_ms is None
        assert trace_rec.transient_retries_used is None
        assert trace_rec.replans_used is None
        assert trace_rec.logical_calls_used is None
        assert trace_rec.degradation_type is None
        assert trace_rec.verification_provenance is None

        # Kiểm tra AgentState và AgentTurnResult thiếu các trường E04 vẫn nạp và giữ mặc định an toàn.
        sample_plan_data = json.loads(
            (_MODULE_ROOT / "data/story_plans/e01_story_plans.json").read_text(encoding="utf-8")
        )["plans"]["product_education_10m"]
        plan = StoryPlan.model_validate(sample_plan_data)
        first_arc = plan.arcs[0]
        first_topic = first_arc.topics[0]
        cp = StoryCheckpoint(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            session_epoch=1,
            plan_id=plan.plan_id,
            plan_revision=plan.plan_revision,
            active_sku_id=plan.pinned_sku_ids[0],
            current_arc_id=first_arc.arc_id,
            next_topic_id=first_topic.topic_id,
        )
        state = AgentState(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            session_epoch=1,
            active_sku_id=plan.pinned_sku_ids[0],
            story_plan=plan,
            story_checkpoint=cp,
        )
        assert state.blocked_topics_snapshot is None
        assert state.turn_budget is None
        assert state.advisory_proposals == ()
        assert state.degradation_signals == ()

        turn_res = AgentTurnResult(final_state=state, should_terminate=False)
        assert turn_res.graph_execution_latency_ms is None
        assert turn_res.blocked_topic_delta is None

        tel = ProviderTelemetry(
            provider_name="mock",
            model_id="mock-e01",
            tier=ProviderTier.UNIT_TEST,
            latency_ms=12.5,
            is_simulated_metric=True,
            token_usage_source=TokenUsageSource.SIMULATED,
            finish_reason="STOP",
            raw_response_valid=True,
        )
        assert tel.pacing_sleep_ms is None
        assert tel.call_role == CallRole.UNKNOWN

        ev = RunEvidence(manifest={"run_id": "e01-inline"}, story_plan=plan)
        assert ev.wall_clock_elapsed_ms is None
        assert ev.partial_measured_tokens is None

    def test_existing_formal_e01_run_artifacts_load_without_fabrication(self) -> None:
        """Giải tuần tự hóa các thư mục chạy `P06-E01` thực tế (nếu hiện diện trong `runs/`)."""
        formal_root = _MODULE_ROOT / "runs" / "P06-E01" / "formal_benchmark_v1"
        if not formal_root.is_dir():
            return

        run_dirs = [
            manifest_path.parent
            for manifest_path in sorted(formal_root.rglob("manifest.json"))
            if (manifest_path.parent / "story_plan.json").is_file()
        ]
        assert len(run_dirs) >= 1
        for run_dir in run_dirs:
            evidence = load_run_evidence(run_dir)
            assert evidence.story_plan.replan_policy.allow_tactical_replan is False
            assert evidence.wall_clock_elapsed_ms is None
            assert evidence.partial_measured_tokens is None
            for call in evidence.provider_calls:
                assert call.pacing_sleep_ms is None
                assert call.is_injected_fault is None
                assert call.is_actual_http_request is None
                assert call.late_result_discarded is None
                assert call.call_role == CallRole.UNKNOWN
            for trace in evidence.graph_traces:
                assert trace.graph_execution_latency_ms is None
                assert trace.degradation_type is None
                assert trace.verification_provenance is None

    def test_p05_module_boundary_remains_intact(self) -> None:
        """Xác nhận ranh giới module `knowledge-verification/` (`P05`) không bị thay đổi hay phụ thuộc ngược."""
        p05_dir = _MODULE_ROOT.parent / "knowledge-verification"
        assert (p05_dir / "schemas.py").is_file()
        assert (p05_dir / "publication_gate.py").is_file()
        p05_gate_src = (p05_dir / "publication_gate.py").read_text(encoding="utf-8")
        assert "p06.schemas.resilience" not in p05_gate_src
