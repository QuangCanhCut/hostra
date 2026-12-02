"""Các kiểu dữ liệu nguyên thủy nghiêm ngặt và hằng số hợp đồng dùng chung cho `p06` (`primitives.py`).

1. File này giải quyết vấn đề gì?
   Tách toàn bộ kiểu vô hướng nghiêm ngặt (`StrictNonNegFloat`, `StrictFalse`, `Sha256HexStr`,
   `StrictAwareDatetime`, v.v.) và hằng số hợp đồng `p06-mock-v0.1` ra một module lá (leaf module)
   để `story.py`, `resilience.py` và `providers/base.py` dùng chung mà không tạo vòng phụ thuộc import.
2. Trách nhiệm chính của module là gì?
   Định nghĩa các validator từ chối ép kiểu ngầm (`bool` giả dạng `int`/`float`, `NaN`, `inf`,
   `0` giả dạng `False`, `datetime` thiếu múi giờ, chuỗi SHA-256 sai định dạng) và xuất các alias `Annotated`.
3. Module này liên kết với các thành phần nào?
   Chỉ phụ thuộc stdlib Python và `pydantic`; được nhập bởi `p06.schemas.story`,
   `p06.schemas.resilience`, `p06.providers.base` và `p06.evaluation.models`.
4. Input và output chính là gì?
   Input là giá trị thô trong quá trình khởi tạo/deserialization Pydantic;
   Output là các kiểu Python chuẩn đã kiểm định nghiêm ngặt hoặc `ValueError` tường minh.
5. Có những constraints hoặc invariants quan trọng nào?
   - Module lá tuyệt đối không import bất kỳ module con nào khác trong `p06` để tránh circular import.
   - Bảo toàn 100% ngữ nghĩa các validator E01 (`_validate_strict_duration_sec`, `_validate_strict_false`, ...).
"""

from __future__ import annotations

import math
import re
from datetime import date, datetime
from typing import Annotated, Any, Final, Literal, Optional

from pydantic import BeforeValidator, Field, StrictInt, StringConstraints

# Phiên bản hợp đồng mock cho giai đoạn PoC Stage 03 trước khi đóng băng packages/contracts/ (P06-OPEN-5).
CONTRACT_VERSION: Final[str] = "p06-mock-v0.1"
ContractVersion = Literal["p06-mock-v0.1"]

# Nhãn trưởng thành hợp đồng dùng riêng cho các DTO nghiên cứu/cố vấn E04 (I-E04-11).
RESEARCH_MOCK_CONTRACT_MATURITY: Final[str] = "RESEARCH_MOCK_CONTRACT"
ContractMaturity = Literal["RESEARCH_MOCK_CONTRACT"]

# Chặn độ dài ước lượng một chunk <= 30s để giữ nhịp live tự nhiên và đảm bảo điểm ngắt khi có comment.
MAX_CHUNK_DURATION_SEC: Final[float] = 30.0

# Chặn thời lượng mục tiêu một StoryArc <= 3600s (1 giờ) nhằm tránh cấu hình bất thường ở cấp PoC.
MAX_ARC_DURATION_SEC: Final[int] = 3600

_SHA256_HEX_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")


def _validate_optional_non_blank_str(value: Any) -> Optional[str]:
    """Kiểm định chuỗi tùy chọn: giữ nguyên `None`, cắt khoảng trắng và cấm chuỗi rỗng.

    Args:
        value: Giá trị đầu vào cho trường chuỗi tùy chọn.

    Returns:
        Optional[str]: `None` hoặc chuỗi đã `strip()` khác rỗng.

    Raises:
        ValueError: Nếu giá trị không phải `str`/`None` hoặc sau khi `strip()` bị rỗng.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(
            f"Giá trị chuỗi tùy chọn phải là str hoặc None, nhận được {type(value).__name__}."
        )
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("Chuỗi tùy chọn không được rỗng hoặc chỉ chứa khoảng trắng.")
    return cleaned


def _validate_strict_duration_sec(value: Any) -> float:
    """Kiểm định thời lượng giây nghiêm ngặt: chỉ nhận `int`/`float` hữu hạn, từ chối `bool` và `str`.

    Lý do kỹ thuật: Trong Python, `bool` là lớp con của `int` nên `isinstance(True, int)` là `True`;
    cần chặn tường minh để tránh `True` bị ép kiểu thành `1.0` giây.

    Args:
        value: Giá trị thời lượng đầu vào.

    Returns:
        float: Giá trị thời lượng dạng số thực hữu hạn.

    Raises:
        ValueError: Nếu giá trị là `bool`, không phải `int`/`float`, hoặc không hữu hạn (`nan`/`inf`).
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(
            f"Thời lượng (giây) phải là int hoặc float thuần túy, nhận được {type(value).__name__}."
        )
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ValueError("Thời lượng (giây) phải là số hữu hạn.")
    return numeric


def _validate_strict_non_neg_float(value: Any) -> float:
    """Kiểm định số thực không âm nghiêm ngặt: từ chối `bool`, `str`, số âm và `nan`/`inf`.

    Lý do kỹ thuật: Trong Python, `bool` kế thừa `int` nên cần chặn tường minh để
    `True`/`False` không bị ép kiểu ngầm thành `1.0`/`0.0`.

    Args:
        value: Giá trị số thực đầu vào (ví dụ `latency_ms` hoặc `deadline_sec`).

    Returns:
        float: Giá trị số thực không âm hữu hạn.

    Raises:
        ValueError: Nếu giá trị là `bool`, không phải `int`/`float`, âm hoặc không hữu hạn.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(
            f"Giá trị số thực phải là int hoặc float thuần túy, nhận được {type(value).__name__}."
        )
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ValueError("Giá trị số thực bắt buộc phải hữu hạn.")
    if numeric < 0.0:
        raise ValueError("Giá trị số thực không được âm (< 0.0).")
    return numeric


def _validate_strict_positive_float(value: Any) -> float:
    """Kiểm định số thực dương hữu hạn (`> 0.0`): từ chối `bool`, `str`, `<= 0` và `nan`/`inf`.

    Args:
        value: Giá trị số thực đầu vào.

    Returns:
        float: Giá trị số thực dương hữu hạn.

    Raises:
        ValueError: Nếu giá trị không phải `int`/`float` thuần túy, `<= 0.0` hoặc không hữu hạn.
    """
    numeric = _validate_strict_non_neg_float(value)
    if numeric <= 0.0:
        raise ValueError("Giá trị số thực bắt buộc phải dương (> 0.0).")
    return numeric


def _validate_optional_strict_non_neg_float(value: Any) -> Optional[float]:
    """Kiểm định số thực không âm tùy chọn: giữ `None` cho dữ liệu chưa đo, từ chối `bool`/`nan`/`inf`/âm.

    Args:
        value: Giá trị số thực đầu vào hoặc `None`.

    Returns:
        Optional[float]: `None` hoặc số thực không âm hữu hạn.
    """
    if value is None:
        return None
    return _validate_strict_non_neg_float(value)


def _validate_strict_false(value: Any) -> Literal[False]:
    """Bảo đảm giá trị là boolean `False` thuần túy, từ chối `0`, `'false'` và `True`.

    Lý do kỹ thuật: Pydantic `Literal[False]` mặc định có thể ép kiểu `0` thành `False`
    ở chế độ non-strict; validator này khóa chặt mọi ép kiểu ngầm cho cờ thẩm quyền.

    Args:
        value: Giá trị đầu vào cho cờ thẩm quyền luôn phải là `False`.

    Returns:
        Literal[False]: Giá trị `False` hợp lệ.

    Raises:
        ValueError: Nếu `value is not False`.
    """
    if value is not False:
        raise ValueError("Cờ thẩm quyền bắt buộc phải là boolean False thuần túy.")
    return False


def _validate_sha256_hex(value: Any) -> str:
    """Kiểm định chuỗi mã băm SHA-256 chuẩn 64 ký tự hex chữ thường.

    Args:
        value: Giá trị chuỗi mã băm cần kiểm tra.

    Returns:
        str: Chuỗi 64 ký tự hex chữ thường hợp lệ.

    Raises:
        ValueError: Nếu không phải `str` hoặc không khớp định dạng `^[0-9a-f]{64}$`.
    """
    if not isinstance(value, str):
        raise ValueError(
            f"Mã băm SHA-256 phải là str, nhận được {type(value).__name__}."
        )
    cleaned = value.strip()
    if not _SHA256_HEX_RE.fullmatch(cleaned):
        raise ValueError(
            "Mã băm SHA-256 phải gồm chính xác 64 ký tự hex chữ thường ([0-9a-f]{64})."
        )
    return cleaned


def _validate_strict_aware_datetime(value: Any) -> datetime:
    """Kiểm định `datetime` có múi giờ tường minh (timezone-aware), từ chối số nguyên/epoch và naive datetime.

    Args:
        value: Đối tượng `datetime` hoặc chuỗi ISO-8601 có múi giờ.

    Returns:
        datetime: Đối tượng `datetime` có `tzinfo` và `utcoffset()` hợp lệ.

    Raises:
        ValueError: Nếu đầu vào là `bool`, số, `date` không có giờ, chuỗi sai định dạng hoặc thiếu múi giờ.
    """
    if isinstance(value, bool) or isinstance(value, (int, float)):
        raise ValueError(
            f"Datetime không chấp nhận kiểu số/bool ({type(value).__name__}); phải là datetime hoặc ISO-8601 có múi giờ."
        )
    parsed: datetime
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, date):
        raise ValueError("Chỉ nhận datetime có giờ và múi giờ, không nhận date trần.")
    elif isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Chuỗi datetime không được rỗng.")
        try:
            parsed = datetime.fromisoformat(cleaned)
        except ValueError as exc:
            raise ValueError(f"Chuỗi datetime ISO-8601 không hợp lệ: {exc}") from exc
    else:
        raise ValueError(
            f"Datetime phải là datetime hoặc str ISO-8601, nhận được {type(value).__name__}."
        )

    if parsed.tzinfo is None or parsed.tzinfo.utcoffset(parsed) is None:
        raise ValueError("Datetime bắt buộc phải có thông tin múi giờ (timezone-aware).")
    return parsed


# Các kiểu dữ liệu nghiêm ngặt dùng chung toàn module P06 (ngăn ép kiểu ngầm và chuỗi toàn khoảng trắng).
NonBlankStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
OptionalNonBlankStr = Annotated[Optional[str], BeforeValidator(_validate_optional_non_blank_str)]
StrictPositiveInt = Annotated[StrictInt, Field(ge=1)]
StrictNonNegInt = Annotated[StrictInt, Field(ge=0)]
StrictPositivePriceVnd = Annotated[StrictInt, Field(gt=0)]
StrictPositiveDurationMs = Annotated[StrictInt, Field(gt=0)]
StrictDurationSec = Annotated[
    float,
    BeforeValidator(_validate_strict_duration_sec),
    Field(gt=0.0, le=MAX_CHUNK_DURATION_SEC),
]
StrictArcDurationSec = Annotated[StrictInt, Field(gt=0, le=MAX_ARC_DURATION_SEC)]
StrictFalse = Annotated[Literal[False], BeforeValidator(_validate_strict_false)]

StrictNonNegFloat = Annotated[
    float,
    BeforeValidator(_validate_strict_non_neg_float),
    Field(ge=0.0),
]
StrictPositiveFloat = Annotated[
    float,
    BeforeValidator(_validate_strict_positive_float),
    Field(gt=0.0),
]
OptionalStrictNonNegFloat = Annotated[
    Optional[float],
    BeforeValidator(_validate_optional_strict_non_neg_float),
]
Sha256HexStr = Annotated[str, BeforeValidator(_validate_sha256_hex)]
StrictAwareDatetime = Annotated[datetime, BeforeValidator(_validate_strict_aware_datetime)]

__all__ = [
    "CONTRACT_VERSION",
    "ContractMaturity",
    "ContractVersion",
    "MAX_ARC_DURATION_SEC",
    "MAX_CHUNK_DURATION_SEC",
    "NonBlankStr",
    "OptionalNonBlankStr",
    "OptionalStrictNonNegFloat",
    "RESEARCH_MOCK_CONTRACT_MATURITY",
    "Sha256HexStr",
    "StrictArcDurationSec",
    "StrictAwareDatetime",
    "StrictDurationSec",
    "StrictFalse",
    "StrictNonNegFloat",
    "StrictNonNegInt",
    "StrictPositiveDurationMs",
    "StrictPositiveFloat",
    "StrictPositiveInt",
    "StrictPositivePriceVnd",
    "_validate_optional_non_blank_str",
    "_validate_optional_strict_non_neg_float",
    "_validate_sha256_hex",
    "_validate_strict_aware_datetime",
    "_validate_strict_duration_sec",
    "_validate_strict_false",
    "_validate_strict_non_neg_float",
    "_validate_strict_positive_float",
]
