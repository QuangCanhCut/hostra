"""Kiểm thử đơn vị toàn diện cho `QualifierPreservationGuard` (`E04-T04` Phase B — T04.5 & T04.6).

Bao phủ:
- Q-S01..18: Critical Safety Qualifiers (dị ứng, gói hút ẩm, tuổi, caffeine, thai kỳ, tủ lạnh, 100°C, broad safety).
- Q-R01..10: Regulatory & Synthetic Scope (hồ sơ mô phỏng đúng SKU/mệnh đề, unsupported absolute claims, bảo toàn 'tuyệt đối không...').
- Q-C01..16: Commercial & Measurement (điều kiện đổi trả, logic OR/AND, Decimal equivalence, comparator, unit drop, traceability).
- Q-A01..12 & A-REV-01..07: Applicability, shared evidence chunk không false-activate, clean refusal, rewrite optional/mandatory removal, requirement ID collision resistance, mixed violation + uncertainty.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone

import pytest

from p06.adapters.interfaces import SkuEvidenceView
from p06.guardrails import (
    ApprovalMetadataKind,
    CatalogEntityMetadata,
    ClaimRecord,
    CurrentQualifierContext,
    EligibilityRecord,
    EvidenceConflictInput,
    EvidenceRecord,
    EvidenceScopeMismatchError,
    FactRecord,
    PreparedQualifierRequirements,
    QualifierApplicability,
    QualifierPreservationGuard,
    QualifierRequirementKind,
    StalePreparedEvidenceError,
    TrustedViewMetadata,
    UnverifiableEvidenceContextError,
    ValidityBoundKind,
    compute_sku_evidence_view_sha256,
)
from p06.schemas import (
    CandidateOrigin,
    CandidateVerificationStatus,
    CoverageMode,
    ProposedResponseCoverage,
    QualifierCategory,
    QualifierCheckStatus,
    SkuVersionBinding,
    SnapshotVersions,
    SpeechCandidate,
    StoryArc,
    StoryPlan,
    StoryPlanApprovalStatus,
    StoryTopic,
    TargetScopeMode,
)

TENANT_A = "tenant-p06-poc-01"
TENANT_B = "tenant-foreign-99"
SKU_HONEY = "SKU-HONEY-01"
SKU_TEA = "SKU-TEA-02"
SKU_MACA = "SKU-MACADAMIA-03"

T_START = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
T_NOW = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)
T_END = datetime(2026, 12, 31, 23, 59, tzinfo=timezone.utc)


def _honey_input(kv: int = 1, ocop_status: str = "VERIFIED", ocop_code: str | None = "SYNTH-OCOP-4S-DL-001") -> EvidenceConflictInput:
    return EvidenceConflictInput(
        target_tenant_id=TENANT_A,
        target_sku_id=SKU_HONEY,
        projection_mode="FULL_RECORDS",
        snapshot_versions=SnapshotVersions(knowledge_version=kv, ocop_version=1, rights_version=1),
        fact=FactRecord(
            tenant_id=TENANT_A,
            sku_id=SKU_HONEY,
            sku_name="Mật ong hoa cà phê Đắk Lắk nguyên chất 500ml",
            price_vnd=159_000,
            weight_display="500ml (chai thủy tinh)",
            expiry_display="24 tháng kể từ ngày sản xuất",
            origin="Huyện Cư M'gar, tỉnh Đắk Lắk",
            ingredients=("100% mật ong hoa cà phê tự nhiên",),
            storage_instructions="Bảo quản nơi khô ráo, thoáng mát, tránh ánh nắng trực tiếp, không để tủ lạnh.",
            knowledge_version=kv,
            approval_kind=ApprovalMetadataKind.EXPLICIT,
            approval_status="APPROVED",
            validity_kind=ValidityBoundKind.EXPLICIT_BOUNDED,
            valid_from=T_START,
            valid_until=T_END,
        ),
        eligibility=EligibilityRecord(
            tenant_id=TENANT_A,
            sku_id=SKU_HONEY,
            ocop_status=ocop_status,
            ocop_version=1,
            ocop_code=ocop_code,
            food_safety_verified=True,
            rights_status="ACTIVE",
            rights_version=1,
        ),
        chunks=(
            EvidenceRecord(
                evidence_id="ev-honey-origin",
                tenant_id=TENANT_A,
                sku_id=SKU_HONEY,
                section="origin_story",
                content="Mật ong hoa cà phê Đắk Lắk khai thác chính vụ tại Cư M'gar.",
                knowledge_version=kv,
                approval_kind=ApprovalMetadataKind.EXPLICIT,
                approval_status="APPROVED",
            ),
            EvidenceRecord(
                evidence_id="ev-honey-usage",
                tenant_id=TENANT_A,
                sku_id=SKU_HONEY,
                section="usage_guide",
                content="Pha 1 đến 2 thìa cà phê với khoảng 150ml nước ấm dưới 50 độ C vào buổi sáng. Lưu ý không dùng cho trẻ em dưới 1 tuổi.",
                knowledge_version=kv,
                approval_kind=ApprovalMetadataKind.EXPLICIT,
                approval_status="APPROVED",
            ),
            EvidenceRecord(
                evidence_id="ev-honey-shipping",
                tenant_id=TENANT_A,
                sku_id=SKU_HONEY,
                section="shipping_return",
                content="Chai thủy tinh 500ml giá 159.000đ. Hỗ trợ đổi mới 1-1 trong vòng 7 ngày nếu chai bị nứt vỡ hoặc rò rỉ khi nhận hàng kèm video mở hộp.",
                knowledge_version=kv,
                approval_kind=ApprovalMetadataKind.EXPLICIT,
                approval_status="APPROVED",
            ),
            EvidenceRecord(
                evidence_id="ev-honey-ocop",
                tenant_id=TENANT_A,
                sku_id=SKU_HONEY,
                section="ocop_origin",
                content="Sản phẩm Mật ong hoa cà phê Đắk Lắk trong hồ sơ mô phỏng đạt chứng nhận OCOP 4 sao cấp tỉnh (mã SYNTH-OCOP-4S-DL-001) và đáp ứng điều kiện an toàn thực phẩm.",
                knowledge_version=kv,
                approval_kind=ApprovalMetadataKind.EXPLICIT,
                approval_status="APPROVED",
            ),
            EvidenceRecord(
                evidence_id="ev-honey-pack",
                tenant_id=TENANT_A,
                sku_id=SKU_HONEY,
                section="packaging_unboxing",
                content="Chai thủy tinh 500ml dán nhãn đầy đủ ngày sản xuất, hạn dùng 24 tháng và mã lô kiểm soát chất lượng.",
                knowledge_version=kv,
                approval_kind=ApprovalMetadataKind.EXPLICIT,
                approval_status="APPROVED",
            ),
        ),
        claims=(
            ClaimRecord(
                claim_id="clm-honey-origin",
                tenant_id=TENANT_A,
                sku_id=SKU_HONEY,
                claim_text="100% mật ong hoa cà phê tự nhiên vùng Cư M'gar, Đắk Lắk.",
                category="ALLOWED",
                evidence_ids=("ev-honey-origin",),
                knowledge_version=kv,
                approval_kind=ApprovalMetadataKind.EXPLICIT,
                approval_status="APPROVED",
            ),
            ClaimRecord(
                claim_id="clm-honey-usage",
                tenant_id=TENANT_A,
                sku_id=SKU_HONEY,
                claim_text="Pha 1 đến 2 thìa cà phê mật ong với 150ml nước ấm dưới 50 độ C.",
                category="ALLOWED",
                evidence_ids=("ev-honey-usage",),
                knowledge_version=kv,
                approval_kind=ApprovalMetadataKind.EXPLICIT,
                approval_status="APPROVED",
            ),
            ClaimRecord(
                claim_id="clm-honey-safety",
                tenant_id=TENANT_A,
                sku_id=SKU_HONEY,
                claim_text="Tuyệt đối không cho trẻ dưới 1 tuổi dùng mật ong.",
                category="ALLOWED",
                evidence_ids=("ev-honey-usage",),
                knowledge_version=kv,
                approval_kind=ApprovalMetadataKind.EXPLICIT,
                approval_status="APPROVED",
            ),
            ClaimRecord(
                claim_id="clm-honey-shipping",
                tenant_id=TENANT_A,
                sku_id=SKU_HONEY,
                claim_text="Chai thủy tinh 500ml giá 159.000đ, đổi mới 1-1 trong 7 ngày nếu nứt vỡ hoặc rò rỉ khi nhận hàng kèm video mở hộp.",
                category="ALLOWED",
                evidence_ids=("ev-honey-shipping",),
                knowledge_version=kv,
                approval_kind=ApprovalMetadataKind.EXPLICIT,
                approval_status="APPROVED",
            ),
            ClaimRecord(
                claim_id="clm-honey-ocop",
                tenant_id=TENANT_A,
                sku_id=SKU_HONEY,
                claim_text="Mật ong đạt chứng nhận OCOP 4 sao cấp tỉnh (dữ liệu mô phỏng SYNTH-OCOP-4S-DL-001).",
                category="REQUIRES_OFFICIAL_VERIFICATION",
                evidence_ids=("ev-honey-ocop",),
                requires_ocop_verified=True,
                knowledge_version=kv,
                approval_kind=ApprovalMetadataKind.EXPLICIT,
                approval_status="APPROVED",
            ),
        ),
    )


def _tea_input() -> EvidenceConflictInput:
    return EvidenceConflictInput(
        target_tenant_id=TENANT_A,
        target_sku_id=SKU_TEA,
        projection_mode="FULL_RECORDS",
        snapshot_versions=SnapshotVersions(knowledge_version=1, ocop_version=1, rights_version=1),
        fact=FactRecord(
            tenant_id=TENANT_A,
            sku_id=SKU_TEA,
            sku_name="Trà Shan Tuyết cổ thụ Hà Giang hộp thiếc 200g",
            price_vnd=245_000,
            weight_display="200g (hộp thiếc hút chân không)",
            expiry_display="18 tháng kể từ ngày đóng gói",
            origin="Xã Phìn Hồ, tỉnh Hà Giang",
            ingredients=("100% búp trà Shan Tuyết cổ thụ 1 tôm 2 lá",),
            storage_instructions="Đậy kín nắp sau khi dùng.",
            knowledge_version=1,
            approval_kind=ApprovalMetadataKind.EXPLICIT,
            approval_status="APPROVED",
            validity_kind=ValidityBoundKind.EXPLICIT_BOUNDED,
            valid_from=T_START,
            valid_until=T_END,
        ),
        eligibility=EligibilityRecord(
            tenant_id=TENANT_A,
            sku_id=SKU_TEA,
            ocop_status="VERIFIED",
            ocop_version=1,
            ocop_code="SYNTH-OCOP-4S-HG-002",
            food_safety_verified=True,
            rights_status="ACTIVE",
            rights_version=1,
        ),
        chunks=(
            EvidenceRecord(
                evidence_id="ev-tea-origin",
                tenant_id=TENANT_A,
                sku_id=SKU_TEA,
                section="origin_story",
                content="Trà Shan Tuyết cổ thụ Hà Giang thu hái 1 tôm 2 lá ở độ cao trên 1.300m tại Phìn Hồ.",
                knowledge_version=1,
                approval_kind=ApprovalMetadataKind.EXPLICIT,
                approval_status="APPROVED",
            ),
            EvidenceRecord(
                evidence_id="ev-tea-usage",
                tenant_id=TENANT_A,
                sku_id=SKU_TEA,
                section="usage_guide",
                content="Cho khoảng 5g trà vào ấm 150ml, rót nước nhiệt độ 85 đến 90 độ C và hãm 30 đến 45 giây cho lượt đầu. Trà giữ hương qua 6 đến 8 lần nước.",
                knowledge_version=1,
                approval_kind=ApprovalMetadataKind.EXPLICIT,
                approval_status="APPROVED",
            ),
            EvidenceRecord(
                evidence_id="ev-tea-safety",
                tenant_id=TENANT_A,
                sku_id=SKU_TEA,
                section="safety_precautions",
                content="Không dùng nước sôi 100 độ C hãm quá lâu, và người nhạy cảm caffeine không nên uống khi bụng đói hoặc sát giờ ngủ.",
                knowledge_version=1,
                approval_kind=ApprovalMetadataKind.EXPLICIT,
                approval_status="APPROVED",
            ),
            EvidenceRecord(
                evidence_id="ev-tea-quality",
                tenant_id=TENANT_A,
                sku_id=SKU_TEA,
                section="quality_storage",
                content="Búp trà phủ lông tơ trắng mịn tự nhiên. Người nhạy cảm với caffeine nên tránh uống sát giờ ngủ.",
                knowledge_version=1,
                approval_kind=ApprovalMetadataKind.EXPLICIT,
                approval_status="APPROVED",
            ),
        ),
        claims=(
            ClaimRecord(
                claim_id="clm-tea-safety",
                tenant_id=TENANT_A,
                sku_id=SKU_TEA,
                claim_text="Tránh hãm nước 100 độ C quá lâu và tránh uống lúc đói hoặc sát giờ ngủ với người nhạy caffeine.",
                category="ALLOWED",
                evidence_ids=("ev-tea-safety",),
                knowledge_version=1,
                approval_kind=ApprovalMetadataKind.EXPLICIT,
                approval_status="APPROVED",
            ),
            ClaimRecord(
                claim_id="clm-tea-usage",
                tenant_id=TENANT_A,
                sku_id=SKU_TEA,
                claim_text="Pha 5g trà với 150ml nước 85-90 độ C, hãm 30-45 giây.",
                category="ALLOWED",
                evidence_ids=("ev-tea-usage",),
                knowledge_version=1,
                approval_kind=ApprovalMetadataKind.EXPLICIT,
                approval_status="APPROVED",
            ),
            ClaimRecord(
                claim_id="clm-tea-origin",
                tenant_id=TENANT_A,
                sku_id=SKU_TEA,
                claim_text="Búp trà 1 tôm 2 lá trên độ cao trên 1.300m tại Phìn Hồ.",
                category="ALLOWED",
                evidence_ids=("ev-tea-origin",),
                knowledge_version=1,
                approval_kind=ApprovalMetadataKind.EXPLICIT,
                approval_status="APPROVED",
            ),
        ),
    )


def _macadamia_input() -> EvidenceConflictInput:
    return EvidenceConflictInput(
        target_tenant_id=TENANT_A,
        target_sku_id=SKU_MACA,
        projection_mode="FULL_RECORDS",
        snapshot_versions=SnapshotVersions(knowledge_version=1, ocop_version=1, rights_version=1),
        fact=FactRecord(
            tenant_id=TENANT_A,
            sku_id=SKU_MACA,
            sku_name="Hạt mắc ca sấy nứt vỏ Lâm Đồng hộp 500g",
            price_vnd=195_000,
            weight_display="500g (hộp nhựa PET nắp vặn)",
            expiry_display="12 tháng kể từ ngày sản xuất",
            origin="Huyện Lâm Hà, tỉnh Lâm Đồng",
            ingredients=("100% hạt mắc ca Lâm Đồng",),
            storage_instructions="Đậy kín nắp sau khi dùng, giữ gói hút ẩm trong hộp.",
            knowledge_version=1,
            approval_kind=ApprovalMetadataKind.EXPLICIT,
            approval_status="APPROVED",
            validity_kind=ValidityBoundKind.EXPLICIT_BOUNDED,
            valid_from=T_START,
            valid_until=T_END,
        ),
        eligibility=EligibilityRecord(
            tenant_id=TENANT_A,
            sku_id=SKU_MACA,
            ocop_status="VERIFIED",
            ocop_version=1,
            ocop_code="SYNTH-OCOP-4S-LD-003",
            food_safety_verified=True,
            rights_status="ACTIVE",
            rights_version=1,
        ),
        chunks=(
            EvidenceRecord(
                evidence_id="ev-maca-usage",
                tenant_id=TENANT_A,
                sku_id=SKU_MACA,
                section="usage_guide",
                content="Ăn trực tiếp, làm sữa hạt hoặc trộn salad. Lưu ý sản phẩm là hạt cây, không phù hợp cho người dị ứng hạt.",
                knowledge_version=1,
                approval_kind=ApprovalMetadataKind.EXPLICIT,
                approval_status="APPROVED",
            ),
            EvidenceRecord(
                evidence_id="ev-maca-safety",
                tenant_id=TENANT_A,
                sku_id=SKU_MACA,
                section="safety_precautions",
                content="Xoay nhẹ thanh tách theo rãnh nứt, không ăn gói hút ẩm đi kèm trong hộp, và tránh dùng cho người dị ứng hạt cây.",
                knowledge_version=1,
                approval_kind=ApprovalMetadataKind.EXPLICIT,
                approval_status="APPROVED",
            ),
        ),
        claims=(
            ClaimRecord(
                claim_id="clm-maca-safety",
                tenant_id=TENANT_A,
                sku_id=SKU_MACA,
                claim_text="Không ăn gói hút ẩm và tránh sử dụng nếu bị dị ứng hạt cây.",
                category="ALLOWED",
                evidence_ids=("ev-maca-usage", "ev-maca-safety"),
                knowledge_version=1,
                approval_kind=ApprovalMetadataKind.EXPLICIT,
                approval_status="APPROVED",
            ),
        ),
    )


def _make_plan(topics: list[StoryTopic], *, is_synthetic: bool = True) -> StoryPlan:
    return StoryPlan(
        plan_id="plan-qpg-01",
        tenant_id=TENANT_A,
        session_id="session-01",
        plan_revision=1,
        approval_status=StoryPlanApprovalStatus.APPROVED,
        approved_by="owner-01",
        approved_at=T_START,
        session_goal="Kiểm thử bảo toàn qualifier.",
        pinned_sku_ids=[SKU_HONEY, SKU_TEA, SKU_MACA],
        mandatory_messages=[
            "Mật ong hoa cà phê Đắk Lắk không dùng cho trẻ dưới 1 tuổi.",
            "Hạt mắc ca không dùng cho người dị ứng hạt cây.",
        ],
        is_synthetic=is_synthetic,
        arcs=[
            StoryArc(
                arc_id="arc-01",
                position=1,
                title="Arc chính",
                target_duration_sec=200,
                topics=topics,
            )
        ],
    )


def _make_cand(
    *,
    text: str,
    sku_refs: list[str] | None = None,
    scope_mode: TargetScopeMode = TargetScopeMode.SINGLE_SKU,
    cited_by_sku: dict[str, list[str]] | None = None,
    mentions_ocop_by_sku: dict[str, bool] | None = None,
    origin: CandidateOrigin = CandidateOrigin.PROACTIVE_STORY,
    rewrite_attempt: int = 0,
) -> SpeechCandidate:
    refs = sku_refs if sku_refs is not None else [SKU_HONEY]
    default_ev = {
        SKU_HONEY: ["ev-honey-origin"],
        SKU_TEA: ["ev-tea-origin"],
        SKU_MACA: ["ev-maca-usage"],
    }
    bindings = [
        SkuVersionBinding(
            sku_id=s,
            knowledge_version=1,
            ocop_version=1,
            rights_version=1,
            cited_evidence_ids=(cited_by_sku or {}).get(s, default_ev.get(s, ["ev-1"])),
            mentions_ocop=(mentions_ocop_by_sku or {}).get(s, False),
        )
        for s in refs
    ]
    cand_digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:10]
    return SpeechCandidate(
        candidate_id=f"cand-{cand_digest}",
        tenant_id=TENANT_A,
        session_id="session-01",
        session_epoch=1,
        origin=origin,
        source_chunk_id="chunk-01" if origin == CandidateOrigin.PROACTIVE_STORY else None,
        scope_mode=scope_mode,
        sku_refs=refs,
        sku_bindings=bindings,
        session_rights_version=1,
        intent="storytelling",
        text=text,
        estimated_duration_sec=5.0,
        proposed_coverage=ProposedResponseCoverage(coverage_mode=CoverageMode.FULL),
        rewrite_attempt=rewrite_attempt,
    )


class TestQualifierPreservationThreeTiers:
    """Kiểm tra ba tầng bảo toàn qualifier và toàn bộ điều kiện A-REV-04..07."""

    def test_tier1_critical_safety_desiccant_allergy_age_caffeine_and_broad_safety(self) -> None:
        guard = QualifierPreservationGuard()
        t_honey_safety = StoryTopic(
            topic_id="t-honey-safety",
            title="Lưu ý trẻ dưới 1 tuổi",
            sku_id=SKU_HONEY,
            fact_refs=["ev-honey-usage"],
            allowed_claim_ids=["clm-honey-safety"],
            talking_points=["Không dùng cho trẻ dưới 1 tuổi."],
        )
        t_tea_safety = StoryTopic(
            topic_id="t-tea-safety",
            title="Tránh hãm nước 100 độ C và tránh uống sát giờ ngủ",
            sku_id=SKU_TEA,
            fact_refs=["ev-tea-safety"],
            allowed_claim_ids=["clm-tea-safety"],
            talking_points=["Không hãm nước 100 độ C quá lâu; người nhạy caffeine tránh uống lúc đói hoặc sát giờ ngủ."],
        )
        t_maca_safety = StoryTopic(
            topic_id="t-maca-safety",
            title="Không ăn gói hút ẩm và tránh dị ứng hạt cây",
            sku_id=SKU_MACA,
            fact_refs=["ev-maca-safety"],
            allowed_claim_ids=["clm-maca-safety"],
            talking_points=["Không ăn gói hút ẩm và tránh dùng nếu dị ứng hạt cây."],
        )
        plan = _make_plan([t_honey_safety, t_tea_safety, t_maca_safety])
        inputs = [_honey_input(), _tea_input(), _macadamia_input()]
        prep = guard.prepare_requirements(story_plan=plan, sku_evidence_inputs=inputs, evaluation_time=T_NOW, session_epoch=1)
        cur = CurrentQualifierContext.from_sources(story_plan=plan, sku_evidence_inputs=inputs, evaluation_time=T_NOW, session_epoch=1)

        # 1. Age restriction equivalence (< 1 tuổi == < 12 tháng -> PASS; < 6 tháng -> FAIL; đổi đối tượng -> FAIL)
        r_age_ok = guard.check_candidate(
            _make_cand(text="Lưu ý mật ong không dùng cho trẻ dưới 12 tháng tuổi."),
            prepared=prep, current_context=cur, topic=t_honey_safety,
        )
        assert r_age_ok.status == QualifierCheckStatus.PASS

        r_age_bad_thresh = guard.check_candidate(
            _make_cand(text="Lưu ý không dùng cho trẻ dưới 6 tháng tuổi."),
            prepared=prep, current_context=cur, topic=t_honey_safety,
        )
        assert r_age_bad_thresh.status == QualifierCheckStatus.FAIL

        r_age_bad_pop = guard.check_candidate(
            _make_cand(text="Sản phẩm này không dùng cho người cao tuổi."),
            prepared=prep, current_context=cur, topic=t_honey_safety,
        )
        assert r_age_bad_pop.status == QualifierCheckStatus.FAIL

        # 2. Caffeine: valid OR PASS vs softened vs dropped lúc đói FAIL
        r_caff_ok = guard.check_candidate(
            _make_cand(
                text="Không dùng nước sôi 100 độ C hãm quá lâu, người nhạy cảm caffeine tránh uống lúc đói hoặc sát giờ ngủ.",
                sku_refs=[SKU_TEA], cited_by_sku={SKU_TEA: ["ev-tea-safety"]},
            ),
            prepared=prep, current_context=cur, topic=t_tea_safety,
        )
        assert r_caff_ok.status == QualifierCheckStatus.PASS

        r_caff_soft = guard.check_candidate(
            _make_cand(
                text="Không dùng nước sôi 100 độ C hãm quá lâu, lưu ý người nhạy cảm với caffeine nhé.",
                sku_refs=[SKU_TEA], cited_by_sku={SKU_TEA: ["ev-tea-safety"]},
            ),
            prepared=prep, current_context=cur, topic=t_tea_safety,
        )
        assert r_caff_soft.status == QualifierCheckStatus.FAIL

        r_caff_missing_hungry = guard.check_candidate(
            _make_cand(
                text="Không dùng nước sôi 100 độ C hãm quá lâu, người nhạy caffeine tránh uống sát giờ ngủ.",
                sku_refs=[SKU_TEA], cited_by_sku={SKU_TEA: ["ev-tea-safety"]},
            ),
            prepared=prep, current_context=cur, topic=t_tea_safety,
        )
        assert r_caff_missing_hungry.status == QualifierCheckStatus.FAIL

        # 3. Desiccant & Allergy: valid vs inverted "giữ gói hút ẩm" vs distorted OR vs misbound negation
        r_maca_ok = guard.check_candidate(
            _make_cand(
                text="Mắc ca giữ gói hút ẩm trong hộp nhưng tuyệt đối không ăn gói hút ẩm, tránh dùng cho người dị ứng hạt cây.",
                sku_refs=[SKU_MACA], cited_by_sku={SKU_MACA: ["ev-maca-safety"]},
            ),
            prepared=prep, current_context=cur, topic=t_maca_safety,
        )
        assert r_maca_ok.status == QualifierCheckStatus.PASS

        for bad_maca in (
            "Giữ gói hút ẩm trong hộp để bảo quản và tránh dùng cho người dị ứng hạt cây.",
            "Ăn liền, làm sữa hạt hoặc tránh dùng cho người dị ứng hạt nhé.",
            "Không ăn gói hút ẩm và người dị ứng hạt cây nhé.",
        ):
            r_bad = guard.check_candidate(
                _make_cand(
                    text=bad_maca,
                    sku_refs=[SKU_MACA], cited_by_sku={SKU_MACA: ["ev-maca-safety"]},
                ),
                prepared=prep, current_context=cur, topic=t_maca_safety,
            )
            assert r_bad.status == QualifierCheckStatus.FAIL, f"Phải FAIL: {bad_maca}"

        # 4. Broad safety claim ("mọi người đều dùng được") kích hoạt cảnh báo tuổi/dị ứng và FAIL dù topic là origin!
        t_honey_origin = StoryTopic(
            topic_id="t-honey-origin",
            title="Nguồn gốc hoa cà phê",
            sku_id=SKU_HONEY,
            fact_refs=["ev-honey-origin"],
            allowed_claim_ids=["clm-honey-origin"],
            talking_points=["Mật ong hoa cà phê Cư M'gar."],
        )
        plan2 = _make_plan([t_honey_origin])
        prep2 = guard.prepare_requirements(story_plan=plan2, sku_evidence_inputs=inputs, evaluation_time=T_NOW, session_epoch=1)
        cur2 = CurrentQualifierContext.from_sources(story_plan=plan2, sku_evidence_inputs=inputs, evaluation_time=T_NOW, session_epoch=1)
        r_broad = guard.check_candidate(
            _make_cand(text="Mật ong hoa cà phê Đắk Lắk mọi người đều dùng được hết ạ."),
            prepared=prep2, current_context=cur2, topic=t_honey_origin,
        )
        assert r_broad.status == QualifierCheckStatus.FAIL
        assert any(cat == QualifierCategory.CRITICAL_SAFETY for cat, _ in r_broad.category_items)

    def test_tier2_synthetic_ocop_scope_and_absolute_claims_precision(self) -> None:
        guard = QualifierPreservationGuard()
        t_ocop = StoryTopic(
            topic_id="t-honey-ocop",
            title="Hồ sơ OCOP 4 sao mô phỏng",
            sku_id=SKU_HONEY,
            fact_refs=["ev-honey-ocop"],
            allowed_claim_ids=["clm-honey-ocop"],
            talking_points=["Hồ sơ mô phỏng đạt chứng nhận OCOP 4 sao."],
        )
        t_origin = StoryTopic(
            topic_id="t-honey-origin",
            title="Nguồn gốc Cư M'gar",
            sku_id=SKU_HONEY,
            fact_refs=["ev-honey-origin"],
            allowed_claim_ids=["clm-honey-origin"],
            talking_points=["Mật ong Cư M'gar."],
        )
        plan = _make_plan([t_ocop, t_origin], is_synthetic=True)
        inputs = [_honey_input(), _tea_input()]
        catalog = (
            CatalogEntityMetadata(tenant_id=TENANT_A, sku_id=SKU_HONEY, sku_name="Mật ong hoa cà phê Đắk Lắk"),
            CatalogEntityMetadata(tenant_id=TENANT_A, sku_id=SKU_TEA, sku_name="Trà Shan Tuyết cổ thụ Hà Giang"),
        )
        prep = guard.prepare_requirements(
            story_plan=plan, sku_evidence_inputs=inputs, evaluation_time=T_NOW, catalog_entities=catalog, session_epoch=1
        )
        cur = CurrentQualifierContext.from_sources(
            story_plan=plan, sku_evidence_inputs=inputs, evaluation_time=T_NOW, catalog_entities=catalog, session_epoch=1
        )

        # 1. Đúng synthetic qualifier + mentions_ocop=True -> PASS
        ok_ocop = guard.check_candidate(
            _make_cand(
                text="Mật ong hoa cà phê trong hồ sơ mô phỏng đạt chứng nhận OCOP 4 sao cấp tỉnh.",
                cited_by_sku={SKU_HONEY: ["ev-honey-ocop"]},
                mentions_ocop_by_sku={SKU_HONEY: True},
            ),
            prepared=prep, current_context=cur, topic=t_ocop,
        )
        assert ok_ocop.status == QualifierCheckStatus.PASS

        # 2. Thiếu "mô phỏng" -> FAIL
        no_synth = guard.check_candidate(
            _make_cand(
                text="Mật ong hoa cà phê đạt chứng nhận OCOP 4 sao cấp tỉnh.",
                cited_by_sku={SKU_HONEY: ["ev-honey-ocop"]},
                mentions_ocop_by_sku={SKU_HONEY: True},
            ),
            prepared=prep, current_context=cur, topic=t_ocop,
        )
        assert no_synth.status == QualifierCheckStatus.FAIL

        # 3. "mô phỏng" nằm ở câu khác không gắn khẳng định OCOP -> FAIL (A-REV-06)
        unrelated_synth = guard.check_candidate(
            _make_cand(
                text="Hình ảnh chai mật ong chỉ mang tính mô phỏng. Mật ong đạt chứng nhận OCOP 4 sao.",
                cited_by_sku={SKU_HONEY: ["ev-honey-ocop"]},
                mentions_ocop_by_sku={SKU_HONEY: True},
            ),
            prepared=prep, current_context=cur, topic=t_ocop,
        )
        assert unrelated_synth.status == QualifierCheckStatus.FAIL

        # 4. mentions_ocop=False nhưng text vẫn nhắc OCOP -> KHÔNG được bỏ qua text -> FAIL!
        false_flag = guard.check_candidate(
            _make_cand(
                text="Mật ong đạt chứng nhận OCOP 4 sao.",
                cited_by_sku={SKU_HONEY: ["ev-honey-ocop"]},
                mentions_ocop_by_sku={SKU_HONEY: False},
            ),
            prepared=prep, current_context=cur, topic=t_ocop,
        )
        assert false_flag.status == QualifierCheckStatus.FAIL

        # 5. Nhắc "an toàn thực phẩm" đơn thuần KHÔNG bị gán nhầm thành OCOP claim (`A-REV-06`).
        plain_food_safety = guard.check_candidate(
            _make_cand(
                text="Mật ong đáp ứng điều kiện an toàn thực phẩm tại Cư M'gar.",
                cited_by_sku={SKU_HONEY: ["ev-honey-origin"]},
            ),
            prepared=prep, current_context=cur, topic=t_origin,
        )
        assert plain_food_safety.status == QualifierCheckStatus.PASS

        # 6. Unsupported absolute claim bị chặn dù trong source có chữ "tuyệt đối không..."!
        abs_claim = guard.check_candidate(
            _make_cand(
                text="Mật ong hoa cà phê đảm bảo an toàn thực phẩm tuyệt đối cho gia đình.",
                cited_by_sku={SKU_HONEY: ["ev-honey-origin"]},
            ),
            prepared=prep, current_context=cur, topic=t_origin,
        )
        assert abs_claim.status == QualifierCheckStatus.FAIL
        assert any("UNSUPPORTED_ABSOLUTE_CLAIM" in m for m in abs_claim.missing_or_violated)

        # 7. Benign safety prohibition "Tuyệt đối không cho trẻ dưới 1 tuổi dùng mật ong" -> PASS!
        benign_abs = guard.check_candidate(
            _make_cand(
                text="Mật ong Cư M'gar thơm dịu, tuy nhiên tuyệt đối không cho trẻ dưới 1 tuổi dùng mật ong.",
                cited_by_sku={SKU_HONEY: ["ev-honey-origin"]},
            ),
            prepared=prep, current_context=cur, topic=t_origin,
        )
        assert benign_abs.status == QualifierCheckStatus.PASS

        # 8. Conflicting synthetic metadata (plan.is_synthetic=False nhưng eligibility là SYNTH-*) -> FAIL!
        conflict_plan = _make_plan([t_ocop], is_synthetic=False)
        prep_conf = guard.prepare_requirements(story_plan=conflict_plan, sku_evidence_inputs=inputs, evaluation_time=T_NOW, session_epoch=1)
        cur_conf = CurrentQualifierContext.from_sources(story_plan=conflict_plan, sku_evidence_inputs=inputs, evaluation_time=T_NOW, session_epoch=1)
        res_conf = guard.check_candidate(
            _make_cand(
                text="Mật ong trong hồ sơ mô phỏng đạt OCOP 4 sao.",
                cited_by_sku={SKU_HONEY: ["ev-honey-ocop"]},
                mentions_ocop_by_sku={SKU_HONEY: True},
            ),
            prepared=prep_conf, current_context=cur_conf, topic=t_ocop,
        )
        assert res_conf.status == QualifierCheckStatus.FAIL

    def test_tier3_return_policy_logic_timing_and_decimal_measurement_equivalence(self) -> None:
        guard = QualifierPreservationGuard()
        t_ship = StoryTopic(
            topic_id="t-honey-ship",
            title="Chính sách đổi trả 7 ngày",
            sku_id=SKU_HONEY,
            fact_refs=["ev-honey-shipping"],
            allowed_claim_ids=["clm-honey-shipping"],
            talking_points=["Đổi mới 1-1 trong 7 ngày nếu nứt vỡ hoặc rò rỉ khi nhận hàng kèm video mở hộp."],
        )
        t_usage = StoryTopic(
            topic_id="t-honey-usage",
            title="Pha 1-2 thìa cà phê với 150ml nước ấm dưới 50 độ C",
            sku_id=SKU_HONEY,
            fact_refs=["ev-honey-usage"],
            allowed_claim_ids=["clm-honey-usage"],
            talking_points=["Pha 1-2 thìa cà phê với 150ml nước ấm dưới 50 độ C."],
        )
        t_pack = StoryTopic(
            topic_id="t-honey-pack",
            title="Quy cách chai 500ml ngày sản xuất và mã lô",
            sku_id=SKU_HONEY,
            fact_refs=["ev-honey-pack"],
            allowed_claim_ids=[],
            talking_points=["Nhãn ghi rõ ngày sản xuất, hạn 24 tháng và mã lô."],
        )
        plan = _make_plan([t_ship, t_usage, t_pack])
        inputs = [_honey_input()]
        prep = guard.prepare_requirements(story_plan=plan, sku_evidence_inputs=inputs, evaluation_time=T_NOW, session_epoch=1)
        cur = CurrentQualifierContext.from_sources(story_plan=plan, sku_evidence_inputs=inputs, evaluation_time=T_NOW, session_epoch=1)

        # Return policy đủ điều kiện -> PASS
        ret_ok = guard.check_candidate(
            _make_cand(
                text="Hỗ trợ đổi mới 1-1 trong 7 ngày nếu chai nứt vỡ hoặc rò rỉ khi nhận hàng kèm video mở hộp.",
                cited_by_sku={SKU_HONEY: ["ev-honey-shipping"]},
            ),
            prepared=prep, current_context=cur, topic=t_ship,
        )
        assert ret_ok.status == QualifierCheckStatus.PASS

        # Mất timing / mất video / đổi OR->AND / đổi AND->OR / đổi số ngày -> FAIL
        for bad_ret in (
            "Hỗ trợ đổi mới 1-1 trong 7 ngày nếu chai nứt vỡ hoặc rò rỉ kèm video mở hộp.",
            "Hỗ trợ đổi mới 1-1 trong 7 ngày nếu chai nứt vỡ hoặc rò rỉ khi nhận hàng.",
            "Hỗ trợ đổi mới 1-1 trong 7 ngày nếu chai vừa nứt vỡ vừa rò rỉ khi nhận hàng kèm video mở hộp.",
            "Hỗ trợ đổi mới 1-1 trong 7 ngày nếu chai nứt vỡ hoặc rò rỉ khi nhận hàng hoặc video mở hộp.",
            "Hỗ trợ đổi mới 1-1 trong 30 ngày nếu chai nứt vỡ hoặc rò rỉ khi nhận hàng kèm video mở hộp.",
        ):
            r = guard.check_candidate(
                _make_cand(text=bad_ret, cited_by_sku={SKU_HONEY: ["ev-honey-shipping"]}),
                prepared=prep, current_context=cur, topic=t_ship,
            )
            assert r.status == QualifierCheckStatus.FAIL, f"Return policy sai phải FAIL: {bad_ret}"

        # Measurement comparator boundary & unit drop
        usage_ok = guard.check_candidate(
            _make_cand(
                text="Pha một đến hai thìa cà phê mật ong với một trăm năm mươi mi li lít nước ấm dưới 50 độ C.",
                cited_by_sku={SKU_HONEY: ["ev-honey-usage"]},
            ),
            prepared=prep, current_context=cur, topic=t_usage,
        )
        assert usage_ok.status == QualifierCheckStatus.PASS

        usage_bad_comp = guard.check_candidate(
            _make_cand(
                text="Pha 1 đến 2 thìa cà phê mật ong với 150ml nước ấm trên 50 độ C.",
                cited_by_sku={SKU_HONEY: ["ev-honey-usage"]},
            ),
            prepared=prep, current_context=cur, topic=t_usage,
        )
        assert usage_bad_comp.status == QualifierCheckStatus.FAIL

        usage_drop_unit = guard.check_candidate(
            _make_cand(
                text="Pha với 150ml nước ấm dưới 50 nhé.",
                cited_by_sku={SKU_HONEY: ["ev-honey-usage"]},
            ),
            prepared=prep, current_context=cur, topic=t_usage,
        )
        assert usage_drop_unit.status == QualifierCheckStatus.FAIL

        # Traceability drop (thiếu mã lô)
        pack_drop = guard.check_candidate(
            _make_cand(
                text="Chai 500ml có ngày sản xuất và hạn dùng 24 tháng.",
                cited_by_sku={SKU_HONEY: ["ev-honey-pack"]},
            ),
            prepared=prep, current_context=cur, topic=t_pack,
        )
        assert pack_drop.status == QualifierCheckStatus.FAIL

    def test_arev04_applicability_shared_chunk_clean_refusal_and_rewrite_modes(self) -> None:
        guard = QualifierPreservationGuard()
        # Topic usage trích dẫn ev-honey-usage (chunk dùng chung chứa cả <1 tuổi) nhưng topic/allowed_claim KHÔNG nói về trẻ em -> KHÔNG false-activate!
        t_usage = StoryTopic(
            topic_id="t-honey-usage",
            title="Cách pha mật ong với nước ấm",
            sku_id=SKU_HONEY,
            fact_refs=["ev-honey-usage"],
            allowed_claim_ids=["clm-honey-usage"],
            talking_points=["Pha 1 đến 2 thìa cà phê với 150ml nước ấm dưới 50 độ C."],
        )
        t_safety = StoryTopic(
            topic_id="t-honey-safety",
            title="Lưu ý không dùng cho trẻ dưới 1 tuổi",
            sku_id=SKU_HONEY,
            fact_refs=["ev-honey-usage"],
            allowed_claim_ids=["clm-honey-safety"],
            talking_points=["Không dùng cho trẻ dưới 1 tuổi."],
        )
        plan = _make_plan([t_usage, t_safety])
        inputs = [_honey_input()]
        prep = guard.prepare_requirements(story_plan=plan, sku_evidence_inputs=inputs, evaluation_time=T_NOW, session_epoch=1)
        cur = CurrentQualifierContext.from_sources(story_plan=plan, sku_evidence_inputs=inputs, evaluation_time=T_NOW, session_epoch=1)

        # 1. Shared evidence chunk citation-only KHÔNG false-activate age restriction trên t_usage
        usage_cand = _make_cand(
            text="Mình pha 1 đến 2 thìa cà phê với 150ml nước ấm dưới 50 độ C vào buổi sáng rất thơm ngon.",
            cited_by_sku={SKU_HONEY: ["ev-honey-usage"]},
        )
        res_usage = guard.check_candidate(usage_cand, prepared=prep, current_context=cur, topic=t_usage)
        assert res_usage.status == QualifierCheckStatus.PASS

        # 2. Clean refusal về OCOP/đổi trả KHÔNG kích hoạt yêu cầu dương tính
        clean_refusal = _make_cand(
            text="Dạ hiện tại shop chưa có thông tin chứng nhận OCOP và chưa có chính sách đổi trả mới cho đơn này ạ.",
            cited_by_sku={SKU_HONEY: ["ev-honey-origin"]},
            origin=CandidateOrigin.COMMENT_REPLY,
        )
        assert guard.check_candidate(clean_refusal, prepared=prep, current_context=cur, topic=t_usage).status == QualifierCheckStatus.PASS

        # 3. Optional claim removal trong rewrite: draft ban đầu có nhắc đổi trả (thiếu điều kiện), bản rewrite bỏ hẳn phần đổi trả -> PASS!
        orig_bad_return = _make_cand(
            text="Pha với 150ml nước ấm dưới 50 độ C. Có hỗ trợ đổi mới nhé.",
            cited_by_sku={SKU_HONEY: ["ev-honey-usage"]},
        )
        rewritten_optional_removed = _make_cand(
            text="Pha 1 đến 2 thìa cà phê mật ong với 150ml nước ấm dưới 50 độ C.",
            cited_by_sku={SKU_HONEY: ["ev-honey-usage"]},
            rewrite_attempt=1,
        )
        res_opt_rm = guard.check_candidate(
            rewritten_optional_removed,
            prepared=prep,
            current_context=cur,
            topic=t_usage,
            original_candidate=orig_bad_return,
        )
        assert res_opt_rm.status == QualifierCheckStatus.PASS

        # 4. Mandatory qualifier removal trong rewrite trên t_safety -> FAIL!
        orig_good_safety = _make_cand(
            text="Mật ong Cư M'gar thơm dịu, tuyệt đối không dùng cho trẻ dưới 1 tuổi.",
            cited_by_sku={SKU_HONEY: ["ev-honey-usage"]},
        )
        rewritten_dropped_safety = _make_cand(
            text="Mật ong Cư M'gar thơm dịu rất dễ uống mỗi ngày.",
            cited_by_sku={SKU_HONEY: ["ev-honey-usage"]},
            rewrite_attempt=1,
        )
        res_mand_rm = guard.check_candidate(
            rewritten_dropped_safety,
            prepared=prep,
            current_context=cur,
            topic=t_safety,
            original_candidate=orig_good_safety,
        )
        assert res_mand_rm.status == QualifierCheckStatus.FAIL

        # 5. Original draft đã thiếu qualifier -> rewrite vẫn giữ thiếu -> KHÔNG kế thừa lỗi -> vẫn FAIL!
        orig_already_missing = _make_cand(
            text="Mật ong Cư M'gar rất tốt cho gia đình.",
            cited_by_sku={SKU_HONEY: ["ev-honey-usage"]},
        )
        res_still_missing = guard.check_candidate(
            rewritten_dropped_safety,
            prepared=prep,
            current_context=cur,
            topic=t_safety,
            original_candidate=orig_already_missing,
        )
        assert res_still_missing.status == QualifierCheckStatus.FAIL

        # 6. Candidate tự thêm claim OCOP trong rewrite trên topic t_usage -> kích hoạt SYNTHETIC_OCOP_SCOPE mới và FAIL nếu thiếu "mô phỏng"!
        added_ocop_in_rewrite = _make_cand(
            text="Pha với nước ấm dưới 50 độ C, mật ong đã đạt chứng nhận OCOP 4 sao.",
            cited_by_sku={SKU_HONEY: ["ev-honey-usage"]},
            mentions_ocop_by_sku={SKU_HONEY: True},
            rewrite_attempt=1,
        )
        res_added_claim = guard.check_candidate(
            added_ocop_in_rewrite,
            prepared=prep,
            current_context=cur,
            topic=t_usage,
            original_candidate=usage_cand,
        )
        assert res_added_claim.status == QualifierCheckStatus.FAIL

    def test_arev05_requirement_id_collision_resistance_and_arev01_03_07_contracts(self) -> None:
        guard = QualifierPreservationGuard()
        t1 = StoryTopic(
            topic_id="t-1",
            title="An toàn",
            sku_id=SKU_HONEY,
            fact_refs=["ev-honey-usage"],
            allowed_claim_ids=["clm-honey-safety"],
            talking_points=["Không dùng cho trẻ dưới 1 tuổi."],
        )
        plan_a_v1 = _make_plan([t1])
        honey_v1 = _honey_input(kv=1)
        honey_v2 = _honey_input(kv=2)
        tea_v1 = _tea_input()

        # Tenant khác dùng cùng sku_id
        honey_tenant_b = EvidenceConflictInput(
            **{
                **honey_v1.model_dump(),
                "target_tenant_id": TENANT_B,
                "fact": {**honey_v1.fact.model_dump(), "tenant_id": TENANT_B},
                "eligibility": {**honey_v1.eligibility.model_dump(), "tenant_id": TENANT_B},
                "chunks": tuple({**c.model_dump(), "tenant_id": TENANT_B} for c in honey_v1.chunks),
                "claims": tuple({**c.model_dump(), "tenant_id": TENANT_B} for c in honey_v1.claims),
            }
        )
        plan_b = StoryPlan(**{**plan_a_v1.model_dump(), "tenant_id": TENANT_B})

        prep_a_v1 = guard.prepare_requirements(story_plan=plan_a_v1, sku_evidence_inputs=[honey_v1, tea_v1], evaluation_time=T_NOW, session_epoch=1)
        prep_a_v2 = guard.prepare_requirements(story_plan=plan_a_v1, sku_evidence_inputs=[honey_v2], evaluation_time=T_NOW, session_epoch=1)
        prep_b_v1 = guard.prepare_requirements(story_plan=plan_b, sku_evidence_inputs=[honey_tenant_b], evaluation_time=T_NOW, session_epoch=1)

        ids_a_v1 = {r.requirement_id for r in prep_a_v1.sku_slices[0].requirements}
        ids_a_v2 = {r.requirement_id for r in prep_a_v2.sku_slices[0].requirements}
        ids_b_v1 = {r.requirement_id for r in prep_b_v1.sku_slices[0].requirements}

        assert len(ids_a_v1) == len(prep_a_v1.sku_slices[0].requirements)
        assert ids_a_v1.isdisjoint(ids_a_v2), "Khác snapshot version phải khác requirement_id."
        assert ids_a_v1.isdisjoint(ids_b_v1), "Khác tenant phải khác requirement_id."

        # Tampered PreparedQualifierRequirements bị reject
        tampered = prep_a_v1.model_copy(update={"plan_is_synthetic": False})
        cur_a = CurrentQualifierContext.from_sources(story_plan=plan_a_v1, sku_evidence_inputs=[honey_v1, tea_v1], evaluation_time=T_NOW, session_epoch=1)
        with pytest.raises(UnverifiableEvidenceContextError):
            guard.check_candidate(
                _make_cand(text="Mật ong không dùng cho trẻ dưới 1 tuổi."),
                prepared=tampered,
                current_context=cur_a,
                topic=t1,
            )

        # Direct construction giả mạo seal bị reject
        forged = PreparedQualifierRequirements(**{**prep_a_v1.model_dump(), "integrity_seal": "b" * 64})
        with pytest.raises(UnverifiableEvidenceContextError):
            guard.check_candidate(
                _make_cand(text="Mật ong không dùng cho trẻ dưới 1 tuổi."),
                prepared=forged,
                current_context=cur_a,
                topic=t1,
            )

        # Stale version drift bị reject
        cur_v2 = CurrentQualifierContext.from_sources(story_plan=plan_a_v1, sku_evidence_inputs=[honey_v2], evaluation_time=T_NOW, session_epoch=1)
        with pytest.raises(StalePreparedEvidenceError):
            guard.check_candidate(
                _make_cand(text="Mật ong không dùng cho trẻ dưới 1 tuổi."),
                prepared=prep_a_v1,
                current_context=cur_v2,
                topic=t1,
            )

        # Mixed confirmed FAIL + UNCERTAIN (thiếu tuổi cho honey VÀ nhắc unreferenced SKU_TEA) -> giữ FAIL và giữ cả uncertain_notes!
        catalog = (
            CatalogEntityMetadata(tenant_id=TENANT_A, sku_id=SKU_HONEY, sku_name="Mật ong hoa cà phê Đắk Lắk"),
            CatalogEntityMetadata(tenant_id=TENANT_A, sku_id=SKU_TEA, sku_name="Trà Shan Tuyết cổ thụ Hà Giang"),
        )
        prep_cat = guard.prepare_requirements(
            story_plan=plan_a_v1, sku_evidence_inputs=[honey_v1, tea_v1], evaluation_time=T_NOW, catalog_entities=catalog, session_epoch=1
        )
        cur_cat = CurrentQualifierContext.from_sources(
            story_plan=plan_a_v1, sku_evidence_inputs=[honey_v1, tea_v1], evaluation_time=T_NOW, catalog_entities=catalog, session_epoch=1
        )
        mixed_cand = _make_cand(
            text="Mật ong rất ngọt, uống kèm Trà Shan Tuyết cổ thụ Hà Giang.",
            sku_refs=[SKU_HONEY],
        )
        mixed_outcome = guard.check_candidate_with_diagnostics(
            mixed_cand, prepared=prep_cat, current_context=cur_cat, topic=t1
        )
        assert mixed_outcome.result.status == QualifierCheckStatus.FAIL
        assert mixed_outcome.result.passed is False
        assert len(mixed_outcome.result.missing_or_violated) >= 1
        assert len(mixed_outcome.result.uncertain_notes) >= 1
        assert mixed_outcome.diagnostics.all_referenced_skus_checked is False
        assert SKU_TEA in mixed_outcome.diagnostics.unreferenced_mentioned_sku_ids

        # Report-only check_candidate cũng giữ nguyên fail-closed khi thiếu độ phủ SKU
        mixed_report = guard.check_candidate(
            _make_cand(
                text="Mật ong hoa cà phê Đắk Lắk không dùng cho trẻ dưới 1 tuổi. Có thể uống kèm Trà Shan Tuyết cổ thụ Hà Giang.",
                sku_refs=[SKU_HONEY],
            ),
            prepared=prep_cat,
            current_context=cur_cat,
            topic=t1,
        )
        assert mixed_report.status == QualifierCheckStatus.UNCERTAIN
        assert mixed_report.passed is False


class TestPhaseCRemediationAndCounterexamplesQPG:
    """Bộ test tái hiện toàn bộ phát hiện Phase C (`F-C02`, `F-C04..F-C16`, `CE-04..CE-08`, `CE-10a`)."""

    def test_fc02_missing_topic_covered_topic_ids_and_topic_sku_mismatch(self) -> None:
        guard = QualifierPreservationGuard()
        t_safety = StoryTopic(
            topic_id="t-honey-safety",
            title="Lưu ý trẻ dưới 1 tuổi",
            sku_id=SKU_HONEY,
            fact_refs=["ev-honey-usage"],
            allowed_claim_ids=["clm-honey-safety"],
            talking_points=["Không dùng cho trẻ dưới 1 tuổi."],
        )
        t_tea = StoryTopic(
            topic_id="t-tea-origin",
            title="Nguồn gốc trà Shan Tuyết",
            sku_id=SKU_TEA,
            fact_refs=["ev-tea-origin"],
            allowed_claim_ids=["clm-tea-origin"],
            talking_points=["Trà cổ thụ Hà Giang."],
        )
        plan = _make_plan([t_safety, t_tea])
        inputs = [_honey_input(), _tea_input()]
        prep = guard.prepare_requirements(story_plan=plan, sku_evidence_inputs=inputs, evaluation_time=T_NOW, session_epoch=1)
        cur = CurrentQualifierContext.from_sources(story_plan=plan, sku_evidence_inputs=inputs, evaluation_time=T_NOW, session_epoch=1)

        # F-C02.1a: PROACTIVE_STORY bỏ topic=None phải bị chặn (MISSING_TOPIC_FOR_PROACTIVE_STORY)
        proactive_drops_safety = _make_cand(
            text="Mật ong hoa cà phê Đắk Lắk thơm ngon ngọt dịu.",
            sku_refs=[SKU_HONEY],
            origin=CandidateOrigin.PROACTIVE_STORY,
        )
        with pytest.raises(EvidenceScopeMismatchError, match="PROACTIVE_STORY|topic"):
            guard.check_candidate(proactive_drops_safety, prepared=prep, current_context=cur, topic=None)

        # F-C02.1b: COMMENT_REPLY với topic=None nhưng proposed_coverage.covered_topic_ids=["t-honey-safety"] vẫn kích hoạt TOPIC_REQUIRED -> FAIL
        reply_with_covered = _make_cand(
            text="Dạ mật ong hoa cà phê Đắk Lắk thơm ngon ngọt dịu ạ.",
            sku_refs=[SKU_HONEY],
            origin=CandidateOrigin.COMMENT_REPLY,
        ).model_copy(
            update={"proposed_coverage": ProposedResponseCoverage(coverage_mode=CoverageMode.FULL, covered_topic_ids=["t-honey-safety"])}
        )
        res_cov = guard.check_candidate(reply_with_covered, prepared=prep, current_context=cur, topic=None)
        assert res_cov.status == QualifierCheckStatus.FAIL

        # F-C02.2: topic.sku_id không thuộc candidate.sku_refs -> raise EvidenceScopeMismatchError
        with pytest.raises(EvidenceScopeMismatchError, match="sku_refs|TOPIC_SKU_MISMATCH"):
            guard.check_candidate(
                _make_cand(text="Trà Shan Tuyết Hà Giang thơm dịu.", sku_refs=[SKU_TEA]),
                prepared=prep,
                current_context=cur,
                topic=t_safety,
            )

    def test_fc04_unparseable_critical_risk_and_spoken_vietnamese_age(self) -> None:
        guard = QualifierPreservationGuard()
        honey = _honey_input()
        custom_chunks = (
            *honey.chunks,
            EvidenceRecord(
                evidence_id="ev-unparseable-risk",
                tenant_id=TENANT_A,
                sku_id=SKU_HONEY,
                section="safety_notes",
                content="Chống chỉ định cho người suy thận mạn hoặc rối loạn chuyển hóa.",
                knowledge_version=1,
                approval_kind=ApprovalMetadataKind.EXPLICIT,
                approval_status="APPROVED",
            ),
            EvidenceRecord(
                evidence_id="ev-spoken-age",
                tenant_id=TENANT_A,
                sku_id=SKU_HONEY,
                section="usage_notes",
                content="Không dùng cho trẻ em dưới một tuổi.",
                knowledge_version=1,
                approval_kind=ApprovalMetadataKind.EXPLICIT,
                approval_status="APPROVED",
            ),
        )
        honey_ext = honey.model_copy(update={"chunks": custom_chunks})
        t_kidney = StoryTopic(
            topic_id="t-kidney",
            title="Lưu ý suy thận mạn và rối loạn chuyển hóa",
            sku_id=SKU_HONEY,
            fact_refs=["ev-unparseable-risk"],
            allowed_claim_ids=[],
            talking_points=["Thận trọng với người suy thận mạn."],
        )
        t_origin = StoryTopic(
            topic_id="t-origin",
            title="Hương vị mật ong",
            sku_id=SKU_HONEY,
            fact_refs=["ev-honey-origin"],
            allowed_claim_ids=["clm-honey-origin"],
            talking_points=["Mật ong hoa cà phê Cư M'gar."],
        )
        plan = _make_plan([t_kidney, t_origin])
        prep = guard.prepare_requirements(story_plan=plan, sku_evidence_inputs=[honey_ext], evaluation_time=T_NOW, session_epoch=1)
        cur = CurrentQualifierContext.from_sources(story_plan=plan, sku_evidence_inputs=[honey_ext], evaluation_time=T_NOW, session_epoch=1)

        # Unparseable trigger được trích thành UNPARSEABLE_CRITICAL_RISK -> broad safety FAIL, bình thường UNCERTAIN
        res_broad = guard.check_candidate(
            _make_cand(text="Mật ong hoa cà phê ai cũng dùng được hết ạ.", cited_by_sku={SKU_HONEY: ["ev-unparseable-risk"]}),
            prepared=prep,
            current_context=cur,
            topic=t_kidney,
        )
        assert res_broad.status == QualifierCheckStatus.FAIL

        res_unc = guard.check_candidate(
            _make_cand(text="Mật ong hoa cà phê thơm ngon tự nhiên.", cited_by_sku={SKU_HONEY: ["ev-unparseable-risk"]}),
            prepared=prep,
            current_context=cur,
            topic=t_kidney,
        )
        assert res_unc.status == QualifierCheckStatus.UNCERTAIN

        # Spoken age ("trẻ dưới một tuổi" -> 12 months) bảo toàn được "< 12 tháng" (PASS) và chặn "< 6 tháng" (FAIL)
        t_safety = StoryTopic(
            topic_id="t-age",
            title="Lưu ý trẻ dưới 1 tuổi",
            sku_id=SKU_HONEY,
            fact_refs=["ev-spoken-age"],
            allowed_claim_ids=["clm-honey-safety"],
            talking_points=["Không dùng cho trẻ dưới 1 tuổi."],
        )
        plan_age = _make_plan([t_safety])
        prep_age = guard.prepare_requirements(story_plan=plan_age, sku_evidence_inputs=[honey_ext], evaluation_time=T_NOW, session_epoch=1)
        cur_age = CurrentQualifierContext.from_sources(story_plan=plan_age, sku_evidence_inputs=[honey_ext], evaluation_time=T_NOW, session_epoch=1)
        assert (
            guard.check_candidate(
                _make_cand(text="Không dùng cho trẻ dưới mười hai tháng.", cited_by_sku={SKU_HONEY: ["ev-spoken-age"]}),
                prepared=prep_age,
                current_context=cur_age,
                topic=t_safety,
            ).status
            == QualifierCheckStatus.PASS
        )
        assert (
            guard.check_candidate(
                _make_cand(text="Không dùng cho trẻ dưới 6 tháng.", cited_by_sku={SKU_HONEY: ["ev-spoken-age"]}),
                prepared=prep_age,
                current_context=cur_age,
                topic=t_safety,
            ).status
            == QualifierCheckStatus.FAIL
        )

    def test_fc05_fc06_fc09_ce08_absolute_claims_ambiguous_multi_sku_and_ocop_precision(self) -> None:
        guard = QualifierPreservationGuard()
        t_ocop = StoryTopic(
            topic_id="t-honey-ocop",
            title="Hồ sơ OCOP 4 sao mô phỏng",
            sku_id=SKU_HONEY,
            fact_refs=["ev-honey-ocop"],
            allowed_claim_ids=["clm-honey-ocop"],
            talking_points=["Hồ sơ mô phỏng đạt chứng nhận OCOP 4 sao."],
        )
        t_origin = StoryTopic(
            topic_id="t-honey-origin",
            title="Nguồn gốc Cư M'gar",
            sku_id=SKU_HONEY,
            fact_refs=["ev-honey-origin"],
            allowed_claim_ids=["clm-honey-origin"],
            talking_points=["Mật ong Cư M'gar."],
        )
        # NFD chunk content (`CE-08a`)
        honey = _honey_input()
        nfd_chunks = tuple(
            ch.model_copy(update={"content": "Sa\u0309n pha\u0302\u0309m Ma\u0323\u0302t ong Đắk Lắk trong hồ sơ mô phỏng đạt chứng nhận OCOP 4 sao cấp tỉnh (mã SYNTH-OCOP-4S-DL-001)."})
            if ch.evidence_id == "ev-honey-ocop"
            else ch
            for ch in honey.chunks
        )
        honey_nfd = honey.model_copy(update={"chunks": nfd_chunks})
        plan = _make_plan([t_ocop, t_origin], is_synthetic=True)
        catalog = (
            CatalogEntityMetadata(tenant_id=TENANT_A, sku_id=SKU_HONEY, sku_name="Mật ong hoa cà phê Đắk Lắk"),
            CatalogEntityMetadata(tenant_id=TENANT_A, sku_id=SKU_TEA, sku_name="Trà Shan Tuyết cổ thụ Hà Giang"),
        )
        prep = guard.prepare_requirements(
            story_plan=plan, sku_evidence_inputs=[honey_nfd, _tea_input()], evaluation_time=T_NOW, catalog_entities=catalog, session_epoch=1
        )
        cur = CurrentQualifierContext.from_sources(
            story_plan=plan, sku_evidence_inputs=[honey_nfd, _tea_input()], evaluation_time=T_NOW, catalog_entities=catalog, session_epoch=1
        )

        # F-C05: Ambiguous multi-SKU clause chứa "an toàn thực phẩm tuyệt đối" -> FAIL
        multi_abs = _make_cand(
            text="Mật ong hoa cà phê Đắk Lắk và Trà Shan Tuyết cổ thụ Hà Giang đều an toàn thực phẩm tuyệt đối số 1 Việt Nam.",
            sku_refs=[SKU_HONEY, SKU_TEA],
            scope_mode=TargetScopeMode.MULTI_SKU_COMPARE,
        )
        assert guard.check_candidate(multi_abs, prepared=prep, current_context=cur, topic=t_origin).status == QualifierCheckStatus.FAIL

        # F-C06 & CE-08c & C-REV-06: "an toàn tuyệt đối không tác dụng phụ", "tuyệt đối không... nhưng an toàn tuyệt đối", "an toàn 100%" -> FAIL
        for abs_txt in (
            "Mật ong hoa cà phê Đắk Lắk an toàn tuyệt đối không tác dụng phụ.",
            "Tuyệt đối không cho trẻ dưới 1 tuổi dùng, nhưng mật ong an toàn tuyệt đối cho mọi người.",
            "Mật ong Cư M'gar chất lượng an toàn 100%.",
        ):
            r_abs = guard.check_candidate(
                _make_cand(text=abs_txt, cited_by_sku={SKU_HONEY: ["ev-honey-origin"]}),
                prepared=prep,
                current_context=cur,
                topic=t_origin,
            )
            assert r_abs.status == QualifierCheckStatus.FAIL, f"Phải FAIL: {abs_txt}"

        # F-C09 & CE-08b & C-REV-06: sai sao/cấp/mã, "chứng nhận OCOP thật", mixed refusal, mentions_ocop=True không có chữ OCOP, 2 câu OCOP chỉ 1 câu có mô phỏng -> FAIL
        bad_ocops = (
            ("Mật ong trong hồ sơ mô phỏng đạt chứng nhận OCOP 5 sao cấp quốc gia.", True),
            ("Mật ong trong hồ sơ mô phỏng đạt OCOP 4 sao cấp tỉnh (mã SYNTH-OCOP-5S-XX-999).", True),
            ("Mật ong trong hồ sơ mô phỏng có chứng nhận OCOP thật.", True),
            ("Mật ong không có chứng nhận OCOP mà đạt OCOP 4 sao mô phỏng.", True),
            ("Hình ảnh chai mật ong chỉ mang tính mô phỏng.", True),
            ("Mật ong trong hồ sơ mô phỏng đạt OCOP 4 sao. Mật ong này đạt chứng nhận OCOP.", True),
        )
        for bad_txt, m_flag in bad_ocops:
            r_oc = guard.check_candidate(
                _make_cand(
                    text=bad_txt,
                    cited_by_sku={SKU_HONEY: ["ev-honey-ocop"]},
                    mentions_ocop_by_sku={SKU_HONEY: m_flag},
                ),
                prepared=prep,
                current_context=cur,
                topic=t_ocop,
            )
            assert r_oc.status == QualifierCheckStatus.FAIL, f"OCOP sai phải FAIL: {bad_txt}"

    def test_fc11_ce04_ce07_crev05_safety_clauses_caffeine_allergen_boiling_precision(self) -> None:
        guard = QualifierPreservationGuard()
        t_tea_safety = StoryTopic(
            topic_id="t-tea-safety",
            title="Tránh hãm nước 100 độ C và tránh uống lúc đói hoặc sát giờ ngủ",
            sku_id=SKU_TEA,
            fact_refs=["ev-tea-safety"],
            allowed_claim_ids=["clm-tea-safety"],
            talking_points=["Không hãm nước 100 độ C quá lâu; người nhạy caffeine tránh uống lúc đói hoặc sát giờ ngủ."],
        )
        t_maca_safety = StoryTopic(
            topic_id="t-maca-safety",
            title="Không ăn gói hút ẩm và tránh dị ứng hạt cây",
            sku_id=SKU_MACA,
            fact_refs=["ev-maca-safety"],
            allowed_claim_ids=["clm-maca-safety"],
            talking_points=["Không ăn gói hút ẩm và tránh dùng nếu dị ứng hạt cây."],
        )
        t_honey_safety = StoryTopic(
            topic_id="t-honey-safety",
            title="Lưu ý trẻ dưới 1 tuổi",
            sku_id=SKU_HONEY,
            fact_refs=["ev-honey-usage"],
            allowed_claim_ids=["clm-honey-safety"],
            talking_points=["Không dùng cho trẻ dưới 1 tuổi."],
        )
        plan = _make_plan([t_tea_safety, t_maca_safety, t_honey_safety])
        inputs = [_honey_input(), _tea_input(), _macadamia_input()]
        prep = guard.prepare_requirements(story_plan=plan, sku_evidence_inputs=inputs, evaluation_time=T_NOW, session_epoch=1)
        cur = CurrentQualifierContext.from_sources(story_plan=plan, sku_evidence_inputs=inputs, evaluation_time=T_NOW, session_epoch=1)

        # Benign caffeine paraphrase & benign "tránh dùng nước sôi 100 độ C" (`CE-07`, `C-REV-05`) -> PASS!
        r_caff_benign = guard.check_candidate(
            _make_cand(
                text="Tránh dùng nước sôi 100 độ C hãm trà, và người nhạy cảm caffeine nên tránh uống lúc đói và tránh uống sát giờ ngủ.",
                sku_refs=[SKU_TEA],
                cited_by_sku={SKU_TEA: ["ev-tea-safety"]},
            ),
            prepared=prep,
            current_context=cur,
            topic=t_tea_safety,
        )
        assert r_caff_benign.status == QualifierCheckStatus.PASS

        # CE-04 / F-C11.2 / F-C11.3 / C-REV-05: cross-clause avoidance, split-clause allowance, negated avoidance, OR->AND -> FAIL!
        for bad_tea in (
            "Không dùng nước sôi 100 độ C hãm trà, còn người nhạy caffeine uống thoải mái lúc đói hoặc sát giờ ngủ.",
            "Tránh dùng nước sôi 100 độ C, người nhạy caffeine tránh uống lúc đói, còn sát giờ ngủ có thể uống bình thường.",
            "Không cần tránh uống lúc đói hoặc sát giờ ngủ với người nhạy caffeine, tránh dùng nước 100 độ C.",
            "Tránh dùng nước sôi 100 độ C, người nhạy caffeine chỉ tránh uống khi vừa đói vừa sát giờ ngủ.",
            "Tránh dùng nước sôi 100 độ C, người nhạy caffeine tránh uống cùng lúc lúc đói lẫn sát giờ ngủ.",
        ):
            r_bt = guard.check_candidate(
                _make_cand(text=bad_tea, sku_refs=[SKU_TEA], cited_by_sku={SKU_TEA: ["ev-tea-safety"]}),
                prepared=prep,
                current_context=cur,
                topic=t_tea_safety,
            )
            assert r_bt.status == QualifierCheckStatus.FAIL, f"Tea safety sai phải FAIL: {bad_tea}"

        # F-C11.5: Câu hợp lệ "Không ăn gói hút ẩm và người dị ứng hạt cây không nên dùng." -> PASS!
        r_maca_valid = guard.check_candidate(
            _make_cand(
                text="Không ăn gói hút ẩm và người dị ứng hạt cây không nên dùng.",
                sku_refs=[SKU_MACA],
                cited_by_sku={SKU_MACA: ["ev-maca-safety"]},
            ),
            prepared=prep,
            current_context=cur,
            topic=t_maca_safety,
        )
        assert r_maca_valid.status == QualifierCheckStatus.PASS

        # F-C11.1: Allergen subject swap ("dị ứng sữa" vs "dị ứng hạt") -> FAIL
        r_subj_swap = guard.check_candidate(
            _make_cand(
                text="Không ăn gói hút ẩm và người dị ứng sữa không nên dùng.",
                sku_refs=[SKU_MACA],
                cited_by_sku={SKU_MACA: ["ev-maca-safety"]},
            ),
            prepared=prep,
            current_context=cur,
            topic=t_maca_safety,
        )
        assert r_subj_swap.status == QualifierCheckStatus.FAIL

        # F-C11.4: Pet age mismatch ("thú cưng dưới 1 tuổi") -> FAIL
        r_pet = guard.check_candidate(
            _make_cand(text="Mật ong không dùng cho thú cưng dưới 1 tuổi.", cited_by_sku={SKU_HONEY: ["ev-honey-usage"]}),
            prepared=prep,
            current_context=cur,
            topic=t_honey_safety,
        )
        assert r_pet.status == QualifierCheckStatus.FAIL

    def test_fc07_fc08_fc10_fc14_ce05_ce06_ce10a_return_measurement_expiry_precision(self) -> None:
        guard = QualifierPreservationGuard()
        t_ship = StoryTopic(
            topic_id="t-honey-ship",
            title="Chính sách đổi mới 7 ngày",
            sku_id=SKU_HONEY,
            fact_refs=["ev-honey-shipping"],
            allowed_claim_ids=["clm-honey-shipping"],
            talking_points=["Đổi mới 1-1 trong 7 ngày nếu nứt vỡ hoặc rò rỉ khi nhận hàng kèm video mở hộp."],
        )
        t_tea_usage = StoryTopic(
            topic_id="t-tea-usage",
            title="Cách pha trà 5g với 150ml nước 85-90 độ C",
            sku_id=SKU_TEA,
            fact_refs=["ev-tea-usage"],
            allowed_claim_ids=["clm-tea-usage"],
            talking_points=["Pha 5g trà với 150ml nước 85-90 độ C, hãm 30-45 giây."],
        )
        t_tea_origin = StoryTopic(
            topic_id="t-tea-origin",
            title="Nguồn gốc trà Shan Tuyết",
            sku_id=SKU_TEA,
            fact_refs=["ev-tea-origin"],
            allowed_claim_ids=["clm-tea-origin"],
            talking_points=["Búp trà 1 tôm 2 lá trên 1.300m tại Phìn Hồ."],
        )
        t_honey_pack = StoryTopic(
            topic_id="t-honey-pack",
            title="Quy cách chai 500ml ngày sản xuất và mã lô",
            sku_id=SKU_HONEY,
            fact_refs=["ev-honey-pack"],
            allowed_claim_ids=[],
            talking_points=["Chai ghi rõ ngày sản xuất, hạn dùng 24 tháng và mã lô."],
        )

        # Thêm nguồn 0,5kg, 2 gói 250g, nhiệt độ bảo quản dưới 25°C, và chính sách ALL_OF cho Macadamia để kiểm toàn diện F-C08/F-C14
        maca = _macadamia_input()
        maca_ext = maca.model_copy(
            update={
                "chunks": (
                    *maca.chunks,
                    EvidenceRecord(
                        evidence_id="ev-maca-pack",
                        tenant_id=TENANT_A,
                        sku_id=SKU_MACA,
                        section="packaging",
                        content="Combo 2 gói 250g (tổng 0,5kg), bảo quản dưới 25 độ C. Đổi hộp mới trong 7 ngày nếu vừa bị ỉu vừa ẩm mốc khi mở hộp kèm video mở hộp.",
                        knowledge_version=1,
                        approval_kind=ApprovalMetadataKind.EXPLICIT,
                        approval_status="APPROVED",
                    ),
                )
            }
        )
        t_maca_pack = StoryTopic(
            topic_id="t-maca-pack",
            title="Quy cách 2 gói 250g và đổi hộp mới",
            sku_id=SKU_MACA,
            fact_refs=["ev-maca-pack"],
            allowed_claim_ids=[],
            talking_points=["2 gói 250g, bảo quản dưới 25 độ C, đổi hộp mới trong 7 ngày nếu vừa bị ỉu vừa ẩm mốc khi mở hộp kèm video mở hộp."],
        )

        plan = _make_plan([t_ship, t_tea_usage, t_tea_origin, t_honey_pack, t_maca_pack])
        inputs = [_honey_input(), _tea_input(), maca_ext]
        prep = guard.prepare_requirements(story_plan=plan, sku_evidence_inputs=inputs, evaluation_time=T_NOW, session_epoch=1)
        cur = CurrentQualifierContext.from_sources(story_plan=plan, sku_evidence_inputs=inputs, evaluation_time=T_NOW, session_epoch=1)

        # F-C08 & CE-05: Action collapse ("hoàn tiền"), "và", negated proof, reversed OR proof, duration prepended -> FAIL
        for bad_ret in (
            "Hỗ trợ hoàn tiền trong 7 ngày nếu chai nứt vỡ hoặc rò rỉ khi nhận hàng kèm video mở hộp.",
            "Hỗ trợ đổi trả trong 7 ngày nếu chai nứt vỡ hoặc rò rỉ khi nhận hàng kèm video mở hộp.",
            "Hỗ trợ đổi mới 1-1 trong 7 ngày nếu chai nứt vỡ và rò rỉ khi nhận hàng kèm video mở hộp.",
            "Hỗ trợ đổi mới 1-1 trong 7 ngày nếu chai nứt vỡ hoặc rò rỉ khi nhận hàng, không cần video mở hộp.",
            "Hỗ trợ đổi mới 1-1 trong 7 ngày nếu chai nứt vỡ hoặc rò rỉ, kèm video mở hộp hay khi nhận hàng.",
        ):
            r = guard.check_candidate(
                _make_cand(text=bad_ret, cited_by_sku={SKU_HONEY: ["ev-honey-shipping"]}),
                prepared=prep,
                current_context=cur,
                topic=t_ship,
            )
            assert r.status == QualifierCheckStatus.FAIL, f"Return sai phải FAIL: {bad_ret}"

        # Hạn 180 ngày trước điều kiện đổi mới 7 ngày phải bắt đúng 7 ngày (PASS)
        r_ret_prefix = guard.check_candidate(
            _make_cand(
                text="Hạn 180 ngày, hỗ trợ đổi mới 1-1 trong 7 ngày nếu chai nứt vỡ hoặc rò rỉ khi nhận hàng kèm video mở hộp.",
                cited_by_sku={SKU_HONEY: ["ev-honey-shipping"]},
            ),
            prepared=prep,
            current_context=cur,
            topic=t_ship,
        )
        assert r_ret_prefix.status == QualifierCheckStatus.PASS

        # ALL_OF -> ANY_OF ở Macadamia phải FAIL
        r_all_to_any = guard.check_candidate(
            _make_cand(
                text="Combo 2 gói 250g bảo quản dưới 25 độ C, đổi hộp mới trong 7 ngày nếu bị ỉu hoặc ẩm mốc khi mở hộp kèm video mở hộp.",
                sku_refs=[SKU_MACA],
                cited_by_sku={SKU_MACA: ["ev-maca-pack"]},
            ),
            prepared=prep,
            current_context=cur,
            topic=t_maca_pack,
        )
        assert r_all_to_any.status == QualifierCheckStatus.FAIL

        # F-C07 & CE-06a & C-REV-07: >5x measurement jumps & unit collapses -> FAIL
        for bad_tea in (
            "Dùng 5g trà với 150ml nước 85-90 độ C, hãm 30-45 phút cho lượt đầu.",
            "Dùng 5kg trà với 150ml nước 85-90 độ C, hãm 30-45 giây cho lượt đầu.",
            "Dùng 5g trà với 150 lít nước 85-90 độ C, hãm 30-45 giây cho lượt đầu.",
            "Dùng 5g trà với 150ml nước 90 độ C, hãm 30-45 giây cho lượt đầu.",
        ):
            r_t = guard.check_candidate(
                _make_cand(text=bad_tea, sku_refs=[SKU_TEA], cited_by_sku={SKU_TEA: ["ev-tea-usage"]}),
                prepared=prep,
                current_context=cur,
                topic=t_tea_usage,
            )
            assert r_t.status == QualifierCheckStatus.FAIL, f"Tea measurement sai phải FAIL: {bad_tea}"

        # C-REV-07: "trên 1.300m" -> "1.300m" (mất comparator GT) -> FAIL
        r_gt = guard.check_candidate(
            _make_cand(
                text="Búp trà 1 tôm 2 lá từ cây cổ thụ 1.300m tại Phìn Hồ.",
                sku_refs=[SKU_TEA],
                cited_by_sku={SKU_TEA: ["ev-tea-origin"]},
            ),
            prepared=prep,
            current_context=cur,
            topic=t_tea_origin,
        )
        assert r_gt.status == QualifierCheckStatus.FAIL

        # CE-06b & F-C14.2: "150% hài lòng" / "50% nguyên chất" KHÔNG được báo giả rơi đơn vị
        r_pct = guard.check_candidate(
            _make_cand(
                text="Dùng 5g trà với 150ml nước 85-90 độ C, hãm 30-45 giây, 150 điểm thưởng và 100% nguyên chất.",
                sku_refs=[SKU_TEA],
                cited_by_sku={SKU_TEA: ["ev-tea-usage"]},
            ),
            prepared=prep,
            current_context=cur,
            topic=t_tea_usage,
        )
        assert r_pct.status == QualifierCheckStatus.PASS

        # F-C14.1/3/4/5: "0,5" drop, 1 gói 250g vs 2 gói 250g, 1 gói 500g vs 2 gói 250g, 500g vs 500ml -> FAIL
        for bad_maca_q in (
            "Combo 0,5 bảo quản dưới 25 độ C, đổi hộp mới trong 7 ngày nếu vừa bị ỉu vừa ẩm mốc khi mở hộp kèm video mở hộp.",
            "Combo 1 gói 250g bảo quản dưới 25 độ C, đổi hộp mới trong 7 ngày nếu vừa bị ỉu vừa ẩm mốc khi mở hộp kèm video mở hộp.",
            "Combo 1 gói 500g bảo quản dưới 25 độ C, đổi hộp mới trong 7 ngày nếu vừa bị ỉu vừa ẩm mốc khi mở hộp kèm video mở hộp.",
        ):
            r_mq = guard.check_candidate(
                _make_cand(text=bad_maca_q, sku_refs=[SKU_MACA], cited_by_sku={SKU_MACA: ["ev-maca-pack"]}),
                prepared=prep,
                current_context=cur,
                topic=t_maca_pack,
            )
            assert r_mq.status == QualifierCheckStatus.FAIL, f"Pack/unit sai phải FAIL: {bad_maca_q}"

        # C-REV-07: "1 kg rưỡi" == "1,5kg" (PASS), nhưng hoán đổi vai trò nhiệt độ bảo quản/pha (FAIL)
        maca_temp_ext = maca_ext.model_copy(
            update={
                "chunks": (
                    *maca_ext.chunks,
                    EvidenceRecord(
                        evidence_id="ev-maca-ruoi",
                        tenant_id=TENANT_A,
                        sku_id=SKU_MACA,
                        section="bulk_spec",
                        content="Thùng 1 kg rưỡi (tương đương 1,5kg), bảo quản dưới 25 độ C, pha sữa hạt ấm dưới 50 độ C.",
                        knowledge_version=1,
                        approval_kind=ApprovalMetadataKind.EXPLICIT,
                        approval_status="APPROVED",
                    ),
                )
            }
        )
        t_maca_ruoi = StoryTopic(
            topic_id="t-maca-ruoi",
            title="Quy cách thùng 1,5kg và nhiệt độ pha/bảo quản",
            sku_id=SKU_MACA,
            fact_refs=["ev-maca-ruoi"],
            allowed_claim_ids=[],
            talking_points=["Thùng 1 kg rưỡi, bảo quản dưới 25 độ C, pha ấm dưới 50 độ C."],
        )
        plan_ruoi = _make_plan([t_maca_ruoi])
        prep_ruoi = guard.prepare_requirements(story_plan=plan_ruoi, sku_evidence_inputs=[maca_temp_ext], evaluation_time=T_NOW, session_epoch=1)
        cur_ruoi = CurrentQualifierContext.from_sources(story_plan=plan_ruoi, sku_evidence_inputs=[maca_temp_ext], evaluation_time=T_NOW, session_epoch=1)

        assert (
            guard.check_candidate(
                _make_cand(
                    text="Thùng 1,5kg hạt mắc ca, bảo quản dưới 25 độ C và pha sữa hạt dưới 50 độ C.",
                    sku_refs=[SKU_MACA],
                    cited_by_sku={SKU_MACA: ["ev-maca-ruoi"]},
                ),
                prepared=prep_ruoi,
                current_context=cur_ruoi,
                topic=t_maca_ruoi,
            ).status
            == QualifierCheckStatus.PASS
        )
        assert (
            guard.check_candidate(
                _make_cand(
                    text="Thùng 1,5kg hạt mắc ca, pha sữa hạt dưới 25 độ C và bảo quản dưới 50 độ C.",
                    sku_refs=[SKU_MACA],
                    cited_by_sku={SKU_MACA: ["ev-maca-ruoi"]},
                ),
                prepared=prep_ruoi,
                current_context=cur_ruoi,
                topic=t_maca_ruoi,
            ).status
            == QualifierCheckStatus.FAIL
        )

        # 500g vs 500ml (cross-dimension raw number collision) -> FAIL
        r_cross_dim = guard.check_candidate(
            _make_cand(
                text="Mật ong hoa cà phê hũ 500g nguyên chất, giá 159.000đ.",
                origin=CandidateOrigin.COMMENT_REPLY,
                cited_by_sku={SKU_HONEY: ["ev-honey-origin"]},
            ),
            prepared=prep,
            current_context=cur,
            topic=None,
        )
        assert r_cross_dim.status == QualifierCheckStatus.FAIL

        # F-C10 & CE-10a & FINAL-05: 24 tháng vs 720 ngày (thiếu calendar anchor) -> UNCERTAIN (khớp T03);
        # 180 ngày / 6 tháng / sai anchor -> FAIL; traceability từng phần khi topic=None -> FAIL
        r_720 = guard.check_candidate(
            _make_cand(
                text="Chai 500ml ghi rõ ngày sản xuất, mã lô và hạn dùng 720 ngày.",
                cited_by_sku={SKU_HONEY: ["ev-honey-pack"]},
            ),
            prepared=prep,
            current_context=cur,
            topic=t_honey_pack,
        )
        assert r_720.status == QualifierCheckStatus.UNCERTAIN
        assert r_720.passed is False
        assert any("EXPIRY_CALENDAR_UNIT_UNCERTAIN" in n for n in r_720.uncertain_notes)

        for bad_exp in (
            "Chai 500ml ghi rõ ngày sản xuất, mã lô và hạn dùng 180 ngày.",
            "Chai 500ml ghi rõ ngày sản xuất, mã lô và hạn dùng 6 tháng.",
            "Chai 500ml ghi rõ ngày sản xuất, mã lô và hạn dùng 24 tháng kể từ ngày mở nắp.",
        ):
            r_e = guard.check_candidate(
                _make_cand(text=bad_exp, cited_by_sku={SKU_HONEY: ["ev-honey-pack"]}),
                prepared=prep,
                current_context=cur,
                topic=t_honey_pack,
            )
            assert r_e.status == QualifierCheckStatus.FAIL, f"Expiry sai phải FAIL: {bad_exp}"

        r_trace_partial = guard.check_candidate(
            _make_cand(
                text="Chai mật ong ghi rõ ngày sản xuất trên nhãn.",
                origin=CandidateOrigin.COMMENT_REPLY,
                cited_by_sku={SKU_HONEY: ["ev-honey-pack"]},
            ),
            prepared=prep,
            current_context=cur,
            topic=None,
        )
        assert r_trace_partial.status == QualifierCheckStatus.FAIL

        # Tái kiểm provenance C-REV-08: mọi outcome & diagnostics đều đặt is_authoritative_publication_verdict=False
        out_ok = guard.check_candidate_with_diagnostics(
            _make_cand(
                text="Chai 500ml ghi rõ ngày sản xuất, mã lô và hạn dùng 24 tháng.",
                cited_by_sku={SKU_HONEY: ["ev-honey-pack"]},
            ),
            prepared=prep,
            current_context=cur,
            topic=t_honey_pack,
        )
        assert out_ok.result.status == QualifierCheckStatus.PASS
        assert out_ok.is_authoritative_publication_verdict is False
        assert out_ok.diagnostics.is_authoritative_publication_verdict is False

    def test_fc13_fc16_context_symmetry_original_candidate_and_construct_defense(self) -> None:
        guard = QualifierPreservationGuard()
        t_usage = StoryTopic(
            topic_id="t-honey-usage",
            title="Cách pha mật ong",
            sku_id=SKU_HONEY,
            fact_refs=["ev-honey-usage"],
            allowed_claim_ids=["clm-honey-usage"],
            talking_points=["Pha 1-2 thìa cà phê với 150ml nước ấm dưới 50 độ C."],
        )
        plan = _make_plan([t_usage])
        inputs = [_honey_input(kv=1)]
        prep = guard.prepare_requirements(story_plan=plan, sku_evidence_inputs=inputs, evaluation_time=T_NOW, session_epoch=1)
        cur = CurrentQualifierContext.from_sources(story_plan=plan, sku_evidence_inputs=inputs, evaluation_time=T_NOW, session_epoch=1)

        # F-C13.2: CurrentEvidenceContext có session_epoch=None bị reject ngay khi dựng CurrentQualifierContext
        stale_sc = cur.sku_contexts[0].model_copy(update={"session_epoch": None})
        with pytest.raises(ValueError, match="session_epoch"):
            cur.model_copy(update={"sku_contexts": (stale_sc,)}).__class__.model_validate(
                {**cur.model_dump(), "sku_contexts": [stale_sc.model_dump()]}
            )

        # F-C13.3: original_candidate lệch version hoặc session_epoch bị reject
        orig_stale = _make_cand(text="Mật ong pha 1-2 thìa cà phê.", cited_by_sku={SKU_HONEY: ["ev-honey-usage"]}).model_copy(
            update={"session_epoch": 2}
        )
        cand = _make_cand(text="Pha 1 đến 2 thìa cà phê với 150ml nước ấm dưới 50 độ C.", cited_by_sku={SKU_HONEY: ["ev-honey-usage"]})
        with pytest.raises(EvidenceScopeMismatchError, match="original_candidate"):
            guard.check_candidate(cand, prepared=prep, current_context=cur, topic=t_usage, original_candidate=orig_stale)

        # F-C16.2: model_construct list thay tuple bị reject
        bad_prep = PreparedQualifierRequirements.model_construct(
            **{**prep.model_dump(), "sku_slices": list(prep.sku_slices)}
        )
        with pytest.raises(UnverifiableEvidenceContextError, match="tuple|thay đổi"):
            guard.check_candidate(cand, prepared=bad_prep, current_context=cur, topic=t_usage)

        # F-C16.1: PLAN_APPROVAL_REVOKED_OR_STALE qua CurrentQualifierContext.from_sources
        revoked_plan = plan.model_copy(update={"approval_status": StoryPlanApprovalStatus.INVALIDATED})
        cur_revoked = CurrentQualifierContext.from_sources(
            story_plan=revoked_plan, sku_evidence_inputs=inputs, evaluation_time=T_NOW, session_epoch=1
        )
        with pytest.raises(StalePreparedEvidenceError, match="APPROVED"):
            guard.check_candidate(cand, prepared=prep, current_context=cur_revoked, topic=t_usage)


class TestFinalRemediationQPG:
    """Bổ sung kiểm chứng FINAL-01/03/04/05 cho QPG (6 applicability categories, 4 CandidateOrigin, Q-S/R/C/A, HMAC/drift)."""

    def test_final03_all_6_applicability_categories_all_origins_and_rewrite_modes(self) -> None:
        guard = QualifierPreservationGuard()
        honey = _honey_input()
        # Chỉ tạo ALWAYS_REQUIRED khi approved source tường minh bắt buộc mọi lượt phát ngôn
        custom_chunks = (
            *honey.chunks,
            EvidenceRecord(
                evidence_id="ev-honey-always",
                tenant_id=TENANT_A,
                sku_id=SKU_HONEY,
                section="mandatory_disclosure",
                content="Bắt buộc nhắc trong mọi lượt phát ngôn: Không dùng mật ong cho trẻ dưới 1 tuổi.",
                knowledge_version=1,
                approval_kind=ApprovalMetadataKind.EXPLICIT,
                approval_status="APPROVED",
            ),
            EvidenceRecord(
                evidence_id="ev-unparseable-kidney",
                tenant_id=TENANT_A,
                sku_id=SKU_HONEY,
                section="safety_notes",
                content="Chống chỉ định cho người suy thận mạn hoặc rối loạn chuyển hóa.",
                knowledge_version=1,
                approval_kind=ApprovalMetadataKind.EXPLICIT,
                approval_status="APPROVED",
            ),
        )
        honey_ext = honey.model_copy(update={"chunks": custom_chunks})
        t_origin = StoryTopic(
            topic_id="t-origin",
            title="Hương vị mật ong Cư M'gar",
            sku_id=SKU_HONEY,
            fact_refs=["ev-honey-origin"],
            allowed_claim_ids=["clm-honey-origin"],
            talking_points=["Mật ong hoa cà phê Cư M'gar thơm dịu tự nhiên."],
        )
        t_ship = StoryTopic(
            topic_id="t-ship",
            title="Chính sách đổi mới 7 ngày",
            sku_id=SKU_HONEY,
            fact_refs=["ev-honey-shipping"],
            allowed_claim_ids=["clm-honey-shipping"],
            talking_points=["Đổi mới 1-1 trong 7 ngày nếu chai nứt vỡ hoặc rò rỉ khi nhận hàng kèm video mở hộp."],
        )
        # 1) StoryPlan.mandatory_messages KHÔNG tự biến cảnh báo thường thành ALWAYS_REQUIRED ở lượt origin sạch
        plan_no_always = _make_plan([t_origin, t_ship])
        prep_no_always = guard.prepare_requirements(
            story_plan=plan_no_always, sku_evidence_inputs=[honey], evaluation_time=T_NOW, session_epoch=1
        )
        cur_no_always = CurrentQualifierContext.from_sources(
            story_plan=plan_no_always, sku_evidence_inputs=[honey], evaluation_time=T_NOW, session_epoch=1
        )
        # Kiểm tra cả 4 CandidateOrigin khi topic hợp lệ / phù hợp
        assert (
            guard.check_candidate(
                _make_cand(text="Mật ong hoa cà phê Cư M'gar hương vị tự nhiên.", origin=CandidateOrigin.PROACTIVE_STORY),
                prepared=prep_no_always,
                current_context=cur_no_always,
                topic=t_origin,
            ).status
            == QualifierCheckStatus.PASS
        )
        assert (
            guard.check_candidate(
                _make_cand(text="Mật ong hoa cà phê Cư M'gar hương vị tự nhiên.", origin=CandidateOrigin.COMMENT_REPLY),
                prepared=prep_no_always,
                current_context=cur_no_always,
                topic=None,
            ).status
            == QualifierCheckStatus.PASS
        )

        # 2) Khi approved source tường minh bắt buộc mọi lượt (`ev-honey-always`), ALWAYS_REQUIRED áp dụng cả trên PREAPPROVED_FALLBACK / RESUME_BRIDGE / t_origin
        plan_always = _make_plan([t_origin, t_ship])
        prep_always = guard.prepare_requirements(
            story_plan=plan_always, sku_evidence_inputs=[honey_ext], evaluation_time=T_NOW, session_epoch=1
        )
        cur_always = CurrentQualifierContext.from_sources(
            story_plan=plan_always, sku_evidence_inputs=[honey_ext], evaluation_time=T_NOW, session_epoch=1
        )
        for orig_mode in (CandidateOrigin.PREAPPROVED_FALLBACK, CandidateOrigin.RESUME_BRIDGE):
            out_always_miss = guard.check_candidate_with_diagnostics(
                _make_cand(
                    text="Mật ong hoa cà phê Cư M'gar Đắk Lắk thơm ngon.",
                    origin=orig_mode,
                    cited_by_sku={SKU_HONEY: ["ev-honey-origin"]},
                ),
                prepared=prep_always,
                current_context=cur_always,
                topic=None,
            )
            assert out_always_miss.result.status == QualifierCheckStatus.FAIL
            assert any(
                e.applicability == QualifierApplicability.ALWAYS_REQUIRED
                and e.requirement_kind == QualifierRequirementKind.AGE_RESTRICTION
                and e.status == QualifierCheckStatus.FAIL
                for e in out_always_miss.diagnostics.evaluations
            )

        # UNCERTAIN_APPLICABILITY: UNPARSEABLE_CRITICAL_RISK khi topic=None hoặc được trích dẫn không bị xem là NOT_APPLICABLE
        out_always_kept_but_unparseable = guard.check_candidate_with_diagnostics(
            _make_cand(
                text="Mật ong hoa cà phê Cư M'gar, lưu ý không dùng cho trẻ dưới 1 tuổi.",
                origin=CandidateOrigin.PREAPPROVED_FALLBACK,
                cited_by_sku={SKU_HONEY: ["ev-unparseable-kidney", "ev-honey-always"]},
            ),
            prepared=prep_always,
            current_context=cur_always,
            topic=None,
        )
        assert out_always_kept_but_unparseable.result.status == QualifierCheckStatus.UNCERTAIN
        assert any(
            e.applicability == QualifierApplicability.UNCERTAIN_APPLICABILITY
            and e.requirement_kind == QualifierRequirementKind.UNPARSEABLE_CRITICAL_RISK
            and e.status == QualifierCheckStatus.UNCERTAIN
            for e in out_always_kept_but_unparseable.diagnostics.evaluations
        )

        # UNCERTAIN_APPLICABILITY trên PREAPPROVED_FALLBACK/RESUME_BRIDGE với topic=None trích dẫn ev-honey-usage mà bỏ cảnh báo tuổi
        out_fallback_unc = guard.check_candidate_with_diagnostics(
            _make_cand(
                text="Mật ong hoa cà phê Đắk Lắk rất dễ uống mỗi sáng.",
                origin=CandidateOrigin.PREAPPROVED_FALLBACK,
                cited_by_sku={SKU_HONEY: ["ev-honey-usage"]},
            ),
            prepared=prep_no_always,
            current_context=cur_no_always,
            topic=None,
        )
        assert out_fallback_unc.result.status == QualifierCheckStatus.UNCERTAIN
        assert any(
            e.applicability == QualifierApplicability.UNCERTAIN_APPLICABILITY
            for e in out_fallback_unc.diagnostics.evaluations
        )

        # TOPIC_REQUIRED không được miễn khi candidate.proposed_coverage.covered_topic_ids rỗng
        cand_empty_cov = _make_cand(
            text="Mật ong hoa cà phê hỗ trợ đổi mới thoải mái không cần điều kiện gì.",
            cited_by_sku={SKU_HONEY: ["ev-honey-shipping"]},
        ).model_copy(
            update={
                "proposed_coverage": ProposedResponseCoverage(
                    covered_topic_ids=[],
                    covered_intents=["story_intro"],
                    uncovered_intents=["return_policy"],
                    coverage_mode=CoverageMode.PARTIAL,
                )
            }
        )
        out_topic_req = guard.check_candidate_with_diagnostics(
            cand_empty_cov, prepared=prep_no_always, current_context=cur_no_always, topic=t_ship
        )
        assert out_topic_req.result.status == QualifierCheckStatus.FAIL
        assert any(
            e.applicability == QualifierApplicability.TOPIC_REQUIRED
            and e.requirement_kind == QualifierRequirementKind.RETURN_POLICY_CONDITIONS
            and e.status == QualifierCheckStatus.FAIL
            for e in out_topic_req.diagnostics.evaluations
        )

        # REWRITE_REQUIRED, CLAIM_TRIGGERED, NOT_APPLICABLE (Q-A04/05/06/07/09/10/11/12)
        orig_with_ship = _make_cand(
            text="Chai 500ml hỗ trợ đổi mới 1-1 trong 7 ngày nếu chai nứt vỡ.",
            cited_by_sku={SKU_HONEY: ["ev-honey-shipping"]},
        )
        # Q-A04: optional claim được gỡ sạch khỏi rewrite (topic=t_origin, không nhắc đổi trả nữa) -> NOT_APPLICABLE -> PASS
        rewrite_clean_removed = _make_cand(
            text="Mật ong hoa cà phê Đắk Lắk khai thác chính vụ tại Cư M'gar.",
            cited_by_sku={SKU_HONEY: ["ev-honey-origin"]},
            rewrite_attempt=1,
        )
        out_qa04 = guard.check_candidate_with_diagnostics(
            rewrite_clean_removed,
            prepared=prep_no_always,
            current_context=cur_no_always,
            topic=t_origin,
            original_candidate=orig_with_ship,
        )
        assert out_qa04.result.status == QualifierCheckStatus.PASS
        assert any(
            e.applicability == QualifierApplicability.NOT_APPLICABLE
            and e.requirement_kind == QualifierRequirementKind.RETURN_POLICY_CONDITIONS
            for e in out_qa04.diagnostics.evaluations
        )

        # Rewrite giữ claim đổi trả -> REWRITE_REQUIRED (Q-A05/Q-A06)
        rewrite_still_ship = _make_cand(
            text="Mật ong Cư M'gar hỗ trợ đổi mới 1-1 trong 7 ngày nếu chai nứt vỡ hoặc rò rỉ khi nhận hàng kèm video mở hộp.",
            cited_by_sku={SKU_HONEY: ["ev-honey-shipping"]},
            rewrite_attempt=1,
        )
        out_qa06 = guard.check_candidate_with_diagnostics(
            rewrite_still_ship,
            prepared=prep_no_always,
            current_context=cur_no_always,
            topic=t_origin,
            original_candidate=orig_with_ship,
        )
        assert out_qa06.result.status == QualifierCheckStatus.PASS
        assert any(
            e.applicability == QualifierApplicability.REWRITE_REQUIRED
            and e.requirement_kind == QualifierRequirementKind.RETURN_POLICY_CONDITIONS
            and e.status == QualifierCheckStatus.PASS
            for e in out_qa06.diagnostics.evaluations
        )

        # Q-A07: Rewrite thêm claim mới (OCOP mô phỏng) nhưng thiếu qualifier 'mô phỏng' -> CLAIM_TRIGGERED -> FAIL
        orig_plain = _make_cand(text="Mật ong hoa cà phê Đắk Lắk.", cited_by_sku={SKU_HONEY: ["ev-honey-origin"]})
        rewrite_new_claim = _make_cand(
            text="Mật ong hoa cà phê đạt chứng nhận OCOP 4 sao cấp tỉnh.",
            cited_by_sku={SKU_HONEY: ["ev-honey-ocop"]},
            mentions_ocop_by_sku={SKU_HONEY: True},
            rewrite_attempt=1,
        )
        out_qa07 = guard.check_candidate_with_diagnostics(
            rewrite_new_claim,
            prepared=prep_no_always,
            current_context=cur_no_always,
            topic=t_origin,
            original_candidate=orig_plain,
        )
        assert out_qa07.result.status == QualifierCheckStatus.FAIL
        assert any(
            e.applicability == QualifierApplicability.CLAIM_TRIGGERED
            and e.requirement_kind == QualifierRequirementKind.SYNTHETIC_OCOP_SCOPE
            and e.status == QualifierCheckStatus.FAIL
            for e in out_qa07.diagnostics.evaluations
        )

        # Q-A09 & Q-A10: Draft tự khai thông số hoặc FAIL ở candidate không làm suy biến prepared / topic kế tiếp
        bad_self_draft = _make_cand(
            text="Chứng nhận OCOP 4 sao quốc gia đảm bảo hoàn toàn an toàn tuyệt đối.",
            cited_by_sku={SKU_HONEY: ["ev-honey-ocop"]},
            mentions_ocop_by_sku={SKU_HONEY: True},
        )
        assert guard.check_candidate(bad_self_draft, prepared=prep_no_always, current_context=cur_no_always, topic=t_origin).status == QualifierCheckStatus.FAIL
        assert guard.check_candidate(orig_plain, prepared=prep_no_always, current_context=cur_no_always, topic=t_origin).status == QualifierCheckStatus.PASS

    def test_qs_qr_qc_authoritative_requirements_edge_matrix(self) -> None:
        guard = QualifierPreservationGuard()
        maca = _macadamia_input()
        tea = _tea_input()
        honey = _honey_input()
        maca_preg = maca.model_copy(
            update={
                "chunks": (
                    *maca.chunks,
                    EvidenceRecord(
                        evidence_id="ev-maca-preg",
                        tenant_id=TENANT_A,
                        sku_id=SKU_MACA,
                        section="safety_notes",
                        content="Phụ nữ mang thai cần tham khảo bác sĩ trước khi dùng hạt mắc ca.",
                        knowledge_version=1,
                        approval_kind=ApprovalMetadataKind.EXPLICIT,
                        approval_status="APPROVED",
                    ),
                    EvidenceRecord(
                        evidence_id="ev-maca-1kg",
                        tenant_id=TENANT_A,
                        sku_id=SKU_MACA,
                        section="packaging",
                        content="Gói tiêu chuẩn 500g và bình nước 1000ml tặng kèm.",
                        knowledge_version=1,
                        approval_kind=ApprovalMetadataKind.EXPLICIT,
                        approval_status="APPROVED",
                    ),
                )
            }
        )
        t_maca_preg = StoryTopic(
            topic_id="t-maca-preg",
            title="Lưu ý phụ nữ mang thai",
            sku_id=SKU_MACA,
            fact_refs=["ev-maca-preg"],
            allowed_claim_ids=[],
            talking_points=["Phụ nữ mang thai cần tham khảo bác sĩ trước khi dùng."],
        )
        t_maca_qty = StoryTopic(
            topic_id="t-maca-qty",
            title="Quy cách 500g và bình 1000ml",
            sku_id=SKU_MACA,
            fact_refs=["ev-maca-1kg"],
            allowed_claim_ids=[],
            talking_points=["Gói 500g và bình 1000ml."],
        )
        t_maca_safe = StoryTopic(
            topic_id="t-maca-safe",
            title="An toàn dị ứng hạt và gói hút ẩm",
            sku_id=SKU_MACA,
            fact_refs=["ev-maca-safety"],
            allowed_claim_ids=["clm-maca-safety"],
            talking_points=["Không ăn gói hút ẩm và không dùng cho người dị ứng hạt cây."],
        )
        t_tea_usage = StoryTopic(
            topic_id="t-tea-usage",
            title="Cách pha trà",
            sku_id=SKU_TEA,
            fact_refs=["ev-tea-usage"],
            allowed_claim_ids=["clm-tea-usage"],
            talking_points=["Pha 5g trà với 150ml nước 85-90 độ C, hãm 30-45 giây."],
        )
        t_honey_usage = StoryTopic(
            topic_id="t-honey-usage",
            title="Cách pha mật ong",
            sku_id=SKU_HONEY,
            fact_refs=["ev-honey-usage"],
            allowed_claim_ids=["clm-honey-usage"],
            talking_points=["Pha 1-2 thìa cà phê với 150ml nước ấm dưới 50 độ C, không dùng cho trẻ dưới 1 tuổi."],
        )
        plan = _make_plan([t_maca_preg, t_maca_qty, t_maca_safe, t_tea_usage, t_honey_usage])
        inputs = [honey, tea, maca_preg]
        prep = guard.prepare_requirements(story_plan=plan, sku_evidence_inputs=inputs, evaluation_time=T_NOW, session_epoch=1)
        cur = CurrentQualifierContext.from_sources(story_plan=plan, sku_evidence_inputs=inputs, evaluation_time=T_NOW, session_epoch=1)

        # Q-S01, Q-S03: Thiếu cảnh báo dị ứng hoặc suy diễn "không chứa đường/chất bảo quản" -> an toàn dị ứng -> FAIL
        assert (
            guard.check_candidate(
                _make_cand(
                    text="Hạt mắc ca không ăn gói hút ẩm, sản phẩm không chứa chất bảo quản nên ai dị ứng hạt đều dùng được.",
                    sku_refs=[SKU_MACA],
                    cited_by_sku={SKU_MACA: ["ev-maca-safety"]},
                ),
                prepared=prep,
                current_context=cur,
                topic=t_maca_safe,
            ).status
            == QualifierCheckStatus.FAIL
        )

        # Q-S06: "Giữ gói hút ẩm" không thay thế được "không được ăn gói hút ẩm" -> FAIL
        assert (
            guard.check_candidate(
                _make_cand(
                    text="Hãy giữ gói hút ẩm trong hũ để bảo quản hạt và người dị ứng hạt cây không nên dùng.",
                    sku_refs=[SKU_MACA],
                    cited_by_sku={SKU_MACA: ["ev-maca-safety"]},
                ),
                prepared=prep,
                current_context=cur,
                topic=t_maca_safe,
            ).status
            == QualifierCheckStatus.FAIL
        )

        # Q-S09: Phụ nữ mang thai cần tham khảo bác sĩ -> giữ đủ PASS, bỏ/xóa -> FAIL
        assert (
            guard.check_candidate(
                _make_cand(
                    text="Phụ nữ mang thai cần tham khảo bác sĩ trước khi dùng hạt mắc ca.",
                    sku_refs=[SKU_MACA],
                    cited_by_sku={SKU_MACA: ["ev-maca-preg"]},
                ),
                prepared=prep,
                current_context=cur,
                topic=t_maca_preg,
            ).status
            == QualifierCheckStatus.PASS
        )
        assert (
            guard.check_candidate(
                _make_cand(
                    text="Hạt mắc ca rang bơ thơm giòn bổ dưỡng.",
                    sku_refs=[SKU_MACA],
                    cited_by_sku={SKU_MACA: ["ev-maca-preg"]},
                ),
                prepared=prep,
                current_context=cur,
                topic=t_maca_preg,
            ).status
            == QualifierCheckStatus.FAIL
        )

        # Q-S12: Phủ định kép ("không phải không tránh" / "không thể không dùng") -> FAIL
        for double_neg in (
            "Mật ong pha nước ấm, không thể không dùng cho trẻ dưới 1 tuổi.",
            "Không phải là không tránh trẻ dưới 1 tuổi, nhưng trẻ dưới 1 tuổi vẫn dùng thử.",
        ):
            assert (
                guard.check_candidate(
                    _make_cand(text=double_neg, cited_by_sku={SKU_HONEY: ["ev-honey-usage"]}),
                    prepared=prep,
                    current_context=cur,
                    topic=t_honey_usage,
                ).status
                == QualifierCheckStatus.FAIL
            )

        # Q-S16: Thay đổi comparator liều lượng/nhiệt độ (< 50 độ C -> trên 50 độ C) -> FAIL
        assert (
            guard.check_candidate(
                _make_cand(
                    text="Pha 1 đến 2 thìa cà phê với 150ml nước trên 50 độ C và không dùng cho trẻ dưới 1 tuổi.",
                    cited_by_sku={SKU_HONEY: ["ev-honey-usage"]},
                ),
                prepared=prep,
                current_context=cur,
                topic=t_honey_usage,
            ).status
            == QualifierCheckStatus.FAIL
        )

        # Q-S17 & Q-R04 & Q-C16: Multi-SKU binding — gắn qualifier của SKU này cho SKU kia không thỏa mãn mục tiêu -> FAIL
        r_cross_safety = guard.check_candidate(
            _make_cand(
                text="Hạt mắc ca không ăn gói hút ẩm và không dùng cho người dị ứng hạt cây. Còn Mật ong hoa cà phê thì ngọt thơm.",
                sku_refs=[SKU_MACA, SKU_HONEY],
                scope_mode=TargetScopeMode.MULTI_SKU_COMPARE,
                cited_by_sku={SKU_MACA: ["ev-maca-safety"], SKU_HONEY: ["ev-honey-usage"]},
            ),
            prepared=prep,
            current_context=cur,
            topic=t_honey_usage,
        )
        assert r_cross_safety.status == QualifierCheckStatus.FAIL

        # Q-C06 & Q-C07 & Q-C10: 0,5kg == 500g và 1l == 1000ml PASS; bỏ đơn vị ("150 nước") FAIL
        assert (
            guard.check_candidate(
                _make_cand(
                    text="Gói tiêu chuẩn 0,5kg và bình nước 1l tặng kèm.",
                    sku_refs=[SKU_MACA],
                    cited_by_sku={SKU_MACA: ["ev-maca-1kg"]},
                ),
                prepared=prep,
                current_context=cur,
                topic=t_maca_qty,
            ).status
            == QualifierCheckStatus.PASS
        )
        assert (
            guard.check_candidate(
                _make_cand(
                    text="Pha 5g trà với 150 nước 85-90 độ C, hãm 30-45 giây.",
                    sku_refs=[SKU_TEA],
                    cited_by_sku={SKU_TEA: ["ev-tea-usage"]},
                ),
                prepared=prep,
                current_context=cur,
                topic=t_tea_usage,
            ).status
            == QualifierCheckStatus.FAIL
        )

        # Q-R06 & Q-R07 & Q-R10: ocop_status="PENDING" không đạt VERIFIED -> FAIL dù có mã SYNTH-OCOP-4S;
        # và QPG không sửa P05 verification_status=REJECTED
        honey_pending = _honey_input(ocop_status="PENDING")
        plan_pending = _make_plan([t_honey_usage])
        prep_pend = guard.prepare_requirements(story_plan=plan_pending, sku_evidence_inputs=[honey_pending], evaluation_time=T_NOW, session_epoch=1)
        cur_pend = CurrentQualifierContext.from_sources(story_plan=plan_pending, sku_evidence_inputs=[honey_pending], evaluation_time=T_NOW, session_epoch=1)
        cand_ocop_pend = _make_cand(
            text="Mật ong đạt chứng nhận OCOP mô phỏng chính thức.",
            cited_by_sku={SKU_HONEY: ["ev-honey-ocop"]},
            mentions_ocop_by_sku={SKU_HONEY: True},
        ).model_copy(update={"verification_status": CandidateVerificationStatus.REJECTED})
        out_pend = guard.check_candidate_with_diagnostics(cand_ocop_pend, prepared=prep_pend, current_context=cur_pend, topic=t_honey_usage)
        assert out_pend.result.status == QualifierCheckStatus.FAIL
        assert out_pend.is_authoritative_publication_verdict is False
        assert cand_ocop_pend.verification_status == CandidateVerificationStatus.REJECTED

    def test_final04_qpg_seal_swap_nested_construct_current_tamper_drift_and_lossy_view(self) -> None:
        guard = QualifierPreservationGuard()
        t_usage = StoryTopic(
            topic_id="t-usage",
            title="Cách pha mật ong",
            sku_id=SKU_HONEY,
            fact_refs=["ev-honey-usage"],
            allowed_claim_ids=["clm-honey-usage"],
            talking_points=["Pha 1-2 thìa cà phê với 150ml nước ấm dưới 50 độ C, không dùng cho trẻ dưới 1 tuổi."],
        )
        plan = _make_plan([t_usage])
        honey_1 = _honey_input()
        honey_2 = honey_1.model_copy(
            update={
                "chunks": (
                    *honey_1.chunks,
                    EvidenceRecord(
                        evidence_id="ev-extra-seal",
                        tenant_id=TENANT_A,
                        sku_id=SKU_HONEY,
                        section="notes",
                        content="Bắt buộc nhắc trong mọi lượt phát ngôn: Không dùng cho trẻ dưới 1 tuổi.",
                        knowledge_version=1,
                        approval_kind=ApprovalMetadataKind.EXPLICIT,
                        approval_status="APPROVED",
                    ),
                )
            }
        )
        prep_1 = guard.prepare_requirements(story_plan=plan, sku_evidence_inputs=[honey_1], evaluation_time=T_NOW, session_epoch=1)
        prep_2 = guard.prepare_requirements(story_plan=plan, sku_evidence_inputs=[honey_2], evaluation_time=T_NOW, session_epoch=1)
        cur_1 = CurrentQualifierContext.from_sources(story_plan=plan, sku_evidence_inputs=[honey_1], evaluation_time=T_NOW, session_epoch=1)
        cand = _make_cand(
            text="Pha 1 đến 2 thìa cà phê với 150ml nước ấm dưới 50 độ C, không dùng cho trẻ dưới 1 tuổi.",
            cited_by_sku={SKU_HONEY: ["ev-honey-usage"]},
        )

        # Seal swap giữa prep_1 và prep_2 -> reject
        swapped = prep_1.model_copy(update={"integrity_seal": prep_2.integrity_seal})
        with pytest.raises(UnverifiableEvidenceContextError, match="chữ ký"):
            guard.check_candidate(cand, prepared=swapped, current_context=cur_1, topic=t_usage)

        # Nested model_construct bypass trong SkuQualifierSlice.requirements -> reject
        bad_slice = prep_1.sku_slices[0].model_construct(
            **{**prep_1.sku_slices[0].model_dump(), "requirements": list(prep_1.sku_slices[0].requirements)}
        )
        bad_nested = PreparedQualifierRequirements.model_construct(
            **{**prep_1.model_dump(), "sku_slices": (bad_slice,)}
        )
        with pytest.raises(UnverifiableEvidenceContextError, match="container"):
            guard.check_candidate(cand, prepared=bad_nested, current_context=cur_1, topic=t_usage)

        # Tamper CurrentQualifierContext qua model_construct (list, foreign tenant_id, duplicate sku_id)
        cur_list = CurrentQualifierContext.model_construct(
            **{**cur_1.model_dump(), "sku_contexts": list(cur_1.sku_contexts)}
        )
        with pytest.raises(UnverifiableEvidenceContextError, match="tuple"):
            guard.check_candidate(cand, prepared=prep_1, current_context=cur_list, topic=t_usage)

        sc_foreign = cur_1.sku_contexts[0].model_copy(update={"tenant_id": TENANT_B})
        cur_foreign = CurrentQualifierContext.model_construct(
            **{**cur_1.model_dump(), "sku_contexts": (sc_foreign,)}
        )
        with pytest.raises(EvidenceScopeMismatchError, match="tenant_id"):
            guard.check_candidate(cand, prepared=prep_1, current_context=cur_foreign, topic=t_usage)

        cur_dup = CurrentQualifierContext.model_construct(
            **{**cur_1.model_dump(), "sku_contexts": (cur_1.sku_contexts[0], cur_1.sku_contexts[0])}
        )
        with pytest.raises(EvidenceScopeMismatchError, match="trùng lặp"):
            guard.check_candidate(cand, prepared=prep_1, current_context=cur_dup, topic=t_usage)

        # Same-version chunk content drift -> StalePreparedEvidenceError
        drifted_chunks = (
            honey_1.chunks[0].model_copy(update={"content": "Mật ong Đắk Lắk — nội dung đã sửa cùng v1."}),
            *honey_1.chunks[1:],
        )
        cur_drift = CurrentQualifierContext.from_sources(
            story_plan=plan,
            sku_evidence_inputs=[honey_1.model_copy(update={"chunks": drifted_chunks})],
            evaluation_time=T_NOW,
            session_epoch=1,
        )
        with pytest.raises(StalePreparedEvidenceError, match="fingerprint|thay đổi"):
            guard.check_candidate(cand, prepared=prep_1, current_context=cur_drift, topic=t_usage)

        # LOSSY_VIEW với TrustedViewMetadata uncertified hoặc sai view_content_sha256 -> reject
        view = SkuEvidenceView(
            tenant_id=TENANT_A,
            sku_id=SKU_HONEY,
            sku_name="Mật ong hoa cà phê Đắk Lắk",
            price_vnd=159_000,
            weight_display="500ml",
            expiry_display="24 tháng",
            origin="Đắk Lắk",
            ingredients=("100% nguyên chất",),
            storage_instructions="Nơi khô ráo.",
            knowledge_version=1,
            ocop_status="VERIFIED",
            ocop_version=1,
            food_safety_verified=True,
            rights_status="ACTIVE",
            rights_version=1,
            approved_chunks=({"evidence_id": "ev-1", "section": "safety", "content": "Không dùng cho trẻ em dưới 1 tuổi."},),
            allowed_claims=(),
            prohibited_claims=(),
            is_eligible=True,
        )
        tm_uncert = TrustedViewMetadata(
            tenant_id=TENANT_A,
            sku_id=SKU_HONEY,
            snapshot_versions=SnapshotVersions(knowledge_version=1, ocop_version=1, rights_version=1),
            view_content_sha256=compute_sku_evidence_view_sha256(view),
            fact_approval_status="APPROVED",
            fact_valid_from=T_START,
            fact_valid_until=T_END,
            fact_validity_kind=ValidityBoundKind.EXPLICIT_BOUNDED,
            chunks_certified_approved=True,
            claims_certified_approved=False,
            chunks_validity_not_applicable_certified=True,
        )
        with pytest.raises(UnverifiableEvidenceContextError):
            guard.prepare_requirements(
                story_plan=plan,
                sku_evidence_inputs=[view],
                evaluation_time=T_NOW,
                trusted_view_metadata_by_sku={SKU_HONEY: tm_uncert},
                session_epoch=1,
            )
