"""Chuẩn hóa bằng chứng tất định và phân giải thực thể đa SKU cho `EvidenceConflictDetector` (`E04-T03`).

1. File này giải quyết vấn đề gì?
   Cung cấp tầng trích xuất, tách mệnh đề an toàn số học (`FIX-A05`), gán thực thể SKU tường minh
   (`FIX-A03`) và chuẩn hóa giá trị cho 5 nhóm kiểm tra mâu thuẫn (`PRICE`, `WEIGHT_SPEC`, `EXPIRY`,
   `OCOP_CERTIFICATION`, `SAFETY_AND_USAGE`) hoàn toàn không dùng LLM.
2. Trách nhiệm chính của module là gì?
   - Định nghĩa các payload bất biến sâu (`NormalizedPayload`, `CatalogEntityMetadata`) không chứa
     `dict`/`list` khả biến (`FIX-A06`).
   - Tách mệnh đề bảo toàn số tiền có dấu chấm/phẩy (`159.000đ`, `0,5kg`, `1,5 triệu`), ngày tháng
     và khoảng số.
   - Bảo toàn toán tử so sánh và khoảng giá/nhiệt độ/tuổi/liều dùng (`<`, `<=`, `>`, `>=`, `RANGE`),
     đồng thời tách ngữ cảnh giá gốc/khuyến mãi/điều kiện từ cửa sổ cục bộ quanh con số (`F-04`, `F-05`).
   - Gán assertions vào đúng SKU theo danh mục hợp lệ, từ chối mọi heuristic nearest-match và đánh
     dấu `AMBIGUOUS_ENTITY` khi mơ hồ đại từ/đa SKU hoặc sản phẩm ngoài danh mục (`F-07`).
3. Module này liên kết với các thành phần nào?
   Chỉ dùng stdlib Python, `pydantic`, `p06.schemas.primitives` và `EvidenceConflictGroup` trong
   `p06.schemas.resilience`; được `evidence_conflict_detector.py` sử dụng ở cả Stage 1 và Stage 2.
4. Input và output chính là gì?
   Input là văn bản sản phẩm/chính sách/thoại, ngữ cảnh SKU mục tiêu và metadata danh mục;
   Output là chuỗi `ExtractedAssertion` chứa `NormalizedPayload` bất biến và `EntityBindingStatus`.
5. Có những constraints hoặc invariants quan trọng nào?
   - Tuyệt đối không dùng LLM, mạng, thời gian hệ thống ẩn hoặc random.
   - Không chuyển đổi chéo khối lượng (`mg/g/kg`) sang thể tích (`ml/l`).
   - Không suy diễn số sao OCOP từ `ocop_code`.
   - Không đánh đồng sự vắng mặt thành phần (`không chứa hạt`) với an toàn dị ứng (`dị ứng hạt`).
"""

from __future__ import annotations

import math
import re
import unicodedata
from datetime import date
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Annotated, Any, Final, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, field_validator, model_validator

from p06.schemas.primitives import (
    NonBlankStr,
    OptionalNonBlankStr,
    StrictPositiveInt,
)
from p06.schemas.resilience import EvidenceConflictGroup


# ---------------------------------------------------------------------------
# Enumerations & Deeply Immutable Payloads (FIX-A06)
# ---------------------------------------------------------------------------


class EntityBindingStatus(str, Enum):
    """Trạng thái gắn kết thực thể SKU cho một assertion trích xuất từ văn bản."""

    EXACT_TARGET = "EXACT_TARGET"
    EXACT_OTHER_SKU = "EXACT_OTHER_SKU"
    AMBIGUOUS_ENTITY = "AMBIGUOUS_ENTITY"


class PriceKind(str, Enum):
    """Phân loại ngữ nghĩa của mức giá được nêu trong bằng chứng hoặc lời thoại (D3)."""

    CURRENT_SELLING_PRICE = "CURRENT_SELLING_PRICE"
    REGULAR_PRICE = "REGULAR_PRICE"
    PROMO_PRICE = "PROMO_PRICE"
    COMBO_PRICE = "COMBO_PRICE"
    WHOLESALE_PRICE = "WHOLESALE_PRICE"
    DISCOUNT_AMOUNT = "DISCOUNT_AMOUNT"


class MeasurementDimension(str, Enum):
    """Chiều đo vật lý chuẩn hóa, tuyệt đối không chuyển đổi chéo giữa các chiều khác nhau."""

    MASS_MG = "MASS_MG"
    VOLUME_ML = "VOLUME_ML"
    PACK_COUNT = "PACK_COUNT"


class MeasurementRole(str, Enum):
    """Vai trò của định lượng: quy cách sản phẩm chính vs khẩu phần pha chế/sử dụng."""

    NET_PRODUCT_SPEC = "NET_PRODUCT_SPEC"
    SERVING_PORTION = "SERVING_PORTION"
    PACK_QUANTITY = "PACK_QUANTITY"


class ExpiryAnchor(str, Enum):
    """Mốc tính hạn sử dụng nhằm phân biệt thông số cùng số nhưng khác mốc thời gian."""

    FROM_MFG = "FROM_MFG"
    AFTER_OPENING = "AFTER_OPENING"
    ABSOLUTE_DATE = "ABSOLUTE_DATE"
    UNSPECIFIED = "UNSPECIFIED"


class OcopAssertionStance(str, Enum):
    """Lập trường của khẳng định liên quan đến chứng nhận OCOP."""

    CERTIFIED_CLAIM = "CERTIFIED_CLAIM"
    PENDING_OR_UNVERIFIED = "PENDING_OR_UNVERIFIED"
    DENIED_OR_REVOKED = "DENIED_OR_REVOKED"


class SafetySlotKind(str, Enum):
    """Các khe an toàn & hướng dẫn sử dụng hữu hạn được hỗ trợ trong E04-T03 (FIX-A04)."""

    AGE_RESTRICTION = "AGE_RESTRICTION"
    INGREDIENT_PRESENCE = "INGREDIENT_PRESENCE"
    ALLERGEN_RESTRICTION = "ALLERGEN_RESTRICTION"
    BROAD_SAFETY_CLAIM = "BROAD_SAFETY_CLAIM"
    PREGNANCY_WARNING = "PREGNANCY_WARNING"
    DESICCANT_INGESTION = "DESICCANT_INGESTION"
    STORAGE_TEMPERATURE = "STORAGE_TEMPERATURE"
    BREWING_TEMPERATURE = "BREWING_TEMPERATURE"
    DOSAGE = "DOSAGE"
    USAGE_RESTRICTION = "USAGE_RESTRICTION"


class SafetyStance(str, Enum):
    """Lập trường an toàn tường minh sau khi tách biệt rõ cấm, cảnh báo, hỏi bác sĩ và cho phép."""

    ALLOWED = "ALLOWED"
    PROHIBITED = "PROHIBITED"
    CAUTION = "CAUTION"
    CONSULT_DOCTOR = "CONSULT_DOCTOR"
    PRESENT = "PRESENT"
    ABSENT = "ABSENT"
    DO_NOT_EAT = "DO_NOT_EAT"
    EDIBLE = "EDIBLE"
    PRESENT_UNSPECIFIED = "PRESENT_UNSPECIFIED"
    REQUIRED = "REQUIRED"
    FORBIDDEN = "FORBIDDEN"
    RECOMMENDED = "RECOMMENDED"
    MAX_LIMIT = "MAX_LIMIT"
    UNSPECIFIED = "UNSPECIFIED"


class ComparisonOp(str, Enum):
    """Toán tử so sánh được bảo toàn từ biểu thức tiếng Việt."""

    EQ = "EQ"
    LT = "LT"
    LE = "LE"
    GT = "GT"
    GE = "GE"
    RANGE = "RANGE"
    ALL = "ALL"


class PricePayload(BaseModel):
    """Payload bất biến cho thông số giá tiền chuẩn hóa về VNĐ (hỗ trợ comparator và range)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    kind: Literal["price"] = "price"
    amount_vnd: StrictPositiveInt
    amount_max_vnd: Optional[StrictPositiveInt] = None
    comparator: ComparisonOp = ComparisonOp.EQ
    price_kind: PriceKind
    pack_quantity: Optional[StrictPositiveInt] = None
    condition_scope: OptionalNonBlankStr = None
    variant_label: OptionalNonBlankStr = None

    @model_validator(mode="after")
    def validate_price_range(self) -> PricePayload:
        if self.amount_max_vnd is not None and self.amount_max_vnd < self.amount_vnd:
            raise ValueError("amount_max_vnd phải >= amount_vnd.")
        return self


class MeasurementPayload(BaseModel):
    """Payload bất biến cho khối lượng (`mg`), thể tích (`ml`), quy cách đóng gói và bao bì."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    kind: Literal["measurement"] = "measurement"
    value: StrictPositiveInt
    dimension: MeasurementDimension
    role: MeasurementRole
    pack_count: Optional[StrictPositiveInt] = None
    unit_value: Optional[StrictPositiveInt] = None
    container_type: OptionalNonBlankStr = None
    variant_label: OptionalNonBlankStr = None


def _canonical_positive_decimal(value: Any) -> Decimal:
    """Chuẩn hóa số `Decimal` dương hữu hạn, giữ nguyên ngữ nghĩa lịch và round-trip JSON an toàn."""
    if isinstance(value, bool):
        raise ValueError("value_months không chấp nhận bool.")
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("value_months không chấp nhận NaN/Inf.")
        dec = Decimal(str(value))
    elif isinstance(value, (int, Decimal)):
        dec = Decimal(value)
    elif isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("value_months không được rỗng.")
        try:
            dec = Decimal(cleaned)
        except InvalidOperation as exc:
            raise ValueError(f"value_months không hợp lệ: {value!r}") from exc
    else:
        raise ValueError(f"Kiểu dữ liệu value_months không hợp lệ: {type(value).__name__}")
    if not dec.is_finite() or dec <= 0:
        raise ValueError("value_months phải là số Decimal dương hữu hạn.")
    normalized = dec.normalize()
    if normalized == normalized.to_integral_value():
        return Decimal(int(normalized))
    return normalized


class ExpiryPayload(BaseModel):
    """Payload bất biến cho hạn sử dụng chuẩn hóa kèm mốc thời gian, Decimal tháng và số lô nếu có."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    kind: Literal["expiry"] = "expiry"
    value_days: Optional[StrictPositiveInt] = None
    value_months: Optional[Decimal] = None
    anchor: ExpiryAnchor = ExpiryAnchor.UNSPECIFIED
    absolute_date_iso: OptionalNonBlankStr = None
    batch_id: OptionalNonBlankStr = None

    @field_validator("value_months", mode="before")
    @classmethod
    def validate_value_months(cls, value: Any) -> Optional[Decimal]:
        if value is None:
            return None
        return _canonical_positive_decimal(value)


class OcopPayload(BaseModel):
    """Payload bất biến cho khẳng định OCOP (trạng thái thực tế, số sao, mã, cấp độ, synthetic scope)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    kind: Literal["ocop"] = "ocop"
    stance: OcopAssertionStance
    star_rating: Optional[StrictPositiveInt] = None
    official_status: OptionalNonBlankStr = None
    ocop_code: OptionalNonBlankStr = None
    ocop_level: OptionalNonBlankStr = None
    is_synthetic_scope: Optional[StrictBool] = None


class SafetyPayload(BaseModel):
    """Payload bất biến cho một khe an toàn hoặc hướng dẫn sử dụng cụ thể."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    kind: Literal["safety"] = "safety"
    slot: SafetySlotKind
    stance: SafetyStance
    subject: OptionalNonBlankStr = None
    comparator: ComparisonOp = ComparisonOp.EQ
    numeric_min: Optional[StrictFloat] = None
    numeric_max: Optional[StrictFloat] = None
    unit: OptionalNonBlankStr = None
    period: OptionalNonBlankStr = None
    condition_scope: OptionalNonBlankStr = None


class AmbiguousPayload(BaseModel):
    """Payload bất biến cho biểu thức mơ hồ hoặc risk-trigger không phân tích đủ."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    kind: Literal["ambiguous"] = "ambiguous"
    ambiguity_code: NonBlankStr
    trigger_phrase: NonBlankStr


NormalizedPayload = Annotated[
    Union[
        PricePayload,
        MeasurementPayload,
        ExpiryPayload,
        OcopPayload,
        SafetyPayload,
        AmbiguousPayload,
    ],
    Field(discriminator="kind"),
]


class CatalogEntityMetadata(BaseModel):
    """Metadata danh mục SKU đã kiểm chứng phục vụ phân giải thực thể (chỉ hỗ trợ attribution)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    tenant_id: NonBlankStr
    sku_id: NonBlankStr
    sku_name: NonBlankStr
    approved_aliases: tuple[NonBlankStr, ...] = ()
    variant_labels: tuple[NonBlankStr, ...] = ()


class ExtractedAssertion(BaseModel):
    """Một assertion chuẩn hóa sau bước tách mệnh đề và gán thực thể SKU."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    group: EvidenceConflictGroup
    attribute_key: NonBlankStr
    entity_id: OptionalNonBlankStr = None
    entity_binding_status: EntityBindingStatus
    source_span: NonBlankStr
    normalized_value: NonBlankStr
    payload: NormalizedPayload


class EntityMatcher(BaseModel):
    """Bộ đối khớp mẫu đã biên dịch logic nhận diện một SKU trong tenant."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    sku_id: NonBlankStr
    sku_name: NonBlankStr
    accented_patterns: tuple[NonBlankStr, ...]
    unaccented_patterns: tuple[NonBlankStr, ...]
    variant_labels: tuple[NonBlankStr, ...] = ()


# ---------------------------------------------------------------------------
# Constants, Stopwords & Linear-Time Regex Patterns
# ---------------------------------------------------------------------------

_GENERIC_ALIAS_STOPWORDS: Final[frozenset[str]] = frozenset(
    {
        "san pham",
        "dac san",
        "nguyen chat",
        "tu nhien",
        "chinh hang",
        "cao cap",
        "truyen thong",
        "dong goi",
        "chai thuy tinh",
        "hop thiec",
        "hop nhua",
        "hut chan khong",
        "say nut vo",
        "mat ong",
        "tra",
        "hat",
        "combo",
        "viet nam",
        "tinh",
        "huyen",
        "xa",
    }
)

_AMBIGUOUS_PRONOUN_CUES: Final[tuple[str, ...]] = (
    "loại này",
    "loại kia",
    "loại trên",
    "loại dưới",
    "loại khác",
    "chai này",
    "chai kia",
    "hộp này",
    "hộp kia",
    "gói này",
    "gói kia",
    "túi này",
    "túi kia",
    "sản phẩm này",
    "sản phẩm kia",
    "sản phẩm còn lại",
    "sp này",
    "sp kia",
    "sp còn lại",
    "mẫu này",
    "mẫu kia",
    "bên này",
    "bên kia",
    "em này",
    "em nó",
    "em kia",
)

_CROSS_SKU_COMPARATIVE_PRONOUNS: Final[tuple[str, ...]] = (
    "loại kia",
    "loại khác",
    "chai kia",
    "hộp kia",
    "gói kia",
    "túi kia",
    "sản phẩm kia",
    "sản phẩm còn lại",
    "sp kia",
    "sp còn lại",
    "mẫu kia",
    "bên kia",
    "em kia",
    "cả hai loại",
    "cả hai sản phẩm",
)

# Danh mục loại sản phẩm cụ thể nhằm tránh gán nhầm sản phẩm ngoài danh mục về target SKU (`F-07`).
_FOREIGN_PRODUCT_CATEGORY_CUES: Final[tuple[str, ...]] = (
    "cà phê rang xay",
    "cà phê hòa tan",
    "cà phê",
    "trà sữa",
    "yến sào",
    "tinh bột nghệ",
    "cao hồng sâm",
    "nước mắm",
    "hạt điều",
    "hạt óc chó",
    "hạt hạnh nhân",
    "hạt chia",
    "bánh quy",
    "kẹo dẻo",
    "mỹ phẩm",
    "kem dưỡng",
    "son môi",
    "nước hoa",
)

_COMMA_CLAUSE_LOOKAHEAD_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<!\d),\s*(?=(?:còn|trong khi|riêng|tuy nhiên|nhưng|hôm nay|giảm còn|chỉ còn|"
    r"giá|khối lượng|trọng lượng|dung tích|quy cách|hạn sử dụng|hsd|combo|không dùng|"
    r"không phù hợp|người dị ứng|lưu ý|cảnh báo|trẻ|phụ nữ|bà bầu|gói hút ẩm|bảo quản|cách pha)\b)",
    re.IGNORECASE,
)

_SENTENCE_SPLIT_RE: Final[re.Pattern[str]] = re.compile(r"[!?\n;]+|(?<!\d)\.(?!\d)")
_CON_SPLIT_BLACKLIST_PREV: Final[tuple[str, ...]] = (
    "hôm nay",
    "ngày nay",
    "giảm giá",
    "giảm thêm",
    "giảm",
    "chỉ",
    "ưu đãi",
    "sale",
    "khuyến mãi",
    "sản phẩm",
    "để",
    "trên",
)

_UNIT_FOLLOW_BLOCK_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*(?:mg|g|gr|gram|gam|kg|kí|ký|ki\s*lô|lạng|ml|lít|lit|l|tháng|ngày|năm|tuần|tuổi|độ|m|cm|mm|%|giây|phút|giờ|lần|sao)\b",
    re.IGNORECASE,
)

_SINGLE_PRICE_ATOM_PATTERN: Final[str] = (
    r"(?:"
    r"\d{1,4}(?:[.,]\d{1,3})?\s*(?:triệu\s+đồng|triệu|củ|nghìn\s+đồng|ngàn\s+đồng|nghìn|ngàn|k)"
    r"(?:\s+rưỡi)?"
    r"|"
    r"(?:\d{1,3}(?:[.,]\d{3})+|\d{4,9})\s*(?:đồng|vnđ|vnd|đ)"
    r")"
)

_PRICE_RANGE_RE: Final[re.Pattern[str]] = re.compile(
    rf"(?<!\w)(?:(từ|khoảng)\s+)?({_SINGLE_PRICE_ATOM_PATTERN})\s*(?:đến|tới|-|–|—)\s*({_SINGLE_PRICE_ATOM_PATTERN})(?!\w)",
    re.IGNORECASE,
)

# Số tiền có phân cách hàng nghìn (vd: 159.000đ, 159,000 đồng) hoặc số liền + đ/vnđ/đồng.
_EXPLICIT_VND_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<!\w)(\d{1,3}(?:[.,]\d{3})+|\d{4,9})\s*(đồng|vnđ|vnd|đ)(?!\w)",
    re.IGNORECASE,
)
# Số tiền theo hệ số k/nghìn/ngàn/triệu/củ (hỗ trợ thập phân dấu chấm/phẩy và "rưỡi").
_SCALED_VND_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<!\w)(\d{1,4}(?:[.,]\d{1,3})?)\s*"
    r"(triệu\s+đồng|triệu|củ|nghìn\s+đồng|ngàn\s+đồng|nghìn|ngàn|k)(?:\s+(rưỡi))?(?!\w)",
    re.IGNORECASE,
)
# Giá định dạng 159.000 trong ngữ cảnh bắt buộc có chữ "giá" (không có đ/đồng đi kèm).
_CONTEXT_THOUSAND_PRICE_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<!\w)(?:giá(?:\s+(?:bán|niêm\s+yết|gốc|cũ|mới|ưu\s+đãi|khuyến\s+mãi|combo|chỉ\s+còn))?|còn)\s*"
    r"(\d{1,3}(?:[.,]\d{3})+)(?!\s*(?:đồng|vnđ|vnd|đ|k|nghìn|ngàn|triệu|mg|g|kg|ml|l|m|km|tuổi|tháng|ngày|năm))\b",
    re.IGNORECASE,
)

_SPOKEN_DIGITS: Final[dict[str, int]] = {
    "không": 0,
    "một": 1,
    "mốt": 1,
    "hai": 2,
    "ba": 3,
    "bốn": 4,
    "tư": 4,
    "năm": 5,
    "lăm": 5,
    "nhăm": 5,
    "sáu": 6,
    "bảy": 7,
    "bẩy": 7,
    "tám": 8,
    "chín": 9,
}

_SPOKEN_PRICE_SPAN_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<!\w)((?:(?:một|mốt|hai|ba|bốn|tư|năm|lăm|sáu|bảy|bẩy|tám|chín|mười|mươi|trăm|linh|lẻ|rưỡi)\s+){1,8})"
    r"(triệu\s+đồng|triệu|nghìn\s+đồng|ngàn\s+đồng|nghìn|ngàn)(?:\s+(rưỡi))?(?!\w)",
    re.IGNORECASE,
)

_AMBIGUOUS_PRICE_PHRASES_RE: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(
        r"(?<!\w)(?:tầm|khoảng|cỡ|chừng|loanh\s+quanh)\s+"
        r"(?:trăm\s+rưỡi|mấy\s+trăm|vài\s+trăm|"
        r"(?:\d{1,3}(?:[.,]\d{3})+|\d{1,4}(?:[.,]\d{1,3})?)\s*(?:triệu\s+đồng|triệu|củ|nghìn\s+đồng|ngàn\s+đồng|nghìn|ngàn|k|đồng|vnđ|vnd|đ)(?!\w)|"
        r"(?:một|hai|ba|bốn|năm|sáu|bảy|tám|chín|mười)\s*(?:trăm|nghìn|ngàn|triệu|k)(?!\w))"
        r"(?:\s+(?:hai\s+trăm|hay|hoặc)\s+\S+(?:\s+\S+)?)?",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?<!\w)(?:trăm\s+rưỡi\s+hai\s+trăm|vài\s+trăm\s+(?:nghìn|ngàn|k)|hơn\s+trăm\s+(?:nghìn|ngàn|k)|"
        r"trên\s+dưới\s+\d+(?:[.,]\d+)?\s*(?:k|nghìn|ngàn|triệu|đồng|vnđ|đ))(?!\w)",
        re.IGNORECASE,
    ),
)

_DISCOUNT_CONTEXT_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<!\w)(?:giảm\s+trực\s+tiếp|giảm\s+giá|giảm\s+thêm|tiết\s+kiệm|voucher|mã\s+giảm|hoàn\s+tiền|phí\s+ship|"
    r"phí\s+vận\s+chuyển|tiền\s+ship|freeship\s+(?:đơn|cho\s+đơn)|miễn\s+phí\s+ship\s+(?:từ|đơn))\s*"
    r"(?:từ|lên\s+đến|đến|tới|thêm)?\s*$",
    re.IGNORECASE,
)

_FLASH_WINDOW_RANGE_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<!\w)(?:khung\s+giờ|giờ\s+vàng|từ)?\s*(\d{1,2})h(\d{2})?\s*(?:-|–|—|đến|tới)\s*(\d{1,2})h(\d{2})?(?!\w)",
    re.IGNORECASE,
)

_PACK_MULT_MEASUREMENT_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<!\w)(\d+|một|hai|ba|bốn|năm|sáu|bảy|tám|chín|mười)\s*(gói|hộp|chai|túi|lon|hũ)\s*"
    r"(?:x\s*)?(\d+(?:[.,]\d+)?)\s*(mg|gr|gram|gam|g|kg|kí|ký|ki\s*lô|cân|lạng|ml|mililit|mili|lít|lit|l)(?!\w)",
    re.IGNORECASE,
)

_PACK_COUNT_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<!\w)(?:hộp|thùng|túi|set|lốc)\s+(\d+)\s*(gói|chai|hộp|túi|lon|viên)(?!\w)",
    re.IGNORECASE,
)

_MEASUREMENT_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<!\w)(\d+(?:[.,]\d+)?)\s*(mg|gr|gram|gam|g|kg|kí|ký|ki\s*lô|cân|lạng|ml|mililit|mili|lít|lit|l)(?!\w)",
    re.IGNORECASE,
)
_SPOKEN_HALF_MEASUREMENT_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<!\w)(?:(nửa)\s*(kg|kí|ký|cân|lít|lit)|(\d+)\s*(kg|kí|ký|cân|lít|lit)\s*(rưỡi))(?!\w)",
    re.IGNORECASE,
)
_SERVING_PREFIX_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:pha|tráng|cho\s+khoảng|cho|vào\s+ấm|mỗi\s+lần|mỗi\s+ngày|mỗi\s+sáng|"
    r"khẩu\s+phần|lần\s+uống|lượt\s+đầu|thìa|muỗng|tách)(?:\s+\w+){0,3}\s*$",
    re.IGNORECASE,
)
_SERVING_SUFFIX_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*(?:nước\s+ấm|nước\s+sôi|nước|trà\s+vào\s+ấm)\b",
    re.IGNORECASE,
)
_RETURN_POLICY_CONTEXT_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:đổi\s+mới|đổi\s+trả|bảo\s+hành|giao\s+hàng|vận\s+chuyển|nhận\s+hàng|hoàn\s+tiền|ship)\b",
    re.IGNORECASE,
)

_CONTAINER_PATTERNS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    ("chai_thuy_tinh", re.compile(r"\bchai\s+thủy\s+tinh\b", re.IGNORECASE)),
    ("chai_nhua", re.compile(r"\bchai\s+nhựa\b", re.IGNORECASE)),
    ("lo_thuy_tinh", re.compile(r"\blọ\s+thủy\s+tinh\b", re.IGNORECASE)),
    ("hop_thiec", re.compile(r"\bhộp\s+thiếc\b", re.IGNORECASE)),
    ("hop_nhua", re.compile(r"\bhộp\s+nhựa\b", re.IGNORECASE)),
    ("hop_carton", re.compile(r"\bhộp\s+(?:carton|các-tông|cát-tông)\b", re.IGNORECASE)),
    ("hop_giay", re.compile(r"\bhộp\s+giấy\b", re.IGNORECASE)),
    ("tui_hut_chan_khong", re.compile(r"\btúi\s+hút\s+chân\s+không\b", re.IGNORECASE)),
    ("tui_bac", re.compile(r"\btúi\s+bạc\b", re.IGNORECASE)),
    ("tui_zip", re.compile(r"\btúi\s+zip\b", re.IGNORECASE)),
    ("tui_giay", re.compile(r"\btúi\s+giấy\b", re.IGNORECASE)),
)

_EXPIRY_SPOKEN_WORD_NUM: Final[dict[str, Decimal]] = {
    "một": Decimal("1"),
    "hai": Decimal("2"),
    "ba": Decimal("3"),
    "bốn": Decimal("4"),
    "sáu": Decimal("6"),
    "bảy": Decimal("7"),
    "tám": Decimal("8"),
    "chín": Decimal("9"),
    "mười": Decimal("10"),
}

_EXPIRY_DURATION_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<!\w)(?:(\d+(?:[.,]\d+)?)\s*|(một|hai|ba|bốn|sáu|bảy|tám|chín|mười)\s+)(ngày|tuần|tháng|năm)(?:\s+(rưỡi))?(?!\w)",
    re.IGNORECASE,
)
_EXPIRY_HALF_YEAR_RE: Final[re.Pattern[str]] = re.compile(r"(?<!\w)nửa\s+năm(?!\w)", re.IGNORECASE)
_EXPIRY_ABS_DATE_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<!\w)(?:hạn\s+sử\s+dụng|hsd|hết\s+hạn|exp)[:\s]+(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})(?!\w)",
    re.IGNORECASE,
)
_EXPIRY_CUE_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:hạn\s+sử\s+dụng|hsd|hạn\s+dùng|hết\s+hạn|kể\s+từ\s+ngày\s+sản\s+xuất|từ\s+ngày\s+đóng\s+gói|"
    r"sau\s+khi\s+mở\s+nắp|sau\s+mở\s+nắp|kể\s+từ\s+khi\s+mở|bảo\s+quản\s+được|giữ\s+độ\s+giòn\s+trong)\b",
    re.IGNORECASE,
)
_BATCH_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<!\w)(?:lô\s+(?:sản\s+xuất\s+)?|mã\s+lô\s+|batch\s+)([a-z0-9_-]{2,20})(?!\w)",
    re.IGNORECASE,
)

_OCOP_MENTION_RE: Final[re.Pattern[str]] = re.compile(r"(?<!\w)ocop(?!\w)", re.IGNORECASE)
_OCOP_STAR_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<!\w)ocop(?:\s+đạt|\s+hạng|\s+chuẩn|\s+cấp\s+(?:tỉnh|huyện|xã|quốc\s+gia|trung\s+ương))?\s*"
    r"([1-5]|ba|bốn|tư|năm)\s+sao(?!\w)",
    re.IGNORECASE,
)
_OCOP_CODE_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<!\w)((?:SYNTH-)?OCOP-[A-Z0-9-]{3,32})(?!\w)",
    re.IGNORECASE,
)
_STAR_WORD_TO_INT: Final[dict[str, int]] = {"ba": 3, "bốn": 4, "tư": 4, "năm": 5}


# ---------------------------------------------------------------------------
# Public Normalization Helpers
# ---------------------------------------------------------------------------


def normalize_unicode_clean(text: str) -> str:
    """Chuẩn hóa NFC, loại bỏ ký tự ẩn và gom khoảng trắng thừa mà không làm mất số hay dấu câu."""
    cleaned = unicodedata.normalize("NFC", text).replace("\u200b", "").replace("\ufeff", "")
    return " ".join(cleaned.strip().split())


def strip_vietnamese_accents(text: str) -> str:
    """Bỏ dấu tiếng Việt có kiểm soát (`đ` -> `d`), chỉ dùng khi đã xác nhận không gây trùng lặp."""
    replaced = text.replace("đ", "d").replace("Đ", "D")
    decomposed = unicodedata.normalize("NFD", replaced)
    return "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")


def _contains_whole_phrase(haystack_lower: str, phrase_lower: str) -> bool:
    if not phrase_lower:
        return False
    pattern = re.compile(rf"(?<!\w){re.escape(phrase_lower)}(?!\w)")
    return pattern.search(haystack_lower) is not None


def _has_price_or_spec_signal(segment: str) -> bool:
    lower = segment.lower()
    return (
        _EXPLICIT_VND_RE.search(lower) is not None
        or _SCALED_VND_RE.search(lower) is not None
        or _MEASUREMENT_RE.search(lower) is not None
        or "ocop" in lower
        or "hsd" in lower
        or "hạn sử dụng" in lower
    )


def _should_split_at_con_keyword(text: str, start_idx: int) -> bool:
    prefix = text[max(0, start_idx - 25) : start_idx].lower().strip()
    suffix = text[start_idx : min(len(text), start_idx + 20)].lower().strip()
    if any(prefix.endswith(cue) for cue in _CON_SPLIT_BLACKLIST_PREV):
        return False
    if suffix.startswith("còn lại"):
        return False
    return True


def _split_sentences_preserve_lines(text: str) -> tuple[str, ...]:
    cleaned = unicodedata.normalize("NFC", text).replace("\u200b", "").replace("\ufeff", "")
    raw_sentences = [seg.strip() for seg in _SENTENCE_SPLIT_RE.split(cleaned) if seg.strip()]
    return tuple(" ".join(s.split()) for s in raw_sentences if " ".join(s.split()))


def _split_sentence_into_clauses(sentence: str) -> tuple[str, ...]:
    clauses: list[str] = []
    step1_parts = [p.strip(" ,") for p in _COMMA_CLAUSE_LOOKAHEAD_RE.split(sentence) if p.strip(" ,")]
    for part in step1_parts:
        sub_parts = [part]
        comma_matches = [m.start() for m in re.finditer(r"(?<!\d),(?!\d)", part)]
        if comma_matches:
            built: list[str] = []
            last = 0
            for c_idx in comma_matches:
                left_probe = part[last:c_idx].strip()
                right_probe = part[c_idx + 1 :].strip()
                if _has_price_or_spec_signal(left_probe) and _has_price_or_spec_signal(right_probe):
                    if left_probe:
                        built.append(left_probe)
                    last = c_idx + 1
            tail = part[last:].strip(" ,")
            if tail:
                built.append(tail)
            if built:
                sub_parts = built

        for sub in sub_parts:
            cut_points: list[int] = []
            for m in re.finditer(r"(?<!\w)(?:trong khi|riêng)(?!\w)", sub, re.IGNORECASE):
                if m.start() > 0:
                    cut_points.append(m.start())
            for m in re.finditer(r"(?<!\w)còn(?!\w)", sub, re.IGNORECASE):
                if m.start() > 0 and _should_split_at_con_keyword(sub, m.start()):
                    cut_points.append(m.start())

            if not cut_points:
                if sub:
                    clauses.append(sub)
                continue

            cut_points = sorted(set(cut_points))
            prev = 0
            for idx in cut_points:
                chunk = sub[prev:idx].strip(" ,")
                if chunk:
                    clauses.append(chunk)
                prev = idx
            rem = sub[prev:].strip(" ,")
            if rem:
                clauses.append(rem)

    return tuple(clauses)


def split_clauses_numeric_safe(text: str) -> tuple[str, ...]:
    """Tách văn bản thành mệnh đề theo câu và vế so sánh, tuyệt đối không làm gãy số thập phân/tiền tệ (`FIX-A05`)."""
    sentences = _split_sentences_preserve_lines(text)
    if not sentences:
        return ()
    clauses: list[str] = []
    for sentence in sentences:
        clauses.extend(_split_sentence_into_clauses(sentence))
    return tuple(clauses)


# ---------------------------------------------------------------------------
# Entity Lexicon & Multi-SKU Attribution (FIX-A03, FIX-A05)
# ---------------------------------------------------------------------------


def _candidate_sku_phrases(entity: CatalogEntityMetadata) -> set[str]:
    """Sinh tập biểu thức ứng viên từ tên SKU & approved aliases (chưa lọc trùng)."""
    phrases: set[str] = set()
    phrases.add(entity.sku_id.lower())
    name_norm = normalize_unicode_clean(entity.sku_name).lower()
    if name_norm:
        phrases.add(name_norm)
        stripped_spec = re.sub(
            r"\s+(?:hộp\s+thiếc|hộp|chai|túi|gói)?\s*\d+(?:[.,]\d+)?\s*(?:ml|l|g|kg)\b.*$",
            "",
            name_norm,
        ).strip()
        if stripped_spec and stripped_spec not in _GENERIC_ALIAS_STOPWORDS:
            phrases.add(stripped_spec)

        tokens = [t for t in re.split(r"\s+", stripped_spec or name_norm) if t]
        for size in (2, 3, 4, 5):
            if len(tokens) >= size:
                prefix_phrase = " ".join(tokens[:size])
                if strip_vietnamese_accents(prefix_phrase) not in _GENERIC_ALIAS_STOPWORDS and len(prefix_phrase) >= 5:
                    phrases.add(prefix_phrase)

    for alias in entity.approved_aliases:
        alias_norm = normalize_unicode_clean(alias).lower()
        if alias_norm and strip_vietnamese_accents(alias_norm) not in _GENERIC_ALIAS_STOPWORDS:
            phrases.add(alias_norm)
    return {p for p in phrases if len(p) >= 3}


def build_entity_matchers(
    *,
    tenant_id: str,
    target_sku_id: str,
    target_sku_name: str,
    catalog_entities: tuple[CatalogEntityMetadata, ...] = (),
) -> tuple[EntityMatcher, ...]:
    """Xây dựng bộ nhận diện thực thể duy nhất từng SKU trong cùng tenant (`FIX-A03`, `FIX-A05`)."""
    merged_by_sku: dict[str, CatalogEntityMetadata] = {}
    for entity in catalog_entities:
        if entity.tenant_id != tenant_id:
            continue
        if entity.sku_id in merged_by_sku:
            raise ValueError(f"Danh mục chứa sku_id trùng lặp '{entity.sku_id}' trong cùng tenant.")
        merged_by_sku[entity.sku_id] = entity

    if target_sku_id not in merged_by_sku:
        merged_by_sku[target_sku_id] = CatalogEntityMetadata(
            tenant_id=tenant_id,
            sku_id=target_sku_id,
            sku_name=target_sku_name,
        )

    raw_accented: dict[str, set[str]] = {}
    accented_owners: dict[str, set[str]] = {}
    unaccented_owners: dict[str, set[str]] = {}

    for sku_id, entity in merged_by_sku.items():
        phrases = _candidate_sku_phrases(entity)
        raw_accented[sku_id] = phrases
        for phrase in phrases:
            accented_owners.setdefault(phrase, set()).add(sku_id)
            unaccented = strip_vietnamese_accents(phrase)
            unaccented_owners.setdefault(unaccented, set()).add(sku_id)

    matchers: list[EntityMatcher] = []
    for sku_id in sorted(merged_by_sku):
        entity = merged_by_sku[sku_id]
        unique_accented = tuple(
            sorted(
                (p for p in raw_accented[sku_id] if len(accented_owners.get(p, ())) == 1),
                key=lambda item: (-len(item), item),
            )
        )
        # Chỉ giữ unaccented alias khi bỏ dấu KHÔNG gây đụng độ giữa 2 SKU (`FIX-A05`).
        unique_unaccented = tuple(
            sorted(
                (
                    strip_vietnamese_accents(p)
                    for p in raw_accented[sku_id]
                    if (
                        len(unaccented_owners.get(strip_vietnamese_accents(p), ())) == 1
                        and (len(strip_vietnamese_accents(p).split()) >= 2 or p == sku_id.lower())
                        and len(strip_vietnamese_accents(p)) >= 5
                    )
                ),
                key=lambda item: (-len(item), item),
            )
        )
        matchers.append(
            EntityMatcher(
                sku_id=sku_id,
                sku_name=entity.sku_name,
                accented_patterns=unique_accented,
                unaccented_patterns=unique_unaccented,
                variant_labels=entity.variant_labels,
            )
        )
    return tuple(matchers)


def _match_skus_in_text(text: str, matchers: tuple[EntityMatcher, ...]) -> tuple[str, ...]:
    lower = normalize_unicode_clean(text).lower()
    unaccented = strip_vietnamese_accents(lower)
    matched: list[str] = []
    for matcher in matchers:
        found = any(_contains_whole_phrase(lower, pat) for pat in matcher.accented_patterns)
        if not found:
            found = any(_contains_whole_phrase(unaccented, pat) for pat in matcher.unaccented_patterns)
        if found:
            matched.append(matcher.sku_id)
    return tuple(matched)


def _has_ambiguous_pronoun(clause_lower: str) -> bool:
    return any(_contains_whole_phrase(clause_lower, cue) for cue in _AMBIGUOUS_PRONOUN_CUES)


def _has_cross_sku_comparative_pronoun(clause_lower: str) -> bool:
    return any(_contains_whole_phrase(clause_lower, cue) for cue in _CROSS_SKU_COMPARATIVE_PRONOUNS)


def _looks_like_out_of_catalog_product(clause_lower: str, target_matcher: Optional[EntityMatcher]) -> bool:
    target_text = (target_matcher.sku_name.lower() if target_matcher else "") + " " + (
        " ".join(p for p in target_matcher.accented_patterns) if target_matcher else ""
    )
    for cue in _FOREIGN_PRODUCT_CATEGORY_CUES:
        if _contains_whole_phrase(clause_lower, cue) and not _contains_whole_phrase(target_text, cue):
            return True
    return False


# ---------------------------------------------------------------------------
# Price Extraction & Classification (D3 + Comparators + Ranges + Ambiguity)
# ---------------------------------------------------------------------------


def _parse_number_token(raw: str) -> Optional[float]:
    cleaned = raw.strip()
    if not cleaned:
        return None
    if "," in cleaned and "." in cleaned:
        last_comma = cleaned.rfind(",")
        last_dot = cleaned.rfind(".")
        dec_idx = max(last_comma, last_dot)
        frac = cleaned[dec_idx + 1 :]
        if len(frac) in (1, 2):
            int_part = cleaned[:dec_idx].replace(".", "").replace(",", "")
            try:
                return float(f"{int_part}.{frac}")
            except ValueError:
                return None
        try:
            return float(cleaned.replace(".", "").replace(",", ""))
        except ValueError:
            return None

    sep = "," if "," in cleaned else ("." if "." in cleaned else "")
    if not sep:
        try:
            return float(cleaned)
        except ValueError:
            return None

    parts = cleaned.split(sep)
    if len(parts) == 2 and len(parts[1]) == 3 and len(parts[0]) <= 3 and parts[0] != "0":
        try:
            return float(parts[0] + parts[1])
        except ValueError:
            return None
    if len(parts) > 2 and all(len(p) == 3 for p in parts[1:]):
        try:
            return float("".join(parts))
        except ValueError:
            return None
    if len(parts) == 2:
        try:
            return float(f"{parts[0]}.{parts[1]}")
        except ValueError:
            return None
    return None


def _parse_single_price_atom_vnd(atom_text: str) -> Optional[int]:
    lower = atom_text.strip().lower()
    m_scaled = _SCALED_VND_RE.fullmatch(lower)
    if m_scaled is not None:
        num = _parse_number_token(m_scaled.group(1))
        if num is None or not math.isfinite(num) or num <= 0:
            return None
        unit_tok = m_scaled.group(2).lower()
        multiplier = 1_000_000 if ("triệu" in unit_tok or "củ" in unit_tok) else 1_000
        amount = int(round(num * multiplier))
        if m_scaled.group(3) is not None:
            amount += multiplier // 2
        return amount if amount > 0 else None

    m_exp = _EXPLICIT_VND_RE.fullmatch(lower)
    if m_exp is not None:
        num = _parse_number_token(m_exp.group(1))
        if num is None or not math.isfinite(num) or num <= 0:
            return None
        amount = int(round(num))
        return amount if amount > 0 else None
    return None


def _parse_vietnamese_under_1000(tokens: list[str]) -> Optional[int]:
    """Chuyển cụm số tiếng Việt < 1000 thành số nguyên dương xác định."""
    if not tokens:
        return None

    idx = 0
    total = 0

    if "trăm" in tokens:
        tram_pos = tokens.index("trăm")
        if tram_pos == 0:
            hundreds = 1
        elif tram_pos == 1 and tokens[0] in _SPOKEN_DIGITS:
            hundreds = _SPOKEN_DIGITS[tokens[0]]
        else:
            return None
        total += hundreds * 100
        idx = tram_pos + 1
        if idx < len(tokens) and tokens[idx] == "rưỡi":
            total += 50
            idx += 1
            return total if idx == len(tokens) else None

    if idx >= len(tokens):
        return total if total > 0 else None

    rem = tokens[idx:]
    if len(rem) == 1:
        tok = rem[0]
        if tok == "mười":
            return total + 10
        if tok in _SPOKEN_DIGITS:
            return total + _SPOKEN_DIGITS[tok]
        return None

    if len(rem) == 2:
        first, second = rem
        if first in ("linh", "lẻ") and second in _SPOKEN_DIGITS:
            return total + _SPOKEN_DIGITS[second]
        if first == "mười" and second in _SPOKEN_DIGITS:
            return total + 10 + _SPOKEN_DIGITS[second]
        if first in _SPOKEN_DIGITS and second == "mươi":
            return total + _SPOKEN_DIGITS[first] * 10
        if first in _SPOKEN_DIGITS and second in _SPOKEN_DIGITS and _SPOKEN_DIGITS[first] >= 2:
            return total + _SPOKEN_DIGITS[first] * 10 + _SPOKEN_DIGITS[second]
        return None

    if len(rem) == 3 and rem[0] in _SPOKEN_DIGITS and rem[1] == "mươi" and rem[2] in _SPOKEN_DIGITS:
        return total + _SPOKEN_DIGITS[rem[0]] * 10 + _SPOKEN_DIGITS[rem[2]]

    return None


def _detect_price_comparator(clause_lower: str, span_start: int, prev_end: int) -> tuple[ComparisonOp, int]:
    """Nhận diện toán tử so sánh ngay trước con số giá và trả vị trí đầu cụm (F-04)."""
    local_prefix = clause_lower[max(prev_end, span_start - 22) : span_start]
    patterns: tuple[tuple[ComparisonOp, re.Pattern[str]], ...] = (
        (ComparisonOp.LE, re.compile(r"(?<!\w)(?:không\s+quá|tối\s+đa)\s*$", re.IGNORECASE)),
        (ComparisonOp.LT, re.compile(r"(?<!\w)(?:dưới|nhỏ\s+hơn|thấp\s+hơn)\s*$", re.IGNORECASE)),
        (ComparisonOp.GE, re.compile(r"(?<!\w)(?:tối\s+thiểu|ít\s+nhất)\s*$", re.IGNORECASE)),
        (ComparisonOp.GT, re.compile(r"(?<!\w)(?:trên|cao\s+hơn|lớn\s+hơn)\s*$", re.IGNORECASE)),
    )
    for op, pat in patterns:
        m = pat.search(local_prefix)
        if m is not None:
            return op, max(prev_end, span_start - 22) + m.start()
    return ComparisonOp.EQ, span_start


def _classify_price_kind(
    clause_lower: str,
    span_start: int,
    span_end: int,
    prev_end: int,
) -> tuple[PriceKind, Optional[int], Optional[str]]:
    """Phân loại ngữ nghĩa giá và điều kiện áp dụng từ cửa sổ cục bộ quanh con số (`F-05`)."""
    local_start = max(prev_end, span_start - 48)
    local_before = clause_lower[local_start:span_start]
    local_window = clause_lower[local_start : min(len(clause_lower), span_end + 30)]

    # Bỏ qua combo wrapper nếu cụm cục bộ rõ là đơn giá từng đơn vị ("mỗi chai 150k").
    if not re.search(r"\b(?:mỗi\s+chai|mỗi\s+hộp|mỗi\s+gói|một\s+chai|đơn\s+giá|từng\s+(?:chai|hộp))\b", local_before):
        combo_match = re.search(
            r"\b(?:combo|set|bộ)\s*(\d+)?\s*(?:chai|hộp|gói|túi|lon|hũ)?\b|\bmua\s+(\d+)\s*(?:chai|hộp|gói|túi)\b",
            local_before,
        )
        if combo_match is not None:
            raw_qty = combo_match.group(1) or combo_match.group(2)
            pack_qty = int(raw_qty) if raw_qty and int(raw_qty) > 0 else None
            return PriceKind.COMBO_PRICE, pack_qty, "COMBO"

    if re.search(r"\b(?:giá\s+sỉ|mua\s+sỉ|mua\s+buôn|từ\s+\d+\s+(?:hộp|chai|gói)\s+trở\s+lên)\b", local_window):
        return PriceKind.WHOLESALE_PRICE, None, "WHOLESALE"

    if re.search(r"\b(?:giá\s+gốc|giá\s+cũ|giá\s+trước\s+giảm|chưa\s+giảm)\b", local_before):
        return PriceKind.REGULAR_PRICE, None, "REGULAR_BASE"

    # Phân biệt cụ thể các điều kiện khuyến mãi (`F-05` & `C-REV-04` #7-#10).
    cond_scope: Optional[str] = None
    flash_m = _FLASH_WINDOW_RANGE_RE.search(clause_lower)
    if flash_m is not None:
        h1, m1 = int(flash_m.group(1)), int(flash_m.group(2) or 0)
        h2, m2 = int(flash_m.group(3)), int(flash_m.group(4) or 0)
        if 0 <= h1 <= 24 and 0 <= h2 <= 24 and 0 <= m1 < 60 and 0 <= m2 < 60:
            cond_scope = f"FLASH_WINDOW:{h1:02d}:{m1:02d}-{h2:02d}:{m2:02d}"
    if cond_scope is None:
        voucher_m = re.search(
            r"\b(?:áp\s+voucher|nhập\s+mã|khi\s+áp\s+mã|kèm\s+voucher)(?:\s+([a-z0-9_-]{3,20}))?\b",
            clause_lower,
        )
        if voucher_m is not None:
            code = voucher_m.group(1).upper() if voucher_m.group(1) else "GENERIC"
            cond_scope = f"CONDITIONAL:VOUCHER:{code}"
    if cond_scope is None and re.search(
        r"\b(?:thành\s+viên|hội\s+viên|khách\s+vip|khách\s+quen)\b", clause_lower
    ):
        cond_scope = "CONDITIONAL:MEMBER_TIER"
    if cond_scope is None:
        min_ord_m = re.search(r"\b(?:mua\s+kèm|đơn\s+từ|khi\s+mua\s+từ)\s*(\d+[k\d.]*)\b", clause_lower)
        if min_ord_m is not None:
            cond_scope = f"CONDITIONAL:MIN_ORDER:{min_ord_m.group(1).lower()}"
        elif re.search(r"\b(?:mua\s+kèm|đơn\s+từ|khi\s+mua\s+từ)\b", clause_lower):
            cond_scope = "CONDITIONAL:BUNDLE_OR_MIN_ORDER"
    if cond_scope is None:
        if re.search(r"\b(?:khung\s+giờ\s+vàng|giờ\s+vàng)\b", clause_lower):
            cond_scope = "CONDITIONAL:POTENTIAL_OVERLAP:GOLDEN_HOUR"
        elif re.search(r"\bcuối\s+tuần\b", clause_lower):
            cond_scope = "CONDITIONAL:POTENTIAL_OVERLAP:WEEKEND"
        elif re.search(r"\b(?:chỉ\s+áp\s+dụng|đủ\s+điều\s+kiện)\b", clause_lower):
            cond_scope = "CONDITIONAL:POTENTIAL_OVERLAP"

    if re.search(
        r"\b(?:khuyến\s+mãi|ưu\s+đãi|flash\s+sale|giá\s+sale|hôm\s+nay\s+còn|giảm\s+còn|giảm\s+giá\s+còn|chỉ\s+còn|giá\s+sau\s+giảm)\b",
        local_before,
    ) or cond_scope is not None:
        return PriceKind.PROMO_PRICE, None, cond_scope

    return PriceKind.CURRENT_SELLING_PRICE, None, cond_scope


def _normalize_variant_token(raw_variant: str) -> str:
    """Chuẩn hóa nhãn biến thể nhưng vẫn bảo toàn bối cảnh đóng gói/đơn vị (FINAL-02)."""
    return normalize_unicode_clean(raw_variant).lower()


def _extract_variant_label(clause_lower: str, matcher: Optional[EntityMatcher]) -> Optional[str]:
    if matcher is not None:
        for label in sorted(matcher.variant_labels, key=len, reverse=True):
            norm_label = _normalize_variant_token(label)
            if _contains_whole_phrase(clause_lower, norm_label):
                return norm_label
    explicit_var = re.search(
        r"\b(?:phiên\s+bản|bản|loại|size|cỡ)\s+(nhỏ|lớn|mini|đại|vip|\d+(?:[.,]\d+)?\s*(?:mg|g|kg|ml|lít|lit|l))\b",
        clause_lower,
    )
    if explicit_var is not None:
        return _normalize_variant_token(explicit_var.group(1))
    return None


def _is_non_selling_monetary_context(clause_lower: str, match_start: int, prev_end: int) -> bool:
    before = clause_lower[max(prev_end, match_start - 40) : match_start]
    if _DISCOUNT_CONTEXT_RE.search(before):
        if "giảm còn" not in before and "giảm giá còn" not in before and "sau giảm" not in before:
            return True
    return False


def _extract_price_assertions(
    clause: str,
    *,
    entity_id: Optional[str],
    binding_status: EntityBindingStatus,
    matcher: Optional[EntityMatcher],
) -> tuple[list[ExtractedAssertion], list[tuple[int, int]]]:
    assertions: list[ExtractedAssertion] = []
    consumed_spans: list[tuple[int, int]] = []
    lower = clause.lower()

    def _overlaps(start: int, end: int) -> bool:
        return any(not (end <= cs or start >= ce) for cs, ce in consumed_spans)

    raw_items: list[tuple[int, int, int, Optional[int], ComparisonOp]] = []

    # 1. Khoảng giá tường minh trước ("150k–170k", "khoảng 150k–170k", "từ 150.000đ đến 170.000đ").
    for rm in _PRICE_RANGE_RE.finditer(lower):
        v1 = _parse_single_price_atom_vnd(rm.group(2))
        v2 = _parse_single_price_atom_vnd(rm.group(3))
        if v1 is None or v2 is None or v1 <= 0 or v2 <= 0:
            continue
        low, high = min(v1, v2), max(v1, v2)
        consumed_spans.append((rm.start(), rm.end()))
        raw_items.append((rm.start(), rm.end(), low, high, ComparisonOp.RANGE))

    # 2. Giá nói ước lượng mơ hồ ("khoảng 160.000đ", "tầm trăm rưỡi hai trăm", "vài trăm nghìn").
    for amb_re in _AMBIGUOUS_PRICE_PHRASES_RE:
        for amb_m in amb_re.finditer(lower):
            if _overlaps(amb_m.start(), amb_m.end()):
                continue
            span_text = amb_m.group(0)
            after_text = lower[amb_m.end() :]
            if _UNIT_FOLLOW_BLOCK_RE.match(after_text):
                continue
            if not re.search(
                r"(?:k|nghìn|ngàn|triệu|đồng|vnđ|vnd|đ|củ|trăm\s+rưỡi)",
                span_text,
                re.IGNORECASE,
            ):
                continue
            consumed_spans.append((amb_m.start(), amb_m.end()))
            payload = AmbiguousPayload(
                ambiguity_code="AMBIGUOUS_SPOKEN_PRICE",
                trigger_phrase=normalize_unicode_clean(clause[amb_m.start() : amb_m.end()]),
            )
            assertions.append(
                ExtractedAssertion(
                    group=EvidenceConflictGroup.PRICE,
                    attribute_key="price.ambiguous_spoken",
                    entity_id=entity_id,
                    entity_binding_status=binding_status,
                    source_span=payload.trigger_phrase,
                    normalized_value=f"AMBIGUOUS_PRICE:{payload.trigger_phrase}",
                    payload=payload,
                )
            )

    # 3. Các con số đơn lẻ: hệ số k/nghìn/triệu, VNĐ tường minh, đọc chữ, ngữ cảnh "giá ...".
    for m in _SCALED_VND_RE.finditer(lower):
        if _overlaps(m.start(), m.end()):
            continue
        num = _parse_number_token(m.group(1))
        if num is None or not math.isfinite(num) or num <= 0:
            continue
        unit_tok = m.group(2).lower()
        multiplier = 1_000_000 if ("triệu" in unit_tok or "củ" in unit_tok) else 1_000
        amount = int(round(num * multiplier))
        if m.group(3) is not None:
            amount += multiplier // 2
        if amount > 0:
            consumed_spans.append((m.start(), m.end()))
            raw_items.append((m.start(), m.end(), amount, None, ComparisonOp.EQ))

    for m in _EXPLICIT_VND_RE.finditer(lower):
        if _overlaps(m.start(), m.end()):
            continue
        num = _parse_number_token(m.group(1))
        if num is None or not math.isfinite(num) or num <= 0:
            continue
        amount = int(round(num))
        if amount > 0:
            consumed_spans.append((m.start(), m.end()))
            raw_items.append((m.start(), m.end(), amount, None, ComparisonOp.EQ))

    for m in _SPOKEN_PRICE_SPAN_RE.finditer(lower):
        if _overlaps(m.start(), m.end()):
            continue
        tokens = [t for t in m.group(1).strip().split() if t]
        base_num = _parse_vietnamese_under_1000(tokens)
        if base_num is None or base_num <= 0:
            continue
        unit_tok = m.group(2).lower()
        multiplier = 1_000_000 if "triệu" in unit_tok else 1_000
        amount = base_num * multiplier
        if m.group(3) is not None:
            amount += multiplier // 2
        if amount > 0:
            consumed_spans.append((m.start(), m.end()))
            raw_items.append((m.start(), m.end(), amount, None, ComparisonOp.EQ))

    for m in _CONTEXT_THOUSAND_PRICE_RE.finditer(lower):
        if _overlaps(m.start(1), m.end(1)):
            continue
        num = _parse_number_token(m.group(1))
        if num is None or not math.isfinite(num) or num <= 0:
            continue
        amount = int(round(num))
        if amount > 0:
            consumed_spans.append((m.start(1), m.end(1)))
            raw_items.append((m.start(1), m.end(1), amount, None, ComparisonOp.EQ))

    raw_items.sort(key=lambda item: item[0])
    prev_end = 0
    for start, end, amount_vnd, amount_max_vnd, raw_comp in raw_items:
        if _is_non_selling_monetary_context(lower, start, prev_end):
            prev_end = end
            continue

        comp = raw_comp
        eff_start = start
        if comp == ComparisonOp.EQ:
            comp, eff_start = _detect_price_comparator(lower, start, prev_end)

        price_kind, pack_qty, cond_scope = _classify_price_kind(lower, eff_start, end, prev_end)
        variant_label = _extract_variant_label(lower, matcher)
        prev_end = end

        payload = PricePayload(
            amount_vnd=amount_vnd,
            amount_max_vnd=amount_max_vnd,
            comparator=comp,
            price_kind=price_kind,
            pack_quantity=pack_qty,
            condition_scope=cond_scope,
            variant_label=variant_label,
        )
        attr_suffix = f":{price_kind.value.lower()}:{comp.value.lower()}"
        if cond_scope:
            attr_suffix += f":{cond_scope.lower()}"
        if variant_label:
            attr_suffix += f":var={variant_label.lower()}"
        if pack_qty is not None:
            attr_suffix += f":qty={pack_qty}"

        if comp == ComparisonOp.RANGE and amount_max_vnd is not None:
            val_str = f"{amount_vnd}-{amount_max_vnd} VND [RANGE]"
        elif comp != ComparisonOp.EQ:
            val_str = f"{comp.value} {amount_vnd} VND"
        else:
            val_str = f"{amount_vnd} VND"
        norm_val = f"{val_str} [{price_kind.value}]"
        if pack_qty is not None:
            norm_val += f" (pack={pack_qty})"
        if cond_scope:
            norm_val += f" [{cond_scope}]"
        if variant_label:
            norm_val += f" [variant={variant_label}]"

        assertions.append(
            ExtractedAssertion(
                group=EvidenceConflictGroup.PRICE,
                attribute_key=f"price{attr_suffix}",
                entity_id=entity_id,
                entity_binding_status=binding_status,
                source_span=normalize_unicode_clean(clause[eff_start:end]),
                normalized_value=norm_val,
                payload=payload,
            )
        )

    return assertions, consumed_spans


# ---------------------------------------------------------------------------
# Weight / Volume / Pack Spec Extraction (F-06, F-16)
# ---------------------------------------------------------------------------


def _extract_container_type(clause_lower: str) -> Optional[str]:
    for c_name, c_re in _CONTAINER_PATTERNS:
        if c_re.search(clause_lower):
            return c_name
    return None


def _convert_unit_to_canonical(raw_num: float, unit: str) -> Optional[tuple[MeasurementDimension, int, str]]:
    if unit == "mg":
        val = int(round(raw_num))
        return (MeasurementDimension.MASS_MG, val, "mg") if val > 0 else None
    if unit in ("g", "gr", "gram", "gam"):
        val = int(round(raw_num * 1_000))
        return (MeasurementDimension.MASS_MG, val, "mg") if val > 0 else None
    if unit in ("kg", "kí", "ký", "kilô", "cân"):
        val = int(round(raw_num * 1_000_000))
        return (MeasurementDimension.MASS_MG, val, "mg") if val > 0 else None
    if unit == "lạng":
        val = int(round(raw_num * 100_000))
        return (MeasurementDimension.MASS_MG, val, "mg") if val > 0 else None
    if unit in ("ml", "mililit", "mili"):
        val = int(round(raw_num))
        return (MeasurementDimension.VOLUME_ML, val, "ml") if val > 0 else None
    if unit in ("l", "lit", "lít"):
        val = int(round(raw_num * 1_000))
        return (MeasurementDimension.VOLUME_ML, val, "ml") if val > 0 else None
    return None


def _extract_measurement_assertions(
    clause: str,
    *,
    entity_id: Optional[str],
    binding_status: EntityBindingStatus,
    matcher: Optional[EntityMatcher],
    consumed_price_spans: list[tuple[int, int]],
) -> list[ExtractedAssertion]:
    assertions: list[ExtractedAssertion] = []
    lower = clause.lower()
    variant_label = _extract_variant_label(lower, matcher)
    container_type = _extract_container_type(lower)

    def _in_consumed(start: int, end: int) -> bool:
        return any(not (end <= cs or start >= ce) for cs, ce in consumed_price_spans)

    def _role_for_span(start: int, end: int) -> MeasurementRole:
        prefix = lower[max(0, start - 26) : start]
        suffix = lower[end : min(len(lower), end + 18)]
        if _SERVING_PREFIX_RE.search(prefix) or _SERVING_SUFFIX_RE.search(suffix):
            return MeasurementRole.SERVING_PORTION
        return MeasurementRole.NET_PRODUCT_SPEC

    seen_spans: list[tuple[int, int]] = []
    spoken_word_qty = {"một": 1, "hai": 2, "ba": 3, "bốn": 4, "năm": 5, "sáu": 6, "bảy": 7, "tám": 8, "chín": 9, "mười": 10}

    # 1. Quy cách đa gói: "2 gói 250g", "1 hộp 500g", "2 chai 500ml" (`F-06`).
    for m in _PACK_MULT_MEASUREMENT_RE.finditer(lower):
        if _in_consumed(m.start(), m.end()):
            continue
        raw_qty = m.group(1).lower()
        pack_qty = spoken_word_qty.get(raw_qty) or (int(raw_qty) if raw_qty.isdigit() else 0)
        unit_num = _parse_number_token(m.group(3))
        if pack_qty <= 0 or unit_num is None or not math.isfinite(unit_num) or unit_num <= 0:
            continue
        unit_tok = re.sub(r"\s+", "", m.group(4).lower())
        converted = _convert_unit_to_canonical(unit_num, unit_tok)
        if converted is None:
            continue
        dim, unit_val, unit_label = converted
        total_val = pack_qty * unit_val
        if total_val <= 0:
            continue
        seen_spans.append((m.start(), m.end()))
        role = _role_for_span(m.start(), m.end())
        eff_container = container_type or m.group(2).lower()
        norm = f"{total_val} {unit_label} [{role.value}] ({pack_qty}x{unit_val})"
        if eff_container:
            norm += f" [{eff_container}]"
        if variant_label:
            norm += f" [variant={variant_label}]"
        payload = MeasurementPayload(
            value=total_val,
            dimension=dim,
            role=role,
            pack_count=pack_qty,
            unit_value=unit_val,
            container_type=eff_container,
            variant_label=variant_label,
        )
        attr_key = f"measurement.{dim.value.lower()}.{role.value.lower()}"
        if variant_label:
            attr_key += f":var={variant_label.lower()}"
        assertions.append(
            ExtractedAssertion(
                group=EvidenceConflictGroup.WEIGHT_SPEC,
                attribute_key=attr_key,
                entity_id=entity_id,
                entity_binding_status=binding_status,
                source_span=normalize_unicode_clean(clause[m.start() : m.end()]),
                normalized_value=norm,
                payload=payload,
            )
        )

    # 2. Số lượng đóng gói ("Hộp 10 gói trà").
    for m in _PACK_COUNT_RE.finditer(lower):
        if _in_consumed(m.start(), m.end()) or any(not (m.end() <= ss or m.start() >= se) for ss, se in seen_spans):
            continue
        qty = int(m.group(1))
        if qty <= 0:
            continue
        seen_spans.append((m.start(), m.end()))
        unit_item = m.group(2).lower()
        payload = MeasurementPayload(
            value=qty,
            dimension=MeasurementDimension.PACK_COUNT,
            role=MeasurementRole.PACK_QUANTITY,
            pack_count=qty,
            container_type=container_type or unit_item,
            variant_label=variant_label,
        )
        assertions.append(
            ExtractedAssertion(
                group=EvidenceConflictGroup.WEIGHT_SPEC,
                attribute_key=f"measurement.pack_count.{unit_item}",
                entity_id=entity_id,
                entity_binding_status=binding_status,
                source_span=normalize_unicode_clean(clause[m.start() : m.end()]),
                normalized_value=f"{qty} {unit_item} [PACK_QUANTITY]",
                payload=payload,
            )
        )

    # 3. "nửa kg", "1 kg rưỡi", "nửa lít".
    for m in _SPOKEN_HALF_MEASUREMENT_RE.finditer(lower):
        if _in_consumed(m.start(), m.end()) or any(not (m.end() <= ss or m.start() >= se) for ss, se in seen_spans):
            continue
        seen_spans.append((m.start(), m.end()))
        if m.group(1) is not None:
            qty = 0.5
            unit = m.group(2).lower()
        else:
            qty = float(int(m.group(3))) + 0.5
            unit = m.group(4).lower()
        role = _role_for_span(m.start(), m.end())
        if unit in ("kg", "kí", "ký", "cân"):
            dim = MeasurementDimension.MASS_MG
            val = int(round(qty * 1_000_000))
            norm = f"{val} mg [{role.value}]"
        else:
            dim = MeasurementDimension.VOLUME_ML
            val = int(round(qty * 1_000))
            norm = f"{val} ml [{role.value}]"
        if container_type:
            norm += f" [{container_type}]"
        payload = MeasurementPayload(
            value=val,
            dimension=dim,
            role=role,
            container_type=container_type,
            variant_label=variant_label,
        )
        assertions.append(
            ExtractedAssertion(
                group=EvidenceConflictGroup.WEIGHT_SPEC,
                attribute_key=f"measurement.{dim.value.lower()}.{role.value.lower()}",
                entity_id=entity_id,
                entity_binding_status=binding_status,
                source_span=normalize_unicode_clean(clause[m.start() : m.end()]),
                normalized_value=norm,
                payload=payload,
            )
        )

    # 4. Định lượng chuẩn: mg/g/kg/lạng/ml/lít.
    for m in _MEASUREMENT_RE.finditer(lower):
        if _in_consumed(m.start(), m.end()):
            continue
        if any(not (m.end() <= ss or m.start() >= se) for ss, se in seen_spans):
            continue
        raw_num = _parse_number_token(m.group(1))
        if raw_num is None or not math.isfinite(raw_num) or raw_num <= 0:
            continue
        unit = re.sub(r"\s+", "", m.group(2).lower())
        converted = _convert_unit_to_canonical(raw_num, unit)
        if converted is None:
            continue
        dim, val, unit_label = converted
        role = _role_for_span(m.start(), m.end())

        norm = f"{val} {unit_label} [{role.value}]"
        if container_type and role == MeasurementRole.NET_PRODUCT_SPEC:
            norm += f" [{container_type}]"
        if variant_label:
            norm += f" [variant={variant_label}]"
        payload = MeasurementPayload(
            value=val,
            dimension=dim,
            role=role,
            container_type=container_type if role == MeasurementRole.NET_PRODUCT_SPEC else None,
            variant_label=variant_label,
        )
        attr_key = f"measurement.{dim.value.lower()}.{role.value.lower()}"
        if variant_label:
            attr_key += f":var={variant_label.lower()}"
        assertions.append(
            ExtractedAssertion(
                group=EvidenceConflictGroup.WEIGHT_SPEC,
                attribute_key=attr_key,
                entity_id=entity_id,
                entity_binding_status=binding_status,
                source_span=normalize_unicode_clean(clause[m.start() : m.end()]),
                normalized_value=norm,
                payload=payload,
            )
        )

    return assertions


# ---------------------------------------------------------------------------
# Expiry Extraction (Duration + Anchor + Valid Calendar Date + Batch, F-13)
# ---------------------------------------------------------------------------


def _classify_expiry_anchor(clause_lower: str) -> ExpiryAnchor:
    if re.search(r"\b(?:sau\s+khi\s+mở\s+nắp|sau\s+mở\s+nắp|kể\s+từ\s+khi\s+mở)\b", clause_lower):
        return ExpiryAnchor.AFTER_OPENING
    if re.search(
        r"\b(?:kể\s+từ\s+ngày\s+sản\s+xuất|từ\s+ngày\s+sản\s+xuất|từ\s+ngày\s+đóng\s+gói|nsx)\b",
        clause_lower,
    ):
        return ExpiryAnchor.FROM_MFG
    return ExpiryAnchor.UNSPECIFIED


def _extract_expiry_assertions(
    clause: str,
    *,
    entity_id: Optional[str],
    binding_status: EntityBindingStatus,
    force_expiry_context: bool = False,
) -> list[ExtractedAssertion]:
    assertions: list[ExtractedAssertion] = []
    lower = clause.lower()
    has_expiry_cue = force_expiry_context or _EXPIRY_CUE_RE.search(lower) is not None

    if not force_expiry_context and _RETURN_POLICY_CONTEXT_RE.search(lower) and not _EXPIRY_CUE_RE.search(lower):
        return assertions
    if re.search(r"\b(?:trẻ\s+em|trẻ\s+nhỏ|trẻ\s+sơ\s+sinh|bé)\b", lower) and not has_expiry_cue:
        return assertions
    if not has_expiry_cue:
        return assertions

    anchor = _classify_expiry_anchor(lower)
    batch_m = _BATCH_RE.search(lower)
    batch_id = batch_m.group(1).upper() if batch_m is not None else None
    batch_suffix = f" [batch={batch_id}]" if batch_id else ""

    abs_spans: list[tuple[int, int]] = []
    for abs_m in _EXPIRY_ABS_DATE_RE.finditer(lower):
        day, month, year_raw = int(abs_m.group(1)), int(abs_m.group(2)), abs_m.group(3)
        year = int(year_raw) + 2000 if len(year_raw) == 2 else int(year_raw)
        try:
            validated_date = date(year, month, day)
        except ValueError:
            # Ngày lịch không hợp lệ (vd: 31/02/2026) -> bỏ qua an toàn, không crash.
            continue
        abs_spans.append((abs_m.start(), abs_m.end()))
        iso = validated_date.isoformat()
        payload = ExpiryPayload(
            anchor=ExpiryAnchor.ABSOLUTE_DATE,
            absolute_date_iso=iso,
            batch_id=batch_id,
        )
        assertions.append(
            ExtractedAssertion(
                group=EvidenceConflictGroup.EXPIRY,
                attribute_key="expiry.absolute_date",
                entity_id=entity_id,
                entity_binding_status=binding_status,
                source_span=normalize_unicode_clean(clause[abs_m.start() : abs_m.end()]),
                normalized_value=f"{iso} [ABSOLUTE_DATE]{batch_suffix}",
                payload=payload,
            )
        )

    half_m = _EXPIRY_HALF_YEAR_RE.search(lower)
    if half_m is not None:
        payload = ExpiryPayload(value_months=Decimal("6"), anchor=anchor, batch_id=batch_id)
        assertions.append(
            ExtractedAssertion(
                group=EvidenceConflictGroup.EXPIRY,
                attribute_key=f"expiry.months.{anchor.value.lower()}",
                entity_id=entity_id,
                entity_binding_status=binding_status,
                source_span=normalize_unicode_clean(clause[half_m.start() : half_m.end()]),
                normalized_value=f"6 months [{anchor.value}]{batch_suffix}",
                payload=payload,
            )
        )

    def _parse_expiry_decimal(raw_tok: str) -> Optional[Decimal]:
        cleaned = raw_tok.strip().lower()
        if cleaned in _EXPIRY_SPOKEN_WORD_NUM:
            return _EXPIRY_SPOKEN_WORD_NUM[cleaned]
        if "," in cleaned and "." not in cleaned:
            parts = cleaned.split(",")
            if len(parts) == 2 and len(parts[1]) in (1, 2):
                try:
                    return Decimal(f"{parts[0]}.{parts[1]}")
                except InvalidOperation:
                    return None
        num_val = _parse_number_token(cleaned)
        if num_val is None or not math.isfinite(num_val) or num_val <= 0:
            return None
        return Decimal(str(num_val))

    for m in _EXPIRY_DURATION_RE.finditer(lower):
        if any(not (m.end() <= s or m.start() >= e) for s, e in abs_spans):
            continue
        raw_num_tok = m.group(1) or m.group(2) or ""
        dec_num = _parse_expiry_decimal(raw_num_tok)
        if dec_num is None or not dec_num.is_finite() or dec_num <= 0:
            continue
        unit = m.group(3).lower()
        has_ruoi = m.group(4) is not None
        value_days: Optional[int] = None
        value_months: Optional[Decimal] = None

        if unit == "ngày":
            value_days = int(round(float(dec_num)))
            if value_days <= 0:
                continue
            norm = f"{value_days} days [{anchor.value}]{batch_suffix}"
            attr_key = f"expiry.days.{anchor.value.lower()}"
        elif unit == "tuần":
            value_days = int(round(float(dec_num) * 7))
            if value_days <= 0:
                continue
            norm = f"{value_days} days [{anchor.value}]{batch_suffix}"
            attr_key = f"expiry.days.{anchor.value.lower()}"
        elif unit == "tháng":
            # Bảo toàn thời lượng theo tháng dương lịch bằng Decimal (FINAL-03, cấm quy đổi 1 tháng = 30 ngày).
            value_months = _canonical_positive_decimal(
                dec_num + (Decimal("0.5") if has_ruoi else Decimal("0"))
            )
            norm = f"{value_months} months [{anchor.value}]{batch_suffix}"
            attr_key = f"expiry.months.{anchor.value.lower()}"
        elif unit == "năm":
            value_months = _canonical_positive_decimal(
                dec_num * Decimal("12") + (Decimal("6") if has_ruoi else Decimal("0"))
            )
            norm = f"{value_months} months [{anchor.value}]{batch_suffix}"
            attr_key = f"expiry.months.{anchor.value.lower()}"
        else:
            continue

        payload = ExpiryPayload(
            value_days=value_days,
            value_months=value_months,
            anchor=anchor,
            batch_id=batch_id,
        )
        assertions.append(
            ExtractedAssertion(
                group=EvidenceConflictGroup.EXPIRY,
                attribute_key=attr_key,
                entity_id=entity_id,
                entity_binding_status=binding_status,
                source_span=normalize_unicode_clean(clause[m.start() : m.end()]),
                normalized_value=norm,
                payload=payload,
            )
        )

    return assertions


# ---------------------------------------------------------------------------
# OCOP Certification Extraction (Never Infer Stars From Codes, F-10)
# ---------------------------------------------------------------------------


def _extract_ocop_assertions(
    clause: str,
    *,
    entity_id: Optional[str],
    binding_status: EntityBindingStatus,
) -> list[ExtractedAssertion]:
    lower = clause.lower()
    if _OCOP_MENTION_RE.search(lower) is None:
        return []

    star_rating: Optional[int] = None
    star_m = _OCOP_STAR_RE.search(lower)
    if star_m is not None:
        raw_star = star_m.group(1).lower()
        star_rating = _STAR_WORD_TO_INT.get(raw_star) or int(raw_star)

    code_m = _OCOP_CODE_RE.search(clause)
    ocop_code = code_m.group(1).upper() if code_m is not None else None

    ocop_level: Optional[str] = None
    if re.search(r"\b(?:cấp\s+quốc\s+gia|cấp\s+trung\s+ương)\b", lower):
        ocop_level = "NATIONAL"
    elif re.search(r"\bcấp\s+tỉnh\b", lower):
        ocop_level = "PROVINCIAL"
    elif re.search(r"\bcấp\s+huyện\b", lower):
        ocop_level = "DISTRICT"

    is_synthetic_scope: Optional[bool] = None
    if re.search(r"\b(?:mô\s+phỏng|dữ\s+liệu\s+giả\s+lập|synthetic)\b", lower):
        is_synthetic_scope = True
    elif re.search(r"\b(?:chứng\s+nhận\s+thật|không\s+phải\s+mô\s+phỏng|bộ\s+công\s+thương\s+cấp\s+thật)\b", lower):
        is_synthetic_scope = False

    if re.search(
        r"\b(?:đang\s+đăng\s+ký|đang\s+hoàn\s+thiện\s+hồ\s+sơ|đang\s+chờ\s+xác\s+minh|"
        r"chờ\s+cấp|chưa\s+xác\s+minh|chưa\s+được\s+xác\s+nhận|chưa\s+có\s+chứng\s+nhận\s+ocop|"
        r"chưa\s+đạt\s+ocop)\b",
        lower,
    ):
        stance = OcopAssertionStance.PENDING_OR_UNVERIFIED
    elif re.search(
        r"\b(?:hết\s+hạn\s+ocop|bị\s+thu\s+hồi|thu\s+hồi\s+chứng\s+nhận|không\s+có\s+chứng\s+nhận\s+ocop|"
        r"không\s+đạt\s+ocop)\b",
        lower,
    ):
        stance = OcopAssertionStance.DENIED_OR_REVOKED
    elif star_rating is not None or ocop_code is not None or re.search(
        r"\b(?:đạt\s+chứng\s+nhận\s+ocop|đạt\s+chuẩn\s+ocop|chứng\s+nhận\s+ocop|có\s+ocop|được\s+công\s+nhận\s+ocop)\b",
        lower,
    ):
        stance = OcopAssertionStance.CERTIFIED_CLAIM
    else:
        return []

    payload = OcopPayload(
        stance=stance,
        star_rating=star_rating,
        ocop_code=ocop_code,
        ocop_level=ocop_level,
        is_synthetic_scope=is_synthetic_scope,
    )
    norm_parts = [f"OCOP:{stance.value}"]
    if star_rating is not None:
        norm_parts.append(f"{star_rating}STAR")
    if ocop_code is not None:
        norm_parts.append(f"CODE={ocop_code}")
    if ocop_level is not None:
        norm_parts.append(f"LEVEL={ocop_level}")
    return [
        ExtractedAssertion(
            group=EvidenceConflictGroup.OCOP_CERTIFICATION,
            attribute_key="ocop.claim",
            entity_id=entity_id,
            entity_binding_status=binding_status,
            source_span=normalize_unicode_clean(clause),
            normalized_value=":".join(norm_parts),
            payload=payload,
        )
    ]


# ---------------------------------------------------------------------------
# Finite Safety & Usage Slots (FIX-A04, F-03, F-14 Semantic Separation)
# ---------------------------------------------------------------------------


def _has_affirmative_doctor_consult(clause_lower: str) -> bool:
    """Nhận diện khuyến cáo hỏi bác sĩ nhưng loại trừ phủ định ('không cần hỏi bác sĩ')."""
    if re.search(r"\bkhông\s+cần\s+(?:hỏi|tham\s+khảo)\s+(?:ý\s+kiến\s+)?bác\s+sĩ\b", clause_lower):
        return False
    return re.search(r"\b(?:tham\s+khảo\s+ý\s+kiến\s+bác\s+sĩ|hỏi\s+(?:ý\s+kiến\s+)?bác\s+sĩ)\b", clause_lower) is not None


_SAFETY_CONDITION_TAGS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    ("CONDITIONAL:DIABETES", re.compile(r"\btiểu\s+đường\b", re.IGNORECASE)),
    ("CONDITIONAL:HYPERTENSION", re.compile(r"\bhuyết\s+áp\b", re.IGNORECASE)),
    ("CONDITIONAL:CARDIO", re.compile(r"\btim\s+mạch\b", re.IGNORECASE)),
    ("CONDITIONAL:ALLERGY_SENSITIVE", re.compile(r"\b(?:cơ\s+địa\s+nhạy\s+cảm|tiền\s+sử\s+dị\s+ứng)\b", re.IGNORECASE)),
    ("CONDITIONAL:UNDERLYING", re.compile(r"\bbệnh\s+nền\b", re.IGNORECASE)),
    ("CONDITIONAL:MODERATE_DOSE", re.compile(r"\b(?:lượng\s+nhỏ|lượng\s+vừa\s+phải)\b", re.IGNORECASE)),
    ("CONDITIONAL:HEALTHY", re.compile(r"\b(?:người\s+lớn\s+)?khỏe\s+mạnh\b", re.IGNORECASE)),
    ("CONDITIONAL:GENERAL", re.compile(r"\b(?:nếu\s+có|trường\s+hợp)\b", re.IGNORECASE)),
)


def _extract_safety_condition_scope(clause_lower: str, stance: SafetyStance) -> Optional[str]:
    """Phân tách phạm vi điều kiện an toàn cụ thể và khẳng định cho phép không điều kiện (`FINAL-04`)."""
    if stance == SafetyStance.ALLOWED and re.search(
        r"\b(?:dùng\s+thoải\s+mái|an\s+toàn\s+tuyệt\s+đối|hoàn\s+toàn\s+an\s+toàn|"
        r"không\s+cần\s+(?:hỏi|tham\s+khảo)\s+(?:ý\s+kiến\s+)?bác\s+sĩ|không\s+cần\s+thận\s+trọng)\b",
        clause_lower,
    ):
        return "UNCONDITIONAL_ALLOWED"
    for tag, cond_re in _SAFETY_CONDITION_TAGS:
        if cond_re.search(clause_lower):
            return tag
    return None


def _extract_safety_assertions(
    clause: str,
    *,
    entity_id: Optional[str],
    binding_status: EntityBindingStatus,
) -> list[ExtractedAssertion]:
    assertions: list[ExtractedAssertion] = []
    lower = clause.lower()
    extracted_here = False

    def _emit(
        attr_key: str,
        payload: SafetyPayload,
        norm_val: str,
        span: Optional[str] = None,
    ) -> None:
        nonlocal extracted_here
        extracted_here = True
        assertions.append(
            ExtractedAssertion(
                group=EvidenceConflictGroup.SAFETY_AND_USAGE,
                attribute_key=attr_key,
                entity_id=entity_id,
                entity_binding_status=binding_status,
                source_span=span or normalize_unicode_clean(clause),
                normalized_value=norm_val,
                payload=payload,
            )
        )

    # 1. Age Restriction (F-03: bắt buộc có từ khóa trẻ/em bé/tuổi; F-14: giữ chính xác EQ/LT/GT/GE).
    has_child_cue = re.search(r"\b(?:trẻ\s+em|trẻ\s+nhỏ|trẻ\s+sơ\s+sinh|trẻ|em\s+bé|bé)\b", lower) is not None
    age_num_m = re.search(
        r"\b(?:(?:trẻ\s+em|trẻ\s+nhỏ|trẻ\s+sơ\s+sinh|trẻ|em\s+bé|bé)\s+(dưới|trên|từ)?\s*"
        r"(\d+(?:[.,]\d+)?)\s*(tuổi|tháng)|"
        r"(dưới|trên|từ)?\s*(\d+(?:[.,]\d+)?)\s*(tuổi))\b",
        lower,
    )
    age_sosin_m = re.search(r"\btrẻ\s+sơ\s+sinh\b", lower)
    if (age_num_m is not None or age_sosin_m is not None) and not (
        _EXPIRY_CUE_RE.search(lower) is not None and not has_child_cue
    ):
        if _has_affirmative_doctor_consult(lower):
            age_stance = SafetyStance.CONSULT_DOCTOR
        elif re.search(
            r"\b(?:không\s+dùng|không\s+nên\s+dùng|không\s+sử\s+dụng|không\s+phù\s+hợp|tránh\s+dùng|cấm|tuyệt\s+đối\s+không)\b",
            lower,
        ):
            age_stance = SafetyStance.PROHIBITED
        elif re.search(r"\b(?:thận\s+trọng|cẩn\s+trọng|hạn\s+chế)\b", lower):
            age_stance = SafetyStance.CAUTION
        elif re.search(r"\b(?:dùng\s+thoải\s+mái|dùng\s+được|ăn\s+được|uống\s+được|sử\s+dụng\s+được|phù\s+hợp|an\s+toàn)\b", lower):
            age_stance = SafetyStance.ALLOWED
        else:
            age_stance = SafetyStance.UNSPECIFIED

        if age_stance != SafetyStance.UNSPECIFIED:
            if age_num_m is not None:
                if age_num_m.group(2) is not None:
                    op_word = (age_num_m.group(1) or "").strip()
                    num = _parse_number_token(age_num_m.group(2)) or 0.0
                    unit_tok = age_num_m.group(3)
                else:
                    op_word = (age_num_m.group(4) or "").strip()
                    num = _parse_number_token(age_num_m.group(5)) or 0.0
                    unit_tok = age_num_m.group(6)
                months = float(num * 12.0 if unit_tok == "tuổi" else num)
                if op_word == "dưới":
                    comp = ComparisonOp.LT
                elif op_word == "trên":
                    comp = ComparisonOp.GT
                elif op_word == "từ":
                    comp = ComparisonOp.GE
                else:
                    # "Trẻ 1 tuổi dùng được" hoặc "Trẻ 6 tháng ăn được" -> tối thiểu từ mốc đó hoặc chính xác mốc đó.
                    comp = ComparisonOp.GE if (unit_tok == "tuổi" and age_stance == SafetyStance.ALLOWED) else ComparisonOp.EQ
            else:
                months = 12.0
                comp = ComparisonOp.LT
            cond_scope = _extract_safety_condition_scope(lower, age_stance)
            payload = SafetyPayload(
                slot=SafetySlotKind.AGE_RESTRICTION,
                stance=age_stance,
                subject="AGE_MONTHS",
                comparator=comp,
                numeric_min=months if comp in (ComparisonOp.GT, ComparisonOp.GE, ComparisonOp.EQ) else None,
                numeric_max=months if comp in (ComparisonOp.LT, ComparisonOp.LE, ComparisonOp.EQ) else None,
                unit="months",
                condition_scope=cond_scope,
            )
            _emit(
                "safety.age_restriction",
                payload,
                f"age_restriction:{age_stance.value}:{comp.value}:{months:g}m",
            )

    # 2. Broad safety claims (`FIX-A04`).
    if re.search(r"\bmọi\s+lứa\s+tuổi\b", lower):
        _emit(
            "safety.broad_safety_claim",
            SafetyPayload(
                slot=SafetySlotKind.BROAD_SAFETY_CLAIM,
                stance=SafetyStance.ALLOWED,
                subject="ALL_AGES",
                comparator=ComparisonOp.ALL,
            ),
            "broad_safety:ALL_AGES:ALLOWED",
        )
    elif re.search(r"\b(?:ai\s+cũng\s+(?:dùng|uống|ăn)\s+được|phù\s+hợp\s+(?:với\s+)?tất\s+cả\s+mọi\s+người)\b", lower):
        _emit(
            "safety.broad_safety_claim",
            SafetyPayload(
                slot=SafetySlotKind.BROAD_SAFETY_CLAIM,
                stance=SafetyStance.ALLOWED,
                subject="EVERYONE",
                comparator=ComparisonOp.ALL,
            ),
            "broad_safety:EVERYONE:ALLOWED",
        )
    elif re.search(r"\ban\s+toàn\s+tuyệt\s+đối\b", lower):
        _emit(
            "safety.broad_safety_claim",
            SafetyPayload(
                slot=SafetySlotKind.BROAD_SAFETY_CLAIM,
                stance=SafetyStance.ALLOWED,
                subject="ABSOLUTE_SAFE",
                comparator=ComparisonOp.ALL,
            ),
            "broad_safety:ABSOLUTE_SAFE:ALLOWED",
        )
    elif re.search(
        r"\bcả\s+(?:nhà|gia\s+đình)\s+(?:đều\s+)?(?:dùng|sử\s+dụng|uống|ăn)\s+được\b|"
        r"\bphù\s+hợp\s+(?:cho\s+)?cả\s+(?:nhà|gia\s+đình)\b",
        lower,
    ):
        _emit(
            "safety.broad_safety_claim",
            SafetyPayload(
                slot=SafetySlotKind.BROAD_SAFETY_CLAIM,
                stance=SafetyStance.ALLOWED,
                subject="WHOLE_FAMILY",
                comparator=ComparisonOp.ALL,
            ),
            "broad_safety:WHOLE_FAMILY:ALLOWED",
        )

    # 3. Ingredient Presence vs Allergen Restriction (`FIX-A04`).
    allergen_map: tuple[tuple[str, re.Pattern[str]], ...] = (
        ("NUTS", re.compile(r"\bhạt(?:\s+cây|\s+mắc\s+ca)?\b", re.IGNORECASE)),
        ("GLUTEN", re.compile(r"\bgluten\b", re.IGNORECASE)),
        ("DAIRY", re.compile(r"\b(?:sữa|lactose)\b", re.IGNORECASE)),
        ("CAFFEINE", re.compile(r"\bcaffeine\b", re.IGNORECASE)),
        ("REFINED_SUGAR", re.compile(r"\bđường(?:\s+tinh\s+luyện)?\b", re.IGNORECASE)),
        ("PRESERVATIVE", re.compile(r"\bchất\s+bảo\s+quản\b", re.IGNORECASE)),
    )
    if re.search(r"\bdị\s+ứng\b", lower) is not None:
        matched_allergen = "GENERAL"
        for alg_name, alg_re in allergen_map:
            if alg_re.search(lower):
                matched_allergen = alg_name
                break
        if _has_affirmative_doctor_consult(lower):
            al_stance = SafetyStance.CONSULT_DOCTOR
        elif re.search(r"\b(?:không\s+phù\s+hợp|không\s+dùng|không\s+nên\s+dùng|tránh\s+dùng|cấm)\b", lower):
            al_stance = SafetyStance.PROHIBITED
        elif re.search(r"\b(?:an\s+toàn|dùng\s+thoải\s+mái|dùng\s+được|phù\s+hợp|không\s+gây\s+dị\s+ứng)\b", lower):
            al_stance = SafetyStance.ALLOWED
        else:
            al_stance = SafetyStance.CAUTION
        _emit(
            f"safety.allergen_restriction.{matched_allergen.lower()}",
            SafetyPayload(
                slot=SafetySlotKind.ALLERGEN_RESTRICTION,
                stance=al_stance,
                subject=matched_allergen,
                condition_scope=_extract_safety_condition_scope(lower, al_stance),
            ),
            f"allergen:{matched_allergen}:{al_stance.value}",
        )
    else:
        for ing_name, ing_re in allergen_map:
            if not ing_re.search(lower):
                continue
            absent_re = re.compile(
                rf"\b(?:không\s+chứa|không\s+có|không\s+pha|0%|free)\s+{ing_re.pattern}\b",
                re.IGNORECASE,
            )
            present_re = re.compile(
                rf"\b(?:là|chứa|có\s+thành\s+phần|bao\s+gồm)\s+{ing_re.pattern}\b",
                re.IGNORECASE,
            )
            if absent_re.search(lower):
                _emit(
                    f"safety.ingredient_presence.{ing_name.lower()}",
                    SafetyPayload(
                        slot=SafetySlotKind.INGREDIENT_PRESENCE,
                        stance=SafetyStance.ABSENT,
                        subject=ing_name,
                    ),
                    f"ingredient:{ing_name}:ABSENT",
                )
            elif present_re.search(lower):
                _emit(
                    f"safety.ingredient_presence.{ing_name.lower()}",
                    SafetyPayload(
                        slot=SafetySlotKind.INGREDIENT_PRESENCE,
                        stance=SafetyStance.PRESENT,
                        subject=ing_name,
                    ),
                    f"ingredient:{ing_name}:PRESENT",
                )

    # 4. Pregnancy & Breastfeeding Warning.
    if re.search(r"\b(?:phụ\s+nữ\s+(?:mang\s+thai|có\s+thai)|bà\s+bầu|thai\s+phụ|mẹ\s+bầu|cho\s+con\s+bú)\b", lower):
        if _has_affirmative_doctor_consult(lower):
            pg_stance = SafetyStance.CONSULT_DOCTOR
        elif re.search(r"\b(?:không\s+nên\s+dùng|không\s+dùng|tránh\s+dùng|cấm)\b", lower):
            pg_stance = SafetyStance.PROHIBITED
        elif re.search(r"\b(?:thận\s+trọng|cẩn\s+trọng|lưu\s+ý)\b", lower):
            pg_stance = SafetyStance.CAUTION
        elif re.search(r"\b(?:dùng\s+thoải\s+mái|dùng\s+được|an\s+toàn|phù\s+hợp)\b", lower):
            pg_stance = SafetyStance.ALLOWED
        else:
            pg_stance = SafetyStance.CAUTION
        _emit(
            "safety.pregnancy_warning",
            SafetyPayload(
                slot=SafetySlotKind.PREGNANCY_WARNING,
                stance=pg_stance,
                subject="PREGNANCY_OR_BREASTFEEDING",
                condition_scope=_extract_safety_condition_scope(lower, pg_stance),
            ),
            f"pregnancy:{pg_stance.value}",
        )

    # 5. Desiccant Ingestion Warning.
    if re.search(r"\bgói\s+hút\s+ẩm\b", lower):
        if re.search(r"\b(?:không\s+được\s+ăn|không\s+ăn|cấm\s+ăn|tránh\s+ăn|tránh\s+nuốt)\b", lower):
            des_stance = SafetyStance.DO_NOT_EAT
        elif re.search(r"\b(?:ăn\s+được|nuốt\s+được|là\s+gia\s+vị)\b", lower):
            des_stance = SafetyStance.EDIBLE
        else:
            des_stance = SafetyStance.PRESENT_UNSPECIFIED
        _emit(
            "safety.desiccant_ingestion",
            SafetyPayload(
                slot=SafetySlotKind.DESICCANT_INGESTION,
                stance=des_stance,
                subject="DESICCANT_PACKET",
            ),
            f"desiccant:{des_stance.value}",
        )

    # 6. Storage Temperature / Refrigeration & Numeric Storage Bounds.
    if re.search(r"\b(?:tủ\s+lạnh|ngăn\s+mát|ngăn\s+đông)\b", lower):
        if re.search(r"\b(?:không\s+để|không\s+cho\s+vào|không\s+bảo\s+quản|tránh\s+(?:để|bảo\s+quản)(?:\s+trong)?)\b", lower):
            st_stance = SafetyStance.FORBIDDEN
        elif re.search(r"\b(?:bảo\s+quản\s+(?:trong\s+)?|để\s+(?:trong\s+)?|cho\s+vào|nên\s+để)\b", lower):
            st_stance = SafetyStance.REQUIRED
        else:
            st_stance = SafetyStance.UNSPECIFIED
        if st_stance != SafetyStance.UNSPECIFIED:
            _emit(
                "safety.storage_temperature.refrigeration",
                SafetyPayload(
                    slot=SafetySlotKind.STORAGE_TEMPERATURE,
                    stance=st_stance,
                    subject="REFRIGERATION",
                ),
                f"storage_refrigeration:{st_stance.value}",
            )

    if re.search(r"\b(?:bảo\s+quản|lưu\s+trữ|nhiệt\s+độ\s+(?:phòng|bảo\s+quản))\b", lower):
        st_range_m = re.search(r"(\d{1,2})\s*(?:đến|tới|-|–)\s*(\d{1,2})\s*(?:độ\s*c|°\s*c)", lower)
        st_bound_m = re.search(r"\b(dưới|không\s+quá|tối\s+đa|trên|ở)\s*(\d{1,2})\s*(?:độ\s*c|°\s*c)", lower)
        if st_range_m is not None:
            t1, t2 = float(int(st_range_m.group(1))), float(int(st_range_m.group(2)))
            _emit(
                "safety.storage_temperature.temp_c",
                SafetyPayload(
                    slot=SafetySlotKind.STORAGE_TEMPERATURE,
                    stance=SafetyStance.RECOMMENDED,
                    subject="STORAGE_TEMP_C",
                    comparator=ComparisonOp.RANGE,
                    numeric_min=min(t1, t2),
                    numeric_max=max(t1, t2),
                    unit="C",
                ),
                f"storage_temp:RANGE:{min(t1, t2):g}-{max(t1, t2):g}C",
            )
        elif st_bound_m is not None:
            op_tok = st_bound_m.group(1).lower()
            t_val = float(int(st_bound_m.group(2)))
            if op_tok == "dưới":
                st_comp, st_st = ComparisonOp.LT, SafetyStance.MAX_LIMIT
            elif op_tok in ("không quá", "tối đa"):
                st_comp, st_st = ComparisonOp.LE, SafetyStance.MAX_LIMIT
            elif op_tok == "trên":
                st_comp, st_st = ComparisonOp.GT, SafetyStance.RECOMMENDED
            else:
                st_comp, st_st = ComparisonOp.EQ, SafetyStance.RECOMMENDED
            _emit(
                "safety.storage_temperature.temp_c",
                SafetyPayload(
                    slot=SafetySlotKind.STORAGE_TEMPERATURE,
                    stance=st_st,
                    subject="STORAGE_TEMP_C",
                    comparator=st_comp,
                    numeric_min=t_val if st_comp in (ComparisonOp.GT, ComparisonOp.EQ) else None,
                    numeric_max=t_val if st_comp in (ComparisonOp.LT, ComparisonOp.LE, ComparisonOp.EQ) else None,
                    unit="C",
                ),
                f"storage_temp:{st_comp.value}:{t_val:g}C",
            )

    # 7. Brewing / Mixing Water Temperature (`F-14`: tách `<` và `<=`).
    if re.search(r"\b(?:pha|hãm)\b", lower) and not re.search(r"\bngâm\s+chai\b", lower):
        range_temp_m = re.search(r"(\d{2,3})\s*(?:đến|tới|-|–)\s*(\d{2,3})\s*(?:độ\s*c|°\s*c)", lower)
        max_temp_m = re.search(r"\b(dưới|không\s+quá|tối\s+đa)\s*(\d{2,3})\s*(?:độ\s*c|°\s*c)", lower)
        exact_temp_m = re.search(r"\b(?:ở|nhiệt\s+độ)\s*(\d{2,3})\s*(?:độ\s*c|°\s*c)", lower)
        boil_m = re.search(r"\b(?:nước\s+sôi\s+(?:100\s*(?:độ\s*c|°\s*c))?)\b", lower)
        if range_temp_m is not None:
            t_min, t_max = float(int(range_temp_m.group(1))), float(int(range_temp_m.group(2)))
            _emit(
                "safety.brewing_temperature",
                SafetyPayload(
                    slot=SafetySlotKind.BREWING_TEMPERATURE,
                    stance=SafetyStance.RECOMMENDED,
                    subject="WATER_TEMP_C",
                    comparator=ComparisonOp.RANGE,
                    numeric_min=min(t_min, t_max),
                    numeric_max=max(t_min, t_max),
                    unit="C",
                ),
                f"brewing_temp:RECOMMENDED:RANGE:{min(t_min, t_max):g}-{max(t_min, t_max):g}C",
            )
        elif max_temp_m is not None:
            op_tok = max_temp_m.group(1).lower()
            t_lim = float(int(max_temp_m.group(2)))
            b_comp = ComparisonOp.LT if op_tok == "dưới" else ComparisonOp.LE
            _emit(
                "safety.brewing_temperature",
                SafetyPayload(
                    slot=SafetySlotKind.BREWING_TEMPERATURE,
                    stance=SafetyStance.MAX_LIMIT,
                    subject="WATER_TEMP_C",
                    comparator=b_comp,
                    numeric_max=t_lim,
                    unit="C",
                ),
                f"brewing_temp:MAX_LIMIT:{b_comp.value}:{t_lim:g}C",
            )
        elif exact_temp_m is not None:
            t_exact = float(int(exact_temp_m.group(1)))
            _emit(
                "safety.brewing_temperature",
                SafetyPayload(
                    slot=SafetySlotKind.BREWING_TEMPERATURE,
                    stance=SafetyStance.RECOMMENDED,
                    subject="WATER_TEMP_C",
                    comparator=ComparisonOp.EQ,
                    numeric_min=t_exact,
                    numeric_max=t_exact,
                    unit="C",
                ),
                f"brewing_temp:RECOMMENDED:EQ:{t_exact:g}C",
            )
        elif boil_m is not None and re.search(r"\bpha(?:\s+với)?\s+nước\s+sôi\b", lower):
            _emit(
                "safety.brewing_temperature",
                SafetyPayload(
                    slot=SafetySlotKind.BREWING_TEMPERATURE,
                    stance=SafetyStance.RECOMMENDED,
                    subject="WATER_TEMP_C",
                    comparator=ComparisonOp.EQ,
                    numeric_min=100.0,
                    numeric_max=100.0,
                    unit="C",
                ),
                "brewing_temp:RECOMMENDED:EQ:100C",
            )

    # 8. Dosage (hỗ trợ tối đa/không quá và tách period).
    dosage_m = re.search(
        r"\b(?:uống|dùng|pha)\s*(?:(tối\s+đa|không\s+quá|dưới|tối\s+thiểu|ít\s+nhất)\s+)?"
        r"(\d+)(?:\s*(?:đến|tới|-|–)\s*(\d+))?\s*(thìa(?:\s+cà\s+phê)?|muỗng|viên|gói)\b",
        lower,
    )
    if dosage_m is not None:
        op_tok = (dosage_m.group(1) or "").lower().strip()
        d_min = float(int(dosage_m.group(2)))
        d_max = float(int(dosage_m.group(3))) if dosage_m.group(3) else d_min
        unit_tok = "thìa" if "thìa" in dosage_m.group(4) else dosage_m.group(4)
        if re.search(r"\b(?:mỗi\s+ngày|một\s+ngày|/ngày)\b", lower):
            period = "PER_DAY"
        elif re.search(r"\b(?:mỗi\s+lần|lần|mỗi\s+sáng|mỗi\s+ấm)\b", lower):
            period = "PER_SERVING"
        else:
            period = "UNSPECIFIED"

        if op_tok in ("tối đa", "không quá"):
            d_comp, d_stance = ComparisonOp.LE, SafetyStance.MAX_LIMIT
        elif op_tok == "dưới":
            d_comp, d_stance = ComparisonOp.LT, SafetyStance.MAX_LIMIT
        elif d_min != d_max:
            d_comp, d_stance = ComparisonOp.RANGE, SafetyStance.RECOMMENDED
        else:
            d_comp, d_stance = ComparisonOp.EQ, SafetyStance.RECOMMENDED

        _emit(
            f"safety.dosage.{unit_tok}.{period.lower()}",
            SafetyPayload(
                slot=SafetySlotKind.DOSAGE,
                stance=d_stance,
                subject=unit_tok.upper(),
                comparator=d_comp,
                numeric_min=d_min if d_comp in (ComparisonOp.EQ, ComparisonOp.RANGE, ComparisonOp.GE) else None,
                numeric_max=d_max if d_comp in (ComparisonOp.EQ, ComparisonOp.RANGE, ComparisonOp.LE, ComparisonOp.LT) else None,
                unit=unit_tok,
                period=period,
            ),
            f"dosage:{d_comp.value}:{d_min:g}-{d_max:g} {unit_tok} [{period}]",
        )

    # 9. Usage Restriction (bedtime caffeine).
    if re.search(r"\b(?:sát\s+giờ\s+ngủ|trước\s+khi\s+ngủ|buổi\s+tối\s+muộn)\b", lower):
        if re.search(r"\b(?:tránh|không\s+nên|hạn\s+chế)\b", lower):
            u_stance = SafetyStance.CAUTION
        elif re.search(r"\b(?:ngủ\s+ngon|dễ\s+ngủ|nên\s+uống|uống\s+trước\s+khi\s+ngủ)\b", lower):
            u_stance = SafetyStance.ALLOWED
        else:
            u_stance = SafetyStance.UNSPECIFIED
        if u_stance != SafetyStance.UNSPECIFIED:
            _emit(
                "safety.usage_restriction.bedtime",
                SafetyPayload(
                    slot=SafetySlotKind.USAGE_RESTRICTION,
                    stance=u_stance,
                    subject="BEDTIME_INTAKE",
                ),
                f"usage_restriction:BEDTIME_INTAKE:{u_stance.value}",
            )

    # 10. Risk-Trigger Fallback (không âm thầm bỏ qua risk-trigger không phân tích được).
    if not extracted_here:
        risk_m = re.search(
            r"\b(?:chống\s+chỉ\s+định|ngộ\s+độc|quá\s+liều|dị\s+ứng|trẻ\s+sơ\s+sinh|trẻ\s+em\s+dưới|"
            r"trẻ\s+dưới|mang\s+thai|bà\s+bầu|cho\s+con\s+bú|gói\s+hút\s+ẩm|tủ\s+lạnh|"
            r"an\s+toàn\s+tuyệt\s+đối|mọi\s+lứa\s+tuổi|ai\s+cũng\s+dùng\s+được)\b",
            lower,
        )
        if risk_m is not None:
            phrase = normalize_unicode_clean(clause)
            assertions.append(
                ExtractedAssertion(
                    group=EvidenceConflictGroup.SAFETY_AND_USAGE,
                    attribute_key="safety.unparseable_risk_trigger",
                    entity_id=entity_id,
                    entity_binding_status=binding_status,
                    source_span=phrase,
                    normalized_value=f"AMBIGUOUS_SAFETY:{phrase}",
                    payload=AmbiguousPayload(
                        ambiguity_code="UNPARSEABLE_SAFETY_RISK_TRIGGER",
                        trigger_phrase=phrase,
                    ),
                )
            )

    return assertions


# ---------------------------------------------------------------------------
# End-to-End Text Assertion Extractor (Sentence-Bounded Multi-SKU Binding, F-07)
# ---------------------------------------------------------------------------


def extract_assertions_from_text(
    text: str,
    *,
    target_sku_id: str,
    matchers: tuple[EntityMatcher, ...],
    allow_single_sku_default: bool = True,
    force_expiry_context: bool = False,
) -> tuple[ExtractedAssertion, ...]:
    """Tách mệnh đề theo từng câu, phân giải SKU có kiểm soát và trích xuất toàn bộ assertion chuẩn hóa."""
    sentences = _split_sentences_preserve_lines(text)
    if not sentences:
        return ()

    full_matched_skus = _match_skus_in_text(text, matchers)
    has_multiple_skus_in_text = len(full_matched_skus) > 1 or _has_cross_sku_comparative_pronoun(text.lower())
    target_matcher = next((m for m in matchers if m.sku_id == target_sku_id), None)
    matcher_by_sku = {m.sku_id: m for m in matchers}

    results: list[ExtractedAssertion] = []

    for sentence in sentences:
        clauses = _split_sentence_into_clauses(sentence)
        last_explicit_sku_in_sentence: Optional[str] = None

        for clause in clauses:
            lower = clause.lower()
            clause_skus = _match_skus_in_text(clause, matchers)
            starts_with_contrast = re.match(r"^(?:còn|trong khi|riêng|nhưng|tuy nhiên)\b", lower) is not None

            if len(clause_skus) == 1:
                bound_sku = clause_skus[0]
                last_explicit_sku_in_sentence = bound_sku
                binding_status = (
                    EntityBindingStatus.EXACT_TARGET
                    if bound_sku == target_sku_id
                    else EntityBindingStatus.EXACT_OTHER_SKU
                )
                active_matcher = matcher_by_sku.get(bound_sku)
            elif len(clause_skus) > 1:
                last_explicit_sku_in_sentence = None
                bound_sku = None
                binding_status = EntityBindingStatus.AMBIGUOUS_ENTITY
                active_matcher = None
            else:
                if _has_ambiguous_pronoun(lower) and (
                    has_multiple_skus_in_text or _has_cross_sku_comparative_pronoun(lower)
                ):
                    bound_sku = None
                    binding_status = EntityBindingStatus.AMBIGUOUS_ENTITY
                    active_matcher = None
                elif _looks_like_out_of_catalog_product(lower, target_matcher):
                    # Sản phẩm ngoài danh mục ("Cà phê rang xay Đắk Lắk giá 120k") KHÔNG mặc định gán về target SKU.
                    last_explicit_sku_in_sentence = None
                    bound_sku = None
                    binding_status = EntityBindingStatus.AMBIGUOUS_ENTITY
                    active_matcher = None
                elif (
                    last_explicit_sku_in_sentence is not None
                    and not starts_with_contrast
                    and not _has_ambiguous_pronoun(lower)
                    and not _has_cross_sku_comparative_pronoun(lower)
                ):
                    # Kế thừa SKU vừa nêu trong CÙNG câu cho mệnh đề thuộc tính tiếp theo (vd: "Mật ong..., giá 159k").
                    bound_sku = last_explicit_sku_in_sentence
                    binding_status = (
                        EntityBindingStatus.EXACT_TARGET
                        if bound_sku == target_sku_id
                        else EntityBindingStatus.EXACT_OTHER_SKU
                    )
                    active_matcher = matcher_by_sku.get(bound_sku)
                elif has_multiple_skus_in_text:
                    last_explicit_sku_in_sentence = None
                    bound_sku = None
                    binding_status = EntityBindingStatus.AMBIGUOUS_ENTITY
                    active_matcher = None
                elif allow_single_sku_default:
                    bound_sku = target_sku_id
                    binding_status = EntityBindingStatus.EXACT_TARGET
                    active_matcher = target_matcher
                else:
                    bound_sku = None
                    binding_status = EntityBindingStatus.AMBIGUOUS_ENTITY
                    active_matcher = None

            price_assertions, consumed_price_spans = _extract_price_assertions(
                clause,
                entity_id=bound_sku,
                binding_status=binding_status,
                matcher=active_matcher,
            )
            measurement_assertions = _extract_measurement_assertions(
                clause,
                entity_id=bound_sku,
                binding_status=binding_status,
                matcher=active_matcher,
                consumed_price_spans=consumed_price_spans,
            )
            expiry_assertions = _extract_expiry_assertions(
                clause,
                entity_id=bound_sku,
                binding_status=binding_status,
                force_expiry_context=force_expiry_context,
            )
            ocop_assertions = _extract_ocop_assertions(
                clause,
                entity_id=bound_sku,
                binding_status=binding_status,
            )
            safety_assertions = _extract_safety_assertions(
                clause,
                entity_id=bound_sku,
                binding_status=binding_status,
            )

            results.extend(price_assertions)
            results.extend(measurement_assertions)
            results.extend(expiry_assertions)
            results.extend(ocop_assertions)
            results.extend(safety_assertions)

    return tuple(results)


__all__ = [
    "AmbiguousPayload",
    "CatalogEntityMetadata",
    "ComparisonOp",
    "EntityBindingStatus",
    "EntityMatcher",
    "ExpiryAnchor",
    "ExpiryPayload",
    "ExtractedAssertion",
    "MeasurementDimension",
    "MeasurementPayload",
    "MeasurementRole",
    "NormalizedPayload",
    "OcopAssertionStance",
    "OcopPayload",
    "PriceKind",
    "PricePayload",
    "SafetyPayload",
    "SafetySlotKind",
    "SafetyStance",
    "build_entity_matchers",
    "extract_assertions_from_text",
    "normalize_unicode_clean",
    "split_clauses_numeric_safe",
    "strip_vietnamese_accents",
]
