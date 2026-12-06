"""Node `draft_chunk` trong đồ thị 12-node `P06-E04`: sinh bản nháp đầu lượt hoặc sau replan/transient retry.

1. File này giải quyết vấn đề gì?
   Sinh `StoryChunk` và `SpeechCandidate(DRAFT)` từ `story_generation.txt` qua `E04ProviderCallExecutor`
   và `TurnBudgetManager`, hỗ trợ cả `INITIAL_DRAFT`, `REPLAN_DRAFT` (sạch hoàn toàn văn bản nháp
   cũ) và phát lại nguyên trạng `PendingRetryRequest` khi quay về từ `transient_retry`.
2. Trách nhiệm chính của module là gì?
   - Chọn đúng vai trò gọi (`TRANSIENT_RETRY` nếu `ctx.transient_retry_active`, `REPLAN_DRAFT`
     nếu `ctx.is_replan_draft`, ngược lại `INITIAL_DRAFT`).
   - Dựng biến prompt sạch (tuyệt đối không nhét văn bản bị từ chối của chủ đề cũ khi replan).
   - Lưu `PendingRetryRequest` trước khi gọi executor và ủy quyền cho `execute_e04_chunk_generation()`.
3. Module này liên kết với các thành phần nào?
   Sử dụng `execute_e04_chunk_generation`, `build_base_prompt_variables`, `validate_e04_node_updates`
   (`p06.agent.e04.nodes._common`) và `NODE_DRAFT_CHUNK` (`p06.agent.e04.routing`).
4. Input và output chính là gì?
   Input là `AgentState`, `E04GraphRuntimeDeps`, `E04TurnExecutionContext`;
   Output là cập nhật `draft_chunk`, `draft_candidate`, `rewrite_budget`, `turn_budget`, `node_trace`.
5. Có những constraints hoặc invariants quan trọng nào?
   - Tuyệt đối không gọi `LLMProvider.generate_structured()` cũ của E01.
   - Khi `ctx.transient_retry_active=True`, phải xác thực lại `PendingRetryRequest` chưa trôi
     plan SHA / SKU / snapshot versions / evidence fingerprint trước khi phát lại.
"""

from __future__ import annotations

from typing import Any

from p06.agent.e04.deps import E04GraphRuntimeDeps, E04TurnExecutionContext
from p06.agent.e04.failure_routing import E04ClassifiedFailure, E04FailurePriority
from p06.agent.e04.nodes._common import (
    build_base_prompt_variables,
    execute_e04_chunk_generation,
    validate_e04_node_updates,
)
from p06.agent.e04.routing import NODE_DRAFT_CHUNK
from p06.schemas.state import AgentState


def run_draft_chunk(
    state: AgentState,
    deps: E04GraphRuntimeDeps,
    ctx: E04TurnExecutionContext,
) -> dict[str, Any]:
    """Sinh bản nháp lời thoại đầu lượt, sau L1 replan, hoặc phát lại `PendingRetryRequest`."""
    if ctx.current_snapshot is None or ctx.selected_topic is None or state.selected_arc_id is None:
        ctx.transient_retry_active = False
        ctx.non_retryable_failure = "MISSING_CONTEXT_FOR_DRAFT_CHUNK"
        ctx.last_failure = E04ClassifiedFailure(
            priority=E04FailurePriority.P1_SECURITY_PLAN_RIGHTS,
            code="MISSING_CONTEXT_FOR_DRAFT_CHUNK",
            reason_codes=("MISSING_CONTEXT_FOR_DRAFT_CHUNK",),
            source_stage=NODE_DRAFT_CHUNK,
            details="Thiếu snapshot, selected_topic hoặc selected_arc_id khi bước vào draft_chunk.",
        )
        return validate_e04_node_updates(state, NODE_DRAFT_CHUNK, ctx, deps)

    arc = next(
        (item for item in state.story_plan.arcs if item.arc_id == state.selected_arc_id),
        None,
    )
    if arc is None:
        ctx.transient_retry_active = False
        ctx.non_retryable_failure = f"ARC_NOT_FOUND: {state.selected_arc_id}"
        ctx.last_failure = E04ClassifiedFailure(
            priority=E04FailurePriority.P1_SECURITY_PLAN_RIGHTS,
            code="ARC_NOT_FOUND",
            reason_codes=("ARC_NOT_FOUND",),
            source_stage=NODE_DRAFT_CHUNK,
            details=f"Không tìm thấy arc_id='{state.selected_arc_id}' trong StoryPlan.",
        )
        return validate_e04_node_updates(state, NODE_DRAFT_CHUNK, ctx, deps)

    variables = None
    if not ctx.transient_retry_active:
        if ctx.is_replan_draft:
            # Khi sinh nháp cho chủ đề mới sau L1 replan, tuyệt đối không mang văn bản nháp cũ sang.
            ctx.last_failed_draft_text = None
        variables = build_base_prompt_variables(
            state=state,
            evidence=ctx.current_snapshot.view,
            arc_title=arc.title,
            topic=ctx.selected_topic,
            max_duration_sec=deps.max_chunk_duration_sec,
        )

    return execute_e04_chunk_generation(
        state=state,
        deps=deps,
        ctx=ctx,
        node_name=NODE_DRAFT_CHUNK,
        template_name="story_generation.txt",
        variables=variables,
        arc_id=arc.arc_id,
        topic=ctx.selected_topic,
        rewrite_attempt=state.rewrite_budget.retries_used,
    )
