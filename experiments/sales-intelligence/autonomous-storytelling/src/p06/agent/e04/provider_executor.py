"""Bộ thực thi lời gọi provider đồng bộ có fencing, giới hạn worker và đối soát trễ (`E04-T06`).

1. File này giải quyết vấn đề gì?
   Ngăn chặn tình trạng treo luồng vô hạn khi gọi provider đồng bộ (blocking I/O),
   chống rò rỉ luồng treo vượt trần tài nguyên qua `WorkerPoolBudget` dùng chung,
   và đồng bộ chính xác trạng thái đã gửi/chưa gửi HTTP về `TurnBudgetManager` và
   `SessionBudgetCoordinator` ngay cả khi caller đã timeout.
2. Trách nhiệm chính của module là gì?
   - Định nghĩa `WorkerPoolBudget` theo dõi `active_workers + unresolved_hung_workers`
     dưới `RLock`, không bị xóa bởi `close()` hoặc đổi instance executor.
   - Định nghĩa ngoại lệ `E04ExecutionRejectedError`, `E04CallerTimeoutError`.
   - Định nghĩa `E04ProviderCallExecutor` kiểm tra `provider_capabilities()`, giữ chỗ
     ngân sách + worker slot trước khi commit, chạy `generate_structured_e04()` trên
     `ThreadPoolExecutor(max_workers=1)`, cô lập hung worker khi `FuturesTimeoutError`,
     kích hoạt `TransportFence.try_fence_before_dispatch()` và gắn `add_done_callback`
     chỉ thực hiện late reconciliation + giải phóng slot `unresolved_hung_workers`.
3. Module này liên kết với các thành phần nào?
   Liên kết trực tiếp với `p06.providers.base` (`LLMProvider`, `TransportFence`,
   `ProviderExecutionConfig`, `ProviderExecutionControl`, `TransportDispatchState`)
   và `p06.agent.e04.budget_manager` (`TurnBudgetManager`, `SessionBudgetCoordinator`).
4. Input và output chính là gì?
   Input là `LLMProvider`, `GenerationRequest`, `output_schema`, `TurnBudgetManager`,
   `CallRole`; Output là `GenerationResult[OutputT]` hợp lệ hoặc ngoại lệ fail-closed.
5. Có những constraints hoặc invariants quan trọng nào?
   - Phải kiểm tra `provider_capabilities().supports_e04_execution` và session HTTP
     admission (nếu `uses_http=True`) TRƯỚC khi commit bất kỳ logical call nào.
   - Khi `FuturesTimeoutError`, `add_done_callback` chỉ được đối soát trễ và giảm
     `unresolved_hung_workers`; tuyệt đối không sửa `AgentState`, candidate hay trả kết quả.
   - Không tuyên bố fencing dừng được ngay lập tức blocking I/O ở tầng OS socket (`T06-REQ-04`).
"""

from __future__ import annotations

import math
import threading
import time
import weakref
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from typing import Any, Callable, Final, Optional, TypeVar

from pydantic import BaseModel

from p06.agent.e04.budget_manager import (
    ScopedAttemptIdentity,
    SessionBudgetCoordinator,
    TurnBudgetManager,
    TurnBudgetSnapshot,
)
from p06.providers.base import (
    GenerationRequest,
    GenerationResult,
    LLMProvider,
    ProviderAttemptFencedError,
    ProviderConfigError,
    ProviderError,
    ProviderExecutionConfig,
    ProviderExecutionControl,
    ProviderRateLimitError,
    ProviderTelemetry,
    ProviderTier,
    ProviderTimeoutError,
    TokenUsageSource,
    TransportDispatchState,
    TransportFence,
)
from p06.schemas.resilience import CallRole

OutputT = TypeVar("OutputT", bound=BaseModel)

DEFAULT_MAX_TOTAL_OUTSTANDING_WORKERS: Final[int] = 2


class E04ExecutionRejectedError(RuntimeError):
    """Ngoại lệ khi yêu cầu thực thi bị từ chối ở khâu admission hoặc cạn worker pool."""

    def __init__(
        self,
        reason_code: str,
        message: str,
        *,
        budget_snapshot: Optional[TurnBudgetSnapshot] = None,
    ) -> None:
        super().__init__(message)
        self.reason_code: str = reason_code
        self.budget_snapshot: Optional[TurnBudgetSnapshot] = budget_snapshot


class E04CallerTimeoutError(ProviderTimeoutError):
    """Ngoại lệ khi caller hết `effective_timeout_sec` và đã cô lập luồng worker nền."""

    def __init__(
        self,
        message: str,
        *,
        timeout_sec: float,
        telemetry: Optional[ProviderTelemetry] = None,
        dispatch_state: Optional[TransportDispatchState] = None,
        attempt_id: Optional[str] = None,
    ) -> None:
        super().__init__(
            message,
            telemetry=telemetry,
            dispatch_state=dispatch_state,
            attempt_id=attempt_id,
        )
        self.timeout_sec: float = timeout_sec


class WorkerPoolBudget:
    """Bộ đếm ngân sách luồng thực thi dùng chung cấp phiên/tài nguyên (`RLock`).

    Lý do tồn tại độc lập với `E04ProviderCallExecutor`:
        Nếu thay instance executor mới hoặc gọi `executor.close()`, các luồng worker đang
        bị treo từ lần timeout trước vẫn đang chiếm tài nguyên OS; sổ sách này bảo toàn
        `unresolved_hung_workers` cho tới khi worker thực sự thoát qua `done_callback`.
    """

    def __init__(
        self,
        max_total_outstanding_workers: int = DEFAULT_MAX_TOTAL_OUTSTANDING_WORKERS,
    ) -> None:
        if (
            isinstance(max_total_outstanding_workers, bool)
            or not isinstance(max_total_outstanding_workers, int)
            or max_total_outstanding_workers < 1
        ):
            raise ValueError(
                "max_total_outstanding_workers bắt buộc phải là số nguyên >= 1."
            )
        self._lock = threading.RLock()
        self._max_total_outstanding_workers: int = max_total_outstanding_workers
        self._active_workers: int = 0
        self._unresolved_hung_workers: int = 0

    @property
    def max_total_outstanding_workers(self) -> int:
        """Trần tổng số worker đang chạy + đang treo tối đa được phép."""
        with self._lock:
            return self._max_total_outstanding_workers

    @property
    def active_workers(self) -> int:
        """Số worker đang thực thi bình thường."""
        with self._lock:
            return self._active_workers

    @property
    def unresolved_hung_workers(self) -> int:
        """Số worker đã quá hạn caller timeout nhưng chưa thoát ở tầng OS/Python."""
        with self._lock:
            return self._unresolved_hung_workers

    @property
    def total_outstanding_workers(self) -> int:
        """Tổng số worker đang chiếm tài nguyên (`active_workers + unresolved_hung_workers`)."""
        with self._lock:
            return self._active_workers + self._unresolved_hung_workers

    def try_acquire_slot(self) -> bool:
        """Thử chiếm 1 slot worker nếu tổng số đang hoạt động + treo chưa chạm trần."""
        with self._lock:
            if (
                self._active_workers + self._unresolved_hung_workers
                >= self._max_total_outstanding_workers
            ):
                return False
            self._active_workers += 1
            return True

    def release_active_slot(self) -> None:
        """Giải phóng 1 slot worker đang hoạt động sau khi hoàn tất hoặc hủy trước timeout."""
        with self._lock:
            if self._active_workers <= 0:
                raise RuntimeError("Không thể release_active_slot khi active_workers == 0.")
            self._active_workers -= 1

    def mark_active_as_hung(self) -> None:
        """Chuyển 1 worker đang hoạt động sang trạng thái treo (`unresolved_hung_workers`)."""
        with self._lock:
            if self._active_workers <= 0:
                raise RuntimeError("Không thể mark_active_as_hung khi active_workers == 0.")
            self._active_workers -= 1
            self._unresolved_hung_workers += 1

    def resolve_hung_slot(self) -> None:
        """Giảm `unresolved_hung_workers` khi callback xác nhận worker treo đã thực sự thoát."""
        with self._lock:
            if self._unresolved_hung_workers > 0:
                self._unresolved_hung_workers -= 1

    def tighten_max_workers(self, max_total_outstanding_workers: int) -> None:
        """Thu hẹp trần worker dùng chung nếu một caller mới đặt giới hạn nhỏ hơn."""
        if (
            isinstance(max_total_outstanding_workers, bool)
            or not isinstance(max_total_outstanding_workers, int)
            or max_total_outstanding_workers < 1
        ):
            return
        with self._lock:
            if max_total_outstanding_workers < self._max_total_outstanding_workers:
                self._max_total_outstanding_workers = max_total_outstanding_workers


# Sổ đăng ký dùng chung gắn theo thể hiện `provider` trong cùng một tiến trình Python (`GBI-T06-03`):
# Khi Phiên A đóng với hung workers vẫn chưa thoát, Phiên B tái sử dụng cùng provider sẽ kế thừa
# đúng trần tài nguyên đó thay vì tự reset ngân sách luồng của tiến trình.
_PROVIDER_POOL_LOCK: Final[threading.RLock] = threading.RLock()
_PROVIDER_WORKER_POOLS: weakref.WeakKeyDictionary[LLMProvider, WorkerPoolBudget] = (
    weakref.WeakKeyDictionary()
)


def get_or_create_provider_worker_pool(
    provider: LLMProvider,
    *,
    max_total_outstanding_workers: Optional[int] = None,
) -> Optional[WorkerPoolBudget]:
    """Lấy hoặc tạo `WorkerPoolBudget` gắn theo vòng đời thực thể `provider` (1 tiến trình).

    Khi pool đã tồn tại cho cùng `provider`, sức chứa dùng chung theo tiến trình được giữ
    nguyên (tối đa bởi worker pool chung và `WorkerPoolBudget` cục bộ từng session).
    """
    with _PROVIDER_POOL_LOCK:
        try:
            pool = _PROVIDER_WORKER_POOLS.get(provider)
            if pool is None:
                eff_max = (
                    max_total_outstanding_workers
                    if max_total_outstanding_workers is not None
                    else DEFAULT_MAX_TOTAL_OUTSTANDING_WORKERS
                )
                pool = WorkerPoolBudget(max_total_outstanding_workers=eff_max)
                _PROVIDER_WORKER_POOLS[provider] = pool
            elif (
                max_total_outstanding_workers is not None
                and max_total_outstanding_workers < pool.max_total_outstanding_workers
            ):
                # Thu hẹp trần dùng chung khi một session yêu cầu giới hạn worker chặt hơn.
                pool.tighten_max_workers(max_total_outstanding_workers)
            return pool
        except TypeError:
            return None


class E04ProviderCallExecutor:
    """Bộ điều phối gọi `LLMProvider.generate_structured_e04` an toàn timeout và fencing."""

    def __init__(
        self,
        *,
        worker_pool_budget: Optional[WorkerPoolBudget] = None,
        session_coordinator: Optional[SessionBudgetCoordinator] = None,
        monotonic_clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
        allow_unobservable_http_providers: bool = False,
    ) -> None:
        self._lock = threading.RLock()
        self._worker_pool_budget: WorkerPoolBudget = (
            worker_pool_budget if worker_pool_budget is not None else WorkerPoolBudget()
        )
        self._session_coordinator: Optional[SessionBudgetCoordinator] = session_coordinator
        self._monotonic_clock: Callable[[], float] = monotonic_clock
        self._sleep_fn: Callable[[float], None] = sleep_fn
        self._allow_unobservable_http_providers: bool = bool(allow_unobservable_http_providers)
        self._executor: Optional[ThreadPoolExecutor] = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="p06-e04-provider",
        )
        self._hung_executors: list[ThreadPoolExecutor] = []
        self._closed: bool = False

    @property
    def worker_pool_budget(self) -> WorkerPoolBudget:
        """Sổ sách tài nguyên worker đang gắn với executor này."""
        return self._worker_pool_budget

    @property
    def hung_executor_count(self) -> int:
        """Số lượng `ThreadPoolExecutor` đã bị cô lập do worker treo."""
        with self._lock:
            return len(self._hung_executors)

    def _get_or_create_executor_unlocked(self) -> ThreadPoolExecutor:
        if self._closed:
            raise E04ExecutionRejectedError(
                "EXECUTOR_CLOSED",
                "E04ProviderCallExecutor đã đóng và không thể nhận lượt gọi mới.",
            )
        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=1,
                thread_name_prefix="p06-e04-provider",
            )
        return self._executor

    def execute_call(
        self,
        *,
        provider: LLMProvider,
        request: GenerationRequest,
        output_schema: type[OutputT],
        budget_manager: TurnBudgetManager,
        call_role: CallRole,
        attempt_identity: Optional[ScopedAttemptIdentity] = None,
        provider_timeout_sec: Optional[float] = None,
        request_digest: Optional[str] = None,
        on_late_reconciliation: Optional[
            Callable[[TransportDispatchState, Optional[BaseException]], None]
        ] = None,
    ) -> GenerationResult[OutputT]:
        """Thực thi 1 lượt gọi provider E04 qua reserve -> commit -> worker -> reconcile.

        Args:
            provider: Thực thể `LLMProvider` cần gọi.
            request: Yêu cầu sinh dữ liệu có cấu trúc.
            output_schema: Schema Pydantic v2 đích.
            budget_manager: Bộ quản trị ngân sách lượt hiện hành.
            call_role: Vai trò logic của cuộc gọi (`INITIAL_DRAFT`, `REPLAN_DRAFT`, ...).
            attempt_identity: Định danh 5 chiều tùy chọn (nếu bỏ qua sẽ tự sinh tăng dần).
            provider_timeout_sec: Trần timeout riêng của provider (nếu muốn giới hạn thêm).
            request_digest: Mã băm nội dung yêu cầu phục vụ kiểm tra va chạm `canonical_key`.
            on_late_reconciliation: Hook tùy chọn chỉ nhận kết quả đối soát trễ khi timeout.

        Returns:
            GenerationResult[OutputT]: Kết quả đã kiểm định hợp lệ.
        """
        with self._lock:
            if self._closed:
                raise E04ExecutionRejectedError(
                    "EXECUTOR_CLOSED",
                    "E04ProviderCallExecutor đã đóng và không thể nhận lượt gọi mới.",
                    budget_snapshot=budget_manager.snapshot(),
                )

        # 1. Kiểm tra năng lực provider (fail-closed trước khi đụng ngân sách hay worker).
        caps = provider.provider_capabilities()
        if not caps.supports_e04_execution:
            raise ProviderConfigError(
                f"PROVIDER_E04_EXECUTION_UNSUPPORTED: Provider '{provider.provider_name}' chưa hỗ trợ E04."
            )
        if caps.uses_http and not caps.max_http_retries_enforced_zero:
            raise ProviderConfigError(
                f"PROVIDER_HTTP_RETRIES_NONZERO: Provider '{provider.provider_name}' không bảo đảm max_http_retries == 0."
            )
        if (
            caps.uses_http
            and not self._allow_unobservable_http_providers
            and (not caps.supports_dispatch_observation or not caps.supports_transport_fencing)
        ):
            raise E04ExecutionRejectedError(
                "UNSUPPORTED_E04_HTTP_PROVIDER",
                (
                    f"Provider HTTP '{provider.provider_name}' thiếu năng lực dispatch observation "
                    f"hoặc transport fencing bắt buộc cho E04 runtime."
                ),
                budget_snapshot=budget_manager.snapshot(),
            )

        requires_http = bool(caps.uses_http)
        turn_session = budget_manager.session_coordinator
        if (
            turn_session is not None
            and self._session_coordinator is not None
            and turn_session is not self._session_coordinator
        ):
            raise ProviderConfigError(
                "Xung đột cấu hình: TurnBudgetManager và E04ProviderCallExecutor đang gắn hai SessionBudgetCoordinator khác nhau."
            )
        effective_session = turn_session if turn_session is not None else self._session_coordinator
        if requires_http and effective_session is None:
            raise E04ExecutionRejectedError(
                "MISSING_SESSION_HTTP_COORDINATOR",
                "Provider dùng HTTP bắt buộc phải có SessionBudgetCoordinator để kiểm soát HTTP admission.",
                budget_snapshot=budget_manager.snapshot(),
            )

        raw_pacing = provider.estimate_projected_pacing_sec()
        projected_pacing_sec = (
            float(raw_pacing)
            if raw_pacing is not None
            and not isinstance(raw_pacing, bool)
            and math.isfinite(float(raw_pacing))
            and float(raw_pacing) >= 0.0
            else 0.0
        )

        # 2. Giữ chỗ worker slot trên cả bộ đếm cục bộ và sổ sách gắn theo provider (`GBI-T06-03`)
        #    TRƯỚC khi commit bất kỳ logical call nào.
        provider_pool = get_or_create_provider_worker_pool(
            provider,
            max_total_outstanding_workers=self._worker_pool_budget.max_total_outstanding_workers,
        )
        tracked_pools: list[WorkerPoolBudget] = [self._worker_pool_budget]
        if provider_pool is not None and provider_pool is not self._worker_pool_budget:
            tracked_pools.append(provider_pool)

        acquired_pools: list[WorkerPoolBudget] = []
        for pool in tracked_pools:
            if not pool.try_acquire_slot():
                for prev_pool in reversed(acquired_pools):
                    prev_pool.release_active_slot()
                raise E04ExecutionRejectedError(
                    "WORKER_POOL_BUDGET_EXHAUSTED",
                    (
                        f"Hết slot worker khả dụng (outstanding="
                        f"{pool.total_outstanding_workers}/{pool.max_total_outstanding_workers})."
                    ),
                    budget_snapshot=budget_manager.snapshot(),
                )
            acquired_pools.append(pool)

        def _release_active_pools() -> None:
            for p in reversed(acquired_pools):
                p.release_active_slot()

        def _mark_pools_hung() -> None:
            for p in reversed(acquired_pools):
                p.mark_active_as_hung()

        def _resolve_pools_hung() -> None:
            for p in reversed(acquired_pools):
                p.resolve_hung_slot()

        reserved_turn_ticket = None
        reserved_external_session = False
        try:
            decision = budget_manager.reserve_call(
                call_role,
                attempt_identity=attempt_identity,
                requires_http=requires_http,
                projected_pacing_sec=projected_pacing_sec,
                provider_timeout_sec=provider_timeout_sec,
                request_digest=request_digest,
            )
            if not decision.admitted or decision.ticket is None:
                raise E04ExecutionRejectedError(
                    decision.reason_code,
                    decision.details,
                    budget_snapshot=budget_manager.snapshot(),
                )
            reserved_turn_ticket = decision.ticket

            if turn_session is None and effective_session is not None:
                sess_decision = effective_session.reserve_attempt(
                    reserved_turn_ticket.attempt_identity,
                    requires_http,
                    call_role=call_role,
                    request_digest=request_digest,
                )
                if not sess_decision.admitted:
                    raise E04ExecutionRejectedError(
                        sess_decision.reason_code,
                        sess_decision.details,
                        budget_snapshot=budget_manager.snapshot(),
                    )
                reserved_external_session = True
        except Exception:
            if reserved_turn_ticket is not None:
                budget_manager.cancel_uncommitted_call(reserved_turn_ticket)
            if reserved_external_session and effective_session is not None and reserved_turn_ticket is not None:
                effective_session.cancel_uncommitted_reservation(
                    reserved_turn_ticket.attempt_identity
                )
            _release_active_pools()
            raise

        # 3. Chuẩn bị fence, control và chỉ commit đúng tại ranh giới worker bước vào provider (`GBI-T06-02`).
        fence = TransportFence()
        exec_config = ProviderExecutionConfig(
            timeout_sec=reserved_turn_ticket.effective_timeout_sec,
            attempt_id=reserved_turn_ticket.attempt_key,
            call_seq_id=reserved_turn_ticket.attempt_identity.attempt_seq,
            call_role=call_role,
            e04_opt_in=True,
        )

        def _on_dispatch_committed() -> None:
            if effective_session is not None and requires_http:
                effective_session.observe_transport_dispatch(
                    reserved_turn_ticket.attempt_identity,
                    TransportDispatchState.DISPATCHED_CONFIRMED,
                )

        control = ProviderExecutionControl(
            fence=fence,
            monotonic_clock=self._monotonic_clock,
            sleep_fn=self._sleep_fn,
            on_dispatch_committed=_on_dispatch_committed,
        )

        commit_lock = threading.Lock()
        commit_state: dict[str, Any] = {
            "committed": False,
            "session_committed": turn_session is not None,
            "pre_entry_cancelled": False,
            "committed_ticket": None,
        }

        def _cleanup_uncommitted_reservations() -> None:
            if not commit_state["committed"]:
                try:
                    budget_manager.cancel_uncommitted_call(reserved_turn_ticket)
                except Exception:
                    pass
                if (
                    reserved_external_session
                    and effective_session is not None
                    and not commit_state["session_committed"]
                ):
                    try:
                        effective_session.cancel_uncommitted_reservation(
                            reserved_turn_ticket.attempt_identity
                        )
                    except Exception:
                        pass
                elif (
                    commit_state["session_committed"]
                    and effective_session is not None
                ):
                    try:
                        effective_session.reconcile_terminal(
                            reserved_turn_ticket.attempt_identity,
                            dispatch_state=TransportDispatchState.NOT_DISPATCHED_CONFIRMED,
                            result_accepted=False,
                            fenced=True,
                        )
                    except Exception:
                        pass

        def _worker_entrypoint() -> GenerationResult[OutputT]:
            with commit_lock:
                if commit_state["pre_entry_cancelled"] or fence.is_fenced:
                    fence.try_fence_before_dispatch()
                    raise ProviderAttemptFencedError(
                        "Attempt bị hủy/fence trước khi worker bước vào ranh giới gọi provider.",
                        dispatch_state=TransportDispatchState.NOT_DISPATCHED_CONFIRMED,
                        attempt_id=exec_config.attempt_id,
                    )
                if turn_session is None and effective_session is not None:
                    effective_session.commit_logical_attempt(reserved_turn_ticket.attempt_identity)
                    commit_state["session_committed"] = True
                committed = budget_manager.commit_logical_call(reserved_turn_ticket)
                commit_state["committed_ticket"] = committed
                commit_state["committed"] = True

            return provider.generate_structured_e04(
                request,
                output_schema,
                execution_config=exec_config,
                execution_control=control,
            )

        with self._lock:
            try:
                executor = self._get_or_create_executor_unlocked()
                future: Future[GenerationResult[OutputT]] = executor.submit(_worker_entrypoint)
            except Exception:
                with commit_lock:
                    if not commit_state["committed"]:
                        commit_state["pre_entry_cancelled"] = True
                        _cleanup_uncommitted_reservations()
                    else:
                        ct = commit_state["committed_ticket"]
                        if effective_session is not None:
                            try:
                                effective_session.reconcile_terminal(
                                    ct.attempt_identity,
                                    dispatch_state=TransportDispatchState.NOT_DISPATCHED_CONFIRMED,
                                    result_accepted=False,
                                    fenced=True,
                                )
                            except Exception:
                                pass
                        try:
                            budget_manager.record_call_outcome(
                                ct,
                                pacing_sleep_ms=0.0,
                                timed_out_by_caller=False,
                            )
                        except Exception:
                            pass
                _release_active_pools()
                raise

        def _resolve_non_timeout_dispatch_state(
            explicit_state: Optional[TransportDispatchState],
            *,
            completed_normally: bool,
        ) -> TransportDispatchState:
            if explicit_state is not None:
                return explicit_state
            if not requires_http:
                return TransportDispatchState.NOT_DISPATCHED_CONFIRMED
            if fence.dispatch_committed:
                return TransportDispatchState.DISPATCHED_CONFIRMED
            if (
                not completed_normally
                and caps.supports_dispatch_observation
                and caps.supports_transport_fencing
                and fence.is_fenced
            ):
                return TransportDispatchState.NOT_DISPATCHED_CONFIRMED
            # Không bao giờ tự bịa DISPATCHED_CONFIRMED khi thiếu quan sát giao vận (GBI-T06-03).
            return TransportDispatchState.DISPATCH_UNKNOWN_FENCED

        # 4. Chờ kết quả có bounded timeout bên ngoài khóa executor.
        try:
            result = future.result(timeout=reserved_turn_ticket.effective_timeout_sec)
        except FuturesTimeoutError as exc:
            with commit_lock:
                is_committed = bool(commit_state["committed"])
                committed_ticket: Optional[TurnCallTicket] = commit_state["committed_ticket"]
                if not is_committed:
                    commit_state["pre_entry_cancelled"] = True
                    fence.try_fence_before_dispatch()

            if not is_committed:
                cancelled_before_run = future.cancel()
                _cleanup_uncommitted_reservations()
                if not cancelled_before_run:
                    with self._lock:
                        old_executor = self._executor
                        self._executor = None
                        if old_executor is not None:
                            self._hung_executors.append(old_executor)
                    if old_executor is not None:
                        old_executor.shutdown(wait=False, cancel_futures=True)
                    _mark_pools_hung()
                    hung_cb_attached = False
                    try:
                        def _on_pre_entry_hung_done(done_future: Future[Any]) -> None:
                            try:
                                if on_late_reconciliation is not None:
                                    on_late_reconciliation(
                                        TransportDispatchState.NOT_DISPATCHED_CONFIRMED,
                                        None,
                                    )
                            finally:
                                _resolve_pools_hung()

                        future.add_done_callback(_on_pre_entry_hung_done)
                        hung_cb_attached = True
                    except BaseException:
                        if not hung_cb_attached:
                            _resolve_pools_hung()
                        raise
                else:
                    _release_active_pools()

                pre_timeout_telemetry = ProviderTelemetry(
                    provider_name=provider.provider_name,
                    model_id=provider.model_id,
                    tier=provider.tier,
                    latency_ms=reserved_turn_ticket.effective_timeout_sec * 1000.0,
                    is_simulated_metric=(
                        provider.tier == ProviderTier.UNIT_TEST or provider.provider_name == "mock"
                    ),
                    token_usage_source=TokenUsageSource.UNAVAILABLE,
                    finish_reason="pre_entry_timeout_fenced",
                    raw_response_valid=False,
                    prompt_version=request.prompt_version,
                    call_seq_id=reserved_turn_ticket.attempt_identity.attempt_seq,
                    pacing_sleep_ms=None,
                    provider_call_excluding_pacing_ms=None,
                    is_injected_fault=False,
                    is_actual_http_request=False,
                    late_result_discarded=True,
                    call_role=call_role,
                )
                raise E04CallerTimeoutError(
                    f"Lời gọi provider '{provider.provider_name}' quá hạn trước khi worker bước vào "
                    f"ranh giới gọi ({reserved_turn_ticket.effective_timeout_sec:.3f}s) cho attempt "
                    f"'{reserved_turn_ticket.attempt_key}'.",
                    timeout_sec=reserved_turn_ticket.effective_timeout_sec,
                    telemetry=pre_timeout_telemetry,
                    dispatch_state=TransportDispatchState.NOT_DISPATCHED_CONFIRMED,
                    attempt_id=reserved_turn_ticket.attempt_key,
                ) from exc

            assert committed_ticket is not None
            if caps.supports_transport_fencing and caps.supports_dispatch_observation:
                fence.try_fence_before_dispatch()
                dispatch_state = fence.dispatch_state
            else:
                fence.mark_dispatch_unknown()
                dispatch_state = TransportDispatchState.DISPATCH_UNKNOWN_FENCED

            with self._lock:
                old_executor = self._executor
                self._executor = None
                if old_executor is not None:
                    self._hung_executors.append(old_executor)

            if old_executor is not None:
                # Tuyệt đối dùng wait=False để không làm treo caller khi socket OS còn chặn.
                old_executor.shutdown(wait=False, cancel_futures=True)

            _mark_pools_hung()
            hung_callback_attached = False
            try:
                if effective_session is not None:
                    effective_session.reconcile_terminal(
                        committed_ticket.attempt_identity,
                        dispatch_state=dispatch_state,
                        result_accepted=False,
                        fenced=True,
                    )

                budget_manager.record_call_outcome(
                    committed_ticket,
                    pacing_sleep_ms=None,
                    timed_out_by_caller=True,
                )

                def _on_hung_future_done(done_future: Future[Any]) -> None:
                    late_exc: Optional[BaseException] = None
                    try:
                        late_exc = done_future.exception()
                    except BaseException as err:  # noqa: BLE001
                        late_exc = err

                    try:
                        if (
                            isinstance(late_exc, ProviderRateLimitError)
                            and effective_session is not None
                        ):
                            effective_session.mark_rate_limited()

                        late_state = (
                            getattr(late_exc, "dispatch_state", None)
                            if late_exc is not None
                            else None
                        )
                        if late_state is None:
                            if not requires_http:
                                late_state = TransportDispatchState.NOT_DISPATCHED_CONFIRMED
                            elif fence.dispatch_committed:
                                late_state = TransportDispatchState.DISPATCHED_CONFIRMED
                            elif (
                                caps.supports_dispatch_observation
                                and caps.supports_transport_fencing
                                and fence.is_fenced
                                and late_exc is not None
                            ):
                                late_state = TransportDispatchState.NOT_DISPATCHED_CONFIRMED
                            else:
                                # Không tự bịa DISPATCHED_CONFIRMED nếu thiếu dispatch_committed (`GBI-T06-03`).
                                late_state = TransportDispatchState.DISPATCH_UNKNOWN_FENCED

                        if effective_session is not None:
                            effective_session.reconcile_terminal(
                                committed_ticket.attempt_identity,
                                dispatch_state=late_state,
                                result_accepted=False,
                                fenced=True,
                            )
                        if on_late_reconciliation is not None:
                            on_late_reconciliation(late_state, late_exc)
                    finally:
                        _resolve_pools_hung()

                future.add_done_callback(_on_hung_future_done)
                hung_callback_attached = True
            except BaseException:
                if not hung_callback_attached:
                    _resolve_pools_hung()
                raise

            timeout_telemetry = ProviderTelemetry(
                provider_name=provider.provider_name,
                model_id=provider.model_id,
                tier=provider.tier,
                latency_ms=committed_ticket.effective_timeout_sec * 1000.0,
                is_simulated_metric=(
                    provider.tier == ProviderTier.UNIT_TEST or provider.provider_name == "mock"
                ),
                token_usage_source=TokenUsageSource.UNAVAILABLE,
                finish_reason="caller_timeout_fenced",
                raw_response_valid=False,
                prompt_version=request.prompt_version,
                call_seq_id=committed_ticket.attempt_identity.attempt_seq,
                pacing_sleep_ms=None,
                provider_call_excluding_pacing_ms=None,
                is_injected_fault=False,
                is_actual_http_request=(
                    True
                    if dispatch_state == TransportDispatchState.DISPATCHED_CONFIRMED
                    else (
                        False
                        if dispatch_state == TransportDispatchState.NOT_DISPATCHED_CONFIRMED
                        else None
                    )
                ),
                late_result_discarded=True,
                call_role=call_role,
            )
            raise E04CallerTimeoutError(
                f"Lời gọi provider '{provider.provider_name}' quá caller timeout "
                f"({committed_ticket.effective_timeout_sec:.3f}s) cho attempt '{committed_ticket.attempt_key}'.",
                timeout_sec=committed_ticket.effective_timeout_sec,
                telemetry=timeout_telemetry,
                dispatch_state=dispatch_state,
                attempt_id=committed_ticket.attempt_key,
            ) from exc
        except ProviderError as exc:
            try:
                if not commit_state["committed"]:
                    _cleanup_uncommitted_reservations()
                else:
                    committed_ticket = commit_state["committed_ticket"]
                    assert committed_ticket is not None
                    if isinstance(exc, ProviderRateLimitError) and effective_session is not None:
                        effective_session.mark_rate_limited()
                    dispatch_state = _resolve_non_timeout_dispatch_state(
                        exc.dispatch_state,
                        completed_normally=False,
                    )
                    if effective_session is not None:
                        effective_session.reconcile_terminal(
                            committed_ticket.attempt_identity,
                            dispatch_state=dispatch_state,
                            result_accepted=False,
                            fenced=fence.is_fenced,
                        )
                    raw_pacing_err = (
                        exc.telemetry.pacing_sleep_ms
                        if exc.telemetry is not None
                        else getattr(exc, "pacing_sleep_ms", None)
                    )
                    budget_manager.record_call_outcome(
                        committed_ticket,
                        pacing_sleep_ms=raw_pacing_err,
                        timed_out_by_caller=False,
                    )
            finally:
                _release_active_pools()
            raise
        except Exception as exc:
            try:
                if not commit_state["committed"]:
                    _cleanup_uncommitted_reservations()
                else:
                    committed_ticket = commit_state["committed_ticket"]
                    assert committed_ticket is not None
                    dispatch_state = _resolve_non_timeout_dispatch_state(
                        getattr(exc, "dispatch_state", None),
                        completed_normally=False,
                    )
                    if effective_session is not None:
                        effective_session.reconcile_terminal(
                            committed_ticket.attempt_identity,
                            dispatch_state=dispatch_state,
                            result_accepted=False,
                            fenced=fence.is_fenced,
                        )
                    budget_manager.record_call_outcome(
                        committed_ticket,
                        pacing_sleep_ms=None,
                        timed_out_by_caller=False,
                    )
            finally:
                _release_active_pools()
            raise

        # 5. Nhánh thành công: đối soát phiên, ghi nhận pacing 1 lần và trả active worker slot.
        try:
            committed_ticket = commit_state["committed_ticket"]
            assert committed_ticket is not None
            dispatch_state = _resolve_non_timeout_dispatch_state(
                None,
                completed_normally=True,
            )
            if effective_session is not None:
                effective_session.reconcile_terminal(
                    committed_ticket.attempt_identity,
                    dispatch_state=dispatch_state,
                    result_accepted=True,
                    fenced=fence.is_fenced,
                )
            budget_manager.record_call_outcome(
                committed_ticket,
                pacing_sleep_ms=result.telemetry.pacing_sleep_ms,
                timed_out_by_caller=False,
            )
        finally:
            _release_active_pools()
        return result

    def close(self, wait: bool = False) -> None:
        """Dọn executor đang rảnh (giữ nguyên sổ sách `unresolved_hung_workers` đang treo)."""
        with self._lock:
            self._closed = True
            executor = self._executor
            self._executor = None
            hung = list(self._hung_executors)
        if executor is not None:
            executor.shutdown(wait=wait, cancel_futures=True)
        for hung_exec in hung:
            hung_exec.shutdown(wait=False, cancel_futures=True)

    def __enter__(self) -> E04ProviderCallExecutor:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close(wait=False)


__all__ = [
    "DEFAULT_MAX_TOTAL_OUTSTANDING_WORKERS",
    "E04CallerTimeoutError",
    "E04ExecutionRejectedError",
    "E04ProviderCallExecutor",
    "WorkerPoolBudget",
    "get_or_create_provider_worker_pool",
]
