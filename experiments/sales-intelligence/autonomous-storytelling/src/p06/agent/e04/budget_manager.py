"""Quản trị ngân sách tập trung cấp phiên và cấp lượt cho `P06-E04` (`E04-T06`).

1. File này giải quyết vấn đề gì?
   Chấm dứt tình trạng đếm ngân sách phân tán của E01, bảo đảm mọi lượt gọi LLM,
   retry nhất thời, bounded rewrite, tactical replan L1 và yêu cầu HTTP thực tế đều
   tuân thủ nguyên tắc reserve-then-commit, không vượt trần `M/K/T/effective_R`, không
   double-count và tôn trọng dual deadlines (`compute` trừ pacing + `wall_clock` cứng).
2. Trách nhiệm chính của module là gì?
   - Định nghĩa `ScopedAttemptIdentity` (khóa SHA-256 chống xung đột dấu phân cách),
     `AttemptLifecycleStage`, `SessionBudgetConfig`, `SessionBudgetSnapshot`, và
     `SessionBudgetCoordinator` (tuyến tính hóa dưới `RLock`, cô lập unknown dispatch).
   - Định nghĩa `TurnBudgetManager` quản lý `TurnBudgetState`, `ReplanFlexibilityPolicy`,
     `ReplanTransitionAccountingIntent`, dual deadlines với `monotonic_clock` tiêm được,
     trừ `pacing_sleep_ms` hợp lệ tối đa 1 lần, backoff có trần `b <= 1.0s` và `Valid-Last-Call`.
3. Module này liên kết với các thành phần nào?
   Nhập hợp đồng bất biến từ `p06.schemas.resilience`, `p06.planning.bounded_replanner`,
   `p06.providers.base` (`TransportDispatchState`, `CallRole`), và được tiêu thụ bởi
   `p06.agent.e04.provider_executor`.
4. Input và output chính là gì?
   Input là `TurnBudgetConfig`, `SessionBudgetConfig`, `ReplanFlexibilityPolicy`,
   `ReplanTransitionAccountingIntent`, `ScopedAttemptIdentity` và `pacing_sleep_ms`;
   Output là `TurnAdmissionDecision`, `TurnCallTicket`, `TurnBudgetSnapshot`, `TurnBudgetState`,
   và `SessionBudgetSnapshot`.
5. Có những constraints hoặc invariants quan trọng nào?
   - Bất biến thứ tự khóa: luôn giữ `TurnBudgetManager._lock` trước `SessionBudgetCoordinator._lock`,
     và tuyệt đối không giữ khóa trong lúc ngủ (`backoff`/`sleep_fn`) hay gọi HTTP.
   - Reservation KHÔNG làm tăng bộ đếm chính thức `TurnBudgetState`; commit tại ranh giới gửi
     tăng đúng 1 lần và không bao giờ hoàn trả sau commit (`GA-T06-02`).
   - Pacing thiếu/âm/NaN/`> wall + 1e-2` bị tính bảo thủ vào cả hai đồng hồ.
   - Unknown dispatch (`DISPATCH_UNKNOWN_FENCED`) giữ quota HTTP bảo thủ cho tới tối đa 1 lần
     quan sát trễ (`late observation`), tuyệt đối cấm double-count.
"""

from __future__ import annotations

import hashlib
import json
import math
import threading
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Final, Optional, Union

from pydantic import BaseModel, ConfigDict, StrictBool, model_validator

from p06.planning.bounded_replanner import ReplanTransitionAccountingIntent
from p06.providers.base import TransportDispatchState
from p06.schemas.primitives import (
    NonBlankStr,
    OptionalNonBlankStr,
    OptionalStrictNonNegFloat,
    Sha256HexStr,
    StrictNonNegFloat,
    StrictNonNegInt,
    StrictPositiveInt,
)
from p06.schemas.resilience import (
    CallRole,
    ReplanFlexibilityPolicy,
    TurnBudgetConfig,
    TurnBudgetState,
)

# Sai số cho phép (ms) khi đối chiếu pacing_sleep_ms với wall clock đo ở phía caller.
_PACING_CONSISTENCY_TOLERANCE_MS: Final[float] = 1e-2
_MAX_TRANSIENT_BACKOFF_SEC: Final[float] = 1.0
_BASE_TRANSIENT_BACKOFF_SEC: Final[float] = 0.25


class AttemptIdentityCollisionError(ValueError):
    """Ngoại lệ fail-closed khi `canonical_key` bị tái sử dụng hoặc xung đột `(role, digest, scope)`."""


class BudgetMutationAfterCommitError(ValueError):
    """Ngoại lệ khi cố gắng hủy, hoàn trả hoặc commit lại một attempt đã commit."""


class ReplanScopeContext(BaseModel):
    """Ngữ cảnh phạm vi đầy đủ cho `check_prospective_replan_admission` và `apply_replan_intent` (`GBI-T06-04`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    tenant_id: NonBlankStr
    session_id: NonBlankStr
    session_epoch: StrictPositiveInt
    turn_id: NonBlankStr
    plan_id: NonBlankStr
    plan_revision: StrictPositiveInt
    approved_plan_sha256: Optional[Sha256HexStr] = None
    active_sku_id: OptionalNonBlankStr = None


class AttemptLifecycleStage(str, Enum):
    """Các giai đoạn vòng đời của một provider attempt trong `SessionBudgetCoordinator`."""

    PREPARED = "PREPARED"
    RESERVED = "RESERVED"
    LOGICAL_ATTEMPT_COMMITTED = "LOGICAL_ATTEMPT_COMMITTED"
    TRANSPORT_DISPATCH_COMMITTED = "TRANSPORT_DISPATCH_COMMITTED"
    RESULT_ACCEPTED = "RESULT_ACCEPTED"
    FENCED = "FENCED"
    TERMINAL_RECONCILED = "TERMINAL_RECONCILED"


class ScopedAttemptIdentity(BaseModel):
    """Định danh attempt 5 chiều kèm `canonical_key` SHA-256 trên JSON chuẩn tắc.

    Lý do dùng SHA-256 trên JSON chuẩn tắc thay vì nối chuỗi bằng `:`/`/`:
        Nếu `tenant_id` hoặc `turn_id` chứa ký tự `:` hay `/`, phép nối chuỗi thông thường
        có thể tạo va chạm giữa hai tuple khác nhau (ví dụ `("a:b", "c")` vs `("a", "b:c")`).
    """

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    tenant_id: NonBlankStr
    session_id: NonBlankStr
    session_epoch: StrictPositiveInt
    turn_id: NonBlankStr
    attempt_seq: StrictNonNegInt

    @property
    def scope_tuple(self) -> tuple[str, str, int, str, int]:
        """Bộ 5 chiều định danh bất biến phục vụ đối chiếu va chạm."""
        return (
            self.tenant_id,
            self.session_id,
            self.session_epoch,
            self.turn_id,
            self.attempt_seq,
        )

    @property
    def canonical_key(self) -> str:
        """Mã băm SHA-256 hex 64 ký tự tất định từ 5 chiều định danh."""
        payload = json.dumps(
            [
                self.tenant_id,
                self.session_id,
                self.session_epoch,
                self.turn_id,
                self.attempt_seq,
            ],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class SessionBudgetConfig(BaseModel):
    """Cấu hình trần ngân sách cấp phiên cho `SessionBudgetCoordinator`."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    max_logical_calls: Optional[StrictNonNegInt] = None
    max_actual_http_requests: Optional[StrictNonNegInt] = None
    stop_on_rate_limit: StrictBool = True
    tenant_id: OptionalNonBlankStr = None
    session_id: OptionalNonBlankStr = None
    session_epoch: Optional[StrictPositiveInt] = None


class SessionBudgetSnapshot(BaseModel):
    """Ảnh chụp bất biến trạng thái tiêu thụ ngân sách và quota HTTP cấp phiên."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    logical_calls_committed: StrictNonNegInt
    logical_reservations_pending: StrictNonNegInt
    actual_http_confirmed: StrictNonNegInt
    http_reservations_pending: StrictNonNegInt
    http_unreconciled_unknown: StrictNonNegInt
    rate_limited_429: StrictBool
    max_logical_calls: Optional[StrictNonNegInt] = None
    max_actual_http_requests: Optional[StrictNonNegInt] = None

    @property
    def logical_calls_accounted(self) -> int:
        """Tổng số logical calls đã giữ chỗ hoặc đã commit ở cấp phiên."""
        return self.logical_calls_committed + self.logical_reservations_pending

    @property
    def http_quota_used_conservative(self) -> int:
        """Quota HTTP đang bị chiếm bảo thủ gồm confirmed + pending + unknown fenced."""
        return (
            self.actual_http_confirmed
            + self.http_reservations_pending
            + self.http_unreconciled_unknown
        )


class SessionAdmissionDecision(BaseModel):
    """Kết quả xét duyệt admission cấp phiên (`__bool__` phản ánh `admitted`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    admitted: StrictBool
    reason_code: NonBlankStr
    details: NonBlankStr

    def __bool__(self) -> bool:
        return self.admitted


@dataclass
class _SessionAttemptRecord:
    """Bản ghi nội bộ có thể thay đổi dưới khóa `SessionBudgetCoordinator._lock`."""

    key: str
    requires_http: bool
    call_role: Optional[CallRole]
    request_digest: Optional[str]
    scope_tuple: Optional[tuple[Any, ...]]
    stage: AttemptLifecycleStage
    http_quota_state: str  # "NONE" | "RESERVED" | "CONFIRMED" | "UNKNOWN" | "RELEASED"
    dispatch_state: Optional[TransportDispatchState] = None
    late_observation_applied: bool = False
    cancelled_before_commit: bool = False
    result_accepted: bool = False
    fenced: bool = False


class SessionBudgetCoordinator:
    """Bộ điều phối ngân sách và quota HTTP cấp phiên an toàn đa luồng (`RLock`).

    Lý do tách bạch các bộ đếm pending vs committed vs unknown:
        Khi nhiều luồng tranh chấp slot cuối hoặc khi caller timeout trước lúc xác định được
        HTTP đã gửi hay chưa (`DISPATCH_UNKNOWN_FENCED`), hệ thống giữ quota bảo thủ thay vì
        lạc quan giải phóng, và chỉ cho phép đúng 1 lần late observation điều chỉnh lại.
    """

    def __init__(self, config: Optional[SessionBudgetConfig] = None) -> None:
        self._config: SessionBudgetConfig = config or SessionBudgetConfig()
        self._lock = threading.RLock()
        self._logical_calls_committed: int = 0
        self._logical_reservations_pending: int = 0
        self._actual_http_confirmed: int = 0
        self._http_reservations_pending: int = 0
        self._http_unreconciled_unknown: int = 0
        self._rate_limited_429: bool = False
        self._attempts: dict[str, _SessionAttemptRecord] = {}

    @property
    def config(self) -> SessionBudgetConfig:
        """Cấu hình ngân sách phiên gắn kèm."""
        return self._config

    @staticmethod
    def _resolve_attempt_key(
        attempt_id: Union[ScopedAttemptIdentity, str],
    ) -> tuple[str, Optional[tuple[Any, ...]]]:
        if isinstance(attempt_id, ScopedAttemptIdentity):
            return attempt_id.canonical_key, attempt_id.scope_tuple
        if isinstance(attempt_id, str) and attempt_id.strip():
            return attempt_id.strip(), None
        raise ValueError("attempt_id phải là ScopedAttemptIdentity hoặc chuỗi khác rỗng.")

    def _validate_identity_scope(self, attempt_id: Union[ScopedAttemptIdentity, str]) -> None:
        if not isinstance(attempt_id, ScopedAttemptIdentity):
            return
        if self._config.tenant_id is not None and attempt_id.tenant_id != self._config.tenant_id:
            raise ValueError(
                f"attempt_id.tenant_id='{attempt_id.tenant_id}' không khớp phiên '{self._config.tenant_id}'."
            )
        if self._config.session_id is not None and attempt_id.session_id != self._config.session_id:
            raise ValueError(
                f"attempt_id.session_id='{attempt_id.session_id}' không khớp phiên '{self._config.session_id}'."
            )
        if (
            self._config.session_epoch is not None
            and attempt_id.session_epoch != self._config.session_epoch
        ):
            raise ValueError(
                f"attempt_id.session_epoch={attempt_id.session_epoch} không khớp phiên {self._config.session_epoch}."
            )

    def _check_admission_unlocked(self, requires_http: bool) -> SessionAdmissionDecision:
        if requires_http and self._config.stop_on_rate_limit and self._rate_limited_429:
            return SessionAdmissionDecision(
                admitted=False,
                reason_code="SESSION_RATE_LIMITED_429",
                details="Phiên đã gặp HTTP 429; chặn mọi lượt gửi HTTP tiếp theo.",
            )

        logical_used = self._logical_calls_committed + self._logical_reservations_pending
        if (
            self._config.max_logical_calls is not None
            and logical_used >= self._config.max_logical_calls
        ):
            return SessionAdmissionDecision(
                admitted=False,
                reason_code="SESSION_LOGICAL_BUDGET_EXHAUSTED",
                details=(
                    f"Đã chạm trần logical calls cấp phiên ({logical_used}/"
                    f"{self._config.max_logical_calls})."
                ),
            )

        if requires_http and self._config.max_actual_http_requests is not None:
            http_used = (
                self._actual_http_confirmed
                + self._http_reservations_pending
                + self._http_unreconciled_unknown
            )
            if http_used >= self._config.max_actual_http_requests:
                return SessionAdmissionDecision(
                    admitted=False,
                    reason_code="SESSION_HTTP_BUDGET_EXHAUSTED",
                    details=(
                        f"Đã chạm trần HTTP requests cấp phiên ({http_used}/"
                        f"{self._config.max_actual_http_requests})."
                    ),
                )

        return SessionAdmissionDecision(
            admitted=True,
            reason_code="ADMITTED",
            details="Đủ ngân sách logical và HTTP cấp phiên.",
        )

    def check_admission(self, requires_http: bool) -> SessionAdmissionDecision:
        """Kiểm tra chỉ-đọc xem phiên còn đủ quota cho một attempt mới hay không."""
        with self._lock:
            return self._check_admission_unlocked(requires_http)

    def reserve_attempt(
        self,
        attempt_id: Union[ScopedAttemptIdentity, str],
        requires_http: bool,
        *,
        call_role: Optional[CallRole] = None,
        request_digest: Optional[str] = None,
        scope: Optional[tuple[Any, ...]] = None,
    ) -> SessionAdmissionDecision:
        """Giữ chỗ một attempt cấp phiên dưới khóa đồng bộ (fail-closed nếu trùng khóa).

        Args:
            attempt_id: Định danh attempt (`ScopedAttemptIdentity` hoặc chuỗi duy nhất).
            requires_http: `True` nếu provider có phát sinh HTTP request thật.
            call_role: Vai trò logic dùng để phát hiện xung đột metadata khi trùng `canonical_key`.
            request_digest: Mã băm yêu cầu dùng để phát hiện xung đột metadata.
            scope: Ngữ cảnh scope bổ sung dùng để đối chiếu va chạm.

        Returns:
            SessionAdmissionDecision: Kết quả giữ chỗ (`admitted=True` nếu thành công).

        Raises:
            AttemptIdentityCollisionError: Nếu `canonical_key` đã tồn tại (đặc biệt khi khác `(role, digest, scope)`).
            ValueError: Nếu `attempt_id` lệch scope phiên cấu hình.
        """
        self._validate_identity_scope(attempt_id)
        key, id_scope = self._resolve_attempt_key(attempt_id)
        effective_scope = scope if scope is not None else id_scope

        with self._lock:
            existing = self._attempts.get(key)
            if existing is not None:
                if (
                    existing.call_role != call_role
                    or existing.request_digest != request_digest
                    or existing.scope_tuple != effective_scope
                ):
                    raise AttemptIdentityCollisionError(
                        f"Xung đột canonical_key '{key}': đã tồn tại với metadata/scope khác."
                    )
                raise AttemptIdentityCollisionError(
                    f"Attempt '{key}' đã tồn tại trong sổ sách SessionBudgetCoordinator."
                )

            decision = self._check_admission_unlocked(requires_http)
            if not decision.admitted:
                return decision

            self._logical_reservations_pending += 1
            if requires_http:
                self._http_reservations_pending += 1

            self._attempts[key] = _SessionAttemptRecord(
                key=key,
                requires_http=requires_http,
                call_role=call_role,
                request_digest=request_digest,
                scope_tuple=effective_scope,
                stage=AttemptLifecycleStage.RESERVED,
                http_quota_state="RESERVED" if requires_http else "NONE",
            )
            return SessionAdmissionDecision(
                admitted=True,
                reason_code="RESERVED",
                details="Đã giữ chỗ thành công ở cấp phiên.",
            )

    def _require_entry_unlocked(
        self,
        attempt_id: Union[ScopedAttemptIdentity, str],
    ) -> _SessionAttemptRecord:
        key, _ = self._resolve_attempt_key(attempt_id)
        entry = self._attempts.get(key)
        if entry is None:
            raise ValueError(f"Không tìm thấy attempt '{key}' trong SessionBudgetCoordinator.")
        return entry

    def commit_logical_attempt(
        self,
        attempt_id: Union[ScopedAttemptIdentity, str],
    ) -> None:
        """Chuyển attempt từ trạng thái giữ chỗ (`RESERVED`) sang đã commit logical call."""
        with self._lock:
            entry = self._require_entry_unlocked(attempt_id)
            if entry.cancelled_before_commit:
                raise BudgetMutationAfterCommitError(
                    f"Attempt '{entry.key}' đã bị hủy trước commit, không thể commit."
                )
            if entry.stage != AttemptLifecycleStage.RESERVED:
                raise BudgetMutationAfterCommitError(
                    f"Attempt '{entry.key}' đang ở trạng thái {entry.stage.value}, không thể commit lại."
                )
            if self._logical_reservations_pending <= 0:
                raise RuntimeError("Bất biến bị phá vỡ: logical_reservations_pending <= 0 khi commit.")
            self._logical_reservations_pending -= 1
            self._logical_calls_committed += 1
            entry.stage = AttemptLifecycleStage.LOGICAL_ATTEMPT_COMMITTED

    def cancel_uncommitted_reservation(
        self,
        attempt_id: Union[ScopedAttemptIdentity, str],
    ) -> None:
        """Hủy giữ chỗ trước khi commit; tuyệt đối cấm hoàn trả nếu đã commit."""
        with self._lock:
            entry = self._require_entry_unlocked(attempt_id)
            if entry.cancelled_before_commit:
                return
            if entry.stage != AttemptLifecycleStage.RESERVED:
                raise BudgetMutationAfterCommitError(
                    f"Attempt '{entry.key}' đã commit ({entry.stage.value}); cấm hoàn trả sau commit."
                )
            if self._logical_reservations_pending <= 0:
                raise RuntimeError("Bất biến bị phá vỡ: logical_reservations_pending <= 0 khi hủy.")
            self._logical_reservations_pending -= 1
            if entry.http_quota_state == "RESERVED":
                if self._http_reservations_pending <= 0:
                    raise RuntimeError("Bất biến bị phá vỡ: http_reservations_pending <= 0 khi hủy.")
                self._http_reservations_pending -= 1
                entry.http_quota_state = "RELEASED"
            entry.cancelled_before_commit = True
            entry.stage = AttemptLifecycleStage.TERMINAL_RECONCILED

    def observe_transport_dispatch(
        self,
        attempt_id: Union[ScopedAttemptIdentity, str],
        dispatch_state: TransportDispatchState,
    ) -> None:
        """Cập nhật trạng thái giao vận và đối soát quota HTTP (chặn double-count)."""
        with self._lock:
            entry = self._require_entry_unlocked(attempt_id)
            if entry.cancelled_before_commit or entry.stage == AttemptLifecycleStage.RESERVED:
                raise ValueError(
                    f"Attempt '{entry.key}' chưa commit logical call (stage={entry.stage.value})."
                )

            if not entry.requires_http:
                if dispatch_state == TransportDispatchState.DISPATCHED_CONFIRMED:
                    raise ValueError(
                        f"Attempt non-HTTP '{entry.key}' không được gán DISPATCHED_CONFIRMED."
                    )
                entry.dispatch_state = dispatch_state
                if dispatch_state == TransportDispatchState.DISPATCH_UNKNOWN_FENCED:
                    entry.fenced = True
                    entry.stage = AttemptLifecycleStage.FENCED
                return

            if entry.http_quota_state == "RESERVED":
                if self._http_reservations_pending <= 0:
                    raise RuntimeError("Bất biến bị phá vỡ: http_reservations_pending <= 0.")
                self._http_reservations_pending -= 1
                if dispatch_state == TransportDispatchState.DISPATCHED_CONFIRMED:
                    self._actual_http_confirmed += 1
                    entry.http_quota_state = "CONFIRMED"
                    entry.dispatch_state = TransportDispatchState.DISPATCHED_CONFIRMED
                    if entry.stage == AttemptLifecycleStage.LOGICAL_ATTEMPT_COMMITTED:
                        entry.stage = AttemptLifecycleStage.TRANSPORT_DISPATCH_COMMITTED
                elif dispatch_state == TransportDispatchState.NOT_DISPATCHED_CONFIRMED:
                    entry.http_quota_state = "RELEASED"
                    entry.dispatch_state = TransportDispatchState.NOT_DISPATCHED_CONFIRMED
                else:
                    # Giữ quota bảo thủ ở http_unreconciled_unknown khi chưa biết chắc đã gửi hay chưa.
                    self._http_unreconciled_unknown += 1
                    entry.http_quota_state = "UNKNOWN"
                    entry.dispatch_state = TransportDispatchState.DISPATCH_UNKNOWN_FENCED
                    entry.fenced = True
                    entry.stage = AttemptLifecycleStage.FENCED
                return

            if entry.http_quota_state == "UNKNOWN":
                if entry.late_observation_applied:
                    raise ValueError(
                        f"Attempt '{entry.key}' đã áp dụng late observation trước đó; cấm double-count."
                    )
                if dispatch_state == TransportDispatchState.DISPATCH_UNKNOWN_FENCED:
                    return
                if self._http_unreconciled_unknown <= 0:
                    raise RuntimeError("Bất biến bị phá vỡ: http_unreconciled_unknown <= 0.")
                self._http_unreconciled_unknown -= 1
                if dispatch_state == TransportDispatchState.DISPATCHED_CONFIRMED:
                    self._actual_http_confirmed += 1
                    entry.http_quota_state = "CONFIRMED"
                    entry.dispatch_state = TransportDispatchState.DISPATCHED_CONFIRMED
                else:
                    entry.http_quota_state = "RELEASED"
                    entry.dispatch_state = TransportDispatchState.NOT_DISPATCHED_CONFIRMED
                entry.late_observation_applied = True
                if entry.fenced:
                    entry.stage = AttemptLifecycleStage.TERMINAL_RECONCILED
                return

            # Đã CONFIRMED hoặc RELEASED trước đó: chỉ cho phép lặp lại đúng trạng thái lúc đồng bộ kết thúc bình thường.
            if entry.late_observation_applied:
                raise ValueError(
                    f"Attempt '{entry.key}' đã hoàn tất late observation ({entry.http_quota_state}); "
                    "từ chối cập nhật lại để chống double-count."
                )
            if dispatch_state != entry.dispatch_state:
                raise ValueError(
                    f"Xung đột trạng thái dispatch cho attempt '{entry.key}': "
                    f"đã chốt {entry.dispatch_state}, nhận thêm {dispatch_state}."
                )

    def reconcile_terminal(
        self,
        attempt_id: Union[ScopedAttemptIdentity, str],
        *,
        dispatch_state: Optional[TransportDispatchState] = None,
        result_accepted: bool = False,
        fenced: bool = False,
    ) -> None:
        """Đối soát trạng thái kết thúc của một attempt sau khi worker hoàn tất hoặc bị fence."""
        with self._lock:
            entry = self._require_entry_unlocked(attempt_id)
            if entry.cancelled_before_commit:
                return

            effective_dispatch = dispatch_state
            if effective_dispatch is None and entry.http_quota_state == "RESERVED":
                if fenced:
                    effective_dispatch = TransportDispatchState.DISPATCH_UNKNOWN_FENCED
                elif not entry.requires_http:
                    effective_dispatch = TransportDispatchState.NOT_DISPATCHED_CONFIRMED

            if effective_dispatch is not None:
                if (
                    entry.http_quota_state in ("RESERVED", "UNKNOWN")
                    and not entry.late_observation_applied
                ) or (not entry.requires_http):
                    self.observe_transport_dispatch(attempt_id, effective_dispatch)

            if fenced:
                entry.fenced = True
            if result_accepted and not entry.fenced:
                entry.result_accepted = True
            if entry.http_quota_state == "UNKNOWN":
                entry.stage = AttemptLifecycleStage.FENCED
            else:
                entry.stage = AttemptLifecycleStage.TERMINAL_RECONCILED

    def mark_rate_limited(self) -> None:
        """Đánh dấu phiên đã gặp HTTP 429 để chặn các lời gọi HTTP tiếp theo."""
        with self._lock:
            self._rate_limited_429 = True

    def get_attempt_stage(
        self,
        attempt_id: Union[ScopedAttemptIdentity, str],
    ) -> Optional[AttemptLifecycleStage]:
        """Truy vấn giai đoạn hiện tại của một attempt trong sổ sách phiên."""
        key, _ = self._resolve_attempt_key(attempt_id)
        with self._lock:
            entry = self._attempts.get(key)
            return entry.stage if entry is not None else None

    def snapshot(self) -> SessionBudgetSnapshot:
        """Trả về ảnh chụp bất biến hiện tại của `SessionBudgetCoordinator`."""
        with self._lock:
            return SessionBudgetSnapshot(
                logical_calls_committed=self._logical_calls_committed,
                logical_reservations_pending=self._logical_reservations_pending,
                actual_http_confirmed=self._actual_http_confirmed,
                http_reservations_pending=self._http_reservations_pending,
                http_unreconciled_unknown=self._http_unreconciled_unknown,
                rate_limited_429=self._rate_limited_429,
                max_logical_calls=self._config.max_logical_calls,
                max_actual_http_requests=self._config.max_actual_http_requests,
            )


class TurnCallTicket(BaseModel):
    """Phiếu giữ chỗ/commit bất biến đại diện cho 1 lần gọi provider trong lượt (`GA-T06-02`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    ticket_id: NonBlankStr
    attempt_identity: ScopedAttemptIdentity
    attempt_key: NonBlankStr
    call_role: CallRole
    requires_http: StrictBool
    effective_timeout_sec: StrictNonNegFloat
    reserved_at_monotonic: StrictNonNegFloat
    committed: StrictBool = False
    call_start_monotonic: OptionalStrictNonNegFloat = None
    request_digest: OptionalNonBlankStr = None

    @model_validator(mode="after")
    def validate_ticket_invariants(self) -> TurnCallTicket:
        if self.call_role == CallRole.UNKNOWN:
            raise ValueError("TurnCallTicket không chấp nhận call_role=CallRole.UNKNOWN.")
        if self.effective_timeout_sec <= 0.0:
            raise ValueError("TurnCallTicket.effective_timeout_sec bắt buộc phải > 0.0.")
        if self.committed and self.call_start_monotonic is None:
            raise ValueError("TurnCallTicket đã commit bắt buộc có call_start_monotonic.")
        return self


class TurnAdmissionDecision(BaseModel):
    """Quyết định xét duyệt ngân sách lượt cho reserve, prospective replan hoặc backoff."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    admitted: StrictBool
    reason_code: NonBlankStr
    details: NonBlankStr
    ticket: Optional[TurnCallTicket] = None
    effective_timeout_sec: OptionalStrictNonNegFloat = None
    backoff_sec: OptionalStrictNonNegFloat = None
    verification_eligible: StrictBool = False

    def __bool__(self) -> bool:
        return self.admitted


class TurnBudgetSnapshot(BaseModel):
    """Ảnh chụp bất biến toàn diện ngân sách lượt, dual deadlines và điều kiện Valid-Last-Call."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    state: TurnBudgetState
    effective_max_replans: StrictNonNegInt
    pending_logical_reservations: StrictNonNegInt
    compute_elapsed_ms: StrictNonNegFloat
    wall_elapsed_ms: StrictNonNegFloat
    remaining_compute_sec: StrictNonNegFloat
    remaining_wall_sec: StrictNonNegFloat
    remaining_for_llm_sec: StrictNonNegFloat
    verification_eligible: StrictBool
    is_last_call_boundary: StrictBool
    has_unresolved_hung_call: StrictBool


@dataclass
class _TurnTicketTracking:
    """Trạng thái theo dõi nội bộ của từng phiếu gọi trong `TurnBudgetManager`."""

    ticket: TurnCallTicket
    pending: bool
    committed: bool
    cancelled: bool
    outcome_recorded: bool
    scope_tuple: tuple[Any, ...]


class TurnBudgetManager:
    """Bộ quản trị ngân sách tập trung cho một lượt (`GA-T06-02`, `GA-T06-04`, `GA-T06-06`).

    Bất biến khóa:
        Luôn khóa `self._lock` trước khi chạm `session_coordinator._lock`; giải phóng mọi khóa
        trước khi ngủ (`sleep_fn`) hoặc thực thi I/O.
    """

    def __init__(
        self,
        config: TurnBudgetConfig,
        *,
        approved_replan_policy: Optional[ReplanFlexibilityPolicy] = None,
        session_coordinator: Optional[SessionBudgetCoordinator] = None,
        tenant_id: str = "default-tenant",
        session_id: str = "default-session",
        session_epoch: int = 1,
        plan_id: str = "default-plan",
        plan_revision: int = 1,
        turn_id: str = "default-turn",
        approved_plan_sha256: Optional[str] = None,
        active_sku_id: Optional[str] = None,
        monotonic_clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._lock = threading.RLock()
        self._config: TurnBudgetConfig = config
        self._approved_replan_policy: ReplanFlexibilityPolicy = (
            approved_replan_policy if approved_replan_policy is not None else ReplanFlexibilityPolicy()
        )
        self._session_coordinator: Optional[SessionBudgetCoordinator] = session_coordinator
        self._tenant_id: str = tenant_id.strip()
        self._session_id: str = session_id.strip()
        self._session_epoch: int = int(session_epoch)
        self._plan_id: str = plan_id.strip()
        self._plan_revision: int = int(plan_revision)
        self._turn_id: str = turn_id.strip()
        self._approved_plan_sha256: Optional[str] = (
            approved_plan_sha256.strip()
            if isinstance(approved_plan_sha256, str) and approved_plan_sha256.strip()
            else None
        )
        self._active_sku_id: Optional[str] = (
            active_sku_id.strip()
            if isinstance(active_sku_id, str) and active_sku_id.strip()
            else None
        )
        if (
            not self._tenant_id
            or not self._session_id
            or not self._plan_id
            or not self._turn_id
            or isinstance(session_epoch, bool)
            or self._session_epoch < 1
            or isinstance(plan_revision, bool)
            or self._plan_revision < 1
        ):
            raise ValueError("Ngữ cảnh định danh (tenant, session, epoch, plan, revision, turn) của TurnBudgetManager không hợp lệ.")

        self._clock: Callable[[], float] = monotonic_clock
        self._sleep_fn: Callable[[float], None] = sleep_fn

        start_ts = float(self._clock())
        self._turn_start_ts: float = start_ts
        self._last_mark_ts: float = start_ts
        self._compute_elapsed_ms: float = 0.0
        self._wall_elapsed_ms: float = 0.0

        # Các bộ đếm chính thức (chỉ tăng khi commit_logical_call / apply_replan_intent).
        self._initial_draft_calls: int = 0
        self._replan_draft_calls: int = 0
        self._rewrite_retries_used: int = 0
        self._transient_retries_used: int = 0
        self._replans_used: int = 0

        # Bộ đếm giữ chỗ trước commit (không phản ánh vào TurnBudgetState cho tới lúc commit).
        self._pending_initial_draft: int = 0
        self._pending_replan_draft: int = 0
        self._pending_rewrite_retries: int = 0
        self._pending_transient_retries: int = 0
        self._next_attempt_seq: int = 0
        self._has_unresolved_hung_call: bool = False

        self._tickets: dict[str, _TurnTicketTracking] = {}
        self._active_committed_start_ts: dict[str, float] = {}
        self._identity_registry: dict[str, tuple[CallRole, Optional[str], tuple[Any, ...]]] = {}
        self._applied_transitions_by_id: dict[str, tuple[Optional[str], str, str]] = {}
        self._applied_idempotency_keys: dict[str, str] = {}

    @property
    def config(self) -> TurnBudgetConfig:
        """Cấu hình ngân sách lượt bất biến."""
        return self._config

    @property
    def approved_replan_policy(self) -> ReplanFlexibilityPolicy:
        """Chính sách replan deny-by-default đã gắn với `StoryPlan`."""
        return self._approved_replan_policy

    @property
    def effective_R(self) -> int:
        """Trần replan hiệu lực `min(config.max_replans, policy.max_replans_per_turn)`."""
        return self._approved_replan_policy.effective_max_replans(self._config.max_replans)

    @property
    def session_coordinator(self) -> Optional[SessionBudgetCoordinator]:
        """Bộ điều phối cấp phiên đang liên kết (nếu có)."""
        return self._session_coordinator

    @property
    def state(self) -> TurnBudgetState:
        """Ảnh chụp `TurnBudgetState` chính thức hiện tại (chỉ phản ánh các call đã commit)."""
        with self._lock:
            return self._build_state_unlocked()

    def _build_state_unlocked(self) -> TurnBudgetState:
        logical_used = (
            self._initial_draft_calls
            + self._replan_draft_calls
            + self._rewrite_retries_used
            + self._transient_retries_used
        )
        return TurnBudgetState(
            config=self._config,
            initial_draft_calls=self._initial_draft_calls,
            replan_draft_calls=self._replan_draft_calls,
            rewrite_retries_used=self._rewrite_retries_used,
            transient_retries_used=self._transient_retries_used,
            replans_used=self._replans_used,
            logical_calls_used=logical_used,
        )

    def _pending_logical_total_unlocked(self) -> int:
        return (
            self._pending_initial_draft
            + self._pending_replan_draft
            + self._pending_rewrite_retries
            + self._pending_transient_retries
        )

    @staticmethod
    def _validate_pacing_and_timeout(
        projected_pacing_sec: float,
        provider_timeout_sec: Optional[float],
    ) -> None:
        if (
            isinstance(projected_pacing_sec, bool)
            or not isinstance(projected_pacing_sec, (int, float))
            or not math.isfinite(float(projected_pacing_sec))
            or float(projected_pacing_sec) < 0.0
        ):
            raise ValueError("projected_pacing_sec phải là số thực không âm hữu hạn.")
        if provider_timeout_sec is not None and (
            isinstance(provider_timeout_sec, bool)
            or not isinstance(provider_timeout_sec, (int, float))
            or not math.isfinite(float(provider_timeout_sec))
            or float(provider_timeout_sec) <= 0.0
        ):
            raise ValueError("provider_timeout_sec phải là số thực dương hữu hạn hoặc None.")

    def _peek_clocks_unlocked(self) -> tuple[float, float, float]:
        """Đọc chiếu chỉ-đọc `(now_ts, compute_ms, wall_ms)` mà không đột biến trạng thái."""
        now_ts = float(self._clock())
        delta_ms = max(0.0, (now_ts - self._last_mark_ts) * 1000.0)
        return (
            now_ts,
            self._compute_elapsed_ms + delta_ms,
            self._wall_elapsed_ms + delta_ms,
        )

    def _sync_local_overhead_unlocked(self) -> float:
        now_ts = float(self._clock())
        if self._active_committed_start_ts:
            # Có cuộc gọi đã commit đang chạy: không cộng dồn vào đồng hồ để tránh tính trùng.
            return now_ts
        delta_ms = max(0.0, (now_ts - self._last_mark_ts) * 1000.0)
        self._last_mark_ts = now_ts
        self._compute_elapsed_ms += delta_ms
        self._wall_elapsed_ms += delta_ms
        return now_ts

    def _compute_remaining_times_unlocked(
        self,
        *,
        projected_pacing_sec: float = 0.0,
        extra_backoff_sec: float = 0.0,
        compute_elapsed_ms: Optional[float] = None,
        wall_elapsed_ms: Optional[float] = None,
    ) -> tuple[float, float, float]:
        if compute_elapsed_ms is None or wall_elapsed_ms is None:
            _, peek_compute_ms, peek_wall_ms = self._peek_clocks_unlocked()
            eff_compute_ms = peek_compute_ms if compute_elapsed_ms is None else compute_elapsed_ms
            eff_wall_ms = peek_wall_ms if wall_elapsed_ms is None else wall_elapsed_ms
        else:
            eff_compute_ms = compute_elapsed_ms
            eff_wall_ms = wall_elapsed_ms
        pacing_sec = max(0.0, float(projected_pacing_sec))
        backoff_sec = max(0.0, float(extra_backoff_sec))
        rem_compute = (
            self._config.compute_deadline_sec
            - (eff_compute_ms / 1000.0)
            - backoff_sec
        )
        rem_wall = (
            self._config.hard_wall_clock_deadline_sec
            - (eff_wall_ms / 1000.0)
            - backoff_sec
            - pacing_sec
        )
        rem_for_llm = (
            min(rem_compute, rem_wall) - self._config.fallback_verification_reserve_sec
        )
        return rem_compute, rem_wall, rem_for_llm

    def _verification_eligible_unlocked(self) -> bool:
        logical_used = (
            self._initial_draft_calls
            + self._replan_draft_calls
            + self._rewrite_retries_used
            + self._transient_retries_used
        )
        return 1 <= logical_used <= self._config.max_logical_calls

    def _check_role_budget_unlocked(
        self,
        call_role: CallRole,
        *,
        assume_extra_replan: bool = False,
    ) -> Optional[tuple[str, str]]:
        if self._has_unresolved_hung_call:
            return (
                "UNRESOLVED_HUNG_CALL",
                "Từ chối cấp phát mới vì lượt hiện tại có worker timeout chưa kết thúc.",
            )

        logical_committed = (
            self._initial_draft_calls
            + self._replan_draft_calls
            + self._rewrite_retries_used
            + self._transient_retries_used
        )
        logical_total = logical_committed + self._pending_logical_total_unlocked()
        if logical_total >= self._config.max_logical_calls:
            return (
                "TURN_LOGICAL_CALL_BUDGET_EXHAUSTED",
                f"Đã chạm trần logical calls cấp lượt ({logical_total}/{self._config.max_logical_calls}).",
            )

        if call_role == CallRole.INITIAL_DRAFT:
            used = self._initial_draft_calls + self._pending_initial_draft
            if used >= 1:
                return (
                    "INITIAL_DRAFT_ALREADY_USED",
                    "Mỗi lượt chỉ được phép tối đa 1 INITIAL_DRAFT.",
                )
        elif call_role == CallRole.REPLAN_DRAFT:
            effective_replans_available = self._replans_used + (1 if assume_extra_replan else 0)
            used = self._replan_draft_calls + self._pending_replan_draft
            if used >= effective_replans_available:
                return (
                    "REPLAN_DRAFT_WITHOUT_APPLIED_REPLAN",
                    (
                        f"REPLAN_DRAFT chỉ được phép sau khi apply_replan_intent tăng replans_used "
                        f"(replan_draft={used}, replans_used={effective_replans_available})."
                    ),
                )
        elif call_role == CallRole.BOUNDED_REWRITE:
            used = self._rewrite_retries_used + self._pending_rewrite_retries
            if used >= self._config.max_rewrite_retries:
                return (
                    "REWRITE_RETRY_BUDGET_EXHAUSTED",
                    f"Đã chạm trần rewrite_retries ({used}/{self._config.max_rewrite_retries}).",
                )
        elif call_role == CallRole.TRANSIENT_RETRY:
            used = self._transient_retries_used + self._pending_transient_retries
            if used >= self._config.max_transient_retries:
                return (
                    "TRANSIENT_RETRY_BUDGET_EXHAUSTED",
                    f"Đã chạm trần transient_retries ({used}/{self._config.max_transient_retries}).",
                )
        return None

    def _adjust_pending_role_unlocked(self, call_role: CallRole, delta: int) -> None:
        if call_role == CallRole.INITIAL_DRAFT:
            self._pending_initial_draft += delta
        elif call_role == CallRole.REPLAN_DRAFT:
            self._pending_replan_draft += delta
        elif call_role == CallRole.BOUNDED_REWRITE:
            self._pending_rewrite_retries += delta
        elif call_role == CallRole.TRANSIENT_RETRY:
            self._pending_transient_retries += delta

    def _commit_role_unlocked(self, call_role: CallRole) -> None:
        if call_role == CallRole.INITIAL_DRAFT:
            self._pending_initial_draft -= 1
            self._initial_draft_calls += 1
        elif call_role == CallRole.REPLAN_DRAFT:
            self._pending_replan_draft -= 1
            self._replan_draft_calls += 1
        elif call_role == CallRole.BOUNDED_REWRITE:
            self._pending_rewrite_retries -= 1
            self._rewrite_retries_used += 1
        elif call_role == CallRole.TRANSIENT_RETRY:
            self._pending_transient_retries -= 1
            self._transient_retries_used += 1

    def check_call_admission(
        self,
        call_role: CallRole,
        *,
        requires_http: bool = False,
        projected_pacing_sec: float = 0.0,
        provider_timeout_sec: Optional[float] = None,
    ) -> TurnAdmissionDecision:
        """Kiểm tra chỉ-đọc xem một lần gọi vai trò `call_role` có đủ điều kiện cấp phát hay không (`T-1`).

        Hàm này tuyệt đối không giữ chỗ và không làm thay đổi bất kỳ bộ đếm nào.
        """
        if call_role == CallRole.UNKNOWN:
            raise ValueError("TurnBudgetManager.check_call_admission không chấp nhận CallRole.UNKNOWN.")
        self._validate_pacing_and_timeout(projected_pacing_sec, provider_timeout_sec)

        with self._lock:
            role_denial = self._check_role_budget_unlocked(call_role)
            if role_denial is not None:
                code, msg = role_denial
                return TurnAdmissionDecision(
                    admitted=False,
                    reason_code=code,
                    details=msg,
                    verification_eligible=self._verification_eligible_unlocked(),
                )

            if self._session_coordinator is not None:
                sess_decision = self._session_coordinator.check_admission(requires_http)
                if not sess_decision.admitted:
                    return TurnAdmissionDecision(
                        admitted=False,
                        reason_code=sess_decision.reason_code,
                        details=sess_decision.details,
                        verification_eligible=self._verification_eligible_unlocked(),
                    )

            _, _, rem_for_llm = self._compute_remaining_times_unlocked(
                projected_pacing_sec=projected_pacing_sec
            )
            if rem_for_llm < self._config.min_call_timeout_sec:
                return TurnAdmissionDecision(
                    admitted=False,
                    reason_code="DUAL_DEADLINE_INSUFFICIENT_TIME",
                    details=(
                        f"Thời gian còn lại cho LLM ({rem_for_llm:.3f}s) nhỏ hơn "
                        f"min_call_timeout_sec ({self._config.min_call_timeout_sec:.3f}s)."
                    ),
                    verification_eligible=self._verification_eligible_unlocked(),
                )

            effective_timeout = (
                min(float(provider_timeout_sec), rem_for_llm)
                if provider_timeout_sec is not None
                else rem_for_llm
            )
            return TurnAdmissionDecision(
                admitted=True,
                reason_code="READ_ONLY_ADMITTED",
                details="Đủ điều kiện cấp lượt, cấp phiên và quỹ thời gian.",
                effective_timeout_sec=effective_timeout,
                verification_eligible=self._verification_eligible_unlocked(),
            )

    def reserve_call(
        self,
        call_role: CallRole,
        *,
        attempt_identity: Optional[ScopedAttemptIdentity] = None,
        requires_http: bool = False,
        projected_pacing_sec: float = 0.0,
        provider_timeout_sec: Optional[float] = None,
        request_digest: Optional[str] = None,
        scope: Optional[tuple[Any, ...]] = None,
    ) -> TurnAdmissionDecision:
        """Kiểm tra điều kiện cấp lượt + cấp phiên và giữ chỗ trước khi commit (`GA-T06-02`).

        Lưu ý: Hàm này KHÔNG làm tăng bất kỳ bộ đếm nào của `TurnBudgetState`. Nếu bước giữ chỗ
        tại `SessionBudgetCoordinator` bị từ chối hoặc lỗi, phần giữ chỗ cấp lượt được rollback ngay.
        """
        if call_role == CallRole.UNKNOWN:
            raise ValueError("TurnBudgetManager.reserve_call không chấp nhận CallRole.UNKNOWN.")
        self._validate_pacing_and_timeout(projected_pacing_sec, provider_timeout_sec)

        with self._lock:
            now_ts, _, _ = self._peek_clocks_unlocked()

            if attempt_identity is not None:
                if (
                    attempt_identity.tenant_id != self._tenant_id
                    or attempt_identity.session_id != self._session_id
                    or attempt_identity.session_epoch != self._session_epoch
                    or attempt_identity.turn_id != self._turn_id
                ):
                    raise ValueError(
                        "attempt_identity lệch ngữ cảnh (tenant_id, session_id, session_epoch, turn_id) với TurnBudgetManager."
                    )
                identity = attempt_identity
            else:
                identity = ScopedAttemptIdentity(
                    tenant_id=self._tenant_id,
                    session_id=self._session_id,
                    session_epoch=self._session_epoch,
                    turn_id=self._turn_id,
                    attempt_seq=self._next_attempt_seq,
                )

            key = identity.canonical_key
            effective_scope = scope if scope is not None else identity.scope_tuple
            existing_reg = self._identity_registry.get(key)
            if existing_reg is not None:
                prev_role, prev_digest, prev_scope = existing_reg
                if (
                    prev_role != call_role
                    or prev_digest != request_digest
                    or prev_scope != effective_scope
                ):
                    raise AttemptIdentityCollisionError(
                        f"Xung đột canonical_key '{key}' với metadata (role, request_digest, scope) khác."
                    )
                raise AttemptIdentityCollisionError(
                    f"Attempt '{key}' đã được đăng ký trước đó trong lượt."
                )

            role_denial = self._check_role_budget_unlocked(call_role)
            if role_denial is not None:
                code, msg = role_denial
                return TurnAdmissionDecision(
                    admitted=False,
                    reason_code=code,
                    details=msg,
                    verification_eligible=self._verification_eligible_unlocked(),
                )

            _, _, rem_for_llm = self._compute_remaining_times_unlocked(
                projected_pacing_sec=projected_pacing_sec
            )
            if rem_for_llm < self._config.min_call_timeout_sec:
                return TurnAdmissionDecision(
                    admitted=False,
                    reason_code="DUAL_DEADLINE_INSUFFICIENT_TIME",
                    details=(
                        f"Thời gian còn lại cho LLM ({rem_for_llm:.3f}s) nhỏ hơn "
                        f"min_call_timeout_sec ({self._config.min_call_timeout_sec:.3f}s)."
                    ),
                    verification_eligible=self._verification_eligible_unlocked(),
                )

            effective_timeout = (
                min(float(provider_timeout_sec), rem_for_llm)
                if provider_timeout_sec is not None
                else rem_for_llm
            )

            # Tạm giữ chỗ cấp lượt, sau đó khóa theo đúng thứ tự self._lock -> session_coordinator._lock.
            self._adjust_pending_role_unlocked(call_role, 1)
            self._identity_registry[key] = (call_role, request_digest, effective_scope)
            rolled_back = False
            try:
                if self._session_coordinator is not None:
                    sess_decision = self._session_coordinator.reserve_attempt(
                        identity,
                        requires_http,
                        call_role=call_role,
                        request_digest=request_digest,
                        scope=effective_scope,
                    )
                    if not sess_decision.admitted:
                        self._adjust_pending_role_unlocked(call_role, -1)
                        self._identity_registry.pop(key, None)
                        rolled_back = True
                        return TurnAdmissionDecision(
                            admitted=False,
                            reason_code=sess_decision.reason_code,
                            details=sess_decision.details,
                            verification_eligible=self._verification_eligible_unlocked(),
                        )
            except Exception:
                if not rolled_back:
                    self._adjust_pending_role_unlocked(call_role, -1)
                    self._identity_registry.pop(key, None)
                raise

            if attempt_identity is None:
                self._next_attempt_seq += 1
            else:
                self._next_attempt_seq = max(
                    self._next_attempt_seq,
                    attempt_identity.attempt_seq + 1,
                )

            ticket = TurnCallTicket(
                ticket_id=f"ticket-{key[:16]}",
                attempt_identity=identity,
                attempt_key=key,
                call_role=call_role,
                requires_http=requires_http,
                effective_timeout_sec=effective_timeout,
                reserved_at_monotonic=max(0.0, now_ts),
                committed=False,
                request_digest=request_digest,
            )
            self._tickets[key] = _TurnTicketTracking(
                ticket=ticket,
                pending=True,
                committed=False,
                cancelled=False,
                outcome_recorded=False,
                scope_tuple=effective_scope,
            )
            return TurnAdmissionDecision(
                admitted=True,
                reason_code="RESERVED",
                details="Đã giữ chỗ thành công ở cả cấp lượt và cấp phiên.",
                ticket=ticket,
                effective_timeout_sec=effective_timeout,
                verification_eligible=self._verification_eligible_unlocked(),
            )

    def commit_logical_call(self, ticket: TurnCallTicket) -> TurnCallTicket:
        """Chốt tiêu thụ đúng `1` logical call tại ranh giới gửi thực thi (không hoàn trả sau commit)."""
        with self._lock:
            tracking = self._tickets.get(ticket.attempt_key)
            if tracking is None:
                raise ValueError(f"Không tìm thấy ticket '{ticket.attempt_key}' để commit.")
            if tracking.cancelled:
                raise BudgetMutationAfterCommitError(
                    f"Ticket '{ticket.attempt_key}' đã bị hủy trước commit."
                )
            if tracking.committed:
                raise BudgetMutationAfterCommitError(
                    f"Ticket '{ticket.attempt_key}' đã được commit trước đó; cấm commit lặp."
                )

            call_start_ts = self._sync_local_overhead_unlocked()
            if self._session_coordinator is not None:
                self._session_coordinator.commit_logical_attempt(ticket.attempt_identity)

            self._commit_role_unlocked(ticket.call_role)
            self._active_committed_start_ts[ticket.attempt_key] = max(0.0, call_start_ts)
            committed_ticket = TurnCallTicket(
                ticket_id=ticket.ticket_id,
                attempt_identity=ticket.attempt_identity,
                attempt_key=ticket.attempt_key,
                call_role=ticket.call_role,
                requires_http=ticket.requires_http,
                effective_timeout_sec=ticket.effective_timeout_sec,
                reserved_at_monotonic=ticket.reserved_at_monotonic,
                committed=True,
                call_start_monotonic=max(0.0, call_start_ts),
                request_digest=ticket.request_digest,
            )
            tracking.ticket = committed_ticket
            tracking.pending = False
            tracking.committed = True
            return committed_ticket

    def cancel_uncommitted_call(self, ticket: TurnCallTicket) -> None:
        """Hủy giữ chỗ trước commit (0 tác dụng phụ lên bộ đếm `TurnBudgetState`)."""
        with self._lock:
            tracking = self._tickets.get(ticket.attempt_key)
            if tracking is None:
                raise ValueError(f"Không tìm thấy ticket '{ticket.attempt_key}' để hủy.")
            if tracking.committed:
                raise BudgetMutationAfterCommitError(
                    f"Ticket '{ticket.attempt_key}' đã commit; tuyệt đối cấm hủy hoặc hoàn trả ngân sách."
                )
            if tracking.cancelled:
                return

            if self._session_coordinator is not None:
                self._session_coordinator.cancel_uncommitted_reservation(ticket.attempt_identity)

            self._adjust_pending_role_unlocked(ticket.call_role, -1)
            tracking.pending = False
            tracking.cancelled = True

    def record_call_outcome(
        self,
        ticket: TurnCallTicket,
        *,
        pacing_sleep_ms: Optional[float] = None,
        call_wall_elapsed_ms: Optional[float] = None,
        timed_out_by_caller: bool = False,
    ) -> TurnBudgetSnapshot:
        """Ghi nhận thời lượng cuộc gọi đã commit, chỉ trừ `pacing_sleep_ms` hợp lệ đúng 1 lần.

        Args:
            ticket: Phiếu gọi đã commit.
            pacing_sleep_ms: Thời gian giãn nhịp (ms) từ `ProviderTelemetry` (hoặc `None`).
            call_wall_elapsed_ms: Thời gian wall-clock đo riêng của cuộc gọi (nếu không truyền sẽ
                tính từ `monotonic_clock() - call_start_monotonic`).
            timed_out_by_caller: `True` nếu caller hết timeout khiến worker nền đang bị treo.

        Returns:
            TurnBudgetSnapshot: Ảnh chụp ngân sách lượt sau khi cập nhật hai đồng hồ.
        """
        with self._lock:
            tracking = self._tickets.get(ticket.attempt_key)
            if tracking is None or not tracking.committed:
                raise ValueError(
                    f"Chỉ được ghi nhận kết quả thời gian cho ticket đã commit ('{ticket.attempt_key}')."
                )
            if tracking.outcome_recorded:
                raise BudgetMutationAfterCommitError(
                    f"Ticket '{ticket.attempt_key}' đã được ghi nhận outcome trước đó; cấm trừ pacing hai lần."
                )

            if call_wall_elapsed_ms is not None:
                if (
                    isinstance(call_wall_elapsed_ms, bool)
                    or not isinstance(call_wall_elapsed_ms, (int, float))
                    or not math.isfinite(float(call_wall_elapsed_ms))
                    or float(call_wall_elapsed_ms) < 0.0
                ):
                    raise ValueError("call_wall_elapsed_ms phải là số thực không âm hữu hạn.")
                call_wall_ms = float(call_wall_elapsed_ms)
                self._last_mark_ts = float(self._clock())
            else:
                end_ts = float(self._clock())
                start_ts = (
                    tracking.ticket.call_start_monotonic
                    if tracking.ticket.call_start_monotonic is not None
                    else self._last_mark_ts
                )
                call_wall_ms = max(0.0, (end_ts - start_ts) * 1000.0)
                self._last_mark_ts = end_ts

            is_valid_pacing = (
                pacing_sleep_ms is not None
                and not isinstance(pacing_sleep_ms, bool)
                and isinstance(pacing_sleep_ms, (int, float))
                and math.isfinite(float(pacing_sleep_ms))
                and 0.0 <= float(pacing_sleep_ms) <= call_wall_ms + _PACING_CONSISTENCY_TOLERANCE_MS
            )
            if is_valid_pacing:
                assert pacing_sleep_ms is not None
                charged_compute_ms = max(0.0, call_wall_ms - float(pacing_sleep_ms))
            else:
                # Pacing thiếu/hỏng/âm/NaN/vượt wall clock: tính bảo thủ vào cả hai đồng hồ.
                charged_compute_ms = call_wall_ms

            self._wall_elapsed_ms += call_wall_ms
            self._compute_elapsed_ms += charged_compute_ms
            self._active_committed_start_ts.pop(ticket.attempt_key, None)
            if timed_out_by_caller:
                self._has_unresolved_hung_call = True
            tracking.outcome_recorded = True
            return self._snapshot_unlocked()

    def _validate_replan_scope(
        self,
        *,
        scope_context: Optional[ReplanScopeContext] = None,
        tenant_id: Optional[str] = None,
        session_id: Optional[str] = None,
        session_epoch: Optional[int] = None,
        turn_id: Optional[str] = None,
        plan_id: Optional[str] = None,
        plan_revision: Optional[int] = None,
        approved_plan_sha256: Optional[str] = None,
        active_sku_id: Optional[str] = None,
    ) -> None:
        eff_tenant = scope_context.tenant_id if scope_context is not None else tenant_id
        eff_session = scope_context.session_id if scope_context is not None else session_id
        eff_epoch = scope_context.session_epoch if scope_context is not None else session_epoch
        eff_turn = scope_context.turn_id if scope_context is not None else turn_id
        eff_plan = scope_context.plan_id if scope_context is not None else plan_id
        eff_rev = scope_context.plan_revision if scope_context is not None else plan_revision
        eff_sha = (
            scope_context.approved_plan_sha256
            if scope_context is not None and scope_context.approved_plan_sha256 is not None
            else approved_plan_sha256
        )
        eff_sku = (
            scope_context.active_sku_id
            if scope_context is not None and scope_context.active_sku_id is not None
            else active_sku_id
        )

        if eff_tenant is not None and eff_tenant.strip() != self._tenant_id:
            raise ValueError(
                f"Replan intent lệch tenant_id: '{eff_tenant}' != '{self._tenant_id}'."
            )
        if eff_session is not None and eff_session.strip() != self._session_id:
            raise ValueError(
                f"Replan intent lệch session_id: '{eff_session}' != '{self._session_id}'."
            )
        if eff_epoch is not None:
            if isinstance(eff_epoch, bool) or eff_epoch != self._session_epoch:
                raise ValueError(
                    f"Replan intent lệch session_epoch: {eff_epoch} != {self._session_epoch}."
                )
        if eff_turn is not None and eff_turn.strip() != self._turn_id:
            raise ValueError(
                f"Replan intent lệch turn_id: '{eff_turn}' != '{self._turn_id}'."
            )
        if eff_plan is not None and eff_plan.strip() != self._plan_id:
            raise ValueError(
                f"Replan intent lệch plan_id: '{eff_plan}' != '{self._plan_id}'."
            )
        if eff_rev is not None and eff_rev != self._plan_revision:
            raise ValueError(
                f"Replan intent lệch plan_revision: {eff_rev} != {self._plan_revision}."
            )
        if self._approved_plan_sha256 is not None:
            if scope_context is not None and eff_sha is None:
                raise ValueError("ReplanScopeContext thiếu approved_plan_sha256 khi manager đã khóa hash.")
            if eff_sha is not None and eff_sha.strip() != self._approved_plan_sha256:
                raise ValueError(
                    "Replan intent lệch approved_plan_sha256 của StoryPlan hiện hành."
                )
        if self._active_sku_id is not None:
            if scope_context is not None and eff_sku is None:
                raise ValueError("ReplanScopeContext thiếu active_sku_id khi manager đã khóa SKU.")
            if eff_sku is not None and eff_sku.strip() != self._active_sku_id:
                raise ValueError(
                    f"Replan intent lệch active_sku_id: '{eff_sku}' != '{self._active_sku_id}'."
                )

    def check_prospective_replan_admission(
        self,
        intent: ReplanTransitionAccountingIntent,
        *,
        scope_context: Optional[ReplanScopeContext] = None,
        tenant_id: Optional[str] = None,
        session_id: Optional[str] = None,
        session_epoch: Optional[int] = None,
        turn_id: Optional[str] = None,
        plan_id: Optional[str] = None,
        plan_revision: Optional[int] = None,
        approved_plan_sha256: Optional[str] = None,
        active_sku_id: Optional[str] = None,
        projected_pacing_sec: float = 0.0,
        provider_timeout_sec: Optional[float] = None,
        requires_http: bool = False,
    ) -> TurnAdmissionDecision:
        """Kiểm tra tiền khả thi cho replan L1 mà KHÔNG đột biến `TurnBudgetState` (`GA-T06-04`, `GBI-T06-04`)."""
        self._validate_replan_scope(
            scope_context=scope_context,
            tenant_id=tenant_id,
            session_id=session_id,
            session_epoch=session_epoch,
            turn_id=turn_id,
            plan_id=plan_id,
            plan_revision=plan_revision,
            approved_plan_sha256=approved_plan_sha256,
            active_sku_id=active_sku_id,
        )
        if intent.consume_replan_credit and intent.from_topic_id == intent.to_topic_id:
            raise ValueError(
                f"Replan intent tiêu thụ credit không được có from_topic_id == to_topic_id ('{intent.from_topic_id}')."
            )
        self._validate_pacing_and_timeout(projected_pacing_sec, provider_timeout_sec)

        with self._lock:
            if intent.consume_replan_credit and not intent.already_accounted:
                if not self._approved_replan_policy.allow_tactical_replan:
                    return TurnAdmissionDecision(
                        admitted=False,
                        reason_code="REPLAN_POLICY_DENIED",
                        details="Chính sách StoryPlan.replan_policy không cho phép tactical replan.",
                        verification_eligible=self._verification_eligible_unlocked(),
                    )
                if self._replans_used + 1 > self.effective_R:
                    return TurnAdmissionDecision(
                        admitted=False,
                        reason_code="REPLAN_BUDGET_EXHAUSTED",
                        details=(
                            f"Đã chạm trần effective_R ({self._replans_used}/{self.effective_R})."
                        ),
                        verification_eligible=self._verification_eligible_unlocked(),
                    )

            role_denial = self._check_role_budget_unlocked(
                CallRole.REPLAN_DRAFT,
                assume_extra_replan=bool(intent.consume_replan_credit and not intent.already_accounted),
            )
            if role_denial is not None:
                code, msg = role_denial
                return TurnAdmissionDecision(
                    admitted=False,
                    reason_code=code,
                    details=msg,
                    verification_eligible=self._verification_eligible_unlocked(),
                )

            if self._session_coordinator is not None:
                sess_decision = self._session_coordinator.check_admission(requires_http)
                if not sess_decision.admitted:
                    return TurnAdmissionDecision(
                        admitted=False,
                        reason_code=sess_decision.reason_code,
                        details=sess_decision.details,
                        verification_eligible=self._verification_eligible_unlocked(),
                    )

            _, _, rem_for_llm = self._compute_remaining_times_unlocked(
                projected_pacing_sec=projected_pacing_sec
            )
            if rem_for_llm < self._config.min_call_timeout_sec:
                return TurnAdmissionDecision(
                    admitted=False,
                    reason_code="REPLAN_DEADLINE_INSUFFICIENT_TIME",
                    details=(
                        f"Thời gian còn lại dự kiến ({rem_for_llm:.3f}s) nhỏ hơn "
                        f"min_call_timeout_sec ({self._config.min_call_timeout_sec:.3f}s)."
                    ),
                    verification_eligible=self._verification_eligible_unlocked(),
                )

            effective_timeout = (
                min(float(provider_timeout_sec), rem_for_llm)
                if provider_timeout_sec is not None
                else rem_for_llm
            )
            return TurnAdmissionDecision(
                admitted=True,
                reason_code="PROSPECTIVE_REPLAN_ADMITTED",
                details="Đủ điều kiện policy, effective_R, M, session quota và dual deadlines cho replan.",
                effective_timeout_sec=effective_timeout,
                verification_eligible=self._verification_eligible_unlocked(),
            )

    def apply_replan_intent(
        self,
        intent: ReplanTransitionAccountingIntent,
        *,
        scope_context: Optional[ReplanScopeContext] = None,
        tenant_id: Optional[str] = None,
        session_id: Optional[str] = None,
        session_epoch: Optional[int] = None,
        turn_id: Optional[str] = None,
        plan_id: Optional[str] = None,
        plan_revision: Optional[int] = None,
        approved_plan_sha256: Optional[str] = None,
        active_sku_id: Optional[str] = None,
    ) -> TurnBudgetState:
        """Áp dụng ý định kế toán chuyển hướng L1 có kiểm scope đầy đủ và idempotency (`GA-T06-04`, `GBI-T06-04`).

        Args:
            intent: Ý định kế toán từ `BoundedReplanner`.
            scope_context: DTO ngữ cảnh 8 chiều đầy đủ (tùy chọn).
            tenant_id: Mã tenant để xác thực không lệch scope.
            session_id: Mã phiên để xác thực không lệch scope.
            session_epoch: Thế hệ phiên để xác thực không lệch scope.
            turn_id: Mã lượt logic để xác thực không lệch scope.
            plan_id: Mã kế hoạch để xác thực không lệch scope.
            plan_revision: Phiên bản kế hoạch để xác thực không lệch scope.
            approved_plan_sha256: Mã băm kế hoạch đã duyệt để phát hiện thay đổi nội dung cùng revision.
            active_sku_id: Mã SKU active hiện hành để chống áp nhầm SKU.

        Returns:
            TurnBudgetState: Trạng thái ngân sách mới sau khi áp dụng (hoặc giữ nguyên khi replay).

        Raises:
            ValueError: Khi lệch scope, xung đột cặp `(transition_id, idempotency_key)` hoặc
                vượt trần `effective_R`/bị policy từ chối.
        """
        self._validate_replan_scope(
            scope_context=scope_context,
            tenant_id=tenant_id,
            session_id=session_id,
            session_epoch=session_epoch,
            turn_id=turn_id,
            plan_id=plan_id,
            plan_revision=plan_revision,
            approved_plan_sha256=approved_plan_sha256,
            active_sku_id=active_sku_id,
        )
        if intent.consume_replan_credit and intent.from_topic_id == intent.to_topic_id:
            raise ValueError(
                f"Replan intent tiêu thụ credit không được có from_topic_id == to_topic_id ('{intent.from_topic_id}')."
            )

        with self._lock:
            prev_by_tid = self._applied_transitions_by_id.get(intent.transition_id)
            if prev_by_tid is not None:
                prev_ikey, prev_from, prev_to = prev_by_tid
                if (
                    prev_ikey == intent.idempotency_key
                    and prev_from == intent.from_topic_id
                    and prev_to == intent.to_topic_id
                ):
                    return self._build_state_unlocked()
                raise ValueError(
                    f"Xung đột idempotency cho transition_id='{intent.transition_id}': "
                    "tham số idempotency_key hoặc topic không khớp bản ghi trước."
                )

            if intent.idempotency_key is not None:
                prev_tid = self._applied_idempotency_keys.get(intent.idempotency_key)
                if prev_tid is not None and prev_tid != intent.transition_id:
                    raise ValueError(
                        f"Xung đột idempotency_key='{intent.idempotency_key}': "
                        f"đã gắn với transition_id='{prev_tid}', nay nhận '{intent.transition_id}'."
                    )

            if intent.consume_replan_credit and not intent.already_accounted:
                if not self._approved_replan_policy.allow_tactical_replan:
                    raise ValueError(
                        "Từ chối apply_replan_intent: StoryPlan.replan_policy không cho phép tactical replan."
                    )
                if self._replans_used + 1 > self.effective_R:
                    raise ValueError(
                        f"Từ chối apply_replan_intent: vượt trần effective_R ({self.effective_R})."
                    )
                self._replans_used += 1

            self._applied_transitions_by_id[intent.transition_id] = (
                intent.idempotency_key,
                intent.from_topic_id,
                intent.to_topic_id,
            )
            if intent.idempotency_key is not None:
                self._applied_idempotency_keys[intent.idempotency_key] = intent.transition_id
            return self._build_state_unlocked()

    def compute_transient_backoff_sec(self) -> float:
        """Tính thời gian backoff có trần `b = min(1.0, 0.25 * (2 ** transient_retries_used))`."""
        with self._lock:
            return min(
                _MAX_TRANSIENT_BACKOFF_SEC,
                _BASE_TRANSIENT_BACKOFF_SEC * (2 ** self._transient_retries_used),
            )

    def check_pre_backoff_admission(
        self,
        *,
        requires_http: bool = True,
        projected_pacing_sec: float = 0.0,
        provider_timeout_sec: Optional[float] = None,
    ) -> TurnAdmissionDecision:
        """Kiểm tra trước khi ngủ đủ `T`, `M`, quota phiên và `projected_after_backoff >= min_call_timeout` TRƯỚC khi ngủ."""
        self._validate_pacing_and_timeout(projected_pacing_sec, provider_timeout_sec)

        with self._lock:
            role_denial = self._check_role_budget_unlocked(CallRole.TRANSIENT_RETRY)
            if role_denial is not None:
                code, msg = role_denial
                return TurnAdmissionDecision(
                    admitted=False,
                    reason_code=code,
                    details=msg,
                    backoff_sec=0.0,
                    verification_eligible=self._verification_eligible_unlocked(),
                )

            if self._session_coordinator is not None:
                sess_decision = self._session_coordinator.check_admission(requires_http)
                if not sess_decision.admitted:
                    return TurnAdmissionDecision(
                        admitted=False,
                        reason_code=sess_decision.reason_code,
                        details=sess_decision.details,
                        backoff_sec=0.0,
                        verification_eligible=self._verification_eligible_unlocked(),
                    )

            backoff_sec = min(
                _MAX_TRANSIENT_BACKOFF_SEC,
                _BASE_TRANSIENT_BACKOFF_SEC * (2 ** self._transient_retries_used),
            )
            _, _, projected_after_backoff = self._compute_remaining_times_unlocked(
                projected_pacing_sec=projected_pacing_sec,
                extra_backoff_sec=backoff_sec,
            )
            if projected_after_backoff < self._config.min_call_timeout_sec:
                return TurnAdmissionDecision(
                    admitted=False,
                    reason_code="BACKOFF_DEADLINE_EXHAUSTED",
                    details=(
                        f"Sau backoff ({backoff_sec:.3f}s) và pacing ({projected_pacing_sec:.3f}s), "
                        f"thời gian còn lại ({projected_after_backoff:.3f}s) < "
                        f"min_call_timeout_sec ({self._config.min_call_timeout_sec:.3f}s)."
                    ),
                    backoff_sec=0.0,
                    verification_eligible=self._verification_eligible_unlocked(),
                )

            projected_timeout = (
                min(float(provider_timeout_sec), projected_after_backoff)
                if provider_timeout_sec is not None
                else projected_after_backoff
            )
            return TurnAdmissionDecision(
                admitted=True,
                reason_code="BACKOFF_ADMITTED",
                details="Đủ ngân sách và quỹ thời gian sau backoff dự kiến.",
                effective_timeout_sec=projected_timeout,
                backoff_sec=backoff_sec,
                verification_eligible=self._verification_eligible_unlocked(),
            )

    def execute_bounded_backoff(
        self,
        *,
        requires_http: bool = True,
        projected_pacing_sec: float = 0.0,
        provider_timeout_sec: Optional[float] = None,
    ) -> TurnAdmissionDecision:
        """Kiểm tra trước khi ngủ, ngủ ngoài lock rồi đọc lại clock và tái đánh giá `effective_timeout`."""
        pre_decision = self.check_pre_backoff_admission(
            requires_http=requires_http,
            projected_pacing_sec=projected_pacing_sec,
            provider_timeout_sec=provider_timeout_sec,
        )
        if not pre_decision.admitted:
            return pre_decision

        sleep_sec = float(pre_decision.backoff_sec or 0.0)
        if sleep_sec > 0.0:
            # Giải phóng hoàn toàn mọi khóa trước khi thực hiện sleep backoff.
            self._sleep_fn(sleep_sec)

        with self._lock:
            self._sync_local_overhead_unlocked()
            role_denial = self._check_role_budget_unlocked(CallRole.TRANSIENT_RETRY)
            if role_denial is not None:
                code, msg = role_denial
                return TurnAdmissionDecision(
                    admitted=False,
                    reason_code=code,
                    details=msg,
                    backoff_sec=sleep_sec,
                    verification_eligible=self._verification_eligible_unlocked(),
                )

            if self._session_coordinator is not None:
                sess_decision = self._session_coordinator.check_admission(requires_http)
                if not sess_decision.admitted:
                    return TurnAdmissionDecision(
                        admitted=False,
                        reason_code=sess_decision.reason_code,
                        details=sess_decision.details,
                        backoff_sec=sleep_sec,
                        verification_eligible=self._verification_eligible_unlocked(),
                    )

            _, _, rem_for_llm = self._compute_remaining_times_unlocked(
                projected_pacing_sec=projected_pacing_sec
            )
            if rem_for_llm < self._config.min_call_timeout_sec:
                return TurnAdmissionDecision(
                    admitted=False,
                    reason_code="POST_BACKOFF_DEADLINE_EXHAUSTED",
                    details=(
                        f"Sau khi ngủ backoff {sleep_sec:.3f}s, thời gian còn lại ({rem_for_llm:.3f}s) "
                        f"< min_call_timeout_sec ({self._config.min_call_timeout_sec:.3f}s)."
                    ),
                    backoff_sec=sleep_sec,
                    verification_eligible=self._verification_eligible_unlocked(),
                )

            effective_timeout = (
                min(float(provider_timeout_sec), rem_for_llm)
                if provider_timeout_sec is not None
                else rem_for_llm
            )
            return TurnAdmissionDecision(
                admitted=True,
                reason_code="POST_BACKOFF_ADMITTED",
                details="Hoàn tất backoff và đủ quỹ thời gian tái đánh giá cho TRANSIENT_RETRY.",
                effective_timeout_sec=effective_timeout,
                backoff_sec=sleep_sec,
                verification_eligible=self._verification_eligible_unlocked(),
            )

    def _snapshot_unlocked(self) -> TurnBudgetSnapshot:
        state = self._build_state_unlocked()
        _, peek_compute_ms, peek_wall_ms = self._peek_clocks_unlocked()
        rem_compute, rem_wall, rem_for_llm = self._compute_remaining_times_unlocked(
            compute_elapsed_ms=peek_compute_ms,
            wall_elapsed_ms=peek_wall_ms,
        )
        return TurnBudgetSnapshot(
            state=state,
            effective_max_replans=self.effective_R,
            pending_logical_reservations=self._pending_logical_total_unlocked(),
            compute_elapsed_ms=peek_compute_ms,
            wall_elapsed_ms=peek_wall_ms,
            remaining_compute_sec=max(0.0, rem_compute),
            remaining_wall_sec=max(0.0, rem_wall),
            remaining_for_llm_sec=max(0.0, rem_for_llm),
            verification_eligible=self._verification_eligible_unlocked(),
            is_last_call_boundary=state.is_logical_call_budget_exhausted,
            has_unresolved_hung_call=self._has_unresolved_hung_call,
        )

    def snapshot(self) -> TurnBudgetSnapshot:
        """Trả về ảnh chụp chỉ-đọc bất biến hiện tại của `TurnBudgetManager`."""
        with self._lock:
            return self._snapshot_unlocked()


__all__ = [
    "AttemptIdentityCollisionError",
    "AttemptLifecycleStage",
    "BudgetMutationAfterCommitError",
    "ReplanScopeContext",
    "ScopedAttemptIdentity",
    "SessionAdmissionDecision",
    "SessionBudgetConfig",
    "SessionBudgetCoordinator",
    "SessionBudgetSnapshot",
    "TurnAdmissionDecision",
    "TurnBudgetManager",
    "TurnBudgetSnapshot",
    "TurnCallTicket",
]
