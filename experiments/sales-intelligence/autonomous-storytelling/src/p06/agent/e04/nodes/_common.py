"""Tiện ích dùng chung cho các node đồ thị 12-node `P06-E04` (`E04-T06`).

1. File này giải quyết vấn đề gì?
   Chuẩn hóa việc cập nhật `AgentState` kèm đồng bộ `turn_budget`/`advisory_proposals`/
   `degradation_signals`/`blocked_topics_snapshot`, dựng ngữ cảnh scope cho replan/retry,
   và thực thi lời gọi provider qua `E04ProviderCallExecutor` + `TurnBudgetManager` +
   `E04FailureClassifier` cho cả `draft_chunk` và `bounded_rewrite`.
2. Trách nhiệm chính của module là gì?
   - `validate_e04_node_updates()`: kiểm định toàn vẹn `AgentState` và ghi `node_visit_counts`.
   - `build_replan_scope_context()`, `validate_pending_retry_request()`, `compute_generation_request_digest()`.
   - `build_replanner_inputs()`: đồng bộ sổ cái, lịch sử proposal/ACK/stall với `recovery_manager`
     hoặc tái dựng an toàn khi chạy độc lập không có `recovery_manager`.
   - `execute_e04_chunk_generation()`: thực thi `E04ProviderCallExecutor`, lưu `PendingRetryRequest`,
     phát hiện `OVER_MAX_DURATION_SEC` không cắt ngầm và hydrate `SpeechCandidate(DRAFT)`.
3. Module này liên kết với các thành phần nào?
   Tái sử dụng hàm chuẩn hóa prompt tinh khiết từ `p06.agent.nodes._common`, `E04ProviderCallExecutor`,
   `TurnBudgetManager`, `E04FailureClassifier`, `BlockedTopicRegistry`, `ChunkDraftLLMOutput`,
   `load_prompt_template`/`render_prompt_template`, và `AgentState`.
4. Input và output chính là gì?
   Input là `AgentState`, `E04GraphRuntimeDeps`, `E04TurnExecutionContext`, biến prompt;
   Output là `dict[str, Any]` đã kiểm định hợp lệ qua `AgentState.validated_update()`.
5. Có những constraints hoặc invariants quan trọng nào?
   - Không bao giờ gọi `generate_structured()` cũ của E01; luôn qua `E04ProviderCallExecutor`.
   - Không bao giờ đưa lock, executor, `TurnBudgetManager` hay callback vào `AgentState`.
   - Không nhân đôi trừ `K` khi `transient_retry` phát lại `bounded_rewrite`.
   - Từ chối phát lại `PendingRetryRequest` nếu lệch plan SHA, epoch, SKU, version hoặc fingerprint.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from typing import Any, Optional

from p06.agent.deps import DraftAttemptTrace
from p06.agent.e04.budget_manager import ReplanScopeContext
from p06.agent.e04.deps import (
    E04GraphRuntimeDeps,
    E04TurnExecutionContext,
    PendingRetryRequest,
)
from p06.agent.e04.failure_routing import (
    E04ClassifiedFailure,
    E04FailureClassifier,
    E04FailurePriority,
)
from p06.agent.e04.provider_executor import (
    E04ExecutionRejectedError,
    E04ProviderCallExecutor,
)
from p06.agent.e04.routing import NODE_BOUNDED_REWRITE, NODE_DRAFT_CHUNK
from p06.agent.nodes._common import (
    _build_retry_budget_update,
    _compute_word_budget,
    build_base_prompt_variables,
)
from p06.planning.blocked_topic_registry import (
    AckGroundedHistorySnapshot,
    BlockedTopicLedgerSnapshot,
    BlockedTopicRegistry,
    ConflictFindingReference,
    TopicBlockRequest,
)
from p06.planning.bounded_replanner import ProposalHistorySnapshot, StallEvaluationState
from p06.planning.draft_dtos import ChunkDraftLLMOutput
from p06.planning.prompt_loader import load_prompt_template, render_prompt_template
from p06.providers.base import GenerationRequest, ProviderError
from p06.schemas.candidate import (
    CandidateOrigin,
    CandidateVerificationStatus,
    CoverageMode,
    ProposedResponseCoverage,
    SpeechCandidate,
    TargetScopeMode,
)
from p06.schemas.primitives import MAX_CHUNK_DURATION_SEC
from p06.schemas.resilience import (
    BlockKey,
    CallRole,
    TopicBlockReason,
)
from p06.schemas.state import AgentState, RewriteBudgetState
from p06.schemas.story import StoryChunk, StoryTopic

MS_PER_SECOND_FLOAT: float = 1000.0


def validate_e04_node_updates(
    state: AgentState,
    node_name: str,
    ctx: Optional[E04TurnExecutionContext] = None,
    deps: Optional[E04GraphRuntimeDeps] = None,
    **changes: Any,
) -> dict[str, Any]:
    """Kiểm định cập nhật `AgentState` và ghi nhận dấu vết thăm node của lượt E04."""
    updates: dict[str, Any] = {
        "node_trace": [*state.node_trace, node_name],
        **changes,
    }
    if ctx is not None:
        ctx.record_node_visit(node_name)
        if "turn_budget" not in updates:
            updates["turn_budget"] = ctx.budget_manager.state
        if "advisory_proposals" not in updates:
            updates["advisory_proposals"] = tuple(ctx.advisory_proposals)
        if "degradation_signals" not in updates:
            updates["degradation_signals"] = tuple(ctx.degradation_signals)
    if (
        deps is not None
        and deps.recovery_manager is not None
        and "blocked_topics_snapshot" not in updates
    ):
        updates["blocked_topics_snapshot"] = deps.recovery_manager.canonical_blocked_projection()
    state.validated_update(**updates)
    return updates


def compute_generation_request_digest(request: GenerationRequest) -> str:
    """Tính SHA-256 chuẩn tắc cho `GenerationRequest` để gắn với `PendingRetryRequest`."""
    encoded = json.dumps(
        request.model_dump(mode="json"),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def resolve_provider_admission_params(
    deps: E04GraphRuntimeDeps,
) -> tuple[bool, float, Optional[float]]:
    """Đọc an toàn `(requires_http, projected_pacing_sec, provider_timeout_sec)` từ `deps`."""
    requires_http = False
    try:
        caps = deps.llm_provider.provider_capabilities()
        requires_http = bool(caps.uses_http)
    except Exception:
        requires_http = False

    projected_pacing = 0.0
    try:
        raw_pacing = deps.llm_provider.estimate_projected_pacing_sec()
        if (
            raw_pacing is not None
            and not isinstance(raw_pacing, bool)
            and math.isfinite(float(raw_pacing))
            and float(raw_pacing) >= 0.0
        ):
            projected_pacing = float(raw_pacing)
    except Exception:
        projected_pacing = 0.0

    return requires_http, projected_pacing, deps.provider_timeout_sec


def build_replan_scope_context(
    state: AgentState,
    ctx: E04TurnExecutionContext,
) -> ReplanScopeContext:
    """Tạo `ReplanScopeContext` đầy đủ 8 chiều cho `TurnBudgetManager` (`GBI-T06-04`)."""
    return ReplanScopeContext(
        tenant_id=state.tenant_id,
        session_id=state.session_id,
        session_epoch=state.session_epoch,
        turn_id=ctx.turn_id,
        plan_id=state.story_plan.plan_id,
        plan_revision=state.story_plan.plan_revision,
        approved_plan_sha256=ctx.approved_plan_sha256 or None,
        active_sku_id=state.active_sku_id,
    )


def validate_pending_retry_request(
    pending: PendingRetryRequest,
    state: AgentState,
    ctx: E04TurnExecutionContext,
    *,
    expected_caller_node: Optional[str] = None,
) -> Optional[str]:
    """Kiểm tra `PendingRetryRequest` còn khớp ngữ cảnh hiện tại và chưa bị trôi phiên bản/SHA."""
    if expected_caller_node is not None and pending.caller_node != expected_caller_node:
        return (
            f"caller_node không khớp: pending='{pending.caller_node}', "
            f"hiện tại='{expected_caller_node}'."
        )
    if (
        pending.tenant_id != state.tenant_id
        or pending.session_id != state.session_id
        or pending.session_epoch != state.session_epoch
        or pending.plan_id != state.story_plan.plan_id
        or pending.plan_revision != state.story_plan.plan_revision
    ):
        return "PendingRetryRequest lệch phạm vi (tenant, session, epoch, plan, revision)."
    if ctx.approved_plan_sha256 and pending.approved_plan_sha256 != ctx.approved_plan_sha256:
        return "PendingRetryRequest lệch approved_plan_sha256 hiện hành."
    if pending.active_sku_id != state.active_sku_id:
        return (
            f"PendingRetryRequest lệch active_sku_id ('{pending.active_sku_id}' != '{state.active_sku_id}')."
        )
    if state.selected_topic_id is not None and pending.topic_id != state.selected_topic_id:
        return (
            f"PendingRetryRequest lệch topic_id ('{pending.topic_id}' != '{state.selected_topic_id}')."
        )
    if state.selected_arc_id is not None and pending.arc_id != state.selected_arc_id:
        return (
            f"PendingRetryRequest lệch arc_id ('{pending.arc_id}' != '{state.selected_arc_id}')."
        )
    if ctx.current_snapshot is None:
        return "Thiếu CoherentRuntimeEvidenceSnapshot hiện hành để xác thực retry."
    if pending.snapshot_versions != ctx.current_snapshot.snapshot_versions:
        return "SnapshotVersions đã thay đổi kể từ lần gọi gốc; từ chối replay retry cũ."
    if pending.evidence_fingerprint != ctx.current_snapshot.evidence_fingerprint:
        return "evidence_fingerprint đã thay đổi kể từ lần gọi gốc; từ chối replay retry cũ."
    actual_digest = compute_generation_request_digest(pending.generation_request)
    if pending.request_digest != actual_digest:
        return "request_digest của PendingRetryRequest không khớp generation_request."
    return None


def sync_topic_block_from_failure(
    state: AgentState,
    deps: E04GraphRuntimeDeps,
    ctx: E04TurnExecutionContext,
) -> None:
    """Đồng bộ block chủ đề từ `ctx.last_failure` (T03/T04 Case A/C) vào `recovery_manager` trước replan/L2."""
    failure = ctx.last_failure
    topic_id = state.selected_topic_id
    if (
        failure is None
        or failure.creates_topic_block_reason is None
        or topic_id is None
        or topic_id in state.completed_topic_ids
    ):
        return

    reason = failure.creates_topic_block_reason
    if deps.recovery_manager is None:
        ctx.excluded_topic_ids.add(topic_id)
        return

    block_key = BlockKey(
        tenant_id=state.tenant_id,
        session_id=state.session_id,
        plan_id=state.story_plan.plan_id,
        sku_id=state.active_sku_id,
        plan_revision=state.story_plan.plan_revision,
        topic_id=topic_id,
    )
    details = failure.topic_block_details or failure.details

    try:
        if reason == TopicBlockReason.POLICY_PROHIBITED:
            mut = deps.recovery_manager.register_topic_block(
                TopicBlockRequest(
                    block_key=block_key,
                    reason=TopicBlockReason.POLICY_PROHIBITED,
                    blocked_at_turn_index=ctx.sequence_index,
                    blocking_turn_ids=(ctx.turn_id,),
                    details=details,
                ),
                completed_topic_ids=state.completed_topic_ids,
            )
        elif reason == TopicBlockReason.CONTRADICTORY_EVIDENCE:
            if ctx.current_snapshot is None:
                ctx.excluded_topic_ids.add(topic_id)
                return
            finding_refs: tuple[ConflictFindingReference, ...] = ()
            if (
                ctx.last_guardrail_bundle is not None
                and ctx.last_guardrail_bundle.conflict_report is not None
            ):
                finding_refs = tuple(
                    ConflictFindingReference(
                        finding_id=f.finding_id,
                        snapshot_versions=ctx.current_snapshot.snapshot_versions,
                        severity=f.severity,
                    )
                    for f in ctx.last_guardrail_bundle.conflict_report.findings
                )
            mut = deps.recovery_manager.register_topic_block(
                TopicBlockRequest(
                    block_key=block_key,
                    reason=TopicBlockReason.CONTRADICTORY_EVIDENCE,
                    blocked_at_turn_index=ctx.sequence_index,
                    blocking_turn_ids=(ctx.turn_id,),
                    snapshot_versions=ctx.current_snapshot.snapshot_versions,
                    conflict_findings=finding_refs,
                    details=details,
                ),
                completed_topic_ids=state.completed_topic_ids,
            )
        elif reason == TopicBlockReason.TEMPORARILY_UNAVAILABLE:
            mut = deps.recovery_manager.register_topic_block(
                TopicBlockRequest(
                    block_key=block_key,
                    reason=TopicBlockReason.TEMPORARILY_UNAVAILABLE,
                    blocked_at_turn_index=ctx.sequence_index,
                    cooldown_until_turn_index=ctx.sequence_index,
                    blocking_turn_ids=(ctx.turn_id,),
                    details=details,
                ),
                completed_topic_ids=state.completed_topic_ids,
            )
        else:
            return

        if mut.applied and (mut.canonical_delta.added_entries or mut.canonical_delta.unblocked_keys):
            ctx.blocked_topic_deltas.append(mut.canonical_delta)
    except ValueError:
        ctx.excluded_topic_ids.add(topic_id)


def build_replanner_inputs(
    state: AgentState,
    deps: E04GraphRuntimeDeps,
    ctx: E04TurnExecutionContext,
) -> tuple[
    BlockedTopicLedgerSnapshot,
    ProposalHistorySnapshot,
    Optional[AckGroundedHistorySnapshot],
    Optional[StallEvaluationState],
    Optional[BlockedTopicRegistry],
]:
    """Lấy hoặc dựng đồng bộ sổ cái, proposal history, ACK history và stall state cho `BoundedReplanner`."""
    if deps.recovery_manager is not None:
        mgr = deps.recovery_manager
        registry = mgr.registry
        already_blocked = registry.active_blocked_ids(state.active_sku_id)
        for excluded_tid in sorted(ctx.excluded_topic_ids):
            if excluded_tid in state.completed_topic_ids or excluded_tid in already_blocked:
                continue
            block_key = BlockKey(
                tenant_id=state.tenant_id,
                session_id=state.session_id,
                plan_id=state.story_plan.plan_id,
                sku_id=state.active_sku_id,
                plan_revision=state.story_plan.plan_revision,
                topic_id=excluded_tid,
            )
            try:
                mut = mgr.register_topic_block(
                    TopicBlockRequest(
                        block_key=block_key,
                        reason=TopicBlockReason.TEMPORARILY_UNAVAILABLE,
                        blocked_at_turn_index=ctx.sequence_index,
                        cooldown_until_turn_index=ctx.sequence_index,
                        blocking_turn_ids=(ctx.turn_id,),
                        details=f"Chủ đề '{excluded_tid}' bị loại tạm thời trong lượt '{ctx.turn_id}'.",
                    ),
                    completed_topic_ids=state.completed_topic_ids,
                )
                if mut.applied and mut.canonical_delta.added_entries:
                    ctx.blocked_topic_deltas.append(mut.canonical_delta)
            except ValueError:
                pass
        return (
            registry.to_ledger_snapshot(),
            mgr.proposal_history,
            mgr.ack_tracker.to_snapshot(),
            mgr.stall_state,
            registry,
        )

    registry = BlockedTopicRegistry(state.story_plan)
    if state.blocked_topics_snapshot is not None:
        for entry in state.blocked_topics_snapshot.entries:
            key = entry.block_key
            if key.topic_id in state.completed_topic_ids or key.sku_id != state.active_sku_id:
                continue
            if entry.reason in {
                TopicBlockReason.TEMPORARILY_UNAVAILABLE,
                TopicBlockReason.POLICY_PROHIBITED,
                TopicBlockReason.OWNER_ACTION_REQUIRED,
            }:
                try:
                    registry.register_block(
                        TopicBlockRequest(
                            block_key=key,
                            reason=entry.reason,
                            blocked_at_turn_index=entry.blocked_at_turn_index,
                            cooldown_until_turn_index=entry.cooldown_until_turn_index,
                            blocking_turn_ids=entry.blocking_turn_ids,
                            details=entry.details,
                        ),
                        completed_topic_ids=state.completed_topic_ids,
                    )
                except ValueError:
                    pass
    for excluded_tid in sorted(ctx.excluded_topic_ids):
        if excluded_tid in state.completed_topic_ids:
            continue
        if excluded_tid in registry.active_blocked_ids(state.active_sku_id):
            continue
        try:
            registry.register_block(
                TopicBlockRequest(
                    block_key=BlockKey(
                        tenant_id=state.tenant_id,
                        session_id=state.session_id,
                        plan_id=state.story_plan.plan_id,
                        sku_id=state.active_sku_id,
                        plan_revision=state.story_plan.plan_revision,
                        topic_id=excluded_tid,
                    ),
                    reason=TopicBlockReason.TEMPORARILY_UNAVAILABLE,
                    blocked_at_turn_index=ctx.sequence_index,
                    cooldown_until_turn_index=ctx.sequence_index,
                    blocking_turn_ids=(ctx.turn_id,),
                    details=f"Chủ đề '{excluded_tid}' bị loại tạm thời trong lượt '{ctx.turn_id}'.",
                ),
                completed_topic_ids=state.completed_topic_ids,
            )
        except ValueError:
            pass

    prop_hist = ProposalHistorySnapshot(
        tenant_id=state.tenant_id,
        session_id=state.session_id,
        plan_id=state.story_plan.plan_id,
        records=(),
    )
    stall_state = StallEvaluationState(
        tenant_id=state.tenant_id,
        session_id=state.session_id,
        plan_id=state.story_plan.plan_id,
        plan_revision=state.story_plan.plan_revision,
        active_sku_id=state.active_sku_id,
    )
    return (
        registry.to_ledger_snapshot(),
        prop_hist,
        None,
        stall_state,
        registry,
    )


def execute_e04_chunk_generation(
    *,
    state: AgentState,
    deps: E04GraphRuntimeDeps,
    ctx: E04TurnExecutionContext,
    node_name: str,
    template_name: str,
    variables: Optional[Mapping[str, str]],
    arc_id: str,
    topic: StoryTopic,
    rewrite_attempt: int,
    extra_state_updates: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """Thực thi lời gọi LLM E04 có fencing/budget/pending-retry và hydrate `SpeechCandidate(DRAFT)`."""
    if ctx.current_snapshot is None:
        ctx.non_retryable_failure = "MISSING_COHERENT_EVIDENCE_SNAPSHOT"
        ctx.last_failure = E04ClassifiedFailure(
            priority=E04FailurePriority.P1_SECURITY_PLAN_RIGHTS,
            code="MISSING_COHERENT_EVIDENCE_SNAPSHOT",
            reason_codes=("MISSING_COHERENT_EVIDENCE_SNAPSHOT",),
            source_stage=node_name,
            details="Thiếu CoherentRuntimeEvidenceSnapshot khi gọi sinh nháp.",
        )
        return validate_e04_node_updates(state, node_name, ctx, deps)

    snapshot = ctx.current_snapshot
    evidence = snapshot.view
    resolved_extra = dict(extra_state_updates or {})

    if ctx.transient_retry_active:
        pending = ctx.pending_retry_request
        ctx.transient_retry_active = False
        if pending is None:
            reason = "Thiếu PendingRetryRequest khi quay lại từ transient_retry."
            ctx.non_retryable_failure = reason
            ctx.last_failure = E04ClassifiedFailure(
                priority=E04FailurePriority.P1_SECURITY_PLAN_RIGHTS,
                code="MISSING_PENDING_RETRY_REQUEST",
                reason_codes=("MISSING_PENDING_RETRY_REQUEST",),
                source_stage=node_name,
                details=reason,
            )
            return validate_e04_node_updates(
                state,
                node_name,
                ctx,
                deps,
                draft_chunk=None,
                draft_candidate=None,
                **resolved_extra,
            )

        stale_err = validate_pending_retry_request(
            pending,
            state,
            ctx,
            expected_caller_node=node_name,
        )
        if stale_err is not None:
            ctx.pending_retry_request = None
            ctx.non_retryable_failure = f"STALE_PENDING_RETRY_REQUEST: {stale_err}"
            ctx.last_failure = E04ClassifiedFailure(
                priority=E04FailurePriority.P1_SECURITY_PLAN_RIGHTS,
                code="STALE_PENDING_RETRY_REQUEST",
                reason_codes=("STALE_PENDING_RETRY_REQUEST",),
                source_stage=node_name,
                details=stale_err,
            )
            return validate_e04_node_updates(
                state,
                node_name,
                ctx,
                deps,
                draft_chunk=None,
                draft_candidate=None,
                **resolved_extra,
            )

        request = pending.generation_request
        call_role = pending.effective_caller_role
        effective_rewrite_attempt = pending.rewrite_attempt
        pending_req = pending
    else:
        if variables is None:
            raise ValueError("variables không được None cho lần gọi mới (không phải transient_retry).")
        template = load_prompt_template(template_name, prompts_dir=deps.prompts_dir)
        ctx.prompt_hashes[template.name] = template.sha256
        user_prompt = render_prompt_template(template, variables)

        if node_name == NODE_BOUNDED_REWRITE:
            call_role = CallRole.BOUNDED_REWRITE
        elif ctx.is_replan_draft:
            call_role = CallRole.REPLAN_DRAFT
            ctx.is_replan_draft = False
        else:
            call_role = CallRole.INITIAL_DRAFT

        effective_rewrite_attempt = rewrite_attempt
        request_id = f"{ctx.turn_id}-{topic.topic_id}-r{effective_rewrite_attempt}"
        fixture_key = (
            f"{topic.topic_id}:r{effective_rewrite_attempt}"
            if effective_rewrite_attempt > 0
            else topic.topic_id
        )
        request = GenerationRequest(
            request_id=request_id,
            system_prompt=(
                "Bạn là agent kể chuyện bán hàng tiếng Việt P06 thuộc HOSTRA AI. "
                "Tuân thủ chặt I-02 (chỉ nháp), I-04 (khóa SKU hiện hành) và chỉ xuất JSON thuần túy."
            ),
            user_prompt=user_prompt,
            prompt_version=template.version,
            data_classification=deps.data_classification,
            seed=deps.seed,
            metadata={
                "fixture_key": fixture_key,
                "turn_id": ctx.turn_id,
                "topic_id": topic.topic_id,
                "active_sku_id": state.active_sku_id,
                "rewrite_attempt": effective_rewrite_attempt,
                "call_role": call_role.value,
            },
        )
        req_digest = compute_generation_request_digest(request)
        pending_req = PendingRetryRequest(
            caller_node=NODE_BOUNDED_REWRITE if node_name == NODE_BOUNDED_REWRITE else NODE_DRAFT_CHUNK,
            generation_request=request,
            effective_caller_role=CallRole.TRANSIENT_RETRY,
            topic_id=topic.topic_id,
            arc_id=arc_id,
            rewrite_attempt=effective_rewrite_attempt,
            request_digest=req_digest,
            tenant_id=state.tenant_id,
            session_id=state.session_id,
            session_epoch=state.session_epoch,
            plan_id=state.story_plan.plan_id,
            plan_revision=state.story_plan.plan_revision,
            approved_plan_sha256=ctx.approved_plan_sha256,
            active_sku_id=state.active_sku_id,
            snapshot_versions=snapshot.snapshot_versions,
            evidence_fingerprint=snapshot.evidence_fingerprint,
        )
        ctx.pending_retry_request = pending_req

    owns_executor = deps.provider_executor is None
    executor = (
        deps.provider_executor
        if deps.provider_executor is not None
        else E04ProviderCallExecutor(
            session_coordinator=deps.session_coordinator,
            monotonic_clock=deps.monotonic_clock,
            sleep_fn=deps.sleep_fn,
        )
    )

    call_start_mono = float(deps.monotonic_clock())
    prev_logical = ctx.budget_manager.snapshot().state.logical_calls_used
    gen_result = None
    try:
        gen_result = executor.execute_call(
            provider=deps.llm_provider,
            request=request,
            output_schema=ChunkDraftLLMOutput,
            budget_manager=ctx.budget_manager,
            call_role=call_role,
            provider_timeout_sec=deps.provider_timeout_sec,
            request_digest=pending_req.request_digest,
        )
    except E04ExecutionRejectedError as exc:
        classified = E04FailureClassifier.classify_exception(
            exc,
            source_stage=node_name,
            remaining_transient_retries=0,
        )
        ctx.last_failure = classified
        ctx.non_retryable_failure = f"{classified.code}: {classified.details}"
        ctx.pending_retry_request = None
        ctx.covered_claim_ids = ()
        reason_msg = f"{classified.code}: {classified.details}"
        ctx.draft_attempts.append(
            DraftAttemptTrace(
                attempt=effective_rewrite_attempt,
                topic_id=topic.topic_id,
                succeeded=False,
                is_retryable=False,
                failure_reasons=(reason_msg,),
            )
        )
        return validate_e04_node_updates(
            state,
            node_name,
            ctx,
            deps,
            draft_chunk=None,
            draft_candidate=None,
            rewrite_budget=_build_retry_budget_update(
                state.rewrite_budget,
                retries_used=effective_rewrite_attempt,
                reasons=[reason_msg],
            ),
            **resolved_extra,
        )
    except ProviderError as exc:
        if exc.telemetry is not None:
            ctx.telemetry_records.append(exc.telemetry)
        snap_after = ctx.budget_manager.snapshot()
        is_pre_entry = snap_after.state.logical_calls_used == prev_logical
        ctx.last_p5_was_pre_entry = is_pre_entry
        if is_pre_entry and call_role == CallRole.TRANSIENT_RETRY:
            # Chi dem pre-entry P5 cho luot TRANSIENT_RETRY that su chua commit vào budget_manager (`F-C1-05`).
            ctx.pre_entry_p5_retries_used += 1
        rem_t = max(
            0,
            snap_after.state.max_transient_retries
            - (snap_after.state.transient_retries_used + ctx.pre_entry_p5_retries_used),
        )
        classified = E04FailureClassifier.classify_exception(
            exc,
            source_stage=node_name,
            remaining_transient_retries=rem_t,
        )
        ctx.last_failure = classified
        ctx.covered_claim_ids = ()
        if (
            classified.priority <= E04FailurePriority.P3_BUDGET_OR_DEADLINE_EXHAUSTED
            or (not classified.is_retryable_transient and not classified.is_retryable_rewrite)
        ):
            ctx.non_retryable_failure = f"{classified.code}: {classified.details}"
            ctx.pending_retry_request = None
            ctx.last_p5_was_pre_entry = False
        elif not classified.is_retryable_transient:
            ctx.pending_retry_request = None
            ctx.last_p5_was_pre_entry = False

        reason_msg = f"{classified.code}: {classified.details}"
        ctx.draft_attempts.append(
            DraftAttemptTrace(
                attempt=effective_rewrite_attempt,
                topic_id=topic.topic_id,
                succeeded=False,
                is_retryable=bool(classified.is_retryable_transient or classified.is_retryable_rewrite),
                failure_reasons=(reason_msg,),
            )
        )
        return validate_e04_node_updates(
            state,
            node_name,
            ctx,
            deps,
            draft_chunk=None,
            draft_candidate=None,
            rewrite_budget=_build_retry_budget_update(
                state.rewrite_budget,
                retries_used=effective_rewrite_attempt,
                reasons=[reason_msg],
            ),
            **resolved_extra,
        )
    finally:
        call_end_mono = float(deps.monotonic_clock())
        if call_role != CallRole.INITIAL_DRAFT:
            elapsed_ms = max(0.0, (call_end_mono - call_start_mono) * MS_PER_SECOND_FLOAT)
            pacing_ms = 0.0
            if gen_result is not None and gen_result.telemetry.pacing_sleep_ms is not None:
                pacing_ms = max(0.0, float(gen_result.telemetry.pacing_sleep_ms))
            ctx.retry_rewrite_replan_overhead_ms += max(0.0, elapsed_ms - pacing_ms)
        if owns_executor:
            executor.close(wait=False)

    assert gen_result is not None
    ctx.pending_retry_request = None
    ctx.telemetry_records.append(gen_result.telemetry)
    draft: ChunkDraftLLMOutput = gen_result.parsed_output

    max_duration_ms = int(round(deps.max_chunk_duration_sec * MS_PER_SECOND_FLOAT))
    duration_eval = deps.clock.evaluate_speech_duration(
        draft.text,
        max_duration_ms=max_duration_ms,
    )
    estimated_duration_sec = duration_eval.raw_ms / MS_PER_SECOND_FLOAT
    chunk_id = f"{ctx.turn_id}-{topic.topic_id}-c{ctx.sequence_index}-r{effective_rewrite_attempt}"
    candidate_id = f"cand-{ctx.turn_id}-r{effective_rewrite_attempt}"

    version_binding = evidence.to_version_binding(
        cited_evidence_ids=draft.cited_evidence_ids,
        stated_price_vnd=draft.stated_price_vnd,
        mentions_ocop=draft.mentions_ocop,
    )

    def _build_draft_candidate(duration_sec: float) -> SpeechCandidate:
        return SpeechCandidate(
            candidate_id=candidate_id,
            turn_id=ctx.turn_id,
            tenant_id=state.tenant_id,
            session_id=state.session_id,
            session_epoch=state.session_epoch,
            origin=CandidateOrigin.PROACTIVE_STORY,
            source_chunk_id=chunk_id,
            scope_mode=TargetScopeMode.SINGLE_SKU,
            sku_refs=[state.active_sku_id],
            sku_bindings=[version_binding],
            session_rights_version=deps.session_rights_version,
            intent=f"PROACTIVE_STORY:{topic.topic_id}",
            text=draft.text,
            safe_summary=f"Arc {arc_id} / Topic {topic.topic_id} (attempt {effective_rewrite_attempt})",
            semantic_breakpoint=draft.semantic_breakpoint,
            estimated_duration_sec=duration_sec,
            proposed_coverage=ProposedResponseCoverage(
                covered_topic_ids=[topic.topic_id],
                covered_intents=[topic.title],
                coverage_mode=CoverageMode.FULL,
                is_authoritative=False,
            ),
            verification_status=CandidateVerificationStatus.DRAFT,
            rewrite_attempt=effective_rewrite_attempt,
            created_at=deps.clock.now(),
        )

    if duration_eval.exceeds_limit:
        if effective_rewrite_attempt == 0:
            # Clamp <= MAX_CHUNK_DURATION_SEC để không crash StrictDurationSec trước bước OVER_MAX_DURATION_SEC.
            ctx.original_draft_candidate = _build_draft_candidate(
                min(estimated_duration_sec, MAX_CHUNK_DURATION_SEC)
            )
        ctx.last_failed_draft_text = draft.text
        ctx.covered_claim_ids = ()
        word_count = len(draft.text.split())
        max_words, target_range = _compute_word_budget(deps.max_chunk_duration_sec)
        over_reason = (
            f"OVER_MAX_DURATION_SEC: Lời thoại hiện dài {word_count} từ "
            f"(~{duration_eval.raw_ms / MS_PER_SECOND_FLOAT:.2f}s), vượt quá giới hạn "
            f"{deps.max_chunk_duration_sec:.2f}s (tối đa {max_words} từ). Hãy rút gọn về "
            f"{target_range}, giữ nguyên talking_points của chủ đề và bỏ phần lặp tên/giá nếu không cần."
        )
        ctx.last_failure = E04ClassifiedFailure(
            priority=E04FailurePriority.P7_RETRYABLE_CONTENT_OR_VERIFICATION,
            code="OVER_MAX_DURATION_SEC",
            reason_codes=("OVER_MAX_DURATION_SEC",),
            source_stage=node_name,
            details=over_reason,
            is_infra_fault=False,
            is_retryable_rewrite=True,
        )
        ctx.draft_attempts.append(
            DraftAttemptTrace(
                attempt=effective_rewrite_attempt,
                topic_id=topic.topic_id,
                text=draft.text,
                cited_evidence_ids=tuple(draft.cited_evidence_ids),
                estimated_duration_sec=estimated_duration_sec,
                succeeded=False,
                is_retryable=True,
                failure_reasons=(over_reason,),
            )
        )
        return validate_e04_node_updates(
            state,
            node_name,
            ctx,
            deps,
            draft_chunk=None,
            draft_candidate=None,
            rewrite_budget=_build_retry_budget_update(
                state.rewrite_budget,
                retries_used=effective_rewrite_attempt,
                reasons=[over_reason],
            ),
            **resolved_extra,
        )

    draft_candidate = _build_draft_candidate(estimated_duration_sec)
    if effective_rewrite_attempt == 0:
        ctx.original_draft_candidate = draft_candidate

    story_chunk = StoryChunk(
        chunk_id=chunk_id,
        plan_id=state.story_plan.plan_id,
        plan_revision=state.story_plan.plan_revision,
        arc_id=arc_id,
        topic_id=topic.topic_id,
        sequence_index=ctx.sequence_index,
        role=draft.role,
        sku_id=state.active_sku_id,
        text=draft.text,
        cited_evidence_ids=list(draft.cited_evidence_ids),
        estimated_duration_sec=estimated_duration_sec,
        semantic_breakpoint=draft.semantic_breakpoint,
        breakpoint_type=draft.breakpoint_type,
        rationale=draft.rationale,
        created_at=deps.clock.now(),
    )

    ctx.covered_claim_ids = tuple(draft.covered_claim_ids)
    ctx.last_failed_draft_text = draft.text
    ctx.last_failure = None
    ctx.draft_attempts.append(
        DraftAttemptTrace(
            attempt=effective_rewrite_attempt,
            candidate_id=candidate_id,
            chunk_id=chunk_id,
            topic_id=topic.topic_id,
            text=draft.text,
            cited_evidence_ids=tuple(draft.cited_evidence_ids),
            estimated_duration_sec=estimated_duration_sec,
            succeeded=True,
            is_retryable=True,
            failure_reasons=(),
        )
    )
    return validate_e04_node_updates(
        state,
        node_name,
        ctx,
        deps,
        draft_chunk=story_chunk,
        draft_candidate=draft_candidate,
        rewrite_budget=RewriteBudgetState(
            max_retries=state.rewrite_budget.max_retries,
            retries_used=effective_rewrite_attempt,
            last_failure_reasons=[],
        ),
        **resolved_extra,
    )


__all__ = [
    "MS_PER_SECOND_FLOAT",
    "build_base_prompt_variables",
    "build_replan_scope_context",
    "build_replanner_inputs",
    "compute_generation_request_digest",
    "execute_e04_chunk_generation",
    "resolve_provider_admission_params",
    "sync_topic_block_from_failure",
    "validate_e04_node_updates",
    "validate_pending_retry_request",
]
