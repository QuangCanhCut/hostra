"""Node `plan_chunk` trong đồ thị 12-node `P06-E04`: điều phối `BoundedReplanner` và kiểm `T-1`.

1. File này giải quyết vấn đề gì?
   Chọn chủ đề kế tiếp cho `active_sku_id` dựa trên `BoundedReplanner.decide()` cùng sổ cái
   `BlockedTopicRegistry`, xử lý `CONTINUE_NATURAL`, `L1_TACTICAL_REPLAN` có kiểm định phạm vi
   `ReplanScopeContext`, `CLEAN_SKU_EXHAUSTED`, `BLOCKED_INCOMPLETE_NON_CLEAN`, và leo thang `L2`.
2. Trách nhiệm chính của module là gì?
   - Chuẩn bị `ReplanSelectionRequest` từ `recovery_manager` (hoặc tái dựng an toàn khi độc lập).
   - Xử lý mọi `ReplanDecisionKind`: kiểm tra `check_prospective_replan_admission` +
     `apply_replan_intent` khi gặp `L1_TACTICAL_REPLAN`; kiểm tra chỉ-đọc `T-1`
     (`check_call_admission`) trước khi rẽ sang `draft_chunk`.
3. Module này liên kết với các thành phần nào?
   Sử dụng `BoundedReplanner`, `ReplanSelectionRequest`, `ReplanDecisionKind`, `TurnBudgetManager`,
   `build_replan_scope_context`, `build_replanner_inputs`, và `validate_e04_node_updates`.
4. Input và output chính là gì?
   Input là `AgentState`, `E04GraphRuntimeDeps`, `E04TurnExecutionContext`;
   Output là bản cập nhật `selected_arc_id`, `selected_topic_id`, `degradation_signals`, `node_trace`.
5. Có những constraints hoặc invariants quan trọng nào?
   - `CONTINUE_NATURAL` tiêu thụ `0 R`.
   - `L1_TACTICAL_REPLAN` chỉ trừ `R` khi `check_prospective_replan_admission` đạt và
     `apply_replan_intent` xác nhận với đầy đủ `ReplanScopeContext`.
   - Luôn chạy `T-1` `check_call_admission` trước khi cho phép vào `draft_chunk`.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from p06.agent.e04.deps import E04GraphRuntimeDeps, E04TurnExecutionContext
from p06.agent.e04.failure_routing import E04ClassifiedFailure, E04FailurePriority
from p06.agent.e04.nodes._common import (
    build_replan_scope_context,
    build_replanner_inputs,
    resolve_provider_admission_params,
    validate_e04_node_updates,
)
from p06.agent.e04.routing import NODE_PLAN_CHUNK
from p06.planning.blocked_topic_registry import RevalidationContext
from p06.planning.bounded_replanner import (
    BoundedReplanner,
    ReplanDecisionKind,
    ReplanSelectionRequest,
)
from p06.schemas.resilience import CallRole, DegradationSignal, DegradationType
from p06.schemas.state import AgentState


def _build_l1_signal(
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
        details=f"Đã áp dụng L1 tactical replan từ '{from_topic_id}' sang '{to_topic_id}'.",
        created_at=deps.clock.now(),
    )


def run_plan_chunk(
    state: AgentState,
    deps: E04GraphRuntimeDeps,
    ctx: E04TurnExecutionContext,
) -> dict[str, Any]:
    """Điều phối chọn chủ đề đầu lượt hoặc phát hiện cạn/leo thang từ `BoundedReplanner`."""
    ledger_snap, prop_hist, ack_hist, stall_state, registry = build_replanner_inputs(
        state,
        deps,
        ctx,
    )
    snap = ctx.current_snapshot
    eval_time = deps.clock.now()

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
            sku_eligibility_by_sku=((state.active_sku_id, snap.view.is_eligible),),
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
        sku_is_eligible=(snap.view.is_eligible if snap is not None else True),
        infra_abort_threshold_reached=ctx.infra_abort_threshold_reached,
        is_replan_attempt=False,
        current_snapshot_versions=(snap.snapshot_versions if snap is not None else None),
    )

    try:
        decision = BoundedReplanner.decide(req, registry=registry)
    except ValueError as exc:
        ctx.last_failure = E04ClassifiedFailure(
            priority=E04FailurePriority.P1_SECURITY_PLAN_RIGHTS,
            code="REPLAN_SELECTION_INVALID",
            reason_codes=("REPLAN_SELECTION_INVALID",),
            source_stage=NODE_PLAN_CHUNK,
            details=str(exc),
        )
        ctx.non_retryable_failure = f"REPLAN_SELECTION_INVALID: {exc}"
        ctx.selected_topic = None
        ctx.selected_arc_id = None
        return validate_e04_node_updates(
            state,
            NODE_PLAN_CHUNK,
            ctx,
            deps,
            selected_arc_id=None,
            selected_topic_id=None,
        )

    ctx.last_replan_decision = decision
    if deps.recovery_manager is not None:
        deps.recovery_manager.sync_stall_state(decision.updated_stall_state)

    if decision.decision_kind == ReplanDecisionKind.CLEAN_SKU_EXHAUSTED:
        ctx.should_terminate = True
        ctx.clean_exhausted = True
        ctx.blocked_incomplete = False
        ctx.termination_reason = decision.details
        ctx.selected_topic = None
        ctx.selected_arc_id = None
        ctx.next_topic_id_hint = None
        ctx.next_arc_id_hint = None
        ctx.pending_advisory_decision = decision
        return validate_e04_node_updates(
            state,
            NODE_PLAN_CHUNK,
            ctx,
            deps,
            selected_arc_id=None,
            selected_topic_id=None,
        )

    if decision.decision_kind == ReplanDecisionKind.CONTINUE_NATURAL:
        assert decision.selected_topic is not None and decision.selected_arc_id is not None
        requires_http, projected_pacing, provider_timeout = resolve_provider_admission_params(deps)
        admission = ctx.budget_manager.check_call_admission(
            CallRole.INITIAL_DRAFT,
            requires_http=requires_http,
            projected_pacing_sec=projected_pacing,
            provider_timeout_sec=provider_timeout,
        )
        if not admission.admitted:
            prio = (
                E04FailurePriority.P2_AUTH_CONFIG_RATE_OR_SESSION_QUOTA
                if admission.reason_code.startswith("SESSION_")
                else E04FailurePriority.P3_BUDGET_OR_DEADLINE_EXHAUSTED
            )
            ctx.last_failure = E04ClassifiedFailure(
                priority=prio,
                code=admission.reason_code,
                reason_codes=(admission.reason_code,),
                source_stage=NODE_PLAN_CHUNK,
                details=admission.details,
                is_infra_fault=(admission.reason_code == "SESSION_RATE_LIMITED_429"),
            )
            ctx.non_retryable_failure = f"{admission.reason_code}: {admission.details}"
            ctx.selected_topic = None
            ctx.selected_arc_id = None
            return validate_e04_node_updates(
                state,
                NODE_PLAN_CHUNK,
                ctx,
                deps,
                selected_arc_id=None,
                selected_topic_id=None,
            )

        ctx.is_replan_draft = False
        ctx.selected_topic = decision.selected_topic
        ctx.selected_arc_id = decision.selected_arc_id
        ctx.next_topic_id_hint = decision.next_topic_id_after_selection
        ctx.next_arc_id_hint = decision.next_arc_id_after_selection
        return validate_e04_node_updates(
            state,
            NODE_PLAN_CHUNK,
            ctx,
            deps,
            selected_arc_id=decision.selected_arc_id,
            selected_topic_id=decision.selected_topic.topic_id,
        )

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
            prio = (
                E04FailurePriority.P2_AUTH_CONFIG_RATE_OR_SESSION_QUOTA
                if adm.reason_code.startswith("SESSION_")
                else E04FailurePriority.P3_BUDGET_OR_DEADLINE_EXHAUSTED
            )
            ctx.last_failure = E04ClassifiedFailure(
                priority=prio,
                code=adm.reason_code,
                reason_codes=(adm.reason_code,),
                source_stage=NODE_PLAN_CHUNK,
                details=adm.details,
                is_infra_fault=(adm.reason_code == "SESSION_RATE_LIMITED_429"),
            )
            ctx.non_retryable_failure = f"{adm.reason_code}: {adm.details}"
            is_session_stop = adm.reason_code.startswith("SESSION_")
            ctx.should_terminate = is_session_stop
            ctx.blocked_incomplete = True
            ctx.termination_reason = adm.details if is_session_stop else ctx.termination_reason
            ctx.selected_topic = None
            ctx.selected_arc_id = None
            return validate_e04_node_updates(
                state,
                NODE_PLAN_CHUNK,
                ctx,
                deps,
                selected_arc_id=None,
                selected_topic_id=None,
            )

        ctx.budget_manager.apply_replan_intent(intent, scope_context=scope_ctx)
        ctx.is_replan_draft = True
        ctx.replan_transition_id = intent.transition_id
        ctx.selected_topic = decision.selected_topic
        ctx.selected_arc_id = decision.selected_arc_id
        ctx.next_topic_id_hint = decision.next_topic_id_after_selection
        ctx.next_arc_id_hint = decision.next_arc_id_after_selection
        ctx.degradation_signals.append(
            _build_l1_signal(
                state,
                ctx,
                transition_id=intent.transition_id,
                from_topic_id=intent.from_topic_id,
                to_topic_id=intent.to_topic_id,
                deps=deps,
            )
        )
        return validate_e04_node_updates(
            state,
            NODE_PLAN_CHUNK,
            ctx,
            deps,
            selected_arc_id=decision.selected_arc_id,
            selected_topic_id=decision.selected_topic.topic_id,
        )

    # Các kết cục dừng / leo thang L2 / infra abort / fail-closed uncertain.
    ctx.should_terminate = True
    ctx.clean_exhausted = False
    ctx.blocked_incomplete = True
    ctx.termination_reason = decision.details
    ctx.selected_topic = None
    ctx.selected_arc_id = None
    ctx.next_topic_id_hint = None
    ctx.next_arc_id_hint = None
    ctx.pending_advisory_decision = decision
    if decision.decision_kind in {
        ReplanDecisionKind.INFRA_ABORT_ADVISORY,
        ReplanDecisionKind.FAIL_CLOSED_UNCERTAIN,
    }:
        ctx.non_retryable_failure = f"{decision.decision_kind.value}: {decision.details}"

    return validate_e04_node_updates(
        state,
        NODE_PLAN_CHUNK,
        ctx,
        deps,
        selected_arc_id=None,
        selected_topic_id=None,
    )
