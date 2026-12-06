"""Kiểm thử đơn vị cho quản trị ngân sách lượt/phiên, dual deadlines và backoff (`E04-T06`).

1. File này giải quyết vấn đề gì?
   Xác minh toàn diện các bất biến kế toán ngân sách (`TB-01..TB-20`) và dual deadlines
   (`DL-*`) trong `p06.agent.e04.budget_manager`, bao gồm `TurnBudgetManager`,
   `SessionBudgetCoordinator`, `ScopedAttemptIdentity`, `ReplanTransitionAccountingIntent`,
   trừ pacing 1 lần, backoff có trần và tranh chấp đa luồng slot cuối.
2. Trách nhiệm chính của module là gì?
   - Kiểm tra cô lập delimiter của `ScopedAttemptIdentity.canonical_key` và fail-closed
     khi va chạm `(role, request_digest, scope)`.
   - Kiểm tra tách bạch reserve vs commit (`GA-T06-02`), rollback khi session từ chối,
     cấm hoàn trả sau commit và trạng thái `Valid-Last-Call`.
   - Kiểm tra `check_prospective_replan_admission` (read-only) và `apply_replan_intent`
     (scope + idempotency `GA-T06-04`).
   - Kiểm tra dual deadlines với fake `monotonic_clock` / `sleep_fn`, xử lý pacing hợp lệ
     vs hỏng, và `DISPATCH_UNKNOWN_FENCED` giữ quota bảo thủ chỉ cập nhật 1 lần.
3. Module này liên kết với các thành phần nào?
   Kiểm thử `p06.agent.e04.budget_manager`, `p06.planning.bounded_replanner`,
   `p06.providers.base` (`TransportDispatchState`), và `p06.schemas.resilience`.
4. Input và output chính là gì?
   Input là cấu hình `C1`/`C2`/`B1`, fake clock/sleep và các luồng tranh chấp đồng thời;
   Output là kết quả `pytest` tất định 100%, không ngủ thật hay gọi mạng thật.
5. Có những constraints hoặc invariants quan trọng nào?
   Tuyệt đối không gọi API mạng thật, không sleep thật dài, và dọn sạch mọi thread qua `join()`.
"""

from __future__ import annotations

import math
import threading
from typing import Optional

import pytest

from p06.agent.e04.budget_manager import (
    AttemptIdentityCollisionError,
    AttemptLifecycleStage,
    BudgetMutationAfterCommitError,
    ReplanScopeContext,
    ScopedAttemptIdentity,
    SessionBudgetConfig,
    SessionBudgetCoordinator,
    TurnBudgetManager,
)
from p06.planning.bounded_replanner import ReplanTransitionAccountingIntent
from p06.providers.base import TransportDispatchState
from p06.schemas.resilience import (
    CallRole,
    ReplanFlexibilityPolicy,
    TurnBudgetConfig,
)


class _FakeClock:
    """Đồng hồ đơn điệu giả lập cho phép kiểm thử dual deadlines tất định không ngủ thật."""

    def __init__(self, initial: float = 100.0) -> None:
        self._now: float = initial

    def __call__(self) -> float:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += seconds

    def sleep(self, seconds: float) -> None:
        if seconds > 0.0:
            self._now += seconds


def _allow_replan_policy(max_replans_per_turn: int = 2) -> ReplanFlexibilityPolicy:
    return ReplanFlexibilityPolicy(
        allow_tactical_replan=True,
        allow_reorder_within_arc=True,
        allow_cross_arc_same_sku=True,
        max_replans_per_turn=max_replans_per_turn,
    )


# ---------------------------------------------------------------------------
# TB-01..TB-06: ScopedAttemptIdentity, Reserve/Commit & Worked Trace (C1/C2/B1)
# ---------------------------------------------------------------------------


def test_tb_scoped_attempt_identity_canonical_key_no_delimiter_collision_and_fail_closed() -> None:
    """`canonical_key` dùng canonical JSON SHA-256 chống va chạm `:`/`/` và chặn trùng metadata khác."""
    id_a = ScopedAttemptIdentity(
        tenant_id="tenant:a",
        session_id="sess/1",
        session_epoch=1,
        turn_id="turn:1",
        attempt_seq=0,
    )
    id_b = ScopedAttemptIdentity(
        tenant_id="tenant",
        session_id="a:sess/1",
        session_epoch=1,
        turn_id="turn:1",
        attempt_seq=0,
    )
    assert id_a.canonical_key != id_b.canonical_key
    assert len(id_a.canonical_key) == 64

    coord = SessionBudgetCoordinator(
        SessionBudgetConfig(max_logical_calls=10, max_actual_http_requests=10)
    )
    assert coord.reserve_attempt(
        id_a,
        requires_http=True,
        call_role=CallRole.INITIAL_DRAFT,
        request_digest="digest-1",
    ).admitted

    # Cùng canonical_key nhưng khác (role, request_digest) phải fail-closed.
    with pytest.raises(AttemptIdentityCollisionError):
        coord.reserve_attempt(
            id_a,
            requires_http=True,
            call_role=CallRole.BOUNDED_REWRITE,
            request_digest="digest-2",
        )

    # Trong TurnBudgetManager cũng chặn trùng attempt_identity với metadata khác.
    mgr = TurnBudgetManager(
        TurnBudgetConfig.c1_research_default(),
        tenant_id="tenant:a",
        session_id="sess/1",
        session_epoch=1,
        turn_id="turn:1",
    )
    d1 = mgr.reserve_call(
        CallRole.INITIAL_DRAFT,
        attempt_identity=id_a,
        request_digest="digest-1",
    )
    assert d1.admitted
    with pytest.raises(AttemptIdentityCollisionError):
        mgr.reserve_call(
            CallRole.BOUNDED_REWRITE,
            attempt_identity=id_a,
            request_digest="digest-2",
        )


def test_tb_reserve_vs_commit_cancel_rollback_and_no_refund_after_commit() -> None:
    """`reserve_call` chưa tăng `TurnBudgetState`; hủy trước commit = 0, cấm hoàn trả sau commit."""
    clock = _FakeClock()
    coord = SessionBudgetCoordinator(
        SessionBudgetConfig(max_logical_calls=2, max_actual_http_requests=2)
    )
    mgr = TurnBudgetManager(
        TurnBudgetConfig.c1_research_default(),
        session_coordinator=coord,
        monotonic_clock=clock,
        sleep_fn=clock.sleep,
    )

    with pytest.raises(ValueError):
        mgr.reserve_call(CallRole.UNKNOWN)

    # 1. Reserve không làm tăng TurnBudgetState, nhưng giữ pending ở SessionBudgetCoordinator.
    dec1 = mgr.reserve_call(CallRole.INITIAL_DRAFT, requires_http=True)
    assert dec1.admitted and dec1.ticket is not None
    assert mgr.state.initial_draft_calls == 0
    assert mgr.state.logical_calls_used == 0
    snap_s1 = coord.snapshot()
    assert snap_s1.logical_reservations_pending == 1
    assert snap_s1.http_reservations_pending == 1
    assert snap_s1.logical_calls_committed == 0

    # 2. Hủy trước commit -> trả nguyên trạng 0 cho cả turn lẫn session.
    mgr.cancel_uncommitted_call(dec1.ticket)
    assert mgr.state.logical_calls_used == 0
    snap_s2 = coord.snapshot()
    assert snap_s2.logical_reservations_pending == 0
    assert snap_s2.http_reservations_pending == 0
    assert snap_s2.logical_calls_committed == 0

    # 3. Reserve lại và commit -> tăng đúng 1 lần, cấm commit lặp hay hủy sau commit.
    dec2 = mgr.reserve_call(CallRole.INITIAL_DRAFT, requires_http=True)
    assert dec2.admitted and dec2.ticket is not None
    committed = mgr.commit_logical_call(dec2.ticket)
    assert committed.committed is True
    assert mgr.state.initial_draft_calls == 1
    assert mgr.state.logical_calls_used == 1
    assert coord.snapshot().logical_calls_committed == 1
    assert coord.snapshot().logical_reservations_pending == 0

    with pytest.raises(BudgetMutationAfterCommitError):
        mgr.commit_logical_call(dec2.ticket)
    with pytest.raises(BudgetMutationAfterCommitError):
        mgr.cancel_uncommitted_call(dec2.ticket)


def test_tb_rollback_turn_reservation_when_session_admission_fails() -> None:
    """Nếu SessionBudgetCoordinator từ chối ở bước giữ chỗ, TurnBudgetManager rollback 0 tác dụng phụ."""
    coord = SessionBudgetCoordinator(
        SessionBudgetConfig(max_logical_calls=10, max_actual_http_requests=0)
    )
    mgr = TurnBudgetManager(
        TurnBudgetConfig.c1_research_default(),
        session_coordinator=coord,
    )

    denied = mgr.reserve_call(CallRole.INITIAL_DRAFT, requires_http=True)
    assert not denied.admitted
    assert denied.reason_code == "SESSION_HTTP_BUDGET_EXHAUSTED"
    assert mgr.state.logical_calls_used == 0
    assert mgr.snapshot().pending_logical_reservations == 0

    # Non-HTTP vẫn dùng được nếu session logical budget còn chỗ.
    admitted = mgr.reserve_call(CallRole.INITIAL_DRAFT, requires_http=False)
    assert admitted.admitted


def test_tb_worked_trace_c1_and_valid_last_call_boundary() -> None:
    """Kiểm chứng dấu vết chuẩn `C1 (K=1,T=1,R=2,M=4)`: initial -> retry -> replan -> rewrite -> Valid-Last-Call."""
    clock = _FakeClock()
    coord = SessionBudgetCoordinator(
        SessionBudgetConfig(max_logical_calls=10, max_actual_http_requests=10)
    )
    mgr = TurnBudgetManager(
        TurnBudgetConfig.c1_research_default(),
        approved_replan_policy=_allow_replan_policy(2),
        session_coordinator=coord,
        tenant_id="t1",
        session_id="s1",
        plan_id="p1",
        plan_revision=1,
        turn_id="turn-1",
        monotonic_clock=clock,
        sleep_fn=clock.sleep,
    )

    # Call 1: INITIAL_DRAFT
    t1 = mgr.commit_logical_call(mgr.reserve_call(CallRole.INITIAL_DRAFT, requires_http=True).ticket)  # type: ignore[arg-type]
    clock.advance(0.5)
    mgr.record_call_outcome(t1, pacing_sleep_ms=0.0)
    assert mgr.state.logical_calls_used == 1

    # Call 2: TRANSIENT_RETRY
    t2 = mgr.commit_logical_call(mgr.reserve_call(CallRole.TRANSIENT_RETRY, requires_http=True).ticket)  # type: ignore[arg-type]
    clock.advance(0.5)
    mgr.record_call_outcome(t2, pacing_sleep_ms=0.0)
    assert mgr.state.transient_retries_used == 1
    assert mgr.state.logical_calls_used == 2

    # REPLAN_DRAFT bị chặn nếu chưa apply_replan_intent.
    no_replan_yet = mgr.reserve_call(CallRole.REPLAN_DRAFT, requires_http=True)
    assert not no_replan_yet.admitted
    assert no_replan_yet.reason_code == "REPLAN_DRAFT_WITHOUT_APPLIED_REPLAN"

    # Áp dụng intent replan L1 -> mở khóa 1 REPLAN_DRAFT.
    intent = ReplanTransitionAccountingIntent(
        transition_id="tr-01",
        from_topic_id="topic-a",
        to_topic_id="topic-b",
        consume_replan_credit=True,
        idempotency_key="idem-01",
    )
    mgr.apply_replan_intent(
        intent,
        tenant_id="t1",
        session_id="s1",
        plan_id="p1",
        plan_revision=1,
    )
    assert mgr.state.replans_used == 1

    # Call 3: REPLAN_DRAFT
    t3 = mgr.commit_logical_call(mgr.reserve_call(CallRole.REPLAN_DRAFT, requires_http=True).ticket)  # type: ignore[arg-type]
    clock.advance(0.5)
    mgr.record_call_outcome(t3, pacing_sleep_ms=0.0)
    assert mgr.state.replan_draft_calls == 1
    assert mgr.state.logical_calls_used == 3

    # Call 4: BOUNDED_REWRITE (Valid-Last-Call: logical_calls_used == M == 4)
    t4 = mgr.commit_logical_call(mgr.reserve_call(CallRole.BOUNDED_REWRITE, requires_http=True).ticket)  # type: ignore[arg-type]
    clock.advance(0.5)
    snap4 = mgr.record_call_outcome(t4, pacing_sleep_ms=0.0)
    assert snap4.state.logical_calls_used == 4
    assert snap4.is_last_call_boundary is True
    assert snap4.verification_eligible is True

    # Call thứ 5 phải bị chặn vì M=4 đã cạn.
    d5 = mgr.reserve_call(CallRole.BOUNDED_REWRITE, requires_http=True)
    assert not d5.admitted
    assert d5.reason_code == "TURN_LOGICAL_CALL_BUDGET_EXHAUSTED"
    assert d5.verification_eligible is True


def test_tb_effective_r_policy_prospective_readonly_and_replan_idempotency() -> None:
    """Kiểm tra `effective_R`, `check_prospective_replan_admission` (0 đột biến) và idempotency `GA-T06-04`."""
    clock = _FakeClock()
    # System max_replans=2 nhưng policy chỉ cho 1 -> effective_R = 1.
    mgr = TurnBudgetManager(
        TurnBudgetConfig.c2_research_default(),
        approved_replan_policy=_allow_replan_policy(1),
        tenant_id="t1",
        session_id="s1",
        plan_id="p1",
        plan_revision=2,
        monotonic_clock=clock,
    )
    assert mgr.effective_R == 1

    intent1 = ReplanTransitionAccountingIntent(
        transition_id="tr-1",
        from_topic_id="A",
        to_topic_id="B",
        consume_replan_credit=True,
        idempotency_key="k1",
    )

    # Prospective check không làm thay đổi TurnBudgetState.
    prosp = mgr.check_prospective_replan_admission(
        intent1,
        tenant_id="t1",
        session_id="s1",
        plan_id="p1",
        plan_revision=2,
        projected_pacing_sec=2.0,
    )
    assert prosp.admitted
    assert mgr.state.replans_used == 0
    assert mgr.state.logical_calls_used == 0

    # Sai scope phải fail-closed.
    with pytest.raises(ValueError):
        mgr.apply_replan_intent(intent1, tenant_id="other-tenant")
    with pytest.raises(ValueError):
        mgr.apply_replan_intent(intent1, plan_revision=1)

    # Apply + replay giống hệt -> chỉ tăng replans_used đúng 1 lần.
    s_after = mgr.apply_replan_intent(intent1, tenant_id="t1", session_id="s1", plan_id="p1", plan_revision=2)
    assert s_after.replans_used == 1
    s_replay = mgr.apply_replan_intent(intent1, tenant_id="t1", session_id="s1", plan_id="p1", plan_revision=2)
    assert s_replay.replans_used == 1

    # Xung đột idempotency_key hoặc transition_id phải bị từ chối.
    with pytest.raises(ValueError):
        mgr.apply_replan_intent(
            ReplanTransitionAccountingIntent(
                transition_id="tr-1",
                from_topic_id="A",
                to_topic_id="B",
                consume_replan_credit=True,
                idempotency_key="k-conflict",
            )
        )
    with pytest.raises(ValueError):
        mgr.apply_replan_intent(
            ReplanTransitionAccountingIntent(
                transition_id="tr-other",
                from_topic_id="A",
                to_topic_id="C",
                consume_replan_credit=True,
                idempotency_key="k1",
            )
        )

    # Replan thứ 2 vượt effective_R=1 -> prospective từ chối và apply ném lỗi.
    intent2 = ReplanTransitionAccountingIntent(
        transition_id="tr-2",
        from_topic_id="B",
        to_topic_id="C",
        consume_replan_credit=True,
        idempotency_key="k2",
    )
    prosp2 = mgr.check_prospective_replan_admission(intent2)
    assert not prosp2.admitted
    assert prosp2.reason_code == "REPLAN_BUDGET_EXHAUSTED"
    with pytest.raises(ValueError):
        mgr.apply_replan_intent(intent2)


def test_tb_deny_by_default_replan_policy_and_presets_b1_c1_ablation() -> None:
    """Chính sách mặc định `ReplanFlexibilityPolicy()` chặn replan; preset B1/C1_ablation khớp đặc tả."""
    mgr_b1 = TurnBudgetManager(TurnBudgetConfig.b1_offline())
    assert mgr_b1.effective_R == 0
    intent = ReplanTransitionAccountingIntent(
        transition_id="tr-b1",
        from_topic_id="A",
        to_topic_id="B",
        consume_replan_credit=True,
    )
    assert not mgr_b1.check_prospective_replan_admission(intent).admitted

    mgr_c1_ab = TurnBudgetManager(TurnBudgetConfig.c1_ablation_research_default())
    assert mgr_c1_ab.config.max_logical_calls == 5
    assert mgr_c1_ab.config.compute_deadline_sec == 20.0


# ---------------------------------------------------------------------------
# TB-15..TB-20: Session Quota, Unknown Dispatch, Rate Limit & Concurrency Race
# ---------------------------------------------------------------------------


def test_tb_session_unknown_dispatch_conservative_quota_and_single_late_observation() -> None:
    """`DISPATCH_UNKNOWN_FENCED` giữ quota bảo thủ, chỉ cập nhật 1 lần khi late observation và cấm double-count."""
    coord = SessionBudgetCoordinator(
        SessionBudgetConfig(max_logical_calls=5, max_actual_http_requests=1)
    )
    id1 = ScopedAttemptIdentity(
        tenant_id="t1", session_id="s1", session_epoch=1, turn_id="turn-1", attempt_seq=0
    )
    id2 = ScopedAttemptIdentity(
        tenant_id="t1", session_id="s1", session_epoch=1, turn_id="turn-1", attempt_seq=1
    )
    id3 = ScopedAttemptIdentity(
        tenant_id="t1", session_id="s1", session_epoch=1, turn_id="turn-1", attempt_seq=2
    )

    assert coord.reserve_attempt(id1, requires_http=True).admitted
    coord.commit_logical_attempt(id1)
    coord.reconcile_terminal(
        id1,
        dispatch_state=TransportDispatchState.DISPATCH_UNKNOWN_FENCED,
        fenced=True,
    )
    snap = coord.snapshot()
    assert snap.http_unreconciled_unknown == 1
    assert snap.actual_http_confirmed == 0
    assert snap.http_quota_used_conservative == 1
    assert coord.get_attempt_stage(id1) == AttemptLifecycleStage.FENCED

    # Trong khi unknown chưa giải tỏa, attempt HTTP tiếp theo phải bị từ chối.
    assert not coord.reserve_attempt(id2, requires_http=True).admitted

    # Late observation #1 xác nhận chưa gửi HTTP -> giải tỏa quota cho id2 và kết thúc stage TERMINAL_RECONCILED.
    coord.observe_transport_dispatch(id1, TransportDispatchState.NOT_DISPATCHED_CONFIRMED)
    assert coord.get_attempt_stage(id1) == AttemptLifecycleStage.TERMINAL_RECONCILED
    snap2 = coord.snapshot()
    assert snap2.http_unreconciled_unknown == 0
    assert snap2.actual_http_confirmed == 0

    # Late observation lần 2 trên cùng id1 phải bị cấm để tránh double-count.
    with pytest.raises(ValueError):
        coord.observe_transport_dispatch(id1, TransportDispatchState.DISPATCHED_CONFIRMED)

    # Bây giờ id2 được phép giữ chỗ, và xác nhận DISPATCHED_CONFIRMED -> id3 bị chặn.
    assert coord.reserve_attempt(id2, requires_http=True).admitted
    coord.commit_logical_attempt(id2)
    coord.observe_transport_dispatch(id2, TransportDispatchState.DISPATCHED_CONFIRMED)
    assert coord.snapshot().actual_http_confirmed == 1
    assert not coord.reserve_attempt(id3, requires_http=True).admitted


def test_tb_session_rate_limit_429_blocks_http_only_and_allows_non_http() -> None:
    """`mark_rate_limited()` chặn provider HTTP nhưng không chặn Mock non-HTTP khi còn logical budget."""
    coord = SessionBudgetCoordinator(
        SessionBudgetConfig(max_logical_calls=3, max_actual_http_requests=3)
    )
    coord.mark_rate_limited()
    assert coord.snapshot().rate_limited_429 is True
    assert not coord.check_admission(requires_http=True).admitted
    assert coord.check_admission(requires_http=False).admitted


def test_tb_multithreaded_last_slot_race_allows_exactly_one_winner() -> None:
    """8 luồng tranh chấp slot HTTP/logical cuối cùng qua `Barrier`: đúng 1 luồng thắng."""
    coord = SessionBudgetCoordinator(
        SessionBudgetConfig(max_logical_calls=1, max_actual_http_requests=1)
    )
    thread_count = 8
    barrier = threading.Barrier(thread_count)
    winners: list[int] = []
    lock = threading.Lock()

    def worker(idx: int) -> None:
        ident = ScopedAttemptIdentity(
            tenant_id="t1",
            session_id="s1",
            session_epoch=1,
            turn_id="turn-race",
            attempt_seq=idx,
        )
        barrier.wait(timeout=5.0)
        dec = coord.reserve_attempt(ident, requires_http=True, call_role=CallRole.INITIAL_DRAFT)
        if dec.admitted:
            with lock:
                winners.append(idx)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(thread_count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)
        assert not t.is_alive()

    assert len(winners) == 1
    assert coord.snapshot().logical_reservations_pending == 1
    assert coord.snapshot().http_reservations_pending == 1


# ---------------------------------------------------------------------------
# DL-01..DL-08: Dual Deadlines, Pacing Subtraction & Bounded Backoff
# ---------------------------------------------------------------------------


def test_dl_dual_deadlines_pacing_subtracted_once_and_invalid_pacing_conservative() -> None:
    """Pacing hợp lệ chỉ trừ 1 lần khỏi compute; pacing thiếu/âm/NaN/`> wall` tính vào cả hai đồng hồ."""
    clock = _FakeClock(initial=0.0)
    cfg = TurnBudgetConfig(
        max_rewrite_retries=2,
        max_transient_retries=1,
        max_replans=0,
        max_logical_calls=4,
        compute_deadline_sec=10.0,
        hard_wall_clock_deadline_sec=20.0,
        fallback_verification_reserve_sec=1.5,
        min_call_timeout_sec=1.0,
    )
    mgr = TurnBudgetManager(cfg, monotonic_clock=clock, sleep_fn=clock.sleep)

    # Call 1: wall=5.0s, pacing=4.0s -> compute=1.0s, wall=5.0s
    d1 = mgr.reserve_call(CallRole.INITIAL_DRAFT, provider_timeout_sec=12.0)
    assert d1.admitted and d1.ticket is not None
    # remaining_for_llm = min(10.0, 20.0) - 1.5 = 8.5 -> effective_timeout = min(12.0, 8.5) = 8.5
    assert d1.ticket.effective_timeout_sec == pytest.approx(8.5)
    t1 = mgr.commit_logical_call(d1.ticket)
    clock.advance(5.0)
    snap1 = mgr.record_call_outcome(t1, pacing_sleep_ms=4000.0)
    assert snap1.wall_elapsed_ms == pytest.approx(5000.0)
    assert snap1.compute_elapsed_ms == pytest.approx(1000.0)
    assert snap1.remaining_compute_sec == pytest.approx(9.0)
    assert snap1.remaining_wall_sec == pytest.approx(15.0)

    # Cấm ghi outcome lần 2 để trừ pacing hai lần.
    with pytest.raises(BudgetMutationAfterCommitError):
        mgr.record_call_outcome(t1, pacing_sleep_ms=4000.0)

    # Call 2: pacing bất hợp lệ (> wall + 1e-2, NaN, âm, None) phải tính bảo thủ vào cả Ec lẫn Ew.
    for bad_pacing in (None, -1.0, math.nan, math.inf, 9999.0):
        sub_clock = _FakeClock(initial=0.0)
        sub_mgr = TurnBudgetManager(cfg, monotonic_clock=sub_clock, sleep_fn=sub_clock.sleep)
        sub_t = sub_mgr.commit_logical_call(sub_mgr.reserve_call(CallRole.INITIAL_DRAFT).ticket)  # type: ignore[arg-type]
        sub_clock.advance(2.0)
        sub_snap = sub_mgr.record_call_outcome(sub_t, pacing_sleep_ms=bad_pacing)
        assert sub_snap.wall_elapsed_ms == pytest.approx(2000.0)
        assert sub_snap.compute_elapsed_ms == pytest.approx(2000.0)


def test_dl_pre_backoff_admission_rejects_without_sleeping_and_execute_backoff_recomputes_timeout() -> None:
    """`check_pre_backoff_admission` từ chối TRƯỚC khi ngủ nếu sau backoff/pacing không đủ `min_call_timeout`."""
    sleep_calls: list[float] = []
    clock = _FakeClock(initial=0.0)

    def tracking_sleep(sec: float) -> None:
        sleep_calls.append(sec)
        clock.advance(sec)

    cfg = TurnBudgetConfig(
        max_rewrite_retries=0,
        max_transient_retries=2,
        max_replans=0,
        max_logical_calls=3,
        compute_deadline_sec=5.0,
        hard_wall_clock_deadline_sec=8.0,
        fallback_verification_reserve_sec=1.5,
        min_call_timeout_sec=1.0,
    )
    mgr = TurnBudgetManager(cfg, monotonic_clock=clock, sleep_fn=tracking_sleep)

    # Tiêu tốn 2.4s trên cả hai đồng hồ -> Dc - Ec = 2.6s; backoff=0.25s, projected_pacing=0.0s
    # projected_after_backoff = 2.6 - 0.25 - 1.5 = 0.85s < 1.0s -> từ chối, 0 sleep!
    t1 = mgr.commit_logical_call(mgr.reserve_call(CallRole.INITIAL_DRAFT).ticket)  # type: ignore[arg-type]
    clock.advance(2.4)
    mgr.record_call_outcome(t1, pacing_sleep_ms=0.0)

    denied = mgr.execute_bounded_backoff(requires_http=False, projected_pacing_sec=0.0)
    assert not denied.admitted
    assert denied.reason_code == "BACKOFF_DEADLINE_EXHAUSTED"
    assert sleep_calls == []

    # Trường hợp đủ quỹ: Dc=10s, Ew=0s, projected_pacing=1.0s -> sau backoff 0.25s vẫn đủ thời gian.
    clock2 = _FakeClock(initial=0.0)
    sleeps2: list[float] = []

    def tracking_sleep2(sec: float) -> None:
        sleeps2.append(sec)
        clock2.advance(sec)

    cfg2 = TurnBudgetConfig(
        max_rewrite_retries=0,
        max_transient_retries=2,
        max_replans=0,
        max_logical_calls=3,
        compute_deadline_sec=10.0,
        hard_wall_clock_deadline_sec=10.0,
        fallback_verification_reserve_sec=1.5,
        min_call_timeout_sec=1.0,
    )
    mgr2 = TurnBudgetManager(cfg2, monotonic_clock=clock2, sleep_fn=tracking_sleep2)
    t_init = mgr2.commit_logical_call(mgr2.reserve_call(CallRole.INITIAL_DRAFT).ticket)  # type: ignore[arg-type]
    clock2.advance(2.0)
    mgr2.record_call_outcome(t_init, pacing_sleep_ms=0.0)

    # b = 0.25s, p = 1.0s, reserve = 1.5s -> remaining_for_llm = 10.0 - 2.25 - 1.0 - 1.5 = 5.25s
    ok_backoff = mgr2.execute_bounded_backoff(
        requires_http=False,
        projected_pacing_sec=1.0,
        provider_timeout_sec=20.0,
    )
    assert ok_backoff.admitted
    assert sleeps2 == [pytest.approx(0.25)]
    assert ok_backoff.backoff_sec == pytest.approx(0.25)
    assert ok_backoff.effective_timeout_sec == pytest.approx(5.25)
    snap2 = mgr2.snapshot()
    # Backoff được tính vào cả Ec lẫn Ew.
    assert snap2.compute_elapsed_ms == pytest.approx(2250.0)
    assert snap2.wall_elapsed_ms == pytest.approx(2250.0)


def test_dl_prospective_replan_checks_projected_pacing_and_wall_clock() -> None:
    """`check_prospective_replan_admission` từ chối khi `Dw - Ew - p - reserve < min_call_timeout`."""
    clock = _FakeClock(initial=0.0)
    cfg = TurnBudgetConfig(
        max_rewrite_retries=0,
        max_transient_retries=0,
        max_replans=1,
        max_logical_calls=2,
        compute_deadline_sec=10.0,
        hard_wall_clock_deadline_sec=10.0,
        fallback_verification_reserve_sec=1.5,
        min_call_timeout_sec=1.0,
    )
    mgr = TurnBudgetManager(
        cfg,
        approved_replan_policy=_allow_replan_policy(1),
        monotonic_clock=clock,
    )
    clock.advance(2.0)
    intent = ReplanTransitionAccountingIntent(
        transition_id="tr-pace",
        from_topic_id="A",
        to_topic_id="B",
        consume_replan_credit=True,
    )
    # Dw=10, Ew=2, p=6.0 -> 10 - 2 - 6 - 1.5 = 0.5 < 1.0 -> từ chối
    denied = mgr.check_prospective_replan_admission(intent, projected_pacing_sec=6.0)
    assert not denied.admitted
    assert denied.reason_code == "REPLAN_DEADLINE_INSUFFICIENT_TIME"
    # Pacing 4.0 -> 10 - 2 - 4 - 1.5 = 2.5 >= 1.0 -> chấp nhận
    allowed = mgr.check_prospective_replan_admission(intent, projected_pacing_sec=4.0)
    assert allowed.admitted
    assert allowed.effective_timeout_sec == pytest.approx(2.5)


def test_tb_read_only_checks_no_mutation_and_no_double_charge_in_flight() -> None:
    """F-02 / T-1: `check_call_admission`, prospective checks và `snapshot()` không đột biến clock và không tính trùng khi đang gọi."""
    clock = _FakeClock(initial=0.0)
    cfg = TurnBudgetConfig(
        max_rewrite_retries=1,
        max_transient_retries=1,
        max_replans=1,
        max_logical_calls=4,
        compute_deadline_sec=10.0,
        hard_wall_clock_deadline_sec=20.0,
        fallback_verification_reserve_sec=1.5,
        min_call_timeout_sec=1.0,
    )
    mgr = TurnBudgetManager(
        cfg,
        approved_replan_policy=_allow_replan_policy(1),
        monotonic_clock=clock,
        sleep_fn=clock.sleep,
    )
    intent = ReplanTransitionAccountingIntent(
        transition_id="tr-ro",
        from_topic_id="A",
        to_topic_id="B",
        consume_replan_credit=True,
    )

    # 1. Trước khi reserve/commit: tiến clock và gọi mọi hàm read-only nhiều lần không được chốt _last_mark_ts.
    clock.advance(0.4)
    ro1 = mgr.check_call_admission(CallRole.INITIAL_DRAFT, requires_http=False)
    ro2 = mgr.check_prospective_replan_admission(intent)
    ro3 = mgr.check_pre_backoff_admission(requires_http=False)
    snap_ro = mgr.snapshot()
    assert ro1.admitted and ro2.admitted and ro3.admitted
    assert snap_ro.wall_elapsed_ms == pytest.approx(400.0)
    assert mgr._last_mark_ts == pytest.approx(0.0)
    assert mgr._wall_elapsed_ms == pytest.approx(0.0)
    assert mgr._compute_elapsed_ms == pytest.approx(0.0)

    # 2. Khi cuộc gọi đã commit đang chạy (5.0s gồm 4.0s pacing): poll read-only giữa chừng KHÔNG được tính trùng hoặc đưa pacing vào compute!
    d1 = mgr.reserve_call(CallRole.INITIAL_DRAFT)
    assert d1.admitted and d1.ticket is not None
    t1 = mgr.commit_logical_call(d1.ticket)
    assert mgr._wall_elapsed_ms == pytest.approx(400.0)
    assert mgr._compute_elapsed_ms == pytest.approx(400.0)

    clock.advance(3.0)
    mid_ro = mgr.check_call_admission(CallRole.BOUNDED_REWRITE, requires_http=False)
    mid_prosp = mgr.check_prospective_replan_admission(intent)
    mid_backoff = mgr.check_pre_backoff_admission(requires_http=False)
    mid_snap = mgr.snapshot()
    assert mid_ro.admitted and mid_prosp.admitted and mid_backoff.admitted
    assert mid_snap.wall_elapsed_ms == pytest.approx(3400.0)
    assert mgr._wall_elapsed_ms == pytest.approx(400.0)
    assert mgr._compute_elapsed_ms == pytest.approx(400.0)

    clock.advance(2.0)
    final_snap = mgr.record_call_outcome(t1, pacing_sleep_ms=4000.0)
    # Tổng wall = 400 + 5000 = 5400ms; tổng compute = 400 + (5000 - 4000) = 1400ms.
    assert final_snap.wall_elapsed_ms == pytest.approx(5400.0)
    assert final_snap.compute_elapsed_ms == pytest.approx(1400.0)


def test_tb_invalid_provider_timeout_sec_rejected_across_admission_methods() -> None:
    """F-08: Mọi hàm admission/prospective/backoff từ chối `provider_timeout_sec` không hợp lệ."""
    clock = _FakeClock(initial=0.0)
    cfg = TurnBudgetConfig.c1_research_default()
    mgr = TurnBudgetManager(
        cfg,
        approved_replan_policy=_allow_replan_policy(1),
        monotonic_clock=clock,
        sleep_fn=clock.sleep,
    )
    intent = ReplanTransitionAccountingIntent(
        transition_id="tr-timeout-val",
        from_topic_id="A",
        to_topic_id="B",
        consume_replan_credit=True,
    )
    for bad_timeout in (0.0, -1.0, True, False, math.nan, math.inf):
        with pytest.raises(ValueError, match="provider_timeout_sec"):
            mgr.check_call_admission(CallRole.INITIAL_DRAFT, provider_timeout_sec=bad_timeout)
        with pytest.raises(ValueError, match="provider_timeout_sec"):
            mgr.reserve_call(CallRole.INITIAL_DRAFT, provider_timeout_sec=bad_timeout)
        with pytest.raises(ValueError, match="provider_timeout_sec"):
            mgr.check_prospective_replan_admission(intent, provider_timeout_sec=bad_timeout)
        with pytest.raises(ValueError, match="provider_timeout_sec"):
            mgr.check_pre_backoff_admission(provider_timeout_sec=bad_timeout)
        with pytest.raises(ValueError, match="provider_timeout_sec"):
            mgr.execute_bounded_backoff(provider_timeout_sec=bad_timeout)


def test_tb_complete_replan_scope_context_and_counterexamples() -> None:
    """`GBI-T06-04`: `ReplanScopeContext` khóa đủ 8 chiều và chặn các phản ví dụ lệch scope/hash/conflict."""
    sha_v1 = "a" * 64
    sha_v2 = "b" * 64
    mgr = TurnBudgetManager(
        TurnBudgetConfig.c1_research_default(),
        approved_replan_policy=_allow_replan_policy(2),
        tenant_id="t1",
        session_id="s1",
        session_epoch=2,
        plan_id="p1",
        plan_revision=1,
        turn_id="turn-cur",
        approved_plan_sha256=sha_v1,
        active_sku_id="SKU-A",
    )
    intent = ReplanTransitionAccountingIntent(
        transition_id="tr-scope-1",
        from_topic_id="tp-1",
        to_topic_id="tp-2",
        consume_replan_credit=True,
        idempotency_key="idem-scope-1",
    )
    valid_ctx = ReplanScopeContext(
        tenant_id="t1",
        session_id="s1",
        session_epoch=2,
        turn_id="turn-cur",
        plan_id="p1",
        plan_revision=1,
        approved_plan_sha256=sha_v1,
        active_sku_id="SKU-A",
    )

    # 1. Replan đầu tiên hợp lệ với R=0 ban đầu được phép prospective admission (0 đột biến).
    prosp = mgr.check_prospective_replan_admission(intent, scope_context=valid_ctx)
    assert prosp.admitted is True
    assert mgr.state.replans_used == 0

    # 2. Phản ví dụ: turn cũ, epoch cũ, SKU khác, hoặc plan content đổi tại cùng revision.
    bad_contexts = [
        valid_ctx.model_copy(update={"turn_id": "turn-old"}),
        valid_ctx.model_copy(update={"session_epoch": 1}),
        valid_ctx.model_copy(update={"active_sku_id": "SKU-B"}),
        valid_ctx.model_copy(update={"approved_plan_sha256": sha_v2}),
    ]
    for bad_ctx in bad_contexts:
        with pytest.raises(ValueError, match="lệch"):
            mgr.check_prospective_replan_admission(intent, scope_context=bad_ctx)
        with pytest.raises(ValueError, match="lệch"):
            mgr.apply_replan_intent(intent, scope_context=bad_ctx)
    assert mgr.state.replans_used == 0

    # 3. Áp dụng đúng ngữ cảnh -> R=1, replay cùng id -> giữ nguyên R=1, xung đột topic/key -> ValueError.
    st1 = mgr.apply_replan_intent(intent, scope_context=valid_ctx)
    assert st1.replans_used == 1
    st_replay = mgr.apply_replan_intent(intent, scope_context=valid_ctx)
    assert st_replay.replans_used == 1
    with pytest.raises(ValueError, match="Xung đột"):
        mgr.apply_replan_intent(
            ReplanTransitionAccountingIntent(
                transition_id="tr-scope-1",
                from_topic_id="tp-1",
                to_topic_id="tp-3",
                consume_replan_credit=True,
                idempotency_key="idem-scope-1",
            ),
            scope_context=valid_ctx,
        )
    assert mgr.state.replans_used == 1
