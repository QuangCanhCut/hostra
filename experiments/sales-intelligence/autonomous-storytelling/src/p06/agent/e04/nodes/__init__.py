"""Tập hợp 12 node thực thi của đồ thị `P06-E04` (`p06.agent.e04.nodes`).

1. File này giải quyết vấn đề gì?
   Cung cấp điểm nhập thống nhất cho toàn bộ 12 node LangGraph chuyên biệt của kiến trúc
   `P06-E04` mà không làm rò rỉ phụ thuộc vào gói `E01` (`p06.agent.nodes`).
2. Trách nhiệm chính của module là gì?
   Tái xuất 12 hàm chạy node (`run_load_context`, `run_plan_chunk`, `run_draft_chunk`,
   `run_check_repetition`, `run_check_guardrails`, `run_verify_p05`, `run_bounded_rewrite`,
   `run_transient_retry`, `run_tactical_replan`, `run_emit_advisory_proposal`,
   `run_safe_fallback`, `run_finalize_candidate`) qua `__all__`.
3. Module này liên kết với các thành phần nào?
   Tổng hợp 9 node luồng đồ thị/phục hồi (`B3`) và 3 node an toàn/fallback (`B4`).
4. Input và output chính là gì?
   Xuất khẩu các hàm chạy node nhận `(state: AgentState, deps: E04GraphRuntimeDeps, ctx: E04TurnExecutionContext)`.
5. Có những constraints hoặc invariants quan trọng nào?
   - Không nhập hoặc sửa đổi `p06.agent.nodes` của `E01`.
"""

from __future__ import annotations

from p06.agent.e04.nodes.bounded_rewrite import run_bounded_rewrite
from p06.agent.e04.nodes.check_guardrails import run_check_guardrails
from p06.agent.e04.nodes.check_repetition import run_check_repetition
from p06.agent.e04.nodes.draft_chunk import run_draft_chunk
from p06.agent.e04.nodes.emit_advisory_proposal import run_emit_advisory_proposal
from p06.agent.e04.nodes.finalize_candidate import run_finalize_candidate
from p06.agent.e04.nodes.load_context import run_load_context
from p06.agent.e04.nodes.plan_chunk import run_plan_chunk
from p06.agent.e04.nodes.safe_fallback import run_safe_fallback
from p06.agent.e04.nodes.tactical_replan import run_tactical_replan
from p06.agent.e04.nodes.transient_retry import run_transient_retry
from p06.agent.e04.nodes.verify_p05 import run_verify_p05

__all__ = [
    "run_bounded_rewrite",
    "run_check_guardrails",
    "run_check_repetition",
    "run_draft_chunk",
    "run_emit_advisory_proposal",
    "run_finalize_candidate",
    "run_load_context",
    "run_plan_chunk",
    "run_safe_fallback",
    "run_tactical_replan",
    "run_transient_retry",
    "run_verify_p05",
]
