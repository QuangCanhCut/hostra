"""Quản lý ngân sách, phân loại lỗi và thực thi có giới hạn cho `StoryPlanner` (`GA-FIX-02`).

1. File này giải quyết vấn đề gì?
   Ngăn chặn `StoryPlanner` vượt trần số lượt gọi LLM (`M`), số lần rewrite (`K`), số lần thử lại
   lỗi nhất thời (`T`), hoặc bị treo vô hạn trên lời gọi đồng bộ chặn I/O, đồng thời loại bỏ hoàn toàn
   hành vi trừ thời gian `pacing_sleep_ms` không nhất quán khỏi compute deadline.
2. Trách nhiệm chính của module là gì?
   - Định nghĩa các enum vai trò/phân loại lỗi/cơ sở tính compute (`PlannerCallRole`,
     `PlannerFailureDisposition`, `ComputeChargeBasis`).
   - Định nghĩa các DTO bất biến (`PlannerAttemptRecord`, `PlannerBudgetSnapshot`) và ngoại lệ
     (`PlannerBudgetExhaustedError`, `PlannerCallerTimeoutError`).
   - Triển khai `classify_planner_provider_error()` tuân thủ thứ tự phân lớp `ProviderRateLimitError`
     trước `ProviderTransportError`.
   - Triển khai `PlannerBudgetTracker` (tiêm `monotonic_clock`, tính overhead preflight/validation
     và trừ pacing có kiểm chứng) và `BoundedPlannerCallRunner` (worker cô lập `max_workers=1`,
     `shutdown(wait=False, cancel_futures=True)` khi timeout).
3. Module này liên kết với các thành phần nào?
   Liên kết với `p06.schemas.resilience` (`PlannerBudgetConfig`, `DEFAULT_MIN_CALL_TIMEOUT_SEC`),
   `p06.schemas.primitives`, `p06.providers.base` (hệ thống ngoại lệ và `ProviderTelemetry`),
   và được `p06.planning.story_planner` tiêu thụ.
4. Input và output chính là gì?
   Input: `PlannerBudgetConfig`, ngoại lệ provider, `ProviderTelemetry` và callable đồng bộ;
   Output: `PlannerBudgetSnapshot` bất biến, timeout từng bước hợp lệ hoặc ngoại lệ fail-closed.
5. Có những constraints hoặc invariants quan trọng nào?
   - Bắt buộc `logical_calls_used == initial_calls + rewrite_retries_used + transient_retries_used <= M`.
   - Khi `telemetry.pacing_sleep_ms` thiếu hoặc không nhất quán (`> wall + 1e-2` hoặc non-finite),
     tính bảo thủ toàn bộ `wall_elapsed` vào compute và giữ `measured_pacing_sleep_ms=None`,
     `measured_compute_ms=None`.
   - Khi `BoundedPlannerCallRunner` timeout, đặt `has_unresolved_in_flight_attempt=True`,
     `late_result_discarded=True`, tắt executor với `wait=False` và cấm mọi retry tiếp theo.
"""

from __future__ import annotations

import math
import re
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from enum import Enum
from typing import Any, Callable, Final, Optional, TypeVar

from pydantic import BaseModel, ConfigDict, StrictBool, model_validator

from p06.providers.base import (
    MalformedJsonOutputError,
    ProviderAuthError,
    ProviderConfigError,
    ProviderError,
    ProviderRateLimitError,
    ProviderTelemetry,
    ProviderTimeoutError,
    ProviderTransportError,
    SchemaValidationOutputError,
)
from p06.schemas.primitives import (
    NonBlankStr,
    OptionalNonBlankStr,
    OptionalStrictNonNegFloat,
    StrictNonNegFloat,
    StrictNonNegInt,
    StrictPositiveInt,
)
from p06.schemas.resilience import (
    DEFAULT_MIN_CALL_TIMEOUT_SEC,
    PlannerBudgetConfig,
)

_T = TypeVar("_T")

# Tolerance nhỏ (ms) cho sai số làm tròn khi đối chiếu pacing_sleep_ms từ provider với wall clock caller.
_PACING_CONSISTENCY_TOLERANCE_MS: Final[float] = 1e-2

_NON_RETRYABLE_HTTP_STATUS_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:http(?:\s+status)?\s*[:=]?\s*|status(?:\s+code)?\s*[:=]?\s*)(400|401|403|404|422|429)\b",
    re.IGNORECASE,
)
_NON_RETRYABLE_FINISH_REASONS: Final[frozenset[str]] = frozenset(
    {
        "invalid_client_response",
        "http_400",
        "http_401",
        "http_403",
        "http_404",
        "http_422",
        "http_429",
    }
)


class PlannerCallRole(str, Enum):
    """Vai trò logic của mỗi lần gọi provider trong quy trình lập kế hoạch (`GA-FIX-02`)."""

    INITIAL = "INITIAL"
    REWRITE = "REWRITE"
    TRANSIENT_RETRY = "TRANSIENT_RETRY"


class PlannerFailureDisposition(str, Enum):
    """Phân loại hướng xử lý sau lỗi trong vòng lặp `StoryPlanner`."""

    RETRYABLE_TRANSIENT = "RETRYABLE_TRANSIENT"
    RETRYABLE_REWRITE = "RETRYABLE_REWRITE"
    NON_RETRYABLE_TERMINAL = "NON_RETRYABLE_TERMINAL"


class ComputeChargeBasis(str, Enum):
    """Cơ sở quy đổi thời gian compute từ thời gian đo thực tế và telemetry pacing."""

    MEASURED_EXCLUDING_PACING = "MEASURED_EXCLUDING_PACING"
    CONSERVATIVE_WALL_FALLBACK = "CONSERVATIVE_WALL_FALLBACK"


class PlannerBudgetExhaustedError(RuntimeError):
    """Ngoại lệ khi ngân sách gọi hoặc dual deadlines của `StoryPlanner` đã cạn."""

    def __init__(
        self,
        message: str,
        *,
        code: str,
        snapshot: Optional[PlannerBudgetSnapshot] = None,
        last_error: Optional[BaseException] = None,
    ) -> None:
        super().__init__(message)
        self.code: str = code
        self.snapshot: Optional[PlannerBudgetSnapshot] = snapshot
        self.last_error: Optional[BaseException] = last_error


class PlannerCallerTimeoutError(RuntimeError):
    """Ngoại lệ khi worker thực thi vượt quá `timeout_sec` phía caller (`BoundedPlannerCallRunner`)."""

    def __init__(
        self,
        message: str,
        *,
        code: str,
        timeout_sec: float,
        snapshot: Optional[PlannerBudgetSnapshot] = None,
    ) -> None:
        super().__init__(message)
        self.code: str = code
        self.timeout_sec: float = timeout_sec
        self.snapshot: Optional[PlannerBudgetSnapshot] = snapshot


class PlannerAttemptRecord(BaseModel):
    """Bản ghi bất biến cho một lần gọi provider của `StoryPlanner` (`GA-FIX-02`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    attempt_seq: StrictPositiveInt
    call_role: PlannerCallRole
    effective_logical_role: PlannerCallRole
    request_id: NonBlankStr
    succeeded: StrictBool
    failure_disposition: Optional[PlannerFailureDisposition] = None
    error_type: OptionalNonBlankStr = None
    error_message: OptionalNonBlankStr = None
    wall_elapsed_ms: StrictNonNegFloat
    measured_pacing_sleep_ms: OptionalStrictNonNegFloat = None
    measured_compute_ms: OptionalStrictNonNegFloat = None
    charged_compute_ms: StrictNonNegFloat
    compute_charge_basis: ComputeChargeBasis
    timed_out_by_runner: StrictBool = False
    late_result_discarded: StrictBool = False
    telemetry: Optional[ProviderTelemetry] = None

    @model_validator(mode="after")
    def validate_attempt_invariants(self) -> PlannerAttemptRecord:
        """Bảo đảm tính nhất quán giữa cơ sở tính compute, pacing đo được và cờ timeout."""
        if self.effective_logical_role not in (PlannerCallRole.INITIAL, PlannerCallRole.REWRITE):
            raise ValueError(
                "effective_logical_role chỉ được phép là INITIAL hoặc REWRITE."
            )
        if self.compute_charge_basis == ComputeChargeBasis.CONSERVATIVE_WALL_FALLBACK:
            if self.measured_pacing_sleep_ms is not None or self.measured_compute_ms is not None:
                raise ValueError(
                    "Khi compute_charge_basis=CONSERVATIVE_WALL_FALLBACK, measured_pacing_sleep_ms "
                    "và measured_compute_ms bắt buộc phải là None."
                )
            if abs(self.charged_compute_ms - self.wall_elapsed_ms) > 1e-6:
                raise ValueError(
                    "Khi CONSERVATIVE_WALL_FALLBACK, charged_compute_ms phải bằng wall_elapsed_ms."
                )
        else:
            if self.measured_pacing_sleep_ms is None or self.measured_compute_ms is None:
                raise ValueError(
                    "Khi MEASURED_EXCLUDING_PACING, measured_pacing_sleep_ms và measured_compute_ms không được None."
                )
            if self.measured_pacing_sleep_ms > self.wall_elapsed_ms + _PACING_CONSISTENCY_TOLERANCE_MS:
                raise ValueError(
                    "measured_pacing_sleep_ms không được vượt quá wall_elapsed_ms + 1e-2."
                )
            if abs(self.charged_compute_ms - self.measured_compute_ms) > 1e-6:
                raise ValueError(
                    "Khi MEASURED_EXCLUDING_PACING, charged_compute_ms phải bằng measured_compute_ms."
                )
        if self.timed_out_by_runner and self.succeeded:
            raise ValueError("Attempt bị runner timeout không thể đồng thời đánh dấu succeeded=True.")
        return self


class PlannerBudgetSnapshot(BaseModel):
    """Ảnh chụp bất biến trạng thái tiêu thụ ngân sách của một lượt chạy `StoryPlanner`."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    config: PlannerBudgetConfig
    initial_calls: StrictNonNegInt = 0
    rewrite_retries_used: StrictNonNegInt = 0
    transient_retries_used: StrictNonNegInt = 0
    logical_calls_used: StrictNonNegInt = 0
    compute_elapsed_ms: StrictNonNegFloat = 0.0
    wall_elapsed_ms: StrictNonNegFloat = 0.0
    measured_pacing_sleep_ms: OptionalStrictNonNegFloat = None
    measured_compute_ms: OptionalStrictNonNegFloat = None
    has_unresolved_in_flight_attempt: StrictBool = False
    late_result_discarded: StrictBool = False
    attempts: tuple[PlannerAttemptRecord, ...] = ()

    @property
    def remaining_logical_calls(self) -> int:
        """Số lần gọi logic còn lại trước khi chạm trần `max_planner_logical_calls`."""
        return self.config.max_planner_logical_calls - self.logical_calls_used

    @property
    def remaining_compute_sec(self) -> float:
        """Quỹ compute deadline còn lại tính theo giây."""
        return max(0.0, self.config.planner_compute_deadline_sec - (self.compute_elapsed_ms / 1000.0))

    @property
    def remaining_wall_sec(self) -> float:
        """Quỹ wall-clock deadline còn lại tính theo giây."""
        return max(0.0, self.config.planner_wall_clock_deadline_sec - (self.wall_elapsed_ms / 1000.0))

    @model_validator(mode="after")
    def validate_budget_snapshot_invariants(self) -> PlannerBudgetSnapshot:
        """Kiểm định nghiêm ngặt bất biến cộng dồn bộ đếm và trần ngân sách."""
        if self.initial_calls > 1:
            raise ValueError(f"initial_calls không được vượt quá 1, nhận được {self.initial_calls}.")
        if self.rewrite_retries_used > self.config.max_planner_rewrite_retries:
            raise ValueError(
                f"rewrite_retries_used ({self.rewrite_retries_used}) vượt quá "
                f"max_planner_rewrite_retries ({self.config.max_planner_rewrite_retries})."
            )
        if self.transient_retries_used > self.config.max_planner_transient_retries:
            raise ValueError(
                f"transient_retries_used ({self.transient_retries_used}) vượt quá "
                f"max_planner_transient_retries ({self.config.max_planner_transient_retries})."
            )
        expected_total = (
            self.initial_calls + self.rewrite_retries_used + self.transient_retries_used
        )
        if self.logical_calls_used != expected_total:
            raise ValueError(
                f"logical_calls_used ({self.logical_calls_used}) phải bằng "
                f"initial_calls + rewrite_retries_used + transient_retries_used ({expected_total})."
            )
        if self.logical_calls_used > self.config.max_planner_logical_calls:
            raise ValueError(
                f"logical_calls_used ({self.logical_calls_used}) vượt quá "
                f"max_planner_logical_calls ({self.config.max_planner_logical_calls})."
            )
        if len(self.attempts) != self.logical_calls_used:
            raise ValueError(
                f"Số bản ghi attempts ({len(self.attempts)}) phải khớp logical_calls_used ({self.logical_calls_used})."
            )
        return self


def classify_planner_provider_error(exc: BaseException) -> PlannerFailureDisposition:
    """Phân loại ngoại lệ provider theo thứ tự an toàn trước khi quyết định retry (`GA-FIX-02`).

    Lưu ý quan trọng:
        `ProviderRateLimitError` kế thừa từ `ProviderTransportError` trong `providers/base.py`,
        do đó bắt buộc kiểm tra `ProviderRateLimitError` TRƯỚC `ProviderTransportError` để
        chặn retry khi chạm ngưỡng HTTP 429 / Quota Exhausted.
    """
    if isinstance(exc, ProviderRateLimitError):
        return PlannerFailureDisposition.NON_RETRYABLE_TERMINAL
    if isinstance(exc, (ProviderAuthError, ProviderConfigError)):
        return PlannerFailureDisposition.NON_RETRYABLE_TERMINAL
    if isinstance(exc, ProviderTimeoutError):
        return PlannerFailureDisposition.RETRYABLE_TRANSIENT
    if isinstance(exc, (MalformedJsonOutputError, SchemaValidationOutputError)):
        return PlannerFailureDisposition.RETRYABLE_REWRITE
    if isinstance(exc, ProviderTransportError):
        telemetry = getattr(exc, "telemetry", None)
        finish_reason = (
            telemetry.finish_reason.strip().lower()
            if isinstance(telemetry, ProviderTelemetry)
            else ""
        )
        if finish_reason in _NON_RETRYABLE_FINISH_REASONS:
            return PlannerFailureDisposition.NON_RETRYABLE_TERMINAL
        message = str(exc)
        if "invalid_client_response" in message.lower() or _NON_RETRYABLE_HTTP_STATUS_RE.search(message):
            return PlannerFailureDisposition.NON_RETRYABLE_TERMINAL
        return PlannerFailureDisposition.RETRYABLE_TRANSIENT
    return PlannerFailureDisposition.NON_RETRYABLE_TERMINAL


def _compute_charge_from_telemetry(
    *,
    call_wall_ms: float,
    telemetry: Optional[ProviderTelemetry],
) -> tuple[ComputeChargeBasis, Optional[float], Optional[float], float]:
    """Quy đổi compute từ `call_wall_ms` và `telemetry.pacing_sleep_ms` theo cơ chế fail-closed."""
    pacing_raw = telemetry.pacing_sleep_ms if telemetry is not None else None
    if (
        pacing_raw is not None
        and not isinstance(pacing_raw, bool)
        and isinstance(pacing_raw, (int, float))
        and math.isfinite(float(pacing_raw))
        and 0.0 <= float(pacing_raw) <= call_wall_ms + _PACING_CONSISTENCY_TOLERANCE_MS
    ):
        pacing_ms = float(pacing_raw)
        measured_compute_ms = max(0.0, call_wall_ms - pacing_ms)
        return (
            ComputeChargeBasis.MEASURED_EXCLUDING_PACING,
            pacing_ms,
            measured_compute_ms,
            measured_compute_ms,
        )
    # Khi pacing thiếu hoặc không nhất quán: tính bảo thủ toàn bộ wall_elapsed vào compute,
    # tuyệt đối không bịa giá trị đo giả cho measured_pacing_sleep_ms / measured_compute_ms.
    return (
        ComputeChargeBasis.CONSERVATIVE_WALL_FALLBACK,
        None,
        None,
        call_wall_ms,
    )


class PlannerBudgetTracker:
    """Bộ theo dõi ngân sách cuộc gọi và dual deadlines cho một lượt chạy `StoryPlanner`."""

    def __init__(
        self,
        config: PlannerBudgetConfig,
        *,
        monotonic_clock: Callable[[], float] = time.monotonic,
        min_call_timeout_sec: float = DEFAULT_MIN_CALL_TIMEOUT_SEC,
    ) -> None:
        if (
            isinstance(min_call_timeout_sec, bool)
            or not isinstance(min_call_timeout_sec, (int, float))
            or not math.isfinite(float(min_call_timeout_sec))
            or float(min_call_timeout_sec) <= 0.0
        ):
            raise ValueError("min_call_timeout_sec bắt buộc phải là số thực dương hữu hạn.")
        self._lock = threading.RLock()
        self._config: PlannerBudgetConfig = config
        self._clock: Callable[[], float] = monotonic_clock
        self._min_call_timeout_sec: float = float(min_call_timeout_sec)

        start_ts = float(self._clock())
        self._last_mark_ts: float = start_ts
        self._initial_calls: int = 0
        self._rewrite_retries_used: int = 0
        self._transient_retries_used: int = 0
        self._compute_elapsed_ms: float = 0.0
        self._wall_elapsed_ms: float = 0.0
        self._has_unmeasured_pacing: bool = False
        self._measured_pacing_total_ms: float = 0.0
        self._measured_compute_total_ms: float = 0.0
        self._has_unresolved_in_flight_attempt: bool = False
        self._late_result_discarded: bool = False
        self._attempts: list[PlannerAttemptRecord] = []

    @property
    def logical_calls_used(self) -> int:
        """Tổng số logical provider calls đã tiêu thụ."""
        with self._lock:
            return self._initial_calls + self._rewrite_retries_used + self._transient_retries_used

    @property
    def transient_retries_used(self) -> int:
        """Số lần thử lại lỗi nhất thời đã tiêu thụ."""
        with self._lock:
            return self._transient_retries_used

    @property
    def rewrite_retries_used(self) -> int:
        """Số lần viết lại bản nháp đã tiêu thụ."""
        with self._lock:
            return self._rewrite_retries_used

    @property
    def has_unresolved_in_flight_attempt(self) -> bool:
        """Trả về `True` nếu đã xảy ra caller timeout khiến luồng nền chưa dứt điểm."""
        with self._lock:
            return self._has_unresolved_in_flight_attempt

    def _record_local_overhead_unlocked(self) -> None:
        now_ts = float(self._clock())
        delta_ms = max(0.0, (now_ts - self._last_mark_ts) * 1000.0)
        self._last_mark_ts = now_ts
        self._wall_elapsed_ms += delta_ms
        self._compute_elapsed_ms += delta_ms

    def record_local_overhead(self) -> None:
        """Cập nhật thời gian preflight/validation cục bộ vào cả compute và wall-clock."""
        with self._lock:
            self._record_local_overhead_unlocked()

    def is_deadline_exceeded(self) -> bool:
        """Đồng bộ overhead hiện tại và kiểm tra xem compute hoặc wall-clock deadline đã cạn chưa."""
        with self._lock:
            self._record_local_overhead_unlocked()
            return (
                (self._compute_elapsed_ms / 1000.0) >= self._config.planner_compute_deadline_sec
                or (self._wall_elapsed_ms / 1000.0) >= self._config.planner_wall_clock_deadline_sec
            )

    def prepare_dispatch(
        self,
        call_role: PlannerCallRole,
        *,
        last_error: Optional[BaseException] = None,
    ) -> float:
        """Kiểm tra pre-dispatch toàn bộ ngân sách & deadlines và trả về timeout gọi (giây)."""
        with self._lock:
            self._record_local_overhead_unlocked()

            if self._has_unresolved_in_flight_attempt:
                raise PlannerBudgetExhaustedError(
                    "Không thể gửi thêm request vì còn lượt gọi trước chưa kết thúc (unresolved in-flight attempt).",
                    code="UNRESOLVED_IN_FLIGHT_ATTEMPT",
                    snapshot=self.snapshot(),
                    last_error=last_error,
                )

            if self.logical_calls_used >= self._config.max_planner_logical_calls:
                raise PlannerBudgetExhaustedError(
                    f"Đã chạm trần logical calls của planner ({self._config.max_planner_logical_calls}).",
                    code="LOGICAL_CALL_BUDGET_EXHAUSTED",
                    snapshot=self.snapshot(),
                    last_error=last_error,
                )

            if call_role == PlannerCallRole.INITIAL and self._initial_calls >= 1:
                raise PlannerBudgetExhaustedError(
                    "Đã tiêu thụ lượt gọi INITIAL duy nhất của planner.",
                    code="INITIAL_CALL_BUDGET_EXHAUSTED",
                    snapshot=self.snapshot(),
                    last_error=last_error,
                )
            if (
                call_role == PlannerCallRole.REWRITE
                and self._rewrite_retries_used >= self._config.max_planner_rewrite_retries
            ):
                raise PlannerBudgetExhaustedError(
                    f"Đã chạm trần rewrite retries của planner ({self._config.max_planner_rewrite_retries}).",
                    code="REWRITE_BUDGET_EXHAUSTED",
                    snapshot=self.snapshot(),
                    last_error=last_error,
                )
            if (
                call_role == PlannerCallRole.TRANSIENT_RETRY
                and self._transient_retries_used >= self._config.max_planner_transient_retries
            ):
                raise PlannerBudgetExhaustedError(
                    f"Đã chạm trần transient retries của planner ({self._config.max_planner_transient_retries}).",
                    code="TRANSIENT_RETRY_BUDGET_EXHAUSTED",
                    snapshot=self.snapshot(),
                    last_error=last_error,
                )

            remaining_compute_sec = (
                self._config.planner_compute_deadline_sec - (self._compute_elapsed_ms / 1000.0)
            )
            remaining_wall_sec = (
                self._config.planner_wall_clock_deadline_sec - (self._wall_elapsed_ms / 1000.0)
            )
            if remaining_compute_sec <= 0.0 or remaining_wall_sec <= 0.0:
                raise PlannerBudgetExhaustedError(
                    "Đã hết quỹ thời gian compute hoặc wall-clock của planner trước khi dispatch.",
                    code="PLANNER_DEADLINE_EXHAUSTED",
                    snapshot=self.snapshot(),
                    last_error=last_error,
                )

            call_timeout_sec = min(remaining_compute_sec, remaining_wall_sec)
            if call_timeout_sec < self._min_call_timeout_sec:
                raise PlannerBudgetExhaustedError(
                    f"Thời gian còn lại ({call_timeout_sec:.3f}s) nhỏ hơn min_call_timeout_sec ({self._min_call_timeout_sec:.3f}s).",
                    code="INSUFFICIENT_REMAINING_TIMEOUT",
                    snapshot=self.snapshot(),
                    last_error=last_error,
                )
            return call_timeout_sec

    def begin_call(self) -> float:
        """Đồng bộ overhead ngay trước thời điểm gọi provider và trả về timestamp bắt đầu."""
        with self._lock:
            self._record_local_overhead_unlocked()
            return self._last_mark_ts

    def _increment_role_counter(self, call_role: PlannerCallRole) -> None:
        if call_role == PlannerCallRole.INITIAL:
            self._initial_calls += 1
        elif call_role == PlannerCallRole.REWRITE:
            self._rewrite_retries_used += 1
        elif call_role == PlannerCallRole.TRANSIENT_RETRY:
            self._transient_retries_used += 1

    def _record_attempt_timing(
        self,
        *,
        call_start_ts: float,
        telemetry: Optional[ProviderTelemetry],
    ) -> tuple[float, ComputeChargeBasis, Optional[float], Optional[float], float]:
        end_ts = float(self._clock())
        call_wall_ms = max(0.0, (end_ts - call_start_ts) * 1000.0)
        self._last_mark_ts = end_ts

        basis, meas_pacing, meas_compute, charged_compute = _compute_charge_from_telemetry(
            call_wall_ms=call_wall_ms,
            telemetry=telemetry,
        )
        self._wall_elapsed_ms += call_wall_ms
        self._compute_elapsed_ms += charged_compute
        if basis == ComputeChargeBasis.MEASURED_EXCLUDING_PACING:
            assert meas_pacing is not None and meas_compute is not None
            self._measured_pacing_total_ms += meas_pacing
            self._measured_compute_total_ms += meas_compute
        else:
            self._has_unmeasured_pacing = True
        return call_wall_ms, basis, meas_pacing, meas_compute, charged_compute

    @staticmethod
    def _sanitize_telemetry_for_record(
        telemetry: Optional[ProviderTelemetry],
    ) -> Optional[ProviderTelemetry]:
        """Khử telemetry hỏng từ `model_construct` (ví dụ `pacing_sleep_ms < 0`/`NaN`) trước khi lưu record."""
        if telemetry is None:
            return None
        try:
            return ProviderTelemetry.model_validate(telemetry.model_dump())
        except Exception:
            return None

    def record_attempt_success(
        self,
        *,
        call_role: PlannerCallRole,
        effective_logical_role: PlannerCallRole,
        request_id: str,
        call_start_ts: float,
        telemetry: Optional[ProviderTelemetry],
    ) -> PlannerAttemptRecord:
        """Ghi nhận một lần gọi provider trả kết quả cấu trúc hợp lệ."""
        with self._lock:
            self._increment_role_counter(call_role)
            call_wall_ms, basis, meas_pacing, meas_compute, charged_compute = self._record_attempt_timing(
                call_start_ts=call_start_ts,
                telemetry=telemetry,
            )
            safe_telemetry = self._sanitize_telemetry_for_record(telemetry)
            rec = PlannerAttemptRecord(
                attempt_seq=len(self._attempts) + 1,
                call_role=call_role,
                effective_logical_role=effective_logical_role,
                request_id=request_id,
                succeeded=True,
                wall_elapsed_ms=call_wall_ms,
                measured_pacing_sleep_ms=meas_pacing,
                measured_compute_ms=meas_compute,
                charged_compute_ms=charged_compute,
                compute_charge_basis=basis,
                telemetry=safe_telemetry,
            )
            self._attempts.append(rec)
            return rec

    def record_attempt_failure(
        self,
        *,
        call_role: PlannerCallRole,
        effective_logical_role: PlannerCallRole,
        request_id: str,
        call_start_ts: float,
        disposition: PlannerFailureDisposition,
        error: BaseException,
        telemetry: Optional[ProviderTelemetry],
    ) -> PlannerAttemptRecord:
        """Ghi nhận một lần gọi provider ném ngoại lệ (vẫn tính đủ thời gian và pacing)."""
        with self._lock:
            self._increment_role_counter(call_role)
            call_wall_ms, basis, meas_pacing, meas_compute, charged_compute = self._record_attempt_timing(
                call_start_ts=call_start_ts,
                telemetry=telemetry,
            )
            safe_telemetry = self._sanitize_telemetry_for_record(telemetry)
            msg = str(error).strip() or type(error).__name__
            rec = PlannerAttemptRecord(
                attempt_seq=len(self._attempts) + 1,
                call_role=call_role,
                effective_logical_role=effective_logical_role,
                request_id=request_id,
                succeeded=False,
                failure_disposition=disposition,
                error_type=type(error).__name__,
                error_message=msg,
                wall_elapsed_ms=call_wall_ms,
                measured_pacing_sleep_ms=meas_pacing,
                measured_compute_ms=meas_compute,
                charged_compute_ms=charged_compute,
                compute_charge_basis=basis,
                telemetry=safe_telemetry,
            )
            self._attempts.append(rec)
            return rec

    def record_caller_timeout(
        self,
        *,
        call_role: PlannerCallRole,
        effective_logical_role: PlannerCallRole,
        request_id: str,
        call_start_ts: float,
        error: PlannerCallerTimeoutError,
    ) -> PlannerAttemptRecord:
        """Ghi nhận caller timeout từ `BoundedPlannerCallRunner` và khóa cứng mọi retry sau đó."""
        with self._lock:
            self._increment_role_counter(call_role)
            self._has_unresolved_in_flight_attempt = True
            self._late_result_discarded = True
            call_wall_ms, basis, meas_pacing, meas_compute, charged_compute = self._record_attempt_timing(
                call_start_ts=call_start_ts,
                telemetry=None,
            )
            msg = str(error).strip() or type(error).__name__
            rec = PlannerAttemptRecord(
                attempt_seq=len(self._attempts) + 1,
                call_role=call_role,
                effective_logical_role=effective_logical_role,
                request_id=request_id,
                succeeded=False,
                failure_disposition=PlannerFailureDisposition.NON_RETRYABLE_TERMINAL,
                error_type=type(error).__name__,
                error_message=msg,
                wall_elapsed_ms=call_wall_ms,
                measured_pacing_sleep_ms=meas_pacing,
                measured_compute_ms=meas_compute,
                charged_compute_ms=charged_compute,
                compute_charge_basis=basis,
                timed_out_by_runner=True,
                late_result_discarded=True,
                telemetry=None,
            )
            self._attempts.append(rec)
            return rec

    def snapshot(self) -> PlannerBudgetSnapshot:
        """Trả về ảnh chụp bất biến hiện tại của trạng thái ngân sách planner."""
        with self._lock:
            has_all_measured = bool(self._attempts) and not self._has_unmeasured_pacing
            return PlannerBudgetSnapshot(
                config=self._config,
                initial_calls=self._initial_calls,
                rewrite_retries_used=self._rewrite_retries_used,
                transient_retries_used=self._transient_retries_used,
                logical_calls_used=self.logical_calls_used,
                compute_elapsed_ms=self._compute_elapsed_ms,
                wall_elapsed_ms=self._wall_elapsed_ms,
                measured_pacing_sleep_ms=self._measured_pacing_total_ms if has_all_measured else None,
                measured_compute_ms=self._measured_compute_total_ms if has_all_measured else None,
                has_unresolved_in_flight_attempt=self._has_unresolved_in_flight_attempt,
                late_result_discarded=self._late_result_discarded,
                attempts=tuple(self._attempts),
            )


class BoundedPlannerCallRunner:
    """Bộ thực thi lời gọi provider đồng bộ có timeout phía caller (`ThreadPoolExecutor(max_workers=1)`)."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._executor: Optional[ThreadPoolExecutor] = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="p06-planner-call",
        )
        self._timed_out: bool = False
        self._unresolved_futures: set[Future[Any]] = set()
        self._late_result_discarded: bool = False
        self._closed: bool = False

    @property
    def has_unresolved_in_flight_attempt(self) -> bool:
        """Cho biết runner này đã timeout và đang bị khóa (sticky fence)."""
        with self._lock:
            return self._timed_out

    @property
    def has_live_hung_worker(self) -> bool:
        """Cho biết worker thread từ lượt timeout trước trên runner này vẫn chưa thoát."""
        with self._lock:
            return bool(self._unresolved_futures)

    @property
    def late_result_discarded(self) -> bool:
        """Cho biết kết quả đến trễ của lượt gọi bị timeout đã bị đánh dấu loại bỏ hay chưa."""
        with self._lock:
            return self._late_result_discarded

    def _on_timed_out_future_done(self, done_future: Future[Any]) -> None:
        with self._lock:
            self._unresolved_futures.discard(done_future)
        try:
            done_future.exception()
        except Exception:
            pass

    def _ensure_executor_ready(self) -> ThreadPoolExecutor:
        with self._lock:
            if self._timed_out or self._unresolved_futures:
                raise PlannerCallerTimeoutError(
                    "Từ chối chạy tiếp vì còn unresolved in-flight attempt từ lần timeout trước.",
                    code="UNRESOLVED_IN_FLIGHT_ATTEMPT",
                    timeout_sec=0.0,
                )
            if self._closed:
                raise RuntimeError("BoundedPlannerCallRunner đã đóng và không thể nhận thêm tác vụ.")
            if self._executor is None:
                self._executor = ThreadPoolExecutor(
                    max_workers=1,
                    thread_name_prefix="p06-planner-call",
                )
            return self._executor

    def run(self, fn: Callable[[], _T], *, timeout_sec: float) -> _T:
        """Thực thi `fn()` trên worker cô lập với thời gian chờ tối đa `timeout_sec` giây."""
        if (
            isinstance(timeout_sec, bool)
            or not isinstance(timeout_sec, (int, float))
            or not math.isfinite(float(timeout_sec))
            or float(timeout_sec) <= 0.0
        ):
            raise ValueError("timeout_sec bắt buộc phải là số thực dương hữu hạn.")
        timeout_val = float(timeout_sec)

        with self._lock:
            if self._timed_out or self._unresolved_futures:
                raise PlannerCallerTimeoutError(
                    "Từ chối chạy tiếp vì còn unresolved in-flight attempt từ lần timeout trước.",
                    code="UNRESOLVED_IN_FLIGHT_ATTEMPT",
                    timeout_sec=timeout_val,
                )
            executor = self._ensure_executor_ready()
            future: Future[_T] = executor.submit(fn)
        try:
            return future.result(timeout=timeout_val)
        except FuturesTimeoutError as exc:
            # Không bao giờ dùng wait=True ở đây vì luồng provider đang bị chặn I/O sẽ treo caller.
            with self._lock:
                self._timed_out = True
                self._unresolved_futures.add(future)
                self._late_result_discarded = True
                old_executor = self._executor
                self._executor = None
                self._closed = True
            future.add_done_callback(self._on_timed_out_future_done)
            if old_executor is not None:
                old_executor.shutdown(wait=False, cancel_futures=True)
            raise PlannerCallerTimeoutError(
                f"Lời gọi provider của StoryPlanner vượt quá caller timeout ({timeout_val:.3f}s).",
                code="CALLER_TIMEOUT",
                timeout_sec=timeout_val,
            ) from exc

    def close(self, wait: bool = False) -> None:
        """Giải phóng worker pool (mặc định `wait=False` để không làm treo caller)."""
        with self._lock:
            executor = self._executor
            self._executor = None
            self._closed = True
        if executor is not None:
            executor.shutdown(wait=wait, cancel_futures=True)

    def __enter__(self) -> BoundedPlannerCallRunner:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close(wait=False)


__all__ = [
    "BoundedPlannerCallRunner",
    "ComputeChargeBasis",
    "PlannerAttemptRecord",
    "PlannerBudgetExhaustedError",
    "PlannerBudgetSnapshot",
    "PlannerBudgetTracker",
    "PlannerCallRole",
    "PlannerCallerTimeoutError",
    "PlannerFailureDisposition",
    "classify_planner_provider_error",
]
