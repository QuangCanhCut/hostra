"""Node `emit_advisory_proposal` trong đồ thị 12-node `P06-E04`: phát hành L2 `StoryReplanProposal` và `DegradationSignal`.

1. File này giải quyết vấn đề gì?
   Xuất ra đề xuất chỉnh sửa kế hoạch cấp cố vấn L2 (`REVIEW_REQUIRED`, `auto_activate_permitted=False`)
   và tín hiệu suy giảm (`DegradationSignal`) một cách có kiểm soát, chống trùng lặp và chỉ
   khi thực sự có căn cứ quản trị/leo thang từ `BoundedReplanner`.
2. Trách nhiệm chính của module là gì?
   - Phát hành `new_proposal` và `degradation_signals` từ `ctx.pending_advisory_decision`.
   - Nếu chưa có `ctx.pending_advisory_decision` nhưng tồn tại sự thật quản trị xác nhận
     (`preserves_confirmed_governance_fact` / `triggers_advisory_proposal`) hoặc
     `ctx.infra_abort_threshold_reached`, gọi `BoundedReplanner.decide()` thuần hàm để lấy
     quyết định hợp lệ kèm chống trùng theo `ProposalHistorySnapshot`.
   - Ghi nhận `ProposalHistoryRecord` vào `deps.recovery_manager.record_proposal(...)` (nếu có).
3. Module này liên kết với các thành phần nào?
   Sử dụng `BoundedReplanner`, `ProposalHistoryRecord`, `ProposalSignaturePayload`,
   `E04RecoveryStateManager`, `build_replanner_inputs`, và `validate_e04_node_updates`.
4. Input và output chính là gì?
   Input là `AgentState`, `E04GraphRuntimeDeps`, `E04TurnExecutionContext`;
   Output là cập nhật `advisory_proposals`, `degradation_signals`, `node_trace`.
5. Có những constraints hoặc invariants quan trọng nào?
   - Tuyệt đối không tạo governance proposal chỉ từ lỗi hạ tầng đơn lẻ (503 / timeout / cạn `M`).
   - Tuyệt đối không tự bịa `existing_proposal_id` (chỉ lấy từ `ProposalHistorySnapshot` qua `BoundedReplanner`).
   - Luôn bảo đảm `auto_activate_permitted == False` (`StrictFalse`).
"""

from __future__ import annotations

from typing import Any

from p06.agent.e04.deps import E04GraphRuntimeDeps, E04TurnExecutionContext
from p06.agent.e04.nodes._common import (
    build_replanner_inputs,
    sync_topic_block_from_failure,
    validate_e04_node_updates,
)
from p06.agent.e04.routing import NODE_EMIT_ADVISORY_PROPOSAL
from p06.planning.blocked_topic_registry import RevalidationContext
from p06.planning.bounded_replanner import (
    BoundedReplanner,
    ReplanDecision,
    ReplanDecisionKind,
    ReplanSelectionRequest,
)
from p06.schemas.state import AgentState


def _resolve_advisory_decision(
    state: AgentState,
    deps: E04GraphRuntimeDeps,
    ctx: E04TurnExecutionContext,
) -> ReplanDecision | None:
    """Lấy `ReplanDecision` đã có hoặc truy vấn `BoundedReplanner` khi có căn cứ quản trị/infra abort."""
    if ctx.pending_advisory_decision is not None:
        return ctx.pending_advisory_decision

    failure = ctx.last_failure
    has_governance_basis = failure is not None and (
        failure.triggers_advisory_proposal
        or (failure.preserves_confirmed_governance_fact and failure.creates_topic_block_reason is not None)
    )
    if not ctx.infra_abort_threshold_reached and not has_governance_basis:
        return None

    from p06.agent.e04.failure_routing import E04FailurePriority, is_sku_ineligibility_failure

    sync_topic_block_from_failure(state, deps, ctx)
    ledger_snap, prop_hist, ack_hist, stall_state, registry = build_replanner_inputs(
        state,
        deps,
        ctx,
    )
    snap = ctx.current_snapshot
    sku_eligible = (
        False
        if is_sku_ineligibility_failure(failure)
        else (snap.view.is_eligible if snap is not None else True)
    )
    reval_ctx = None
    if snap is not None:
        reval_ctx = RevalidationContext(
            tenant_id=state.tenant_id,
            session_id=state.session_id,
            plan_id=state.story_plan.plan_id,
            plan_revision=state.story_plan.plan_revision,
            current_attempted_turn_index=ctx.sequence_index,
            ack_history=ack_hist,
            current_snapshot_versions_by_sku=((state.active_sku_id, snap.snapshot_versions),),
            sku_eligibility_by_sku=((state.active_sku_id, sku_eligible),),
        )

    budget_snap = ctx.budget_manager.snapshot()
    bs = budget_snap.state
    eff_r = bs.effective_max_replans(state.story_plan.replan_policy)
    # Mọi nhánh đi vào emit_advisory_proposal đều không thể quay lại thực thi L1 trong lượt này (`BLOCKING #2`).
    adv_budget_state = bs.validated_update(replans_used=max(bs.replans_used, eff_r))

    req = ReplanSelectionRequest(
        story_plan=state.story_plan,
        checkpoint=state.story_checkpoint,
        active_sku_id=state.active_sku_id,
        turn_id=ctx.turn_id,
        attempted_turn_index=ctx.sequence_index,
        evaluated_at=deps.clock.now(),
        completed_topic_ids=state.completed_topic_ids,
        topic_coverage=ctx.topic_coverage_snapshot,
        min_chunks_per_topic=deps.min_chunks_per_topic,
        ledger_snapshot=ledger_snap,
        proposal_history=prop_hist,
        budget_state=adv_budget_state,
        ack_history=ack_hist,
        stall_state=stall_state,
        revalidation_context=reval_ctx,
        sku_is_eligible=sku_eligible,
        infra_abort_threshold_reached=ctx.infra_abort_threshold_reached,
        is_replan_attempt=bool(has_governance_basis and sku_eligible),
        current_snapshot_versions=(snap.snapshot_versions if snap is not None else None),
    )
    try:
        dec = BoundedReplanner.decide(req, registry=registry)
        if dec.decision_kind == ReplanDecisionKind.L1_TACTICAL_REPLAN:
            dec = BoundedReplanner.decide(
                req.model_copy(update={"budget_state": bs.validated_update(replans_used=max(bs.replans_used, eff_r))}),
                registry=registry,
            )
    except ValueError:
        return None
    if deps.recovery_manager is not None:
        deps.recovery_manager.sync_stall_state(dec.updated_stall_state)
    ctx.pending_advisory_decision = dec
    return dec


def run_emit_advisory_proposal(
    state: AgentState,
    deps: E04GraphRuntimeDeps,
    ctx: E04TurnExecutionContext,
) -> dict[str, Any]:
    """Phát hành `StoryReplanProposal` (chỉ `REVIEW_REQUIRED`, `auto_activate_permitted=False`) và signals."""
    dec = _resolve_advisory_decision(state, deps, ctx)
    if dec is None:
        return validate_e04_node_updates(state, NODE_EMIT_ADVISORY_PROPOSAL, ctx, deps)

    if dec.new_proposal is not None:
        proposal = dec.new_proposal
        if proposal.auto_activate_permitted is not False:
            raise ValueError("StoryReplanProposal vi phạm bất biến auto_activate_permitted=False.")

        existing_ids = {p.proposal_id for p in ctx.advisory_proposals}
        if proposal.proposal_id not in existing_ids:
            ctx.advisory_proposals.append(proposal)

        if deps.recovery_manager is not None:
            known_ids = {
                rec.proposal.proposal_id
                for rec in deps.recovery_manager.proposal_history.records
            }
            if proposal.proposal_id not in known_ids:
                for rec in dec.updated_proposal_history.records:
                    if rec.proposal.proposal_id == proposal.proposal_id:
                        deps.recovery_manager.record_proposal(rec)
                        break

    existing_signal_ids = {s.signal_id for s in ctx.degradation_signals}
    for sig in dec.degradation_signals:
        if sig.signal_id not in existing_signal_ids:
            ctx.degradation_signals.append(sig)
            existing_signal_ids.add(sig.signal_id)

    bs_now = ctx.budget_manager.snapshot().state
    terminal_sku_exhausted = dec.should_terminate and (
        dec.decision_kind
        in {
            ReplanDecisionKind.ESCALATE_L2_NO_L1_ALTERNATIVE,
            ReplanDecisionKind.ESCALATE_L2_SKU_INELIGIBLE,
            ReplanDecisionKind.INFRA_ABORT_ADVISORY,
            ReplanDecisionKind.FAIL_CLOSED_UNCERTAIN,
            ReplanDecisionKind.CLEAN_SKU_EXHAUSTED,
        }
        or (ctx.last_failure is not None and ctx.last_failure.affects_entire_sku)
        or (
            dec.decision_kind == ReplanDecisionKind.ESCALATE_L2_POLICY_DENIED
            and bs_now.effective_max_replans(state.story_plan.replan_policy) == 0
            and ctx.last_failure is not None
            and ctx.last_failure.creates_topic_block_reason is not None
        )
    )
    if terminal_sku_exhausted:
        ctx.should_terminate = True
        ctx.blocked_incomplete = dec.decision_kind != ReplanDecisionKind.CLEAN_SKU_EXHAUSTED
        ctx.termination_reason = ctx.termination_reason or dec.details

    return validate_e04_node_updates(state, NODE_EMIT_ADVISORY_PROPOSAL, ctx, deps)
