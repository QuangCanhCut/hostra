"""Node `tactical_replan` trong đồ thị 12-node `P06-E04`: điều phối chuyển chủ đề L1 hoặc leo thang L2.

1. File này giải quyết vấn đề gì?
   Khi chủ đề đang sinh gặp bế tắc lặp (`SWITCH_TOPIC`) hoặc bị chặn ở tầng topic (T04 Case A /
   mâu thuẫn `TOPIC_LEVEL`), node này tìm phương án chuyển sang chủ đề khác trong cùng `StoryPlan`
   (`L1_TACTICAL_REPLAN`) hoặc leo thang cố vấn `L2` một cách tất định.
2. Trách nhiệm chính của module là gì?
   - Chạy `BoundedReplanner.decide(..., is_replan_attempt=True, registry=...)`.
   - Khi trả về `L1_TACTICAL_REPLAN`: chạy `check_prospective_replan_admission` với `ReplanScopeContext`;
     chỉ khi được chấp thuận mới gọi `apply_replan_intent`, cập nhật `selected_arc_id`/
     `selected_topic_id`, đặt `ctx.is_replan_draft = True`, xóa sạch `ctx.last_failed_draft_text = None`
     (bắt buộc nháp mới, không kế thừa văn bản chủ đề cũ) và kiểm `T-1` `CallRole.REPLAN_DRAFT`.
   - Khi bị từ chối hoặc leo thang (`ESCALATE_L2_*`, `BLOCKED_INCOMPLETE_NON_CLEAN`, ...): gắn
     `ctx.pending_advisory_decision` để đi thẳng theo nhánh thoát DAG không chu trình (`T-2`).
3. Module này liên kết với các thành phần nào?
   Sử dụng `BoundedReplanner`, `TurnBudgetManager`, `build_replan_scope_context`,
   `build_replanner_inputs`, và `validate_e04_node_updates`.
4. Input và output chính là gì?
   Input là `AgentState`, `E04GraphRuntimeDeps`, `E04TurnExecutionContext`;
   Output là cập nhật `selected_arc_id`, `selected_topic_id`, `degradation_signals`, `node_trace`.
5. Có những constraints hoặc invariants quan trọng nào?
   - `ctx.last_failed_draft_text` phải được xóa sạch về `None` khi chuyển sang chủ đề mới.
   - Không bao giờ áp dụng `apply_replan_intent` nếu `check_prospective_replan_admission` từ chối.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from p06.agent.e04.deps import E04GraphRuntimeDeps, E04TurnExecutionContext
from p06.agent.e04.failure_routing import (
    E04ClassifiedFailure,
    E04FailurePriority,
    is_sku_ineligibility_failure,
)
from p06.agent.e04.nodes._common import (
    MS_PER_SECOND_FLOAT,
    build_replan_scope_context,
    build_replanner_inputs,
    resolve_provider_admission_params,
    sync_topic_block_from_failure,
    validate_e04_node_updates,
)
from p06.agent.e04.routing import NODE_TACTICAL_REPLAN
from p06.planning.blocked_topic_registry import RevalidationContext
from p06.planning.bounded_replanner import (
    BoundedReplanner,
    ReplanDecisionKind,
    ReplanSelectionRequest,
)
from p06.schemas.resilience import CallRole, DegradationSignal, DegradationType
from p06.schemas.state import AgentState, RewriteBudgetState


def _build_l1_replan_signal(
    state: AgentState,
    ctx: E04TurnExecutionContext,
    *,
    transition_id: str,
    from_topic_id: str,
    to_topic_id: str,
    deps: E04GraphRuntimeDeps,
) -> DegradationSignal:
    """Tạo tín hiệu `REPLAN_L1_APPLIED` sau khi `apply_replan_intent` đã chốt thành công."""
    sig_digest = hashlib.sha256(
        json.dumps(
            {
                "turn_id": ctx.turn_id,
                "transition_id": transition_id,
                "from": from_topic_id,
                "to": to_topic_id,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()[:16]
    return DegradationSignal(
        signal_id=f"dsig-{sig_digest}",
        tenant_id=state.tenant_id,
        plan_id=state.story_plan.plan_id,
        turn_id=ctx.turn_id,
        session_id=state.session_id,
        active_sku_id=state.active_sku_id,
        degradation_type=DegradationType.REPLAN_L1_APPLIED,
        is_infra_fault=False,
        recommended_action="CONTINUE_WITH_L1_TOPIC",
        details=f"Tactical replan L1 chuyển từ '{from_topic_id}' sang '{to_topic_id}'.",
        created_at=deps.clock.now(),
    )


def run_tactical_replan(
    state: AgentState,
    deps: E04GraphRuntimeDeps,
    ctx: E04TurnExecutionContext,
) -> dict[str, Any]:
    """Thực thi điều phối L1 trong phạm vi kế hoạch hoặc chuẩn bị leo thang L2 / fallback."""
    t_start = float(deps.monotonic_clock())
    sync_topic_block_from_failure(state, deps, ctx)
    if state.selected_topic_id is not None:
        ctx.excluded_topic_ids.add(state.selected_topic_id)

    ledger_snap, prop_hist, ack_hist, stall_state, registry = build_replanner_inputs(
        state,
        deps,
        ctx,
    )
    snap = ctx.current_snapshot
    eval_time = deps.clock.now()
    ctx.transition_counter += 1
    transition_id = f"{ctx.turn_id}-replan-{ctx.transition_counter}"

    sku_eligible = (
        False
        if is_sku_ineligibility_failure(ctx.last_failure)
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

    req = ReplanSelectionRequest(
        story_plan=state.story_plan,
        checkpoint=state.story_checkpoint,
        active_sku_id=state.active_sku_id,
        turn_id=ctx.turn_id,
        attempted_turn_index=ctx.sequence_index,
        evaluated_at=eval_time,
        completed_topic_ids=state.completed_topic_ids,
        topic_coverage=ctx.topic_coverage_snapshot,
        min_chunks_per_topic=deps.min_chunks_per_topic,
        ledger_snapshot=ledger_snap,
        proposal_history=prop_hist,
        budget_state=ctx.budget_manager.state,
        ack_history=ack_hist,
        stall_state=stall_state,
        revalidation_context=reval_ctx,
        sku_is_eligible=sku_eligible,
        infra_abort_threshold_reached=ctx.infra_abort_threshold_reached,
        is_replan_attempt=True,
        transition_id=transition_id,
        current_snapshot_versions=(snap.snapshot_versions if snap is not None else None),
    )

    try:
        decision = BoundedReplanner.decide(req, registry=registry)
    except ValueError as exc:
        t_end = float(deps.monotonic_clock())
        ctx.retry_rewrite_replan_overhead_ms += max(0.0, (t_end - t_start) * MS_PER_SECOND_FLOAT)
        ctx.is_replan_draft = False
        ctx.non_retryable_failure = f"TACTICAL_REPLAN_INVALID: {exc}"
        ctx.last_failure = E04ClassifiedFailure(
            priority=E04FailurePriority.P1_SECURITY_PLAN_RIGHTS,
            code="TACTICAL_REPLAN_INVALID",
            reason_codes=("TACTICAL_REPLAN_INVALID",),
            source_stage=NODE_TACTICAL_REPLAN,
            details=str(exc),
        )
        return validate_e04_node_updates(
            state,
            NODE_TACTICAL_REPLAN,
            ctx,
            deps,
            draft_chunk=None,
            draft_candidate=None,
        )

    ctx.last_replan_decision = decision
    if deps.recovery_manager is not None:
        deps.recovery_manager.sync_stall_state(decision.updated_stall_state)

    if decision.decision_kind == ReplanDecisionKind.L1_TACTICAL_REPLAN:
        assert decision.accounting_intent is not None
        assert decision.selected_topic is not None and decision.selected_arc_id is not None
        intent = decision.accounting_intent
        scope_ctx = build_replan_scope_context(state, ctx)
        requires_http, projected_pacing, provider_timeout = resolve_provider_admission_params(deps)

        adm = ctx.budget_manager.check_prospective_replan_admission(
            intent,
            scope_context=scope_ctx,
            requires_http=requires_http,
            projected_pacing_sec=projected_pacing,
            provider_timeout_sec=provider_timeout,
        )
        if not adm.admitted:
            t_end = float(deps.monotonic_clock())
            ctx.retry_rewrite_replan_overhead_ms += max(0.0, (t_end - t_start) * MS_PER_SECOND_FLOAT)
            ctx.is_replan_draft = False
            prio = (
                E04FailurePriority.P2_AUTH_CONFIG_RATE_OR_SESSION_QUOTA
                if adm.reason_code.startswith("SESSION_")
                else E04FailurePriority.P3_BUDGET_OR_DEADLINE_EXHAUSTED
            )
            prev_fail = ctx.last_failure
            prev_gov = prev_fail.preserves_confirmed_governance_fact if prev_fail is not None else False
            prev_gov_reasons = prev_fail.confirmed_governance_reasons if prev_fail is not None else ()
            ctx.last_failure = E04ClassifiedFailure(
                priority=prio,
                code=adm.reason_code,
                reason_codes=(adm.reason_code,),
                source_stage=NODE_TACTICAL_REPLAN,
                details=adm.details,
                is_infra_fault=(adm.reason_code == "SESSION_RATE_LIMITED_429"),
                triggers_advisory_proposal=(
                    prev_gov or (prev_fail.triggers_advisory_proposal if prev_fail is not None else False)
                ),
                affects_entire_sku=(prev_fail.affects_entire_sku if prev_fail is not None else False),
                creates_topic_block_reason=(
                    prev_fail.creates_topic_block_reason if prev_fail is not None else None
                ),
                topic_block_details=(prev_fail.topic_block_details if prev_fail is not None else None),
                preserves_confirmed_governance_fact=prev_gov,
                confirmed_governance_reasons=prev_gov_reasons,
            )
            ctx.non_retryable_failure = f"{adm.reason_code}: {adm.details}"
            is_session_stop = adm.reason_code.startswith("SESSION_")
            ctx.should_terminate = is_session_stop
            ctx.blocked_incomplete = True
            ctx.termination_reason = adm.details if is_session_stop else ctx.termination_reason
            return validate_e04_node_updates(
                state,
                NODE_TACTICAL_REPLAN,
                ctx,
                deps,
                draft_chunk=None,
                draft_candidate=None,
            )

        ctx.budget_manager.apply_replan_intent(intent, scope_context=scope_ctx)
        ctx.selected_topic = decision.selected_topic
        ctx.selected_arc_id = decision.selected_arc_id
        ctx.next_topic_id_hint = decision.next_topic_id_after_selection
        ctx.next_arc_id_hint = decision.next_arc_id_after_selection
        ctx.is_replan_draft = True
        ctx.replan_transition_id = intent.transition_id
        ctx.last_failed_draft_text = None
        ctx.original_draft_candidate = None
        ctx.last_repetition_result = None
        ctx.last_guardrail_bundle = None
        ctx.last_failure = None
        ctx.pending_retry_request = None
        ctx.transient_retry_active = False
        ctx.degradation_signals.append(
            _build_l1_replan_signal(
                state,
                ctx,
                transition_id=intent.transition_id,
                from_topic_id=intent.from_topic_id,
                to_topic_id=intent.to_topic_id,
                deps=deps,
            )
        )
        t_end = float(deps.monotonic_clock())
        ctx.retry_rewrite_replan_overhead_ms += max(0.0, (t_end - t_start) * MS_PER_SECOND_FLOAT)
        return validate_e04_node_updates(
            state,
            NODE_TACTICAL_REPLAN,
            ctx,
            deps,
            selected_arc_id=decision.selected_arc_id,
            selected_topic_id=decision.selected_topic.topic_id,
            draft_chunk=None,
            draft_candidate=None,
            rewrite_budget=RewriteBudgetState(
                max_retries=state.rewrite_budget.max_retries,
                retries_used=state.rewrite_budget.retries_used,
                last_failure_reasons=[],
            ),
        )

    # Không tìm được phương án L1 hoặc leo thang L2 / infra abort / fail-closed.
    t_end = float(deps.monotonic_clock())
    ctx.retry_rewrite_replan_overhead_ms += max(0.0, (t_end - t_start) * MS_PER_SECOND_FLOAT)
    ctx.is_replan_draft = False
    ctx.should_terminate = True
    ctx.clean_exhausted = decision.decision_kind == ReplanDecisionKind.CLEAN_SKU_EXHAUSTED
    ctx.blocked_incomplete = not ctx.clean_exhausted
    ctx.termination_reason = decision.details
    ctx.pending_advisory_decision = decision
    if decision.decision_kind in {
        ReplanDecisionKind.INFRA_ABORT_ADVISORY,
        ReplanDecisionKind.FAIL_CLOSED_UNCERTAIN,
    }:
        ctx.non_retryable_failure = f"{decision.decision_kind.value}: {decision.details}"

    return validate_e04_node_updates(
        state,
        NODE_TACTICAL_REPLAN,
        ctx,
        deps,
        draft_chunk=None,
        draft_candidate=None,
    )
