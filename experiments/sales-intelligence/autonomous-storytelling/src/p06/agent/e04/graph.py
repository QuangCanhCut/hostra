"""Đồ thị 12-node `StateGraph(AgentState)` và hàm thực thi từng lượt `run_e04_storytelling_turn` cho `P06-E04`.

1. File này giải quyết vấn đề gì?
   Kết nối 12 node chuyên biệt của kiến trúc `P06-E04` trên `langgraph.graph.StateGraph(AgentState)`
   với các cạnh điều kiện thực thi `T-1`/`T-2`, `recursion_limit` hữu hạn, bắt `GraphRecursionError`
   fail-closed, và cô lập hoàn toàn `TurnBudgetManager`/`E04ProviderCallExecutor`/lock bên ngoài
   `AgentState`.
2. Trách nhiệm chính của module là gì?
   - `build_e04_storytelling_graph(deps, ctx)`: biên dịch đúng 12 node và 10 cạnh điều kiện + 3 cạnh thẳng.
   - `run_e04_storytelling_turn(...)`: khởi tạo `TurnBudgetManager` và `E04TurnExecutionContext`,
     chạy `compiled_graph.invoke(..., config={"recursion_limit": ...})`, tái kiểm định biên qua
     `AgentState.from_graph_result()`, bắt `GraphRecursionError` -> `SHG_08_GRAPH_RECURSION_LIMIT_EXCEEDED`,
     và xuất `AgentTurnResult` đầy đủ độ trễ/provenance/signals/proposals.
3. Module này liên kết với các thành phần nào?
   Liên kết 9 node B3 (`p06.agent.e04.nodes.*`), 3 node B4 (`check_guardrails`, `verify_p05`,
   `safe_fallback`), bộ định tuyến `p06.agent.e04.routing`, `TurnBudgetManager`,
   `E04TurnExecutionContext`, `AgentState`, và `AgentTurnResult`.
4. Input và output chính là gì?
   Input là `AgentState` (`turn_outcome == IN_PROGRESS`) và `E04GraphRuntimeDeps`;
   Output là `AgentTurnResult` bất biến đã kiểm định đầy đủ.
5. Có những constraints hoặc invariants quan trọng nào?
   - Tuyệt đối không mô phỏng thực thi đồ thị bằng vòng lặp `while` Python thủ công.
   - `GraphRecursionError` bắt buộc fail-closed (`SAFE_ABORT_NO_CANDIDATE`, `verified_candidate=None`).
   - Không bao giờ tự cập nhật `played_history`, `completed_topic_ids`, `story_checkpoint`,
     hay `active_sku_id`.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Optional

from langgraph.errors import GraphRecursionError
from langgraph.graph import END, START, StateGraph

from p06.agent.deps import AgentTurnResult
from p06.agent.e04.budget_manager import TurnBudgetManager
from p06.agent.e04.deps import E04GraphRuntimeDeps, E04TurnExecutionContext
from p06.agent.e04.nodes.bounded_rewrite import run_bounded_rewrite
from p06.agent.e04.nodes.check_repetition import run_check_repetition
from p06.agent.e04.nodes.draft_chunk import run_draft_chunk
from p06.agent.e04.nodes.emit_advisory_proposal import run_emit_advisory_proposal
from p06.agent.e04.nodes.finalize_candidate import run_finalize_candidate
from p06.agent.e04.nodes.load_context import run_load_context
from p06.agent.e04.nodes.plan_chunk import run_plan_chunk
from p06.agent.e04.nodes.tactical_replan import run_tactical_replan
from p06.agent.e04.nodes.transient_retry import run_transient_retry
from p06.agent.e04.recovery_state import compute_full_e04_story_plan_sha256
from p06.agent.e04.routing import (
    NODE_BOUNDED_REWRITE,
    NODE_CHECK_GUARDRAILS,
    NODE_CHECK_REPETITION,
    NODE_DRAFT_CHUNK,
    NODE_EMIT_ADVISORY_PROPOSAL,
    NODE_FINALIZE_CANDIDATE,
    NODE_LOAD_CONTEXT,
    NODE_PLAN_CHUNK,
    NODE_SAFE_FALLBACK,
    NODE_TACTICAL_REPLAN,
    NODE_TRANSIENT_RETRY,
    NODE_VERIFY_P05,
    compute_e04_recursion_limit,
    route_after_bounded_rewrite,
    route_after_check_guardrails,
    route_after_check_repetition,
    route_after_draft_chunk,
    route_after_emit_advisory_proposal,
    route_after_load_context,
    route_after_plan_chunk,
    route_after_tactical_replan,
    route_after_transient_retry,
    route_after_verify_p05,
)
from p06.memory.topic_coverage import TopicCoverageSnapshot
from p06.schemas.primitives import CONTRACT_VERSION
from p06.schemas.resilience import BlockKey, BlockedTopicDelta, BlockedTopicEntry
from p06.schemas.state import AgentState, AgentTurnOutcome


def _merge_blocked_topic_deltas(
    state: AgentState,
    deltas: Sequence[BlockedTopicDelta],
) -> Optional[BlockedTopicDelta]:
    """Hợp nhất các `BlockedTopicDelta` phát sinh trong cùng một lượt (nếu có)."""
    if not deltas:
        return None
    if len(deltas) == 1:
        return deltas[0]

    added_by_key: dict[BlockKey, BlockedTopicEntry] = {}
    unblocked_keys: set[BlockKey] = set()
    for delta in deltas:
        for ukey in delta.unblocked_keys:
            added_by_key.pop(ukey, None)
            unblocked_keys.add(ukey)
        for entry in delta.added_entries:
            unblocked_keys.discard(entry.block_key)
            added_by_key[entry.block_key] = entry

    return BlockedTopicDelta(
        contract_version=CONTRACT_VERSION,
        tenant_id=state.tenant_id,
        session_id=state.session_id,
        plan_id=state.story_plan.plan_id,
        plan_revision=state.story_plan.plan_revision,
        added_entries=tuple(
            added_by_key[k] for k in sorted(added_by_key, key=lambda key: key.as_scope_tuple())
        ),
        unblocked_keys=tuple(sorted(unblocked_keys, key=lambda key: key.as_scope_tuple())),
    )


def build_e04_storytelling_graph(
    deps: E04GraphRuntimeDeps,
    ctx: E04TurnExecutionContext,
) -> Any:
    """Xây dựng và biên dịch đồ thị `StateGraph(AgentState)` 12 node cho một lượt `P06-E04`."""
    from p06.agent.e04.nodes.check_guardrails import run_check_guardrails
    from p06.agent.e04.nodes.safe_fallback import run_safe_fallback
    from p06.agent.e04.nodes.verify_p05 import run_verify_p05

    workflow = StateGraph(AgentState)

    workflow.add_node(NODE_LOAD_CONTEXT, lambda state: run_load_context(state, deps, ctx))
    workflow.add_node(NODE_PLAN_CHUNK, lambda state: run_plan_chunk(state, deps, ctx))
    workflow.add_node(NODE_DRAFT_CHUNK, lambda state: run_draft_chunk(state, deps, ctx))
    workflow.add_node(NODE_CHECK_REPETITION, lambda state: run_check_repetition(state, deps, ctx))
    workflow.add_node(NODE_CHECK_GUARDRAILS, lambda state: run_check_guardrails(state, deps, ctx))
    workflow.add_node(NODE_VERIFY_P05, lambda state: run_verify_p05(state, deps, ctx))
    workflow.add_node(NODE_BOUNDED_REWRITE, lambda state: run_bounded_rewrite(state, deps, ctx))
    workflow.add_node(NODE_TRANSIENT_RETRY, lambda state: run_transient_retry(state, deps, ctx))
    workflow.add_node(NODE_TACTICAL_REPLAN, lambda state: run_tactical_replan(state, deps, ctx))
    workflow.add_node(
        NODE_EMIT_ADVISORY_PROPOSAL,
        lambda state: run_emit_advisory_proposal(state, deps, ctx),
    )
    workflow.add_node(NODE_SAFE_FALLBACK, lambda state: run_safe_fallback(state, deps, ctx))
    workflow.add_node(NODE_FINALIZE_CANDIDATE, lambda state: run_finalize_candidate(state, deps, ctx))

    workflow.add_edge(START, NODE_LOAD_CONTEXT)
    workflow.add_conditional_edges(
        NODE_LOAD_CONTEXT,
        lambda state: route_after_load_context(state, ctx, deps),
        {
            NODE_PLAN_CHUNK: NODE_PLAN_CHUNK,
            NODE_EMIT_ADVISORY_PROPOSAL: NODE_EMIT_ADVISORY_PROPOSAL,
            NODE_SAFE_FALLBACK: NODE_SAFE_FALLBACK,
            NODE_FINALIZE_CANDIDATE: NODE_FINALIZE_CANDIDATE,
        },
    )
    workflow.add_conditional_edges(
        NODE_PLAN_CHUNK,
        lambda state: route_after_plan_chunk(state, ctx, deps),
        {
            NODE_DRAFT_CHUNK: NODE_DRAFT_CHUNK,
            NODE_EMIT_ADVISORY_PROPOSAL: NODE_EMIT_ADVISORY_PROPOSAL,
            NODE_SAFE_FALLBACK: NODE_SAFE_FALLBACK,
            NODE_FINALIZE_CANDIDATE: NODE_FINALIZE_CANDIDATE,
        },
    )
    workflow.add_conditional_edges(
        NODE_DRAFT_CHUNK,
        lambda state: route_after_draft_chunk(state, ctx, deps),
        {
            NODE_CHECK_REPETITION: NODE_CHECK_REPETITION,
            NODE_TRANSIENT_RETRY: NODE_TRANSIENT_RETRY,
            NODE_BOUNDED_REWRITE: NODE_BOUNDED_REWRITE,
            NODE_EMIT_ADVISORY_PROPOSAL: NODE_EMIT_ADVISORY_PROPOSAL,
            NODE_SAFE_FALLBACK: NODE_SAFE_FALLBACK,
        },
    )
    workflow.add_conditional_edges(
        NODE_CHECK_REPETITION,
        lambda state: route_after_check_repetition(state, ctx, deps),
        {
            NODE_CHECK_GUARDRAILS: NODE_CHECK_GUARDRAILS,
            NODE_BOUNDED_REWRITE: NODE_BOUNDED_REWRITE,
            NODE_TACTICAL_REPLAN: NODE_TACTICAL_REPLAN,
            NODE_EMIT_ADVISORY_PROPOSAL: NODE_EMIT_ADVISORY_PROPOSAL,
            NODE_SAFE_FALLBACK: NODE_SAFE_FALLBACK,
        },
    )
    workflow.add_conditional_edges(
        NODE_CHECK_GUARDRAILS,
        lambda state: route_after_check_guardrails(state, ctx, deps),
        {
            NODE_VERIFY_P05: NODE_VERIFY_P05,
            NODE_BOUNDED_REWRITE: NODE_BOUNDED_REWRITE,
            NODE_TACTICAL_REPLAN: NODE_TACTICAL_REPLAN,
            NODE_EMIT_ADVISORY_PROPOSAL: NODE_EMIT_ADVISORY_PROPOSAL,
            NODE_SAFE_FALLBACK: NODE_SAFE_FALLBACK,
        },
    )
    workflow.add_conditional_edges(
        NODE_VERIFY_P05,
        lambda state: route_after_verify_p05(state, ctx, deps),
        {
            NODE_FINALIZE_CANDIDATE: NODE_FINALIZE_CANDIDATE,
            NODE_BOUNDED_REWRITE: NODE_BOUNDED_REWRITE,
            NODE_TACTICAL_REPLAN: NODE_TACTICAL_REPLAN,
            NODE_EMIT_ADVISORY_PROPOSAL: NODE_EMIT_ADVISORY_PROPOSAL,
            NODE_SAFE_FALLBACK: NODE_SAFE_FALLBACK,
        },
    )
    workflow.add_conditional_edges(
        NODE_BOUNDED_REWRITE,
        lambda state: route_after_bounded_rewrite(state, ctx, deps),
        {
            NODE_CHECK_REPETITION: NODE_CHECK_REPETITION,
            NODE_TRANSIENT_RETRY: NODE_TRANSIENT_RETRY,
            NODE_BOUNDED_REWRITE: NODE_BOUNDED_REWRITE,
            NODE_EMIT_ADVISORY_PROPOSAL: NODE_EMIT_ADVISORY_PROPOSAL,
            NODE_SAFE_FALLBACK: NODE_SAFE_FALLBACK,
        },
    )
    workflow.add_conditional_edges(
        NODE_TRANSIENT_RETRY,
        lambda state: route_after_transient_retry(state, ctx, deps),
        {
            NODE_DRAFT_CHUNK: NODE_DRAFT_CHUNK,
            NODE_BOUNDED_REWRITE: NODE_BOUNDED_REWRITE,
            NODE_EMIT_ADVISORY_PROPOSAL: NODE_EMIT_ADVISORY_PROPOSAL,
            NODE_SAFE_FALLBACK: NODE_SAFE_FALLBACK,
        },
    )
    workflow.add_conditional_edges(
        NODE_TACTICAL_REPLAN,
        lambda state: route_after_tactical_replan(state, ctx, deps),
        {
            NODE_DRAFT_CHUNK: NODE_DRAFT_CHUNK,
            NODE_EMIT_ADVISORY_PROPOSAL: NODE_EMIT_ADVISORY_PROPOSAL,
            NODE_SAFE_FALLBACK: NODE_SAFE_FALLBACK,
        },
    )
    workflow.add_conditional_edges(
        NODE_EMIT_ADVISORY_PROPOSAL,
        lambda state: route_after_emit_advisory_proposal(state, ctx, deps),
        {
            NODE_SAFE_FALLBACK: NODE_SAFE_FALLBACK,
            NODE_FINALIZE_CANDIDATE: NODE_FINALIZE_CANDIDATE,
        },
    )
    workflow.add_edge(NODE_SAFE_FALLBACK, NODE_FINALIZE_CANDIDATE)
    workflow.add_edge(NODE_FINALIZE_CANDIDATE, END)

    return workflow.compile()


def run_e04_storytelling_turn(
    initial_state: AgentState,
    deps: E04GraphRuntimeDeps,
    *,
    turn_id: str,
    sequence_index: int = 0,
    approved_plan_sha256: Optional[str] = None,
    topic_coverage_snapshot: Optional[TopicCoverageSnapshot] = None,
    infra_abort_threshold_reached: bool = False,
    extra_excluded_topic_ids: Sequence[str] = (),
) -> AgentTurnResult:
    """Thực thi một lượt kể chuyện `P06-E04` qua đồ thị LangGraph 12 node và tái kiểm định biên."""
    if not isinstance(turn_id, str) or not turn_id.strip():
        raise ValueError("turn_id không được rỗng.")
    if isinstance(sequence_index, bool) or not isinstance(sequence_index, int) or sequence_index < 0:
        raise ValueError(f"sequence_index phải là số nguyên không âm, nhận được {sequence_index!r}.")

    clean_turn_id = turn_id.strip()
    validated_initial = AgentState.from_graph_result(initial_state)
    if validated_initial.turn_outcome != AgentTurnOutcome.IN_PROGRESS:
        raise ValueError(
            f"run_e04_storytelling_turn yêu cầu turn_outcome khởi đầu là IN_PROGRESS, "
            f"nhận được '{validated_initial.turn_outcome.value}'."
        )

    plan_sha = compute_full_e04_story_plan_sha256(validated_initial.story_plan)
    if approved_plan_sha256 is not None:
        if not isinstance(approved_plan_sha256, str) or not approved_plan_sha256.strip():
            raise ValueError("approved_plan_sha256 không được rỗng khi truyền tường minh.")
        if approved_plan_sha256.strip() != plan_sha:
            raise ValueError(
                "approved_plan_sha256 không khớp với mã băm toàn vẹn của StoryPlan."
            )

    budget_manager = TurnBudgetManager(
        deps.turn_budget_config,
        approved_replan_policy=validated_initial.story_plan.replan_policy,
        session_coordinator=deps.session_coordinator,
        tenant_id=validated_initial.tenant_id,
        session_id=validated_initial.session_id,
        session_epoch=validated_initial.session_epoch,
        plan_id=validated_initial.story_plan.plan_id,
        plan_revision=validated_initial.story_plan.plan_revision,
        turn_id=clean_turn_id,
        approved_plan_sha256=plan_sha,
        active_sku_id=validated_initial.active_sku_id,
        monotonic_clock=deps.monotonic_clock,
        sleep_fn=deps.sleep_fn,
    )

    excluded = {
        tid.strip()
        for tid in extra_excluded_topic_ids
        if isinstance(tid, str) and tid.strip()
    }
    ctx = E04TurnExecutionContext(
        turn_id=clean_turn_id,
        budget_manager=budget_manager,
        sequence_index=sequence_index,
        approved_plan_sha256=plan_sha,
        excluded_topic_ids=excluded,
        turn_start_monotonic=float(deps.monotonic_clock()),
        topic_coverage_snapshot=topic_coverage_snapshot,
        infra_abort_threshold_reached=bool(infra_abort_threshold_reached),
    )

    seeded_initial = validated_initial.validated_update(
        turn_budget=budget_manager.state,
        blocked_topics_snapshot=(
            deps.recovery_manager.canonical_blocked_projection()
            if deps.recovery_manager is not None
            else validated_initial.blocked_topics_snapshot
        ),
    )

    compiled_graph = build_e04_storytelling_graph(deps, ctx)
    recursion_limit = compute_e04_recursion_limit(deps.turn_budget_config)

    try:
        raw_result = compiled_graph.invoke(
            seeded_initial,
            config={"recursion_limit": recursion_limit},
        )
        final_state = AgentState.from_graph_result(raw_result)
        final_state = final_state.validated_update(
            turn_budget=ctx.budget_manager.state,
            advisory_proposals=tuple(ctx.advisory_proposals),
            degradation_signals=tuple(ctx.degradation_signals),
            blocked_topics_snapshot=(
                deps.recovery_manager.canonical_blocked_projection()
                if deps.recovery_manager is not None
                else final_state.blocked_topics_snapshot
            ),
        )
    except GraphRecursionError:
        ctx.recursion_limit_exceeded = True
        ctx.non_retryable_failure = "SHG_08_GRAPH_RECURSION_LIMIT_EXCEEDED"
        ctx.used_fallback = False
        ctx.covered_claim_ids = ()
        ctx.next_topic_id_hint = None
        ctx.next_arc_id_hint = None
        ctx.verification_provenance = None
        final_state = seeded_initial.validated_update(
            draft_chunk=None,
            draft_candidate=None,
            verified_candidate=None,
            turn_outcome=AgentTurnOutcome.SAFE_ABORT_NO_CANDIDATE,
            turn_budget=ctx.budget_manager.state,
            advisory_proposals=tuple(ctx.advisory_proposals),
            degradation_signals=tuple(ctx.degradation_signals),
            blocked_topics_snapshot=(
                deps.recovery_manager.canonical_blocked_projection()
                if deps.recovery_manager is not None
                else seeded_initial.blocked_topics_snapshot
            ),
        )

    budget_snap = ctx.budget_manager.snapshot()
    wall_ms = max(0.0, float(budget_snap.wall_elapsed_ms))
    compute_ms = min(wall_ms, max(0.0, float(budget_snap.compute_elapsed_ms)))
    overhead_ms = min(compute_ms, max(0.0, float(ctx.retry_rewrite_replan_overhead_ms)))

    has_verified = final_state.verified_candidate is not None
    return AgentTurnResult(
        final_state=final_state,
        should_terminate=ctx.should_terminate,
        termination_reason=ctx.termination_reason,
        telemetry_records=tuple(ctx.telemetry_records),
        prompt_hashes=dict(ctx.prompt_hashes),
        covered_claim_ids=tuple(ctx.covered_claim_ids) if (has_verified and not ctx.used_fallback) else (),
        next_topic_id_hint=ctx.next_topic_id_hint if (has_verified and not ctx.used_fallback) else None,
        next_arc_id_hint=ctx.next_arc_id_hint if (has_verified and not ctx.used_fallback) else None,
        draft_attempts=tuple(ctx.draft_attempts),
        repetition_checks=tuple(ctx.repetition_checks),
        p05_decisions=tuple(ctx.p05_decisions),
        non_retryable_failure=ctx.non_retryable_failure,
        excluded_topic_ids=tuple(sorted(ctx.excluded_topic_ids)),
        graph_execution_latency_ms=wall_ms,
        invocation_compute_latency_ms=compute_ms,
        retry_rewrite_replan_overhead_ms=overhead_ms,
        blocked_topic_delta=_merge_blocked_topic_deltas(final_state, ctx.blocked_topic_deltas),
        advisory_proposals=tuple(ctx.advisory_proposals),
        degradation_signals=tuple(ctx.degradation_signals),
        verification_provenance=ctx.verification_provenance if has_verified else None,
    )


__all__ = [
    "build_e04_storytelling_graph",
    "run_e04_storytelling_turn",
]
