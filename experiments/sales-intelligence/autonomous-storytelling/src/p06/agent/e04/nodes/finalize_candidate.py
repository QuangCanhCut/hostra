"""Node `finalize_candidate` trong đồ thị 12-node `P06-E04`: chốt kết quả và siết deadline cuối.

1. File này giải quyết vấn đề gì?
   Bảo đảm mọi ứng viên đi ra khỏi đồ thị đều thỏa mãn ngưỡng thời gian cứng (`hard_wall_clock`
   và `compute_deadline`), đồng bộ trạng thái `AgentTurnOutcome`, và tuyệt đối không làm biến đổi
   lịch sử phát sóng hoặc tiến độ chủ đề trước khi nhận `PlaybackCompleted` ACK.
2. Trách nhiệm chính của module là gì?
   - Kiểm tra hạn chót lần cuối qua `ctx.budget_manager.snapshot()`: nếu `remaining_wall_sec <= 0`
     hoặc compute còn lại `< 0`, hủy/gỡ `verified_candidate` về `None`, đặt `SAFE_ABORT_NO_CANDIDATE`
     và `TIME_BUDGET_EXHAUSTED`.
   - Ngược lại chốt `FALLBACK_PREAPPROVED` / `VERIFIED_READY` / `SAFE_ABORT_NO_CANDIDATE` nhất quán.
   - Giữ nguyên phân biệt `ctx.clean_exhausted` vs `ctx.blocked_incomplete` trong `ctx`.
3. Module này liên kết với các thành phần nào?
   Sử dụng `TurnBudgetManager.snapshot()`, `AgentTurnOutcome`, `CandidateVerificationStatus`,
   và `validate_e04_node_updates()`.
4. Input và output chính là gì?
   Input là `AgentState`, `E04GraphRuntimeDeps`, `E04TurnExecutionContext`;
   Output là bản cập nhật cuối `turn_outcome`, `draft_candidate=None`, `verified_candidate`, `node_trace`.
5. Có những constraints hoặc invariants quan trọng nào?
   - `I-03` & `I-06`: Tuyệt đối không sửa `played_history`, `completed_topic_ids`,
     `story_checkpoint`, hay `active_sku_id`.
   - Ứng viên đến sau khi hết deadline cứng phải bị loại bỏ (`SAFE_ABORT_NO_CANDIDATE`).
"""

from __future__ import annotations

from typing import Any

from p06.agent.e04.deps import E04GraphRuntimeDeps, E04TurnExecutionContext
from p06.agent.e04.nodes._common import validate_e04_node_updates
from p06.agent.e04.routing import NODE_FINALIZE_CANDIDATE
from p06.schemas.candidate import CandidateVerificationStatus
from p06.schemas.state import AgentState, AgentTurnOutcome


def run_finalize_candidate(
    state: AgentState,
    deps: E04GraphRuntimeDeps,
    ctx: E04TurnExecutionContext,
) -> dict[str, Any]:
    """Kiểm định deadline cuối lượt và chốt `AgentTurnOutcome` hợp lệ trước `END`."""
    budget_snap = ctx.budget_manager.snapshot()
    compute_remaining_sec = (
        budget_snap.state.compute_deadline_sec - (budget_snap.compute_elapsed_ms / 1000.0)
    )
    hard_deadline_expired = budget_snap.remaining_wall_sec <= 0.0 or compute_remaining_sec <= 0.0

    if state.verified_candidate is not None and hard_deadline_expired:
        ctx.used_fallback = False
        ctx.covered_claim_ids = ()
        ctx.next_topic_id_hint = None
        ctx.next_arc_id_hint = None
        ctx.verification_provenance = None
        ctx.non_retryable_failure = "TIME_BUDGET_EXHAUSTED"
        return validate_e04_node_updates(
            state,
            NODE_FINALIZE_CANDIDATE,
            ctx,
            deps,
            draft_candidate=None,
            verified_candidate=None,
            turn_outcome=AgentTurnOutcome.SAFE_ABORT_NO_CANDIDATE,
        )

    verified = state.verified_candidate
    if (
        verified is not None
        and verified.verification_status == CandidateVerificationStatus.VERIFIED
        and verified.is_ready_for_tts()
    ):
        if ctx.used_fallback:
            ctx.covered_claim_ids = ()
            ctx.next_topic_id_hint = None
            ctx.next_arc_id_hint = None
            outcome = AgentTurnOutcome.FALLBACK_PREAPPROVED
        else:
            outcome = AgentTurnOutcome.VERIFIED_READY
        return validate_e04_node_updates(
            state,
            NODE_FINALIZE_CANDIDATE,
            ctx,
            deps,
            draft_candidate=None,
            verified_candidate=verified,
            turn_outcome=outcome,
        )

    ctx.used_fallback = False
    ctx.covered_claim_ids = ()
    ctx.next_topic_id_hint = None
    ctx.next_arc_id_hint = None
    ctx.verification_provenance = None
    return validate_e04_node_updates(
        state,
        NODE_FINALIZE_CANDIDATE,
        ctx,
        deps,
        draft_candidate=None,
        verified_candidate=None,
        turn_outcome=AgentTurnOutcome.SAFE_ABORT_NO_CANDIDATE,
    )
