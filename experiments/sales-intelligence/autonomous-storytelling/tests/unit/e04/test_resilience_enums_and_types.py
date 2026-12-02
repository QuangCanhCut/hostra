"""Kiểm thử đơn vị cho 10 Enum, kiểu nguyên thủy nghiêm ngặt và tính bất biến sâu (`E04-T02`).

1. File này giải quyết vấn đề gì?
   Xác minh đầy đủ 10 Enum chuẩn theo §3.8, các bộ kiểm định kiểu nghiêm ngặt (`Sha256HexStr`,
   `StrictAwareDatetime`, `StrictFalse`, `StrictNonNegFloat`, `StrictPositiveFloat`), chống nhập vòng
   và tính bất biến sâu (`frozen=True`, `extra="forbid"`, `revalidate_instances="always"`).
2. Trách nhiệm chính của module là gì?
   Đảm bảo từ chối trường thừa, enum sai, bool giả dạng int/float, NaN/inf, số âm, SHA-256 sai
   và datetime thiếu múi giờ; đồng thời kiểm chứng JSON round-trip và cập nhật tái kiểm định.
3. Module này liên kết với các thành phần nào?
   Kiểm thử trực tiếp `p06.schemas.primitives`, `p06.schemas.resilience`, `p06.schemas` và `p06`.
4. Input và output chính là gì?
   Input là các giá trị hợp lệ/biên/bất hợp lệ cho enum và primitives; Output là kết quả pytest tất định.
5. Có những constraints hoặc invariants quan trọng nào?
   Chạy 100% offline, không gọi API ngoài và không phụ thuộc vào thứ tự import module.
"""

from __future__ import annotations

import importlib
import math
import subprocess
import sys
from datetime import datetime, timezone

import pytest
from pydantic import BaseModel, ConfigDict, ValidationError

import p06
import p06.schemas as schemas_pkg
from p06.schemas.primitives import (
    CONTRACT_VERSION,
    RESEARCH_MOCK_CONTRACT_MATURITY,
    OptionalStrictNonNegFloat,
    Sha256HexStr,
    StrictAwareDatetime,
    StrictFalse,
    StrictNonNegFloat,
    StrictPositiveFloat,
)
from p06.schemas.resilience import (
    CallRole,
    ConflictSeverity,
    ConflictStatus,
    DegradationType,
    EvidenceConflictGroup,
    QualifierCategory,
    QualifierCheckStatus,
    ReplanTier,
    TopicBlockReason,
    TopicBlockScope,
)


class _PrimitivesProbe(BaseModel):
    """Model nội bộ phục vụ kiểm thử đơn vị cho các kiểu nguyên thủy trong `primitives.py`."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    non_neg_f: StrictNonNegFloat = 0.0
    pos_f: StrictPositiveFloat = 1.0
    opt_f: OptionalStrictNonNegFloat = None
    strict_false: StrictFalse = False
    digest: Sha256HexStr = "a" * 64
    ts: StrictAwareDatetime = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)


class TestResilienceEnums:
    """Kiểm định đầy đủ tên, giá trị và từ chối giá trị lạ cho toàn bộ 10 Enum E04."""

    def test_all_10_enums_match_locked_spec_members(self) -> None:
        """Xác nhận đủ 10 Enum và chính xác các thành viên theo §3.8."""
        assert [m.value for m in ReplanTier] == [
            "NONE",
            "TACTICAL_IN_PLAN_REPLAN",
            "ADVISORY_PLAN_REVISION_PROPOSAL",
        ]
        assert [m.value for m in TopicBlockReason] == [
            "TEMPORARILY_UNAVAILABLE",
            "POLICY_PROHIBITED",
            "CONTRADICTORY_EVIDENCE",
            "NOVELTY_EXHAUSTED_OR_REPETITION",
            "OWNER_ACTION_REQUIRED",
        ]
        assert [m.value for m in TopicBlockScope] == [
            "TURN_LOCAL",
            "WINDOW_BOUNDED",
            "VERSION_BOUNDED",
            "PLAN_REVISION_BOUNDED",
        ]
        assert [m.value for m in EvidenceConflictGroup] == [
            "PRICE",
            "WEIGHT_SPEC",
            "EXPIRY",
            "OCOP_CERTIFICATION",
            "SAFETY_AND_USAGE",
        ]
        assert [m.value for m in ConflictSeverity] == [
            "FIELD_LEVEL",
            "TOPIC_LEVEL",
            "SKU_LEVEL",
        ]
        assert [m.value for m in ConflictStatus] == [
            "NO_CONFLICT",
            "CONFIRMED_CONFLICT",
            "UNCERTAIN_AMBIGUOUS",
        ]
        assert [m.value for m in QualifierCategory] == [
            "CRITICAL_SAFETY",
            "REGULATORY_SYNTHETIC_SCOPE",
            "COMMERCIAL_AND_MEASUREMENT",
        ]
        assert [m.value for m in QualifierCheckStatus] == [
            "PASS",
            "FAIL",
            "UNCERTAIN",
        ]
        assert [m.value for m in DegradationType] == [
            "NONE",
            "FALLBACK_USED",
            "TRANSIENT_RECOVERED",
            "REPLAN_L1_APPLIED",
            "REPLAN_L2_ESCALATED",
            "INFRA_SAFE_ABORT",
            "LOGIC_SAFE_ABORT",
        ]
        assert [m.value for m in CallRole] == [
            "INITIAL_DRAFT",
            "REPLAN_DRAFT",
            "BOUNDED_REWRITE",
            "TRANSIENT_RETRY",
            "UNKNOWN",
        ]

    def test_enums_exported_at_package_roots(self) -> None:
        """Kiểm tra toàn bộ 10 Enum và hằng số hợp đồng được tái xuất công khai."""
        for symbol in (
            "ReplanTier",
            "TopicBlockReason",
            "TopicBlockScope",
            "EvidenceConflictGroup",
            "ConflictSeverity",
            "ConflictStatus",
            "QualifierCategory",
            "QualifierCheckStatus",
            "DegradationType",
            "CallRole",
        ):
            assert hasattr(schemas_pkg, symbol)
            assert hasattr(p06, symbol)
            assert symbol in schemas_pkg.__all__
            assert symbol in p06.__all__

        assert CONTRACT_VERSION == "p06-mock-v0.1"
        assert RESEARCH_MOCK_CONTRACT_MATURITY == "RESEARCH_MOCK_CONTRACT"


class TestStrictPrimitivesAndCycleSafety:
    """Kiểm định từ chối bool/NaN/inf/naive-datetime/invalid-sha256 và không có circular import."""

    @pytest.mark.parametrize("bad_val", [True, False, -0.1, math.nan, math.inf, -math.inf, "1.0"])
    def test_strict_non_neg_float_rejects_invalid_values(self, bad_val: object) -> None:
        """Từ chối bool, số âm, NaN, inf và chuỗi số trên `StrictNonNegFloat` / `OptionalStrictNonNegFloat`."""
        with pytest.raises(ValidationError):
            _PrimitivesProbe(non_neg_f=bad_val)  # type: ignore[arg-type]
        with pytest.raises(ValidationError):
            _PrimitivesProbe(opt_f=bad_val)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_val", [0, 0.0, True, False, -1.0, math.nan, math.inf, "2.5"])
    def test_strict_positive_float_rejects_non_positive_and_non_finite(self, bad_val: object) -> None:
        """Từ chối 0, số âm, bool, NaN, inf và chuỗi trên `StrictPositiveFloat`."""
        with pytest.raises(ValidationError):
            _PrimitivesProbe(pos_f=bad_val)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_false", [True, 0, 1, "false", "False", None])
    def test_strict_false_rejects_non_literal_false(self, bad_false: object) -> None:
        """Khóa chặt `StrictFalse`: chỉ chấp nhận `False` thuần túy, từ chối `0` và `'false'`."""
        with pytest.raises(ValidationError):
            _PrimitivesProbe(strict_false=bad_false)  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "bad_sha",
        [
            "",
            "abc",
            "a" * 63,
            "a" * 65,
            "A" * 64,
            "g" * 64,
            "sha256:" + ("a" * 64),
            12345,
        ],
    )
    def test_sha256_hex_rejects_invalid_hashes(self, bad_sha: object) -> None:
        """Từ chối chuỗi không phải đúng 64 ký tự hex chữ thường."""
        with pytest.raises(ValidationError):
            _PrimitivesProbe(digest=bad_sha)  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "bad_dt",
        [
            datetime(2026, 12, 1, 10, 0),
            "2026-12-01T10:00:00",
            "not-a-date",
            1700000000,
            True,
            "",
        ],
    )
    def test_strict_aware_datetime_rejects_naive_and_numeric(self, bad_dt: object) -> None:
        """Từ chối datetime thiếu múi giờ, epoch số nguyên và chuỗi sai định dạng."""
        with pytest.raises(ValidationError):
            _PrimitivesProbe(ts=bad_dt)  # type: ignore[arg-type]

    def test_primitives_probe_json_roundtrip_and_immutability(self) -> None:
        """Kiểm tra JSON round-trip và khóa gán thuộc tính của model `frozen=True`."""
        probe = _PrimitivesProbe(non_neg_f=0, pos_f=2, opt_f=0.0, ts="2026-12-01T10:00:00Z")  # type: ignore[arg-type]
        assert probe.non_neg_f == 0.0
        assert probe.opt_f == 0.0
        restored = _PrimitivesProbe.model_validate_json(probe.model_dump_json())
        assert restored == probe

        with pytest.raises(ValidationError):
            probe.pos_f = 5.0  # type: ignore[misc]
        with pytest.raises(ValidationError):
            _PrimitivesProbe(unknown_field="x")  # type: ignore[call-arg]

    @pytest.mark.parametrize(
        "module_order",
        [
            ("p06.schemas.resilience", "p06.schemas.story", "p06.providers.base", "p06.evaluation.models"),
            ("p06.evaluation.models", "p06.providers.base", "p06.schemas.state", "p06.schemas.resilience"),
            ("p06.agent.deps", "p06.schemas", "p06"),
        ],
    )
    def test_no_circular_imports_across_import_orders(self, module_order: tuple[str, ...]) -> None:
        """Xác minh không có vòng phụ thuộc import ở bất kỳ thứ tự nhập module nào."""
        code = "; ".join(f"import {name}" for name in module_order)
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"Import cycle detected for {module_order}: {proc.stderr}"
        importlib.invalidate_caches()
