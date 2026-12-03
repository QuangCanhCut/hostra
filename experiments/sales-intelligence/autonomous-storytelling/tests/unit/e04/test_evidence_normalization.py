"""Kiểm thử đơn vị cho tầng tách mệnh đề, gắn thực thể và chuẩn hóa tiếng Việt (`evidence_normalization.py`).

1. File này giải quyết vấn đề gì?
   Xác minh độ chính xác của toàn bộ hàm thuần tất định: tách mệnh đề an toàn số học (`FIX-A05`),
   gắn thực thể đa SKU không dùng nearest-match (`FIX-A03`), chuẩn hóa 5 nhóm thuộc tính và các khe
   an toàn tách biệt ngữ nghĩa (`FIX-A04`), đồng thời kiểm tra bất biến sâu (`FIX-A06`).
2. Trách nhiệm chính của module là gì?
   Kiểm tra kỳ vọng độc lập (hard-coded expected outputs) cho từng parser và phân giải thực thể.
3. Module này liên kết với các thành phần nào?
   Kiểm thử trực tiếp `p06.guardrails.evidence_normalization`.
4. Input và output chính là gì?
   Input là câu tiếng Việt thương mại/sản phẩm thực tế và đối kháng; Output là assertions chuẩn hóa.
5. Có những constraints hoặc invariants quan trọng nào?
   Không gọi LLM, không dùng detector để tự sinh đáp án kỳ vọng.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from pydantic import ValidationError

from p06.guardrails.evidence_normalization import (
    AmbiguousPayload,
    CatalogEntityMetadata,
    ComparisonOp,
    EntityBindingStatus,
    ExpiryAnchor,
    ExpiryPayload,
    MeasurementDimension,
    MeasurementPayload,
    MeasurementRole,
    OcopAssertionStance,
    OcopPayload,
    PriceKind,
    PricePayload,
    SafetyPayload,
    SafetySlotKind,
    SafetyStance,
    build_entity_matchers,
    extract_assertions_from_text,
    normalize_unicode_clean,
    split_clauses_numeric_safe,
)
from p06.schemas.resilience import EvidenceConflictGroup


TENANT = "tenant-01"


def _honey_catalog() -> tuple[CatalogEntityMetadata, ...]:
    return (
        CatalogEntityMetadata(
            tenant_id=TENANT,
            sku_id="SKU-HONEY-NHAN",
            sku_name="Mật ong hoa nhãn 500g",
            approved_aliases=("mật ong hoa nhãn",),
            variant_labels=("500g",),
        ),
        CatalogEntityMetadata(
            tenant_id=TENANT,
            sku_id="SKU-HONEY-BACHA",
            sku_name="Mật ong bạc hà 500g",
            approved_aliases=("mật ong bạc hà",),
            variant_labels=("500g",),
        ),
    )


class TestNumericSafeClauseSplitting:
    """Xác minh tách mệnh đề không bao giờ xé lẻ số tiền, số thập phân hoặc khoảng số (`FIX-A05`)."""

    def test_multi_sku_honey_comma_con_preserved_numbers(self) -> None:
        text = "Mật ong hoa nhãn 500g giá 159.000đ, còn mật ong bạc hà 500g giá 250.000đ."
        clauses = split_clauses_numeric_safe(text)
        assert clauses == (
            "Mật ong hoa nhãn 500g giá 159.000đ",
            "còn mật ong bạc hà 500g giá 250.000đ",
        )

    def test_regular_vs_today_promo_price_preserves_hom_nay_con(self) -> None:
        text = "Giá gốc 179.000đ, hôm nay còn 159.000đ."
        clauses = split_clauses_numeric_safe(text)
        assert clauses == (
            "Giá gốc 179.000đ",
            "hôm nay còn 159.000đ",
        )

    def test_decimal_measurement_with_comma_stays_single_clause(self) -> None:
        text = "Khối lượng 0,5kg."
        assert split_clauses_numeric_safe(text) == ("Khối lượng 0,5kg",)

    def test_combo_decimal_million_stays_single_clause(self) -> None:
        text = "Combo 2 chai có giá 1,5 triệu đồng."
        assert split_clauses_numeric_safe(text) == ("Combo 2 chai có giá 1,5 triệu đồng",)


class TestMultiSkuEntityBinding:
    """Xác minh gắn thực thể từng mệnh đề, không dùng nearest-match hoặc strip dấu mơ hồ."""

    def test_explicit_multi_sku_binds_both_cleanly(self) -> None:
        catalog = _honey_catalog()
        matchers = build_entity_matchers(
            tenant_id=TENANT,
            target_sku_id="SKU-HONEY-NHAN",
            target_sku_name="Mật ong hoa nhãn 500g",
            catalog_entities=catalog,
        )
        assertions = extract_assertions_from_text(
            "Mật ong hoa nhãn 500g giá 159.000đ, còn mật ong bạc hà 500g giá 250.000đ.",
            target_sku_id="SKU-HONEY-NHAN",
            matchers=matchers,
        )
        price_map = {a.entity_id: a for a in assertions if a.group == EvidenceConflictGroup.PRICE}
        assert set(price_map.keys()) == {"SKU-HONEY-NHAN", "SKU-HONEY-BACHA"}
        assert price_map["SKU-HONEY-NHAN"].entity_binding_status == EntityBindingStatus.EXACT_TARGET
        assert isinstance(price_map["SKU-HONEY-NHAN"].payload, PricePayload)
        assert price_map["SKU-HONEY-NHAN"].payload.amount_vnd == 159_000
        assert price_map["SKU-HONEY-BACHA"].entity_binding_status == EntityBindingStatus.EXACT_OTHER_SKU
        assert isinstance(price_map["SKU-HONEY-BACHA"].payload, PricePayload)
        assert price_map["SKU-HONEY-BACHA"].payload.amount_vnd == 250_000

    def test_ambiguous_pronoun_becomes_ambiguous_entity_without_nearest_match(self) -> None:
        catalog = _honey_catalog()
        matchers = build_entity_matchers(
            tenant_id=TENANT,
            target_sku_id="SKU-HONEY-NHAN",
            target_sku_name="Mật ong hoa nhãn 500g",
            catalog_entities=catalog,
        )
        assertions = extract_assertions_from_text(
            "Mật ong hoa nhãn giá 159.000đ, còn loại kia giá 250.000đ.",
            target_sku_id="SKU-HONEY-NHAN",
            matchers=matchers,
        )
        prices = [a for a in assertions if a.group == EvidenceConflictGroup.PRICE]
        assert len(prices) == 2
        amb = [a for a in prices if a.entity_binding_status == EntityBindingStatus.AMBIGUOUS_ENTITY]
        assert len(amb) == 1
        assert amb[0].entity_id is None
        assert isinstance(amb[0].payload, PricePayload)
        assert amb[0].payload.amount_vnd == 250_000

    def test_accent_collision_does_not_steal_other_sku(self) -> None:
        colliding = (
            CatalogEntityMetadata(
                tenant_id=TENANT,
                sku_id="SKU-A",
                sku_name="Trà xanh Ma Lục",
            ),
            CatalogEntityMetadata(
                tenant_id=TENANT,
                sku_id="SKU-B",
                sku_name="Trà xanh Mạ Lực",
            ),
        )
        matchers = build_entity_matchers(
            tenant_id=TENANT,
            target_sku_id="SKU-A",
            target_sku_name="Trà xanh Ma Lục",
            catalog_entities=colliding,
        )
        matcher_a = next(m for m in matchers if m.sku_id == "SKU-A")
        # Bỏ dấu cụm "tra xanh ma luc" trùng với SKU-B nên không được giữ làm unaccented alias.
        assert "tra xanh ma luc" not in matcher_a.unaccented_patterns


class TestNormalizationExtractors:
    """Xác minh chuẩn hóa giá, định lượng, HSD, OCOP và 8+ khe an toàn (`D3`, `FIX-A04`)."""

    def test_spoken_price_and_combo_and_discount_exclusion(self) -> None:
        matchers = build_entity_matchers(
            tenant_id=TENANT,
            target_sku_id="SKU-H",
            target_sku_name="Mật ong hoa cà phê",
        )
        spoken = extract_assertions_from_text(
            "Giá bán một trăm năm mươi chín nghìn đồng, giảm trực tiếp 20k.",
            target_sku_id="SKU-H",
            matchers=matchers,
        )
        prices = [a.payload for a in spoken if isinstance(a.payload, PricePayload)]
        assert len(prices) == 1
        assert prices[0].amount_vnd == 159_000
        assert prices[0].price_kind == PriceKind.CURRENT_SELLING_PRICE

        combo = extract_assertions_from_text(
            "Combo 2 chai có giá 1,5 triệu đồng.",
            target_sku_id="SKU-H",
            matchers=matchers,
        )
        combo_p = [a.payload for a in combo if isinstance(a.payload, PricePayload)]
        assert len(combo_p) == 1
        assert combo_p[0].amount_vnd == 1_500_000
        assert combo_p[0].price_kind == PriceKind.COMBO_PRICE
        assert combo_p[0].pack_quantity == 2

        amb = extract_assertions_from_text(
            "Giá bán tầm trăm rưỡi hai trăm.",
            target_sku_id="SKU-H",
            matchers=matchers,
        )
        assert any(isinstance(a.payload, AmbiguousPayload) for a in amb)

    def test_measurement_equivalence_and_serving_separation(self) -> None:
        matchers = build_entity_matchers(
            tenant_id=TENANT,
            target_sku_id="SKU-T",
            target_sku_name="Trà Shan Tuyết",
        )
        net_kg = extract_assertions_from_text(
            "Khối lượng 0,5kg.",
            target_sku_id="SKU-T",
            matchers=matchers,
        )
        net_g = extract_assertions_from_text(
            "Hộp 500g.",
            target_sku_id="SKU-T",
            matchers=matchers,
        )
        p1 = next(a.payload for a in net_kg if isinstance(a.payload, MeasurementPayload))
        p2 = next(a.payload for a in net_g if isinstance(a.payload, MeasurementPayload))
        assert p1.dimension == MeasurementDimension.MASS_MG == p2.dimension
        assert p1.value == 500_000 == p2.value

        serving = extract_assertions_from_text(
            "Cho khoảng 5g trà vào ấm 150ml nước ấm.",
            target_sku_id="SKU-T",
            matchers=matchers,
        )
        serv_payloads = [a.payload for a in serving if isinstance(a.payload, MeasurementPayload)]
        assert len(serv_payloads) == 2
        assert all(p.role == MeasurementRole.SERVING_PORTION for p in serv_payloads)

    def test_expiry_anchors_and_return_policy_not_confused(self) -> None:
        matchers = build_entity_matchers(
            tenant_id=TENANT,
            target_sku_id="SKU-M",
            target_sku_name="Mắc ca",
        )
        shipping = extract_assertions_from_text(
            "Hỗ trợ đổi mới 1-1 trong vòng 7 ngày nếu chai bị nứt vỡ.",
            target_sku_id="SKU-M",
            matchers=matchers,
        )
        assert not any(a.group == EvidenceConflictGroup.EXPIRY for a in shipping)

        after_open = extract_assertions_from_text(
            "Hạn sử dụng 6 tháng sau khi mở nắp.",
            target_sku_id="SKU-M",
            matchers=matchers,
        )
        ep = next(a.payload for a in after_open if isinstance(a.payload, ExpiryPayload))
        assert ep.value_months == Decimal("6")
        assert ep.anchor == ExpiryAnchor.AFTER_OPENING

        # FINAL-03: "1 tháng rưỡi" và "1,5 tháng" giữ nguyên Decimal("1.5") tháng, KHÔNG quy đổi cứng 45 ngày.
        half_m = extract_assertions_from_text(
            "Hạn sử dụng 1 tháng rưỡi kể từ ngày sản xuất.",
            target_sku_id="SKU-M",
            matchers=matchers,
        )
        ep_half = next(a.payload for a in half_m if isinstance(a.payload, ExpiryPayload))
        assert ep_half.value_months == Decimal("1.5")
        assert ep_half.value_days is None

        comma_half = extract_assertions_from_text(
            "Hạn sử dụng 1,5 tháng kể từ ngày sản xuất.",
            target_sku_id="SKU-M",
            matchers=matchers,
        )
        ep_comma = next(a.payload for a in comma_half if isinstance(a.payload, ExpiryPayload))
        assert ep_comma.value_months == Decimal("1.5")
        assert ep_comma.value_days is None

        # JSON round-trip bảo toàn exact Decimal và từ chối float/bool bất hợp lệ nếu cần.
        roundtrip = ExpiryPayload.model_validate_json(ep_half.model_dump_json())
        assert roundtrip == ep_half
        assert isinstance(roundtrip.value_months, Decimal)

        spoken_year = extract_assertions_from_text(
            "Hạn sử dụng một năm, nửa năm sau khi mở nắp.",
            target_sku_id="SKU-M",
            matchers=matchers,
        )
        months_vals = sorted(
            a.payload.value_months
            for a in spoken_year
            if isinstance(a.payload, ExpiryPayload) and a.payload.value_months is not None
        )
        assert months_vals == [Decimal("6"), Decimal("12")]

    def test_ocop_never_infers_stars_from_code(self) -> None:
        matchers = build_entity_matchers(
            tenant_id=TENANT,
            target_sku_id="SKU-H",
            target_sku_name="Mật ong",
        )
        from_code_only = extract_assertions_from_text(
            "Mã hồ sơ SYNTH-OCOP-4S-DL-001 đang đăng ký OCOP.",
            target_sku_id="SKU-H",
            matchers=matchers,
        )
        op = next(a.payload for a in from_code_only if isinstance(a.payload, OcopPayload))
        assert op.stance == OcopAssertionStance.PENDING_OR_UNVERIFIED
        assert op.star_rating is None

    def test_safety_ingredient_absence_separated_from_allergy_and_doctor_consult(self) -> None:
        matchers = build_entity_matchers(
            tenant_id=TENANT,
            target_sku_id="SKU-M",
            target_sku_name="Mắc ca",
        )
        no_nuts = extract_assertions_from_text(
            "Sản phẩm không chứa hạt.",
            target_sku_id="SKU-M",
            matchers=matchers,
        )
        p_ing = next(a.payload for a in no_nuts if isinstance(a.payload, SafetyPayload))
        assert p_ing.slot == SafetySlotKind.INGREDIENT_PRESENCE
        assert p_ing.stance == SafetyStance.ABSENT

        consult = extract_assertions_from_text(
            "Trẻ em dưới 1 tuổi cần tham khảo ý kiến bác sĩ trước khi dùng.",
            target_sku_id="SKU-M",
            matchers=matchers,
        )
        p_age = next(a.payload for a in consult if isinstance(a.payload, SafetyPayload))
        assert p_age.slot == SafetySlotKind.AGE_RESTRICTION
        assert p_age.stance == SafetyStance.CONSULT_DOCTOR
        assert p_age.comparator == ComparisonOp.LT
        assert p_age.numeric_max == 12.0

        family = extract_assertions_from_text(
            "Cả gia đình cùng thưởng thức mỗi sáng.",
            target_sku_id="SKU-M",
            matchers=matchers,
        )
        # "Cả gia đình cùng thưởng thức" không phải khẳng định an toàn cho mọi lứa tuổi.
        assert not any(
            isinstance(a.payload, SafetyPayload)
            and a.payload.slot == SafetySlotKind.BROAD_SAFETY_CLAIM
            and a.payload.subject == "ALL_AGES"
            for a in family
        )

    def test_deep_immutability_of_payloads(self) -> None:
        payload = PricePayload(amount_vnd=159_000, price_kind=PriceKind.CURRENT_SELLING_PRICE)
        with pytest.raises(ValidationError):
            payload.amount_vnd = 200_000  # type: ignore[misc]
