"""Gói runtime `P06-E04` (`p06.agent.e04`) tách biệt khỏi đồ thị `E01` (`E04-T06`).

1. File này giải quyết vấn đề gì?
   Cung cấp điểm nhập thống nhất cho toàn bộ hệ thống thực thi `P06-E04`: nền tảng ngân sách,
   fencing provider, trạng thái phục hồi, phân loại lỗi 7 mức, phụ thuộc runtime, pipeline
   kiểm chứng dùng chung 3 checkpoint, bộ định tuyến `T-1`/`T-2` và đồ thị LangGraph 12-node.
2. Trách nhiệm chính của module là gì?
   Tái xuất các API công khai từ `budget_manager`, `provider_executor`, `recovery_state`,
   `failure_routing`, `deps`, `verification_pipeline`, `routing`, `graph`, và `nodes`.
3. Module này liên kết với các thành phần nào?
   Tổng hợp toàn bộ phân hệ `p06.agent.e04.*` phục vụ `B3`, `B4`, và `B5` (`SessionRunner`).
4. Input và output chính là gì?
   Không xử lý logic runtime lúc import; xuất khẩu các hợp đồng, hàm dựng đồ thị và hàm thực thi lượt.
5. Có những constraints hoặc invariants quan trọng nào?
   - Cô lập tuyệt đối khỏi đồ thị `E01` (`p06.agent.graph`, `p06.agent.routing`).
"""

from __future__ import annotations

from p06.agent.e04.budget_manager import (
    AttemptIdentityCollisionError,
    AttemptLifecycleStage,
    BudgetMutationAfterCommitError,
    ReplanScopeContext,
    ScopedAttemptIdentity,
    SessionAdmissionDecision,
    SessionBudgetConfig,
    SessionBudgetCoordinator,
    SessionBudgetSnapshot,
    TurnAdmissionDecision,
    TurnBudgetManager,
    TurnBudgetSnapshot,
    TurnCallTicket,
)
from p06.agent.e04.deps import (
    E04GraphRuntimeDeps,
    E04GuardrailCheckBundle,
    E04P05VerificationOutcome,
    E04PreDispatchOutcome,
    E04TurnExecutionContext,
    PendingRetryRequest,
)
from p06.agent.e04.failure_routing import (
    E04ClassifiedFailure,
    E04FailureClassifier,
    E04FailurePriority,
)
from p06.agent.e04.graph import build_e04_storytelling_graph, run_e04_storytelling_turn
from p06.agent.e04.nodes import (
    run_bounded_rewrite,
    run_check_guardrails,
    run_check_repetition,
    run_draft_chunk,
    run_emit_advisory_proposal,
    run_finalize_candidate,
    run_load_context,
    run_plan_chunk,
    run_safe_fallback,
    run_tactical_replan,
    run_transient_retry,
    run_verify_p05,
)
from p06.agent.e04.provider_executor import (
    DEFAULT_MAX_TOTAL_OUTSTANDING_WORKERS,
    E04CallerTimeoutError,
    E04ExecutionRejectedError,
    E04ProviderCallExecutor,
    WorkerPoolBudget,
    get_or_create_provider_worker_pool,
)
from p06.agent.e04.recovery_state import (
    E04RecoveryStateManager,
    E04SessionRecoveryState,
    compute_full_e04_story_plan_sha256,
)
from p06.agent.e04.routing import (
    E04_CANONICAL_NODES,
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
    compute_e04_node_bound,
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
from p06.agent.e04.verification_pipeline import E04VerificationPipeline

__all__ = [
    "AttemptIdentityCollisionError",
    "AttemptLifecycleStage",
    "BudgetMutationAfterCommitError",
    "DEFAULT_MAX_TOTAL_OUTSTANDING_WORKERS",
    "E04CallerTimeoutError",
    "E04ClassifiedFailure",
    "E04ExecutionRejectedError",
    "E04FailureClassifier",
    "E04FailurePriority",
    "E04GraphRuntimeDeps",
    "E04GuardrailCheckBundle",
    "E04P05VerificationOutcome",
    "E04PreDispatchOutcome",
    "E04ProviderCallExecutor",
    "E04RecoveryStateManager",
    "E04SessionRecoveryState",
    "E04TurnExecutionContext",
    "E04VerificationPipeline",
    "E04_CANONICAL_NODES",
    "NODE_BOUNDED_REWRITE",
    "NODE_CHECK_GUARDRAILS",
    "NODE_CHECK_REPETITION",
    "NODE_DRAFT_CHUNK",
    "NODE_EMIT_ADVISORY_PROPOSAL",
    "NODE_FINALIZE_CANDIDATE",
    "NODE_LOAD_CONTEXT",
    "NODE_PLAN_CHUNK",
    "NODE_SAFE_FALLBACK",
    "NODE_TACTICAL_REPLAN",
    "NODE_TRANSIENT_RETRY",
    "NODE_VERIFY_P05",
    "PendingRetryRequest",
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
    "WorkerPoolBudget",
    "build_e04_storytelling_graph",
    "compute_e04_node_bound",
    "compute_e04_recursion_limit",
    "compute_full_e04_story_plan_sha256",
    "get_or_create_provider_worker_pool",
    "route_after_bounded_rewrite",
    "route_after_check_guardrails",
    "route_after_check_repetition",
    "route_after_draft_chunk",
    "route_after_emit_advisory_proposal",
    "route_after_load_context",
    "route_after_plan_chunk",
    "route_after_tactical_replan",
    "route_after_transient_retry",
    "route_after_verify_p05",
    "run_bounded_rewrite",
    "run_check_guardrails",
    "run_check_repetition",
    "run_draft_chunk",
    "run_e04_storytelling_turn",
    "run_emit_advisory_proposal",
    "run_finalize_candidate",
    "run_load_context",
    "run_plan_chunk",
    "run_safe_fallback",
    "run_tactical_replan",
    "run_transient_retry",
    "run_verify_p05",
]
