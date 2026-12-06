"""Kiểm thử cô lập chế độ lịch sử B0 và tương đương mã băm `CP13` (`GA-T06-08`, Workstream B5).

1. File này giải quyết vấn đề gì?
   Xác minh chế độ mặc định `RuntimeExecutionMode.B0` bảo toàn nguyên vẹn luồng E01 `8-node`,
   bản chụp `config.yaml`/`manifest.json`, và mã băm `story_plan_sha256` chuẩn `CP13`
   (`d2b9d1cc76b0d794900247e23951b8327a2e50d7`), đồng thời từ chối fail-closed nếu cấu hình E04
   bị rò rỉ vào `B0` hoặc bật chế độ E04 cho baseline `SCRIPT_FIRST_*`.
2. Trách nhiệm chính của module là gì?
   - Kiểm tra đối khớp SHA-256 chuẩn `CP13` cho `StoryPlan` ở chế độ `B0` (loại `replan_policy`).
   - Kiểm tra độ nhạy mã băm `E04` (`B1`/`C1`/`C2`/`C1_ablation`) khi thay đổi `replan_policy`.
   - Kiểm tra fail-closed khi `B0` nhận `replan_policy` khác mặc định hoặc trường config E04.
   - Kiểm tra cô lập hoàn toàn `B0` khỏi `_run_e04_langgraph_loop`, giữ `None` toàn bộ trường
     telemetry/provenance/overhead E04 trên `GraphTraceRecord` và `RunEvidence`.
3. Module này liên kết với các thành phần nào?
   Kiểm thử `p06.runner.config`, `p06.runner.manifest`, `p06.runner.session_runner`,
   `p06.adapters.trusted_evidence_bridge`, và `p06.schemas.resilience`.
4. Input và output chính là gì?
   Input là `StoryPlan` E01 thực từ `e01_story_plans.json` và cấu hình offline `MockLLMProvider`;
   Output là khẳng định tất định 100% offline dưới `.pytest_cache/`.
5. Có những constraints hoặc invariants quan trọng nào?
   - Tuyệt đối không sửa `schemas/*`, `e01_story_plans.json`, hay module `E01` lịch sử.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

import p06.runner.session_runner as session_runner_mod
from p06.adapters.trusted_evidence_bridge import compute_full_e04_story_plan_sha256
from p06.runner.config import (
    DEFAULT_MOCK_MODEL_CONFIG_PATH,
    ExperimentMethod,
    RunTerminationReason,
    RuntimeExecutionMode,
    SessionAbortThresholds,
    load_e01_story_plan,
    load_experiment_run_config,
)
from p06.runner.manifest import compute_story_plan_sha256
from p06.runner.session_runner import run_experiment
from p06.schemas.resilience import ReplanFlexibilityPolicy, TurnBudgetConfig
from p06.schemas.story import StoryPlan

MODULE_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def tmp_path() -> Iterator[Path]:
    """Tạo thư mục tạm sạch dưới `.pytest_cache/` tương thích Windows sandbox."""
    base = MODULE_ROOT / ".pytest_cache" / f"int_e04_b0_{uuid.uuid4().hex[:8]}"
    base.mkdir(parents=True, exist_ok=True)
    try:
        yield base
    finally:
        shutil.rmtree(base, ignore_errors=True)


def _canonical_cp13_hash_from_disk(plan: StoryPlan) -> str:
    """Tính SHA-256 đúng thuật toán CP13 (`d2b9d1cc76b0d794900247e23951b8327a2e50d7`) khi chưa có `replan_policy`."""
    dumped = plan.model_dump(mode="json")
    dumped.pop("replan_policy", None)
    canonical = json.dumps(
        dumped,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def test_cp13_exact_story_plan_sha256_parity_and_e04_policy_sensitivity(tmp_path: Path) -> None:
    """Kiểm chứng `story_plan_sha256` ở B0 khớp từng byte CP13 và E04 nhạy với `replan_policy`."""
    plan, _, _ = load_e01_story_plan("product_education_10m")
    expected_cp13_hash = _canonical_cp13_hash_from_disk(plan)

    assert (
        compute_story_plan_sha256(plan, execution_mode=RuntimeExecutionMode.B0)
        == expected_cp13_hash
    )

    e04_default_hash = compute_story_plan_sha256(plan, execution_mode=RuntimeExecutionMode.C1)
    assert e04_default_hash == compute_full_e04_story_plan_sha256(plan)

    custom_policy = ReplanFlexibilityPolicy(
        allow_tactical_replan=True,
        allow_reorder_within_arc=True,
        max_replans_per_turn=2,
    )
    modified_plan = plan.model_copy(update={"replan_policy": custom_policy})
    for mode in (
        RuntimeExecutionMode.B1,
        RuntimeExecutionMode.C1,
        RuntimeExecutionMode.C2,
        RuntimeExecutionMode.C1_ABLATION,
    ):
        mode_hash = compute_story_plan_sha256(modified_plan, execution_mode=mode)
        assert mode_hash == compute_full_e04_story_plan_sha256(modified_plan)
        assert mode_hash != e04_default_hash

    cfg_b0 = load_experiment_run_config(
        scenario="product_education_10m",
        method=ExperimentMethod.LANGGRAPH,
        provider="mock",
        model_config_path=DEFAULT_MOCK_MODEL_CONFIG_PATH,
        output_dir=tmp_path / "b0_runs",
        max_turns=6,
    )
    res_b0 = run_experiment(cfg_b0, story_plan=plan)
    assert res_b0.manifest["story_plan_sha256"] == expected_cp13_hash


def test_b0_fail_closed_on_e04_config_or_replan_policy(tmp_path: Path) -> None:
    """Chế độ B0 từ chối fail-closed config E04 hoặc `replan_policy` khác mặc định; E04 từ chối baseline."""
    with pytest.raises(ValueError, match="Chế độ lịch sử B0"):
        load_experiment_run_config(
            scenario="product_education_10m",
            method=ExperimentMethod.LANGGRAPH,
            provider="mock",
            model_config_path=DEFAULT_MOCK_MODEL_CONFIG_PATH,
            output_dir=tmp_path / "bad_budget",
            execution_mode=RuntimeExecutionMode.B0,
            turn_budget_config=TurnBudgetConfig.c1_research_default(),
        )

    with pytest.raises(ValueError, match="Chế độ lịch sử B0"):
        load_experiment_run_config(
            scenario="product_education_10m",
            method=ExperimentMethod.LANGGRAPH,
            provider="mock",
            model_config_path=DEFAULT_MOCK_MODEL_CONFIG_PATH,
            output_dir=tmp_path / "bad_aborts",
            execution_mode=RuntimeExecutionMode.B0,
            session_abort_thresholds=SessionAbortThresholds(),
        )

    with pytest.raises(ValueError, match="Chế độ lịch sử B0"):
        load_experiment_run_config(
            scenario="product_education_10m",
            method=ExperimentMethod.LANGGRAPH,
            provider="mock",
            model_config_path=DEFAULT_MOCK_MODEL_CONFIG_PATH,
            output_dir=tmp_path / "bad_http",
            execution_mode=RuntimeExecutionMode.B0,
            session_max_http_requests=5,
        )

    with pytest.raises(ValueError, match="Chế độ E04"):
        load_experiment_run_config(
            scenario="product_education_10m",
            method=ExperimentMethod.SCRIPT_FIRST_DETERMINISTIC,
            provider="mock",
            model_config_path=DEFAULT_MOCK_MODEL_CONFIG_PATH,
            output_dir=tmp_path / "bad_method",
            execution_mode=RuntimeExecutionMode.C1,
        )

    plan, _, _ = load_e01_story_plan("product_education_10m")
    non_default_plan = plan.model_copy(
        update={
            "replan_policy": ReplanFlexibilityPolicy(
                allow_tactical_replan=True,
                allow_reorder_within_arc=True,
                max_replans_per_turn=1,
            )
        }
    )
    with pytest.raises(ValueError, match="B0"):
        compute_story_plan_sha256(non_default_plan, execution_mode=RuntimeExecutionMode.B0)

    cfg_b0 = load_experiment_run_config(
        scenario="product_education_10m",
        method=ExperimentMethod.LANGGRAPH,
        provider="mock",
        model_config_path=DEFAULT_MOCK_MODEL_CONFIG_PATH,
        output_dir=tmp_path / "b0_reject_plan",
    )
    with pytest.raises(ValueError, match="B0"):
        run_experiment(cfg_b0, story_plan=non_default_plan)


def test_b0_execution_isolation_and_legacy_artifact_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Chế độ B0 tuyệt đối không chạm đường chạy E04 và giữ `None` mọi trường E04 mới."""
    def _forbid_e04(*args: object, **kwargs: object) -> object:
        raise AssertionError("_run_e04_langgraph_loop tuyệt đối không được gọi trong chế độ B0.")

    monkeypatch.setattr(session_runner_mod, "_run_e04_langgraph_loop", _forbid_e04)

    cfg_b0 = load_experiment_run_config(
        scenario="product_education_10m",
        method=ExperimentMethod.LANGGRAPH,
        provider="mock",
        model_config_path=DEFAULT_MOCK_MODEL_CONFIG_PATH,
        output_dir=tmp_path / "b0_iso",
        max_turns=8,
    )
    assert cfg_b0.execution_mode == RuntimeExecutionMode.B0
    assert cfg_b0.turn_budget_config is None
    assert cfg_b0.session_abort_thresholds is None

    res = run_experiment(cfg_b0)
    assert res.termination_reason in {
        RunTerminationReason.EARLY_COMPLETION,
        RunTerminationReason.MAX_TURNS_REACHED,
    }
    assert "execution_mode" not in res.manifest
    assert "session_abort_summary" not in res.manifest

    cfg_yaml = yaml.safe_load((res.run_dir / "config.yaml").read_text(encoding="utf-8"))
    assert "execution_mode" not in cfg_yaml
    assert "turn_budget_config" not in cfg_yaml
    assert "session_abort_thresholds" not in cfg_yaml
    assert "session_max_http_requests" not in cfg_yaml

    assert res.evidence.wall_clock_elapsed_ms is None
    assert res.evidence.retry_rewrite_replan_overhead_ms is None
    assert res.evidence.partial_measured_tokens is None
    assert res.evidence.graph_traces
    for trace in res.evidence.graph_traces:
        assert trace.graph_execution_latency_ms is None
        assert trace.invocation_compute_latency_ms is None
        assert trace.retry_rewrite_replan_overhead_ms is None
        assert trace.transient_retries_used is None
        assert trace.replans_used is None
        assert trace.logical_calls_used is None
        assert trace.degradation_type is None
        assert trace.verification_provenance is None
