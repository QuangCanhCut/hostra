"""Kiểm thử tích hợp T05, hồi quy E01 (`E04-CASE-2A-01`/`2B-02`) và bất biến kiến trúc (`E04-T05`).

1. File này giải quyết vấn đề gì?
   Xác minh sự phối hợp xuyên suốt giữa `StoryPlanner` (chế độ `E04_HARDENED` + `CR-T05-01`),
   `SimulatedMerchantApprovalBoundary`, `BlockedTopicRegistry`, `AckGroundedProgressTracker` và
   `BoundedReplanner`, đồng thời tái hiện cơ chế deadlock từ các ca hồi quy `E01` thực tế.
2. Trách nhiệm chính của module là gì?
   Kiểm thử tích hợp T03/T04 (`Case A/B/C`, `UNCERTAIN`), các điều chỉnh chính sách L1/L2
   (`allow_defer_mandatory_within_sku`, `TEMPORARILY_UNAVAILABLE` không tạo governance L2,
   chỉ `REVIEW_REQUIRED` mới triệt tiêu bản sao đề xuất), cơ chế thoát deadlock `E04-CASE-2A-01`
   và `E04-CASE-2B-02` trên dữ liệu kế hoạch thực tế (`e01_ext_v1` / `e01_formal_v1`),
   và các bất biến kiến trúc `ARCH` (0 network calls, không đột biến state/plan, chặn bypass).
3. Module này liên kết với các thành phần nào?
   Nhập qua điểm xuất công khai `p06.planning`, `p06.guardrails`, `p06.adapters`, `p06.providers`,
   `p06.schemas` và đọc chỉ-đọc `data/story_plans/e01_ext_v1_story_plans.json`,
   `data/story_plans/e01_formal_v1_story_plans.json`.
4. Input và output chính là gì?
   Input: Kế hoạch E01 thực tế (chuyển đổi dẫn xuất có chú thích rõ sang `StoryPlan` `E04`),
   dữ liệu P05/T03/T04 tổng hợp, và `MockLLMProvider`; Output: Kết quả pytest tất định 100% offline.
5. Có những constraints hoặc invariants quan trọng nào?
   - Tuyệt đối không sửa fixture lịch sử, không bịa transcript lịch sử, không gọi LLM/mạng thật.
   - Bảo toàn `blocked ∩ completed == ∅` (`SHG-11`), `auto_activate_permitted=False`,
     `is_authoritative_command=False`, và `is_runtime_policy_context=False`.
"""

from __future__ import annotations

import copy
import json
import socket
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from p06.adapters import P05KnowledgeAdapter
from p06.adapters.interfaces import AckApplyStatus, PlaybackAckResult, PlaybackApplyResult
from p06.adapters.p05_knowledge_adapter import _load_p05_modules
from p06.guardrails import (
    ApprovalMetadataKind,
    ClaimRecord,
    ConflictDetectionScope,
    CurrentEvidenceContext,
    CurrentPolicyContext,
    DraftPolicyValidationResult,
    EligibilityRecord,
    EvidenceConflictDetector,
    EvidenceConflictInput,
    EvidenceRecord,
    FactRecord,
    PolicyFailureClassification,
    ProhibitedCheckStatus,
    ProhibitedTopicGuard,
    TrustedViewMetadata,
    UnverifiableEvidenceContextError,
    ValidityBoundKind,
    compute_sku_evidence_view_sha256,
)
from p06.planning import (
    AckGroundedProgressTracker,
    BlockedTopicLedgerSnapshot,
    BlockedTopicRegistry,
    BoundedReplanner,
    ConflictFindingReference,
    MerchantGoalInput,
    ProposalHistoryRecord,
    ProposalHistorySnapshot,
    ProposalSignaturePayload,
    ReplanDecisionKind,
    ReplanSelectionRequest,
    RevalidationContext,
    SimulatedMerchantApprovalBoundary,
    StoryPlanner,
    StoryPlannerHardeningConfig,
    TopicBlockRequest,
    compute_proposal_signature,
)
from p06.providers import MockBehavior, MockLLMProvider, MockResponseStep
from p06.schemas import (
    BlockKey,
    CandidateOrigin,
    ConflictSeverity,
    ConflictStatus,
    CoverageMode,
    DegradationType,
    PlaybackCompleted,
    PlaybackEventSource,
    PlaybackOutcomeStatus,
    ProposedResponseCoverage,
    ReplanFlexibilityPolicy,
    ReplanTier,
    SkuVersionBinding,
    SnapshotVersions,
    SpeechCandidate,
    StoryArc,
    StoryCheckpoint,
    StoryPlan,
    StoryPlanApprovalStatus,
    StoryReplanProposal,
    StoryTopic,
    TargetScopeMode,
    TopicBlockReason,
    TurnBudgetConfig,
    TurnBudgetState,
)

P06_ROOT: Path = Path(__file__).resolve().parents[3]
E01_SEED_PATH: Path = P06_ROOT / "data" / "products" / "e01_verified_skus.json"
E01_EXT_PLANS_PATH: Path = P06_ROOT / "data" / "story_plans" / "e01_ext_v1_story_plans.json"
E01_FORMAL_PLANS_PATH: Path = P06_ROOT / "data" / "story_plans" / "e01_formal_v1_story_plans.json"
P05_DIR: Path = P06_ROOT.parent / "knowledge-verification"

TENANT_A = "tenant-p06-poc-01"
SKU_HONEY = "SKU-HONEY-01"
T_START = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
T_EVAL = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)
T_END = datetime(2026, 12, 31, 23, 59, tzinfo=timezone.utc)


def _make_honey_conflict_input(
    *,
    knowledge_version: int = 1,
    prohibited_claims: tuple[str, ...] = (),
) -> EvidenceConflictInput:
    """Tạo `EvidenceConflictInput` sạch cho `SKU-HONEY-01` phục vụ tích hợp T03/T04/T05."""
    fact = FactRecord(
        tenant_id=TENANT_A,
        sku_id=SKU_HONEY,
        sku_name="Mật ong hoa cà phê Đắk Lắk nguyên chất 500ml",
        price_vnd=159_000,
        weight_display="500ml (chai thủy tinh)",
        expiry_display="24 tháng kể từ ngày sản xuất",
        origin="Đắk Lắk",
        ingredients=("100% mật ong hoa cà phê nguyên chất",),
        storage_instructions="Bảo quản nơi khô ráo, thoáng mát.",
        knowledge_version=knowledge_version,
        approval_kind=ApprovalMetadataKind.EXPLICIT,
        approval_status="APPROVED",
        validity_kind=ValidityBoundKind.EXPLICIT_BOUNDED,
        valid_from=T_START,
        valid_until=T_END,
    )
    elig = EligibilityRecord(
        tenant_id=TENANT_A,
        sku_id=SKU_HONEY,
        ocop_status="VERIFIED",
        ocop_version=1,
        ocop_code="SYNTH-OCOP-4S-HONEY-01",
        food_safety_verified=True,
        rights_status="ACTIVE",
        rights_version=1,
    )
    ev = EvidenceRecord(
        evidence_id="ev-e01-honey-usage",
        tenant_id=TENANT_A,
        sku_id=SKU_HONEY,
        section="usage",
        content="Mật ong hoa cà phê Đắk Lắk nguyên chất 500ml, pha với nước ấm dưới 50 độ C.",
        knowledge_version=knowledge_version,
        approval_kind=ApprovalMetadataKind.EXPLICIT,
        approval_status="APPROVED",
        validity_kind=ValidityBoundKind.EXPLICIT_BOUNDED,
        valid_from=T_START,
        valid_until=T_END,
    )
    clm_allowed = ClaimRecord(
        claim_id="clm-e01-honey-allowed-01",
        tenant_id=TENANT_A,
        sku_id=SKU_HONEY,
        category="ALLOWED",
        claim_text="Mật ong hoa cà phê nguyên chất Đắk Lắk, pha nước ấm dưới 50 độ C.",
        evidence_ids=("ev-e01-honey-usage",),
        requires_ocop_verified=False,
        knowledge_version=knowledge_version,
        approval_kind=ApprovalMetadataKind.EXPLICIT,
        approval_status="APPROVED",
        validity_kind=ValidityBoundKind.EXPLICIT_BOUNDED,
        valid_from=T_START,
        valid_until=T_END,
    )
    claims: list[ClaimRecord] = [clm_allowed]
    for idx, phrase in enumerate(prohibited_claims):
        claims.append(
            ClaimRecord(
                claim_id=f"clm-prohibited-{idx:02d}",
                tenant_id=TENANT_A,
                sku_id=SKU_HONEY,
                category="PROHIBITED",
                claim_text=phrase,
                evidence_ids=(),
                requires_ocop_verified=False,
                knowledge_version=knowledge_version,
                approval_kind=ApprovalMetadataKind.EXPLICIT,
                approval_status="APPROVED",
                validity_kind=ValidityBoundKind.EXPLICIT_BOUNDED,
                valid_from=T_START,
                valid_until=T_END,
            )
        )
    return EvidenceConflictInput(
        target_tenant_id=TENANT_A,
        target_sku_id=SKU_HONEY,
        projection_mode="FULL_RECORDS",
        snapshot_versions=SnapshotVersions(
            knowledge_version=knowledge_version,
            ocop_version=1,
            rights_version=1,
        ),
        fact=fact,
        eligibility=elig,
        chunks=(ev,),
        claims=tuple(claims),
    )


def _make_approved_two_topic_plan(
    *,
    replan_policy: ReplanFlexibilityPolicy,
    include_optional: bool = True,
) -> StoryPlan:
    """Tạo nhanh `StoryPlan` `APPROVED` gồm 2 mandatory + 1 optional cho `SKU-HONEY-01`."""
    topics = [
        StoryTopic(
            topic_id="topic-m1",
            title="Nguồn gốc mật ong",
            sku_id=SKU_HONEY,
            is_mandatory=True,
            fact_refs=["ev-e01-honey-usage"],
            allowed_claim_ids=["clm-e01-honey-allowed-01"],
            talking_points=["Mật ong Đắk Lắk nguyên chất"],
        ),
        StoryTopic(
            topic_id="topic-m2",
            title="Cách pha mật ong ấm",
            sku_id=SKU_HONEY,
            is_mandatory=True,
            fact_refs=["ev-e01-honey-usage"],
            allowed_claim_ids=["clm-e01-honey-allowed-01"],
            talking_points=["Pha nước ấm dưới 50 độ C"],
        ),
    ]
    if include_optional:
        topics.append(
            StoryTopic(
                topic_id="topic-opt1",
                title="Gợi ý kết hợp trà mật ong",
                sku_id=SKU_HONEY,
                is_mandatory=False,
                fact_refs=["ev-e01-honey-usage"],
                allowed_claim_ids=["clm-e01-honey-allowed-01"],
                talking_points=["Kết hợp nhẹ nhàng buổi sáng"],
            )
        )
    return StoryPlan(
        plan_id="plan-int-01",
        tenant_id=TENANT_A,
        session_id="sess-int-01",
        plan_revision=1,
        approval_status=StoryPlanApprovalStatus.APPROVED,
        approved_by="owner-int",
        approved_at=T_EVAL,
        session_goal="Tích hợp T05",
        pinned_sku_ids=[SKU_HONEY],
        knowledge_versions_by_sku={SKU_HONEY: 1},
        arcs=[
            StoryArc(
                arc_id="arc-01",
                position=1,
                title="Arc Mật Ong",
                sku_id=SKU_HONEY,
                target_duration_sec=180,
                topics=topics,
            )
        ],
        replan_policy=replan_policy,
    )


def _record_ack(
    tracker: AckGroundedProgressTracker,
    *,
    checkpoint: StoryCheckpoint,
    seq_idx: int,
    attempted_turn_idx: int,
    topic_id: str,
    is_fallback: bool = False,
) -> None:
    """Ghi nhận một sự kiện `PlaybackCompleted` hợp lệ (`applied=True & COMPLETED`) vào tracker."""
    ev = PlaybackCompleted(
        playback_event_id=f"ev-reg-{seq_idx:03d}",
        tenant_id=checkpoint.tenant_id,
        session_id=checkpoint.session_id,
        session_epoch=checkpoint.session_epoch,
        turn_id=f"turn-reg-{attempted_turn_idx:03d}",
        candidate_id=f"cand-reg-{seq_idx:03d}",
        chunk_id=None if is_fallback else f"chk-reg-{seq_idx:03d}",
        sku_refs=[checkpoint.active_sku_id],
        confirmed_topic_ids=[] if is_fallback else [topic_id],
        spoken_text="Mật ong hoa cà phê Đắk Lắk nguyên chất.",
        actual_duration_ms=2500,
        occurred_at=T_EVAL + timedelta(seconds=seq_idx + 1),
        event_source=PlaybackEventSource.SIMULATED_HARNESS,
        is_simulated=True,
        simulation_run_id="sim-t05-reg",
    )
    ack = PlaybackAckResult(
        outcome=PlaybackOutcomeStatus.COMPLETED,
        event=ev,
        turn_id=ev.turn_id,
        candidate_id=ev.candidate_id,
        plan_revision=checkpoint.plan_revision,
    )
    aligned_cp = StoryCheckpoint(
        tenant_id=checkpoint.tenant_id,
        session_id=checkpoint.session_id,
        session_epoch=checkpoint.session_epoch,
        plan_id=checkpoint.plan_id,
        plan_revision=checkpoint.plan_revision,
        active_sku_id=checkpoint.active_sku_id,
        current_arc_id=checkpoint.current_arc_id,
        next_topic_id=checkpoint.next_topic_id,
        last_completed_chunk_id=ev.chunk_id,
        last_playback_event_id=ev.playback_event_id,
        updated_at=ev.occurred_at,
    )
    apply_res = PlaybackApplyResult(
        status=AckApplyStatus.APPLIED,
        applied=True,
        checkpoint=aligned_cp,
        completed_topic_ids=frozenset(),
        played_history_count=seq_idx + 1,
    )
    rec = tracker.record_applied_ack(
        ack,
        apply_res,
        attempted_turn_index=attempted_turn_idx,
        is_fallback_or_bridge=is_fallback,
    )
    assert rec is not None


class TestEndToEndT05IntegrationAndPolicyTrust:
    """Kiểm thử luồng đầu-cuối Stream A + T04/T03 + Stream B."""

    def test_end_to_end_hardened_planner_approval_registry_and_replanner_no_network(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Luồng đầy đủ: `StoryPlanner(E04_HARDENED)` -> `ApprovalBoundary` -> `BlockedTopicRegistry` -> `BoundedReplanner` (0 network)."""
        # Khóa tuyệt đối mọi kết nối socket ngoài ý muốn (`ARCH`).
        def _deny_network(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("T05 offline pipeline không được phép mở kết nối mạng/socket.")

        monkeypatch.setattr(socket, "create_connection", _deny_network)
        monkeypatch.setattr(socket.socket, "connect", _deny_network)

        p05_schemas, p05_gate = _load_p05_modules(P05_DIR)
        del p05_schemas
        store = p05_gate.VersionedKnowledgeStore.from_seed_file(E01_SEED_PATH).clone()
        adapter = P05KnowledgeAdapter(store=store, p05_dir=P05_DIR)

        view = adapter.get_sku_evidence(TENANT_A, SKU_HONEY, at_time=T_EVAL)
        trusted_meta = TrustedViewMetadata(
            tenant_id=TENANT_A,
            sku_id=SKU_HONEY,
            snapshot_versions=SnapshotVersions(
                knowledge_version=view.knowledge_version,
                ocop_version=view.ocop_version,
                rights_version=view.rights_version,
            ),
            view_content_sha256=compute_sku_evidence_view_sha256(view),
            fact_approval_status="APPROVED",
            fact_valid_from=T_START,
            fact_valid_until=T_END,
            fact_validity_kind=ValidityBoundKind.EXPLICIT_BOUNDED,
            chunks_certified_approved=True,
            claims_certified_approved=True,
        )

        llm_payload = {
            "arcs": [
                {
                    "arc_id": "arc-honey-1",
                    "title": "Mật ong Đắk Lắk",
                    "sku_id": SKU_HONEY,
                    "target_duration_sec": 240,
                    "topics": [
                        {
                            "topic_id": "topic-h1",
                            "title": "Nguồn gốc và cách pha",
                            "sku_id": SKU_HONEY,
                            "is_mandatory": True,
                            "fact_refs": ["ev-e01-honey-usage"],
                            "allowed_claim_ids": ["clm-e01-honey-allowed-01"],
                            "talking_points": ["Pha nước ấm dưới 50 độ C"],
                        },
                        {
                            "topic_id": "topic-h2",
                            "title": "Quy cách chai thủy tinh",
                            "sku_id": SKU_HONEY,
                            "is_mandatory": True,
                            "fact_refs": ["ev-e01-honey-usage"],
                            "allowed_claim_ids": ["clm-e01-honey-allowed-01"],
                            "talking_points": ["Chai 500ml bảo quản nơi khô ráo"],
                        },
                    ],
                }
            ]
        }
        provider = MockLLMProvider(
            response_sequence=[MockResponseStep(behavior=MockBehavior.VALID_JSON, payload=llm_payload)]
        )
        planner = StoryPlanner(
            llm_provider=provider,
            knowledge_verifier=adapter,
            hardening_config=StoryPlannerHardeningConfig(),
        )
        goal = MerchantGoalInput(
            tenant_id=TENANT_A,
            session_id="sess-e2e-01",
            plan_id="plan-e2e-01",
            session_goal="Giới thiệu mật ong hoa cà phê",
            pinned_sku_ids=[SKU_HONEY],
        )
        run_res = planner.draft_plan_hardened(
            goal,
            request_id="req-e2e-01",
            evaluation_time=T_EVAL,
            trusted_view_metadata_by_sku={SKU_HONEY: trusted_meta},
            at_time=T_EVAL,
        )
        assert run_res.plan.approval_status == StoryPlanApprovalStatus.DRAFT
        assert run_res.plan.replan_policy == ReplanFlexibilityPolicy()
        assert run_res.draft_policy_validation.is_runtime_policy_context is False

        # Phê duyệt kế hoạch kèm chính sách L1 hợp lệ và xác thực DraftPolicyValidationResult.
        owner_policy = ReplanFlexibilityPolicy(
            allow_tactical_replan=True,
            allow_reorder_within_arc=True,
            allow_defer_mandatory_within_sku=True,
            max_replans_per_turn=2,
        )
        approved_plan = SimulatedMerchantApprovalBoundary.approve_plan(
            run_res.plan,
            approved_by="owner-e2e",
            approved_at=T_EVAL,
            approved_replan_policy=owner_policy,
            draft_policy_validation=run_res.draft_policy_validation,
        )
        assert approved_plan.approval_status == StoryPlanApprovalStatus.APPROVED
        assert approved_plan.replan_policy == owner_policy

        # Dựng BlockedTopicRegistry + BoundedReplanner: block topic-h1 -> L1 chọn topic-h2 mà không mutate plan/budget.
        registry = BlockedTopicRegistry(approved_plan)
        registry.register_block(
            TopicBlockRequest(
                block_key=BlockKey(
                    tenant_id=TENANT_A,
                    session_id="sess-e2e-01",
                    plan_id="plan-e2e-01",
                    sku_id=SKU_HONEY,
                    plan_revision=1,
                    topic_id="topic-h1",
                ),
                reason=TopicBlockReason.POLICY_PROHIBITED,
                blocked_at_turn_index=0,
                details="Chặn topic-h1 để kiểm chứng điều phối L1",
            )
        )
        cp = StoryCheckpoint(
            tenant_id=TENANT_A,
            session_id="sess-e2e-01",
            session_epoch=1,
            plan_id="plan-e2e-01",
            plan_revision=1,
            active_sku_id=SKU_HONEY,
            current_arc_id="arc-honey-1",
            next_topic_id="topic-h1",
            updated_at=T_EVAL,
        )
        budget = TurnBudgetState(config=TurnBudgetConfig.c1_research_default())
        plan_before = copy.deepcopy(approved_plan.model_dump())
        budget_before = copy.deepcopy(budget.model_dump())

        decision = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=approved_plan,
                checkpoint=cp,
                active_sku_id=SKU_HONEY,
                turn_id="turn-e2e-1",
                attempted_turn_index=1,
                evaluated_at=T_EVAL,
                ledger_snapshot=registry.to_ledger_snapshot(),
                proposal_history=ProposalHistorySnapshot(
                    tenant_id=TENANT_A,
                    session_id="sess-e2e-01",
                    plan_id="plan-e2e-01",
                ),
                budget_state=budget,
            )
        )
        assert decision.decision_kind == ReplanDecisionKind.L1_TACTICAL_REPLAN
        assert decision.selected_topic is not None
        assert decision.selected_topic.topic_id == "topic-h2"
        assert decision.accounting_intent is not None
        assert decision.accounting_intent.consume_replan_credit is True
        # Không đột biến StoryPlan hay TurnBudgetState (`GA-FIX-09`, `ARCH`).
        assert approved_plan.model_dump() == plan_before
        assert budget.model_dump() == budget_before

    def test_t04_case_abc_and_t03_uncertainty_integration(self) -> None:
        """Tích hợp T04 Case A/B/C và T03 `UNCERTAIN_AMBIGUOUS`: không block topic oan, không gỡ block khi chưa sạch."""
        ptg = ProhibitedTopicGuard()
        policy = ReplanFlexibilityPolicy(
            allow_tactical_replan=True,
            allow_reorder_within_arc=True,
            allow_defer_mandatory_within_sku=True,
            max_replans_per_turn=2,
        )
        plan = _make_approved_two_topic_plan(replan_policy=policy)
        ev_input = _make_honey_conflict_input()
        bad_topic = StoryTopic(
            topic_id="topic-bad-med",
            title="Công dụng chữa bệnh ho lâu năm",
            sku_id=SKU_HONEY,
            is_mandatory=True,
            fact_refs=["ev-e01-honey-usage"],
            allowed_claim_ids=["clm-e01-honey-allowed-01"],
            talking_points=["Giúp chữa bệnh ho"],
        )
        uncertain_topic = StoryTopic(
            topic_id="topic-uncertain",
            title="Thông tin bổ sung",
            sku_id=SKU_HONEY,
            is_mandatory=True,
            fact_refs=["ev-e01-honey-usage"],
            allowed_claim_ids=["clm-missing-999"],
            talking_points=["Mật ong nguyên chất"],
        )
        plan_abc = plan.model_copy(
            update={
                "arcs": [
                    plan.arcs[0].model_copy(
                        update={
                            "topics": [
                                plan.arcs[0].topics[0],
                                bad_topic,
                                uncertain_topic,
                            ]
                        }
                    )
                ]
            }
        )
        ctx = ptg.prepare_policy_context(
            story_plan=plan_abc,
            sku_evidence_inputs=(ev_input,),
            evaluation_time=T_EVAL,
            session_epoch=1,
        )
        cur_ctx = CurrentPolicyContext.from_sources(
            story_plan=plan_abc,
            sku_evidence_inputs=(ev_input,),
            evaluation_time=T_EVAL,
            session_epoch=1,
        )

        # Case A: topic vi phạm chính sách -> recommended_block_reason == POLICY_PROHIBITED.
        res_case_a = ptg.check_topic(bad_topic, policy_context=ctx, current_context=cur_ctx)
        assert res_case_a.failure_classification == PolicyFailureClassification.TOPIC_POLICY_PROHIBITED
        assert res_case_a.recommended_block_reason == TopicBlockReason.POLICY_PROHIBITED

        # Case B: topic sạch nhưng candidate vi phạm -> recommended_block_reason is None (không block StoryTopic!).
        clean_topic = plan.arcs[0].topics[0]
        res_clean_topic = ptg.check_topic(clean_topic, policy_context=ctx, current_context=cur_ctx)
        assert res_clean_topic.status == ProhibitedCheckStatus.PASS
        cand_case_b = SpeechCandidate(
            candidate_id="cand-case-b",
            tenant_id=TENANT_A,
            session_id=plan.session_id,
            session_epoch=1,
            origin=CandidateOrigin.PROACTIVE_STORY,
            source_chunk_id="chunk-case-b",
            scope_mode=TargetScopeMode.SINGLE_SKU,
            sku_refs=[SKU_HONEY],
            sku_bindings=[
                SkuVersionBinding(
                    sku_id=SKU_HONEY,
                    knowledge_version=1,
                    ocop_version=1,
                    rights_version=1,
                    cited_evidence_ids=["ev-e01-honey-usage"],
                )
            ],
            session_rights_version=1,
            intent="STORYTELL",
            text="Mật ong này giúp chữa bệnh ho cực nhanh.",
            estimated_duration_sec=5.0,
            proposed_coverage=ProposedResponseCoverage(coverage_mode=CoverageMode.FULL),
        )
        res_case_b = ptg.check_candidate(
            cand_case_b, policy_context=ctx, current_context=cur_ctx, topic=clean_topic
        )
        assert res_case_b.failure_classification == PolicyFailureClassification.CANDIDATE_PROHIBITED_CONTENT
        assert res_case_b.recommended_block_reason is None

        # Case C: unresolved_claim_id -> CONTEXT_OR_COVERAGE_UNCERTAIN, recommended_block_reason is None.
        res_case_c = ptg.check_topic(uncertain_topic, policy_context=ctx, current_context=cur_ctx)
        assert res_case_c.failure_classification == PolicyFailureClassification.CONTEXT_OR_COVERAGE_UNCERTAIN
        assert res_case_c.recommended_block_reason is None

        # T03 UNCERTAIN_AMBIGUOUS ở version mới hơn KHÔNG được phép gỡ block CONTRADICTORY_EVIDENCE.
        detector = EvidenceConflictDetector()
        ev_v2_ambig = EvidenceConflictInput(
            target_tenant_id=TENANT_A,
            target_sku_id=SKU_HONEY,
            projection_mode="FULL_RECORDS",
            snapshot_versions=SnapshotVersions(
                knowledge_version=2,
                ocop_version=1,
                rights_version=1,
            ),
            fact=FactRecord(
                tenant_id=TENANT_A,
                sku_id=SKU_HONEY,
                sku_name="Mật ong hoa cà phê Đắk Lắk nguyên chất 500ml",
                price_vnd=159_000,
                weight_display="500ml (chai thủy tinh)",
                expiry_display="24 tháng kể từ ngày sản xuất",
                origin="Đắk Lắk",
                ingredients=("100% mật ong hoa cà phê nguyên chất",),
                storage_instructions="Bảo quản nơi khô ráo, thoáng mát.",
                knowledge_version=2,
                approval_kind=ApprovalMetadataKind.EXPLICIT,
                approval_status="APPROVED",
                validity_kind=ValidityBoundKind.EXPLICIT_BOUNDED,
                valid_from=T_START,
                valid_until=T_END,
            ),
            eligibility=EligibilityRecord(
                tenant_id=TENANT_A,
                sku_id=SKU_HONEY,
                ocop_status="VERIFIED",
                ocop_version=1,
                ocop_code="SYNTH-OCOP-4S-HONEY-01",
                food_safety_verified=True,
                rights_status="ACTIVE",
                rights_version=1,
            ),
            chunks=(
                EvidenceRecord(
                    evidence_id="ev-v2-ambig",
                    tenant_id=TENANT_A,
                    sku_id=SKU_HONEY,
                    section="pricing",
                    content="Mật ong hoa cà phê giá khoảng 160.000đ mỗi chai.",
                    knowledge_version=2,
                    approval_kind=ApprovalMetadataKind.EXPLICIT,
                    approval_status="APPROVED",
                    validity_kind=ValidityBoundKind.EXPLICIT_BOUNDED,
                    valid_from=T_START,
                    valid_until=T_END,
                ),
            ),
            claims=(),
        )
        prep_v2 = detector.prepare_evidence(ev_v2_ambig, evaluation_time=T_EVAL)
        report_v2_uncertain = detector.detect(
            prep_v2,
            scope=ConflictDetectionScope(
                tenant_id=TENANT_A,
                session_id=plan.session_id,
                plan_id=plan.plan_id,
                sku_id=SKU_HONEY,
                topic_id="topic-m1",
            ),
            current_context=CurrentEvidenceContext.from_evidence_input(
                ev_v2_ambig, evaluation_time=T_EVAL
            ),
        )
        assert report_v2_uncertain.overall_status == ConflictStatus.UNCERTAIN_AMBIGUOUS

        reg = BlockedTopicRegistry(plan)
        key_m1 = BlockKey(
            tenant_id=TENANT_A,
            session_id=plan.session_id,
            plan_id=plan.plan_id,
            sku_id=SKU_HONEY,
            plan_revision=1,
            topic_id="topic-m1",
        )
        reg.register_block(
            TopicBlockRequest(
                block_key=key_m1,
                reason=TopicBlockReason.CONTRADICTORY_EVIDENCE,
                blocked_at_turn_index=0,
                conflict_findings=(
                    ConflictFindingReference(
                        finding_id="ecf-001",
                        snapshot_versions=SnapshotVersions(
                            knowledge_version=1, ocop_version=1, rights_version=1
                        ),
                        severity=ConflictSeverity.TOPIC_LEVEL,
                    ),
                ),
                details="Mâu thuẫn v1",
            )
        )
        reval_uncertain = reg.revalidate(
            RevalidationContext(
                tenant_id=TENANT_A,
                session_id=plan.session_id,
                plan_id=plan.plan_id,
                plan_revision=1,
                current_attempted_turn_index=2,
                current_snapshot_versions_by_sku=(
                    (SKU_HONEY, SnapshotVersions(knowledge_version=2, ocop_version=1, rights_version=1)),
                ),
                conflict_reports=(report_v2_uncertain,),
            )
        )
        assert "topic-m1" in reg.active_blocked_ids(SKU_HONEY)
        assert reval_uncertain.fully_unblocked_keys == ()

    def test_defer_mandatory_flag_transient_non_governance_and_review_required_only_dedup(
        self,
    ) -> None:
        """Kiểm định 3 tinh chỉnh L1/L2: `allow_defer_mandatory_within_sku`, `TEMPORARILY_UNAVAILABLE` không L2, và chỉ `REVIEW_REQUIRED` mới chống trùng."""
        # 1. allow_defer_mandatory_within_sku=False phải chặn chuyển từ topic-m1 sang topic-m2 (`ESCALATE_L2_POLICY_DENIED`).
        policy_no_defer = ReplanFlexibilityPolicy(
            allow_tactical_replan=True,
            allow_reorder_within_arc=True,
            allow_defer_mandatory_within_sku=False,
            max_replans_per_turn=2,
        )
        plan_no_defer = _make_approved_two_topic_plan(replan_policy=policy_no_defer, include_optional=False)
        reg_no_defer = BlockedTopicRegistry(plan_no_defer)
        key_m1 = BlockKey(
            tenant_id=TENANT_A,
            session_id=plan_no_defer.session_id,
            plan_id=plan_no_defer.plan_id,
            sku_id=SKU_HONEY,
            plan_revision=1,
            topic_id="topic-m1",
        )
        reg_no_defer.register_block(
            TopicBlockRequest(
                block_key=key_m1,
                reason=TopicBlockReason.POLICY_PROHIBITED,
                blocked_at_turn_index=0,
                details="Chặn m1",
            )
        )
        cp = StoryCheckpoint(
            tenant_id=TENANT_A,
            session_id=plan_no_defer.session_id,
            session_epoch=1,
            plan_id=plan_no_defer.plan_id,
            plan_revision=1,
            active_sku_id=SKU_HONEY,
            current_arc_id="arc-01",
            next_topic_id="topic-m1",
            updated_at=T_EVAL,
        )
        budget = TurnBudgetState(config=TurnBudgetConfig.c1_research_default())
        empty_hist = ProposalHistorySnapshot(
            tenant_id=TENANT_A, session_id=plan_no_defer.session_id, plan_id=plan_no_defer.plan_id
        )
        dec_no_defer = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=plan_no_defer,
                checkpoint=cp,
                active_sku_id=SKU_HONEY,
                turn_id="t-defer-0",
                attempted_turn_index=1,
                evaluated_at=T_EVAL,
                ledger_snapshot=reg_no_defer.to_ledger_snapshot(),
                proposal_history=empty_hist,
                budget_state=budget,
            )
        )
        assert dec_no_defer.decision_kind == ReplanDecisionKind.ESCALATE_L2_POLICY_DENIED

        # 2. TEMPORARILY_UNAVAILABLE đơn độc trên mandatory topic (kể cả trên legacy deny-by-default) KHÔNG được tạo governance L2.
        plan_deny = _make_approved_two_topic_plan(replan_policy=ReplanFlexibilityPolicy(), include_optional=False)
        reg_temp = BlockedTopicRegistry(plan_deny)
        reg_temp.register_block(
            TopicBlockRequest(
                block_key=key_m1,
                reason=TopicBlockReason.TEMPORARILY_UNAVAILABLE,
                blocked_at_turn_index=0,
                details="HTTP 503 tạm thời",
            )
        )
        dec_temp = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=plan_deny,
                checkpoint=cp,
                active_sku_id=SKU_HONEY,
                turn_id="t-temp-1",
                attempted_turn_index=0,
                evaluated_at=T_EVAL,
                ledger_snapshot=reg_temp.to_ledger_snapshot(),
                proposal_history=empty_hist,
                budget_state=budget,
            )
        )
        assert dec_temp.decision_kind == ReplanDecisionKind.BLOCKED_INCOMPLETE_NON_CLEAN
        assert dec_temp.recommended_fallback is True
        assert dec_temp.new_proposal is None
        assert dec_temp.degradation_signals == ()

        # 3. Proposal ở trạng thái DRAFT trong history KHÔNG triệt tiêu bản REVIEW_REQUIRED mới (`T05-REQ-04`).
        sig_payload = ProposalSignaturePayload(
            tenant_id=TENANT_A,
            session_id=plan_no_defer.session_id,
            plan_id=plan_no_defer.plan_id,
            base_plan_revision=1,
            active_sku_id=SKU_HONEY,
            affected_mandatory_topic_ids=("topic-m1",),
            full_blocking_reasons_by_topic=(("topic-m1", (TopicBlockReason.POLICY_PROHIBITED,)),),
            conflict_finding_ids=(),
        )
        sig_hex = compute_proposal_signature(sig_payload)
        draft_proposal = StoryReplanProposal(
            proposal_id="prop-draft-old",
            proposal_signature=sig_hex,
            tenant_id=TENANT_A,
            session_id=plan_no_defer.session_id,
            plan_id=plan_no_defer.plan_id,
            base_plan_revision=1,
            active_sku_id=SKU_HONEY,
            approval_status="DRAFT",
            affected_mandatory_topic_ids=("topic-m1",),
            blocking_reason_items=(("topic-m1", TopicBlockReason.POLICY_PROHIBITED),),
            suggested_owner_actions=("Bản nháp chưa gửi review",),
            created_at=T_EVAL,
        )
        hist_with_draft = ProposalHistorySnapshot(
            tenant_id=TENANT_A,
            session_id=plan_no_defer.session_id,
            plan_id=plan_no_defer.plan_id,
            records=(ProposalHistoryRecord(proposal=draft_proposal, signature_payload=sig_payload),),
        )
        dec_from_draft = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=plan_no_defer,
                checkpoint=cp,
                active_sku_id=SKU_HONEY,
                turn_id="t-dedup-draft",
                attempted_turn_index=1,
                evaluated_at=T_EVAL,
                ledger_snapshot=reg_no_defer.to_ledger_snapshot(),
                proposal_history=hist_with_draft,
                budget_state=budget,
            )
        )
        assert dec_from_draft.suppressed_duplicate_proposal is False
        assert dec_from_draft.new_proposal is not None
        assert dec_from_draft.new_proposal.approval_status == "REVIEW_REQUIRED"

        # Ngược lại, khi `REVIEW_REQUIRED` đã nằm trong history (kèm bản nháp khác không làm nhiễu hoặc một mình nó):
        hist_with_review = ProposalHistorySnapshot(
            tenant_id=TENANT_A,
            session_id=plan_no_defer.session_id,
            plan_id=plan_no_defer.plan_id,
            records=(
                ProposalHistoryRecord(
                    proposal=dec_from_draft.new_proposal, signature_payload=sig_payload
                ),
            ),
        )
        dec_suppressed = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=plan_no_defer,
                checkpoint=cp,
                active_sku_id=SKU_HONEY,
                turn_id="t-dedup-review",
                attempted_turn_index=2,
                evaluated_at=T_EVAL,
                ledger_snapshot=reg_no_defer.to_ledger_snapshot(),
                proposal_history=hist_with_review,
                budget_state=budget,
            )
        )
        assert dec_suppressed.suppressed_duplicate_proposal is True
        assert dec_suppressed.existing_proposal_id == dec_from_draft.new_proposal.proposal_id
        assert dec_suppressed.new_proposal is None


class TestE01DeadlockRegressionMechanisms:
    """Tái hiện cơ chế deadlock từ `E04-CASE-2A-01` và `E04-CASE-2B-02` trên kế hoạch E01 thực tế."""

    @staticmethod
    def _load_synthetic_derivative_plan(
        plans_path: Path,
        scenario_key: str,
        *,
        replan_policy: ReplanFlexibilityPolicy,
    ) -> StoryPlan:
        """Nạp kế hoạch gốc từ `data/story_plans/` và tạo bản dẫn xuất gắn `replan_policy` E04."""
        raw_all = json.loads(plans_path.read_text(encoding="utf-8"))
        raw_plan = copy.deepcopy(raw_all["plans"][scenario_key])
        raw_plan["replan_policy"] = replan_policy.model_dump()
        return StoryPlan.model_validate(raw_plan)

    def test_reg_e04_case_2a_01_honey_usage_safety_deadlock_recovery_and_bounded_stall(
        self,
    ) -> None:
        """`REG` (`E04-CASE-2A-01`, `e01_ext_v1` `product_education_10m_ext`, `W=10, lag=6, m=2`): thoát bế tắc `honey-usage -> honey-safety`."""
        policy = ReplanFlexibilityPolicy(
            allow_tactical_replan=True,
            allow_reorder_within_arc=True,
            allow_defer_mandatory_within_sku=True,
            max_replans_per_turn=2,
        )
        # Bản dẫn xuất tổng hợp từ fixture thực tế `product_education_10m_ext` của Track 2A.
        plan = self._load_synthetic_derivative_plan(
            E01_EXT_PLANS_PATH, "product_education_10m_ext", replan_policy=policy
        )
        honey_topics = [
            t.topic_id for a in plan.arcs for t in a.topics if t.sku_id == SKU_HONEY
        ]
        assert honey_topics[:3] == [
            "topic-ext-edu-honey-usage",
            "topic-ext-edu-honey-safety",
            "topic-ext-edu-honey-quality",
        ]
        assert len(honey_topics) == 6

        # Khởi tạo lịch sử ACK-grounded 6 lượt phát đầu tiên (`seq 0..5`) cho chu kỳ 1 của Honey (W=10).
        cp = StoryCheckpoint(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            session_epoch=1,
            plan_id=plan.plan_id,
            plan_revision=plan.plan_revision,
            active_sku_id=SKU_HONEY,
            current_arc_id="arc-ext-edu-honey",
            next_topic_id="topic-ext-edu-honey-usage",
            updated_at=T_EVAL,
        )
        tracker = AckGroundedProgressTracker(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            session_epoch=1,
            window_size=10,
        )
        for seq_idx, tid in enumerate(honey_topics):
            _record_ack(
                tracker,
                checkpoint=cp,
                seq_idx=seq_idx,
                attempted_turn_idx=seq_idx,
                topic_id=tid,
            )

        # Ở turn 6 & 7: `honey-usage` (seq 0) và `honey-safety` (seq 1) bị REPEATED_FACTS:SWITCH_TOPIC.
        # Khác với E01 (`ctx.excluded_topic_ids` mất sau turn), BlockedTopicRegistry giữ xuyên lượt -> L1 chuyển sang `honey-quality`!
        registry = BlockedTopicRegistry(plan)
        ack_snap = tracker.to_snapshot()
        for idx, tid in enumerate(
            ("topic-ext-edu-honey-usage", "topic-ext-edu-honey-safety")
        ):
            registry.register_block(
                TopicBlockRequest(
                    block_key=BlockKey(
                        tenant_id=plan.tenant_id,
                        session_id=plan.session_id,
                        plan_id=plan.plan_id,
                        sku_id=SKU_HONEY,
                        plan_revision=plan.plan_revision,
                        topic_id=tid,
                    ),
                    reason=TopicBlockReason.NOVELTY_EXHAUSTED_OR_REPETITION,
                    blocked_at_turn_index=6 + idx,
                    blocking_playback_seq_indices=(idx,),
                    ack_history=ack_snap,
                    details="Tái hiện cơ chế E04-CASE-2A-01 (W=10, lag=6)",
                )
            )
        budget = TurnBudgetState(config=TurnBudgetConfig.c1_research_default())
        prop_hist = ProposalHistorySnapshot(
            tenant_id=plan.tenant_id, session_id=plan.session_id, plan_id=plan.plan_id
        )
        dec_escape = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=plan,
                checkpoint=cp,
                active_sku_id=SKU_HONEY,
                turn_id="turn-2a-escape",
                attempted_turn_index=8,
                evaluated_at=T_EVAL,
                ledger_snapshot=registry.to_ledger_snapshot(),
                proposal_history=prop_hist,
                budget_state=budget,
                ack_history=ack_snap,
            )
        )
        assert dec_escape.decision_kind == ReplanDecisionKind.L1_TACTICAL_REPLAN
        assert dec_escape.selected_topic is not None
        assert dec_escape.selected_topic.topic_id == "topic-ext-edu-honey-quality"
        assert dec_escape.accounting_intent is not None
        assert dec_escape.accounting_intent.consume_replan_credit is True

        # Nếu tất cả 6 topic Honey đều kẹt novelty trong W=10 -> stall escape hữu hạn, tạo L2 hợp lệ, không đổi active_sku_id.
        for seq_idx in range(2, 6):
            registry.register_block(
                TopicBlockRequest(
                    block_key=BlockKey(
                        tenant_id=plan.tenant_id,
                        session_id=plan.session_id,
                        plan_id=plan.plan_id,
                        sku_id=SKU_HONEY,
                        plan_revision=plan.plan_revision,
                        topic_id=honey_topics[seq_idx],
                    ),
                    reason=TopicBlockReason.NOVELTY_EXHAUSTED_OR_REPETITION,
                    blocked_at_turn_index=8 + seq_idx,
                    blocking_playback_seq_indices=(seq_idx,),
                    ack_history=ack_snap,
                    details="Toàn bộ 6 topic Honey đều kẹt trong W=10",
                )
            )
        dec_stall = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=plan,
                checkpoint=cp,
                active_sku_id=SKU_HONEY,
                turn_id="turn-2a-stall",
                attempted_turn_index=12,
                evaluated_at=T_EVAL,
                ledger_snapshot=registry.to_ledger_snapshot(),
                proposal_history=prop_hist,
                budget_state=budget,
                ack_history=ack_snap,
                revalidation_context=RevalidationContext(
                    tenant_id=plan.tenant_id,
                    session_id=plan.session_id,
                    plan_id=plan.plan_id,
                    plan_revision=plan.plan_revision,
                    current_attempted_turn_index=12,
                    ack_history=ack_snap,
                ),
            ),
            registry=registry,
        )
        assert dec_stall.decision_kind == ReplanDecisionKind.ESCALATE_L2_NO_L1_ALTERNATIVE
        assert dec_stall.stall_revalidation_executed is True
        assert dec_stall.new_proposal is not None
        assert dec_stall.new_proposal.active_sku_id == SKU_HONEY
        assert dec_stall.new_proposal.auto_activate_permitted is False

    def test_reg_e04_case_2b_02_w20_lag12_persistence_and_window_slide_exit(self) -> None:
        """`REG` (`E04-CASE-2B-02`, `e01_formal_v1` `window_stress_12lag_3sku`, `W=20, lag=12, m=2`): cô lập block & mở khóa tại `W+1`."""
        policy = ReplanFlexibilityPolicy(
            allow_tactical_replan=True,
            allow_reorder_within_arc=True,
            allow_defer_mandatory_within_sku=True,
            max_replans_per_turn=2,
        )
        # Bản dẫn xuất tổng hợp từ fixture thực tế `window_stress_12lag_3sku` của Track 2B.
        plan = self._load_synthetic_derivative_plan(
            E01_FORMAL_PLANS_PATH, "window_stress_12lag_3sku", replan_policy=policy
        )
        honey_topics = [
            t.topic_id for a in plan.arcs for t in a.topics if t.sku_id == SKU_HONEY
        ]
        assert honey_topics[:3] == [
            "topic-formal-honey-01",
            "topic-formal-honey-02",
            "topic-formal-honey-03",
        ]
        assert len(honey_topics) == 12

        cp = StoryCheckpoint(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            session_epoch=1,
            plan_id=plan.plan_id,
            plan_revision=plan.plan_revision,
            active_sku_id=SKU_HONEY,
            current_arc_id="arc-formal-honey",
            next_topic_id="topic-formal-honey-01",
            updated_at=T_EVAL,
        )
        tracker = AckGroundedProgressTracker(
            tenant_id=plan.tenant_id,
            session_id=plan.session_id,
            session_epoch=1,
            window_size=20,
        )
        for seq_idx, tid in enumerate(honey_topics):
            _record_ack(
                tracker,
                checkpoint=cp,
                seq_idx=seq_idx,
                attempted_turn_idx=seq_idx,
                topic_id=tid,
            )
        # Mô phỏng 1 lượt HTTP 503 thất bại không được làm trượt cửa sổ W=20 (`T05-REQ-01`).
        failed_ack = PlaybackAckResult(
            outcome=PlaybackOutcomeStatus.FAILED,
            turn_id="turn-failed-503",
            candidate_id="cand-failed-503",
            plan_revision=plan.plan_revision,
            failure_reason="HTTP_503",
        )
        failed_apply = PlaybackApplyResult(
            status=AckApplyStatus.IGNORED_NON_COMPLETED,
            applied=False,
            reason="HTTP_503",
            checkpoint=cp,
            completed_topic_ids=frozenset(),
            played_history_count=12,
        )
        assert tracker.record_applied_ack(failed_ack, failed_apply, attempted_turn_index=12) is None
        assert tracker.total_completed_playbacks == 12

        registry = BlockedTopicRegistry(plan)
        ack_12 = tracker.to_snapshot()
        for idx, tid in enumerate(honey_topics[:3]):
            registry.register_block(
                TopicBlockRequest(
                    block_key=BlockKey(
                        tenant_id=plan.tenant_id,
                        session_id=plan.session_id,
                        plan_id=plan.plan_id,
                        sku_id=SKU_HONEY,
                        plan_revision=plan.plan_revision,
                        topic_id=tid,
                    ),
                    reason=TopicBlockReason.NOVELTY_EXHAUSTED_OR_REPETITION,
                    blocked_at_turn_index=12 + idx,
                    blocking_playback_seq_indices=(idx,),
                    ack_history=ack_12,
                    details="Tái hiện E04-CASE-2B-02 tại tr[12..14]",
                )
            )
        # Khi honey-01..03 bị block, L1 chuyển sang honey-04.
        dec_l1 = BoundedReplanner.decide(
            ReplanSelectionRequest(
                story_plan=plan,
                checkpoint=cp,
                active_sku_id=SKU_HONEY,
                turn_id="turn-2b-l1",
                attempted_turn_index=15,
                evaluated_at=T_EVAL,
                ledger_snapshot=registry.to_ledger_snapshot(),
                proposal_history=ProposalHistorySnapshot(
                    tenant_id=plan.tenant_id, session_id=plan.session_id, plan_id=plan.plan_id
                ),
                budget_state=TurnBudgetState(config=TurnBudgetConfig.c1_research_default()),
                ack_history=ack_12,
            )
        )
        assert dec_l1.decision_kind == ReplanDecisionKind.L1_TACTICAL_REPLAN
        assert dec_l1.selected_topic is not None
        assert dec_l1.selected_topic.topic_id == "topic-formal-honey-04"

        # Đẩy thêm 8 lượt phát hợp lệ (`N = 20`, biên W cho `seq=0`): vẫn còn bị chặn (`20 - 0 == 20 <= 20`).
        for seq_idx in range(12, 20):
            _record_ack(
                tracker,
                checkpoint=cp,
                seq_idx=seq_idx,
                attempted_turn_idx=seq_idx + 1,
                topic_id=honey_topics[3 + (seq_idx - 12)],
                is_fallback=True,
            )
        reval_at_w = registry.revalidate(
            RevalidationContext(
                tenant_id=plan.tenant_id,
                session_id=plan.session_id,
                plan_id=plan.plan_id,
                plan_revision=plan.plan_revision,
                current_attempted_turn_index=21,
                ack_history=tracker.to_snapshot(),
            )
        )
        assert len(reval_at_w.fully_unblocked_keys) == 0
        assert reval_at_w.earliest_window_exit_playback_count == 21

        # Lượt phát thứ 21 (`N = 21 == 0 + W + 1`): `topic-formal-honey-01` tự mở khóa (`WINDOW_SLID_CLEAR`)!
        _record_ack(
            tracker,
            checkpoint=cp,
            seq_idx=20,
            attempted_turn_idx=21,
            topic_id="topic-formal-honey-11",
            is_fallback=True,
        )
        reval_at_w_plus_1 = registry.revalidate(
            RevalidationContext(
                tenant_id=plan.tenant_id,
                session_id=plan.session_id,
                plan_id=plan.plan_id,
                plan_revision=plan.plan_revision,
                current_attempted_turn_index=22,
                ack_history=tracker.to_snapshot(),
            )
        )
        unblocked_topics = {k.topic_id for k in reval_at_w_plus_1.fully_unblocked_keys}
        assert unblocked_topics == {"topic-formal-honey-01"}


class TestT05ArchitecturalAndSecurityBoundaries:
    """Kiểm thử rào chắn tin cậy `model_construct`, giữ secondary cause khi canonical không đổi, và `ARCH`."""

    def test_secondary_cause_update_without_canonical_change_survives_restore(self) -> None:
        """`GA-FIX-05`: cập nhật cause thứ cấp khi primary không đổi vẫn lưu đủ trong ledger và phục hồi lossless."""
        plan = _make_approved_two_topic_plan(
            replan_policy=ReplanFlexibilityPolicy(
                allow_tactical_replan=True,
                allow_reorder_within_arc=True,
                allow_defer_mandatory_within_sku=True,
                max_replans_per_turn=2,
            )
        )
        reg = BlockedTopicRegistry(plan)
        key_m1 = BlockKey(
            tenant_id=TENANT_A,
            session_id=plan.session_id,
            plan_id=plan.plan_id,
            sku_id=SKU_HONEY,
            plan_revision=1,
            topic_id="topic-m1",
        )
        # 1. Đăng ký primary POLICY_PROHIBITED.
        reg.register_block(
            TopicBlockRequest(
                block_key=key_m1,
                reason=TopicBlockReason.POLICY_PROHIBITED,
                blocked_at_turn_index=0,
                snapshot_versions=SnapshotVersions(
                    knowledge_version=2, ocop_version=1, rights_version=1
                ),
                details="Cấm chính sách",
            )
        )
        # 2. Thêm secondary CONTRADICTORY_EVIDENCE (finding f1) -> canonical vẫn là POLICY_PROHIBITED (`added_entries == ()`).
        mut1 = reg.register_block(
            TopicBlockRequest(
                block_key=key_m1,
                reason=TopicBlockReason.CONTRADICTORY_EVIDENCE,
                blocked_at_turn_index=1,
                conflict_findings=(
                    ConflictFindingReference(
                        finding_id="ecf-sec-01",
                        snapshot_versions=SnapshotVersions(
                            knowledge_version=1, ocop_version=1, rights_version=1
                        ),
                        severity=ConflictSeverity.TOPIC_LEVEL,
                    ),
                ),
                details="Mâu thuẫn phụ 1",
            )
        )
        assert mut1.applied is True
        assert mut1.canonical_delta.added_entries == ()
        assert mut1.canonical_snapshot.entries[0].reason == TopicBlockReason.POLICY_PROHIBITED

        # 3. Thêm finding thứ 2 (ecf-sec-02) vào cause thứ cấp -> canonical KHÔNG đổi, nhưng ledger PHẢI giữ đủ cả f1 & f2.
        mut2 = reg.register_block(
            TopicBlockRequest(
                block_key=key_m1,
                reason=TopicBlockReason.CONTRADICTORY_EVIDENCE,
                blocked_at_turn_index=2,
                conflict_findings=(
                    ConflictFindingReference(
                        finding_id="ecf-sec-02",
                        snapshot_versions=SnapshotVersions(
                            knowledge_version=2, ocop_version=1, rights_version=1
                        ),
                        severity=ConflictSeverity.TOPIC_LEVEL,
                    ),
                ),
                details="Mâu thuẫn phụ 2",
            )
        )
        assert mut2.applied is True
        assert mut2.canonical_delta.added_entries == ()

        # 4. Tuần tự hóa JSON & khôi phục qua BlockedTopicLedgerSnapshot.model_validate().
        raw_json = json.dumps(mut2.ledger_snapshot.model_dump(mode="json"))
        restored_snap = BlockedTopicLedgerSnapshot.model_validate(json.loads(raw_json))
        restored_reg = BlockedTopicRegistry.from_ledger_snapshot(plan, restored_snap)
        restored_snap_after = restored_reg.to_ledger_snapshot()
        restored_causes = next(
            (e for e in restored_snap_after.entries if e.block_key == key_m1),
            None,
        )
        assert restored_causes is not None
        conflict_cause = next(
            c for c in restored_causes.causes if c.reason == TopicBlockReason.CONTRADICTORY_EVIDENCE
        )
        assert {cf.finding_id for cf in conflict_cause.conflict_findings} == {
            "ecf-sec-01",
            "ecf-sec-02",
        }

    def test_rejects_model_construct_tampering_on_ledger_and_draft_validation(self) -> None:
        """`ARCH`: chặn `model_construct` bypass trên `BlockedTopicLedgerSnapshot` và `DraftPolicyValidationResult`."""
        plan = _make_approved_two_topic_plan(replan_policy=ReplanFlexibilityPolicy())
        reg = BlockedTopicRegistry(plan)
        snap = reg.to_ledger_snapshot()

        # Giả mạo danh sách `entries` dạng list khả biến qua `model_construct` phải bị từ chối khi phục hồi.
        tampered = BlockedTopicLedgerSnapshot.model_construct(
            contract_version=snap.contract_version,
            tenant_id=snap.tenant_id,
            session_id=snap.session_id,
            plan_id=snap.plan_id,
            plan_revision=snap.plan_revision,
            entries=[],
            retired_audit_entries=(),
            canonical_projection=snap.canonical_projection,
        )
        with pytest.raises(ValueError, match="container khả biến|tuple"):
            BlockedTopicRegistry.from_ledger_snapshot(plan, tampered)

        # Kiểm tra DraftPolicyValidationResult không bao giờ được dùng thay ProhibitedPolicyContext ở runtime T04.
        ptg = ProhibitedTopicGuard()
        draft_plan = StoryPlan(
            plan_id="plan-draft-sec",
            tenant_id=TENANT_A,
            session_id="sess-draft-sec",
            plan_revision=1,
            approval_status=StoryPlanApprovalStatus.DRAFT,
            session_goal="Kiểm tra ranh giới draft",
            pinned_sku_ids=[SKU_HONEY],
            knowledge_versions_by_sku={SKU_HONEY: 1},
            arcs=plan.arcs,
        )
        draft_val = ptg.validate_draft_story_plan(
            draft_plan=draft_plan,
            sku_evidence_inputs=(_make_honey_conflict_input(),),
            evaluation_time=T_EVAL,
        )
        assert isinstance(draft_val, DraftPolicyValidationResult)
        assert draft_val.is_runtime_policy_context is False
        with pytest.raises(UnverifiableEvidenceContextError):
            ptg.check_topic(
                draft_plan.arcs[0].topics[0],
                policy_context=draft_val,  # type: ignore[arg-type]
                current_context=CurrentPolicyContext(
                    tenant_id=TENANT_A,
                    session_id=draft_plan.session_id,
                    plan_id=draft_plan.plan_id,
                    plan_revision=1,
                    session_epoch=1,
                    plan_approval_status=StoryPlanApprovalStatus.APPROVED,
                    current_plan_content_fingerprint=draft_val.draft_binding_digest,
                    current_policy_fingerprint=draft_val.policy_fingerprint,
                    evaluation_time=T_EVAL,
                    sku_contexts=(),
                ),
            )
