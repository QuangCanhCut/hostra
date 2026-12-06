"""Node `check_repetition` trong đồ thị 12-node `P06-E04`: rà soát lặp và ghi nhận block novelty.

1. File này giải quyết vấn đề gì?
   Phát hiện lặp nguyên văn, lặp từ vựng hoặc lặp sự thật (`claim_id`) trên cửa sổ `played_history`
   mà không đẩy lượt nháp vào Window-W, đồng thời đăng ký `NOVELTY_EXHAUSTED_OR_REPETITION` vào
   `BlockedTopicRegistry` khi `RepetitionDetector` khuyến nghị `SWITCH_TOPIC`.
2. Trách nhiệm chính của module là gì?
   - Gọi `deps.repetition_detector.check(...)` (thuần hàm).
   - Bảo toàn 3 nhánh hành động `ALLOW`, `REWRITE`, `SWITCH_TOPIC`.
   - Khi `SWITCH_TOPIC`: thêm `topic_id` vào `ctx.excluded_topic_ids`, ghi nhận block vào
     `deps.recovery_manager.register_topic_block` (gắn provenance từ `AckGroundedHistorySnapshot`,
     tuyệt đối không đánh dấu chủ đề là đã hoàn tất), và gắn `E04FailurePriority.P6_REPETITION_SWITCH_TOPIC`.
3. Module này liên kết với các thành phần nào?
   Sử dụng `RepetitionDetector` / `RepetitionAction` (`p06.memory.repetition_detector`),
   `E04RecoveryStateManager`, `TopicBlockRequest`, `E04FailureClassifier` và `validate_e04_node_updates`.
4. Input và output chính là gì?
   Input là `AgentState.draft_candidate` (`DRAFT`) và `AgentState.played_history`;
   Output là cập nhật `draft_candidate`, `rewrite_budget`, `blocked_topics_snapshot`, `node_trace`.
5. Có những constraints hoặc invariants quan trọng nào?
   - Không bao giờ thêm lượt đang thử vào `played_history` hay `completed_topic_ids`.
   - Không tăng `rewrite_budget.retries_used` tại node kiểm tra.
"""

from __future__ import annotations

from typing import Any, Optional

from p06.agent.deps import RepetitionAttemptTrace
from p06.agent.e04.deps import E04GraphRuntimeDeps, E04TurnExecutionContext
from p06.agent.e04.failure_routing import E04ClassifiedFailure, E04FailurePriority
from p06.agent.e04.nodes._common import validate_e04_node_updates
from p06.agent.e04.routing import NODE_CHECK_REPETITION
from p06.memory.repetition_detector import RepetitionAction
from p06.planning.blocked_topic_registry import TopicBlockRequest
from p06.schemas.resilience import BlockKey, TopicBlockReason
from p06.schemas.state import AgentState, RewriteBudgetState


def _resolve_blocking_playback_seq(
    *,
    matched_turn_id: Optional[str],
    topic_id: str,
    deps: E04GraphRuntimeDeps,
) -> tuple[int, ...]:
    """Tìm `completed_playback_seq` gắn với lượt đã phát gây trùng lặp trong `AckGroundedHistorySnapshot`."""
    if deps.recovery_manager is None:
        return ()
    ack_snap = deps.recovery_manager.ack_tracker.to_snapshot()
    if ack_snap.total_completed_playbacks == 0 or not ack_snap.recent_records:
        return ()

    if matched_turn_id is not None:
        for rec in ack_snap.recent_records:
            if rec.turn_id == matched_turn_id:
                return (rec.completed_playback_seq,)

    matching_topic_seqs = [
        rec.completed_playback_seq
        for rec in ack_snap.recent_records
        if topic_id in rec.confirmed_topic_ids
    ]
    if matching_topic_seqs:
        return (matching_topic_seqs[-1],)

    return (ack_snap.recent_records[-1].completed_playback_seq,)


def run_check_repetition(
    state: AgentState,
    deps: E04GraphRuntimeDeps,
    ctx: E04TurnExecutionContext,
) -> dict[str, Any]:
    """Kiểm tra mức độ lặp của `draft_candidate` và ghi nhận block novelty nếu cần `SWITCH_TOPIC`."""
    candidate = state.draft_candidate
    if candidate is None:
        failure = E04ClassifiedFailure(
            priority=E04FailurePriority.P1_SECURITY_PLAN_RIGHTS,
            code="MISSING_DRAFT_CANDIDATE_FOR_REPETITION_CHECK",
            reason_codes=("MISSING_DRAFT_CANDIDATE_FOR_REPETITION_CHECK",),
            source_stage=NODE_CHECK_REPETITION,
            details="Thiếu draft_candidate khi bước vào check_repetition.",
        )
        ctx.last_failure = failure
        ctx.non_retryable_failure = failure.code
        return validate_e04_node_updates(state, NODE_CHECK_REPETITION, ctx, deps)

    played_chunk_ids = frozenset(
        turn.chunk_id for turn in state.played_history if turn.chunk_id is not None
    )
    if deps.recovery_manager is not None:
        ack_snap = deps.recovery_manager.ack_tracker.to_snapshot()
        played_chunk_ids = played_chunk_ids | frozenset(
            rec.chunk_id for rec in ack_snap.recent_records if rec.chunk_id is not None
        )

    rep_result = deps.repetition_detector.check(
        candidate_text=candidate.text,
        played_turns=state.played_history,
        candidate_chunk_id=(
            state.draft_chunk.chunk_id
            if state.draft_chunk is not None
            else candidate.source_chunk_id
        ),
        topic_id=state.selected_topic_id,
        sku_id=state.active_sku_id,
        intent=candidate.intent,
        candidate_claim_ids=ctx.covered_claim_ids,
        played_chunk_ids=played_chunk_ids,
    )
    ctx.last_repetition_result = rep_result
    ctx.repetition_checks.append(
        RepetitionAttemptTrace(
            attempt=state.rewrite_budget.retries_used,
            candidate_id=candidate.candidate_id,
            category=rep_result.category.value,
            recommended_action=rep_result.recommended_action.value,
            word_jaccard=rep_result.word_jaccard,
            ngram_jaccard=rep_result.ngram_jaccard,
            fact_overlap_ratio=rep_result.fact_overlap_ratio,
            reasons=rep_result.reasons,
        )
    )

    if rep_result.recommended_action == RepetitionAction.ALLOW:
        ctx.last_failure = None
        return validate_e04_node_updates(state, NODE_CHECK_REPETITION, ctx, deps)

    reasons = list(rep_result.reasons) or [f"REPETITION_{rep_result.category.value}"]
    ctx.last_failed_draft_text = candidate.text
    rejected_cand = candidate.mark_rejected(reasons, increment_rewrite=False)
    updated_budget = RewriteBudgetState(
        max_retries=state.rewrite_budget.max_retries,
        retries_used=state.rewrite_budget.retries_used,
        last_failure_reasons=reasons,
    )

    if rep_result.recommended_action == RepetitionAction.SWITCH_TOPIC:
        topic_id = state.selected_topic_id
        if topic_id is not None:
            ctx.excluded_topic_ids.add(topic_id)
            reasons.append(f"SWITCH_TOPIC_REQUESTED: loại trừ topic '{topic_id}'.")

            if deps.recovery_manager is not None and topic_id not in state.completed_topic_ids:
                ack_snap = deps.recovery_manager.ack_tracker.to_snapshot()
                seq_indices = _resolve_blocking_playback_seq(
                    matched_turn_id=rep_result.matched_turn_id,
                    topic_id=topic_id,
                    deps=deps,
                )
                block_key = BlockKey(
                    tenant_id=state.tenant_id,
                    session_id=state.session_id,
                    plan_id=state.story_plan.plan_id,
                    sku_id=state.active_sku_id,
                    plan_revision=state.story_plan.plan_revision,
                    topic_id=topic_id,
                )
                try:
                    if seq_indices:
                        mut = deps.recovery_manager.register_topic_block(
                            TopicBlockRequest(
                                block_key=block_key,
                                reason=TopicBlockReason.NOVELTY_EXHAUSTED_OR_REPETITION,
                                blocked_at_turn_index=ctx.sequence_index,
                                blocking_playback_seq_indices=seq_indices,
                                ack_history=ack_snap,
                                blocking_turn_ids=(ctx.turn_id,),
                                details="; ".join(reasons),
                            ),
                            completed_topic_ids=state.completed_topic_ids,
                        )
                    else:
                        mut = deps.recovery_manager.register_topic_block(
                            TopicBlockRequest(
                                block_key=block_key,
                                reason=TopicBlockReason.TEMPORARILY_UNAVAILABLE,
                                blocked_at_turn_index=ctx.sequence_index,
                                cooldown_until_turn_index=ctx.sequence_index,
                                blocking_turn_ids=(ctx.turn_id,),
                                details="; ".join(reasons),
                            ),
                            completed_topic_ids=state.completed_topic_ids,
                        )
                    if mut.applied and (mut.canonical_delta.added_entries or mut.canonical_delta.unblocked_keys):
                        ctx.blocked_topic_deltas.append(mut.canonical_delta)
                except ValueError:
                    pass

        ctx.last_failure = E04ClassifiedFailure(
            priority=E04FailurePriority.P6_REPETITION_SWITCH_TOPIC,
            code="REPETITION_SWITCH_TOPIC",
            reason_codes=tuple(reasons),
            source_stage=NODE_CHECK_REPETITION,
            details="; ".join(reasons),
            is_infra_fault=False,
            triggers_tactical_replan=True,
            creates_topic_block_reason=TopicBlockReason.NOVELTY_EXHAUSTED_OR_REPETITION,
            topic_block_details="; ".join(reasons),
        )
    else:
        ctx.last_failure = E04ClassifiedFailure(
            priority=E04FailurePriority.P7_RETRYABLE_CONTENT_OR_VERIFICATION,
            code=f"REPETITION_{rep_result.category.value}",
            reason_codes=tuple(reasons),
            source_stage=NODE_CHECK_REPETITION,
            details="; ".join(reasons),
            is_infra_fault=False,
            is_retryable_rewrite=True,
        )

    return validate_e04_node_updates(
        state,
        NODE_CHECK_REPETITION,
        ctx,
        deps,
        draft_candidate=rejected_cand,
        rewrite_budget=updated_budget,
    )
