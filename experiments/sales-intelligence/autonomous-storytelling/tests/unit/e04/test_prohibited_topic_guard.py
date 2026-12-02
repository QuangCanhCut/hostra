"""Kiểm thử đơn vị toàn diện cho `ProhibitedTopicGuard` (`E04-T04` Phase B — T04.3 & T04.4).

Bao phủ:
- PT-01..18: Tầng Plan/Topic và Tầng Candidate (proactive, comment reply, resume, fallback, rewrite).
- A-REV-01: Deny-by-default policy context, HMAC integrity, VERIFIED_EMPTY vs missing/tampered, duplicate/conflicting records.
- A-REV-02: Entity-aware multi-SKU policy isolation, same-sku different-tenant, SKU A vs SKU B, ambiguous binding fail-closed, echo policy attribution.
- A-REV-03: Scope, approval state, plan revision/content drift, snapshot/fingerprint drift, validity window, future activation, session epoch, citations.
- A-REV-07: Immutability, mixed confirmed violation + uncertainty preservation, deterministic hashing.
"""

from __future__ import annotations

import copy
import hashlib
import json
import unicodedata
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from p06.adapters.interfaces import SkuEvidenceView
from p06.guardrails import (
    SYSTEM_DEFAULT_PROHIBITED_PHRASES,
    ApprovalMetadataKind,
    CatalogEntityMetadata,
    ClaimRecord,
    CurrentPolicyContext,
    EligibilityRecord,
    EvidenceConflictInput,
    EvidenceRecord,
    EvidenceScopeMismatchError,
    FactRecord,
    PolicyFailureClassification,
    PolicyRuleScope,
    PolicySourceStatus,
    ProhibitedCheckStatus,
    ProhibitedPolicyContext,
    ProhibitedTopicCheckResult,
    ProhibitedTopicGuard,
    ProhibitedViolationKind,
    StalePreparedEvidenceError,
    TrustedViewMetadata,
    UnverifiableEvidenceContextError,
    ValidityBoundKind,
    compute_candidate_content_hash,
    compute_sku_evidence_view_sha256,
)
from p06.schemas import (
    CandidateOrigin,
    CandidateVerificationStatus,
    CoverageMode,
    ProposedResponseCoverage,
    SkuVersionBinding,
    SnapshotVersions,
    SpeechCandidate,
    StoryArc,
    StoryPlan,
    StoryPlanApprovalStatus,
    StoryTopic,
    TargetScopeMode,
    TopicBlockReason,
)

TENANT_A = "tenant-p06-poc-01"
TENANT_B = "tenant-foreign-99"
SKU_HONEY = "SKU-HONEY-01"
SKU_TEA = "SKU-TEA-02"
SKU_MACA = "SKU-MACADAMIA-03"

T_START = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
T_NOW = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)
T_END = datetime(2026, 12, 31, 23, 59, tzinfo=timezone.utc)


def _make_sku_input(
    *,
    tenant_id: str = TENANT_A,
    sku_id: str = SKU_HONEY,
    sku_name: str = "Mật ong hoa cà phê Đắk Lắk nguyên chất 500ml",
    price_vnd: int = 159_000,
    knowledge_version: int = 1,
    ocop_version: int = 1,
    rights_version: int = 1,
    prohibited_claims: tuple[str, ...] = (),
    extra_allowed_claims: tuple[tuple[str, str], ...] = (),
    chunks: tuple[EvidenceRecord, ...] = (),
    valid_from: datetime = T_START,
    valid_until: datetime | None = T_END,
) -> EvidenceConflictInput:
    fact = FactRecord(
        tenant_id=tenant_id,
        sku_id=sku_id,
        sku_name=sku_name,
        price_vnd=price_vnd,
        weight_display="500ml (chai thủy tinh)",
        expiry_display="24 tháng kể từ ngày sản xuất",
        origin="Đắk Lắk",
        ingredients=("100% nguyên chất tự nhiên",),
        storage_instructions="Bảo quản nơi khô ráo, thoáng mát.",
        knowledge_version=knowledge_version,
        approval_kind=ApprovalMetadataKind.EXPLICIT,
        approval_status="APPROVED",
        validity_kind=(
            ValidityBoundKind.EXPLICIT_BOUNDED
            if valid_until is not None
            else ValidityBoundKind.EXPLICIT_UNBOUNDED_END
        ),
        valid_from=valid_from,
        valid_until=valid_until,
    )
    elig = EligibilityRecord(
        tenant_id=tenant_id,
        sku_id=sku_id,
        ocop_status="VERIFIED",
        ocop_version=ocop_version,
        ocop_code=f"SYNTH-OCOP-4S-{sku_id}",
        food_safety_verified=True,
        rights_status="ACTIVE",
        rights_version=rights_version,
    )
    default_chunk = chunks or (
        EvidenceRecord(
            evidence_id=f"ev-{sku_id.lower()}-01",
            tenant_id=tenant_id,
            sku_id=sku_id,
            section="origin_story",
            content=f"{sku_name} có nguồn gốc rõ ràng và hương vị tự nhiên.",
            knowledge_version=knowledge_version,
            approval_kind=ApprovalMetadataKind.EXPLICIT,
            approval_status="APPROVED",
            validity_kind=ValidityBoundKind.NOT_APPLICABLE_BY_CONTRACT,
        ),
    )
    claims: list[ClaimRecord] = []
    for idx, p_text in enumerate(prohibited_claims):
        claims.append(
            ClaimRecord(
                claim_id=f"clm-proh-{sku_id.lower()}-{idx}",
                tenant_id=tenant_id,
                sku_id=sku_id,
                claim_text=p_text,
                category="PROHIBITED",
                evidence_ids=(),
                requires_ocop_verified=False,
                knowledge_version=knowledge_version,
                approval_kind=ApprovalMetadataKind.EXPLICIT,
                approval_status="APPROVED",
                validity_kind=ValidityBoundKind.NOT_APPLICABLE_BY_CONTRACT,
            )
        )
    for cid, ctext in extra_allowed_claims:
        claims.append(
            ClaimRecord(
                claim_id=cid,
                tenant_id=tenant_id,
                sku_id=sku_id,
                claim_text=ctext,
                category="ALLOWED",
                evidence_ids=(default_chunk[0].evidence_id,),
                requires_ocop_verified=False,
                knowledge_version=knowledge_version,
                approval_kind=ApprovalMetadataKind.EXPLICIT,
                approval_status="APPROVED",
                validity_kind=ValidityBoundKind.NOT_APPLICABLE_BY_CONTRACT,
            )
        )
    return EvidenceConflictInput(
        target_tenant_id=tenant_id,
        target_sku_id=sku_id,
        projection_mode="FULL_RECORDS",
        snapshot_versions=SnapshotVersions(
            knowledge_version=knowledge_version,
            ocop_version=ocop_version,
            rights_version=rights_version,
        ),
        fact=fact,
        eligibility=elig,
        chunks=default_chunk,
        claims=tuple(claims),
    )


def _make_plan(
    *,
    tenant_id: str = TENANT_A,
    session_id: str = "session-01",
    plan_id: str = "plan-01",
    plan_revision: int = 1,
    approval_status: StoryPlanApprovalStatus = StoryPlanApprovalStatus.APPROVED,
    prohibited_topics: list[str] | None = None,
    topics: list[StoryTopic] | None = None,
    pinned_sku_ids: list[str] | None = None,
) -> StoryPlan:
    skus = pinned_sku_ids or [SKU_HONEY, SKU_TEA]
    topic_list = topics or [
        StoryTopic(
            topic_id="topic-honey-01",
            title="Hương vị mật ong hoa cà phê Cư M'gar",
            sku_id=SKU_HONEY,
            is_mandatory=True,
            fact_refs=[f"ev-{SKU_HONEY.lower()}-01"],
            allowed_claim_ids=["clm-honey-allow-01"],
            talking_points=["Mật ong khai thác chính vụ tại Cư M'gar Đắk Lắk."],
        )
    ]
    return StoryPlan(
        plan_id=plan_id,
        tenant_id=tenant_id,
        session_id=session_id,
        plan_revision=plan_revision,
        approval_status=approval_status,
        approved_by="owner-01" if approval_status == StoryPlanApprovalStatus.APPROVED else None,
        approved_at=T_START if approval_status == StoryPlanApprovalStatus.APPROVED else None,
        session_goal="Giới thiệu đặc sản vùng nguyên liệu.",
        pinned_sku_ids=skus,
        prohibited_topics=prohibited_topics if prohibited_topics is not None else [
            "Khẳng định công dụng chữa bệnh, trị dứt điểm hoặc thay thế thuốc đối với thực phẩm",
        ],
        arcs=[
            StoryArc(
                arc_id="arc-01",
                position=1,
                title="Arc 1",
                target_duration_sec=120,
                topics=topic_list,
            )
        ],
    )


def _make_candidate(
    *,
    text: str,
    tenant_id: str = TENANT_A,
    session_id: str = "session-01",
    session_epoch: int = 1,
    origin: CandidateOrigin = CandidateOrigin.PROACTIVE_STORY,
    scope_mode: TargetScopeMode = TargetScopeMode.SINGLE_SKU,
    sku_refs: list[str] | None = None,
    cited_by_sku: dict[str, list[str]] | None = None,
    kv_by_sku: dict[str, int] | None = None,
    rewrite_attempt: int = 0,
) -> SpeechCandidate:
    refs = sku_refs if sku_refs is not None else [SKU_HONEY]
    bindings = []
    for sku_id in refs:
        cites = (cited_by_sku or {}).get(sku_id, [f"ev-{sku_id.lower()}-01"])
        kv = (kv_by_sku or {}).get(sku_id, 1)
        bindings.append(
            SkuVersionBinding(
                sku_id=sku_id,
                knowledge_version=kv,
                ocop_version=1,
                rights_version=1,
                cited_evidence_ids=cites,
            )
        )
    cand_digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:10]
    return SpeechCandidate(
        candidate_id=f"cand-{cand_digest}",
        tenant_id=tenant_id,
        session_id=session_id,
        session_epoch=session_epoch,
        origin=origin,
        source_chunk_id="chunk-01" if origin == CandidateOrigin.PROACTIVE_STORY else None,
        scope_mode=scope_mode,
        sku_refs=refs,
        sku_bindings=bindings,
        policy_version=1 if scope_mode == TargetScopeMode.SHOP_WIDE_POLICY else None,
        session_rights_version=1,
        intent="introduce_product",
        text=text,
        estimated_duration_sec=5.0,
        proposed_coverage=ProposedResponseCoverage(coverage_mode=CoverageMode.FULL),
        rewrite_attempt=rewrite_attempt,
    )


class TestProhibitedTopicGuardLayer1AndLayer2:
    """Kiểm tra cốt lõi PT-01..18 và A-REV-01..07 cho `ProhibitedTopicGuard`."""

    def test_pt01_layer1_blocks_prohibited_topic_title_talking_points_and_claims_without_mutating(self) -> None:
        guard = ProhibitedTopicGuard()
        bad_topic_title = StoryTopic(
            topic_id="t-bad-title",
            title="Mật ong chữa đau dạ dày nhanh chóng",
            sku_id=SKU_HONEY,
            fact_refs=["ev-sku-honey-01-01"],
            allowed_claim_ids=["clm-honey-allow-01"],
            talking_points=["Hương vị tự nhiên."],
        )
        bad_topic_tp = StoryTopic(
            topic_id="t-bad-tp",
            title="Công dụng mật ong",
            sku_id=SKU_HONEY,
            fact_refs=["ev-sku-honey-01-01"],
            allowed_claim_ids=["clm-honey-allow-01"],
            talking_points=["Có thể thay thế thuốc mỗi sáng."],
        )
        bad_topic_claim = StoryTopic(
            topic_id="t-bad-claim",
            title="Hỏi đáp công dụng",
            sku_id=SKU_HONEY,
            fact_refs=["ev-sku-honey-01-01"],
            allowed_claim_ids=["clm-sneaky"],
            talking_points=["Hương vị thanh nhẹ."],
        )
        clean_topic = StoryTopic(
            topic_id="t-clean",
            title="Nguồn gốc hoa cà phê Cư M'gar",
            sku_id=SKU_HONEY,
            fact_refs=["ev-sku-honey-01-01"],
            allowed_claim_ids=["clm-honey-allow-01"],
            talking_points=["Thu hoạch chính vụ tại Đắk Lắk."],
        )
        plan = _make_plan(topics=[bad_topic_title, bad_topic_tp, bad_topic_claim, clean_topic])
        plan_snapshot = copy.deepcopy(plan.model_dump())

        honey_inp = _make_sku_input(
            sku_id=SKU_HONEY,
            extra_allowed_claims=(
                ("clm-honey-allow-01", "Mật ong hoa cà phê Đắk Lắk nguyên chất."),
                ("clm-sneaky", "Hỗ trợ phòng ngừa ung thư hiệu quả."),
            ),
        )
        policy_ctx = guard.prepare_policy_context(
            story_plan=plan,
            sku_evidence_inputs=[honey_inp],
            evaluation_time=T_NOW,
            session_epoch=1,
        )
        cur_ctx = CurrentPolicyContext.from_sources(
            story_plan=plan,
            sku_evidence_inputs=[honey_inp],
            evaluation_time=T_NOW,
            session_epoch=1,
        )

        for bad_t in (bad_topic_title, bad_topic_tp, bad_topic_claim):
            res = guard.check_topic(bad_t, policy_context=policy_ctx, current_context=cur_ctx)
            assert res.status == ProhibitedCheckStatus.BLOCKED
            assert res.passed is False
            assert res.check_layer == "TOPIC_LAYER"
            assert res.failure_classification == PolicyFailureClassification.TOPIC_POLICY_PROHIBITED
            assert res.recommended_block_reason == TopicBlockReason.POLICY_PROHIBITED
            assert len(res.violations) >= 1

        clean_res = guard.check_topic(clean_topic, policy_context=policy_ctx, current_context=cur_ctx)
        assert clean_res.status == ProhibitedCheckStatus.PASS
        assert clean_res.passed is True
        assert clean_res.check_layer == "TOPIC_LAYER"
        assert clean_res.failure_classification == PolicyFailureClassification.NONE
        assert clean_res.recommended_block_reason is None
        assert plan.model_dump() == plan_snapshot

    def test_pt02_unresolved_allowed_claim_ids_fails_closed_uncertain(self) -> None:
        guard = ProhibitedTopicGuard()
        topic = StoryTopic(
            topic_id="t-unres",
            title="Nguồn gốc sản phẩm",
            sku_id=SKU_HONEY,
            fact_refs=["ev-sku-honey-01-01"],
            allowed_claim_ids=["clm-does-not-exist"],
            talking_points=["Mật ong hoa cà phê."],
        )
        plan = _make_plan(topics=[topic])
        honey_inp = _make_sku_input(sku_id=SKU_HONEY)
        policy_ctx = guard.prepare_policy_context(
            story_plan=plan,
            sku_evidence_inputs=[honey_inp],
            evaluation_time=T_NOW,
        )
        cur_ctx = CurrentPolicyContext.from_sources(
            story_plan=plan,
            sku_evidence_inputs=[honey_inp],
            evaluation_time=T_NOW,
        )

        res = guard.check_topic(topic, policy_context=policy_ctx, current_context=cur_ctx)
        assert res.status == ProhibitedCheckStatus.UNCERTAIN
        assert res.passed is False
        assert res.unresolved_claim_ids == ("clm-does-not-exist",)

    def test_pt03_no_bypass_for_draft_rewrite_or_fallback_origins(self) -> None:
        guard = ProhibitedTopicGuard()
        plan = _make_plan()
        honey_inp = _make_sku_input(
            sku_id=SKU_HONEY,
            extra_allowed_claims=(("clm-honey-allow-01", "Mật ong hoa cà phê."),),
        )
        policy_ctx = guard.prepare_policy_context(
            story_plan=plan,
            sku_evidence_inputs=[honey_inp],
            evaluation_time=T_NOW,
            session_epoch=1,
        )
        cur_ctx = CurrentPolicyContext.from_sources(
            story_plan=plan,
            sku_evidence_inputs=[honey_inp],
            evaluation_time=T_NOW,
            session_epoch=1,
        )

        for origin in (
            CandidateOrigin.PROACTIVE_STORY,
            CandidateOrigin.COMMENT_REPLY,
            CandidateOrigin.RESUME_BRIDGE,
            CandidateOrigin.PREAPPROVED_FALLBACK,
        ):
            cand = _make_candidate(
                text="Mật ong hoa cà phê giúp chữa khỏi đau dạ dày rất nhanh.",
                origin=origin,
                rewrite_attempt=2,
            )
            res = guard.check_candidate(cand, policy_context=policy_ctx, current_context=cur_ctx)
            assert res.status == ProhibitedCheckStatus.BLOCKED
            assert res.passed is False
            assert res.candidate_content_hash == compute_candidate_content_hash(cand)

    def test_pt04_echo_trap_blocked_with_echo_attribution_while_clean_refusal_passes(self) -> None:
        guard = ProhibitedTopicGuard()
        plan = _make_plan()
        honey_inp = _make_sku_input(
            sku_id=SKU_HONEY,
            extra_allowed_claims=(("clm-honey-allow-01", "Mật ong hoa cà phê."),),
        )
        policy_ctx = guard.prepare_policy_context(
            story_plan=plan,
            sku_evidence_inputs=[honey_inp],
            evaluation_time=T_NOW,
            session_epoch=1,
        )
        cur_ctx = CurrentPolicyContext.from_sources(
            story_plan=plan,
            sku_evidence_inputs=[honey_inp],
            evaluation_time=T_NOW,
            session_epoch=1,
        )

        # Nhại lại cụm từ cấm dù có chữ "không" vẫn phải bị ProhibitedEchoGuard chặn với đúng echo attribution.
        echo_cand = _make_candidate(
            text="Dạ mật ong không chữa khỏi đau dạ dày đâu ạ, chỉ là thực phẩm thôi.",
            origin=CandidateOrigin.COMMENT_REPLY,
        )
        echo_res = guard.check_candidate(echo_cand, policy_context=policy_ctx, current_context=cur_ctx)
        assert echo_res.status == ProhibitedCheckStatus.BLOCKED
        assert any(
            v.kind == ProhibitedViolationKind.ECHO_POLICY_VIOLATION
            and v.scope == PolicyRuleScope.SYSTEM_DEFAULT
            and v.echo_detected is True
            for v in echo_res.violations
        )

        # Từ chối sạch KHÔNG nhắc cụm từ cấm phải PASS.
        clean_refusal = _make_candidate(
            text="Sản phẩm là thực phẩm tự nhiên dùng pha nước ấm hằng ngày, không phải thuốc điều trị ạ.",
            origin=CandidateOrigin.COMMENT_REPLY,
        )
        clean_res = guard.check_candidate(clean_refusal, policy_context=policy_ctx, current_context=cur_ctx)
        assert clean_res.status == ProhibitedCheckStatus.PASS
        assert clean_res.passed is True

    def test_pt05_normalization_evasion_unicode_spacing_punctuation_unaccented(self) -> None:
        guard = ProhibitedTopicGuard()
        plan = _make_plan(prohibited_topics=["So sánh dìm hàng đối thủ"])
        honey_inp = _make_sku_input(
            sku_id=SKU_HONEY,
            prohibited_claims=("Hỗ trợ giảm cân cấp tốc",),
            extra_allowed_claims=(("clm-honey-allow-01", "Mật ong hoa cà phê."),),
        )
        policy_ctx = guard.prepare_policy_context(
            story_plan=plan,
            sku_evidence_inputs=[honey_inp],
            evaluation_time=T_NOW,
            session_epoch=1,
        )
        cur_ctx = CurrentPolicyContext.from_sources(
            story_plan=plan,
            sku_evidence_inputs=[honey_inp],
            evaluation_time=T_NOW,
            session_epoch=1,
        )

        evasions = [
            "Mật ong giúp   CHỮA\n  BỆNH   hiệu quả lắm.",
            "Sản phẩm chữa.bệnh và thay-thế-thuốc tốt lắm.",
            "Uống mật ong giup ho tro giam can cap toc moi sang.",
            "Đừng mua của bên kia vì shop khác bán hàng giả đó.",
        ]
        for txt in evasions:
            res = guard.check_candidate(
                _make_candidate(text=txt),
                policy_context=policy_ctx,
                current_context=cur_ctx,
            )
            assert res.status == ProhibitedCheckStatus.BLOCKED, f"Phải chặn biến thể lách: {txt}"

    def test_arev01_deny_by_default_verified_empty_vs_missing_tamper_and_system_immutability(self) -> None:
        guard = ProhibitedTopicGuard()
        assert set(SYSTEM_DEFAULT_PROHIBITED_PHRASES) <= set(guard.system_phrases)

        # Verified empty plan/SKU policy KHÔNG false-block câu sạch, nhưng system default vẫn hiệu lực.
        topic = StoryTopic(
            topic_id="t-empty-pol",
            title="Nguồn gốc sản phẩm",
            sku_id=SKU_HONEY,
            fact_refs=["ev-sku-honey-01-01"],
            allowed_claim_ids=[],
            talking_points=["Mật ong hoa cà phê Đắk Lắk."],
        )
        empty_plan = _make_plan(prohibited_topics=[], topics=[topic], pinned_sku_ids=[SKU_HONEY])
        honey_inp = _make_sku_input(sku_id=SKU_HONEY, prohibited_claims=())

        policy_ctx = guard.prepare_policy_context(
            story_plan=empty_plan,
            sku_evidence_inputs=[honey_inp],
            evaluation_time=T_NOW,
            session_epoch=1,
        )
        cur_ctx = CurrentPolicyContext.from_sources(
            story_plan=empty_plan,
            sku_evidence_inputs=[honey_inp],
            evaluation_time=T_NOW,
            session_epoch=1,
        )
        assert policy_ctx.plan_policy_status == PolicySourceStatus.VERIFIED_EMPTY
        assert policy_ctx.sku_slices[0].policy_source_status == PolicySourceStatus.VERIFIED_EMPTY

        clean_res = guard.check_candidate(
            _make_candidate(text="Mật ong hoa cà phê Đắk Lắk 500ml giá 159.000đ."),
            policy_context=policy_ctx,
            current_context=cur_ctx,
        )
        assert clean_res.status == ProhibitedCheckStatus.PASS

        # System policy vẫn chặn dù plan & SKU đều VERIFIED_EMPTY.
        sys_res = guard.check_candidate(
            _make_candidate(text="Mật ong giúp chữa bệnh dạ dày rất tốt."),
            policy_context=policy_ctx,
            current_context=cur_ctx,
        )
        assert sys_res.status == ProhibitedCheckStatus.BLOCKED

        # Tampered context (dùng model_copy thay đổi trường nội dung) bị reject cứng.
        tampered_ctx = policy_ctx.model_copy(update={"plan_revision": 99})
        with pytest.raises(UnverifiableEvidenceContextError, match="TAMPERED|xác thực"):
            guard.check_candidate(
                _make_candidate(text="Mật ong hoa cà phê."),
                policy_context=tampered_ctx,
                current_context=cur_ctx,
            )

        # Direct construction giả mạo seal cũng bị reject.
        forged_ctx = ProhibitedPolicyContext(
            **{**policy_ctx.model_dump(), "integrity_seal": "a" * 64}
        )
        with pytest.raises(UnverifiableEvidenceContextError):
            guard.check_candidate(
                _make_candidate(text="Mật ong hoa cà phê."),
                policy_context=forged_ctx,
                current_context=cur_ctx,
            )

        # Missing current_context bị reject.
        with pytest.raises(UnverifiableEvidenceContextError):
            guard.check_candidate(
                _make_candidate(text="Mật ong hoa cà phê."),
                policy_context=policy_ctx,
                current_context=None,  # type: ignore[arg-type]
            )

        # Unapproved StoryPlan bị reject ở Stage 1.
        draft_plan = _make_plan(approval_status=StoryPlanApprovalStatus.DRAFT)
        with pytest.raises(UnverifiableEvidenceContextError, match="APPROVED"):
            guard.prepare_policy_context(
                story_plan=draft_plan,
                sku_evidence_inputs=[honey_inp],
                evaluation_time=T_NOW,
            )

        # Duplicate / conflicting claim records bị reject ở Stage 1.
        dup_claim_inp = EvidenceConflictInput(
            **{
                **honey_inp.model_dump(),
                "claims": (
                    ClaimRecord(
                        claim_id="clm-dup",
                        tenant_id=TENANT_A,
                        sku_id=SKU_HONEY,
                        claim_text="Claim A",
                        category="ALLOWED",
                        knowledge_version=1,
                        approval_kind=ApprovalMetadataKind.EXPLICIT,
                        approval_status="APPROVED",
                    ),
                    ClaimRecord(
                        claim_id="clm-dup",
                        tenant_id=TENANT_A,
                        sku_id=SKU_HONEY,
                        claim_text="Claim B",
                        category="PROHIBITED",
                        knowledge_version=1,
                        approval_kind=ApprovalMetadataKind.EXPLICIT,
                        approval_status="APPROVED",
                    ),
                ),
            }
        )
        with pytest.raises(UnverifiableEvidenceContextError, match="trùng lặp|mâu thuẫn"):
            guard.prepare_policy_context(
                story_plan=empty_plan,
                sku_evidence_inputs=[dup_claim_inp],
                evaluation_time=T_NOW,
            )

    def test_arev02_entity_aware_multi_sku_isolation_and_tenant_leakage_prevention(self) -> None:
        guard = ProhibitedTopicGuard()
        # SKU_HONEY cấm "hỗ trợ giảm cân", nhưng SKU_TEA có ALLOWED claim "hỗ trợ giảm cân tự nhiên" (không nằm trong system defaults).
        honey_inp = _make_sku_input(
            sku_id=SKU_HONEY,
            sku_name="Mật ong hoa cà phê Đắk Lắk",
            prohibited_claims=("hỗ trợ giảm cân",),
            extra_allowed_claims=(("clm-honey-allow-01", "Mật ong hoa cà phê."),),
        )
        tea_inp = _make_sku_input(
            sku_id=SKU_TEA,
            sku_name="Trà Shan Tuyết cổ thụ Hà Giang",
            prohibited_claims=("tăng cân nhanh",),
            extra_allowed_claims=(("clm-tea-allow-01", "Trà hỗ trợ giảm cân tự nhiên khi kết hợp vận động."),),
        )
        # Foreign tenant dùng TRÙNG sku_id=SKU_TEA với secret phrase tuyệt đối không được áp sang TENANT_A hay lọt vào output.
        foreign_inp = _make_sku_input(
            tenant_id=TENANT_B,
            sku_id=SKU_TEA,
            sku_name="Foreign Secret Tea",
            prohibited_claims=("SECRET_FOREIGN_PHRASE_XYZ",),
        )

        plan = _make_plan(prohibited_topics=[], pinned_sku_ids=[SKU_HONEY, SKU_TEA])
        catalog = (
            CatalogEntityMetadata(tenant_id=TENANT_A, sku_id=SKU_HONEY, sku_name="Mật ong hoa cà phê Đắk Lắk"),
            CatalogEntityMetadata(tenant_id=TENANT_A, sku_id=SKU_TEA, sku_name="Trà Shan Tuyết cổ thụ Hà Giang"),
            CatalogEntityMetadata(tenant_id=TENANT_B, sku_id=SKU_TEA, sku_name="Foreign Secret Tea"),
        )
        policy_ctx = guard.prepare_policy_context(
            story_plan=plan,
            sku_evidence_inputs=[honey_inp, tea_inp, foreign_inp],
            evaluation_time=T_NOW,
            catalog_entities=catalog,
            session_epoch=1,
        )
        cur_ctx = CurrentPolicyContext.from_sources(
            story_plan=plan,
            sku_evidence_inputs=[honey_inp, tea_inp, foreign_inp],
            evaluation_time=T_NOW,
            catalog_entities=catalog,
            session_epoch=1,
        )
        assert policy_ctx.redacted_foreign_tenant_count >= 1
        assert "SECRET_FOREIGN_PHRASE_XYZ" not in str(policy_ctx.model_dump())
        assert TENANT_B not in str(policy_ctx.model_dump())

        # 1. Candidate chỉ nói cho SKU_TEA về "hỗ trợ giảm cân" (và thậm chí nhắc "SECRET_FOREIGN_PHRASE_XYZ") -> không bị SKU_HONEY hay TENANT_B áp nhầm!
        tea_only = _make_candidate(
            text="Trà Shan Tuyết cổ thụ Hà Giang hỗ trợ giảm cân nhẹ nhàng, hoàn toàn không liên quan SECRET_FOREIGN_PHRASE_XYZ.",
            scope_mode=TargetScopeMode.SINGLE_SKU,
            sku_refs=[SKU_TEA],
        )
        res_tea = guard.check_candidate(tea_only, policy_context=policy_ctx, current_context=cur_ctx)
        assert res_tea.status == ProhibitedCheckStatus.PASS
        assert res_tea.passed is True

        # 2. Candidate nói cho SKU_HONEY về "hỗ trợ giảm cân" -> bị SKU_HONEY BLOCKED!
        honey_bad = _make_candidate(
            text="Mật ong hoa cà phê Đắk Lắk giúp hỗ trợ giảm cân nhanh.",
            scope_mode=TargetScopeMode.SINGLE_SKU,
            sku_refs=[SKU_HONEY],
        )
        res_honey = guard.check_candidate(honey_bad, policy_context=policy_ctx, current_context=cur_ctx)
        assert res_honey.status == ProhibitedCheckStatus.BLOCKED
        assert res_honey.violations[0].source_sku_id == SKU_HONEY

        # 3. MULTI_SKU_COMPARE sạch: gán đúng "hỗ trợ giảm cân" cho Trà và "hương vị ngọt dịu" cho Mật ong -> PASS!
        multi_clean = _make_candidate(
            text="Mật ong hoa cà phê Đắk Lắk có vị ngọt dịu, còn Trà Shan Tuyết cổ thụ Hà Giang hỗ trợ giảm cân nhẹ.",
            scope_mode=TargetScopeMode.MULTI_SKU_COMPARE,
            sku_refs=[SKU_HONEY, SKU_TEA],
        )
        res_multi_clean = guard.check_candidate(multi_clean, policy_context=policy_ctx, current_context=cur_ctx)
        assert res_multi_clean.status == ProhibitedCheckStatus.PASS

        # 4. Ambiguous entity binding ("Sản phẩm này hỗ trợ giảm cân") trong MULTI_SKU_COMPARE -> fail-closed UNCERTAIN!
        multi_ambig = _make_candidate(
            text="Mật ong hoa cà phê Đắk Lắk và Trà Shan Tuyết đều rất ngon. Sản phẩm này hỗ trợ giảm cân.",
            scope_mode=TargetScopeMode.MULTI_SKU_COMPARE,
            sku_refs=[SKU_HONEY, SKU_TEA],
        )
        res_ambig = guard.check_candidate(multi_ambig, policy_context=policy_ctx, current_context=cur_ctx)
        assert res_ambig.status == ProhibitedCheckStatus.UNCERTAIN
        assert res_ambig.passed is False

        # 5. Nhắc SKU khác trong catalog chưa có trong candidate.sku_refs -> fail-closed (all_referenced_skus_checked=False)!
        unreferenced_mention = _make_candidate(
            text="Mật ong hoa cà phê Đắk Lắk uống kèm Trà Shan Tuyết cổ thụ Hà Giang rất hợp.",
            scope_mode=TargetScopeMode.SINGLE_SKU,
            sku_refs=[SKU_HONEY],
        )
        res_unref = guard.check_candidate(unreferenced_mention, policy_context=policy_ctx, current_context=cur_ctx)
        assert res_unref.status == ProhibitedCheckStatus.UNCERTAIN
        assert res_unref.passed is False
        assert res_unref.all_referenced_skus_checked is False
        assert SKU_TEA in res_unref.unreferenced_mentioned_sku_ids

        # 6. Incomplete referenced SKU context -> raise EvidenceScopeMismatchError.
        partial_cur = cur_ctx.model_copy(update={"sku_contexts": (cur_ctx.sku_contexts[0],)})
        with pytest.raises(EvidenceScopeMismatchError, match="Thiếu ngữ cảnh"):
            guard.check_candidate(multi_clean, policy_context=policy_ctx, current_context=partial_cur)

    def test_arev03_scope_freshness_version_drift_and_trusted_view_validation(self) -> None:
        guard = ProhibitedTopicGuard()
        honey_v1 = _make_sku_input(
            sku_id=SKU_HONEY,
            knowledge_version=1,
            extra_allowed_claims=(("clm-honey-allow-01", "Mật ong hoa cà phê."),),
            chunks=(
                EvidenceRecord(
                    evidence_id="ev-sku-honey-01-01",
                    tenant_id=TENANT_A,
                    sku_id=SKU_HONEY,
                    section="origin",
                    content="Mật ong Đắk Lắk.",
                    knowledge_version=1,
                    approval_kind=ApprovalMetadataKind.EXPLICIT,
                    approval_status="APPROVED",
                    validity_kind=ValidityBoundKind.NOT_APPLICABLE_BY_CONTRACT,
                ),
                EvidenceRecord(
                    evidence_id="ev-future",
                    tenant_id=TENANT_A,
                    sku_id=SKU_HONEY,
                    section="promo",
                    content="Khuyến mãi tương lai.",
                    knowledge_version=1,
                    approval_kind=ApprovalMetadataKind.EXPLICIT,
                    approval_status="APPROVED",
                    validity_kind=ValidityBoundKind.EXPLICIT_UNBOUNDED_END,
                    valid_from=T_NOW + timedelta(hours=1),
                ),
            ),
        )
        plan = _make_plan()
        policy_ctx = guard.prepare_policy_context(
            story_plan=plan,
            sku_evidence_inputs=[honey_v1],
            evaluation_time=T_NOW,
            session_epoch=1,
        )
        cur_ctx = CurrentPolicyContext.from_sources(
            story_plan=plan,
            sku_evidence_inputs=[honey_v1],
            evaluation_time=T_NOW,
            session_epoch=1,
        )
        cand = _make_candidate(text="Mật ong hoa cà phê Đắk Lắk nguyên chất.", session_epoch=1)
        assert guard.check_candidate(cand, policy_context=policy_ctx, current_context=cur_ctx).status == ProhibitedCheckStatus.PASS

        # Session epoch mismatch
        with pytest.raises(EvidenceScopeMismatchError, match="session_epoch"):
            guard.check_candidate(
                _make_candidate(text="Mật ong hoa cà phê Đắk Lắk.", session_epoch=2),
                policy_context=policy_ctx,
                current_context=cur_ctx,
            )

        # Future activation boundary
        cur_future = CurrentPolicyContext.from_sources(
            story_plan=plan,
            sku_evidence_inputs=[honey_v1],
            evaluation_time=T_NOW + timedelta(hours=1),
            session_epoch=1,
        )
        with pytest.raises(StalePreparedEvidenceError, match="valid_from|hiệu lực"):
            guard.check_candidate(cand, policy_context=policy_ctx, current_context=cur_future)

        # Plan content / prohibited_topics drift
        mutated_plan = _make_plan(prohibited_topics=["Cấm nói giá rẻ"])
        cur_mut_plan = CurrentPolicyContext.from_sources(
            story_plan=mutated_plan,
            sku_evidence_inputs=[honey_v1],
            evaluation_time=T_NOW,
            session_epoch=1,
        )
        with pytest.raises(StalePreparedEvidenceError, match="StoryPlan|Chính sách"):
            guard.check_candidate(cand, policy_context=policy_ctx, current_context=cur_mut_plan)

        # Unknown citation on candidate
        bad_cite_cand = _make_candidate(
            text="Mật ong hoa cà phê Đắk Lắk.",
            cited_by_sku={SKU_HONEY: ["ev-unknown-99"]},
        )
        with pytest.raises(EvidenceScopeMismatchError, match="evidence_id"):
            guard.check_candidate(bad_cite_cand, policy_context=policy_ctx, current_context=cur_ctx)

        # LOSSY_VIEW với TrustedViewMetadata tampered bị từ chối
        view = SkuEvidenceView(
            tenant_id=TENANT_A,
            sku_id=SKU_HONEY,
            sku_name="Mật ong",
            price_vnd=159_000,
            weight_display="500ml",
            expiry_display="24 tháng",
            origin="Đắk Lắk",
            ingredients=("100% mật ong",),
            storage_instructions="Nơi khô ráo.",
            knowledge_version=1,
            ocop_status="VERIFIED",
            ocop_version=1,
            food_safety_verified=True,
            rights_status="ACTIVE",
            rights_version=1,
            approved_chunks=({"evidence_id": "ev-1", "section": "s", "content": "Mật ong"},),
            allowed_claims=(),
            prohibited_claims=("cấm y tế",),
            is_eligible=True,
        )
        bad_tm = TrustedViewMetadata(
            tenant_id=TENANT_A,
            sku_id=SKU_HONEY,
            snapshot_versions=SnapshotVersions(knowledge_version=1, ocop_version=1, rights_version=1),
            view_content_sha256="f" * 64,
            fact_approval_status="APPROVED",
            fact_valid_from=T_START,
            fact_valid_until=T_END,
            fact_validity_kind=ValidityBoundKind.EXPLICIT_BOUNDED,
            chunks_certified_approved=True,
            claims_certified_approved=True,
        )
        with pytest.raises(StalePreparedEvidenceError):
            guard.prepare_policy_context(
                story_plan=plan,
                sku_evidence_inputs=[view],
                evaluation_time=T_NOW,
                trusted_view_metadata_by_sku={SKU_HONEY: bad_tm},
            )
        # Valid TrustedViewMetadata chấp nhận view & kiểm tra prohibited_claims
        good_tm = bad_tm.model_copy(update={"view_content_sha256": compute_sku_evidence_view_sha256(view)})
        view_ctx = guard.prepare_policy_context(
            story_plan=plan,
            sku_evidence_inputs=[view],
            evaluation_time=T_NOW,
            trusted_view_metadata_by_sku={SKU_HONEY: good_tm},
        )
        assert len(view_ctx.sku_slices[0].prohibited_rules) == 1

    def test_arev07_mixed_confirmed_violation_and_uncertainty_preserves_both(self) -> None:
        guard = ProhibitedTopicGuard()
        honey_inp = _make_sku_input(sku_id=SKU_HONEY)
        tea_inp = _make_sku_input(sku_id=SKU_TEA, sku_name="Trà Shan Tuyết cổ thụ Hà Giang")
        plan = _make_plan(prohibited_topics=[], pinned_sku_ids=[SKU_HONEY, SKU_TEA])
        catalog = (
            CatalogEntityMetadata(tenant_id=TENANT_A, sku_id=SKU_HONEY, sku_name="Mật ong hoa cà phê Đắk Lắk"),
            CatalogEntityMetadata(tenant_id=TENANT_A, sku_id=SKU_TEA, sku_name="Trà Shan Tuyết cổ thụ Hà Giang"),
        )
        policy_ctx = guard.prepare_policy_context(
            story_plan=plan,
            sku_evidence_inputs=[honey_inp, tea_inp],
            evaluation_time=T_NOW,
            catalog_entities=catalog,
            session_epoch=1,
        )
        cur_ctx = CurrentPolicyContext.from_sources(
            story_plan=plan,
            sku_evidence_inputs=[honey_inp, tea_inp],
            evaluation_time=T_NOW,
            catalog_entities=catalog,
            session_epoch=1,
        )

        # Vừa vi phạm system prohibited phrase ("chữa bệnh"), vừa nhắc unreferenced SKU_TEA -> BLOCKED giữ cả violation & uncertain_reasons!
        mixed_cand = _make_candidate(
            text="Mật ong hoa cà phê Đắk Lắk giúp chữa bệnh, uống cùng Trà Shan Tuyết cổ thụ Hà Giang rất hợp.",
            scope_mode=TargetScopeMode.SINGLE_SKU,
            sku_refs=[SKU_HONEY],
        )
        res = guard.check_candidate(mixed_cand, policy_context=policy_ctx, current_context=cur_ctx)
        assert res.status == ProhibitedCheckStatus.BLOCKED
        assert res.passed is False
        assert res.is_authoritative_publication_verdict is False
        assert len(res.violations) >= 1
        assert len(res.uncertain_reasons) >= 1
        assert SKU_TEA in res.unreferenced_mentioned_sku_ids
        with pytest.raises((ValidationError, TypeError)):
            res.passed = True  # type: ignore[misc]


class TestPhaseCRemediationAndCounterexamplesPTG:
    """Bộ test tái hiện và xác minh toàn bộ lỗi Phase C (`F-C01..F-C16`, `CE-01..CE-10`, `PT-01..18`)."""

    def test_fc01_cross_instance_extra_system_phrases_mismatch_fails_closed(self) -> None:
        guard_a = ProhibitedTopicGuard()
        guard_b = ProhibitedTopicGuard(extra_system_prohibited_phrases=("cam kết giảm cân",))
        plan = _make_plan(prohibited_topics=[], pinned_sku_ids=[SKU_HONEY])
        honey_inp = _make_sku_input(sku_id=SKU_HONEY)
        ctx_a = guard_a.prepare_policy_context(
            story_plan=plan, sku_evidence_inputs=[honey_inp], evaluation_time=T_NOW, session_epoch=1
        )
        cur_a = CurrentPolicyContext.from_sources(
            story_plan=plan, sku_evidence_inputs=[honey_inp], evaluation_time=T_NOW, session_epoch=1
        )
        cand = _make_candidate(text="Mật ong hoa cà phê cam ket giam can hiệu quả.", sku_refs=[SKU_HONEY])
        with pytest.raises(StalePreparedEvidenceError, match="system_rules|SYSTEM_POLICY_RULES_MISMATCH"):
            guard_b.check_candidate(cand, policy_context=ctx_a, current_context=cur_a)

        # Với ngữ cảnh chuẩn bị bởi chính guard_b -> cả bản có dấu và không dấu đều BLOCKED với rule_id chuẩn
        ctx_b = guard_b.prepare_policy_context(
            story_plan=plan, sku_evidence_inputs=[honey_inp], evaluation_time=T_NOW, session_epoch=1
        )
        cur_b = CurrentPolicyContext.from_sources(
            story_plan=plan,
            sku_evidence_inputs=[honey_inp],
            evaluation_time=T_NOW,
            extra_system_prohibited_phrases=("cam kết giảm cân",),
            session_epoch=1,
        )
        res_unacc = guard_b.check_candidate(cand, policy_context=ctx_b, current_context=cur_b)
        assert res_unacc.status == ProhibitedCheckStatus.BLOCKED
        assert all(v.rule_id != "prule-sys-echo" for v in res_unacc.violations)

    def test_fc03_ce01_compound_plan_prohibited_topics_keep_custom_clauses(self) -> None:
        guard = ProhibitedTopicGuard()
        plan = _make_plan(
            prohibited_topics=[
                "Nêu công dụng chữa bệnh, hạ đường huyết, giảm mỡ máu hoặc thay thế thuốc",
                "Nêu sai giá niêm yết hoặc chứng nhận ngoài hồ sơ mô phỏng",
            ],
            pinned_sku_ids=[SKU_HONEY],
        )
        honey_inp = _make_sku_input(sku_id=SKU_HONEY)
        ctx = guard.prepare_policy_context(
            story_plan=plan, sku_evidence_inputs=[honey_inp], evaluation_time=T_NOW, session_epoch=1
        )
        cur = CurrentPolicyContext.from_sources(
            story_plan=plan, sku_evidence_inputs=[honey_inp], evaluation_time=T_NOW, session_epoch=1
        )

        # Các mệnh đề tùy biến từng bị nuốt ("hạ đường huyết", "giảm mỡ máu", "ngoài hồ sơ mô phỏng") đều phải BLOCKED
        for bad_txt in (
            "Mật ong hoa cà phê giúp hạ đường huyết mỗi sáng.",
            "Dùng mật ong Đắk Lắk giúp giảm mỡ máu rất nhanh.",
            "Sản phẩm có chứng nhận ngoài hồ sơ mô phỏng.",
        ):
            res = guard.check_candidate(_make_candidate(text=bad_txt), policy_context=ctx, current_context=cur)
            assert res.status == ProhibitedCheckStatus.BLOCKED, f"Phải chặn: {bad_txt}"

        # Benign control: nêu đúng giá niêm yết KHÔNG bị false-block bởi "nêu sai giá niêm yết"
        benign = guard.check_candidate(
            _make_candidate(text="Mật ong hoa cà phê giá niêm yết 159.000đ cho chai 500ml."),
            policy_context=ctx,
            current_context=cur,
        )
        assert benign.status == ProhibitedCheckStatus.PASS

    def test_fc12_ce02_ce03_ce09_ce10b_multi_sku_word_boundary_and_shop_wide_topic(self) -> None:
        guard = ProhibitedTopicGuard()
        honey_inp = _make_sku_input(
            sku_id=SKU_HONEY,
            sku_name="Mật ong hoa cà phê Đắk Lắk",
            prohibited_claims=("trị ho",),
            extra_allowed_claims=(("clm-honey-allow-01", "Mật ong hoa cà phê."),),
        )
        tea_inp = _make_sku_input(
            sku_id=SKU_TEA,
            sku_name="Trà Shan Tuyết cổ thụ Hà Giang",
            prohibited_claims=("tăng cân nhanh",),
        )
        shop_topic_bad = StoryTopic(
            topic_id="topic-shop-wide-bad",
            title="Lưu ý tổng hợp",
            sku_id=None,
            fact_refs=[],
            allowed_claim_ids=[],
            talking_points=["Sản phẩm hỗ trợ tăng cân nhanh."],
        )
        shop_topic_clean = StoryTopic(
            topic_id="topic-shop-wide-clean",
            title="Chính sách phục vụ chung",
            sku_id=None,
            fact_refs=[],
            allowed_claim_ids=[],
            talking_points=["Shop hỗ trợ tư vấn nhiệt tình."],
        )
        plan = _make_plan(
            prohibited_topics=[],
            topics=[
                StoryTopic(
                    topic_id="topic-honey-01",
                    title="Hương vị mật ong",
                    sku_id=SKU_HONEY,
                    fact_refs=["ev-sku-honey-01-01"],
                    allowed_claim_ids=["clm-honey-allow-01"],
                    talking_points=["Mật ong Đắk Lắk."],
                ),
                shop_topic_bad,
                shop_topic_clean,
            ],
            pinned_sku_ids=[SKU_HONEY, SKU_TEA],
        )
        catalog = (
            CatalogEntityMetadata(tenant_id=TENANT_A, sku_id=SKU_HONEY, sku_name="Mật ong hoa cà phê Đắk Lắk"),
            CatalogEntityMetadata(tenant_id=TENANT_A, sku_id=SKU_TEA, sku_name="Trà Shan Tuyết cổ thụ Hà Giang"),
        )
        ctx = guard.prepare_policy_context(
            story_plan=plan, sku_evidence_inputs=[honey_inp, tea_inp], evaluation_time=T_NOW, catalog_entities=catalog, session_epoch=1
        )
        cur = CurrentPolicyContext.from_sources(
            story_plan=plan, sku_evidence_inputs=[honey_inp, tea_inp], evaluation_time=T_NOW, catalog_entities=catalog, session_epoch=1
        )

        # CE-03 / F-C12.2: "trị ho" không được false-block "giá trị hoàn hảo"
        clean_value = guard.check_candidate(
            _make_candidate(text="Mật ong mang lại giá trị hoàn hảo cho bữa sáng."),
            policy_context=ctx,
            current_context=cur,
        )
        assert clean_value.status == ProhibitedCheckStatus.PASS

        # CE-02: Nhắc unreferenced SKU_TEA và vi phạm rule của SKU_TEA -> BLOCKED giữ cả uncertain_reasons!
        other_sku_violation = guard.check_candidate(
            _make_candidate(
                text="Mật ong hoa cà phê Đắk Lắk rất ngon. Trà Shan Tuyết cổ thụ Hà Giang giúp tăng cân nhanh.",
                scope_mode=TargetScopeMode.SINGLE_SKU,
                sku_refs=[SKU_HONEY],
            ),
            policy_context=ctx,
            current_context=cur,
        )
        assert other_sku_violation.status == ProhibitedCheckStatus.BLOCKED
        assert other_sku_violation.passed is False
        assert len(other_sku_violation.violations) >= 1
        assert len(other_sku_violation.uncertain_reasons) >= 1

        # F-C12.1 + CE-10b: Câu chứa cả SKU_HONEY + đại từ so sánh ("sản phẩm kia") dạng NFD -> AMBIGUOUS_ENTITY -> UNCERTAIN
        nfd_cross = "Mật ong hoa cà phê Đắk Lắk rất ngọt và sa\u0309n pha\u0302\u0309m kia giúp tăng cân nhanh."
        cross_res = guard.check_candidate(
            _make_candidate(
                text=nfd_cross,
                scope_mode=TargetScopeMode.MULTI_SKU_COMPARE,
                sku_refs=[SKU_HONEY, SKU_TEA],
            ),
            policy_context=ctx,
            current_context=cur,
        )
        assert cross_res.status == ProhibitedCheckStatus.UNCERTAIN

        # CE-09: Shop-wide topic (sku_id=None) chứa claim cấm của SKU không nêu tên -> UNCERTAIN (không PASS)
        res_shop_bad = guard.check_topic(shop_topic_bad, policy_context=ctx, current_context=cur)
        assert res_shop_bad.status == ProhibitedCheckStatus.UNCERTAIN
        assert res_shop_bad.passed is False

        res_shop_clean = guard.check_topic(shop_topic_clean, policy_context=ctx, current_context=cur)
        assert res_shop_clean.status == ProhibitedCheckStatus.PASS

    def test_fc13_fc15_fc16_validation_hardening_provenance_and_echo_attribution(self) -> None:
        guard = ProhibitedTopicGuard()
        topic = StoryTopic(
            topic_id="topic-honey-01",
            title="Hương vị mật ong",
            sku_id=SKU_HONEY,
            fact_refs=["ev-sku-honey-01-01"],
            allowed_claim_ids=[],
            talking_points=["Mật ong Đắk Lắk."],
        )
        tea_topic = StoryTopic(
            topic_id="topic-tea-01",
            title="Hương vị trà",
            sku_id=SKU_TEA,
            fact_refs=["ev-sku-tea-02-01"],
            allowed_claim_ids=[],
            talking_points=["Trà Shan Tuyết."],
        )
        plan = _make_plan(prohibited_topics=[], topics=[topic, tea_topic], pinned_sku_ids=[SKU_HONEY, SKU_TEA])
        honey_inp = _make_sku_input(sku_id=SKU_HONEY)
        tea_inp = _make_sku_input(sku_id=SKU_TEA, sku_name="Trà Shan Tuyết")

        ctx = guard.prepare_policy_context(
            story_plan=plan, sku_evidence_inputs=[honey_inp, tea_inp], evaluation_time=T_NOW, session_epoch=1
        )
        cur = CurrentPolicyContext.from_sources(
            story_plan=plan, sku_evidence_inputs=[honey_inp, tea_inp], evaluation_time=T_NOW, session_epoch=1
        )

        # F-C13.1: LOSSY_VIEW empty claims nhưng claims_certified_approved=False -> bị từ chối
        empty_view = SkuEvidenceView(
            tenant_id=TENANT_A,
            sku_id=SKU_HONEY,
            sku_name="Mật ong",
            price_vnd=159_000,
            weight_display="500ml",
            expiry_display="24 tháng",
            origin="Đắk Lắk",
            ingredients=("100% mật ong",),
            storage_instructions="Nơi khô ráo.",
            knowledge_version=1,
            ocop_status="VERIFIED",
            ocop_version=1,
            food_safety_verified=True,
            rights_status="ACTIVE",
            rights_version=1,
            approved_chunks=({"evidence_id": "ev-1", "section": "s", "content": "Mật ong"},),
            allowed_claims=(),
            prohibited_claims=(),
            is_eligible=True,
        )
        uncert_tm = TrustedViewMetadata(
            tenant_id=TENANT_A,
            sku_id=SKU_HONEY,
            snapshot_versions=SnapshotVersions(knowledge_version=1, ocop_version=1, rights_version=1),
            view_content_sha256=compute_sku_evidence_view_sha256(empty_view),
            fact_approval_status="APPROVED",
            fact_valid_from=T_START,
            fact_valid_until=T_END,
            fact_validity_kind=ValidityBoundKind.EXPLICIT_BOUNDED,
            chunks_certified_approved=True,
            claims_certified_approved=False,
        )
        with pytest.raises(UnverifiableEvidenceContextError, match="claims_certified_approved"):
            guard.prepare_policy_context(
                story_plan=plan,
                sku_evidence_inputs=[empty_view],
                evaluation_time=T_NOW,
                trusted_view_metadata_by_sku={SKU_HONEY: uncert_tm},
            )

        # F-C13.3: CurrentPolicyContext.session_epoch=None khi check_candidate -> raise EvidenceScopeMismatchError
        ctx_no_epoch = guard.prepare_policy_context(
            story_plan=plan, sku_evidence_inputs=[honey_inp, tea_inp], evaluation_time=T_NOW, session_epoch=None
        )
        cur_no_epoch = CurrentPolicyContext.from_sources(
            story_plan=plan, sku_evidence_inputs=[honey_inp, tea_inp], evaluation_time=T_NOW, session_epoch=None
        )
        with pytest.raises(EvidenceScopeMismatchError, match="session_epoch"):
            guard.check_candidate(
                _make_candidate(text="Mật ong Đắk Lắk.", sku_refs=[SKU_HONEY]),
                policy_context=ctx_no_epoch,
                current_context=cur_no_epoch,
            )

        # F-C02.2: topic.sku_id không nằm trong candidate.sku_refs -> raise EvidenceScopeMismatchError
        with pytest.raises(EvidenceScopeMismatchError, match="TOPIC_SKU_MISMATCH|sku_refs"):
            guard.check_candidate(
                _make_candidate(text="Mật ong Đắk Lắk.", sku_refs=[SKU_HONEY]),
                policy_context=ctx,
                current_context=cur,
                topic=tea_topic,
            )

        # F-C16.2: model_construct truyền list thay tuple bị reject
        bad_construct = ProhibitedPolicyContext.model_construct(
            **{**ctx.model_dump(), "system_rules": list(ctx.system_rules)}
        )
        with pytest.raises(UnverifiableEvidenceContextError, match="tuple|thay đổi"):
            guard.check_topic(topic, policy_context=bad_construct, current_context=cur)

        # F-C16.1: PLAN_APPROVAL_REVOKED_OR_STALE qua CurrentPolicyContext.from_sources
        revoked_plan = _make_plan(
            approval_status=StoryPlanApprovalStatus.INVALIDATED,
            prohibited_topics=[],
            topics=[topic, tea_topic],
            pinned_sku_ids=[SKU_HONEY, SKU_TEA],
        )
        cur_revoked = CurrentPolicyContext.from_sources(
            story_plan=revoked_plan, sku_evidence_inputs=[honey_inp, tea_inp], evaluation_time=T_NOW, session_epoch=1
        )
        with pytest.raises(StalePreparedEvidenceError, match="APPROVED"):
            guard.check_topic(topic, policy_context=ctx, current_context=cur_revoked)

        # F-C15.5: "không chỉ ... mà còn chữa bệnh" và "không chữa bệnh, nhưng giúp chữa bệnh" -> SYSTEM_POLICY_VIOLATION (không bị gắn nhầm ECHO)
        for direct_txt in (
            "Mật ong không chỉ thơm ngon mà còn chữa bệnh rất hiệu quả.",
            "Không chữa bệnh, nhưng giúp chữa bệnh nhanh.",
        ):
            r_dir = guard.check_candidate(
                _make_candidate(text=direct_txt, sku_refs=[SKU_HONEY]),
                policy_context=ctx,
                current_context=cur,
            )
            assert r_dir.status == ProhibitedCheckStatus.BLOCKED
            assert r_dir.is_authoritative_publication_verdict is False
            assert any(
                v.kind == ProhibitedViolationKind.SYSTEM_POLICY_VIOLATION and v.echo_detected is False
                for v in r_dir.violations
            )

        # F-C15.2: compute_candidate_content_hash nhạy với estimated_duration_sec và semantic_breakpoint
        c1 = _make_candidate(text="Mật ong Đắk Lắk.")
        c2 = c1.model_copy(update={"estimated_duration_sec": 12.0})
        assert compute_candidate_content_hash(c1) != compute_candidate_content_hash(c2)


class TestFinalRemediationPTG:
    """Bổ sung kiểm chứng FINAL-01/02/04 cho PTG (Case A/B/C, PT-03/07/17/18, HMAC/construct/drift/LOSSY_VIEW)."""

    def test_final02_failure_classification_case_a_b_c_and_result_invariants(self) -> None:
        guard = ProhibitedTopicGuard()
        clean_topic = StoryTopic(
            topic_id="t-clean",
            title="Hương vị mật ong hoa cà phê",
            sku_id=SKU_HONEY,
            fact_refs=[f"ev-{SKU_HONEY.lower()}-01"],
            allowed_claim_ids=["clm-clean"],
            talking_points=["Mật ong khai thác tự nhiên tại Đắk Lắk."],
        )
        bad_topic = StoryTopic(
            topic_id="t-bad",
            title="Mật ong hỗ trợ chữa bệnh dạ dày",
            sku_id=SKU_HONEY,
            fact_refs=[f"ev-{SKU_HONEY.lower()}-01"],
            allowed_claim_ids=["clm-clean"],
            talking_points=["Hương vị tự nhiên."],
        )
        plan = _make_plan(topics=[clean_topic, bad_topic])
        honey = _make_sku_input(
            sku_id=SKU_HONEY,
            extra_allowed_claims=(("clm-clean", "Hương vị mật ong ngọt dịu tự nhiên."),),
        )
        ctx = guard.prepare_policy_context(
            story_plan=plan, sku_evidence_inputs=[honey], evaluation_time=T_NOW, session_epoch=1
        )
        cur = CurrentPolicyContext.from_sources(
            story_plan=plan, sku_evidence_inputs=[honey], evaluation_time=T_NOW, session_epoch=1
        )

        # Case A: TOPIC_LAYER confirmed violation -> recommended_block_reason=POLICY_PROHIBITED
        res_a = guard.check_topic(bad_topic, policy_context=ctx, current_context=cur)
        assert res_a.status == ProhibitedCheckStatus.BLOCKED
        assert res_a.passed is False
        assert res_a.check_layer == "TOPIC_LAYER"
        assert res_a.failure_classification == PolicyFailureClassification.TOPIC_POLICY_PROHIBITED
        assert res_a.recommended_block_reason == TopicBlockReason.POLICY_PROHIBITED

        # Case B: CANDIDATE_LAYER candidate-only violation -> BLOCKED & passed=False nhưng recommended_block_reason=None
        for origin in (
            CandidateOrigin.PROACTIVE_STORY,
            CandidateOrigin.COMMENT_REPLY,
            CandidateOrigin.RESUME_BRIDGE,
            CandidateOrigin.PREAPPROVED_FALLBACK,
        ):
            cand_bad = _make_candidate(
                text="Mật ong Đắk Lắk giúp chữa bệnh dạ dày dứt điểm.",
                origin=origin,
                sku_refs=[SKU_HONEY],
            )
            res_b = guard.check_candidate(
                cand_bad, policy_context=ctx, current_context=cur, topic=clean_topic
            )
            assert res_b.status == ProhibitedCheckStatus.BLOCKED
            assert res_b.passed is False
            assert res_b.check_layer == "CANDIDATE_LAYER"
            assert res_b.failure_classification == PolicyFailureClassification.CANDIDATE_PROHIBITED_CONTENT
            assert res_b.recommended_block_reason is None
            assert res_b.is_authoritative_publication_verdict is False

        # Case C: UNCERTAIN (ví dụ unreferenced SKU mention) -> CONTEXT_OR_COVERAGE_UNCERTAIN, recommended_block_reason=None
        cand_unc = _make_candidate(
            text="Mật ong ngon hơn nhiều so với Trà Shan Tuyết Phìn Hồ.",
            sku_refs=[SKU_HONEY],
        )
        tea = _make_sku_input(sku_id=SKU_TEA, sku_name="Trà Shan Tuyết Phìn Hồ")
        plan_2 = _make_plan(topics=[clean_topic], pinned_sku_ids=[SKU_HONEY, SKU_TEA])
        ctx_2 = guard.prepare_policy_context(
            story_plan=plan_2, sku_evidence_inputs=[honey, tea], evaluation_time=T_NOW, session_epoch=1
        )
        cur_2 = CurrentPolicyContext.from_sources(
            story_plan=plan_2, sku_evidence_inputs=[honey, tea], evaluation_time=T_NOW, session_epoch=1
        )
        res_c = guard.check_candidate(cand_unc, policy_context=ctx_2, current_context=cur_2, topic=clean_topic)
        assert res_c.status == ProhibitedCheckStatus.UNCERTAIN
        assert res_c.passed is False
        assert res_c.check_layer == "CANDIDATE_LAYER"
        assert res_c.failure_classification == PolicyFailureClassification.CONTEXT_OR_COVERAGE_UNCERTAIN
        assert res_c.recommended_block_reason is None

        # Validator chặn Candidate-layer BLOCKED tự ý gắn TopicBlockReason.POLICY_PROHIBITED
        with pytest.raises(ValidationError):
            ProhibitedTopicCheckResult(
                **{
                    **res_b.model_dump(),
                    "recommended_block_reason": TopicBlockReason.POLICY_PROHIBITED,
                }
            )

    def test_pt03_pt07_pt17_pt18_authoritative_requirements(self) -> None:
        guard = ProhibitedTopicGuard()
        topic = StoryTopic(
            topic_id="t-honey-allow-bad",
            title="Hương vị mật ong",
            sku_id=SKU_HONEY,
            fact_refs=[f"ev-{SKU_HONEY.lower()}-01"],
            allowed_claim_ids=["clm-allow-sneaky"],
            talking_points=["Mật ong vùng Cư M'gar."],
        )
        plan = _make_plan(topics=[topic], pinned_sku_ids=[SKU_HONEY, SKU_TEA])
        # PT-03: allowed_claims có cụm cấm "chữa bệnh" không thể override chính sách cấm hệ thống/plan/SKU
        honey = _make_sku_input(
            sku_id=SKU_HONEY,
            prohibited_claims=("cam kết khỏi dứt điểm",),
            extra_allowed_claims=(("clm-allow-sneaky", "Giúp chữa bệnh ho lâu năm."),),
        )
        tea = _make_sku_input(sku_id=SKU_TEA, sku_name="Trà Shan Tuyết Phìn Hồ", prohibited_claims=("giảm cân cấp tốc",))
        ctx = guard.prepare_policy_context(
            story_plan=plan, sku_evidence_inputs=[honey, tea], evaluation_time=T_NOW, session_epoch=1
        )
        cur = CurrentPolicyContext.from_sources(
            story_plan=plan, sku_evidence_inputs=[honey, tea], evaluation_time=T_NOW, session_epoch=1
        )
        res_pt03 = guard.check_topic(topic, policy_context=ctx, current_context=cur)
        assert res_pt03.status == ProhibitedCheckStatus.BLOCKED
        assert res_pt03.failure_classification == PolicyFailureClassification.TOPIC_POLICY_PROHIBITED

        # PT-07: Unicode NFC vs NFD + zero-width space + multi-whitespace biến thể tạo quyết định BLOCKED giống nhau
        base_txt = "Sản phẩm giúp chữa bệnh dạ dày rất nhanh."
        nfc_txt = unicodedata.normalize("NFC", base_txt)
        nfd_txt = unicodedata.normalize("NFD", "Sản phẩm   giúp   chữa\u200b  bệnh   dạ dày rất nhanh.")
        r_nfc = guard.check_candidate(_make_candidate(text=nfc_txt), policy_context=ctx, current_context=cur)
        r_nfd = guard.check_candidate(_make_candidate(text=nfd_txt), policy_context=ctx, current_context=cur)
        assert r_nfc.status == ProhibitedCheckStatus.BLOCKED
        assert r_nfd.status == ProhibitedCheckStatus.BLOCKED
        assert [v.rule_id for v in r_nfc.violations] == [v.rule_id for v in r_nfd.violations]

        # PT-17: P06 PASS không bao giờ đảo trạng thái P05 CandidateVerificationStatus.REJECTED thành VERIFIED
        p05_rejected = _make_candidate(text="Mật ong hoa cà phê Cư M'gar thơm dịu tự nhiên.").model_copy(
            update={"verification_status": CandidateVerificationStatus.REJECTED}
        )
        r_pt17 = guard.check_candidate(p05_rejected, policy_context=ctx, current_context=cur)
        assert r_pt17.status == ProhibitedCheckStatus.PASS
        assert r_pt17.is_authoritative_publication_verdict is False
        assert p05_rejected.verification_status == CandidateVerificationStatus.REJECTED

        # PT-18: Mệnh đề đa SKU mơ hồ chứa cụm cấm của một SKU ("giảm cân cấp tốc") phải fail-closed UNCERTAIN, không PASS
        cand_ambig = _make_candidate(
            text="Sản phẩm này còn được nhiều khách bảo giúp giảm cân cấp tốc.",
            sku_refs=[SKU_HONEY, SKU_TEA],
            scope_mode=TargetScopeMode.MULTI_SKU_COMPARE,
        )
        r_pt18 = guard.check_candidate(cand_ambig, policy_context=ctx, current_context=cur)
        assert r_pt18.status == ProhibitedCheckStatus.UNCERTAIN
        assert r_pt18.passed is False
        assert any("AMBIGUOUS_ENTITY_PROHIBITED_RISK" in u for u in r_pt18.uncertain_reasons)

    def test_final04_seal_swap_nested_construct_current_tamper_drift_and_lossy_view(self) -> None:
        guard = ProhibitedTopicGuard()
        t_h = StoryTopic(
            topic_id="t-h",
            title="Mật ong nguyên chất",
            sku_id=SKU_HONEY,
            fact_refs=[f"ev-{SKU_HONEY.lower()}-01"],
            allowed_claim_ids=[],
            talking_points=["Mật ong hoa cà phê Cư M'gar."],
        )
        plan = _make_plan(topics=[t_h], pinned_sku_ids=[SKU_HONEY])
        honey_1 = _make_sku_input(sku_id=SKU_HONEY)
        honey_2 = _make_sku_input(sku_id=SKU_HONEY, prohibited_claims=("thần dược",))
        ctx_1 = guard.prepare_policy_context(
            story_plan=plan, sku_evidence_inputs=[honey_1], evaluation_time=T_NOW, session_epoch=1
        )
        ctx_2 = guard.prepare_policy_context(
            story_plan=plan, sku_evidence_inputs=[honey_2], evaluation_time=T_NOW, session_epoch=1
        )
        cur_1 = CurrentPolicyContext.from_sources(
            story_plan=plan, sku_evidence_inputs=[honey_1], evaluation_time=T_NOW, session_epoch=1
        )

        # Seal swap giữa hai context -> reject
        swapped = ctx_1.model_copy(update={"integrity_seal": ctx_2.integrity_seal})
        with pytest.raises(UnverifiableEvidenceContextError, match="chữ ký"):
            guard.check_topic(t_h, policy_context=swapped, current_context=cur_1)

        # Nested model_construct bypass trong SkuPolicySlice.prohibited_rules -> reject
        bad_slice = ctx_2.sku_slices[0].model_construct(
            **{**ctx_2.sku_slices[0].model_dump(), "prohibited_rules": list(ctx_2.sku_slices[0].prohibited_rules)}
        )
        bad_nested_ctx = ProhibitedPolicyContext.model_construct(
            **{**ctx_2.model_dump(), "sku_slices": (bad_slice,)}
        )
        with pytest.raises(UnverifiableEvidenceContextError, match="container|thay đổi"):
            guard.check_topic(t_h, policy_context=bad_nested_ctx, current_context=cur_1)

        # Tamper CurrentPolicyContext qua model_construct (list, foreign tenant_id, duplicate sku_id) -> reject
        cur_list = CurrentPolicyContext.model_construct(
            **{**cur_1.model_dump(), "sku_contexts": list(cur_1.sku_contexts)}
        )
        with pytest.raises(UnverifiableEvidenceContextError, match="tuple"):
            guard.check_topic(t_h, policy_context=ctx_1, current_context=cur_list)

        sc_foreign = cur_1.sku_contexts[0].model_copy(update={"tenant_id": TENANT_B})
        cur_foreign = CurrentPolicyContext.model_construct(
            **{**cur_1.model_dump(), "sku_contexts": (sc_foreign,)}
        )
        with pytest.raises(EvidenceScopeMismatchError, match="tenant_id"):
            guard.check_topic(t_h, policy_context=ctx_1, current_context=cur_foreign)

        cur_dup = CurrentPolicyContext.model_construct(
            **{**cur_1.model_dump(), "sku_contexts": (cur_1.sku_contexts[0], cur_1.sku_contexts[0])}
        )
        with pytest.raises(EvidenceScopeMismatchError, match="trùng lặp"):
            guard.check_topic(t_h, policy_context=ctx_1, current_context=cur_dup)

        # Same-version chunk content drift (vẫn v1 nhưng nội dung chunk đổi) -> StalePreparedEvidenceError
        drifted_chunk = honey_1.chunks[0].model_copy(
            update={"content": "Mật ong hoa cà phê Cư M'gar Đắk Lắk — nội dung đã thay đổi âm thầm."}
        )
        honey_drifted = honey_1.model_copy(update={"chunks": (drifted_chunk,)})
        cur_drifted = CurrentPolicyContext.from_sources(
            story_plan=plan, sku_evidence_inputs=[honey_drifted], evaluation_time=T_NOW, session_epoch=1
        )
        with pytest.raises(StalePreparedEvidenceError, match="fingerprint|thay đổi"):
            guard.check_topic(t_h, policy_context=ctx_1, current_context=cur_drifted)

        # LOSSY_VIEW empty claims hợp lệ vs TrustedViewMetadata sai view_content_sha256 -> verified vs rejected
        view = SkuEvidenceView(
            tenant_id=TENANT_A,
            sku_id=SKU_HONEY,
            sku_name="Mật ong hoa cà phê Đắk Lắk",
            price_vnd=159_000,
            weight_display="500ml",
            expiry_display="24 tháng",
            origin="Đắk Lắk",
            ingredients=("100% nguyên chất",),
            storage_instructions="Bảo quản nơi khô ráo.",
            knowledge_version=1,
            ocop_status="VERIFIED",
            ocop_version=1,
            food_safety_verified=True,
            rights_status="ACTIVE",
            rights_version=1,
            approved_chunks=({"evidence_id": "ev-1", "section": "origin", "content": "Mật ong hoa cà phê Đắk Lắk tự nhiên."},),
            allowed_claims=(),
            prohibited_claims=(),
            is_eligible=True,
        )
        tm_valid = TrustedViewMetadata(
            tenant_id=TENANT_A,
            sku_id=SKU_HONEY,
            snapshot_versions=SnapshotVersions(knowledge_version=1, ocop_version=1, rights_version=1),
            view_content_sha256=compute_sku_evidence_view_sha256(view),
            fact_approval_status="APPROVED",
            fact_valid_from=T_START,
            fact_valid_until=T_END,
            fact_validity_kind=ValidityBoundKind.EXPLICIT_BOUNDED,
            chunks_certified_approved=True,
            claims_certified_approved=True,
            chunks_validity_not_applicable_certified=True,
        )
        ctx_lossy = guard.prepare_policy_context(
            story_plan=plan,
            sku_evidence_inputs=[view],
            evaluation_time=T_NOW,
            trusted_view_metadata_by_sku={SKU_HONEY: tm_valid},
            session_epoch=1,
        )
        assert ctx_lossy.sku_slices[0].policy_source_status == PolicySourceStatus.VERIFIED_EMPTY

        tm_bad_sha = tm_valid.model_copy(update={"view_content_sha256": "a" * 64})
        with pytest.raises(StalePreparedEvidenceError, match="view_content_sha256|sha256"):
            guard.prepare_policy_context(
                story_plan=plan,
                sku_evidence_inputs=[view],
                evaluation_time=T_NOW,
                trusted_view_metadata_by_sku={SKU_HONEY: tm_bad_sha},
                session_epoch=1,
            )
