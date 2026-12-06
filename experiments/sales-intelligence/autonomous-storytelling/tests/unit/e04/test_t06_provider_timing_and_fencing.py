"""Kiểm thử đơn vị cho timing provider, fencing, worker pool và tương thích E04 (`E04-T06`).

1. File này giải quyết vấn đề gì?
   Xác minh toàn bộ hợp đồng `CR-T06-03` cộng thêm trên `base.py`, `gemini_provider.py`,
   `ollama_provider.py`, `mock_provider.py`, `factory.py` và bộ thực thi cô lập luồng
   `E04ProviderCallExecutor` / `WorkerPoolBudget` (`LF-*`, Provider Compatibility).
2. Trách nhiệm chính của module là gì?
   - Kiểm tra parity tuần tự hóa `GenerationRequest` (`GA-T06-08`) và fail-closed mặc định
     của `LLMProvider.provider_capabilities()` / `generate_structured_e04()`.
   - Kiểm tra `TransportFence` tuyến tính hóa tranh chấp dưới `threading.Barrier` và
     `ProviderExecutionControl.sleep_respecting_fence()`.
   - Kiểm tra `GeminiRestClient.generate_json_e04()` không giữ `_state_lock` khi ngủ/HTTP,
     cấm `max_http_retries != 0`, đo chính xác `pacing_sleep_ms`, bảo toàn `pacing_sleep_ms` +
     `DISPATCHED_CONFIRMED` trên mọi nhánh lỗi HTTP, và không tăng `_requests_attempted` khi bị fence.
   - Kiểm tra `OllamaLocalProvider` và `MockLLMProvider` giữ nguyên B0, hỗ trợ đầy đủ E04.
   - Kiểm tra `E04ProviderCallExecutor` + `WorkerPoolBudget` cô lập hung worker bằng
     `threading.Event` (có `finally: release.set()` dọn sạch), không reset `unresolved_hung_workers`
     khi `close()`, và đối soát trễ đúng 1 lần trong `done_callback`.
3. Module này liên kết với các thành phần nào?
   Kiểm thử `p06.providers.*`, `p06.agent.e04.budget_manager`, và `p06.agent.e04.provider_executor`.
4. Input và output chính là gì?
   Input là fake clock/sleep, `httpx.MockTransport`, blocking `threading.Event` và cấu hình YAML;
   Output là kết quả `pytest` tất định 100%, không gọi mạng thật, dọn sạch toàn bộ worker threads.
5. Có những constraints hoặc invariants quan trọng nào?
   Mọi luồng chặn bằng `threading.Event` bắt buộc dùng `try ... finally: release.set()` để
   không bao giờ treo pytest khi có assertion thất bại.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import BaseModel, ConfigDict, ValidationError

from p06.agent.e04.budget_manager import (
    SessionBudgetConfig,
    SessionBudgetCoordinator,
    TurnBudgetManager,
)
from p06.agent.e04.provider_executor import (
    E04CallerTimeoutError,
    E04ExecutionRejectedError,
    E04ProviderCallExecutor,
    WorkerPoolBudget,
    get_or_create_provider_worker_pool,
)
from p06.providers.base import (
    GenerationRequest,
    GenerationResult,
    LLMProvider,
    ProviderAttemptFencedError,
    ProviderAuthError,
    ProviderCapabilities,
    ProviderConfigError,
    ProviderExecutionConfig,
    ProviderExecutionControl,
    ProviderRateLimitError,
    ProviderTelemetry,
    ProviderTier,
    ProviderTimeoutError,
    ProviderTransportError,
    TokenUsageSource,
    TransportDispatchState,
    TransportFence,
)
from p06.providers.factory import ProviderFactory
from p06.providers.gemini_provider import (
    GeminiAPIProvider,
    GeminiProviderConfig,
    GeminiRawResponse,
    GeminiRestClient,
)
from p06.providers.mock_provider import (
    MockBehavior,
    MockLLMProvider,
    MockResponseStep,
)
from p06.providers.ollama_provider import OllamaLocalProvider, OllamaProviderConfig
from p06.schemas.resilience import CallRole, TurnBudgetConfig

P06_ROOT = Path(__file__).resolve().parents[3]
MODELS_DIR = P06_ROOT / "configs" / "models"


class _DemoOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    sku_id: str
    pitch_text: str


class _FakeClock:
    def __init__(self, initial: float = 10.0) -> None:
        self._now = initial

    def __call__(self) -> float:
        return self._now

    def advance(self, sec: float) -> None:
        self._now += sec

    def sleep(self, sec: float) -> None:
        if sec > 0.0:
            self._now += sec


def _make_request(request_id: str = "req-e04-1") -> GenerationRequest:
    return GenerationRequest(
        request_id=request_id,
        system_prompt="Hệ thống kể chuyện trung thực.",
        user_prompt="Giới thiệu mật ong hoa cà phê.",
        prompt_version="v0.2",
        data_classification="SYNTHETIC",
    )


def _make_exec_config(
    *,
    timeout_sec: float = 5.0,
    attempt_id: str = "att-001",
    call_seq_id: int = 0,
    call_role: CallRole = CallRole.INITIAL_DRAFT,
) -> ProviderExecutionConfig:
    return ProviderExecutionConfig(
        timeout_sec=timeout_sec,
        attempt_id=attempt_id,
        call_seq_id=call_seq_id,
        call_role=call_role,
    )


# ---------------------------------------------------------------------------
# 1. Base Contracts, GA-T06-08 Parity & TransportFence
# ---------------------------------------------------------------------------


def test_generation_request_legacy_serialization_parity_and_execution_config_guards() -> None:
    """`GenerationRequest.model_dump()` giữ nguyên cấu trúc E01; `ProviderExecutionConfig` từ chối `UNKNOWN`."""
    req = _make_request()
    dumped = req.model_dump()
    assert set(dumped.keys()) == {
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

    with pytest.raises(ValidationError):
        ProviderExecutionConfig(
            timeout_sec=2.0,
            attempt_id="att-bad",
            call_seq_id=0,
            call_role=CallRole.UNKNOWN,
        )

    with pytest.raises(ValidationError):
        ProviderExecutionConfig(
            timeout_sec=2.0,
            attempt_id="att-bad",
            call_seq_id=0,
            call_role=CallRole.INITIAL_DRAFT,
            e04_opt_in=False,  # type: ignore[arg-type]
        )


def test_base_llm_provider_conservative_defaults_and_fail_closed_e04() -> None:
    """Provider không ghi đè mặc định `uses_http=True`, `supports_e04_execution=False` và ném lỗi."""

    class _LegacyCustomProvider(LLMProvider):
        @property
        def provider_name(self) -> str:
            return "legacy_custom"

        @property
        def model_id(self) -> str:
            return "custom-1"

        @property
        def tier(self) -> ProviderTier:
            return ProviderTier.FORMAL_EXPERIMENT

        def generate_structured(
            self,
            request: GenerationRequest,
            output_schema: type[_DemoOutput],  # type: ignore[override]
        ) -> GenerationResult[_DemoOutput]:
            raise AssertionError("Không gọi tới trong test này.")

    legacy = _LegacyCustomProvider()
    caps = legacy.provider_capabilities()
    assert caps.uses_http is True
    assert caps.supports_e04_execution is False
    assert legacy.estimate_projected_pacing_sec() is None

    with pytest.raises(ProviderConfigError, match="PROVIDER_E04_EXECUTION_UNSUPPORTED"):
        legacy.generate_structured_e04(
            _make_request(),
            _DemoOutput,
            execution_config=_make_exec_config(),
            execution_control=ProviderExecutionControl(),
        )


def test_transport_fence_linearizes_concurrent_race_and_sleep_respects_fence() -> None:
    """`TransportFence` tuyến tính hóa tranh chấp: chỉ 1 bên thắng giữa `try_fence_before_dispatch` và `try_commit_dispatch`."""
    for _ in range(25):
        fence = TransportFence()
        barrier = threading.Barrier(2)
        results: dict[str, bool] = {}

        def do_fence() -> None:
            barrier.wait(timeout=3.0)
            results["fenced_before"] = fence.try_fence_before_dispatch()

        def do_commit() -> None:
            barrier.wait(timeout=3.0)
            results["committed"] = fence.try_commit_dispatch()

        t1 = threading.Thread(target=do_fence)
        t2 = threading.Thread(target=do_commit)
        t1.start()
        t2.start()
        t1.join(timeout=3.0)
        t2.join(timeout=3.0)
        assert not t1.is_alive() and not t2.is_alive()

        # Đúng một trong hai thắng: hoặc fence trước dispatch (NOT_DISPATCHED_CONFIRMED), hoặc commit trước fence (DISPATCHED_CONFIRMED).
        assert results["fenced_before"] != results["committed"]
        if results["committed"]:
            assert fence.dispatch_state == TransportDispatchState.DISPATCHED_CONFIRMED
        else:
            assert fence.dispatch_state == TransportDispatchState.NOT_DISPATCHED_CONFIRMED

    # ProviderExecutionControl.sleep_respecting_fence phát hiện fence xảy ra trong lúc sleep.
    fence2 = TransportFence()
    ctrl = ProviderExecutionControl(
        fence=fence2,
        sleep_fn=lambda _: fence2.try_fence_before_dispatch(),  # type: ignore[arg-type, return-value]
    )
    assert ctrl.sleep_respecting_fence(0.5) is False


# ---------------------------------------------------------------------------
# 2. Gemini, Ollama, Mock & Factory E04 Extensions (CR-T06-03)
# ---------------------------------------------------------------------------


def test_gemini_e04_unlocks_during_pacing_and_http_enforces_zero_retries_and_preserves_error_telemetry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`GeminiRestClient.generate_json_e04` giải phóng `_state_lock` khi sleep/HTTP và giữ nguyên `pacing_sleep_ms` trên mọi lỗi."""
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-key-e04")

    # 1. Cấm max_http_retries != 0 cho E04 (cả trực tiếp lẫn qua factory e04_strict_retries=True).
    with pytest.raises(ProviderConfigError):
        ProviderFactory.from_yaml(
            MODELS_DIR / "gemini_flash.yaml",
            model_id="gemini-2.5-flash",
            allow_live_client=True,
            max_http_retries=1,
            e04_strict_retries=True,
        )

    bad_client = GeminiRestClient(max_http_retries=1)
    bad_provider = GeminiAPIProvider(
        GeminiProviderConfig(model_id="gemini-2.5-flash", min_request_interval_sec=0.0),
        client=bad_client,
    )
    assert bad_provider.provider_capabilities().max_http_retries_enforced_zero is False
    with pytest.raises(ProviderConfigError):
        bad_provider.generate_structured_e04(
            _make_request(),
            _DemoOutput,
            execution_config=_make_exec_config(),
            execution_control=ProviderExecutionControl(),
        )

    # 2. Kiểm chứng không giữ _state_lock trong lúc sleep và trong lúc gọi HTTP.
    clock = _FakeClock(initial=10.0)
    lock_free_during_sleep: list[bool] = []
    lock_free_during_http: list[bool] = []
    mode = {"status": 200}

    def check_lock_from_other_thread(client_ref: GeminiRestClient) -> bool:
        acquired = [False]

        def probe() -> None:
            ok = client_ref._state_lock.acquire(blocking=False)  # noqa: SLF001
            if ok:
                acquired[0] = True
                client_ref._state_lock.release()  # noqa: SLF001

        th = threading.Thread(target=probe)
        th.start()
        th.join(timeout=2.0)
        return acquired[0]

    def handler(request: httpx.Request) -> httpx.Response:
        lock_free_during_http.append(check_lock_from_other_thread(rest_client))
        if mode["status"] == "timeout":
            raise httpx.ReadTimeout("sim timeout", request=request)
        if mode["status"] == 429:
            return httpx.Response(429, text="rate limited")
        if mode["status"] == 401:
            return httpx.Response(401, text="unauthorized")
        if mode["status"] == 404:
            return httpx.Response(404, text="not found")
        if mode["status"] == 500:
            return httpx.Response(500, text="server error")
        if mode["status"] == "bad_json":
            return httpx.Response(200, text="not-json")
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"text": '{"sku_id": "SKU-1", "pitch_text": "Mật ong chuẩn"}'}
                            ]
                        },
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {"promptTokenCount": 30, "candidatesTokenCount": 12},
            },
        )

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    rest_client = GeminiRestClient(
        min_request_interval_sec=6.0,
        max_http_retries=0,
        http_client=http_client,
    )
    provider = GeminiAPIProvider(
        GeminiProviderConfig(model_id="gemini-2.5-flash", min_request_interval_sec=6.0),
        client=rest_client,
    )

    def fake_sleep(sec: float) -> None:
        lock_free_during_sleep.append(check_lock_from_other_thread(rest_client))
        clock.advance(sec)

    # Call #1: pacing_sleep_ms == 0.0
    res1 = provider.generate_structured_e04(
        _make_request("req-1"),
        _DemoOutput,
        execution_config=_make_exec_config(attempt_id="a1", call_seq_id=0),
        execution_control=ProviderExecutionControl(monotonic_clock=clock, sleep_fn=fake_sleep),
    )
    assert res1.telemetry.pacing_sleep_ms == 0.0
    assert res1.telemetry.is_actual_http_request is True
    assert res1.telemetry.is_injected_fault is False
    assert res1.telemetry.call_seq_id == 0
    assert res1.telemetry.call_role == CallRole.INITIAL_DRAFT
    assert lock_free_during_http == [True]

    # Advance 1.0s -> ước lượng projected pacing phải là ~5.0s.
    clock.advance(1.0)
    assert rest_client.estimate_projected_pacing_sec(now_monotonic=clock()) == pytest.approx(5.0)

    # Call #2 lỗi HTTP 500 sau khi đã pacing 5.0s -> phải giữ pacing_sleep_ms=5000.0 & DISPATCHED_CONFIRMED.
    mode["status"] = 500
    with pytest.raises(ProviderTransportError) as err_500:
        provider.generate_structured_e04(
            _make_request("req-2"),
            _DemoOutput,
            execution_config=_make_exec_config(
                attempt_id="a2", call_seq_id=1, call_role=CallRole.TRANSIENT_RETRY
            ),
            execution_control=ProviderExecutionControl(monotonic_clock=clock, sleep_fn=fake_sleep),
        )
    assert lock_free_during_sleep == [True]
    assert err_500.value.dispatch_state == TransportDispatchState.DISPATCHED_CONFIRMED
    assert err_500.value.telemetry is not None
    assert err_500.value.telemetry.pacing_sleep_ms == pytest.approx(5000.0)
    assert err_500.value.telemetry.is_actual_http_request is True
    assert err_500.value.telemetry.call_seq_id == 1
    assert err_500.value.telemetry.call_role == CallRole.TRANSIENT_RETRY

    # Kiểm tra các lỗi HTTP khác (401, 404, bad_json, timeout, 429) đều gắn DISPATCHED_CONFIRMED + telemetry đầy đủ.
    for err_mode, expected_cls in (
        (401, ProviderAuthError),
        (404, ProviderConfigError),
        ("bad_json", ProviderTransportError),
        ("timeout", ProviderTimeoutError),
        (429, ProviderRateLimitError),
    ):
        clock.advance(10.0)
        mode["status"] = err_mode
        with pytest.raises(expected_cls) as exc_e:
            provider.generate_structured_e04(
                _make_request(f"req-{err_mode}"),
                _DemoOutput,
                execution_config=_make_exec_config(attempt_id=f"att-{err_mode}", call_seq_id=2),
                execution_control=ProviderExecutionControl(monotonic_clock=clock, sleep_fn=fake_sleep),
            )
        assert exc_e.value.dispatch_state == TransportDispatchState.DISPATCHED_CONFIRMED
        assert exc_e.value.telemetry is not None
        assert exc_e.value.telemetry.is_actual_http_request is True
        assert exc_e.value.telemetry.pacing_sleep_ms == pytest.approx(0.0)


def test_gemini_e04_fenced_during_pacing_never_increments_requests_or_calls_http(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nếu bị fence trong lúc đang pacing sleep, KHÔNG tăng `requests_attempted` và KHÔNG gọi `httpx`."""
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-key-fence")
    http_calls = {"count": 0}

    def handler(_: httpx.Request) -> httpx.Response:
        http_calls["count"] += 1
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {"content": {"parts": [{"text": '{"sku_id": "SKU-1", "pitch_text": "OK"}'}]}}
                ]
            },
        )

    rest = GeminiRestClient(
        min_request_interval_sec=6.0,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    provider = GeminiAPIProvider(
        GeminiProviderConfig(model_id="gemini-2.5-flash", min_request_interval_sec=6.0),
        client=rest,
    )
    clock = _FakeClock(initial=0.0)
    provider.generate_structured_e04(
        _make_request("req-1"),
        _DemoOutput,
        execution_config=_make_exec_config(attempt_id="a1", call_seq_id=0),
        execution_control=ProviderExecutionControl(monotonic_clock=clock, sleep_fn=clock.sleep),
    )
    assert rest.requests_attempted == 1
    assert http_calls["count"] == 1

    # Call #2: bị fence ngay trong lúc sleep pacing -> không tăng requests_attempted và không gọi HTTP.
    fence2 = TransportFence()

    def sleep_and_fence(sec: float) -> None:
        clock.advance(sec)
        fence2.try_fence_before_dispatch()

    with pytest.raises(ProviderAttemptFencedError) as exc_fenced:
        provider.generate_structured_e04(
            _make_request("req-2"),
            _DemoOutput,
            execution_config=_make_exec_config(attempt_id="a2", call_seq_id=1),
            execution_control=ProviderExecutionControl(
                fence=fence2,
                monotonic_clock=clock,
                sleep_fn=sleep_and_fence,
            ),
        )
    assert rest.requests_attempted == 1
    assert http_calls["count"] == 1
    assert exc_fenced.value.dispatch_state == TransportDispatchState.NOT_DISPATCHED_CONFIRMED
    assert exc_fenced.value.telemetry is not None
    assert exc_fenced.value.telemetry.is_actual_http_request is False
    assert exc_fenced.value.telemetry.pacing_sleep_ms == pytest.approx(6000.0)
    assert exc_fenced.value.telemetry.late_result_discarded is True


def test_gemini_legacy_fake_client_fails_closed_in_e04(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fake client cũ chỉ có `generate_json` phải bị từ chối fail-closed khi gọi `generate_structured_e04`."""
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-key-legacy")

    class _LegacyFakeClient:
        def generate_json(self, *args: Any, **kwargs: Any) -> GeminiRawResponse:
            return GeminiRawResponse(raw_text='{"sku_id": "SKU-1", "pitch_text": "OK"}')

    provider = GeminiAPIProvider(
        GeminiProviderConfig(model_id="gemini-2.5-flash"),
        client=_LegacyFakeClient(),
    )
    assert provider.provider_capabilities().supports_e04_execution is False
    with pytest.raises(ProviderConfigError, match="PROVIDER_E04_EXECUTION_UNSUPPORTED"):
        provider.generate_structured_e04(
            _make_request(),
            _DemoOutput,
            execution_config=_make_exec_config(),
            execution_control=ProviderExecutionControl(),
        )


def test_ollama_e04_timeout_fencing_telemetry_and_b0_unchanged() -> None:
    """`OllamaLocalProvider` truyền per-call timeout, tôn trọng fence và giữ nguyên `generate_structured` B0."""
    seen_timeouts: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_timeouts.append(float(request.extensions.get("timeout", {}).get("read", 0.0)))
        return httpx.Response(
            200,
            json={
                "model": "qwen3:1.7b",
                "message": {"content": '{"sku_id": "SKU-1", "pitch_text": "Trà Shan Tuyết"}'},
                "done": True,
                "prompt_eval_count": 25,
                "eval_count": 10,
            },
        )

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = OllamaLocalProvider(
        OllamaProviderConfig(model_id="qwen3:1.7b", timeout_sec=60.0),
        http_client=http_client,
    )
    assert provider.provider_capabilities().supports_e04_execution is True
    assert provider.estimate_projected_pacing_sec() == 0.0

    # B0 vẫn giữ các trường E04 ở None / UNKNOWN.
    b0_res = provider.generate_structured(_make_request("b0"), _DemoOutput)
    assert b0_res.telemetry.pacing_sleep_ms is None
    assert b0_res.telemetry.is_actual_http_request is None
    assert b0_res.telemetry.call_role == CallRole.UNKNOWN

    # E04 truyền timeout=3.5s và điền đầy đủ telemetry.
    e04_res = provider.generate_structured_e04(
        _make_request("e04"),
        _DemoOutput,
        execution_config=_make_exec_config(timeout_sec=3.5, attempt_id="ol-1", call_seq_id=2),
        execution_control=ProviderExecutionControl(),
    )
    assert seen_timeouts[-1] == pytest.approx(3.5)
    assert e04_res.telemetry.pacing_sleep_ms == 0.0
    assert e04_res.telemetry.is_actual_http_request is True
    assert e04_res.telemetry.call_seq_id == 2
    assert e04_res.telemetry.call_role == CallRole.INITIAL_DRAFT

    # Nếu đã fence trước dispatch -> ProviderAttemptFencedError, không gọi HTTP.
    fence = TransportFence()
    fence.try_fence_before_dispatch()
    before_count = len(seen_timeouts)
    with pytest.raises(ProviderAttemptFencedError) as exc_fenced:
        provider.generate_structured_e04(
            _make_request("e04-fenced"),
            _DemoOutput,
            execution_config=_make_exec_config(attempt_id="ol-2"),
            execution_control=ProviderExecutionControl(fence=fence),
        )
    assert len(seen_timeouts) == before_count
    assert exc_fenced.value.dispatch_state == TransportDispatchState.NOT_DISPATCHED_CONFIRMED
    assert exc_fenced.value.telemetry is not None
    assert exc_fenced.value.telemetry.is_actual_http_request is False


def test_mock_provider_b0_preserved_and_e04_injected_fault_explicit() -> None:
    """`MockLLMProvider` giữ `is_injected_fault=None` khi chưa cấu hình và giữ nguyên B0."""
    provider = MockLLMProvider(
        response_sequence=[
            MockResponseStep(behavior=MockBehavior.PROVIDER_FAILURE),
            MockResponseStep(
                behavior=MockBehavior.TIMEOUT,
                is_injected_fault=True,
                latency_ms=3.0,
            ),
            MockResponseStep(
                behavior=MockBehavior.VALID_JSON,
                payload={"sku_id": "SKU-1", "pitch_text": "OK"},
                latency_ms=2.0,
            ),
        ]
    )
    assert provider.provider_capabilities().uses_http is False
    assert provider.provider_capabilities().supports_e04_execution is True
    assert provider.estimate_projected_pacing_sec() == 0.0

    # Step 1 via B0 -> telemetry giữ None / UNKNOWN.
    with pytest.raises(ProviderTransportError) as err_b0:
        provider.generate_structured(_make_request("m-b0"), _DemoOutput)
    assert err_b0.value.telemetry is not None
    assert err_b0.value.telemetry.is_injected_fault is None
    assert err_b0.value.telemetry.is_actual_http_request is None
    assert err_b0.value.telemetry.call_role == CallRole.UNKNOWN

    # Step 2 via E04 (injected fault = True).
    with pytest.raises(ProviderTimeoutError) as err_e04:
        provider.generate_structured_e04(
            _make_request("m-fault"),
            _DemoOutput,
            execution_config=_make_exec_config(call_seq_id=1, call_role=CallRole.BOUNDED_REWRITE),
            execution_control=ProviderExecutionControl(),
        )
    assert err_e04.value.telemetry is not None
    assert err_e04.value.telemetry.is_injected_fault is True
    assert err_e04.value.telemetry.is_actual_http_request is False
    assert err_e04.value.telemetry.pacing_sleep_ms == 0.0
    assert err_e04.value.telemetry.call_seq_id == 1

    # Step 3 via E04 (valid, is_injected_fault=None).
    ok_res = provider.generate_structured_e04(
        _make_request("m-ok"),
        _DemoOutput,
        execution_config=_make_exec_config(call_seq_id=2),
        execution_control=ProviderExecutionControl(),
    )
    assert ok_res.telemetry.is_injected_fault is None
    assert ok_res.telemetry.is_actual_http_request is False
    assert ok_res.telemetry.pacing_sleep_ms == 0.0

    # Fenced mock attempt -> ProviderAttemptFencedError.
    fence = TransportFence()
    fence.try_fence_before_dispatch()
    with pytest.raises(ProviderAttemptFencedError):
        provider.generate_structured_e04(
            _make_request("m-fenced"),
            _DemoOutput,
            execution_config=_make_exec_config(call_seq_id=3),
            execution_control=ProviderExecutionControl(fence=fence),
        )


# ---------------------------------------------------------------------------
# 3. E04ProviderCallExecutor & WorkerPoolBudget (LF-* & Hung Worker Fencing)
# ---------------------------------------------------------------------------


def test_executor_rejects_unsupported_provider_and_enforces_http_session_budget() -> None:
    """`E04ProviderCallExecutor` từ chối provider chưa hỗ trợ E04 và chặn khi hết HTTP quota phiên."""

    class _UnsupportedProvider(LLMProvider):
        @property
        def provider_name(self) -> str:
            return "unsupported"

        @property
        def model_id(self) -> str:
            return "u-1"

        @property
        def tier(self) -> ProviderTier:
            return ProviderTier.FORMAL_EXPERIMENT

        def generate_structured(self, request: GenerationRequest, output_schema: type[_DemoOutput]) -> GenerationResult[_DemoOutput]:  # type: ignore[override]
            raise AssertionError("Không được gọi.")

    coord = SessionBudgetCoordinator(
        SessionBudgetConfig(max_logical_calls=5, max_actual_http_requests=0)
    )
    mgr = TurnBudgetManager(TurnBudgetConfig.c1_research_default(), session_coordinator=coord)

    with E04ProviderCallExecutor(session_coordinator=coord) as executor:
        with pytest.raises(ProviderConfigError, match="PROVIDER_E04_EXECUTION_UNSUPPORTED"):
            executor.execute_call(
                provider=_UnsupportedProvider(),
                request=_make_request(),
                output_schema=_DemoOutput,
                budget_manager=mgr,
                call_role=CallRole.INITIAL_DRAFT,
            )
        assert mgr.state.logical_calls_used == 0

        # HTTP provider bị chặn ở session HTTP admission -> 0 logical calls committed.
        ollama = OllamaLocalProvider(OllamaProviderConfig(model_id="qwen3:1.7b"))
        with pytest.raises(E04ExecutionRejectedError) as exc_rej:
            executor.execute_call(
                provider=ollama,
                request=_make_request(),
                output_schema=_DemoOutput,
                budget_manager=mgr,
                call_role=CallRole.INITIAL_DRAFT,
            )
        assert exc_rej.value.reason_code == "SESSION_HTTP_BUDGET_EXHAUSTED"
        assert mgr.state.logical_calls_used == 0


def test_lf_hung_workers_shared_pool_budget_close_isolation_and_late_reconciliation() -> None:
    """Worker treo (`threading.Event`) bị cô lập, giữ `unresolved_hung_workers` qua `close()` và đổi instance, rồi đối soát trễ khi thoát."""
    started_1 = threading.Event()
    release_1 = threading.Event()
    started_2 = threading.Event()
    release_2 = threading.Event()
    late_done_1 = threading.Event()
    late_done_2 = threading.Event()

    class _BlockingHttpProvider(LLMProvider):
        def __init__(self, started_ev: threading.Event, release_ev: threading.Event, commit_before_block: bool) -> None:
            self._started = started_ev
            self._release = release_ev
            self._commit_before_block = commit_before_block

        @property
        def provider_name(self) -> str:
            return "blocking_http"

        @property
        def model_id(self) -> str:
            return "blocking-v1"

        @property
        def tier(self) -> ProviderTier:
            return ProviderTier.FORMAL_EXPERIMENT

        def provider_capabilities(self) -> ProviderCapabilities:
            return ProviderCapabilities(
                uses_http=True,
                supports_e04_execution=True,
                supports_per_call_timeout=True,
                supports_transport_fencing=True,
                supports_dispatch_observation=True,
                supports_pacing_telemetry=True,
                max_http_retries_enforced_zero=True,
            )

        def generate_structured(self, request: GenerationRequest, output_schema: type[_DemoOutput]) -> GenerationResult[_DemoOutput]:  # type: ignore[override]
            raise AssertionError("Không gọi.")

        def generate_structured_e04(
            self,
            request: GenerationRequest,
            output_schema: type[_DemoOutput],  # type: ignore[override]
            *,
            execution_config: ProviderExecutionConfig,
            execution_control: ProviderExecutionControl,
        ) -> GenerationResult[_DemoOutput]:
            if self._commit_before_block:
                if not execution_control.fence.try_commit_dispatch():
                    raise ProviderAttemptFencedError(
                        "fenced",
                        dispatch_state=TransportDispatchState.NOT_DISPATCHED_CONFIRMED,
                        attempt_id=execution_config.attempt_id,
                    )
                if execution_control.on_dispatch_committed is not None:
                    execution_control.on_dispatch_committed()
                self._started.set()
                self._release.wait(timeout=5.0)
                raise ProviderTimeoutError(
                    "late error",
                    dispatch_state=TransportDispatchState.DISPATCHED_CONFIRMED,
                    attempt_id=execution_config.attempt_id,
                )

            self._started.set()
            self._release.wait(timeout=5.0)
            if not execution_control.fence.try_commit_dispatch():
                raise ProviderAttemptFencedError(
                    "fenced after wake",
                    dispatch_state=TransportDispatchState.NOT_DISPATCHED_CONFIRMED,
                    attempt_id=execution_config.attempt_id,
                )
            raise ProviderTimeoutError(
                "late error",
                dispatch_state=TransportDispatchState.DISPATCHED_CONFIRMED,
                attempt_id=execution_config.attempt_id,
            )

    shared_pool = WorkerPoolBudget(max_total_outstanding_workers=2)
    coord = SessionBudgetCoordinator(
        SessionBudgetConfig(max_logical_calls=10, max_actual_http_requests=10)
    )
    turn_cfg = TurnBudgetConfig(
        max_rewrite_retries=0,
        max_transient_retries=0,
        max_replans=0,
        max_logical_calls=2,
        compute_deadline_sec=10.0,
        hard_wall_clock_deadline_sec=20.0,
        fallback_verification_reserve_sec=1.5,
        min_call_timeout_sec=0.05,
    )

    late_records: list[tuple[str, TransportDispatchState]] = []
    exec1 = E04ProviderCallExecutor(worker_pool_budget=shared_pool, session_coordinator=coord)
    exec2 = E04ProviderCallExecutor(worker_pool_budget=shared_pool, session_coordinator=coord)
    exec3 = E04ProviderCallExecutor(worker_pool_budget=shared_pool, session_coordinator=coord)

    try:
        # Hung worker #1: bị treo TRƯỚC khi dispatch -> fence chặn được -> NOT_DISPATCHED_CONFIRMED.
        mgr1 = TurnBudgetManager(turn_cfg, session_coordinator=coord, turn_id="turn-h1")
        with pytest.raises(E04CallerTimeoutError) as err1:
            exec1.execute_call(
                provider=_BlockingHttpProvider(started_1, release_1, commit_before_block=False),
                request=_make_request("r1"),
                output_schema=_DemoOutput,
                budget_manager=mgr1,
                call_role=CallRole.INITIAL_DRAFT,
                provider_timeout_sec=0.08,
                on_late_reconciliation=lambda st, _: (
                    late_records.append(("w1", st)),
                    late_done_1.set(),
                ),
            )
        assert started_1.is_set()
        assert err1.value.dispatch_state == TransportDispatchState.NOT_DISPATCHED_CONFIRMED
        assert shared_pool.unresolved_hung_workers == 1
        assert shared_pool.active_workers == 0
        assert coord.snapshot().actual_http_confirmed == 0

        # Đóng exec1 không được phép làm mất unresolved_hung_workers == 1.
        exec1.close()
        assert shared_pool.unresolved_hung_workers == 1

        # Hung worker #2 trên executor khác: đã commit dispatch trước khi treo -> DISPATCHED_CONFIRMED.
        mgr2 = TurnBudgetManager(turn_cfg, session_coordinator=coord, turn_id="turn-h2")
        with pytest.raises(E04CallerTimeoutError) as err2:
            exec2.execute_call(
                provider=_BlockingHttpProvider(started_2, release_2, commit_before_block=True),
                request=_make_request("r2"),
                output_schema=_DemoOutput,
                budget_manager=mgr2,
                call_role=CallRole.INITIAL_DRAFT,
                provider_timeout_sec=0.08,
                on_late_reconciliation=lambda st, _: (
                    late_records.append(("w2", st)),
                    late_done_2.set(),
                ),
            )
        assert started_2.is_set()
        assert err2.value.dispatch_state == TransportDispatchState.DISPATCHED_CONFIRMED
        assert shared_pool.unresolved_hung_workers == 2
        assert coord.snapshot().actual_http_confirmed == 1

        # Lượt #3 qua exec3 phải bị chặn ngay vì unresolved_hung_workers == max_total_outstanding_workers (2).
        mgr3 = TurnBudgetManager(turn_cfg, session_coordinator=coord, turn_id="turn-h3")
        with pytest.raises(E04ExecutionRejectedError) as err3:
            exec3.execute_call(
                provider=MockLLMProvider(
                    response_sequence=[
                        MockResponseStep(
                            behavior=MockBehavior.VALID_JSON,
                            payload={"sku_id": "SKU-1", "pitch_text": "OK"},
                        )
                    ]
                ),
                request=_make_request("r3"),
                output_schema=_DemoOutput,
                budget_manager=mgr3,
                call_role=CallRole.INITIAL_DRAFT,
            )
        assert err3.value.reason_code == "WORKER_POOL_BUDGET_EXHAUSTED"
        assert mgr3.state.logical_calls_used == 0
    finally:
        release_1.set()
        release_2.set()
        exec1.close()
        exec2.close()

    assert late_done_1.wait(timeout=3.0)
    assert late_done_2.wait(timeout=3.0)
    # Chờ nhẹ để finally trong callback kịp giảm unresolved_hung_workers về 0.
    deadline = time.monotonic() + 2.0
    while shared_pool.unresolved_hung_workers > 0 and time.monotonic() < deadline:
        time.sleep(0.01)

    assert shared_pool.unresolved_hung_workers == 0
    assert dict(late_records) == {
        "w1": TransportDispatchState.NOT_DISPATCHED_CONFIRMED,
        "w2": TransportDispatchState.DISPATCHED_CONFIRMED,
    }
    # Sau khi 2 worker treo giải phóng, actual_http_confirmed chỉ tăng đúng 1 lần (không double-count).
    assert coord.snapshot().actual_http_confirmed == 1

    # Bây giờ exec3 chạy thành công bình thường.
    mgr4 = TurnBudgetManager(turn_cfg, session_coordinator=coord, turn_id="turn-ok")
    res4 = exec3.execute_call(
        provider=MockLLMProvider(
            response_sequence=[
                MockResponseStep(
                    behavior=MockBehavior.VALID_JSON,
                    payload={"sku_id": "SKU-OK", "pitch_text": "Recovered pool"},
                )
            ]
        ),
        request=_make_request("r4"),
        output_schema=_DemoOutput,
        budget_manager=mgr4,
        call_role=CallRole.INITIAL_DRAFT,
    )
    assert res4.parsed_output.sku_id == "SKU-OK"
    exec3.close()


def test_lf_unknown_dispatch_observation_holds_conservative_http_quota_until_late_callback() -> None:
    """Provider không hỗ trợ `dispatch_observation` bị timeout trả `DISPATCH_UNKNOWN_FENCED`, giữ quota cho tới khi callback giải tỏa."""
    started = threading.Event()
    release = threading.Event()
    late_done = threading.Event()

    class _NoObservationHttpProvider(LLMProvider):
        @property
        def provider_name(self) -> str:
            return "opaque_http"

        @property
        def model_id(self) -> str:
            return "opaque-v1"

        @property
        def tier(self) -> ProviderTier:
            return ProviderTier.FORMAL_EXPERIMENT

        def provider_capabilities(self) -> ProviderCapabilities:
            return ProviderCapabilities(
                uses_http=True,
                supports_e04_execution=True,
                supports_per_call_timeout=True,
                supports_transport_fencing=False,
                supports_dispatch_observation=False,
                supports_pacing_telemetry=False,
                max_http_retries_enforced_zero=True,
            )

        def generate_structured(self, request: GenerationRequest, output_schema: type[_DemoOutput]) -> GenerationResult[_DemoOutput]:  # type: ignore[override]
            raise AssertionError("Không gọi.")

        def generate_structured_e04(
            self,
            request: GenerationRequest,
            output_schema: type[_DemoOutput],  # type: ignore[override]
            *,
            execution_config: ProviderExecutionConfig,
            execution_control: ProviderExecutionControl,
        ) -> GenerationResult[_DemoOutput]:
            started.set()
            release.wait(timeout=5.0)
            raise ProviderAttemptFencedError(
                "not dispatched",
                dispatch_state=TransportDispatchState.NOT_DISPATCHED_CONFIRMED,
                attempt_id=execution_config.attempt_id,
            )

    coord = SessionBudgetCoordinator(
        SessionBudgetConfig(max_logical_calls=5, max_actual_http_requests=1)
    )
    pool = WorkerPoolBudget(max_total_outstanding_workers=2)
    turn_cfg = TurnBudgetConfig(
        max_rewrite_retries=0,
        max_transient_retries=0,
        max_replans=0,
        max_logical_calls=2,
        compute_deadline_sec=10.0,
        hard_wall_clock_deadline_sec=20.0,
        fallback_verification_reserve_sec=1.5,
        min_call_timeout_sec=0.05,
    )
    mgr = TurnBudgetManager(turn_cfg, session_coordinator=coord, turn_id="turn-unk")

    with E04ProviderCallExecutor(
        worker_pool_budget=pool,
        session_coordinator=coord,
        allow_unobservable_http_providers=True,
    ) as executor:
        try:
            with pytest.raises(E04CallerTimeoutError) as err_unk:
                executor.execute_call(
                    provider=_NoObservationHttpProvider(),
                    request=_make_request("r-unk"),
                    output_schema=_DemoOutput,
                    budget_manager=mgr,
                    call_role=CallRole.INITIAL_DRAFT,
                    provider_timeout_sec=0.08,
                    on_late_reconciliation=lambda *_: late_done.set(),
                )
            assert started.is_set()
            assert err_unk.value.dispatch_state == TransportDispatchState.DISPATCH_UNKNOWN_FENCED
            assert coord.snapshot().http_unreconciled_unknown == 1
            assert not coord.check_admission(requires_http=True).admitted
        finally:
            release.set()

        assert late_done.wait(timeout=3.0)
        deadline = time.monotonic() + 2.0
        while pool.unresolved_hung_workers > 0 and time.monotonic() < deadline:
            time.sleep(0.01)

        # Late callback xác nhận NOT_DISPATCHED_CONFIRMED -> giải phóng quota HTTP bảo thủ.
        snap = coord.snapshot()
        assert snap.http_unreconciled_unknown == 0
        assert snap.actual_http_confirmed == 0
        assert coord.check_admission(requires_http=True).admitted


def test_opaque_http_provider_happy_late_and_error_quota_safety() -> None:
    """F-01 (`GA-T06-03`): HTTP provider không hỗ trợ dispatch observation tuyệt đối không tự giải phóng HTTP quota."""
    turn_cfg = TurnBudgetConfig(
        max_rewrite_retries=2,
        max_transient_retries=2,
        max_replans=0,
        max_logical_calls=4,
        compute_deadline_sec=10.0,
        hard_wall_clock_deadline_sec=20.0,
        fallback_verification_reserve_sec=1.5,
        min_call_timeout_sec=0.05,
    )

    class _OpaqueHttpProvider(LLMProvider):
        def __init__(
            self,
            *,
            mode: str,
            started: threading.Event | None = None,
            release: threading.Event | None = None,
        ) -> None:
            self._mode = mode
            self._started = started
            self._release = release

        @property
        def provider_name(self) -> str:
            return "opaque_http"

        @property
        def model_id(self) -> str:
            return "opaque-v1"

        @property
        def tier(self) -> ProviderTier:
            return ProviderTier.FORMAL_EXPERIMENT

        def provider_capabilities(self) -> ProviderCapabilities:
            return ProviderCapabilities(
                uses_http=True,
                supports_e04_execution=True,
                supports_per_call_timeout=False,
                supports_transport_fencing=False,
                supports_dispatch_observation=False,
                supports_pacing_telemetry=False,
                max_http_retries_enforced_zero=True,
            )

        def generate_structured(
            self,
            request: GenerationRequest,
            output_schema: type[_DemoOutput],  # type: ignore[override]
        ) -> GenerationResult[_DemoOutput]:
            raise NotImplementedError

        def generate_structured_e04(
            self,
            request: GenerationRequest,
            output_schema: type[_DemoOutput],  # type: ignore[override]
            *,
            execution_config: ProviderExecutionConfig,
            execution_control: ProviderExecutionControl,
        ) -> GenerationResult[_DemoOutput]:
            if self._mode == "happy":
                return GenerationResult(
                    parsed_output=_DemoOutput(sku_id="SKU-HONEY-01", pitch_text="ok"),
                    raw_text='{"sku_id":"SKU-HONEY-01","pitch_text":"ok"}',
                    telemetry=ProviderTelemetry(
                        provider_name="opaque_http",
                        model_id="opaque-v1",
                        tier=ProviderTier.FORMAL_EXPERIMENT,
                        latency_ms=5.0,
                        is_simulated_metric=False,
                        token_usage_source=TokenUsageSource.UNAVAILABLE,
                        finish_reason="stop",
                        raw_response_valid=True,
                        prompt_version=request.prompt_version,
                        call_role=execution_config.call_role,
                    ),
                )
            if self._mode == "late_success":
                assert self._started is not None and self._release is not None
                self._started.set()
                self._release.wait(timeout=5.0)
                return GenerationResult(
                    parsed_output=_DemoOutput(sku_id="SKU-HONEY-01", pitch_text="late-ok"),
                    raw_text='{"sku_id":"SKU-HONEY-01","pitch_text":"late-ok"}',
                    telemetry=ProviderTelemetry(
                        provider_name="opaque_http",
                        model_id="opaque-v1",
                        tier=ProviderTier.FORMAL_EXPERIMENT,
                        latency_ms=50.0,
                        is_simulated_metric=False,
                        token_usage_source=TokenUsageSource.UNAVAILABLE,
                        finish_reason="stop",
                        raw_response_valid=True,
                        prompt_version=request.prompt_version,
                        call_role=execution_config.call_role,
                    ),
                )
            raise ProviderTransportError(
                "opaque network error without dispatch_state",
                attempt_id=execution_config.attempt_id,
            )

    # 1. Mặc định fail-closed từ chối provider HTTP thiếu dispatch_observation (`GBI-T06-03`).
    coord_deny = SessionBudgetCoordinator(SessionBudgetConfig(max_logical_calls=3, max_actual_http_requests=1))
    mgr_deny = TurnBudgetManager(turn_cfg, session_coordinator=coord_deny, turn_id="t-opaque-deny")
    with E04ProviderCallExecutor(session_coordinator=coord_deny) as exe_deny:
        with pytest.raises(E04ExecutionRejectedError) as err_deny:
            exe_deny.execute_call(
                provider=_OpaqueHttpProvider(mode="happy"),
                request=_make_request("r-deny"),
                output_schema=_DemoOutput,
                budget_manager=mgr_deny,
                call_role=CallRole.INITIAL_DRAFT,
            )
    assert err_deny.value.reason_code == "UNSUPPORTED_E04_HTTP_PROVIDER"
    assert mgr_deny.state.logical_calls_used == 0
    assert coord_deny.snapshot().logical_calls_accounted == 0

    # 2. Khi bật allow_unobservable_http_providers=True, happy path VẪN giữ bảo thủ UNKNOWN (cấm tự bịa DISPATCHED_CONFIRMED).
    coord_ok = SessionBudgetCoordinator(SessionBudgetConfig(max_logical_calls=3, max_actual_http_requests=1))
    mgr_ok = TurnBudgetManager(turn_cfg, session_coordinator=coord_ok, turn_id="t-opaque-ok")
    with E04ProviderCallExecutor(
        session_coordinator=coord_ok,
        allow_unobservable_http_providers=True,
    ) as exe_ok:
        exe_ok.execute_call(
            provider=_OpaqueHttpProvider(mode="happy"),
            request=_make_request("r-ok"),
            output_schema=_DemoOutput,
            budget_manager=mgr_ok,
            call_role=CallRole.INITIAL_DRAFT,
        )
    assert coord_ok.snapshot().actual_http_confirmed == 0
    assert coord_ok.snapshot().http_unreconciled_unknown == 1
    assert not coord_ok.check_admission(requires_http=True).admitted

    # 3. Timeout -> completed normally late -> thiếu dispatch_committed vẫn giữ DISPATCH_UNKNOWN_FENCED (cấm bịa CONFIRMED / cấm release).
    started = threading.Event()
    release = threading.Event()
    late_done = threading.Event()
    coord_late = SessionBudgetCoordinator(SessionBudgetConfig(max_logical_calls=3, max_actual_http_requests=1))
    pool_late = WorkerPoolBudget(max_total_outstanding_workers=2)
    mgr_late = TurnBudgetManager(turn_cfg, session_coordinator=coord_late, turn_id="t-opaque-late")
    with E04ProviderCallExecutor(
        worker_pool_budget=pool_late,
        session_coordinator=coord_late,
        allow_unobservable_http_providers=True,
    ) as exe_late:
        try:
            with pytest.raises(E04CallerTimeoutError) as err_late:
                exe_late.execute_call(
                    provider=_OpaqueHttpProvider(mode="late_success", started=started, release=release),
                    request=_make_request("r-late"),
                    output_schema=_DemoOutput,
                    budget_manager=mgr_late,
                    call_role=CallRole.INITIAL_DRAFT,
                    provider_timeout_sec=0.06,
                    on_late_reconciliation=lambda *_: late_done.set(),
                )
            assert started.is_set()
            assert err_late.value.dispatch_state == TransportDispatchState.DISPATCH_UNKNOWN_FENCED
            assert coord_late.snapshot().http_unreconciled_unknown == 1
        finally:
            release.set()

        assert late_done.wait(timeout=3.0)
        deadline = time.monotonic() + 2.0
        while pool_late.unresolved_hung_workers > 0 and time.monotonic() < deadline:
            time.sleep(0.01)

        snap_late = coord_late.snapshot()
        assert snap_late.http_unreconciled_unknown == 1
        assert snap_late.actual_http_confirmed == 0
        assert not coord_late.check_admission(requires_http=True).admitted

    # 4. Non-timeout HTTP error thiếu dispatch_state -> giữ bảo thủ http_unreconciled_unknown == 1 (không release).
    coord_err = SessionBudgetCoordinator(SessionBudgetConfig(max_logical_calls=3, max_actual_http_requests=1))
    mgr_err = TurnBudgetManager(turn_cfg, session_coordinator=coord_err, turn_id="t-opaque-err")
    with E04ProviderCallExecutor(
        session_coordinator=coord_err,
        allow_unobservable_http_providers=True,
    ) as exe_err:
        with pytest.raises(ProviderTransportError):
            exe_err.execute_call(
                provider=_OpaqueHttpProvider(mode="error_no_state"),
                request=_make_request("r-err"),
                output_schema=_DemoOutput,
                budget_manager=mgr_err,
                call_role=CallRole.INITIAL_DRAFT,
            )
    assert coord_err.snapshot().http_unreconciled_unknown == 1
    assert not coord_err.check_admission(requires_http=True).admitted


def test_post_commit_submit_failure_reconciles_and_releases_slot() -> None:
    """`GBI-T06-02`: Lỗi `executor.submit()`, hủy hàng đợi trước worker và lỗi session commit tiêu thụ `0` logical call; lỗi provider sau commit vẫn tính `1`."""
    coord = SessionBudgetCoordinator(SessionBudgetConfig(max_logical_calls=3, max_actual_http_requests=3))
    pool = WorkerPoolBudget(max_total_outstanding_workers=1)
    turn_cfg = TurnBudgetConfig.c1_research_default()
    mgr = TurnBudgetManager(turn_cfg, session_coordinator=coord, turn_id="t-submit-err")
    invocations = 0

    class _CountingProvider(LLMProvider):
        @property
        def provider_name(self) -> str:
            return "counting_mock"

        @property
        def model_id(self) -> str:
            return "counting-v1"

        @property
        def tier(self) -> ProviderTier:
            return ProviderTier.UNIT_TEST

        def provider_capabilities(self) -> ProviderCapabilities:
            return ProviderCapabilities(
                uses_http=False,
                supports_e04_execution=True,
                supports_per_call_timeout=True,
                supports_transport_fencing=True,
                supports_dispatch_observation=True,
                supports_pacing_telemetry=True,
                max_http_retries_enforced_zero=True,
            )

        def generate_structured(self, request: GenerationRequest, output_schema: type[_DemoOutput]) -> GenerationResult[_DemoOutput]:  # type: ignore[override]
            raise NotImplementedError

        def generate_structured_e04(
            self,
            request: GenerationRequest,
            output_schema: type[_DemoOutput],  # type: ignore[override]
            *,
            execution_config: ProviderExecutionConfig,
            execution_control: ProviderExecutionControl,
        ) -> GenerationResult[_DemoOutput]:
            nonlocal invocations
            invocations += 1
            raise ProviderTransportError("provider failed after entry", attempt_id=execution_config.attempt_id)

    # 1. submit() lỗi -> worker chưa bao giờ chạy -> 0 logical calls & 0 invocations.
    class _BrokenExecutor:
        def submit(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("pool submit exploded")

        def shutdown(self, wait: bool = False, cancel_futures: bool = True) -> None:
            pass

    exe = E04ProviderCallExecutor(worker_pool_budget=pool, session_coordinator=coord)
    exe._executor = _BrokenExecutor()  # type: ignore[assignment]
    try:
        with pytest.raises(RuntimeError, match="pool submit exploded"):
            exe.execute_call(
                provider=_CountingProvider(),
                request=_make_request("r-submit-fail"),
                output_schema=_DemoOutput,
                budget_manager=mgr,
                call_role=CallRole.INITIAL_DRAFT,
            )
        assert invocations == 0
        assert pool.active_workers == 0
        assert coord.snapshot().logical_calls_accounted == 0
        assert coord.snapshot().logical_reservations_pending == 0
        assert mgr.state.logical_calls_used == 0
        assert mgr._active_committed_start_ts == {}
    finally:
        exe.close()

    # 2. Queued future hủy trước khi vào worker -> 0 logical calls & 0 invocations.
    class _QueuedOnlyFuture:
        def cancel(self) -> bool:
            return True

        def result(self, timeout: float | None = None) -> Any:
            from concurrent.futures import TimeoutError as FuturesTimeoutError

            raise FuturesTimeoutError("queued timeout")

    class _QueuedExecutor:
        def submit(self, *args: Any, **kwargs: Any) -> Any:
            return _QueuedOnlyFuture()

        def shutdown(self, wait: bool = False, cancel_futures: bool = True) -> None:
            pass

    exe_q = E04ProviderCallExecutor(worker_pool_budget=pool, session_coordinator=coord)
    exe_q._executor = _QueuedExecutor()  # type: ignore[assignment]
    try:
        with pytest.raises(E04CallerTimeoutError) as err_q:
            exe_q.execute_call(
                provider=_CountingProvider(),
                request=_make_request("r-queued-timeout"),
                output_schema=_DemoOutput,
                budget_manager=mgr,
                call_role=CallRole.INITIAL_DRAFT,
            )
        assert err_q.value.dispatch_state == TransportDispatchState.NOT_DISPATCHED_CONFIRMED
        assert invocations == 0
        assert pool.active_workers == 0
        assert coord.snapshot().logical_calls_accounted == 0
        assert mgr.state.logical_calls_used == 0
    finally:
        exe_q.close()

    # 3. Provider lỗi THẬT sau khi đã bước vào ranh giới gọi -> tiêu thụ đúng 1 logical call, không hoàn trả!
    with E04ProviderCallExecutor(worker_pool_budget=pool, session_coordinator=coord) as exe_real:
        with pytest.raises(ProviderTransportError, match="provider failed after entry"):
            exe_real.execute_call(
                provider=_CountingProvider(),
                request=_make_request("r-real-fail"),
                output_schema=_DemoOutput,
                budget_manager=mgr,
                call_role=CallRole.INITIAL_DRAFT,
            )
    assert invocations == 1
    assert mgr.state.logical_calls_used == 1
    assert coord.snapshot().logical_calls_accounted == 1


def test_shared_provider_resource_ownership_across_closed_session_executors() -> None:
    """`GBI-T06-03`: Phiên A đóng với hung workers vẫn chặn Phiên B tái sử dụng cùng provider instance."""
    started_1 = threading.Event()
    started_2 = threading.Event()
    release = threading.Event()
    late_done_1 = threading.Event()
    late_done_2 = threading.Event()

    class _SharedSlowHttpProvider(LLMProvider):
        @property
        def provider_name(self) -> str:
            return "shared_http"

        @property
        def model_id(self) -> str:
            return "shared-v1"

        @property
        def tier(self) -> ProviderTier:
            return ProviderTier.FORMAL_EXPERIMENT

        def provider_capabilities(self) -> ProviderCapabilities:
            return ProviderCapabilities(
                uses_http=True,
                supports_e04_execution=True,
                supports_per_call_timeout=True,
                supports_transport_fencing=True,
                supports_dispatch_observation=True,
                supports_pacing_telemetry=False,
                max_http_retries_enforced_zero=True,
            )

        def generate_structured(self, request: GenerationRequest, output_schema: type[_DemoOutput]) -> GenerationResult[_DemoOutput]:  # type: ignore[override]
            raise NotImplementedError

        def generate_structured_e04(
            self,
            request: GenerationRequest,
            output_schema: type[_DemoOutput],  # type: ignore[override]
            *,
            execution_config: ProviderExecutionConfig,
            execution_control: ProviderExecutionControl,
        ) -> GenerationResult[_DemoOutput]:
            assert execution_control.fence.try_commit_dispatch()
            if not started_1.is_set():
                started_1.set()
            else:
                started_2.set()
            release.wait(timeout=5.0)
            raise ProviderTimeoutError(
                "slow socket",
                dispatch_state=TransportDispatchState.DISPATCHED_CONFIRMED,
                attempt_id=execution_config.attempt_id,
            )

    shared_provider = _SharedSlowHttpProvider()
    provider_pool = get_or_create_provider_worker_pool(shared_provider)
    assert provider_pool is not None
    turn_cfg = TurnBudgetConfig(
        max_rewrite_retries=0,
        max_transient_retries=0,
        max_replans=0,
        max_logical_calls=2,
        compute_deadline_sec=10.0,
        hard_wall_clock_deadline_sec=20.0,
        fallback_verification_reserve_sec=1.5,
        min_call_timeout_sec=0.05,
    )
    coord_a = SessionBudgetCoordinator(SessionBudgetConfig(max_logical_calls=5, max_actual_http_requests=5))
    exe_a = E04ProviderCallExecutor(session_coordinator=coord_a)
    try:
        try:
            with pytest.raises(E04CallerTimeoutError):
                exe_a.execute_call(
                    provider=shared_provider,
                    request=_make_request("ra-1"),
                    output_schema=_DemoOutput,
                    budget_manager=TurnBudgetManager(turn_cfg, session_coordinator=coord_a, turn_id="ta-1"),
                    call_role=CallRole.INITIAL_DRAFT,
                    provider_timeout_sec=0.06,
                    on_late_reconciliation=lambda *_: late_done_1.set(),
                )
            with pytest.raises(E04CallerTimeoutError):
                exe_a.execute_call(
                    provider=shared_provider,
                    request=_make_request("ra-2"),
                    output_schema=_DemoOutput,
                    budget_manager=TurnBudgetManager(turn_cfg, session_coordinator=coord_a, turn_id="ta-2"),
                    call_role=CallRole.INITIAL_DRAFT,
                    provider_timeout_sec=0.06,
                    on_late_reconciliation=lambda *_: late_done_2.set(),
                )
            exe_a.close()
            assert provider_pool.unresolved_hung_workers == 2

            # Phiên B tạo mới executor & coordinator nhưng tái sử dụng shared_provider -> BẮT BUỘC bị chặn!
            coord_b = SessionBudgetCoordinator(SessionBudgetConfig(max_logical_calls=5, max_actual_http_requests=5))
            mgr_b = TurnBudgetManager(turn_cfg, session_coordinator=coord_b, turn_id="tb-1")
            with E04ProviderCallExecutor(session_coordinator=coord_b) as exe_b:
                with pytest.raises(E04ExecutionRejectedError) as err_b:
                    exe_b.execute_call(
                        provider=shared_provider,
                        request=_make_request("rb-1"),
                        output_schema=_DemoOutput,
                        budget_manager=mgr_b,
                        call_role=CallRole.INITIAL_DRAFT,
                    )
            assert err_b.value.reason_code == "WORKER_POOL_BUDGET_EXHAUSTED"
            assert mgr_b.state.logical_calls_used == 0
        finally:
            release.set()

        assert late_done_1.wait(timeout=3.0)
        assert late_done_2.wait(timeout=3.0)
        deadline = time.monotonic() + 2.0
        while provider_pool.unresolved_hung_workers > 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert provider_pool.unresolved_hung_workers == 0
    finally:
        exe_a.close()


def test_gemini_custom_client_missing_max_retries_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """F-04 (`CR-T06-03`): Client tùy biến không khai báo `_max_http_retries` phải trả `max_http_retries_enforced_zero=False`."""
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-key-e04")

    class _CustomOpaqueClient:
        def generate_json_e04(self, *args: Any, **kwargs: Any) -> GeminiRawResponse:
            raise NotImplementedError

    custom_provider = GeminiAPIProvider(
        GeminiProviderConfig(model_id="gemini-2.5-flash", min_request_interval_sec=0.0),
        client=_CustomOpaqueClient(),
    )
    caps = custom_provider.provider_capabilities()
    assert caps.supports_e04_execution is True
    assert caps.max_http_retries_enforced_zero is False

    with pytest.raises(ProviderConfigError, match="max_http_retries == 0"):
        ProviderFactory.from_yaml(
            MODELS_DIR / "gemini_flash.yaml",
            model_id="gemini-2.5-flash",
            client=_CustomOpaqueClient(),
            e04_strict_retries=True,
        )
