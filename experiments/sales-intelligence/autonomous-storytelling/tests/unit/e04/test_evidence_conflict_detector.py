"""Kiểm thử đơn vị toàn diện cho `EvidenceConflictDetector` (`E04-T03` Phase B).

1. File này giải quyết vấn đề gì?
   Kiểm chứng độc lập toàn bộ kịch bản cốt lõi `C01–C20`, các điều kiện Gate A (`D1–D4`,
   `FIX-A01..A06`), độ tương thích trên dữ liệu E01 thật, vòng đời `PreparedEvidence` và ranh giới
   kiến trúc (tuyệt đối không nhập LLM/LangGraph/network hay dùng `datetime.now()` ẩn).
2. Trách nhiệm chính của module là gì?
   Kiểm tra phát hiện mâu thuẫn trên 5 nhóm (`PRICE`, `WEIGHT_SPEC`, `EXPIRY`, `OCOP_CERTIFICATION`,
   `SAFETY_AND_USAGE`), provenance, freshness, version/fingerprint drift, cô lập tenant/SKU và
   fail-closed trước mọi mơ hồ hoặc metadata projection bị rơi.
3. Module này liên kết với các thành phần nào?
   Kiểm thử trực tiếp `p06.guardrails.evidence_conflict_detector` và `p06.schemas.resilience`.
4. Input và output chính là gì?
   Input là bản ghi P05, `SkuEvidenceView`, `StoryTopic`, `SpeechCandidate`, `CurrentEvidenceContext`;
   Output là `PreparedEvidence`, `EvidenceConflictReport`, `ConflictDetectionOutcome` hoặc typed failure.
5. Có những constraints hoặc invariants quan trọng nào?
   Kỳ vọng được chốt độc lập, không gọi LLM, không sửa T02/P05/E01.
"""

from __future__ import annotations

import ast
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import pytest
from pydantic import ValidationError

from p06.adapters.interfaces import SkuEvidenceView
from p06.guardrails import (
    CatalogEntityMetadata,
    ClaimRecord,
    ConflictDetectionScope,
    ConflictOrigin,
    CurrentEvidenceContext,
    EligibilityRecord,
    EvidenceConflictDetector,
    EvidenceConflictInput,
    EvidenceRecord,
    EvidenceScopeMismatchError,
    ExclusionReason,
    FactRecord,
    PreparedEvidence,
    StalePreparedEvidenceError,
    TrustedViewMetadata,
    UnverifiableEvidenceContextError,
    ValidityBoundKind,
    compute_sku_evidence_view_sha256,
)
from p06.schemas import (
    CandidateOrigin,
    ConflictSeverity,
    ConflictStatus,
    CoverageMode,
    EvidenceConflictGroup,
    EvidenceConflictReport,
    ProposedResponseCoverage,
    SkuVersionBinding,
    SnapshotVersions,
    SpeechCandidate,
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


@dataclass(frozen=True)
class _FakeP05Provenance:
    source_id: str = "src-01"
    document_version: str = "v1.0"
    extracted_by: str = "test"
    approved_by: str = "owner-01"
    approved_at: datetime = T_START


@dataclass(frozen=True)
class _FakeP05Fact:
    tenant_id: str = TENANT_A
    sku_id: str = SKU_HONEY
    sku_name: str = "Mật ong hoa cà phê Đắk Lắk nguyên chất 500ml"
    price_vnd: int = 159_000
    weight_display: str = "500ml (chai thủy tinh)"
    expiry_display: str = "24 tháng kể từ ngày sản xuất"
    origin: str = "Đắk Lắk"
    ingredients: tuple[str, ...] = ("100% mật ong hoa cà phê tự nhiên",)
    storage_instructions: str = "Bảo quản nơi khô ráo, thoáng mát, không để tủ lạnh."
    knowledge_version: int = 1
    approval_status: str = "APPROVED"
    provenance: _FakeP05Provenance = _FakeP05Provenance()
    valid_from: datetime = T_START
    valid_until: Optional[datetime] = T_END


@dataclass(frozen=True)
class _FakeP05Eligibility:
    tenant_id: str = TENANT_A
    sku_id: str = SKU_HONEY
    ocop_status: str = "VERIFIED"
    ocop_version: int = 1
    ocop_code: Optional[str] = "SYNTH-OCOP-4S-DL-001"
    food_safety_verified: bool = True
    rights_status: str = "ACTIVE"
    rights_version: int = 1


@dataclass(frozen=True)
class _FakeP05Chunk:
    evidence_id: str
    content: str
    tenant_id: str = TENANT_A
    sku_id: str = SKU_HONEY
    section: str = "spec"
    knowledge_version: int = 1
    approval_status: str = "APPROVED"
    valid_from: Optional[datetime] = None
    valid_until: Optional[datetime] = None
    topic_id: Optional[str] = None


@dataclass(frozen=True)
class _FakeP05Claim:
    claim_id: str
    claim_text: str
    tenant_id: str = TENANT_A
    sku_id: str = SKU_HONEY
    category: str = "ALLOWED"
    evidence_ids: tuple[str, ...] = ("ev-1",)
    requires_ocop_verified: bool = False
    approval_status: str = "APPROVED"
    knowledge_version: int = 1
    valid_from: Optional[datetime] = None
    valid_until: Optional[datetime] = None


def _scope(sku_id: str = SKU_HONEY, topic_id: Optional[str] = None) -> ConflictDetectionScope:
    return ConflictDetectionScope(
        tenant_id=TENANT_A,
        session_id="sess-01",
        plan_id="plan-01",
        sku_id=sku_id,
        plan_revision=1,
        session_epoch=1,
        topic_id=topic_id,
    )


def _catalog() -> tuple[CatalogEntityMetadata, ...]:
    return (
        CatalogEntityMetadata(
            tenant_id=TENANT_A,
            sku_id=SKU_HONEY,
            sku_name="Mật ong hoa cà phê Đắk Lắk nguyên chất 500ml",
            approved_aliases=("mật ong hoa cà phê",),
            variant_labels=("500ml",),
        ),
        CatalogEntityMetadata(
            tenant_id=TENANT_A,
            sku_id=SKU_TEA,
            sku_name="Trà Shan Tuyết cổ thụ Hà Giang hộp thiếc 200g",
            approved_aliases=("trà shan tuyết",),
            variant_labels=("200g",),
        ),
        CatalogEntityMetadata(
            tenant_id=TENANT_A,
            sku_id=SKU_MACA,
            sku_name="Hạt mắc ca sấy nứt vỏ Lâm Đồng hộp 500g",
            approved_aliases=("hạt mắc ca", "mắc ca"),
            variant_labels=("500g",),
        ),
    )


def _run(
    *,
    fact: _FakeP05Fact | None = None,
    eligibility: _FakeP05Eligibility | None = None,
    chunks: tuple[_FakeP05Chunk, ...] = (),
    claims: tuple[_FakeP05Claim, ...] = (),
    catalog: tuple[CatalogEntityMetadata, ...] = (),
    topic: StoryTopic | None = None,
    candidate: SpeechCandidate | None = None,
    scope: ConflictDetectionScope | None = None,
    eval_time: datetime = T_NOW,
) -> tuple[EvidenceConflictReport, PreparedEvidence]:
    detector = EvidenceConflictDetector()
    f = fact or _FakeP05Fact()
    e = eligibility or _FakeP05Eligibility()
    ev_input = EvidenceConflictInput.from_p05_records(
        fact=f,
        eligibility=e,
        chunks=chunks,
        claims=claims,
        target_tenant_id=f.tenant_id,
        target_sku_id=f.sku_id,
    )
    prepared = detector.prepare_evidence(
        ev_input,
        evaluation_time=eval_time,
        catalog_entities=catalog,
    )
    sc = scope or _scope(sku_id=f.sku_id, topic_id=topic.topic_id if topic else None)
    ctx = CurrentEvidenceContext.from_evidence_input(
        ev_input,
        evaluation_time=eval_time,
        catalog_entities=catalog,
        plan_revision=sc.plan_revision,
        session_epoch=sc.session_epoch,
    )
    report = detector.detect(prepared, scope=sc, current_context=ctx, topic=topic, candidate=candidate)
    return report, prepared


def _make_candidate(
    text: str,
    *,
    sku_refs: list[str] | None = None,
    bindings: list[SkuVersionBinding] | None = None,
    scope_mode: TargetScopeMode = TargetScopeMode.SINGLE_SKU,
    stated_price_vnd: Optional[int] = 159_000,
    mentions_ocop: bool = False,
    cited_evidence_ids: list[str] | None = None,
    session_epoch: int = 1,
    knowledge_version: int = 1,
) -> SpeechCandidate:
    refs = sku_refs or [SKU_HONEY]
    bnds = bindings or [
        SkuVersionBinding(
            sku_id=SKU_HONEY,
            knowledge_version=knowledge_version,
            ocop_version=1,
            rights_version=1,
            cited_evidence_ids=cited_evidence_ids if cited_evidence_ids is not None else ["ev-1"],
            stated_price_vnd=stated_price_vnd,
            mentions_ocop=mentions_ocop,
        )
    ]
    return SpeechCandidate(
        candidate_id="cand-01",
        tenant_id=TENANT_A,
        session_id="sess-01",
        session_epoch=session_epoch,
        origin=CandidateOrigin.COMMENT_REPLY,
        scope_mode=scope_mode,
        sku_refs=refs,
        sku_bindings=bnds,
        session_rights_version=1,
        intent="answer_price",
        text=text,
        estimated_duration_sec=8.0,
        proposed_coverage=ProposedResponseCoverage(coverage_mode=CoverageMode.FULL),
    )


class TestCoreScenariosC01ToC20:
    """Kiểm thử 20 kịch bản cốt lõi và phân loại `ConflictStatus`/`Severity`/`Group`."""

    def test_c01_clean_real_e01_verified_catalog_has_zero_false_positives(self) -> None:
        e01_path = (
            Path(__file__).resolve().parents[3]
            / "data"
            / "products"
            / "e01_verified_skus.json"
        )
        raw = json.loads(e01_path.read_text(encoding="utf-8"))
        detector = EvidenceConflictDetector()
        catalog = tuple(
            CatalogEntityMetadata(
                tenant_id=pf["tenant_id"],
                sku_id=pf["sku_id"],
                sku_name=pf["sku_name"],
            )
            for pf in raw["product_facts"]
        )
        elig_by_sku = {es["sku_id"]: es for es in raw["eligibility_snapshots"]}

        for pf in raw["product_facts"]:
            sku_id = pf["sku_id"]
            es = elig_by_sku[sku_id]
            fact_obj = _FakeP05Fact(
                tenant_id=pf["tenant_id"],
                sku_id=sku_id,
                sku_name=pf["sku_name"],
                price_vnd=pf["price_vnd"],
                weight_display=pf["weight_display"],
                expiry_display=pf["expiry_display"],
                origin=pf["origin"],
                ingredients=tuple(pf["ingredients"]),
                storage_instructions=pf["storage_instructions"],
                knowledge_version=pf["knowledge_version"],
                approval_status=pf["approval_status"],
                valid_from=datetime.fromisoformat(pf["valid_from"]),
                valid_until=datetime.fromisoformat(pf["valid_until"]) if pf["valid_until"] else None,
            )
            elig_obj = _FakeP05Eligibility(
                tenant_id=es["tenant_id"],
                sku_id=sku_id,
                ocop_status=es["ocop_status"],
                ocop_version=es["ocop_version"],
                ocop_code=es["ocop_code"],
                food_safety_verified=es["food_safety_verified"],
                rights_status=es["rights_status"],
                rights_version=es["rights_version"],
            )
            chunks = tuple(
                _FakeP05Chunk(
                    evidence_id=c["evidence_id"],
                    tenant_id=c["tenant_id"],
                    sku_id=c["sku_id"],
                    section=c["section"],
                    content=c["content"],
                    knowledge_version=c["knowledge_version"],
                    approval_status=c["approval_status"],
                )
                for c in raw["evidence_chunks"]
                if c["sku_id"] == sku_id
            )
            claims = tuple(
                _FakeP05Claim(
                    claim_id=cl["claim_id"],
                    tenant_id=cl["tenant_id"],
                    sku_id=cl["sku_id"],
                    claim_text=cl["claim_text"],
                    category=cl["category"],
                    evidence_ids=tuple(cl["evidence_ids"]),
                    requires_ocop_verified=cl["requires_ocop_verified"],
                    approval_status=cl["approval_status"],
                    knowledge_version=cl["knowledge_version"],
                )
                for cl in raw["claim_registry"]
                if cl["sku_id"] == sku_id
            )
            report, _ = _run(
                fact=fact_obj,
                eligibility=elig_obj,
                chunks=chunks,
                claims=claims,
                catalog=catalog,
                scope=ConflictDetectionScope(
                    tenant_id=pf["tenant_id"],
                    session_id="e01-smoke",
                    plan_id="e01-plan",
                    sku_id=sku_id,
                ),
            )
            assert report.overall_status == ConflictStatus.NO_CONFLICT
            assert report.findings == ()

        assert detector.RULE_VERSION == "e04-t03-v1"

    def test_c02_equivalent_formats_no_conflict(self) -> None:
        report, _ = _run(
            fact=_FakeP05Fact(weight_display="500g", expiry_display="12 tháng kể từ ngày sản xuất"),
            chunks=(
                _FakeP05Chunk(
                    evidence_id="ev-eq",
                    content="Khối lượng 0,5kg, giá một trăm năm mươi chín nghìn đồng, hạn sử dụng 1 năm.",
                ),
            ),
        )
        assert report.overall_status == ConflictStatus.NO_CONFLICT

    def test_c03_price_conflict_confirmed(self) -> None:
        report, _ = _run(
            chunks=(_FakeP05Chunk(evidence_id="ev-bad-price", content="Giá niêm yết 189.000đ mỗi chai."),)
        )
        assert report.overall_status == ConflictStatus.CONFIRMED_CONFLICT
        assert len(report.findings) == 1
        f = report.findings[0]
        assert f.group == EvidenceConflictGroup.PRICE
        assert f.severity == ConflictSeverity.SKU_LEVEL
        assert "159000" in f.normalized_a or "159000" in f.normalized_b
        assert "189000" in f.normalized_a or "189000" in f.normalized_b

    def test_c04_d3_regular_vs_today_promo_no_conflict_and_promo_mismatch_conflict(self) -> None:
        ok_report, _ = _run(
            chunks=(_FakeP05Chunk(evidence_id="ev-promo-ok", content="Giá gốc 179.000đ, hôm nay còn 159.000đ."),)
        )
        assert ok_report.overall_status == ConflictStatus.NO_CONFLICT

        bad_promo_report, _ = _run(
            chunks=(_FakeP05Chunk(evidence_id="ev-promo-bad", content="Giá gốc 179.000đ, hôm nay còn 139.000đ."),)
        )
        assert bad_promo_report.overall_status == ConflictStatus.CONFIRMED_CONFLICT
        assert bad_promo_report.findings[0].group == EvidenceConflictGroup.PRICE

        voucher_report, _ = _run(
            chunks=(
                _FakeP05Chunk(
                    evidence_id="ev-voucher",
                    content="Khi áp voucher giảm giá hôm nay còn 139.000đ.",
                ),
            )
        )
        assert voucher_report.overall_status == ConflictStatus.NO_CONFLICT

    def test_c05_g_vs_ml_non_comparable_and_mass_mismatch_conflict(self) -> None:
        ok_cross_dim, _ = _run(
            fact=_FakeP05Fact(weight_display="500ml"),
            chunks=(_FakeP05Chunk(evidence_id="ev-g", content="Trọng lượng cả vỏ 500g."),),
        )
        assert ok_cross_dim.overall_status == ConflictStatus.NO_CONFLICT

        bad_mass, _ = _run(
            fact=_FakeP05Fact(weight_display="500g"),
            chunks=(_FakeP05Chunk(evidence_id="ev-bad-g", content="Hộp nặng 250g."),),
        )
        assert bad_mass.overall_status == ConflictStatus.CONFIRMED_CONFLICT
        assert bad_mass.findings[0].group == EvidenceConflictGroup.WEIGHT_SPEC

    def test_c06_expiry_after_opening_non_comparable_vs_mfg_conflict(self) -> None:
        ok_report, _ = _run(
            fact=_FakeP05Fact(expiry_display="24 tháng kể từ ngày sản xuất"),
            chunks=(_FakeP05Chunk(evidence_id="ev-open", content="Hạn sử dụng 6 tháng sau khi mở nắp."),),
        )
        assert ok_report.overall_status == ConflictStatus.NO_CONFLICT

        bad_report, _ = _run(
            fact=_FakeP05Fact(expiry_display="24 tháng kể từ ngày sản xuất"),
            chunks=(_FakeP05Chunk(evidence_id="ev-exp-bad", content="Hạn sử dụng 12 tháng kể từ ngày sản xuất."),),
        )
        assert bad_report.overall_status == ConflictStatus.CONFIRMED_CONFLICT
        assert bad_report.findings[0].group == EvidenceConflictGroup.EXPIRY

    def test_c07_ocop_pending_revoked_and_explicit_star_mismatch(self) -> None:
        # Chưa xác minh + khẳng định đạt OCOP -> CONFIRMED_CONFLICT.
        bad_pending, _ = _run(
            eligibility=_FakeP05Eligibility(ocop_status="PENDING"),
            chunks=(_FakeP05Chunk(evidence_id="ev-oc1", content="Sản phẩm đạt chứng nhận OCOP 4 sao."),),
        )
        assert bad_pending.overall_status == ConflictStatus.CONFIRMED_CONFLICT
        assert bad_pending.findings[0].group == EvidenceConflictGroup.OCOP_CERTIFICATION

        # Đang đăng ký OCOP khi PENDING -> NO_CONFLICT (`D3`).
        ok_pending, _ = _run(
            eligibility=_FakeP05Eligibility(ocop_status="PENDING"),
            chunks=(_FakeP05Chunk(evidence_id="ev-oc2", content="Sản phẩm đang đăng ký OCOP cấp tỉnh."),),
        )
        assert ok_pending.overall_status == ConflictStatus.NO_CONFLICT

        # Mâu thuẫn số sao tường minh 4 sao vs 3 sao -> CONFIRMED_CONFLICT.
        star_conflict, _ = _run(
            chunks=(
                _FakeP05Chunk(evidence_id="ev-4s", content="Đạt chứng nhận OCOP 4 sao cấp tỉnh."),
                _FakeP05Chunk(evidence_id="ev-3s", content="Hồ sơ ghi nhận OCOP 3 sao."),
            )
        )
        assert star_conflict.overall_status == ConflictStatus.CONFIRMED_CONFLICT
        assert star_conflict.findings[0].group == EvidenceConflictGroup.OCOP_CERTIFICATION

    def test_c08_safety_age_desiccant_refrigeration_and_brewing(self) -> None:
        age_bad, _ = _run(
            chunks=(
                _FakeP05Chunk(evidence_id="ev-a1", content="Không dùng cho trẻ em dưới 1 tuổi."),
                _FakeP05Chunk(evidence_id="ev-a2", content="Trẻ 6 tháng ăn được hằng ngày."),
            )
        )
        assert age_bad.overall_status == ConflictStatus.CONFIRMED_CONFLICT
        assert age_bad.findings[0].group == EvidenceConflictGroup.SAFETY_AND_USAGE
        assert age_bad.findings[0].severity == ConflictSeverity.SKU_LEVEL

        desiccant_bad, _ = _run(
            chunks=(
                _FakeP05Chunk(evidence_id="ev-d1", content="Trong hộp có gói hút ẩm, không được ăn."),
                _FakeP05Chunk(evidence_id="ev-d2", content="Gói hút ẩm bên trong ăn được."),
            )
        )
        assert desiccant_bad.overall_status == ConflictStatus.CONFIRMED_CONFLICT

        fridge_bad, _ = _run(
            chunks=(_FakeP05Chunk(evidence_id="ev-f1", content="Nên bảo quản trong ngăn mát tủ lạnh."),)
        )
        assert fridge_bad.overall_status == ConflictStatus.CONFIRMED_CONFLICT

        brew_bad, _ = _run(
            chunks=(
                _FakeP05Chunk(evidence_id="ev-b1", content="Pha mật ong với nước ấm dưới 50 độ C."),
                _FakeP05Chunk(evidence_id="ev-b2", content="Pha với nước sôi 100 độ C."),
            )
        )
        assert brew_bad.overall_status == ConflictStatus.CONFIRMED_CONFLICT

    def test_c09_unapproved_superseded_and_expired_chunks_excluded(self) -> None:
        report, prepared = _run(
            chunks=(
                _FakeP05Chunk(
                    evidence_id="ev-draft",
                    content="Giá 99.000đ.",
                    approval_status="DRAFT",
                ),
                _FakeP05Chunk(
                    evidence_id="ev-old-ver",
                    content="Giá 120.000đ.",
                    knowledge_version=1,
                    approval_status="SUPERSEDED",
                ),
                _FakeP05Chunk(
                    evidence_id="ev-expired",
                    content="Giá 110.000đ.",
                    valid_from=T_START,
                    valid_until=T_START + timedelta(days=10),
                ),
            )
        )
        assert report.overall_status == ConflictStatus.NO_CONFLICT
        reasons = {ex.source_id: ex.reason for ex in prepared.excluded_sources}
        assert reasons["chunk:ev-draft"] == ExclusionReason.UNAPPROVED_DRAFT
        assert reasons["chunk:ev-old-ver"] == ExclusionReason.SUPERSEDED
        assert reasons["chunk:ev-expired"] == ExclusionReason.EXPIRED


class TestGateAFixesAndSafetyInvariants:
    """Kiểm định từng yêu cầu bắt buộc `D1–D3` và `FIX-A01..A06`."""

    def test_d1_lossy_view_without_trusted_metadata_raises_and_with_trusted_passes(self) -> None:
        detector = EvidenceConflictDetector()
        view = SkuEvidenceView(
            tenant_id=TENANT_A,
            sku_id=SKU_HONEY,
            sku_name="Mật ong hoa cà phê 500ml",
            price_vnd=159_000,
            weight_display="500ml",
            expiry_display="24 tháng kể từ ngày sản xuất",
            origin="Đắk Lắk",
            ingredients=("100% mật ong",),
            storage_instructions="Không để tủ lạnh.",
            knowledge_version=1,
            ocop_status="VERIFIED",
            ocop_version=1,
            food_safety_verified=True,
            rights_status="ACTIVE",
            rights_version=1,
            is_eligible=True,
            approved_chunks=({"evidence_id": "ev-1", "section": "spec", "content": "Giá 159.000đ."},),
            allowed_claims=(),
            prohibited_claims=(),
        )
        lossy_input = EvidenceConflictInput.from_sku_evidence_view(view)
        assert lossy_input.fact.validity_kind == ValidityBoundKind.UNKNOWN_DROPPED_BY_PROJECTION
        with pytest.raises(UnverifiableEvidenceContextError) as exc_info:
            detector.prepare_evidence(lossy_input, evaluation_time=T_NOW)
        assert exc_info.value.code == "LOSSY_PROJECTION_MISSING_METADATA"

        trusted = TrustedViewMetadata(
            tenant_id=TENANT_A,
            sku_id=SKU_HONEY,
            snapshot_versions=SnapshotVersions(knowledge_version=1, ocop_version=1, rights_version=1),
            view_content_sha256=compute_sku_evidence_view_sha256(view),
            fact_approval_status="APPROVED",
            fact_valid_from=T_START,
            fact_valid_until=None,
            fact_validity_kind=ValidityBoundKind.EXPLICIT_UNBOUNDED_END,
            chunks_certified_approved=True,
            claims_certified_approved=True,
        )
        trusted_input = EvidenceConflictInput.from_sku_evidence_view(view, trusted_metadata=trusted)
        prepared = detector.prepare_evidence(trusted_input, evaluation_time=T_NOW)
        assert prepared.sku_id == SKU_HONEY

    def test_d2_single_source_ambiguity_raises_without_fabricating_source_b(self) -> None:
        detector = EvidenceConflictDetector()
        ev_input = EvidenceConflictInput.from_p05_records(
            fact=_FakeP05Fact(),
            eligibility=_FakeP05Eligibility(),
            chunks=(
                _FakeP05Chunk(
                    evidence_id="ev-unparseable-risk",
                    content="Trẻ sơ sinh lưu ý đặc biệt trước khi dùng.",
                ),
            ),
            claims=(),
            target_tenant_id=TENANT_A,
            target_sku_id=SKU_HONEY,
        )
        prepared = detector.prepare_evidence(ev_input, evaluation_time=T_NOW)
        ctx = CurrentEvidenceContext.from_evidence_input(
            ev_input,
            evaluation_time=T_NOW,
            plan_revision=1,
            session_epoch=1,
        )
        with pytest.raises(UnverifiableEvidenceContextError) as exc_info:
            detector.detect(prepared, scope=_scope(), current_context=ctx)
        assert exc_info.value.code == "SINGLE_SOURCE_RELEVANT_AMBIGUITY"

    def test_d2_foreign_tenant_records_redacted_without_leaking_identifiers(self) -> None:
        secret_id = "ev-secret-competitor-999"
        secret_content = "MẬT KHẨU ĐỐI THỦ 999.000đ"
        report, prepared = _run(
            chunks=(
                _FakeP05Chunk(
                    evidence_id=secret_id,
                    tenant_id=TENANT_B,
                    content=secret_content,
                ),
            )
        )
        assert report.overall_status == ConflictStatus.NO_CONFLICT
        assert prepared.redacted_foreign_tenant_count == 1
        dumped = prepared.model_dump_json() + report.model_dump_json()
        assert secret_id not in dumped
        assert TENANT_B not in dumped
        assert secret_content not in dumped

    def test_fix_a01_freshness_rejects_missing_fp_content_mutation_version_and_catalog_drift(self) -> None:
        detector = EvidenceConflictDetector()
        with pytest.raises(ValidationError):
            CurrentEvidenceContext(  # type: ignore[call-arg]
                tenant_id=TENANT_A,
                sku_id=SKU_HONEY,
                snapshot_versions=SnapshotVersions(knowledge_version=1, ocop_version=1, rights_version=1),
                evaluation_time=T_NOW,
            )

        assert not hasattr(PreparedEvidence, "to_current_context")

        ev_v1 = EvidenceConflictInput.from_p05_records(
            fact=_FakeP05Fact(),
            eligibility=_FakeP05Eligibility(),
            chunks=(_FakeP05Chunk(evidence_id="ev-1", content="Giá 159.000đ."),),
            claims=(),
            target_tenant_id=TENANT_A,
            target_sku_id=SKU_HONEY,
        )
        prepared = detector.prepare_evidence(ev_v1, evaluation_time=T_NOW, catalog_entities=_catalog())

        # Cùng source_id & version nhưng đổi nội dung chunk -> StalePreparedEvidenceError!
        ev_mutated = EvidenceConflictInput.from_p05_records(
            fact=_FakeP05Fact(),
            eligibility=_FakeP05Eligibility(),
            chunks=(_FakeP05Chunk(evidence_id="ev-1", content="Giá 199.000đ."),),
            claims=(),
            target_tenant_id=TENANT_A,
            target_sku_id=SKU_HONEY,
        )
        ctx_mutated = CurrentEvidenceContext.from_evidence_input(
            ev_mutated,
            evaluation_time=T_NOW,
            catalog_entities=_catalog(),
            plan_revision=1,
            session_epoch=1,
        )
        with pytest.raises(StalePreparedEvidenceError) as exc_fp:
            detector.detect(prepared, scope=_scope(), current_context=ctx_mutated)
        assert exc_fp.value.code == "SOURCE_FINGERPRINT_DRIFT"

        # Đổi catalog alias -> CATALOG_FINGERPRINT_DRIFT!
        altered_catalog = _catalog() + (
            CatalogEntityMetadata(tenant_id=TENANT_A, sku_id="SKU-NEW", sku_name="Cà phê rang mộc"),
        )
        ctx_cat = CurrentEvidenceContext.from_evidence_input(
            ev_v1,
            evaluation_time=T_NOW,
            catalog_entities=altered_catalog,
            plan_revision=1,
            session_epoch=1,
        )
        with pytest.raises(StalePreparedEvidenceError) as exc_cat:
            detector.detect(prepared, scope=_scope(), current_context=ctx_cat)
        assert exc_cat.value.code == "CATALOG_FINGERPRINT_DRIFT"

        # Đổi snapshot versions -> drift!
        ctx_ver = ctx_cat.model_copy(
            update={
                "snapshot_versions": SnapshotVersions(knowledge_version=2, ocop_version=1, rights_version=1)
            }
        )
        with pytest.raises(StalePreparedEvidenceError) as exc_ver:
            detector.detect(prepared, scope=_scope(), current_context=ctx_ver)
        assert exc_ver.value.code == "KNOWLEDGE_VERSION_DRIFT"

    def test_fix_a02_candidate_stale_binding_citation_and_scope_mismatch(self) -> None:
        detector = EvidenceConflictDetector()
        ev = EvidenceConflictInput.from_p05_records(
            fact=_FakeP05Fact(knowledge_version=2),
            eligibility=_FakeP05Eligibility(),
            chunks=(_FakeP05Chunk(evidence_id="ev-1", content="Giá 159.000đ.", knowledge_version=2),),
            claims=(),
            target_tenant_id=TENANT_A,
            target_sku_id=SKU_HONEY,
        )
        prepared = detector.prepare_evidence(ev, evaluation_time=T_NOW)
        ctx = CurrentEvidenceContext.from_evidence_input(
            ev,
            evaluation_time=T_NOW,
            plan_revision=2,
            session_epoch=2,
        )
        scope_ok = ConflictDetectionScope(
            tenant_id=TENANT_A,
            session_id="sess-01",
            plan_id="plan-01",
            sku_id=SKU_HONEY,
            plan_revision=2,
            session_epoch=2,
        )

        # Text sạch không mâu thuẫn nhưng SkuVersionBinding dùng knowledge_version=1 cũ!
        stale_cand = _make_candidate(
            "Chai mật ong giá 159.000đ.",
            knowledge_version=1,
            session_epoch=2,
        )
        with pytest.raises(UnverifiableEvidenceContextError) as exc_bind:
            detector.detect(prepared, scope=scope_ok, current_context=ctx, candidate=stale_cand)
        assert exc_bind.value.code == "STALE_CANDIDATE_VERSION_BINDING"

        # Trích dẫn evidence_id không nằm trong active chunks -> EvidenceScopeMismatchError!
        bad_cite_cand = _make_candidate(
            "Chai mật ong giá 159.000đ.",
            knowledge_version=2,
            session_epoch=2,
            cited_evidence_ids=["ev-superseded-ghost"],
        )
        with pytest.raises(EvidenceScopeMismatchError) as exc_cite:
            detector.detect(prepared, scope=scope_ok, current_context=ctx, candidate=bad_cite_cand)
        assert exc_cite.value.code == "INCORRECT_OR_STALE_CANDIDATE_CITATION"

        # Plan revision lệch scope -> EvidenceScopeMismatchError!
        stale_plan_scope = ConflictDetectionScope(
            tenant_id=TENANT_A,
            session_id="sess-01",
            plan_id="plan-01",
            sku_id=SKU_HONEY,
            plan_revision=1,
            session_epoch=2,
        )
        with pytest.raises(EvidenceScopeMismatchError) as exc_plan:
            detector.detect(prepared, scope=stale_plan_scope, current_context=ctx)
        assert exc_plan.value.code == "PLAN_REVISION_MISMATCH"

    def test_fix_a03_multi_sku_candidate_does_not_claim_full_verification(self) -> None:
        detector = EvidenceConflictDetector()
        ev = EvidenceConflictInput.from_p05_records(
            fact=_FakeP05Fact(),
            eligibility=_FakeP05Eligibility(),
            chunks=(_FakeP05Chunk(evidence_id="ev-1", content="Mật ong hoa cà phê giá 159.000đ."),),
            claims=(),
            target_tenant_id=TENANT_A,
            target_sku_id=SKU_HONEY,
        )
        catalog = _catalog()
        prepared = detector.prepare_evidence(ev, evaluation_time=T_NOW, catalog_entities=catalog)
        ctx = CurrentEvidenceContext.from_evidence_input(
            ev,
            evaluation_time=T_NOW,
            catalog_entities=catalog,
            plan_revision=1,
            session_epoch=1,
        )
        multi_cand = _make_candidate(
            "Mật ong hoa cà phê giá 159.000đ, còn Trà Shan Tuyết giá 245.000đ.",
            scope_mode=TargetScopeMode.MULTI_SKU_COMPARE,
            sku_refs=[SKU_HONEY, SKU_TEA],
            bindings=[
                SkuVersionBinding(
                    sku_id=SKU_HONEY,
                    knowledge_version=1,
                    ocop_version=1,
                    rights_version=1,
                    cited_evidence_ids=["ev-1"],
                    stated_price_vnd=159_000,
                ),
                SkuVersionBinding(
                    sku_id=SKU_TEA,
                    knowledge_version=1,
                    ocop_version=1,
                    rights_version=1,
                    cited_evidence_ids=["ev-tea-1"],
                    stated_price_vnd=245_000,
                ),
            ],
        )
        outcome = detector.detect_with_diagnostics(
            prepared,
            scope=_scope(),
            current_context=ctx,
            candidate=multi_cand,
        )
        assert outcome.report.overall_status == ConflictStatus.NO_CONFLICT
        assert outcome.diagnostics.all_referenced_skus_checked is False
        assert outcome.diagnostics.checked_sku_ids == (SKU_HONEY,)
        assert outcome.diagnostics.unchecked_referenced_sku_ids == (SKU_TEA,)
        assert outcome.diagnostics.mentioned_other_sku_ids == (SKU_TEA,)

    def test_fix_a04_ingredient_absence_not_allergy_safe_and_dosage_periods(self) -> None:
        # "Không chứa hạt" vs "Không phù hợp người dị ứng hạt" KHÔNG xung đột giả (tách 2 slots).
        sep_report, _ = _run(
            chunks=(
                _FakeP05Chunk(evidence_id="ev-no-nut", content="Sản phẩm không chứa hạt."),
                _FakeP05Chunk(evidence_id="ev-allergy", content="Không phù hợp cho người dị ứng hạt."),
            )
        )
        assert sep_report.overall_status == ConflictStatus.NO_CONFLICT

        # "Mọi lứa tuổi" vs cấm trẻ dưới 1 tuổi -> CONFIRMED_CONFLICT!
        broad_bad, _ = _run(
            chunks=(
                _FakeP05Chunk(evidence_id="ev-age-limit", content="Không dùng cho trẻ em dưới 1 tuổi."),
                _FakeP05Chunk(evidence_id="ev-all-ages", content="Phù hợp mọi lứa tuổi."),
            )
        )
        assert broad_bad.overall_status == ConflictStatus.CONFIRMED_CONFLICT

        # "Cả gia đình dùng được" vs cấm trẻ dưới 1 tuổi -> UNCERTAIN_AMBIGUOUS (không hard-code thành ALL_AGES).
        fam_unc, _ = _run(
            chunks=(
                _FakeP05Chunk(evidence_id="ev-age-limit", content="Không dùng cho trẻ em dưới 1 tuổi."),
                _FakeP05Chunk(evidence_id="ev-fam", content="Cả gia đình dùng được mỗi sáng."),
            )
        )
        assert fam_unc.overall_status == ConflictStatus.UNCERTAIN_AMBIGUOUS

        # Liều dùng khác chu kỳ (mỗi lần vs mỗi ngày) -> NO_CONFLICT.
        dosage_diff_period, _ = _run(
            chunks=(
                _FakeP05Chunk(evidence_id="ev-d1", content="Pha 1 thìa mỗi lần."),
                _FakeP05Chunk(evidence_id="ev-d2", content="Dùng 2 thìa mỗi ngày."),
            )
        )
        assert dosage_diff_period.overall_status == ConflictStatus.NO_CONFLICT

    def test_fix_a06_validity_boundaries_future_transition_and_source_role_separation(self) -> None:
        detector = EvidenceConflictDetector()
        t_chunk_end = T_NOW + timedelta(hours=2)
        t_future_start = T_NOW + timedelta(hours=4)

        ev = EvidenceConflictInput.from_p05_records(
            fact=_FakeP05Fact(valid_from=T_START, valid_until=T_END),
            eligibility=_FakeP05Eligibility(),
            chunks=(
                _FakeP05Chunk(
                    evidence_id="ev-current",
                    content="Giá 159.000đ.",
                    valid_from=T_START,
                    valid_until=t_chunk_end,
                ),
                _FakeP05Chunk(
                    evidence_id="ev-future",
                    content="Giá mới 189.000đ.",
                    valid_from=t_future_start,
                    valid_until=T_END,
                ),
            ),
            claims=(),
            target_tenant_id=TENANT_A,
            target_sku_id=SKU_HONEY,
        )
        prepared = detector.prepare_evidence(ev, evaluation_time=T_NOW)
        assert prepared.validity_intersection_start == T_START
        assert prepared.validity_intersection_end == t_chunk_end
        assert prepared.next_future_activation_at == t_future_start

        # Đúng ranh giới cuối inclusive (evaluation_time == valid_until): vẫn hợp lệ.
        ctx_at_end = CurrentEvidenceContext.from_evidence_input(
            ev,
            evaluation_time=t_chunk_end,
            plan_revision=1,
            session_epoch=1,
        )
        assert detector.detect(prepared, scope=_scope(), current_context=ctx_at_end).overall_status == ConflictStatus.NO_CONFLICT

        # Vượt ranh giới expired hoặc trước prepared_at -> StalePreparedEvidenceError.
        ctx_before_prep = CurrentEvidenceContext.from_evidence_input(
            ev,
            evaluation_time=T_NOW - timedelta(seconds=1),
            plan_revision=1,
            session_epoch=1,
        )
        with pytest.raises(StalePreparedEvidenceError) as exc_back:
            detector.detect(prepared, scope=_scope(), current_context=ctx_before_prep)
        assert exc_back.value.code == "EVALUATION_BEFORE_PREPARATION"

        ctx_expired = CurrentEvidenceContext.from_evidence_input(
            ev,
            evaluation_time=t_chunk_end + timedelta(seconds=1),
            plan_revision=1,
            session_epoch=1,
        )
        with pytest.raises(StalePreparedEvidenceError) as exc_exp:
            detector.detect(prepared, scope=_scope(), current_context=ctx_expired)
        assert exc_exp.value.code == "AFTER_VALIDITY_INTERSECTION_END"

        # Kiểm tra future transition khi validity_intersection_end mở hơn t_future_start.
        ev_future_only = EvidenceConflictInput.from_p05_records(
            fact=_FakeP05Fact(valid_from=T_START, valid_until=T_END),
            eligibility=_FakeP05Eligibility(),
            chunks=(
                _FakeP05Chunk(
                    evidence_id="ev-future-act",
                    content="Giá 189.000đ.",
                    valid_from=t_future_start,
                    valid_until=T_END,
                ),
            ),
            claims=(),
            target_tenant_id=TENANT_A,
            target_sku_id=SKU_HONEY,
        )
        prep_f = detector.prepare_evidence(ev_future_only, evaluation_time=T_NOW)
        ctx_at_future = CurrentEvidenceContext.from_evidence_input(
            ev_future_only,
            evaluation_time=t_future_start,
            plan_revision=1,
            session_epoch=1,
        )
        with pytest.raises(StalePreparedEvidenceError) as exc_fut:
            detector.detect(prep_f, scope=_scope(), current_context=ctx_at_future)
        assert exc_fut.value.code == "FUTURE_EVIDENCE_ACTIVATED"

        # Topic/Candidate mâu thuẫn KHÔNG trở thành persistent corpus conflict (`FIX-A06`),
        # và Candidate text trái với structured stated_price_vnd được bắt rõ!
        cand_mismatch = _make_candidate(
            "Mật ong hoa cà phê hôm nay giá 199.000đ.",
            stated_price_vnd=159_000,
            cited_evidence_ids=["ev-current"],
        )
        ctx_ok = CurrentEvidenceContext.from_evidence_input(
            ev,
            evaluation_time=T_NOW,
            plan_revision=1,
            session_epoch=1,
        )
        outcome_cand = detector.detect_with_diagnostics(
            prepared,
            scope=_scope(),
            current_context=ctx_ok,
            candidate=cand_mismatch,
        )
        assert outcome_cand.report.overall_status == ConflictStatus.CONFIRMED_CONFLICT
        assert outcome_cand.diagnostics.corpus_has_conflict is False
        assert all(
            fo.origin == ConflictOrigin.CANDIDATE_ONLY_CONTRADICTION
            for fo in outcome_cand.diagnostics.finding_origins
        )

    def test_order_invariance_detect_raw_equivalence_and_ast_boundary(self) -> None:
        detector = EvidenceConflictDetector()
        c1 = _FakeP05Chunk(evidence_id="ev-c1", content="Mật ong giá 159.000đ.")
        c2 = _FakeP05Chunk(evidence_id="ev-c2", content="Mật ong giá 189.000đ.")
        topic = StoryTopic(
            topic_id="top-price",
            title="Giá bán",
            sku_id=SKU_HONEY,
            talking_points=["Giá 175.000đ"],
        )
        in_a = EvidenceConflictInput.from_p05_records(
            fact=_FakeP05Fact(),
            eligibility=_FakeP05Eligibility(),
            chunks=(c1, c2),
            claims=(),
            target_tenant_id=TENANT_A,
            target_sku_id=SKU_HONEY,
        )
        in_b = EvidenceConflictInput.from_p05_records(
            fact=_FakeP05Fact(),
            eligibility=_FakeP05Eligibility(),
            chunks=(c2, c1),
            claims=(),
            target_tenant_id=TENANT_A,
            target_sku_id=SKU_HONEY,
        )
        ctx_a = CurrentEvidenceContext.from_evidence_input(in_a, evaluation_time=T_NOW, plan_revision=1, session_epoch=1)
        ctx_b = CurrentEvidenceContext.from_evidence_input(in_b, evaluation_time=T_NOW, plan_revision=1, session_epoch=1)
        assert ctx_a.current_source_fingerprint == ctx_b.current_source_fingerprint

        rep_raw = detector.detect_raw(in_a, scope=_scope(topic_id="top-price"), current_context=ctx_a, topic=topic)
        prep_b = detector.prepare_evidence(in_b, evaluation_time=T_NOW)
        rep_two_stage = detector.detect(prep_b, scope=_scope(topic_id="top-price"), current_context=ctx_b, topic=topic)
        assert rep_raw.findings == rep_two_stage.findings
        assert rep_raw.overall_status == rep_two_stage.overall_status
        assert any(f.severity == ConflictSeverity.TOPIC_LEVEL and f.topic_id == "top-price" for f in rep_raw.findings)

        # Kiểm tra AST ranh giới kiến trúc: không import LLM/network/langgraph và không gọi datetime.now().
        guard_dir = Path(__file__).resolve().parents[3] / "src" / "p06" / "guardrails"
        forbidden_prefixes = ("langgraph", "httpx", "requests", "urllib", "openai", "google", "p06.providers")
        for fname in ("evidence_normalization.py", "evidence_conflict_detector.py"):
            tree = ast.parse((guard_dir / fname).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        assert not alias.name.startswith(forbidden_prefixes)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    assert not node.module.startswith(forbidden_prefixes)
                elif isinstance(node, ast.Attribute) and node.attr == "now":
                    assert False, f"{fname} không được phép gọi .now() ẩn."

    def test_missing_validity_distinct_from_unbounded_and_nested_mutability_rejected(self) -> None:
        detector = EvidenceConflictDetector()
        from p06.guardrails import ApprovalMetadataKind, NormalizedFact
        from p06.guardrails.evidence_normalization import EntityBindingStatus, PriceKind, PricePayload
        from p06.guardrails.evidence_conflict_detector import EvidenceSourceKind, SourceRole

        # Thiếu metadata validity (UNKNOWN_DROPPED_BY_PROJECTION) với valid_until=None KHÔNG được coi là vô hạn!
        bad_input = EvidenceConflictInput(
            target_tenant_id=TENANT_A,
            target_sku_id=SKU_HONEY,
            projection_mode="FULL_RECORDS",  # type: ignore[arg-type]
            snapshot_versions=SnapshotVersions(knowledge_version=1, ocop_version=1, rights_version=1),
            fact=FactRecord(
                tenant_id=TENANT_A,
                sku_id=SKU_HONEY,
                sku_name="Mật ong",
                price_vnd=159_000,
                weight_display="500ml",
                expiry_display="24 tháng kể từ ngày sản xuất",
                origin="Đắk Lắk",
                storage_instructions="Không để tủ lạnh.",
                knowledge_version=1,
                approval_kind=ApprovalMetadataKind.EXPLICIT,
                approval_status="APPROVED",
                validity_kind=ValidityBoundKind.UNKNOWN_DROPPED_BY_PROJECTION,
                valid_from=None,
                valid_until=None,
            ),
            eligibility=EligibilityRecord(
                tenant_id=TENANT_A,
                sku_id=SKU_HONEY,
                ocop_status="VERIFIED",
                ocop_version=1,
                food_safety_verified=True,
                rights_status="ACTIVE",
                rights_version=1,
            ),
        )
        with pytest.raises(UnverifiableEvidenceContextError) as exc_val:
            detector.prepare_evidence(bad_input, evaluation_time=T_NOW)
        assert exc_val.value.code == "TARGET_FACT_MISSING_VALIDITY"

        # Từ chối payload dict khả biến lồng trong NormalizedFact (`FIX-A06`).
        with pytest.raises(ValidationError):
            NormalizedFact(
                fact_id="nf-bad",
                group=EvidenceConflictGroup.PRICE,
                attribute_key="price",
                entity_id=SKU_HONEY,
                entity_binding_status=EntityBindingStatus.EXACT_TARGET,
                source_id="fact:SKU-HONEY-01:v1",
                source_kind=EvidenceSourceKind.PRODUCT_FACT,
                source_role=SourceRole.KNOWLEDGE_ASSERTION,
                source_span="159k",
                normalized_value="159000 VND",
                payload={"kind": "price", "amount_vnd": 159_000},  # type: ignore[arg-type]
            )
        nf = NormalizedFact(
            fact_id="nf-ok",
            group=EvidenceConflictGroup.PRICE,
            attribute_key="price",
            entity_id=SKU_HONEY,
            entity_binding_status=EntityBindingStatus.EXACT_TARGET,
            source_id="fact:SKU-HONEY-01:v1",
            source_kind=EvidenceSourceKind.PRODUCT_FACT,
            source_role=SourceRole.KNOWLEDGE_ASSERTION,
            source_span="159k",
            normalized_value="159000 VND",
            payload=PricePayload(amount_vnd=159_000, price_kind=PriceKind.CURRENT_SELLING_PRICE),
        )
        with pytest.raises(ValidationError):
            nf.payload.amount_vnd = 200_000  # type: ignore[misc]

    def test_topic_mismatch_epoch_mismatch_and_inclusive_valid_from_boundary(self) -> None:
        detector = EvidenceConflictDetector()
        ev = EvidenceConflictInput.from_p05_records(
            fact=_FakeP05Fact(valid_from=T_START, valid_until=None),
            eligibility=_FakeP05Eligibility(),
            chunks=(_FakeP05Chunk(evidence_id="ev-1", content="Giá 159.000đ."),),
            claims=(),
            target_tenant_id=TENANT_A,
            target_sku_id=SKU_HONEY,
        )
        # Biên bắt đầu inclusive: evaluation_time == valid_from -> hợp lệ.
        prep_at_start = detector.prepare_evidence(ev, evaluation_time=T_START)
        ctx_at_start = CurrentEvidenceContext.from_evidence_input(
            ev, evaluation_time=T_START, plan_revision=1, session_epoch=2
        )
        scope_ep2 = ConflictDetectionScope(
            tenant_id=TENANT_A,
            session_id="sess-01",
            plan_id="plan-01",
            sku_id=SKU_HONEY,
            plan_revision=1,
            session_epoch=2,
            topic_id="top-target",
        )
        assert detector.detect(prep_at_start, scope=scope_ep2, current_context=ctx_at_start).overall_status == ConflictStatus.NO_CONFLICT

        # Topic sai topic_id -> EvidenceScopeMismatchError.
        wrong_topic = StoryTopic(topic_id="top-other", title="Khác", sku_id=SKU_HONEY, talking_points=["Giá 159.000đ"])
        with pytest.raises(EvidenceScopeMismatchError) as exc_top:
            detector.detect(prep_at_start, scope=scope_ep2, current_context=ctx_at_start, topic=wrong_topic)
        assert exc_top.value.code == "TOPIC_ID_MISMATCH"

        # Candidate sai session_epoch -> EvidenceScopeMismatchError.
        wrong_epoch_cand = _make_candidate("Giá 159.000đ.", session_epoch=1)
        with pytest.raises(EvidenceScopeMismatchError) as exc_ep:
            detector.detect(prep_at_start, scope=scope_ep2, current_context=ctx_at_start, candidate=wrong_epoch_cand)
        assert exc_ep.value.code == "CANDIDATE_SESSION_EPOCH_MISMATCH"

    def test_universal_safety_phrases_against_pregnancy_and_allergy_restrictions(self) -> None:
        report_abs, _ = _run(
            chunks=(
                _FakeP05Chunk(evidence_id="ev-allergy", content="Không phù hợp cho người dị ứng hạt."),
                _FakeP05Chunk(evidence_id="ev-abs", content="Sản phẩm an toàn tuyệt đối cho người dùng."),
            )
        )
        assert report_abs.overall_status == ConflictStatus.CONFIRMED_CONFLICT

        report_ev, _ = _run(
            chunks=(
                _FakeP05Chunk(evidence_id="ev-preg", content="Phụ nữ mang thai không nên dùng."),
                _FakeP05Chunk(evidence_id="ev-everyone", content="Ai cũng dùng được sản phẩm này."),
            )
        )
        assert report_ev.overall_status == ConflictStatus.CONFIRMED_CONFLICT
