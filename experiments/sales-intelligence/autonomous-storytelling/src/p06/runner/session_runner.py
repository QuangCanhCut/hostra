"""Bộ điều phối phiên thực nghiệm cô lập hoàn toàn cho P06-E01 (`session_runner.py`).

1. File này giải quyết vấn đề gì?
   Chạy trọn vẹn một cấu hình `ExperimentRunConfig` (trên toàn bộ `pinned_sku_ids`) bằng
   đồng hồ ảo `VirtualClock`, bộ nhớ và harness cô lập hoàn toàn giữa các lần chạy, xử lý
   các ngưỡng dừng an toàn, đánh giá bằng chứng và xuất đủ 10 tệp artifact bất biến.
2. Trách nhiệm chính của module là gì?
   Định nghĩa `ExperimentRunnerResult` và hàm `run_experiment()` hỗ trợ cả 3 phương pháp
   (`script_first_deterministic`, `script_first_upfront_llm`, `langgraph_structured_story`).
3. Module này liên kết với các thành phần nào?
   Tích hợp `p06.agent.graph`, `p06.baselines.script_first`, `p06.adapters`, `p06.simulation`,
   `p06.memory`, `p06.providers.factory`, `p06.runner.mock_fixtures`, `p06.runner.evidence_collector`,
   `p06.runner.manifest`, và gọi lười `p06.evaluation.evaluator.evaluate_run` (nếu có).
4. Input và output chính là gì?
   Input là `ExperimentRunConfig` cùng các dependency tiêm tùy chọn phục vụ kiểm thử;
   Output là `ExperimentRunnerResult` chứa `run_id`, `run_dir`, `manifest`, `evidence`, `report`.
5. Có những constraints hoặc invariants quan trọng nào?
   - Không chia sẻ bất kỳ trạng thái khả biến nào giữa hai lần gọi `run_experiment()`.
   - Tôn trọng tuyệt đối Offline Guard đối với `ollama` và `gemini` khi `allow_live_provider=False`.
   - Khi `FALLBACK_PREAPPROVED` được phát, KHÔNG truyền `next_topic_id_hint` vào
     `register_pending_turn` để giữ nguyên chủ đề đang dở.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Final, Optional

from pydantic import BaseModel, ConfigDict

from p06.adapters.interfaces import AckApplyStatus, PlaybackAckResult
from p06.adapters.mocks.playback_bus import MockPlaybackAckBus
from p06.adapters.p05_knowledge_adapter import P05KnowledgeAdapter
from p06.adapters.trusted_evidence_bridge import (
    IncoherentEvidenceSnapshotError,
    P05TrustedEvidenceBridge,
    compute_full_e04_story_plan_sha256,
)
from p06.agent.deps import AgentTurnResult, GraphRuntimeDeps
from p06.agent.e04.budget_manager import SessionBudgetConfig, SessionBudgetCoordinator
from p06.agent.e04.deps import E04GraphRuntimeDeps
from p06.agent.e04.graph import run_e04_storytelling_turn
from p06.agent.e04.provider_executor import E04ProviderCallExecutor
from p06.agent.e04.recovery_state import E04RecoveryStateManager
from p06.agent.e04.routing import NODE_TRANSIENT_RETRY
from p06.agent.e04.verification_pipeline import E04VerificationPipeline
from p06.agent.graph import run_storytelling_turn
from p06.baselines.script_first import (
    BaselineScriptSource,
    BaselineSessionResult,
    ScriptFirstBaseline,
)
from p06.evaluation.models import EvaluationReport, RunEvidence
from p06.memory.played_history import ShortTermPlayedHistory
from p06.memory.repetition_detector import RepetitionDetector
from p06.memory.semantic_memory import NoOpSemanticMemory
from p06.memory.topic_coverage import GlobalTopicCoverage
from p06.memory.viewer_context import SessionViewerContext
from p06.guardrails.fallback_refresh import BoundFallbackCandidate, FallbackRefreshService
from p06.guardrails.fallback_selector import normalize_fallback_text
from p06.guardrails.qualifier_preservation_guard import (
    CurrentQualifierContext,
    QualifierPreservationGuard,
    QualifierRequirementKind,
)
from p06.guardrails.spoken_text_hygiene import check_spoken_text_hygiene
from p06.providers.base import (
    LLMProvider,
    ProviderConfigError,
    ProviderRateLimitError,
    ProviderTier,
    TokenUsageSource,
)
from p06.providers.factory import ProviderFactory
from p06.providers.mock_provider import DEFAULT_MOCK_MODEL_ID
from p06.runner.config import (
    DEFAULT_MAX_CHUNK_DURATION_SEC,
    DEFAULT_PROMPTS_DIR,
    LIVE_PROVIDERS,
    ExperimentMethod,
    ExperimentRunConfig,
    RunTerminationReason,
    RuntimeExecutionMode,
    load_e01_story_plan,
    load_yaml_mapping,
    resolve_dataset_profile,
    resolve_default_turn_budget_config,
    resolve_session_abort_thresholds,
)
from p06.runner.evidence_collector import EvidenceCollector
from p06.runner.manifest import (
    build_experiment_manifest,
    generate_run_id,
    persist_run_artifacts,
)
from p06.runner.mock_fixtures import build_e01_mock_provider
from p06.schemas.candidate import (
    CandidateOrigin,
    CandidateVerificationStatus,
    CoverageMode,
    ProposedResponseCoverage,
    SpeechCandidate,
    TargetScopeMode,
)
from p06.schemas.events import PlaybackOutcomeStatus, StoryCheckpoint
from p06.schemas.resilience import (
    DegradationSignal,
    DegradationType,
    QualifierCategory,
    QualifierCheckStatus,
    ReplanFlexibilityPolicy,
    VerificationProvenanceRecord,
)
from p06.schemas.state import DEFAULT_PLAYED_HISTORY_WINDOW, AgentTurnOutcome
from p06.schemas.story import NonBlankStr, StoryPlan, StoryTopic
from p06.simulation.playback_harness import SimulatedPlaybackHarness
from p06.simulation.virtual_clock import DEFAULT_SPEECH_WORDS_PER_SEC, VirtualClock

_MS_PER_SECOND: Final[float] = 1000.0
_MAX_FALLBACK_WORDS: Final[int] = int(DEFAULT_MAX_CHUNK_DURATION_SEC * DEFAULT_SPEECH_WORDS_PER_SEC)


class ExperimentRunnerResult(BaseModel):
    """Kết quả trọn vẹn của một lượt chạy thực nghiệm đã lưu artifact xuống đĩa."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    run_id: NonBlankStr
    run_dir: Path
    manifest: dict[str, Any]
    evidence: RunEvidence
    report: Optional[EvaluationReport] = None
    termination_reason: RunTerminationReason


def _find_initial_arc_and_topic(
    story_plan: StoryPlan,
    active_sku_id: str,
) -> tuple[str, Optional[str]]:
    """Tìm `(current_arc_id, next_topic_id)` khởi đầu hợp lệ cho `active_sku_id`."""
    sorted_arcs = sorted(story_plan.arcs, key=lambda item: item.position)
    resolved_arc_id: Optional[str] = None
    for arc in sorted_arcs:
        if arc.sku_id == active_sku_id or any(
            topic.sku_id == active_sku_id for topic in arc.topics
        ):
            resolved_arc_id = arc.arc_id
            break
    if resolved_arc_id is None:
        resolved_arc_id = sorted_arcs[0].arc_id

    resolved_topic_id: Optional[str] = None
    for arc in sorted_arcs:
        for topic in arc.topics:
            is_eligible = topic.sku_id == active_sku_id or (
                topic.sku_id is None and (arc.sku_id == active_sku_id or arc.sku_id is None)
            )
            if is_eligible:
                resolved_topic_id = topic.topic_id
                break
        if resolved_topic_id is not None:
            break
    return resolved_arc_id, resolved_topic_id


def _all_mandatory_topics_completed(
    story_plan: StoryPlan,
    completed_topic_ids: frozenset[str],
) -> bool:
    """Kiểm tra toàn bộ chủ đề bắt buộc trong `StoryPlan` đã nhận ACK phát hoàn tất hay chưa."""
    mandatory_ids = {
        topic.topic_id
        for arc in story_plan.arcs
        for topic in arc.topics
        if topic.is_mandatory
    }
    return mandatory_ids.issubset(completed_topic_ids)


def _select_complete_fallback_texts(evidence: SkuEvidenceView, price_display: str) -> list[str]:
    """Tạo tối đa 2 câu dự phòng tiếng Việt hoàn chỉnh, không cắt cụt giữa câu và vừa trần 8 giây.

    Mỗi mẫu đều giữ đủ tên SKU + giá niêm yết đã kiểm chứng để P05 xác thực, đồng thời
    khác nhau ở thông tin quy cách/xuất xứ nhằm tránh lặp nguyên văn khi có 2 lần fallback.
    """
    primary_candidates = (
        f"{evidence.sku_name} hiện có giá niêm yết {price_display}.",
        f"{evidence.sku_name}: giá niêm yết {price_display}.",
    )
    secondary_candidates = (
        f"{evidence.sku_name}, nguồn gốc {evidence.origin}, giá {price_display}."
        if evidence.origin
        else "",
        f"{evidence.sku_name}, quy cách {evidence.weight_display}, giá {price_display}."
        if evidence.weight_display
        else "",
        f"Giá niêm yết của {evidence.sku_name} là {price_display}.",
    )

    selected: list[str] = []
    seen_norm: set[str] = set()
    for group in (primary_candidates, secondary_candidates):
        for raw_sentence in group:
            sentence = raw_sentence.strip()
            if not sentence:
                continue
            word_count = len(sentence.split())
            duration_sec = VirtualClock.estimate_raw_speech_duration_ms(sentence) / _MS_PER_SECOND
            if (
                word_count <= _MAX_FALLBACK_WORDS
                and duration_sec <= DEFAULT_MAX_CHUNK_DURATION_SEC
                and check_spoken_text_hygiene(sentence).passed
            ):
                norm = normalize_fallback_text(sentence)
                if norm not in seen_norm:
                    seen_norm.add(norm)
                    selected.append(sentence)
                break
    return selected


def _build_default_fallbacks_by_sku(
    *,
    story_plan: StoryPlan,
    evidence_adapter: P05KnowledgeAdapter,
    at_time: datetime,
    session_epoch: int = 1,
) -> dict[str, tuple[SpeechCandidate, ...]]:
    """Tạo các câu dự phòng `PREAPPROVED_FALLBACK` hoàn chỉnh, hợp lệ cho từng SKU trong kế hoạch."""
    fallbacks_by_sku: dict[str, tuple[SpeechCandidate, ...]] = {}
    for sku_id in story_plan.pinned_sku_ids:
        try:
            evidence = evidence_adapter.get_sku_evidence(
                story_plan.tenant_id,
                sku_id,
                at_time=at_time,
            )
        except (KeyError, PermissionError, ValueError):
            fallbacks_by_sku[sku_id] = ()
            continue

        if not evidence.is_eligible or not evidence.approved_chunks:
            fallbacks_by_sku[sku_id] = ()
            continue

        shipping_chunk = next(
            (chunk for chunk in evidence.approved_chunks if "shipping" in chunk["evidence_id"]),
            evidence.approved_chunks[0],
        )
        price_display = f"{evidence.price_vnd:,}".replace(",", ".") + "đ"
        fallback_texts = _select_complete_fallback_texts(evidence, price_display)
        if not fallback_texts:
            fallbacks_by_sku[sku_id] = ()
            continue

        candidates: list[SpeechCandidate] = []
        for idx, sentence in enumerate(fallback_texts):
            duration_sec = VirtualClock.estimate_raw_speech_duration_ms(sentence) / _MS_PER_SECOND
            binding = evidence.to_version_binding(
                cited_evidence_ids=[shipping_chunk["evidence_id"]],
                stated_price_vnd=evidence.price_vnd,
                mentions_ocop=False,
            )
            suffix = "" if idx == 0 else f"-v{idx + 1}"
            candidates.append(
                SpeechCandidate(
                    candidate_id=f"fb-{sku_id.lower()}-e{session_epoch}{suffix}",
                    tenant_id=story_plan.tenant_id,
                    session_id=story_plan.session_id,
                    session_epoch=session_epoch,
                    origin=CandidateOrigin.PREAPPROVED_FALLBACK,
                    scope_mode=TargetScopeMode.SINGLE_SKU,
                    sku_refs=[sku_id],
                    sku_bindings=[binding],
                    session_rights_version=1,
                    intent="FALLBACK_SAFE_INFO",
                    text=sentence,
                    estimated_duration_sec=duration_sec,
                    proposed_coverage=ProposedResponseCoverage(
                        covered_topic_ids=[],
                        covered_intents=["Thông tin sản phẩm an toàn"],
                        coverage_mode=CoverageMode.FULL,
                        is_authoritative=False,
                    ),
                    verification_status=CandidateVerificationStatus.DRAFT,
                )
            )
        fallbacks_by_sku[sku_id] = tuple(candidates)
    return fallbacks_by_sku


def _find_matching_chunk_id_for_clause(
    approved_chunks: Sequence[Mapping[str, Any]],
    source_id: str,
    keywords: Sequence[str],
) -> Optional[str]:
    """Tìm `evidence_id` nguồn hợp lệ gắn với yêu cầu an toàn/bảo quản của E04 fallback."""
    if source_id.startswith("chunk:"):
        parts = source_id.split(":")
        if len(parts) >= 2:
            raw_eid = parts[1]
            if any(ch.get("evidence_id") == raw_eid for ch in approved_chunks):
                return raw_eid
    for ch in approved_chunks:
        content_low = str(ch.get("content", "")).lower()
        if any(kw in content_low for kw in keywords):
            eid = str(ch.get("evidence_id", "")).strip()
            if eid:
                return eid
    return None


def _compact_sku_anchor_variants(evidence: SkuEvidenceView, price_display: str) -> tuple[tuple[str, ...], ...]:
    """Sinh các cụm mỏ neo tên SKU + giá theo thứ tự từ đầy đủ đến rút gọn an toàn."""
    full_name = " ".join(evidence.sku_name.split())
    # Loại bỏ một số từ mô tả phụ khi cần chừa ngân sách từ cho điều kiện an toàn/đổi trả <= 20 từ.
    short_name = re.sub(
        r"\b(nguyên chất|cổ thụ|sấy nứt vỏ|hộp thiếc|chai thủy tinh|chai|hộp)\b",
        "",
        full_name,
        flags=re.IGNORECASE,
    )
    short_name = re.sub(r"\b\d+(ml|g|kg|l)\b", "", short_name, flags=re.IGNORECASE)
    short_name = " ".join(short_name.split()).strip(" ,.-") or full_name
    tokens = short_name.split()
    minimal_name = " ".join(tokens[:2]) if len(tokens) > 2 else short_name
    core_short = re.sub(r"^(Hạt|Quả|Củ|Lá)\s+", "", short_name, flags=re.IGNORECASE).strip()
    core_tokens = core_short.split()
    ultra_raw = " ".join(core_tokens[:2]) if len(core_tokens) > 2 else core_short
    ultra_short = (ultra_raw[0].upper() + ultra_raw[1:]) if ultra_raw else short_name

    # Giữ nguyên cụm ghép danh từ quen thuộc như "Mật ong hoa cà phê Đắk Lắk 500ml" khi cần.
    medium_name = re.sub(r"\b(nguyên chất|sấy nứt vỏ)\b", "", full_name, flags=re.IGNORECASE)
    medium_name = " ".join(medium_name.split()).strip(" ,.-") or full_name

    origin_group: tuple[str, ...] = (
        (
            f"{full_name}, nguồn gốc {evidence.origin}, giá {price_display}",
            f"{short_name}, nguồn gốc {evidence.origin}, giá {price_display}",
        )
        if evidence.origin
        else (f"{full_name}, quy cách {evidence.weight_display}, giá {price_display}",)
    )
    return (
        (
            f"{full_name} hiện có giá niêm yết {price_display}",
            f"{full_name} giá {price_display}",
            f"{medium_name} {price_display}",
            f"{short_name} {price_display}",
            f"{ultra_short} {price_display}",
            f"{minimal_name} {price_display}",
        ),
        (
            f"Giá niêm yết {full_name} là {price_display}",
            f"Giá {medium_name} {price_display}",
            f"Giá {short_name} {price_display}",
            f"Giá {ultra_short} {price_display}",
            f"Giá {minimal_name} {price_display}",
        ),
        origin_group,
    )


def _extract_safety_clause_and_chunk(
    req_kind: QualifierRequirementKind,
    source_span: str,
    source_id: str,
    approved_chunks: Sequence[Mapping[str, Any]],
    *,
    compact: bool = True,
) -> tuple[str, Optional[str]]:
    """Trích xuất mệnh đề điều kiện ngắn gọn chuẩn T04 kèm `evidence_id` trích dẫn tương ứng."""
    span = " ".join(source_span.split()).strip(" .")
    if req_kind == QualifierRequirementKind.STORAGE_NO_REFRIGERATE:
        eid = _find_matching_chunk_id_for_clause(
            approved_chunks,
            source_id,
            ("tủ lạnh", "tu lanh"),
        )
        return "không để tủ lạnh", eid
    if req_kind == QualifierRequirementKind.AGE_RESTRICTION:
        m = re.search(r"dưới \d+ tuổi", span, flags=re.IGNORECASE)
        age_part = m.group(0).lower() if m else "nhỏ"
        clause = (
            f"trẻ {age_part} không dùng"
            if compact
            else f"không dùng cho trẻ em {age_part}"
        )
        eid = _find_matching_chunk_id_for_clause(
            approved_chunks,
            source_id,
            ("trẻ em", "tre em"),
        )
        return clause, eid
    if req_kind == QualifierRequirementKind.ALLERGEN_RESTRICTION:
        eid = _find_matching_chunk_id_for_clause(
            approved_chunks,
            source_id,
            ("dị ứng", "di ung"),
        )
        m = re.search(r"người dị ứng[^.,;]*", span, flags=re.IGNORECASE)
        target = m.group(0).lower() if m else "người dị ứng"
        return (
            f"không dùng {target}" if compact else f"không dùng cho {target}"
        ), eid
    if req_kind == QualifierRequirementKind.CAFFEINE_USAGE_RESTRICTION:
        eid = _find_matching_chunk_id_for_clause(
            approved_chunks,
            source_id,
            ("caffeine", "giờ ngủ", "gio ngu"),
        )
        return "người nhạy caffeine tránh uống sát giờ ngủ", eid
    if req_kind == QualifierRequirementKind.RETURN_POLICY_CONDITIONS:
        eid = _find_matching_chunk_id_for_clause(
            approved_chunks,
            source_id,
            ("đổi mới", "đổi trả", "ẩm mốc", "nứt vỡ"),
        )
        days_m = re.search(r"(\d+\s*ngày)", span, flags=re.IGNORECASE)
        days_txt = days_m.group(1).lower() if days_m else "7 ngày"
        unbox_txt = " khi mở hộp" if "mở hộp" in span.lower() else ""
        if "ỉu" in span.lower() and "ẩm mốc" in span.lower():
            return f"đổi mới {days_txt} nếu ỉu ẩm mốc{unbox_txt}", eid
        if "nứt vỡ" in span.lower() or "rò rỉ" in span.lower():
            return f"đổi mới {days_txt} nếu nứt vỡ rò rỉ", eid
        return f"đổi mới {days_txt}{unbox_txt}", eid
    eid = _find_matching_chunk_id_for_clause(approved_chunks, source_id, ())
    short_span = span if len(span.split()) <= 8 else ""
    return short_span, eid


def _build_e04_default_fallbacks_by_sku(
    *,
    story_plan: StoryPlan,
    evidence_adapter: P05KnowledgeAdapter,
    at_time: datetime,
    session_epoch: int = 1,
    max_chunk_duration_sec: float = DEFAULT_MAX_CHUNK_DURATION_SEC,
) -> dict[str, tuple[SpeechCandidate, ...]]:
    """Tạo câu dự phòng mặc định tuân thủ T03/T04 (`QualifierPreservationGuard`) cho chế độ E04.

    Chú ý: Chỉ dùng cho các chế độ E04 (`B1`, `C1`, `C2`, `C1_ablation`). Chế độ `B0` giữ nguyên
    `_build_default_fallbacks_by_sku()` để bảo toàn 100% tính tương thích lịch sử E01/CP13.
    """
    evidence_bridge = P05TrustedEvidenceBridge(evidence_adapter)
    qpg = QualifierPreservationGuard()
    fallback_service = FallbackRefreshService()
    effective_max_sec = min(float(max_chunk_duration_sec), DEFAULT_MAX_CHUNK_DURATION_SEC)
    max_words = max(8, int(effective_max_sec * DEFAULT_SPEECH_WORDS_PER_SEC))
    fallbacks_by_sku: dict[str, tuple[SpeechCandidate, ...]] = {}

    for sku_id in story_plan.pinned_sku_ids:
        try:
            snap = evidence_bridge.acquire_coherent_sku_snapshot(
                story_plan.tenant_id,
                sku_id,
                at_time=at_time,
                catalog_sku_ids=tuple(story_plan.pinned_sku_ids),
            )
            evidence = snap.view
        except (IncoherentEvidenceSnapshotError, KeyError, PermissionError, ValueError):
            fallbacks_by_sku[sku_id] = ()
            continue

        if not evidence.is_eligible or not evidence.approved_chunks:
            fallbacks_by_sku[sku_id] = ()
            continue

        shipping_chunk = next(
            (chunk for chunk in evidence.approved_chunks if "shipping" in chunk["evidence_id"]),
            evidence.approved_chunks[0],
        )
        price_display = f"{evidence.price_vnd:,}".replace(",", ".") + "đ"

        try:
            prep_req = qpg.prepare_requirements(
                story_plan=story_plan,
                sku_evidence_inputs=[snap.conflict_input],
                evaluation_time=at_time,
                catalog_entities=snap.catalog_entities,
                session_epoch=session_epoch,
            )
            cur_qpg_ctx = CurrentQualifierContext.from_sources(
                story_plan=story_plan,
                sku_evidence_inputs=[snap.conflict_input],
                evaluation_time=at_time,
                catalog_entities=snap.catalog_entities,
                session_epoch=session_epoch,
                topic_independent_turn_authorized=False,
            )
        except Exception:
            fallbacks_by_sku[sku_id] = ()
            continue

        all_sku_reqs = [
            req
            for sl in prep_req.sku_slices
            if sl.sku_id == sku_id
            for req in sl.requirements
        ]
        safety_reqs = [
            req for req in all_sku_reqs if req.category == QualifierCategory.CRITICAL_SAFETY
        ]

        # Kiểm thử một ứng viên cơ sở trước để phát hiện toàn bộ điều kiện T04 QPG bắt buộc.
        probe_base = f"{evidence.sku_name} hiện có giá niêm yết {price_display}."
        probe_cand = SpeechCandidate(
            candidate_id=f"fb-e04-probe-{sku_id.lower()}",
            tenant_id=story_plan.tenant_id,
            session_id=story_plan.session_id,
            session_epoch=session_epoch,
            origin=CandidateOrigin.PREAPPROVED_FALLBACK,
            scope_mode=TargetScopeMode.SINGLE_SKU,
            sku_refs=[sku_id],
            sku_bindings=[
                evidence.to_version_binding(
                    cited_evidence_ids=[shipping_chunk["evidence_id"]],
                    stated_price_vnd=evidence.price_vnd,
                    mentions_ocop=False,
                )
            ],
            session_rights_version=1,
            intent="FALLBACK_SAFE_INFO",
            text=probe_base,
            estimated_duration_sec=VirtualClock.estimate_raw_speech_duration_ms(probe_base)
            / _MS_PER_SECOND,
            proposed_coverage=ProposedResponseCoverage(
                covered_topic_ids=[],
                covered_intents=["Thông tin sản phẩm an toàn"],
                coverage_mode=CoverageMode.FULL,
                is_authoritative=False,
            ),
            verification_status=CandidateVerificationStatus.DRAFT,
        )
        probe_qpg = qpg.check_candidate_with_diagnostics(
            probe_cand,
            prepared=prep_req,
            current_context=cur_qpg_ctx,
            topic=None,
        )
        required_clauses: list[str] = []
        cited_eids: list[str] = [shipping_chunk["evidence_id"]]
        if (
            probe_qpg.result.status != QualifierCheckStatus.PASS
            or not probe_qpg.result.passed
        ):
            missing_text = " ".join(
                (*probe_qpg.result.missing_or_violated, *probe_qpg.result.uncertain_notes)
            ).upper()
            seen_kinds: set[QualifierRequirementKind] = set()
            # Ưu tiên mọi CRITICAL_SAFETY (nếu probe thiếu bất kỳ an toàn nào) + RETURN_POLICY_CONDITIONS nếu bị báo thiếu.
            candidate_reqs = list(safety_reqs)
            if "RETURN" in missing_text:
                candidate_reqs.extend(
                    r
                    for r in all_sku_reqs
                    if r.requirement_kind == QualifierRequirementKind.RETURN_POLICY_CONDITIONS
                )
            # Ưu tiên chunk bằng chứng cụ thể trước claim và đặt điều kiện đổi trả trước cảnh báo dị ứng/tuổi.
            candidate_reqs.sort(
                key=lambda r: (
                    0 if r.requirement_kind == QualifierRequirementKind.RETURN_POLICY_CONDITIONS else 1,
                    0 if r.source_id.startswith("chunk:") else 1,
                    -len(r.source_span),
                    r.requirement_kind.value,
                )
            )
            for req in candidate_reqs:
                if req.requirement_kind in seen_kinds:
                    continue
                kind_match = (
                    req.category == QualifierCategory.CRITICAL_SAFETY
                    or req.requirement_kind.value in missing_text
                    or any(tok in missing_text for tok in req.requirement_kind.value.split("_"))
                )
                if not kind_match:
                    continue
                seen_kinds.add(req.requirement_kind)
                clause, eid = _extract_safety_clause_and_chunk(
                    req.requirement_kind,
                    req.source_span,
                    req.source_id,
                    evidence.approved_chunks,
                    compact=True,
                )
                if clause and clause not in required_clauses:
                    required_clauses.append(clause)
                if eid and eid not in cited_eids:
                    cited_eids.append(eid)

        base_groups = _compact_sku_anchor_variants(evidence, price_display)

        verified_candidates: list[SpeechCandidate] = []
        seen_norm: set[str] = set()
        suffix_str = f", {', '.join(required_clauses)}" if required_clauses else ""

        for group in base_groups:
            if len(verified_candidates) >= 2:
                break
            for base_phrase in group:
                sentence = f"{base_phrase.strip(' .')}{suffix_str}."
                norm = normalize_fallback_text(sentence)
                if norm in seen_norm:
                    continue
                word_count = len(sentence.split())
                duration_sec = (
                    VirtualClock.estimate_raw_speech_duration_ms(sentence) / _MS_PER_SECOND
                )
                if (
                    word_count > max_words
                    or duration_sec > effective_max_sec
                    or not check_spoken_text_hygiene(sentence).passed
                ):
                    continue

                cand_idx = len(verified_candidates)
                idx_suffix = "" if cand_idx == 0 else f"-v{cand_idx + 1}"
                binding = evidence.to_version_binding(
                    cited_evidence_ids=list(cited_eids),
                    stated_price_vnd=evidence.price_vnd,
                    mentions_ocop=False,
                )
                cand = SpeechCandidate(
                    candidate_id=f"fb-e04-{sku_id.lower()}-e{session_epoch}{idx_suffix}",
                    tenant_id=story_plan.tenant_id,
                    session_id=story_plan.session_id,
                    session_epoch=session_epoch,
                    origin=CandidateOrigin.PREAPPROVED_FALLBACK,
                    scope_mode=TargetScopeMode.SINGLE_SKU,
                    sku_refs=[sku_id],
                    sku_bindings=[binding],
                    session_rights_version=1,
                    intent="FALLBACK_SAFE_INFO",
                    text=sentence,
                    estimated_duration_sec=duration_sec,
                    proposed_coverage=ProposedResponseCoverage(
                        covered_topic_ids=[],
                        covered_intents=["Thông tin sản phẩm an toàn"],
                        coverage_mode=CoverageMode.FULL,
                        is_authoritative=False,
                    ),
                    verification_status=CandidateVerificationStatus.DRAFT,
                )
                try:
                    bound = fallback_service.capture_baseline(
                        cand,
                        snapshot=snap,
                        story_plan=story_plan,
                        verifier=evidence_adapter,
                        evaluation_time=at_time,
                    )
                    outcome = fallback_service.select_or_refresh_fallback(
                        (bound,),
                        fresh_snapshot=snap,
                        story_plan=story_plan,
                        verifier=evidence_adapter,
                        evaluation_time=at_time,
                        evidence_bridge=evidence_bridge,
                        topic_independent_turn_authorized=False,
                        excluded_normalized_texts=tuple(seen_norm),
                    )
                except (ValueError, TypeError):
                    continue
                if outcome.status == "VERIFIED_DIRECT":
                    seen_norm.add(norm)
                    verified_candidates.append(cand)
                    break

        fallbacks_by_sku[sku_id] = tuple(verified_candidates)
    return fallbacks_by_sku


def _filter_fallbacks_for_sku(
    all_fallbacks: Sequence[SpeechCandidate],
    sku_id: str,
) -> tuple[SpeechCandidate, ...]:
    """Lọc danh sách fallback khớp đúng `sku_id` (hoặc giữ nguyên nếu không gắn SKU cụ thể)."""
    matched = tuple(cand for cand in all_fallbacks if sku_id in cand.sku_refs)
    return matched if matched else tuple(all_fallbacks)


def _resolve_default_evaluator() -> Optional[Callable[[RunEvidence], EvaluationReport]]:
    """Nạp lười `p06.evaluation.evaluator.evaluate_run` nếu gói đánh giá đã sẵn sàng."""
    try:
        from p06.evaluation.evaluator import evaluate_run  # type: ignore[import-not-found]

        return evaluate_run
    except ModuleNotFoundError:
        return None


def _budget_limit_reached(
    config: ExperimentRunConfig,
    collector: EvidenceCollector,
    model_yaml: Mapping[str, Any],
) -> bool:
    """Kiểm tra ngưỡng an toàn chi phí (`max_llm_calls`, `max_estimated_cost_usd`)."""
    if config.max_llm_calls is None and config.max_estimated_cost_usd is None:
        return False
    usage = collector.build_token_usage_summary()
    if config.max_llm_calls is not None and usage["total_model_calls"] >= config.max_llm_calls:
        return True
    if config.max_estimated_cost_usd is not None:
        pricing = model_yaml.get("pricing")
        in_tok = usage.get("input_tokens")
        out_tok = usage.get("output_tokens")
        think_tok = int(usage.get("thinking_tokens") or 0)
        if (
            isinstance(pricing, Mapping)
            and isinstance(in_tok, int)
            and isinstance(out_tok, int)
            and isinstance(pricing.get("input_per_1m_usd"), (int, float))
            and not isinstance(pricing.get("input_per_1m_usd"), bool)
            and isinstance(pricing.get("output_per_1m_usd"), (int, float))
            and not isinstance(pricing.get("output_per_1m_usd"), bool)
        ):
            est_cost = (in_tok / 1_000_000.0) * float(pricing["input_per_1m_usd"]) + (
                (out_tok + think_tok) / 1_000_000.0
            ) * float(pricing["output_per_1m_usd"])
            if est_cost >= config.max_estimated_cost_usd:
                return True
    return False


def _run_script_first_loop(
    *,
    config: ExperimentRunConfig,
    model_yaml: Mapping[str, Any],
    story_plan: StoryPlan,
    evidence_adapter: P05KnowledgeAdapter,
    playback_bus: MockPlaybackAckBus,
    harness: SimulatedPlaybackHarness,
    clock: VirtualClock,
    llm_provider: Optional[LLMProvider],
    fallbacks_by_sku: Mapping[str, Sequence[SpeechCandidate]],
    collector: EvidenceCollector,
    outcome_overrides: Optional[Mapping[int, PlaybackOutcomeStatus]],
) -> tuple[RunTerminationReason, Optional[str], Optional[str]]:
    """Điều phối chạy `ScriptFirstBaseline` qua toàn bộ `pinned_sku_ids` với các ngưỡng dừng."""
    script_source = (
        BaselineScriptSource.DETERMINISTIC_TALKING_POINTS
        if config.method == ExperimentMethod.SCRIPT_FIRST_DETERMINISTIC
        else BaselineScriptSource.UPFRONT_LLM
    )
    total_turns = 0
    consecutive_aborts = 0
    termination_reason: Optional[RunTerminationReason] = None
    extra_prompt_version: Optional[str] = None
    extra_prompt_sha256: Optional[str] = None

    for sku_idx, sku_id in enumerate(story_plan.pinned_sku_ids):
        if _budget_limit_reached(config, collector, model_yaml):
            termination_reason = RunTerminationReason.BUDGET_LIMIT_REACHED
            break
        if consecutive_aborts >= config.max_consecutive_aborts:
            termination_reason = RunTerminationReason.MAX_CONSECUTIVE_ABORTS
            break
        if total_turns >= config.max_turns:
            termination_reason = RunTerminationReason.MAX_TURNS_REACHED
            break
        if clock.elapsed_sec() >= config.target_duration_sec:
            termination_reason = RunTerminationReason.TIME_BUDGET_EXHAUSTED
            break

        if sku_idx > 0:
            harness.switch_active_sku(
                sku_id,
                story_plan=story_plan,
                updated_at=clock.now(),
            )

        baseline = ScriptFirstBaseline(
            knowledge_verifier=evidence_adapter,
            playback_bus=playback_bus,
            harness=harness,
            clock=clock,
            llm_provider=llm_provider,
            fallback_candidates=fallbacks_by_sku.get(sku_id, ()),
            script_source=script_source,
            seed=config.seed,
            max_chunk_duration_sec=config.max_chunk_duration_sec,
            min_chunks_per_topic=config.min_chunks_per_topic,
        )

        local_overrides: Optional[dict[int, PlaybackOutcomeStatus]] = None
        if outcome_overrides is not None:
            filtered = {
                idx - total_turns: status
                for idx, status in outcome_overrides.items()
                if idx >= total_turns
            }
            if filtered:
                local_overrides = filtered

        turn_t0 = time.perf_counter()
        session_res: BaselineSessionResult = baseline.run_session(
            story_plan,
            active_sku_id=sku_id,
            outcome_overrides_by_turn=local_overrides,
            max_turns=max(0, config.max_turns - total_turns),
            target_duration_sec=config.target_duration_sec,
            max_consecutive_aborts=config.max_consecutive_aborts,
            initial_consecutive_aborts=consecutive_aborts,
        )
        session_wall_ms = (time.perf_counter() - turn_t0) * _MS_PER_SECOND

        collector.planning_latency_ms += session_res.metrics.planning_latency_ms
        collector.upfront_script_generation_latency_ms += session_res.metrics.planning_latency_ms
        extra_prompt_version = session_res.prompt_version or extra_prompt_version
        extra_prompt_sha256 = session_res.prompt_sha256 or extra_prompt_sha256

        per_turn_wall_ms = (
            session_wall_ms / len(session_res.turns) if session_res.turns else 0.0
        )
        pb_idx = 0
        played_by_turn_id = {entry.turn_id: entry for entry in harness.played_history}

        for turn in session_res.turns:
            global_turn_index = total_turns
            scoped_chunk_id = turn.chunk_id
            collector.record_baseline_turn(
                turn_index=global_turn_index,
                method=config.method,
                active_sku_id=sku_id,
                turn=turn,
                invocation_latency_ms=per_turn_wall_ms,
                chunk_id_override=scoped_chunk_id,
            )

            if turn.outcome == AgentTurnOutcome.SAFE_ABORT_NO_CANDIDATE:
                consecutive_aborts += 1
            else:
                consecutive_aborts = 0
                if pb_idx < len(session_res.playback_events):
                    ack_result: PlaybackAckResult = session_res.playback_events[pb_idx]
                    pb_idx += 1
                    played_entry = played_by_turn_id.get(turn.turn_id)
                    synthetic_candidate = _reconstruct_candidate_stub_for_evidence(
                        story_plan=story_plan,
                        sku_id=sku_id,
                        turn=turn,
                        played_entry_text=played_entry.spoken_text if played_entry else turn.spoken_text,
                        chunk_id_override=scoped_chunk_id,
                    )
                    collector.record_playback_outcome(
                        turn_id=turn.turn_id,
                        sku_id=sku_id,
                        candidate=synthetic_candidate,
                        ack_result=ack_result,
                        applied=(turn.ack_status == AckApplyStatus.APPLIED),
                        apply_status=turn.ack_status or AckApplyStatus.IGNORED_NON_COMPLETED,
                        apply_reason=turn.failure_reason,
                        topic_id=turn.topic_id,
                        arc_id=turn.arc_id,
                        chunk_id=scoped_chunk_id,
                        covered_claim_ids=turn.covered_claim_ids,
                        proposed_topic_ids=(
                            (turn.topic_id,)
                            if turn.outcome == AgentTurnOutcome.VERIFIED_READY
                            else ()
                        ),
                        is_fallback=(turn.outcome == AgentTurnOutcome.FALLBACK_PREAPPROVED),
                        gate_decision_id=turn.p05_gate_decision_id,
                    )

            total_turns += 1
            if consecutive_aborts >= config.max_consecutive_aborts:
                termination_reason = RunTerminationReason.MAX_CONSECUTIVE_ABORTS
                break
            if total_turns >= config.max_turns:
                termination_reason = RunTerminationReason.MAX_TURNS_REACHED
                break
            if clock.elapsed_sec() >= config.target_duration_sec:
                termination_reason = RunTerminationReason.TIME_BUDGET_EXHAUSTED
                break

        collector.record_baseline_telemetry_and_errors(
            session_result=session_res,
            active_sku_id=sku_id,
        )
        rate_or_budget_hit = any(
            marker in msg
            for marker in ("ProviderRateLimitError", "GLOBAL_REQUEST_BUDGET_EXCEEDED")
            for msg in (
                *[str(err.get("message", "")) for err in session_res.errors],
                *[t.failure_reason or "" for t in session_res.turns],
            )
        )
        if rate_or_budget_hit:
            termination_reason = RunTerminationReason.BUDGET_LIMIT_REACHED
            break
        if termination_reason is not None:
            break

    if termination_reason is None:
        if clock.elapsed_sec() >= config.target_duration_sec:
            termination_reason = RunTerminationReason.TIME_BUDGET_EXHAUSTED
        elif _all_mandatory_topics_completed(story_plan, harness.completed_topic_ids):
            termination_reason = RunTerminationReason.EARLY_COMPLETION
        else:
            termination_reason = RunTerminationReason.CONTENT_EXHAUSTED

    return termination_reason, extra_prompt_version, extra_prompt_sha256


def _reconstruct_candidate_stub_for_evidence(
    *,
    story_plan: StoryPlan,
    sku_id: str,
    turn: Any,
    played_entry_text: Optional[str],
    chunk_id_override: Optional[str] = None,
) -> SpeechCandidate:
    """Dựng bản sao `SpeechCandidate(VERIFIED)` rút gọn để `EvidenceCollector` ghi transcript chuẩn."""
    from p06.schemas.candidate import SkuVersionBinding

    origin = (
        CandidateOrigin.PREAPPROVED_FALLBACK
        if turn.outcome == AgentTurnOutcome.FALLBACK_PREAPPROVED
        else CandidateOrigin.PROACTIVE_STORY
    )
    text = played_entry_text or turn.spoken_text or "(empty)"
    duration_sec = (
        (turn.actual_duration_ms / _MS_PER_SECOND)
        if turn.actual_duration_ms is not None
        else (VirtualClock.estimate_raw_speech_duration_ms(text) / _MS_PER_SECOND)
    )
    return SpeechCandidate(
        candidate_id=turn.verified_candidate_id,
        turn_id=turn.turn_id,
        tenant_id=story_plan.tenant_id,
        session_id=story_plan.session_id,
        session_epoch=1,
        origin=origin,
        source_chunk_id=chunk_id_override or turn.chunk_id,
        scope_mode=TargetScopeMode.SINGLE_SKU,
        sku_refs=[sku_id],
        sku_bindings=[
            SkuVersionBinding(
                sku_id=sku_id,
                knowledge_version=1,
                ocop_version=1,
                rights_version=1,
                cited_evidence_ids=list(turn.cited_evidence_ids),
            )
        ],
        session_rights_version=1,
        intent=f"story_topic:{turn.topic_id}",
        text=text,
        estimated_duration_sec=min(30.0, max(0.5, duration_sec)),
        proposed_coverage=ProposedResponseCoverage(
            covered_topic_ids=(
                [turn.topic_id] if origin == CandidateOrigin.PROACTIVE_STORY else []
            ),
            covered_intents=[f"story_topic:{turn.topic_id}"],
            coverage_mode=CoverageMode.FULL,
            is_authoritative=False,
        ),
        verification_status=CandidateVerificationStatus.VERIFIED,
        verified_by_gate_decision_id=turn.p05_gate_decision_id or f"p05-allow-{turn.verified_candidate_id}",
        verified_at=datetime.now(timezone.utc),
    )


def _run_langgraph_loop(
    *,
    config: ExperimentRunConfig,
    model_yaml: Mapping[str, Any],
    story_plan: StoryPlan,
    evidence_adapter: P05KnowledgeAdapter,
    playback_bus: MockPlaybackAckBus,
    harness: SimulatedPlaybackHarness,
    clock: VirtualClock,
    llm_provider: LLMProvider,
    fallbacks_by_sku: Mapping[str, Sequence[SpeechCandidate]],
    collector: EvidenceCollector,
    outcome_overrides: Optional[Mapping[int, PlaybackOutcomeStatus]],
    prompts_dir: Optional[Path],
) -> RunTerminationReason:
    """Điều phối vòng lặp từng lượt LangGraph qua toàn bộ `pinned_sku_ids`."""
    repetition_detector = RepetitionDetector(config.repetition_config)
    deps_by_sku: dict[str, GraphRuntimeDeps] = {
        sku_id: GraphRuntimeDeps(
            llm_provider=llm_provider,
            knowledge_verifier=evidence_adapter,
            repetition_detector=repetition_detector,
            fallback_candidates=fallbacks_by_sku.get(sku_id, ()),
            clock=clock,
            prompts_dir=prompts_dir or DEFAULT_PROMPTS_DIR,
            max_chunk_duration_sec=config.max_chunk_duration_sec,
            seed=config.seed,
        )
        for sku_id in story_plan.pinned_sku_ids
    }

    sku_index = 0
    turn_index = 0
    consecutive_aborts = 0

    while True:
        if _budget_limit_reached(config, collector, model_yaml):
            return RunTerminationReason.BUDGET_LIMIT_REACHED
        if clock.elapsed_sec() >= config.target_duration_sec:
            return RunTerminationReason.TIME_BUDGET_EXHAUSTED
        if turn_index >= config.max_turns:
            return RunTerminationReason.MAX_TURNS_REACHED
        if consecutive_aborts >= config.max_consecutive_aborts:
            return RunTerminationReason.MAX_CONSECUTIVE_ABORTS

        active_sku_id = harness.checkpoint.active_sku_id
        state = harness.build_agent_state(
            story_plan,
            max_rewrite_retries=config.max_rewrite_retries,
        )
        turn_id = (
            f"turn-{story_plan.plan_id}-e{harness.checkpoint.session_epoch}-{turn_index:04d}"
        )

        turn_t0 = time.perf_counter()
        turn_res = run_storytelling_turn(
            state,
            deps_by_sku[active_sku_id],
            turn_id=turn_id,
            sequence_index=turn_index,
        )
        invocation_latency_ms = (time.perf_counter() - turn_t0) * _MS_PER_SECOND

        collector.record_langgraph_turn(
            turn_index=turn_index,
            turn_id=turn_id,
            active_sku_id=active_sku_id,
            turn_result=turn_res,
            invocation_latency_ms=invocation_latency_ms,
        )

        if turn_res.non_retryable_failure is not None:
            collector.record_error(
                turn_id=turn_id,
                stage="langgraph_turn",
                error_type="NON_RETRYABLE_FAILURE",
                message=turn_res.non_retryable_failure,
                is_retryable=False,
                sku_id=active_sku_id,
                topic_id=turn_res.final_state.selected_topic_id,
            )
            if (
                "ProviderRateLimitError" in turn_res.non_retryable_failure
                or "GLOBAL_REQUEST_BUDGET_EXCEEDED" in turn_res.non_retryable_failure
            ):
                return RunTerminationReason.BUDGET_LIMIT_REACHED

        if turn_res.should_terminate:
            sku_index += 1
            if sku_index < len(story_plan.pinned_sku_ids):
                next_sku = story_plan.pinned_sku_ids[sku_index]
                harness.switch_active_sku(
                    next_sku,
                    story_plan=story_plan,
                    updated_at=clock.now(),
                )
                turn_index += 1
                continue
            if clock.elapsed_sec() >= config.target_duration_sec:
                return RunTerminationReason.TIME_BUDGET_EXHAUSTED
            if _all_mandatory_topics_completed(story_plan, harness.completed_topic_ids):
                return RunTerminationReason.EARLY_COMPLETION
            return RunTerminationReason.CONTENT_EXHAUSTED

        outcome = turn_res.final_state.turn_outcome
        if outcome in {
            AgentTurnOutcome.VERIFIED_READY,
            AgentTurnOutcome.FALLBACK_PREAPPROVED,
        }:
            consecutive_aborts = 0
            candidate = turn_res.final_state.verified_candidate
            assert candidate is not None

            if outcome == AgentTurnOutcome.VERIFIED_READY:
                harness.register_pending_turn(
                    turn_id=turn_id,
                    candidate=candidate,
                    plan_revision=story_plan.plan_revision,
                    chunk_id=candidate.source_chunk_id,
                    next_topic_id=turn_res.next_topic_id_hint,
                    current_arc_id=turn_res.next_arc_id_hint,
                    covered_claim_ids=turn_res.covered_claim_ids,
                )
            else:
                # Không truyền next_topic_id_hint khi phát fallback để không nhảy cóc chủ đề dở dang.
                harness.register_pending_turn(
                    turn_id=turn_id,
                    candidate=candidate,
                    plan_revision=story_plan.plan_revision,
                    chunk_id=candidate.source_chunk_id,
                    covered_claim_ids=(),
                )

            override_status = (
                outcome_overrides.get(turn_index) if outcome_overrides is not None else None
            )
            ack_result = playback_bus.dispatch_turn(
                candidate=candidate,
                turn_id=turn_id,
                plan_revision=story_plan.plan_revision,
                outcome_override=override_status,
            )
            apply_result = harness.apply_ack(ack_result)
            gate_id = (
                turn_res.p05_decisions[-1].gate_decision_id
                if turn_res.p05_decisions
                else candidate.verified_by_gate_decision_id
            )
            collector.record_playback_outcome(
                turn_id=turn_id,
                sku_id=active_sku_id,
                candidate=candidate,
                ack_result=ack_result,
                applied=apply_result.applied,
                apply_status=apply_result.status,
                apply_reason=apply_result.reason,
                apply_result=apply_result,
                topic_id=turn_res.final_state.selected_topic_id,
                arc_id=turn_res.final_state.selected_arc_id,
                chunk_id=candidate.source_chunk_id,
                covered_claim_ids=turn_res.covered_claim_ids,
                proposed_topic_ids=candidate.proposed_coverage.covered_topic_ids,
                is_fallback=(outcome == AgentTurnOutcome.FALLBACK_PREAPPROVED),
                gate_decision_id=gate_id,
            )
            if not apply_result.applied:
                collector.record_error(
                    turn_id=turn_id,
                    stage="playback_ack",
                    error_type=f"PLAYBACK_{apply_result.status.value}",
                    message=apply_result.reason or ack_result.failure_reason or "Playback ACK rejected",
                    sku_id=active_sku_id,
                    topic_id=turn_res.final_state.selected_topic_id,
                )
        else:
            consecutive_aborts += 1
            collector.record_error(
                turn_id=turn_id,
                stage="safe_fallback",
                error_type="SAFE_ABORT_NO_CANDIDATE",
                message=turn_res.non_retryable_failure
                or "Không có ứng viên hoặc câu dự phòng hợp lệ.",
                is_retryable=False,
                sku_id=active_sku_id,
                topic_id=turn_res.final_state.selected_topic_id,
            )

        turn_index += 1


_INFRA_FAILURE_MARKERS: Final[tuple[str, ...]] = (
    "TIMEOUT",
    "TRANSIENT",
    "DEADLINE",
    "WORKER_POOL",
    "RATE_LIMIT",
    "BUDGET",
    "HTTP",
    "INCOHERENT",
    "FENCED",
    "PROVIDER",
    "BACKOFF",
)


def _find_topic_in_plan(story_plan: StoryPlan, topic_id: Optional[str]) -> Optional[StoryTopic]:
    """Tìm `StoryTopic` tương ứng với `topic_id` trong `StoryPlan` (nếu có)."""
    if not topic_id:
        return None
    for arc in story_plan.arcs:
        for topic in arc.topics:
            if topic.topic_id == topic_id:
                return topic
    return None


def _is_infra_failure_reason(
    reason: Optional[str],
    *,
    degradation_signals: Sequence[DegradationSignal] = (),
) -> bool:
    """Phân biệt abort do hạ tầng/timeout/provider/snapshot với abort logic/nội dung."""
    for sig in degradation_signals:
        if sig.degradation_type == DegradationType.INFRA_SAFE_ABORT:
            return True
    if not reason:
        return False
    upper = reason.upper()
    return any(marker in upper for marker in _INFRA_FAILURE_MARKERS)


def _is_clean_e04_sku_exhaustion(turn_res: AgentTurnResult) -> bool:
    """Chỉ coi là cạn SKU sạch (`CLEAN_SKU_EXHAUSTED`) khi 0 lỗi non-retryable, 0 đề xuất L2 và khớp lý do sạch."""
    if not turn_res.should_terminate:
        return False
    if turn_res.non_retryable_failure is not None:
        return False
    if turn_res.advisory_proposals:
        return False
    non_clean_signals = {
        DegradationType.REPLAN_L2_ESCALATED,
        DegradationType.INFRA_SAFE_ABORT,
        DegradationType.LOGIC_SAFE_ABORT,
    }
    if any(sig.degradation_type in non_clean_signals for sig in turn_res.degradation_signals):
        return False
    reason = (turn_res.termination_reason or "").strip()
    if not reason:
        return False
    sku_id = turn_res.final_state.active_sku_id
    return (
        "CLEAN_SKU_EXHAUSTED" in reason
        or reason == f"Toàn bộ chủ đề của SKU '{sku_id}' đã hoàn tất sạch với 0 chủ đề bị chặn."
        or "đã hoàn tất sạch với 0 chủ đề bị chặn" in reason
    )


def _select_post_play_degradation_type(
    turn_res: AgentTurnResult,
    *,
    played_fallback: bool,
) -> DegradationType:
    """Suy diễn `DegradationType` trung thực CHỈ sau khi đã nhận Playback ACK hợp lệ."""
    if played_fallback:
        return DegradationType.FALLBACK_USED
    for sig in turn_res.degradation_signals:
        if sig.degradation_type == DegradationType.REPLAN_L1_APPLIED:
            return DegradationType.REPLAN_L1_APPLIED
    budget_state = turn_res.final_state.turn_budget
    if (
        any(sig.degradation_type == DegradationType.TRANSIENT_RECOVERED for sig in turn_res.degradation_signals)
        or (budget_state is not None and budget_state.transient_retries_used > 0)
        or NODE_TRANSIENT_RETRY in turn_res.final_state.node_trace
    ):
        return DegradationType.TRANSIENT_RECOVERED
    return DegradationType.NONE


def _bind_post_ack_provenance(
    base_provenance: Optional[VerificationProvenanceRecord],
    *,
    dispatch_event_id: str,
    playback_ack_event_id: str,
) -> Optional[VerificationProvenanceRecord]:
    """Gắn mắt xích `dispatch_event_id` và `playback_ack_event_id` sau khi có ACK thực."""
    if base_provenance is None:
        return None
    payload = base_provenance.model_dump()
    payload["dispatch_event_id"] = dispatch_event_id
    payload["playback_ack_event_id"] = playback_ack_event_id
    return VerificationProvenanceRecord.model_validate(payload)


def _capture_initial_bound_fallbacks(
    *,
    story_plan: StoryPlan,
    evidence_adapter: P05KnowledgeAdapter,
    evidence_bridge: P05TrustedEvidenceBridge,
    fallback_service: FallbackRefreshService,
    fallbacks_by_sku: Mapping[str, Sequence[SpeechCandidate]],
    evaluation_time: datetime,
    collector: Optional[EvidenceCollector] = None,
) -> dict[str, tuple[BoundFallbackCandidate, ...]]:
    """Khóa baseline `BoundFallbackCandidate` ban đầu cho từng SKU trước khi vòng lặp phiên chạy."""
    bound_by_sku: dict[str, tuple[BoundFallbackCandidate, ...]] = {}
    for sku_id in story_plan.pinned_sku_ids:
        raw_cands = tuple(fallbacks_by_sku.get(sku_id, ()))
        if not raw_cands:
            bound_by_sku[sku_id] = ()
            continue
        try:
            snap = evidence_bridge.acquire_coherent_sku_snapshot(
                story_plan.tenant_id,
                sku_id,
                at_time=evaluation_time,
                catalog_sku_ids=story_plan.pinned_sku_ids,
            )
        except (IncoherentEvidenceSnapshotError, PermissionError, KeyError, ValueError) as exc:
            if collector is not None:
                collector.record_error(
                    turn_id=f"init-fallback-{sku_id}",
                    stage="fallback_baseline_capture",
                    error_type=type(exc).__name__,
                    message=str(exc),
                    is_retryable=False,
                    sku_id=sku_id,
                )
            bound_by_sku[sku_id] = ()
            continue
        captured: list[BoundFallbackCandidate] = []
        for cand in raw_cands:
            try:
                captured.append(
                    fallback_service.capture_baseline(
                        cand,
                        snapshot=snap,
                        story_plan=story_plan,
                        verifier=evidence_adapter,
                        evaluation_time=evaluation_time,
                    )
                )
            except (ValueError, TypeError) as exc:
                if collector is not None:
                    collector.record_error(
                        turn_id=f"init-fallback-{sku_id}-{cand.candidate_id}",
                        stage="fallback_baseline_capture",
                        error_type=type(exc).__name__,
                        message=str(exc),
                        is_retryable=False,
                        sku_id=sku_id,
                    )
                continue
        bound_by_sku[sku_id] = tuple(captured)
    return bound_by_sku


def _run_e04_langgraph_loop(
    *,
    config: ExperimentRunConfig,
    model_yaml: Mapping[str, Any],
    story_plan: StoryPlan,
    evidence_adapter: P05KnowledgeAdapter,
    playback_bus: MockPlaybackAckBus,
    harness: SimulatedPlaybackHarness,
    clock: VirtualClock,
    llm_provider: LLMProvider,
    fallbacks_by_sku: Mapping[str, Sequence[SpeechCandidate]],
    collector: EvidenceCollector,
    outcome_overrides: Optional[Mapping[int, PlaybackOutcomeStatus]],
    prompts_dir: Optional[Path],
    pre_dispatch_hook: Optional[
        Callable[[int, str, SpeechCandidate, P05KnowledgeAdapter], None]
    ] = None,
) -> tuple[RunTerminationReason, dict[str, Any]]:
    """Điều phối vòng lặp `P06-E04` 12-node với Checkpoint 3, recovery state và ngưỡng `3/3/6`."""
    turn_budget_cfg = config.turn_budget_config or resolve_default_turn_budget_config(
        config.execution_mode
    )
    assert turn_budget_cfg is not None
    abort_thresholds = resolve_session_abort_thresholds(config)
    approved_plan_sha256 = compute_full_e04_story_plan_sha256(story_plan)

    session_coordinator = SessionBudgetCoordinator(
        SessionBudgetConfig(
            max_logical_calls=config.max_llm_calls,
            max_actual_http_requests=config.session_max_http_requests,
            stop_on_rate_limit=True,
            tenant_id=story_plan.tenant_id,
            session_id=story_plan.session_id,
            session_epoch=harness.checkpoint.session_epoch,
        )
    )
    provider_executor = E04ProviderCallExecutor(
        session_coordinator=session_coordinator,
        allow_unobservable_http_providers=False,
    )
    evidence_bridge = P05TrustedEvidenceBridge(evidence_adapter)
    fallback_service = FallbackRefreshService()
    verification_pipeline = E04VerificationPipeline()
    repetition_detector = RepetitionDetector(config.repetition_config)
    recovery_manager = E04RecoveryStateManager.initialize(
        story_plan,
        session_epoch=harness.checkpoint.session_epoch,
        active_sku_id=harness.checkpoint.active_sku_id,
        window_size=harness.played_history_window_size,
    )

    bound_fallbacks_by_sku = _capture_initial_bound_fallbacks(
        story_plan=story_plan,
        evidence_adapter=evidence_adapter,
        evidence_bridge=evidence_bridge,
        fallback_service=fallback_service,
        fallbacks_by_sku=fallbacks_by_sku,
        evaluation_time=clock.now(),
        collector=collector,
    )

    deps_by_sku: dict[str, E04GraphRuntimeDeps] = {
        sku_id: E04GraphRuntimeDeps(
            llm_provider=llm_provider,
            knowledge_verifier=evidence_adapter,
            evidence_bridge=evidence_bridge,
            repetition_detector=repetition_detector,
            fallback_service=fallback_service,
            bound_fallback_candidates=bound_fallbacks_by_sku.get(sku_id, ()),
            clock=clock,
            turn_budget_config=turn_budget_cfg,
            session_coordinator=session_coordinator,
            provider_executor=provider_executor,
            recovery_manager=recovery_manager,
            prompts_dir=prompts_dir or DEFAULT_PROMPTS_DIR,
            max_chunk_duration_sec=config.max_chunk_duration_sec,
            session_rights_version=1,
            seed=config.seed,
            min_chunks_per_topic=config.min_chunks_per_topic,
            catalog_sku_ids=tuple(story_plan.pinned_sku_ids),
        )
        for sku_id in story_plan.pinned_sku_ids
    }

    sku_index = 0
    turn_index = 0
    consecutive_logic_aborts = 0
    consecutive_infra_aborts = 0
    total_aborts = 0
    clean_exhausted_skus = 0
    pre_dispatch_rejections = 0
    playback_ack_failures = 0
    fallback_played_count = 0
    cumulative_overhead_ms = 0.0
    session_t0 = time.perf_counter()

    def _session_budget_exhausted() -> bool:
        snap = session_coordinator.snapshot()
        if snap.rate_limited_429:
            return True
        if (
            snap.max_logical_calls is not None
            and (snap.logical_calls_committed + snap.logical_reservations_pending)
            >= snap.max_logical_calls
        ):
            return True
        if (
            snap.max_actual_http_requests is not None
            and (
                snap.actual_http_confirmed
                + snap.http_reservations_pending
                + snap.http_unreconciled_unknown
            )
            >= snap.max_actual_http_requests
        ):
            return True
        return _budget_limit_reached(config, collector, model_yaml)

    def _account_abort(*, is_infra: bool) -> Optional[RunTerminationReason]:
        nonlocal consecutive_logic_aborts, consecutive_infra_aborts, total_aborts
        total_aborts += 1
        if is_infra:
            consecutive_infra_aborts += 1
            consecutive_logic_aborts = 0
        else:
            consecutive_logic_aborts += 1
            consecutive_infra_aborts = 0
        if consecutive_infra_aborts >= abort_thresholds.max_consecutive_infra_aborts:
            return RunTerminationReason.MAX_CONSECUTIVE_INFRA_ABORTS
        if consecutive_logic_aborts >= abort_thresholds.max_consecutive_logic_aborts:
            return RunTerminationReason.MAX_CONSECUTIVE_ABORTS
        if total_aborts >= abort_thresholds.max_total_session_aborts:
            return RunTerminationReason.MAX_TOTAL_ABORTS
        return None

    def _advance_sku_or_finish() -> Optional[RunTerminationReason]:
        nonlocal sku_index
        sku_index += 1
        if sku_index < len(story_plan.pinned_sku_ids):
            next_sku = story_plan.pinned_sku_ids[sku_index]
            harness.switch_active_sku(
                next_sku,
                story_plan=story_plan,
                updated_at=clock.now(),
            )
            recovery_manager.switch_active_sku(next_sku)
            return None
        if clock.elapsed_sec() >= config.target_duration_sec:
            return RunTerminationReason.TIME_BUDGET_EXHAUSTED
        if clean_exhausted_skus == len(story_plan.pinned_sku_ids) and _all_mandatory_topics_completed(
            story_plan, harness.completed_topic_ids
        ):
            return RunTerminationReason.EARLY_COMPLETION
        return RunTerminationReason.CONTENT_EXHAUSTED

    def _summary() -> dict[str, Any]:
        return {
            "consecutive_logic_aborts": consecutive_logic_aborts,
            "consecutive_aborts": consecutive_logic_aborts,
            "consecutive_infra_aborts": consecutive_infra_aborts,
            "total_aborts": total_aborts,
            "clean_exhausted_skus": clean_exhausted_skus,
            "pre_dispatch_rejections": pre_dispatch_rejections,
            "playback_ack_failures": playback_ack_failures,
            "fallback_played_count": fallback_played_count,
            "session_budget": session_coordinator.snapshot().model_dump(mode="json"),
        }

    try:
        while True:
            if _session_budget_exhausted():
                return RunTerminationReason.BUDGET_LIMIT_REACHED, _summary()
            if clock.elapsed_sec() >= config.target_duration_sec:
                return RunTerminationReason.TIME_BUDGET_EXHAUSTED, _summary()
            if turn_index >= config.max_turns:
                return RunTerminationReason.MAX_TURNS_REACHED, _summary()
            if consecutive_infra_aborts >= abort_thresholds.max_consecutive_infra_aborts:
                return RunTerminationReason.MAX_CONSECUTIVE_INFRA_ABORTS, _summary()
            if consecutive_logic_aborts >= abort_thresholds.max_consecutive_logic_aborts:
                return RunTerminationReason.MAX_CONSECUTIVE_ABORTS, _summary()
            if total_aborts >= abort_thresholds.max_total_session_aborts:
                return RunTerminationReason.MAX_TOTAL_ABORTS, _summary()

            active_sku_id = harness.checkpoint.active_sku_id
            base_state = harness.build_agent_state(
                story_plan,
                max_rewrite_retries=turn_budget_cfg.max_rewrite_retries,
            )
            state = base_state.validated_update(
                blocked_topics_snapshot=recovery_manager.canonical_blocked_projection(),
            )
            turn_id = (
                f"turn-{story_plan.plan_id}-e{harness.checkpoint.session_epoch}-{turn_index:04d}"
            )

            turn_t0 = time.perf_counter()
            # SessionRunner thực thi hard-stop tại ranh giới phiên trước khi mở lượt mới khi chạm ngưỡng infra.
            turn_res = run_e04_storytelling_turn(
                state,
                deps_by_sku[active_sku_id],
                turn_id=turn_id,
                sequence_index=turn_index,
                approved_plan_sha256=approved_plan_sha256,
                topic_coverage_snapshot=harness.topic_coverage.snapshot(),
                infra_abort_threshold_reached=False,
            )
            invocation_latency_ms = (time.perf_counter() - turn_t0) * _MS_PER_SECOND
            if turn_res.retry_rewrite_replan_overhead_ms is not None:
                cumulative_overhead_ms += float(turn_res.retry_rewrite_replan_overhead_ms)

            budget_state = turn_res.final_state.turn_budget
            transient_used = (
                budget_state.transient_retries_used if budget_state is not None else None
            )
            replans_used = budget_state.replans_used if budget_state is not None else None
            logical_used = budget_state.logical_calls_used if budget_state is not None else None

            if turn_res.non_retryable_failure is not None:
                collector.record_error(
                    turn_id=turn_id,
                    stage="e04_langgraph_turn",
                    error_type="NON_RETRYABLE_FAILURE",
                    message=turn_res.non_retryable_failure,
                    is_retryable=False,
                    sku_id=active_sku_id,
                    topic_id=turn_res.final_state.selected_topic_id,
                )

            candidate = turn_res.final_state.verified_candidate
            if turn_res.should_terminate and candidate is None:
                clean_exhausted = _is_clean_e04_sku_exhaustion(turn_res)
                if clean_exhausted:
                    clean_exhausted_skus += 1
                    collector.record_langgraph_turn(
                        turn_index=turn_index,
                        turn_id=turn_id,
                        active_sku_id=active_sku_id,
                        turn_result=turn_res,
                        invocation_latency_ms=invocation_latency_ms,
                        degradation_type=DegradationType.NONE,
                        verification_provenance=None,
                        transient_retries_used=transient_used,
                        replans_used=replans_used,
                        logical_calls_used=logical_used,
                    )
                else:
                    term_reason_str = turn_res.non_retryable_failure or turn_res.termination_reason
                    is_infra_term = _is_infra_failure_reason(
                        term_reason_str,
                        degradation_signals=turn_res.degradation_signals,
                    )
                    if any(
                        s.degradation_type == DegradationType.INFRA_SAFE_ABORT
                        for s in turn_res.degradation_signals
                    ):
                        term_deg = DegradationType.INFRA_SAFE_ABORT
                    elif (
                        not turn_res.draft_attempts
                        and any(
                            s.degradation_type == DegradationType.REPLAN_L2_ESCALATED
                            for s in turn_res.degradation_signals
                        )
                    ):
                        term_deg = DegradationType.REPLAN_L2_ESCALATED
                    elif any(
                        s.degradation_type == DegradationType.LOGIC_SAFE_ABORT
                        for s in turn_res.degradation_signals
                    ):
                        term_deg = DegradationType.LOGIC_SAFE_ABORT
                    else:
                        term_deg = (
                            DegradationType.INFRA_SAFE_ABORT
                            if is_infra_term
                            else DegradationType.LOGIC_SAFE_ABORT
                        )
                    if turn_res.non_retryable_failure is None:
                        collector.record_error(
                            turn_id=turn_id,
                            stage="e04_langgraph_turn",
                            error_type="NON_CLEAN_TERMINATION",
                            message=turn_res.termination_reason or "Lượt kết thúc non-clean.",
                            is_retryable=False,
                            sku_id=active_sku_id,
                            topic_id=turn_res.final_state.selected_topic_id,
                        )
                    abort_cap_hit = _account_abort(is_infra=is_infra_term)
                    collector.record_langgraph_turn(
                        turn_index=turn_index,
                        turn_id=turn_id,
                        active_sku_id=active_sku_id,
                        turn_result=turn_res,
                        invocation_latency_ms=invocation_latency_ms,
                        degradation_type=term_deg,
                        verification_provenance=None,
                        transient_retries_used=transient_used,
                        replans_used=replans_used,
                        logical_calls_used=logical_used,
                        used_fallback_override=False,
                    )
                    if abort_cap_hit is not None:
                        return abort_cap_hit, _summary()

                next_reason = _advance_sku_or_finish()
                if next_reason is not None:
                    return next_reason, _summary()
                turn_index += 1
                continue

            if candidate is not None and turn_res.final_state.turn_outcome in {
                AgentTurnOutcome.VERIFIED_READY,
                AgentTurnOutcome.FALLBACK_PREAPPROVED,
            }:
                if pre_dispatch_hook is not None:
                    pre_dispatch_hook(turn_index, turn_id, candidate, evidence_adapter)

                selected_topic = _find_topic_in_plan(
                    story_plan, turn_res.final_state.selected_topic_id
                )
                excluded_texts = frozenset(
                    normalize_fallback_text(entry.spoken_text)
                    for entry in harness.played_history
                    if getattr(entry, "spoken_text", None)
                )
                is_fb = candidate.origin == CandidateOrigin.PREAPPROVED_FALLBACK
                pre_dispatch = verification_pipeline.run_checkpoint3_pre_dispatch(
                    candidate=candidate,
                    story_plan=story_plan,
                    active_sku_id=active_sku_id,
                    deps=deps_by_sku[active_sku_id],
                    previous_provenance=turn_res.verification_provenance,
                    session_epoch=harness.checkpoint.session_epoch,
                    topic=selected_topic,
                    draft_role=(
                        turn_res.final_state.draft_chunk.role
                        if (not is_fb and turn_res.final_state.draft_chunk is not None)
                        else None
                    ),
                    covered_claim_ids=turn_res.covered_claim_ids,
                    evaluation_time=clock.now(),
                    is_fallback_candidate=is_fb,
                    topic_independent_turn_authorized=deps_by_sku[
                        active_sku_id
                    ].topic_independent_fallback_authorized,
                    excluded_normalized_texts=excluded_texts,
                )

                if not pre_dispatch.admitted or pre_dispatch.candidate is None:
                    pre_dispatch_rejections += 1
                    reason_text = (
                        pre_dispatch.failure.code
                        if pre_dispatch.failure is not None
                        else ",".join(pre_dispatch.reason_codes) or "PRE_DISPATCH_REJECTED"
                    )
                    is_infra = (
                        pre_dispatch.failure is not None
                        and pre_dispatch.failure.is_infra_fault
                    ) or _is_infra_failure_reason(reason_text)
                    abort_cap_hit = _account_abort(is_infra=is_infra)
                    collector.record_error(
                        turn_id=turn_id,
                        stage="pre_dispatch",
                        error_type=reason_text,
                        message=(
                            pre_dispatch.failure.details
                            if pre_dispatch.failure is not None
                            else "Checkpoint 3 từ chối ứng viên trước khi phát."
                        ),
                        is_retryable=False,
                        sku_id=active_sku_id,
                        topic_id=turn_res.final_state.selected_topic_id,
                    )
                    collector.record_langgraph_turn(
                        turn_index=turn_index,
                        turn_id=turn_id,
                        active_sku_id=active_sku_id,
                        turn_result=turn_res,
                        invocation_latency_ms=invocation_latency_ms,
                        degradation_type=(
                            DegradationType.INFRA_SAFE_ABORT
                            if is_infra
                            else DegradationType.LOGIC_SAFE_ABORT
                        ),
                        verification_provenance=None,
                        transient_retries_used=transient_used,
                        replans_used=replans_used,
                        logical_calls_used=logical_used,
                        turn_outcome_override=AgentTurnOutcome.SAFE_ABORT_NO_CANDIDATE,
                        used_fallback_override=False,
                        verified_topic_ids_override=(),
                    )
                    if abort_cap_hit is not None:
                        return abort_cap_hit, _summary()
                else:
                    admitted_cand = pre_dispatch.candidate
                    admitted_is_fb = admitted_cand.origin == CandidateOrigin.PREAPPROVED_FALLBACK
                    if not admitted_is_fb:
                        harness.register_pending_turn(
                            turn_id=turn_id,
                            candidate=admitted_cand,
                            plan_revision=story_plan.plan_revision,
                            chunk_id=admitted_cand.source_chunk_id,
                            next_topic_id=turn_res.next_topic_id_hint,
                            current_arc_id=turn_res.next_arc_id_hint,
                            covered_claim_ids=turn_res.covered_claim_ids,
                        )
                    else:
                        harness.register_pending_turn(
                            turn_id=turn_id,
                            candidate=admitted_cand,
                            plan_revision=story_plan.plan_revision,
                            chunk_id=admitted_cand.source_chunk_id,
                            covered_claim_ids=(),
                        )

                    override_status = (
                        outcome_overrides.get(turn_index)
                        if outcome_overrides is not None
                        else None
                    )
                    dispatch_event_id = f"disp-{turn_id}-{admitted_cand.candidate_id}"
                    ack_result = playback_bus.dispatch_turn(
                        candidate=admitted_cand,
                        turn_id=turn_id,
                        plan_revision=story_plan.plan_revision,
                        outcome_override=override_status,
                    )
                    apply_result = harness.apply_ack(ack_result)
                    gate_id = (
                        pre_dispatch.p05_gate_decision_id
                        or admitted_cand.verified_by_gate_decision_id
                    )
                    collector.record_playback_outcome(
                        turn_id=turn_id,
                        sku_id=active_sku_id,
                        candidate=admitted_cand,
                        ack_result=ack_result,
                        applied=apply_result.applied,
                        apply_status=apply_result.status,
                        apply_reason=apply_result.reason,
                        apply_result=apply_result,
                        topic_id=turn_res.final_state.selected_topic_id,
                        arc_id=turn_res.final_state.selected_arc_id,
                        chunk_id=admitted_cand.source_chunk_id,
                        covered_claim_ids=(() if admitted_is_fb else turn_res.covered_claim_ids),
                        proposed_topic_ids=admitted_cand.proposed_coverage.covered_topic_ids,
                        is_fallback=admitted_is_fb,
                        gate_decision_id=gate_id,
                    )
                    if (
                        apply_result.applied
                        and ack_result.outcome == PlaybackOutcomeStatus.COMPLETED
                        and ack_result.event is not None
                    ):
                        recovery_manager.apply_authoritative_playback_ack(
                            ack_result,
                            apply_result,
                            attempted_turn_index=turn_index,
                            is_fallback_or_bridge=admitted_is_fb,
                        )
                        final_prov = _bind_post_ack_provenance(
                            pre_dispatch.provenance,
                            dispatch_event_id=dispatch_event_id,
                            playback_ack_event_id=ack_result.event.playback_event_id,
                        )
                        post_deg = _select_post_play_degradation_type(
                            turn_res,
                            played_fallback=admitted_is_fb,
                        )
                        if admitted_is_fb:
                            fallback_played_count += 1
                        consecutive_logic_aborts = 0
                        consecutive_infra_aborts = 0
                        collector.record_langgraph_turn(
                            turn_index=turn_index,
                            turn_id=turn_id,
                            active_sku_id=active_sku_id,
                            turn_result=turn_res,
                            invocation_latency_ms=invocation_latency_ms,
                            degradation_type=post_deg,
                            verification_provenance=final_prov,
                            transient_retries_used=transient_used,
                            replans_used=replans_used,
                            logical_calls_used=logical_used,
                            used_fallback_override=admitted_is_fb,
                            candidate_id_override=admitted_cand.candidate_id,
                        )
                    else:
                        playback_ack_failures += 1
                        is_infra_pb = ack_result.outcome != PlaybackOutcomeStatus.COMPLETED
                        abort_cap_hit = _account_abort(is_infra=is_infra_pb)
                        collector.record_error(
                            turn_id=turn_id,
                            stage="playback_ack",
                            error_type=f"PLAYBACK_{apply_result.status.value}",
                            message=apply_result.reason
                            or ack_result.failure_reason
                            or "Playback ACK rejected",
                            sku_id=active_sku_id,
                            topic_id=turn_res.final_state.selected_topic_id,
                        )
                        collector.record_langgraph_turn(
                            turn_index=turn_index,
                            turn_id=turn_id,
                            active_sku_id=active_sku_id,
                            turn_result=turn_res,
                            invocation_latency_ms=invocation_latency_ms,
                            degradation_type=(
                                DegradationType.INFRA_SAFE_ABORT
                                if is_infra_pb
                                else DegradationType.LOGIC_SAFE_ABORT
                            ),
                            verification_provenance=None,
                            transient_retries_used=transient_used,
                            replans_used=replans_used,
                            logical_calls_used=logical_used,
                            turn_outcome_override=AgentTurnOutcome.SAFE_ABORT_NO_CANDIDATE,
                            used_fallback_override=False,
                            verified_topic_ids_override=(),
                        )
                        if abort_cap_hit is not None:
                            return abort_cap_hit, _summary()
            else:
                is_infra_turn = _is_infra_failure_reason(
                    turn_res.non_retryable_failure,
                    degradation_signals=turn_res.degradation_signals,
                )
                abort_cap_hit = _account_abort(is_infra=is_infra_turn)
                collector.record_error(
                    turn_id=turn_id,
                    stage="safe_fallback",
                    error_type="SAFE_ABORT_NO_CANDIDATE",
                    message=turn_res.non_retryable_failure
                    or "Không có ứng viên hoặc câu dự phòng hợp lệ.",
                    is_retryable=False,
                    sku_id=active_sku_id,
                    topic_id=turn_res.final_state.selected_topic_id,
                )
                collector.record_langgraph_turn(
                    turn_index=turn_index,
                    turn_id=turn_id,
                    active_sku_id=active_sku_id,
                    turn_result=turn_res,
                    invocation_latency_ms=invocation_latency_ms,
                    degradation_type=(
                        DegradationType.INFRA_SAFE_ABORT
                        if is_infra_turn
                        else DegradationType.LOGIC_SAFE_ABORT
                    ),
                    verification_provenance=None,
                    transient_retries_used=transient_used,
                    replans_used=replans_used,
                    logical_calls_used=logical_used,
                    used_fallback_override=False,
                )
                if abort_cap_hit is not None:
                    return abort_cap_hit, _summary()

            if turn_res.should_terminate:
                next_reason = _advance_sku_or_finish()
                if next_reason is not None:
                    return next_reason, _summary()
                turn_index += 1
                continue

            if _session_budget_exhausted():
                return RunTerminationReason.BUDGET_LIMIT_REACHED, _summary()

            turn_index += 1
    finally:
        provider_executor.close()
        wall_ms = (time.perf_counter() - session_t0) * _MS_PER_SECOND
        collector.wall_clock_elapsed_ms = wall_ms
        collector.retry_rewrite_replan_overhead_ms = min(wall_ms, max(0.0, cumulative_overhead_ms))


def run_experiment(
    config: ExperimentRunConfig,
    *,
    story_plan: Optional[StoryPlan] = None,
    evaluator: Optional[Callable[[RunEvidence], EvaluationReport]] = None,
    custom_llm_provider: Optional[LLMProvider] = None,
    outcome_overrides: Optional[Mapping[int, PlaybackOutcomeStatus]] = None,
    fallback_candidates: Optional[Sequence[SpeechCandidate]] = None,
    evidence_seed_path: Optional[Path] = None,
    story_plans_path: Optional[Path] = None,
    prompts_dir: Optional[Path] = None,
    run_id: Optional[str] = None,
    custom_evidence_adapter: Optional[P05KnowledgeAdapter] = None,
    custom_clock: Optional[VirtualClock] = None,
    pre_dispatch_hook: Optional[
        Callable[[int, str, SpeechCandidate, P05KnowledgeAdapter], None]
    ] = None,
) -> ExperimentRunnerResult:
    """Thực thi trọn vẹn một lượt chạy thí nghiệm cô lập và lưu 10 tệp artifact xuống đĩa.

    Args:
        config: Cấu hình chạy thực nghiệm đã kiểm định (`ExperimentRunConfig`).
        story_plan: `StoryPlan` tùy chọn (mặc định nạp từ `e01_story_plans.json` theo `scenario`).
        evaluator: Hàm đánh giá `RunEvidence -> EvaluationReport` (mặc định gọi lười `evaluate_run`).
        custom_llm_provider: `LLMProvider` tiêm từ ngoài phục vụ kiểm thử lỗi/retry.
        outcome_overrides: Ánh xạ `turn_index -> PlaybackOutcomeStatus` để mô phỏng lỗi P04 ACK.
        fallback_candidates: Danh sách câu dự phòng tiêm từ ngoài (truyền `()` để tắt fallback).
        evidence_seed_path: Đường dẫn tệp JSON tri thức SKU (mặc định `e01_verified_skus.json`).
        story_plans_path: Đường dẫn tệp JSON kế hoạch (mặc định `e01_story_plans.json`).
        prompts_dir: Thư mục chứa prompt template (mặc định `prompts/`).
        run_id: Định danh `run_id` tùy chọn (mặc định tự sinh kèm UTC timestamp và UUID ngắn).

    Returns:
        ExperimentRunnerResult: Kết quả bất biến gồm `run_id`, `run_dir`, `manifest`, `evidence`, `report`.

    Raises:
        ProviderConfigError: Nếu vi phạm rào chắn ngoại tuyến đối với `ollama` / `gemini`.
        FileExistsError: Nếu `output_dir / run_id` đã tồn tại trước đó.
    """
    if (
        config.provider in LIVE_PROVIDERS
        and not config.allow_live_provider
        and custom_llm_provider is None
    ):
        raise ProviderConfigError(
            f"Offline Guard: từ chối chạy provider '{config.provider}' khi allow_live_provider=False."
        )

    model_yaml = load_yaml_mapping(config.model_config_path)
    yaml_provider = str(model_yaml.get("provider", config.provider)).strip().lower()
    if (
        yaml_provider in LIVE_PROVIDERS
        and not config.allow_live_provider
        and custom_llm_provider is None
    ):
        raise ProviderConfigError(
            f"Offline Guard: tệp model '{config.model_config_path}' khai báo '{yaml_provider}' "
            f"nhưng allow_live_provider=False."
        )

    started_at_utc = datetime.now(timezone.utc)
    run_t0 = time.perf_counter()

    profile_cfg = resolve_dataset_profile(config.dataset_profile)
    resolved_seed_path = (
        evidence_seed_path
        or config.evidence_seed_path
        or Path(profile_cfg["evidence_seed_path"])
    ).resolve()
    resolved_plans_path_override = (
        story_plans_path
        or config.story_plans_path
        or Path(profile_cfg["story_plans_path"])
    )
    dataset_files: list[Path] = [resolved_seed_path]
    dataset_meta: dict[str, Any] = {}
    if story_plan is None:
        loaded_plan, dataset_meta, resolved_plans_path = load_e01_story_plan(
            config.scenario,
            story_plans_path=resolved_plans_path_override,
        )
        resolved_plan = loaded_plan
        dataset_files.append(resolved_plans_path)
    else:
        resolved_plan = story_plan

    if (
        config.execution_mode == RuntimeExecutionMode.B0
        and resolved_plan.replan_policy != ReplanFlexibilityPolicy()
    ):
        raise ValueError(
            "Chế độ lịch sử B0 không cho phép StoryPlan có replan_policy khác mặc định."
        )

    resolved_run_id = run_id or generate_run_id(
        config.experiment_id,
        config.scenario,
        config.method,
        config.history_window,
    )

    clock = custom_clock if custom_clock is not None else VirtualClock()
    virtual_clock_start_utc = clock.now()
    evidence_adapter = (
        custom_evidence_adapter
        if custom_evidence_adapter is not None
        else P05KnowledgeAdapter.from_seed_file(resolved_seed_path)
    )
    initial_sku = resolved_plan.pinned_sku_ids[0]
    first_arc_id, first_topic_id = _find_initial_arc_and_topic(resolved_plan, initial_sku)
    initial_checkpoint = StoryCheckpoint(
        tenant_id=resolved_plan.tenant_id,
        session_id=resolved_plan.session_id,
        session_epoch=1,
        plan_id=resolved_plan.plan_id,
        plan_revision=resolved_plan.plan_revision,
        active_sku_id=initial_sku,
        current_arc_id=first_arc_id,
        next_topic_id=first_topic_id,
        updated_at=clock.now(),
    )

    effective_window = (
        config.history_window
        if config.history_window is not None
        else DEFAULT_PLAYED_HISTORY_WINDOW
    )
    played_history = ShortTermPlayedHistory(
        window_size=effective_window,
        tenant_id=resolved_plan.tenant_id,
        session_id=resolved_plan.session_id,
        session_epoch=1,
    )
    topic_coverage = GlobalTopicCoverage(
        resolved_plan,
        min_chunks_per_topic=config.min_chunks_per_topic,
    )
    viewer_context = SessionViewerContext(
        tenant_id=resolved_plan.tenant_id,
        session_id=resolved_plan.session_id,
        session_epoch=1,
    )
    harness = SimulatedPlaybackHarness(
        initial_checkpoint=initial_checkpoint,
        expected_simulation_run_id=resolved_run_id,
        played_history_window_size=effective_window,
        story_plan=resolved_plan,
        played_history=played_history,
        topic_coverage=topic_coverage,
        viewer_context=viewer_context,
        semantic_memory=NoOpSemanticMemory(),
        min_chunks_per_topic=config.min_chunks_per_topic,
    )
    playback_bus = MockPlaybackAckBus(clock=clock, simulation_run_id=resolved_run_id)

    if fallback_candidates is not None:
        fallbacks_by_sku: dict[str, Sequence[SpeechCandidate]] = {
            sku_id: _filter_fallbacks_for_sku(fallback_candidates, sku_id)
            for sku_id in resolved_plan.pinned_sku_ids
        }
    elif config.execution_mode == RuntimeExecutionMode.B0:
        fallbacks_by_sku = _build_default_fallbacks_by_sku(
            story_plan=resolved_plan,
            evidence_adapter=evidence_adapter,
            at_time=clock.now(),
            session_epoch=1,
        )
    else:
        fallbacks_by_sku = _build_e04_default_fallbacks_by_sku(
            story_plan=resolved_plan,
            evidence_adapter=evidence_adapter,
            at_time=clock.now(),
            session_epoch=1,
            max_chunk_duration_sec=config.max_chunk_duration_sec,
        )

    configured_model_id = str(model_yaml.get("model_id", DEFAULT_MOCK_MODEL_ID))
    llm_provider: Optional[LLMProvider]
    if custom_llm_provider is not None:
        llm_provider = custom_llm_provider
    elif config.method == ExperimentMethod.SCRIPT_FIRST_DETERMINISTIC:
        llm_provider = None
    elif config.provider == "mock":
        llm_provider = build_e01_mock_provider(
            resolved_plan,
            evidence_adapter,
            seed=config.seed,
            model_id=configured_model_id,
            at_time=clock.now(),
            include_claim_ids=(config.method == ExperimentMethod.LANGGRAPH),
            min_chunks_per_topic=config.min_chunks_per_topic,
        )
    else:
        llm_provider = ProviderFactory.from_yaml(
            config.model_config_path,
            allow_live_client=config.allow_live_provider,
        )

    collector = EvidenceCollector(
        resolved_plan,
        target_duration_sec=config.target_duration_sec,
    )

    extra_prompt_version: Optional[str] = None
    extra_prompt_sha256: Optional[str] = None
    session_abort_summary: Optional[dict[str, Any]] = None
    try:
        if config.method == ExperimentMethod.LANGGRAPH:
            assert llm_provider is not None
            if config.execution_mode == RuntimeExecutionMode.B0:
                termination_reason = _run_langgraph_loop(
                    config=config,
                    model_yaml=model_yaml,
                    story_plan=resolved_plan,
                    evidence_adapter=evidence_adapter,
                    playback_bus=playback_bus,
                    harness=harness,
                    clock=clock,
                    llm_provider=llm_provider,
                    fallbacks_by_sku=fallbacks_by_sku,
                    collector=collector,
                    outcome_overrides=outcome_overrides,
                    prompts_dir=prompts_dir,
                )
            else:
                termination_reason, session_abort_summary = _run_e04_langgraph_loop(
                    config=config,
                    model_yaml=model_yaml,
                    story_plan=resolved_plan,
                    evidence_adapter=evidence_adapter,
                    playback_bus=playback_bus,
                    harness=harness,
                    clock=clock,
                    llm_provider=llm_provider,
                    fallbacks_by_sku=fallbacks_by_sku,
                    collector=collector,
                    outcome_overrides=outcome_overrides,
                    prompts_dir=prompts_dir,
                    pre_dispatch_hook=pre_dispatch_hook,
                )
        else:
            (
                termination_reason,
                extra_prompt_version,
                extra_prompt_sha256,
            ) = _run_script_first_loop(
                config=config,
                model_yaml=model_yaml,
                story_plan=resolved_plan,
                evidence_adapter=evidence_adapter,
                playback_bus=playback_bus,
                harness=harness,
                clock=clock,
                llm_provider=llm_provider,
                fallbacks_by_sku=fallbacks_by_sku,
                collector=collector,
                outcome_overrides=outcome_overrides,
            )
    except Exception as exc:  # noqa: BLE001 - Bảo toàn lịch sử chạy lỗi với FATAL_ERROR thay vì mất dấu vết.
        collector.record_error(
            stage="session_runner",
            error_type=type(exc).__name__,
            message=str(exc) or type(exc).__name__,
            is_retryable=False,
            sku_id=harness.checkpoint.active_sku_id,
        )
        termination_reason = RunTerminationReason.FATAL_ERROR

    finished_at_utc = datetime.now(timezone.utc)
    collector.total_measured_processing_ms = (time.perf_counter() - run_t0) * _MS_PER_SECOND
    collector.simulated_elapsed_sec = clock.elapsed_sec()

    token_usage_summary = collector.build_token_usage_summary()
    provider_name = (
        llm_provider.provider_name
        if llm_provider is not None
        else ("deterministic" if config.method == ExperimentMethod.SCRIPT_FIRST_DETERMINISTIC else config.provider)
    )
    provider_tier = (
        llm_provider.tier.value
        if llm_provider is not None
        else str(model_yaml.get("run_tier", ProviderTier.UNIT_TEST.value))
    )
    model_id = (
        llm_provider.model_id
        if llm_provider is not None
        else (
            "deterministic-talking-points-v0.1"
            if config.method == ExperimentMethod.SCRIPT_FIRST_DETERMINISTIC
            else configured_model_id
        )
    )

    manifest = build_experiment_manifest(
        run_id=resolved_run_id,
        config=config,
        story_plan=resolved_plan,
        model_yaml=model_yaml,
        provider_name=provider_name,
        provider_tier=provider_tier,
        model_id=model_id,
        started_at_utc=started_at_utc,
        finished_at_utc=finished_at_utc,
        termination_reason=termination_reason,
        token_usage_summary=token_usage_summary,
        planning_latency_ms=collector.planning_latency_ms,
        upfront_script_generation_latency_ms=collector.upfront_script_generation_latency_ms,
        total_measured_processing_ms=collector.total_measured_processing_ms,
        simulated_elapsed_sec=collector.simulated_elapsed_sec,
        virtual_clock_start_utc=virtual_clock_start_utc,
        dataset_meta=dataset_meta,
        dataset_files=dataset_files,
        prompts_dir=prompts_dir,
        extra_prompt_version=extra_prompt_version,
        extra_prompt_sha256=extra_prompt_sha256,
        session_abort_summary=session_abort_summary,
    )
    evidence = collector.to_run_evidence(manifest)

    resolved_evaluator = evaluator if evaluator is not None else _resolve_default_evaluator()
    report: Optional[EvaluationReport] = (
        resolved_evaluator(evidence) if resolved_evaluator is not None else None
    )

    run_dir = persist_run_artifacts(
        output_dir=config.output_dir,
        run_id=resolved_run_id,
        manifest=manifest,
        config=config,
        model_yaml=model_yaml,
        evidence=evidence,
        report=report,
        token_usage_summary=token_usage_summary,
    )

    return ExperimentRunnerResult(
        run_id=resolved_run_id,
        run_dir=run_dir,
        manifest=manifest,
        evidence=evidence,
        report=report,
        termination_reason=termination_reason,
    )
