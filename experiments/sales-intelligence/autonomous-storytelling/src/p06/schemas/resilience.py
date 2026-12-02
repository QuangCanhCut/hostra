"""Hợp đồng dữ liệu bất biến, cấu hình ngân sách và DTO an toàn cho `P06-E04` (`resilience.py`).

1. File này giải quyết vấn đề gì?
   Cung cấp nền tảng schemas, enums, chính sách phân quyền deny-by-default, trạng thái ngân sách
   và cấu trúc truy vết kiểm chứng/tín hiệu suy giảm cho pha `E04-T02` (Schemas & Contracts Only),
   phục vụ các task `T03–T10` mà không trộn lẫn logic thực thi runtime.
2. Trách nhiệm chính của module là gì?
   - Định nghĩa đầy đủ 10 Enum chuẩn theo đặc tả `E04-T01 v1.2` (§3.8).
   - Định nghĩa `ReplanFlexibilityPolicy` deny-by-default và validator liên trường.
   - Định nghĩa `TurnBudgetConfig`, `TurnBudgetState`, `PlannerBudgetConfig` (dual deadlines)
     và `SessionAbortThresholds` kèm cross-field validators bảo toàn toàn vẹn ngân sách.
   - Định nghĩa khóa tổ hợp 6 chiều `BlockKey`, `BlockedTopicEntry`, `BlockedTopicRegistrySnapshot`
     và `BlockedTopicDelta` bảo đảm cô lập đa tenant/session/plan.
   - Định nghĩa các DTO kiểm tra mâu thuẫn (`EvidenceConflictFinding`/`Report`), bảo toàn qualifier
     (`QualifierCheckResult`), cố vấn (`StoryReplanProposal`, `DegradationSignal` với strict `False`),
     chuỗi bằng chứng (`SnapshotVersions`, `VerificationProvenanceRecord`) và `PartialMeasuredTokens`.
3. Module này liên kết với các thành phần nào?
   Chỉ nhập kiểu nguyên thủy từ `p06.schemas.primitives`; được nhập bởi `p06.schemas.story`,
   `p06.schemas.state`, `p06.providers.base`, `p06.evaluation.models`, `p06.agent.deps` và `p06.schemas`.
4. Input và output chính là gì?
   Input là cấu hình nghiên cứu hoặc payload JSON/dict của `E04`;
   Output là các thực thể Pydantic v2 bất biến sâu (`frozen=True`, `extra="forbid"`,
   `revalidate_instances="always"`, không chứa `list`/`dict`/`set` khả biến trần).
5. Có những constraints hoặc invariants quan trọng nào?
   - `T02` chỉ định nghĩa schemas & contracts: không triển khai `TurnBudgetManager`,
     `BlockedTopicRegistry` runtime lifecycle, guardrails, hay LangGraph nodes.
   - Các hằng số mặc định `C1/C2/C1_ablation/Planner/aborts` là **configurable research defaults**,
     tuyệt đối không phải production defaults hay production SLA (`OD-E04-03`).
   - `StoryReplanProposal.auto_activate_permitted` và `DegradationSignal.is_authoritative_command`
     bắt buộc là boolean `False` thuần túy (`StrictFalse`).
   - Không dùng `hash()` nội tại của Python cho định danh tất định và không dùng `model_copy(update=...)`.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from datetime import datetime, timezone
from enum import Enum
from types import MappingProxyType
from typing import Annotated, Any, Final, Literal, Optional, TypeVar

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StrictBool, model_validator

from p06.schemas.primitives import (
    CONTRACT_VERSION,
    RESEARCH_MOCK_CONTRACT_MATURITY,
    ContractMaturity,
    ContractVersion,
    NonBlankStr,
    OptionalNonBlankStr,
    Sha256HexStr,
    StrictAwareDatetime,
    StrictFalse,
    StrictNonNegFloat,
    StrictNonNegInt,
    StrictPositiveFloat,
    StrictPositiveInt,
)

# ---------------------------------------------------------------------------
# Configurable Research Defaults (OD-E04-03 — NOT production defaults / SLA)
# ---------------------------------------------------------------------------

DEFAULT_FALLBACK_VERIFICATION_RESERVE_SEC: Final[float] = 1.5
DEFAULT_MIN_CALL_TIMEOUT_SEC: Final[float] = 1.0
DEFAULT_MAX_CONSECUTIVE_LOGIC_ABORTS: Final[int] = 3
DEFAULT_MAX_CONSECUTIVE_INFRA_ABORTS: Final[int] = 3
DEFAULT_MAX_TOTAL_SESSION_ABORTS: Final[int] = 6

DEFAULT_PLANNER_MAX_LOGICAL_CALLS: Final[int] = 3
DEFAULT_PLANNER_MAX_REWRITE_RETRIES: Final[int] = 1
DEFAULT_PLANNER_MAX_TRANSIENT_RETRIES: Final[int] = 1
DEFAULT_PLANNER_COMPUTE_DEADLINE_SEC: Final[float] = 20.0
DEFAULT_PLANNER_WALL_CLOCK_DEADLINE_SEC: Final[float] = 45.0

_ModelT = TypeVar("_ModelT", bound=BaseModel)


def _normalize_value_for_revalidation(value: Any) -> Any:
    """Chuẩn hóa đệ quy `BaseModel` và container để ép chạy lại mọi validator khi cập nhật bất biến."""
    if isinstance(value, BaseModel):
        return copy.deepcopy(value.model_dump())
    if isinstance(value, list):
        return [_normalize_value_for_revalidation(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_normalize_value_for_revalidation(item) for item in value)
    if isinstance(value, set):
        return {_normalize_value_for_revalidation(item) for item in value}
    if isinstance(value, frozenset):
        return frozenset(_normalize_value_for_revalidation(item) for item in value)
    if isinstance(value, Mapping):
        return {
            _normalize_value_for_revalidation(k): _normalize_value_for_revalidation(v)
            for k, v in value.items()
        }
    return copy.deepcopy(value)


def _validated_model_update(instance: _ModelT, **changes: Any) -> _ModelT:
    """Tạo bản sao bất biến mới đã qua kiểm định đầy đủ của `model_validate`, cấm `model_copy`."""
    payload = copy.deepcopy(instance.model_dump())
    normalized_changes = {
        key: _normalize_value_for_revalidation(val) for key, val in changes.items()
    }
    payload.update(normalized_changes)
    return type(instance).model_validate(payload)


def _validate_advisory_approval_status(value: Any) -> Literal["DRAFT", "REVIEW_REQUIRED"]:
    """Chỉ cho phép `StoryReplanProposal` mang trạng thái `DRAFT` hoặc `REVIEW_REQUIRED` (`I-E04-05`)."""
    raw: Any = value.value if isinstance(value, Enum) else value
    if not isinstance(raw, str):
        raise ValueError(
            f"approval_status của StoryReplanProposal phải là chuỗi hoặc Enum hợp lệ, nhận được {type(value).__name__}."
        )
    cleaned = raw.strip()
    if cleaned == "DRAFT":
        return "DRAFT"
    if cleaned == "REVIEW_REQUIRED":
        return "REVIEW_REQUIRED"
    raise ValueError(
        f"StoryReplanProposal chỉ được phép ở trạng thái DRAFT hoặc REVIEW_REQUIRED, nhận được '{cleaned}'."
    )


AdvisoryApprovalStatus = Annotated[
    Literal["DRAFT", "REVIEW_REQUIRED"],
    BeforeValidator(_validate_advisory_approval_status),
]


# ---------------------------------------------------------------------------
# 10 Enumerations theo Đặc tả E04-T01 v1.2 (§3.8)
# ---------------------------------------------------------------------------


class ReplanTier(str, Enum):
    """Phân tầng điều phối lại có giới hạn (Two-Tier Bounded Replan)."""

    NONE = "NONE"
    TACTICAL_IN_PLAN_REPLAN = "TACTICAL_IN_PLAN_REPLAN"
    ADVISORY_PLAN_REVISION_PROPOSAL = "ADVISORY_PLAN_REVISION_PROPOSAL"


class TopicBlockReason(str, Enum):
    """Phân loại 5 lý do chặn chủ đề trong vòng đời `BlockedTopicRegistry`."""

    TEMPORARILY_UNAVAILABLE = "TEMPORARILY_UNAVAILABLE"
    POLICY_PROHIBITED = "POLICY_PROHIBITED"
    CONTRADICTORY_EVIDENCE = "CONTRADICTORY_EVIDENCE"
    NOVELTY_EXHAUSTED_OR_REPETITION = "NOVELTY_EXHAUSTED_OR_REPETITION"
    OWNER_ACTION_REQUIRED = "OWNER_ACTION_REQUIRED"


class TopicBlockScope(str, Enum):
    """Phạm vi hiệu lực và điều kiện hết hạn của một bản ghi chặn chủ đề."""

    TURN_LOCAL = "TURN_LOCAL"
    WINDOW_BOUNDED = "WINDOW_BOUNDED"
    VERSION_BOUNDED = "VERSION_BOUNDED"
    PLAN_REVISION_BOUNDED = "PLAN_REVISION_BOUNDED"


class EvidenceConflictGroup(str, Enum):
    """5 nhóm thông số/an toàn bắt buộc kiểm tra mâu thuẫn bằng chứng."""

    PRICE = "PRICE"
    WEIGHT_SPEC = "WEIGHT_SPEC"
    EXPIRY = "EXPIRY"
    OCOP_CERTIFICATION = "OCOP_CERTIFICATION"
    SAFETY_AND_USAGE = "SAFETY_AND_USAGE"


class ConflictSeverity(str, Enum):
    """Mức độ lan tỏa của một phát hiện mâu thuẫn dữ liệu."""

    FIELD_LEVEL = "FIELD_LEVEL"
    TOPIC_LEVEL = "TOPIC_LEVEL"
    SKU_LEVEL = "SKU_LEVEL"


class ConflictStatus(str, Enum):
    """Phán quyết xác định của `EvidenceConflictDetector` (không giao LLM phân xử)."""

    NO_CONFLICT = "NO_CONFLICT"
    CONFIRMED_CONFLICT = "CONFIRMED_CONFLICT"
    UNCERTAIN_AMBIGUOUS = "UNCERTAIN_AMBIGUOUS"


class QualifierCategory(str, Enum):
    """3 nhóm điều kiện định tính/định lượng cần bảo toàn khi sinh và nén câu."""

    CRITICAL_SAFETY = "CRITICAL_SAFETY"
    REGULATORY_SYNTHETIC_SCOPE = "REGULATORY_SYNTHETIC_SCOPE"
    COMMERCIAL_AND_MEASUREMENT = "COMMERCIAL_AND_MEASUREMENT"


class QualifierCheckStatus(str, Enum):
    """Trạng thái kết luận của `QualifierPreservationGuard`."""

    PASS = "PASS"
    FAIL = "FAIL"
    UNCERTAIN = "UNCERTAIN"


class DegradationType(str, Enum):
    """Phân loại trạng thái suy giảm hoặc tự phục hồi của một lượt thực thi."""

    NONE = "NONE"
    FALLBACK_USED = "FALLBACK_USED"
    TRANSIENT_RECOVERED = "TRANSIENT_RECOVERED"
    REPLAN_L1_APPLIED = "REPLAN_L1_APPLIED"
    REPLAN_L2_ESCALATED = "REPLAN_L2_ESCALATED"
    INFRA_SAFE_ABORT = "INFRA_SAFE_ABORT"
    LOGIC_SAFE_ABORT = "LOGIC_SAFE_ABORT"


class CallRole(str, Enum):
    """Vai trò logic của từng lần gọi LLM provider trong ngân sách lượt (R5)."""

    INITIAL_DRAFT = "INITIAL_DRAFT"
    REPLAN_DRAFT = "REPLAN_DRAFT"
    BOUNDED_REWRITE = "BOUNDED_REWRITE"
    TRANSIENT_RETRY = "TRANSIENT_RETRY"
    UNKNOWN = "UNKNOWN"


_REASON_TO_REQUIRED_SCOPE: Final[dict[TopicBlockReason, TopicBlockScope]] = {
    TopicBlockReason.TEMPORARILY_UNAVAILABLE: TopicBlockScope.TURN_LOCAL,
    TopicBlockReason.POLICY_PROHIBITED: TopicBlockScope.PLAN_REVISION_BOUNDED,
    TopicBlockReason.CONTRADICTORY_EVIDENCE: TopicBlockScope.VERSION_BOUNDED,
    TopicBlockReason.NOVELTY_EXHAUSTED_OR_REPETITION: TopicBlockScope.WINDOW_BOUNDED,
    TopicBlockReason.OWNER_ACTION_REQUIRED: TopicBlockScope.PLAN_REVISION_BOUNDED,
}


# ---------------------------------------------------------------------------
# Authorization Policy (Deny-by-Default)
# ---------------------------------------------------------------------------


class ReplanFlexibilityPolicy(BaseModel):
    """Chính sách phân quyền điều phối chiến thuật L1 theo nguyên tắc deny-by-default (`REV-02`).

    Mọi `StoryPlan` kế thừa từ `E01` không khai báo trường này sẽ nhận giá trị mặc định
    toàn bộ `False`/`0`, bảo đảm không tự mở rộng quyền replan trái phép.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    allow_tactical_replan: StrictBool = False
    allow_reorder_within_arc: StrictBool = False
    allow_cross_arc_same_sku: StrictBool = False
    allow_defer_mandatory_within_sku: StrictBool = False
    allow_optional_fill_when_mandatory_blocked: StrictBool = False
    max_replans_per_turn: StrictNonNegInt = 0

    @model_validator(mode="after")
    def validate_policy_consistency(self) -> ReplanFlexibilityPolicy:
        """Ngăn mọi tổ hợp quyền mâu thuẫn giữa cờ tổng `allow_tactical_replan` và các cờ con."""
        sub_flags = (
            self.allow_reorder_within_arc,
            self.allow_cross_arc_same_sku,
            self.allow_defer_mandatory_within_sku,
            self.allow_optional_fill_when_mandatory_blocked,
        )
        if not self.allow_tactical_replan:
            if any(sub_flags) or self.max_replans_per_turn != 0:
                raise ValueError(
                    "Khi allow_tactical_replan=False, toàn bộ sub-flags phải là False và max_replans_per_turn phải bằng 0."
                )
            return self

        if self.max_replans_per_turn < 1:
            raise ValueError(
                "Khi allow_tactical_replan=True, max_replans_per_turn bắt buộc phải >= 1."
            )
        if not (self.allow_reorder_within_arc or self.allow_cross_arc_same_sku):
            raise ValueError(
                "Khi allow_tactical_replan=True, ít nhất một trong allow_reorder_within_arc "
                "hoặc allow_cross_arc_same_sku bắt buộc phải là True."
            )
        return self

    def effective_max_replans(self, system_max_replans: int) -> int:
        """Tính trần replan thực thi `effective_R = min(system_R, policy.max_replans_per_turn)`."""
        if isinstance(system_max_replans, bool) or not isinstance(system_max_replans, int):
            raise ValueError(
                f"system_max_replans phải là int thuần túy, nhận được {type(system_max_replans).__name__}."
            )
        if system_max_replans < 0:
            raise ValueError("system_max_replans không được âm.")
        if not self.allow_tactical_replan:
            return 0
        return min(system_max_replans, self.max_replans_per_turn)

    def validated_update(self, **changes: Any) -> ReplanFlexibilityPolicy:
        """Tạo bản sao `ReplanFlexibilityPolicy` mới đã chạy lại toàn bộ validator."""
        return _validated_model_update(self, **changes)


# ---------------------------------------------------------------------------
# Budget Configurations & Immutable Turn Budget State
# ---------------------------------------------------------------------------


class TurnBudgetConfig(BaseModel):
    """Cấu hình ngân sách mỗi lượt thực thi và dual deadlines (`OD-E04-03` research defaults).

    Lưu ý: Đây là cấu hình nghiên cứu có thể tùy chỉnh (**configurable research defaults**),
    KHÔNG phải production defaults hay production SLA. Không áp đặt `1 + K + T + R <= M`
    vì `M` là trần cứng chung cho tổng số logical provider calls trong một lượt.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    max_rewrite_retries: StrictNonNegInt
    max_transient_retries: StrictNonNegInt
    max_replans: StrictNonNegInt
    max_logical_calls: StrictPositiveInt
    compute_deadline_sec: StrictPositiveFloat
    hard_wall_clock_deadline_sec: StrictPositiveFloat
    fallback_verification_reserve_sec: StrictNonNegFloat = DEFAULT_FALLBACK_VERIFICATION_RESERVE_SEC
    min_call_timeout_sec: StrictPositiveFloat = DEFAULT_MIN_CALL_TIMEOUT_SEC

    @model_validator(mode="after")
    def validate_deadline_invariants(self) -> TurnBudgetConfig:
        """Bảo đảm tính nhất quán giữa dual deadlines, reserve fallback và timeout tối thiểu."""
        if self.compute_deadline_sec > self.hard_wall_clock_deadline_sec:
            raise ValueError(
                f"compute_deadline_sec ({self.compute_deadline_sec}) không được vượt quá "
                f"hard_wall_clock_deadline_sec ({self.hard_wall_clock_deadline_sec})."
            )
        if self.fallback_verification_reserve_sec + self.min_call_timeout_sec >= self.compute_deadline_sec:
            raise ValueError(
                "fallback_verification_reserve_sec + min_call_timeout_sec bắt buộc phải nhỏ hơn "
                "nghiêm ngặt compute_deadline_sec để còn thời gian cho ít nhất một lần gọi provider."
            )
        return self

    def effective_max_replans(self, policy: ReplanFlexibilityPolicy) -> int:
        """Trả về `effective_R = min(self.max_replans, policy.max_replans_per_turn)`."""
        return policy.effective_max_replans(self.max_replans)

    def validated_update(self, **changes: Any) -> TurnBudgetConfig:
        """Tạo bản sao `TurnBudgetConfig` mới đã tái kiểm định toàn vẹn."""
        return _validated_model_update(self, **changes)

    @classmethod
    def b1_offline(cls) -> TurnBudgetConfig:
        """Trả về preset nghiên cứu B1 (offline Tier 1 fail-closed: K=0, T=0, R=0, M=1)."""
        return cls(
            max_rewrite_retries=0,
            max_transient_retries=0,
            max_replans=0,
            max_logical_calls=1,
            compute_deadline_sec=15.0,
            hard_wall_clock_deadline_sec=25.0,
        )

    @classmethod
    def c1_research_default(cls) -> TurnBudgetConfig:
        """Trả về configurable research default C1 (K=1, T=1, R=2, M=4, 15s/45s)."""
        return cls(
            max_rewrite_retries=1,
            max_transient_retries=1,
            max_replans=2,
            max_logical_calls=4,
            compute_deadline_sec=15.0,
            hard_wall_clock_deadline_sec=45.0,
        )

    @classmethod
    def c2_research_default(cls) -> TurnBudgetConfig:
        """Trả về configurable research default C2 (K=2, T=1, R=2, M=5, 20s/60s)."""
        return cls(
            max_rewrite_retries=2,
            max_transient_retries=1,
            max_replans=2,
            max_logical_calls=5,
            compute_deadline_sec=20.0,
            hard_wall_clock_deadline_sec=60.0,
        )

    @classmethod
    def c1_ablation_research_default(cls) -> TurnBudgetConfig:
        """Trả về configurable research default C1_ablation (OD-E04-01: K=1, T=1, R=2, M=5, 20s/60s)."""
        return cls(
            max_rewrite_retries=1,
            max_transient_retries=1,
            max_replans=2,
            max_logical_calls=5,
            compute_deadline_sec=20.0,
            hard_wall_clock_deadline_sec=60.0,
        )


class TurnBudgetState(BaseModel):
    """Snapshot bất biến theo dõi mức tiêu thụ ngân sách trong một lượt (`T02` DTO & validators).

    Lưu ý ranh giới contract:
    - Model này kiểm định các bất biến nội bộ theo `config` (`K`, `T`, `R`, `M`).
    - Trần `effective_R = min(config.max_replans, merchant_policy.max_replans_per_turn)` được kiểm tra
      khi gắn với policy qua `validate_against_policy()` hoặc tại lớp bao ngoài `AgentState`,
      tránh nhân bản `ReplanFlexibilityPolicy` thành hai nguồn sự thật dễ mâu thuẫn.
    - Trạng thái `logical_calls_used == config.max_logical_calls` (Valid Last Call) hoàn toàn hợp lệ.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    config: TurnBudgetConfig
    initial_draft_calls: StrictNonNegInt = 0
    replan_draft_calls: StrictNonNegInt = 0
    rewrite_retries_used: StrictNonNegInt = 0
    transient_retries_used: StrictNonNegInt = 0
    replans_used: StrictNonNegInt = 0
    logical_calls_used: StrictNonNegInt = 0

    @property
    def max_rewrite_retries(self) -> int:
        """Ngân sách rewrite tối đa `K` từ cấu hình gắn kèm."""
        return self.config.max_rewrite_retries

    @property
    def max_transient_retries(self) -> int:
        """Ngân sách transient retry tối đa `T` từ cấu hình gắn kèm."""
        return self.config.max_transient_retries

    @property
    def max_replans(self) -> int:
        """Ngân sách tactical replan cấp hệ thống `R` từ cấu hình gắn kèm."""
        return self.config.max_replans

    @property
    def max_logical_calls(self) -> int:
        """Trần tổng logical provider calls `M` từ cấu hình gắn kèm."""
        return self.config.max_logical_calls

    @property
    def compute_deadline_sec(self) -> float:
        """Ngưỡng compute deadline (giây, trừ pacing) từ cấu hình gắn kèm."""
        return self.config.compute_deadline_sec

    @property
    def hard_wall_clock_deadline_sec(self) -> float:
        """Ngưỡng wall-clock deadline cứng (giây) từ cấu hình gắn kèm."""
        return self.config.hard_wall_clock_deadline_sec

    @property
    def fallback_verification_reserve_sec(self) -> float:
        """Quỹ thời gian dự phòng xác minh fallback (giây)."""
        return self.config.fallback_verification_reserve_sec

    @property
    def min_call_timeout_sec(self) -> float:
        """Timeout tối thiểu cho mỗi lần gọi provider (giây)."""
        return self.config.min_call_timeout_sec

    @property
    def remaining_logical_calls(self) -> int:
        """Số logical calls còn lại trước khi chạm trần `M`."""
        return self.config.max_logical_calls - self.logical_calls_used

    @property
    def is_logical_call_budget_exhausted(self) -> bool:
        """Trả về `True` khi `logical_calls_used == max_logical_calls` (Valid Last Call boundary)."""
        return self.logical_calls_used >= self.config.max_logical_calls

    @model_validator(mode="after")
    def validate_budget_state_invariants(self) -> TurnBudgetState:
        """Kiểm định đồng thời mọi bất biến cộng dồn và giới hạn từng bộ đếm."""
        if self.initial_draft_calls > 1:
            raise ValueError(
                f"initial_draft_calls không được vượt quá 1, nhận được {self.initial_draft_calls}."
            )
        if self.rewrite_retries_used > self.config.max_rewrite_retries:
            raise ValueError(
                f"rewrite_retries_used ({self.rewrite_retries_used}) vượt quá "
                f"max_rewrite_retries ({self.config.max_rewrite_retries})."
            )
        if self.transient_retries_used > self.config.max_transient_retries:
            raise ValueError(
                f"transient_retries_used ({self.transient_retries_used}) vượt quá "
                f"max_transient_retries ({self.config.max_transient_retries})."
            )
        if self.replans_used > self.config.max_replans:
            raise ValueError(
                f"replans_used ({self.replans_used}) vượt quá max_replans ({self.config.max_replans})."
            )
        if self.replan_draft_calls > self.replans_used:
            raise ValueError(
                f"replan_draft_calls ({self.replan_draft_calls}) không được vượt quá "
                f"replans_used ({self.replans_used})."
            )

        expected_total = (
            self.initial_draft_calls
            + self.replan_draft_calls
            + self.rewrite_retries_used
            + self.transient_retries_used
        )
        if self.logical_calls_used != expected_total:
            raise ValueError(
                f"logical_calls_used ({self.logical_calls_used}) phải bằng tổng "
                f"initial_draft_calls + replan_draft_calls + rewrite_retries_used + transient_retries_used "
                f"({expected_total})."
            )
        if self.logical_calls_used > self.config.max_logical_calls:
            raise ValueError(
                f"logical_calls_used ({self.logical_calls_used}) vượt quá "
                f"max_logical_calls ({self.config.max_logical_calls})."
            )
        return self

    def effective_max_replans(self, policy: ReplanFlexibilityPolicy) -> int:
        """Tính `effective_R = min(self.config.max_replans, policy.max_replans_per_turn)`."""
        return self.config.effective_max_replans(policy)

    def validate_against_policy(self, policy: ReplanFlexibilityPolicy) -> None:
        """Kiểm tra `replans_used <= effective_R` theo `StoryPlan.replan_policy`."""
        effective_r = self.effective_max_replans(policy)
        if self.replans_used > effective_r:
            raise ValueError(
                f"replans_used ({self.replans_used}) vượt quá effective_R ({effective_r}) "
                "do StoryPlan.replan_policy giới hạn."
            )

    def validated_update(self, **changes: Any) -> TurnBudgetState:
        """Tạo bản sao `TurnBudgetState` mới có tái kiểm định toàn vẹn."""
        return _validated_model_update(self, **changes)


class PlannerBudgetConfig(BaseModel):
    """Cấu hình ngân sách cho `StoryPlanner` trước phiên live (`OD-E04-03` research defaults)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    max_planner_logical_calls: StrictPositiveInt = DEFAULT_PLANNER_MAX_LOGICAL_CALLS
    max_planner_rewrite_retries: StrictNonNegInt = DEFAULT_PLANNER_MAX_REWRITE_RETRIES
    max_planner_transient_retries: StrictNonNegInt = DEFAULT_PLANNER_MAX_TRANSIENT_RETRIES
    planner_compute_deadline_sec: StrictPositiveFloat = DEFAULT_PLANNER_COMPUTE_DEADLINE_SEC
    planner_wall_clock_deadline_sec: StrictPositiveFloat = DEFAULT_PLANNER_WALL_CLOCK_DEADLINE_SEC

    @model_validator(mode="after")
    def validate_planner_budget_invariants(self) -> PlannerBudgetConfig:
        """Kiểm định mối quan hệ ngân sách gọi planner và dual deadlines của planner."""
        required_calls = (
            1 + self.max_planner_rewrite_retries + self.max_planner_transient_retries
        )
        if required_calls > self.max_planner_logical_calls:
            raise ValueError(
                f"1 + max_planner_rewrite_retries + max_planner_transient_retries ({required_calls}) "
                f"không được vượt quá max_planner_logical_calls ({self.max_planner_logical_calls})."
            )
        if self.planner_compute_deadline_sec > self.planner_wall_clock_deadline_sec:
            raise ValueError(
                f"planner_compute_deadline_sec ({self.planner_compute_deadline_sec}) không được vượt quá "
                f"planner_wall_clock_deadline_sec ({self.planner_wall_clock_deadline_sec})."
            )
        return self

    def validated_update(self, **changes: Any) -> PlannerBudgetConfig:
        """Tạo bản sao `PlannerBudgetConfig` mới đã qua kiểm định đầy đủ."""
        return _validated_model_update(self, **changes)


class SessionAbortThresholds(BaseModel):
    """Ngưỡng tách biệt abort do logic vs abort do hạ tầng ở cấp phiên (configurable research defaults)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    max_consecutive_logic_aborts: StrictPositiveInt = DEFAULT_MAX_CONSECUTIVE_LOGIC_ABORTS
    max_consecutive_infra_aborts: StrictPositiveInt = DEFAULT_MAX_CONSECUTIVE_INFRA_ABORTS
    max_total_session_aborts: StrictPositiveInt = DEFAULT_MAX_TOTAL_SESSION_ABORTS

    @model_validator(mode="after")
    def validate_abort_thresholds(self) -> SessionAbortThresholds:
        """Đảm bảo trần tổng abort phiên không nhỏ hơn trần liên tiếp của từng loại."""
        min_required = max(self.max_consecutive_logic_aborts, self.max_consecutive_infra_aborts)
        if self.max_total_session_aborts < min_required:
            raise ValueError(
                f"max_total_session_aborts ({self.max_total_session_aborts}) phải >= "
                f"max(consecutive_logic, consecutive_infra) ({min_required})."
            )
        return self


# ---------------------------------------------------------------------------
# Blocked Topic Contracts (6D BlockKey + Snapshot + Delta)
# ---------------------------------------------------------------------------


class BlockKey(BaseModel):
    """Khóa định danh tổ hợp 6 chiều bảo đảm cô lập tuyệt đối giữa tenant/session/plan/SKU/revision/topic."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    tenant_id: NonBlankStr
    session_id: NonBlankStr
    plan_id: NonBlankStr
    sku_id: NonBlankStr
    plan_revision: StrictPositiveInt
    topic_id: NonBlankStr

    def as_scope_tuple(self) -> tuple[str, str, str, str, int, str]:
        """Trả về bộ 6 chiều bất biến phục vụ so sánh/lập chỉ mục xác định."""
        return (
            self.tenant_id,
            self.session_id,
            self.plan_id,
            self.sku_id,
            self.plan_revision,
            self.topic_id,
        )


class BlockedTopicEntry(BaseModel):
    """Bản ghi bất biến mô tả một chủ đề đang bị chặn và siêu dữ liệu revalidation (`§3.8`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    block_key: BlockKey
    evidence_knowledge_version: Optional[StrictPositiveInt] = None
    ocop_version: Optional[StrictPositiveInt] = None
    rights_version: Optional[StrictPositiveInt] = None
    reason: TopicBlockReason
    scope: TopicBlockScope
    blocked_at_turn_index: StrictNonNegInt
    blocking_played_turn_indices: tuple[StrictNonNegInt, ...] = ()
    cooldown_until_turn_index: Optional[StrictNonNegInt] = None
    blocking_turn_ids: tuple[NonBlankStr, ...] = ()
    details: NonBlankStr
    is_mandatory: StrictBool

    @model_validator(mode="after")
    def validate_entry_invariants(self) -> BlockedTopicEntry:
        """Kiểm định quan hệ reason-scope, version freshness và tính nhất quán chỉ số lượt."""
        expected_scope = _REASON_TO_REQUIRED_SCOPE[self.reason]
        if self.scope != expected_scope:
            raise ValueError(
                f"TopicBlockReason.{self.reason.value} bắt buộc dùng scope={expected_scope.value}, "
                f"nhận được scope={self.scope.value}."
            )

        if self.scope == TopicBlockScope.VERSION_BOUNDED:
            if (
                self.evidence_knowledge_version is None
                and self.ocop_version is None
                and self.rights_version is None
            ):
                raise ValueError(
                    "BlockedTopicEntry với scope=VERSION_BOUNDED bắt buộc phải có ít nhất một "
                    "version (evidence_knowledge_version, ocop_version hoặc rights_version)."
                )

        if (
            self.cooldown_until_turn_index is not None
            and self.cooldown_until_turn_index < self.blocked_at_turn_index
        ):
            raise ValueError(
                f"cooldown_until_turn_index ({self.cooldown_until_turn_index}) không được nhỏ hơn "
                f"blocked_at_turn_index ({self.blocked_at_turn_index})."
            )

        if len(set(self.blocking_played_turn_indices)) != len(self.blocking_played_turn_indices):
            raise ValueError("blocking_played_turn_indices không được chứa chỉ số trùng lặp.")

        for played_idx in self.blocking_played_turn_indices:
            if played_idx > self.blocked_at_turn_index:
                raise ValueError(
                    f"blocking_played_turn_indices chứa chỉ số ({played_idx}) lớn hơn "
                    f"blocked_at_turn_index ({self.blocked_at_turn_index})."
                )

        if len(set(self.blocking_turn_ids)) != len(self.blocking_turn_ids):
            raise ValueError("blocking_turn_ids không được chứa turn_id trùng lặp.")

        return self


class BlockedTopicRegistrySnapshot(BaseModel):
    """Ảnh chụp bất biến danh sách chủ đề bị chặn trong một phạm vi `(tenant_id, session_id, plan_id)`."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    contract_version: ContractVersion = CONTRACT_VERSION
    tenant_id: NonBlankStr
    session_id: NonBlankStr
    plan_id: NonBlankStr
    plan_revision: Optional[StrictPositiveInt] = None
    entries: tuple[BlockedTopicEntry, ...] = ()

    @model_validator(mode="after")
    def validate_snapshot_scope_and_uniqueness(self) -> BlockedTopicRegistrySnapshot:
        """Từ chối `BlockKey` trùng lặp và từ chối entry lệch scope với snapshot bao ngoài."""
        seen_keys: set[BlockKey] = set()
        for entry in self.entries:
            key = entry.block_key
            if key in seen_keys:
                raise ValueError(
                    f"BlockedTopicRegistrySnapshot chứa BlockKey trùng lặp cho topic '{key.topic_id}'."
                )
            seen_keys.add(key)

            if (
                key.tenant_id != self.tenant_id
                or key.session_id != self.session_id
                or key.plan_id != self.plan_id
            ):
                raise ValueError(
                    "BlockedTopicEntry có (tenant_id, session_id, plan_id) không khớp với "
                    "BlockedTopicRegistrySnapshot."
                )
            if self.plan_revision is not None and key.plan_revision != self.plan_revision:
                raise ValueError(
                    f"BlockedTopicEntry có plan_revision={key.plan_revision} không khớp với "
                    f"snapshot.plan_revision={self.plan_revision}."
                )
        return self

    def entries_by_key(self) -> MappingProxyType[BlockKey, BlockedTopicEntry]:
        """Trả về khung nhìn chỉ đọc (`MappingProxyType`) từ `BlockKey` sang `BlockedTopicEntry`."""
        return MappingProxyType({entry.block_key: entry for entry in self.entries})

    def active_blocked_ids(
        self,
        *,
        tenant_id: str,
        session_id: str,
        plan_id: str,
        sku_id: str,
        plan_revision: int,
    ) -> frozenset[str]:
        """Truy vấn chỉ-đọc các `topic_id` bị chặn khớp chính xác đủ 5 chiều ngữ cảnh còn lại."""
        return frozenset(
            entry.block_key.topic_id
            for entry in self.entries
            if entry.block_key.tenant_id == tenant_id
            and entry.block_key.session_id == session_id
            and entry.block_key.plan_id == plan_id
            and entry.block_key.sku_id == sku_id
            and entry.block_key.plan_revision == plan_revision
        )


class BlockedTopicDelta(BaseModel):
    """Chênh lệch bất biến các chủ đề mới bị chặn hoặc được gỡ chặn trong phạm vi một lượt."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    contract_version: ContractVersion = CONTRACT_VERSION
    tenant_id: NonBlankStr
    session_id: NonBlankStr
    plan_id: NonBlankStr
    plan_revision: Optional[StrictPositiveInt] = None
    added_entries: tuple[BlockedTopicEntry, ...] = ()
    unblocked_keys: tuple[BlockKey, ...] = ()

    @model_validator(mode="after")
    def validate_delta_consistency(self) -> BlockedTopicDelta:
        """Ngăn trùng lặp khóa, xung đột vừa block vừa unblock cùng khóa và rò rỉ scope."""
        added_keys: set[BlockKey] = set()
        for entry in self.added_entries:
            key = entry.block_key
            if key in added_keys:
                raise ValueError(
                    f"BlockedTopicDelta.added_entries chứa BlockKey trùng lặp cho topic '{key.topic_id}'."
                )
            self._validate_key_scope(key, field_name="added_entries")
            added_keys.add(key)

        unblocked_set: set[BlockKey] = set()
        for key in self.unblocked_keys:
            if key in unblocked_set:
                raise ValueError(
                    f"BlockedTopicDelta.unblocked_keys chứa BlockKey trùng lặp cho topic '{key.topic_id}'."
                )
            self._validate_key_scope(key, field_name="unblocked_keys")
            unblocked_set.add(key)

        overlap = added_keys & unblocked_set
        if overlap:
            raise ValueError(
                "BlockedTopicDelta không được vừa thêm vừa gỡ chặn cùng một BlockKey trong một delta."
            )
        return self

    def _validate_key_scope(self, key: BlockKey, *, field_name: str) -> None:
        if (
            key.tenant_id != self.tenant_id
            or key.session_id != self.session_id
            or key.plan_id != self.plan_id
        ):
            raise ValueError(
                f"BlockedTopicDelta.{field_name} chứa BlockKey lệch (tenant_id, session_id, plan_id)."
            )
        if self.plan_revision is not None and key.plan_revision != self.plan_revision:
            raise ValueError(
                f"BlockedTopicDelta.{field_name} chứa plan_revision={key.plan_revision} "
                f"không khớp với delta.plan_revision={self.plan_revision}."
            )


# ---------------------------------------------------------------------------
# Conflict & Qualifier Contracts
# ---------------------------------------------------------------------------


class EvidenceConflictFinding(BaseModel):
    """Một phát hiện mâu thuẫn dữ liệu cụ thể gắn đầy đủ provenance và scope (`§3.8`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    contract_version: ContractVersion = CONTRACT_VERSION
    finding_id: NonBlankStr
    tenant_id: NonBlankStr
    session_id: NonBlankStr
    plan_id: NonBlankStr
    sku_id: NonBlankStr
    topic_id: OptionalNonBlankStr = None
    group: EvidenceConflictGroup
    severity: ConflictSeverity
    status: ConflictStatus
    source_a: NonBlankStr
    source_b: NonBlankStr
    normalized_a: NonBlankStr
    normalized_b: NonBlankStr
    explanation: NonBlankStr

    @model_validator(mode="after")
    def validate_finding_severity_scope(self) -> EvidenceConflictFinding:
        """Kiểm định tính nhất quán giữa `severity` và `topic_id`."""
        if self.severity == ConflictSeverity.TOPIC_LEVEL and self.topic_id is None:
            raise ValueError(
                "EvidenceConflictFinding ở mức TOPIC_LEVEL bắt buộc phải chỉ rõ topic_id."
            )
        return self


class EvidenceConflictReport(BaseModel):
    """Báo cáo tổng hợp kết quả kiểm tra mâu thuẫn bằng chứng trên một SKU/topic (`§3.8`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    contract_version: ContractVersion = CONTRACT_VERSION
    report_id: NonBlankStr
    tenant_id: NonBlankStr
    session_id: NonBlankStr
    plan_id: NonBlankStr
    sku_id: NonBlankStr
    topic_id: OptionalNonBlankStr = None
    overall_status: ConflictStatus
    findings: tuple[EvidenceConflictFinding, ...] = ()
    checked_at: StrictAwareDatetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    @model_validator(mode="after")
    def validate_report_consistency(self) -> EvidenceConflictReport:
        """Bảo đảm tính duy nhất của `finding_id`, đồng nhất scope và tổng hợp `overall_status`."""
        seen_ids: set[str] = set()
        statuses: set[ConflictStatus] = set()
        for finding in self.findings:
            if finding.finding_id in seen_ids:
                raise ValueError(
                    f"EvidenceConflictReport chứa finding_id trùng lặp: '{finding.finding_id}'."
                )
            seen_ids.add(finding.finding_id)

            if (
                finding.tenant_id != self.tenant_id
                or finding.session_id != self.session_id
                or finding.plan_id != self.plan_id
                or finding.sku_id != self.sku_id
            ):
                raise ValueError(
                    "EvidenceConflictFinding không khớp (tenant_id, session_id, plan_id, sku_id) với report."
                )
            if self.topic_id is not None and finding.topic_id is not None and finding.topic_id != self.topic_id:
                raise ValueError(
                    f"EvidenceConflictFinding.topic_id='{finding.topic_id}' không khớp với report.topic_id='{self.topic_id}'."
                )
            statuses.add(finding.status)

        if ConflictStatus.CONFIRMED_CONFLICT in statuses:
            expected_status = ConflictStatus.CONFIRMED_CONFLICT
        elif ConflictStatus.UNCERTAIN_AMBIGUOUS in statuses:
            expected_status = ConflictStatus.UNCERTAIN_AMBIGUOUS
        else:
            expected_status = ConflictStatus.NO_CONFLICT

        if self.overall_status != expected_status:
            raise ValueError(
                f"EvidenceConflictReport.overall_status='{self.overall_status.value}' mâu thuẫn với "
                f"tập findings (kỳ vọng '{expected_status.value}')."
            )
        return self


class QualifierCheckResult(BaseModel):
    """Kết quả kiểm định bảo toàn điều kiện định tính/an toàn của ứng viên (`§3.8`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    passed: StrictBool
    status: QualifierCheckStatus
    missing_or_violated: tuple[NonBlankStr, ...] = ()
    category_items: tuple[tuple[QualifierCategory, NonBlankStr], ...] = ()
    uncertain_notes: tuple[NonBlankStr, ...] = ()

    @model_validator(mode="after")
    def validate_qualifier_consistency(self) -> QualifierCheckResult:
        """Ngăn trạng thái `FAIL` hoặc `UNCERTAIN` nhưng lại đánh dấu `passed=True`."""
        if self.status == QualifierCheckStatus.PASS:
            if not self.passed:
                raise ValueError("QualifierCheckResult với status=PASS bắt buộc phải có passed=True.")
            if self.missing_or_violated or self.uncertain_notes:
                raise ValueError(
                    "QualifierCheckResult với status=PASS không được chứa missing_or_violated hoặc uncertain_notes."
                )
        elif self.status == QualifierCheckStatus.FAIL:
            if self.passed:
                raise ValueError("QualifierCheckResult với status=FAIL tuyệt đối không được đặt passed=True.")
            if not self.missing_or_violated and not self.category_items:
                raise ValueError(
                    "QualifierCheckResult với status=FAIL phải ghi rõ missing_or_violated hoặc category_items."
                )
        elif self.status == QualifierCheckStatus.UNCERTAIN:
            if self.passed:
                raise ValueError(
                    "QualifierCheckResult với status=UNCERTAIN (fail-closed) tuyệt đối không được đặt passed=True."
                )
            if not self.uncertain_notes:
                raise ValueError(
                    "QualifierCheckResult với status=UNCERTAIN phải ghi rõ uncertain_notes."
                )
        return self


# ---------------------------------------------------------------------------
# Advisory, Degradation & Verification Provenance Contracts
# ---------------------------------------------------------------------------


class StoryReplanProposal(BaseModel):
    """Đề xuất chỉnh sửa kế hoạch cấp cố vấn L2 (`RESEARCH_MOCK_CONTRACT`, cấm tự kích hoạt).

    Bất biến I-E04-05 & I-E04-11:
    - `approval_status` chỉ có thể là `DRAFT` hoặc `REVIEW_REQUIRED`.
    - `auto_activate_permitted` luôn là boolean `False` thuần túy (`StrictFalse`).
    """

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    contract_version: ContractVersion = CONTRACT_VERSION
    contract_maturity: ContractMaturity = RESEARCH_MOCK_CONTRACT_MATURITY
    proposal_id: NonBlankStr
    proposal_signature: Sha256HexStr
    tenant_id: NonBlankStr
    session_id: NonBlankStr
    plan_id: NonBlankStr
    base_plan_revision: StrictPositiveInt
    active_sku_id: NonBlankStr
    replan_tier: Literal[ReplanTier.ADVISORY_PLAN_REVISION_PROPOSAL] = (
        ReplanTier.ADVISORY_PLAN_REVISION_PROPOSAL
    )
    approval_status: AdvisoryApprovalStatus = "REVIEW_REQUIRED"
    auto_activate_permitted: StrictFalse = False
    affected_mandatory_topic_ids: tuple[NonBlankStr, ...] = ()
    blocking_reason_items: tuple[tuple[NonBlankStr, TopicBlockReason], ...] = ()
    conflict_finding_ids: tuple[NonBlankStr, ...] = ()
    suggested_owner_actions: tuple[NonBlankStr, ...] = ()
    created_at: StrictAwareDatetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    @model_validator(mode="after")
    def validate_proposal_invariants(self) -> StoryReplanProposal:
        """Kiểm tra tính duy nhất của định danh và bảo đảm đề xuất có nội dung giải thích."""
        if len(set(self.affected_mandatory_topic_ids)) != len(self.affected_mandatory_topic_ids):
            raise ValueError("affected_mandatory_topic_ids không được chứa topic_id trùng lặp.")
        blocking_topics = [topic_id for topic_id, _ in self.blocking_reason_items]
        if len(set(blocking_topics)) != len(blocking_topics):
            raise ValueError("blocking_reason_items không được chứa topic_id trùng lặp.")
        if len(set(self.conflict_finding_ids)) != len(self.conflict_finding_ids):
            raise ValueError("conflict_finding_ids không được chứa finding_id trùng lặp.")
        if not (
            self.affected_mandatory_topic_ids
            or self.blocking_reason_items
            or self.conflict_finding_ids
            or self.suggested_owner_actions
        ):
            raise ValueError(
                "StoryReplanProposal phải có ít nhất một lý do, chủ đề ảnh hưởng, conflict finding hoặc hành động gợi ý."
            )
        return self

    def blocking_reasons_mapping(self) -> MappingProxyType[str, TopicBlockReason]:
        """Trả về khung nhìn chỉ đọc (`MappingProxyType`) từ `topic_id` sang `TopicBlockReason`."""
        return MappingProxyType(dict(self.blocking_reason_items))


class DegradationSignal(BaseModel):
    """Tín hiệu suy giảm/phục hồi cấp nghiên cứu gửi P08/P10 (`RESEARCH_MOCK_CONTRACT`, không mang quyền ra lệnh)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    contract_version: ContractVersion = CONTRACT_VERSION
    contract_maturity: ContractMaturity = RESEARCH_MOCK_CONTRACT_MATURITY
    signal_id: NonBlankStr
    tenant_id: NonBlankStr
    plan_id: NonBlankStr
    turn_id: NonBlankStr
    session_id: NonBlankStr
    active_sku_id: NonBlankStr
    degradation_type: DegradationType
    is_infra_fault: StrictBool
    is_authoritative_command: StrictFalse = False
    suppressed_duplicate_proposal: StrictBool = False
    existing_proposal_id: OptionalNonBlankStr = None
    recommended_action: NonBlankStr
    details: NonBlankStr
    created_at: StrictAwareDatetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    @model_validator(mode="after")
    def validate_signal_invariants(self) -> DegradationSignal:
        """Kiểm định tính nhất quán chống lặp L2 và phân loại lỗi hạ tầng vs logic."""
        if self.suppressed_duplicate_proposal and self.existing_proposal_id is None:
            raise ValueError(
                "Khi suppressed_duplicate_proposal=True, bắt buộc phải cung cấp existing_proposal_id."
            )
        if (
            self.degradation_type
            in {DegradationType.INFRA_SAFE_ABORT, DegradationType.TRANSIENT_RECOVERED}
            and not self.is_infra_fault
        ):
            raise ValueError(
                f"DegradationType.{self.degradation_type.value} bắt buộc phải đặt is_infra_fault=True."
            )
        if self.degradation_type == DegradationType.LOGIC_SAFE_ABORT and self.is_infra_fault:
            raise ValueError(
                "DegradationType.LOGIC_SAFE_ABORT bắt buộc phải đặt is_infra_fault=False."
            )
        return self


class SnapshotVersions(BaseModel):
    """Bộ ba phiên bản tri thức/OCOP/quyền bất biến tại thời điểm kiểm chứng (nguồn chân lý duy nhất)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    knowledge_version: StrictPositiveInt
    ocop_version: StrictPositiveInt
    rights_version: StrictPositiveInt


class VerificationProvenanceRecord(BaseModel):
    """DTO truy vết trọn chuỗi kiểm chứng phục vụ cổng `SHG-12` (`T06`/`T09`).

    Lưu ý bất biến: Sự tồn tại của DTO này KHÔNG tự cấp trạng thái `VERIFIED` cho ứng viên
    và KHÔNG thay thế phán quyết thực tế từ `P05KnowledgeAdapter` hay `PlaybackCompleted` ACK.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    contract_version: ContractVersion = CONTRACT_VERSION
    candidate_id: NonBlankStr
    candidate_content_hash: Sha256HexStr
    tenant_id: NonBlankStr
    session_id: NonBlankStr
    session_epoch: StrictPositiveInt
    plan_id: NonBlankStr
    plan_revision: StrictPositiveInt
    sku_id: NonBlankStr
    snapshot_versions: SnapshotVersions
    guardrail_decision_ids: tuple[NonBlankStr, ...] = ()
    p05_gate_decision_id: OptionalNonBlankStr = None
    pre_commit_reverification_id: OptionalNonBlankStr = None
    dispatch_event_id: OptionalNonBlankStr = None
    playback_ack_event_id: OptionalNonBlankStr = None

    @property
    def knowledge_version(self) -> int:
        """Truy cập chỉ-đọc `knowledge_version` từ `snapshot_versions` (tránh trùng nguồn dữ liệu)."""
        return self.snapshot_versions.knowledge_version

    @property
    def ocop_version(self) -> int:
        """Truy cập chỉ-đọc `ocop_version` từ `snapshot_versions`."""
        return self.snapshot_versions.ocop_version

    @property
    def rights_version(self) -> int:
        """Truy cập chỉ-đọc `rights_version` từ `snapshot_versions`."""
        return self.snapshot_versions.rights_version

    @property
    def has_p05_decision(self) -> bool:
        """Cho biết bản ghi có gắn mã quyết định P05 hay chưa (không suy diễn thành đã phát)."""
        return self.p05_gate_decision_id is not None

    @property
    def has_complete_provenance_chain(self) -> bool:
        """Kiểm tra bản ghi có đủ mọi mắt xích ID từ guardrail/P05 tới dispatch và ACK hay chưa."""
        return (
            bool(self.guardrail_decision_ids)
            and self.p05_gate_decision_id is not None
            and self.pre_commit_reverification_id is not None
            and self.dispatch_event_id is not None
            and self.playback_ack_event_id is not None
        )

    @model_validator(mode="after")
    def validate_provenance_lifecycle(self) -> VerificationProvenanceRecord:
        """Từ chối chuỗi ID nhảy cóc bất hợp lý (ví dụ có ACK hoặc dispatch nhưng thiếu P05)."""
        if len(set(self.guardrail_decision_ids)) != len(self.guardrail_decision_ids):
            raise ValueError("guardrail_decision_ids không được chứa mã quyết định trùng lặp.")
        if self.pre_commit_reverification_id is not None and self.p05_gate_decision_id is None:
            raise ValueError(
                "pre_commit_reverification_id không thể tồn tại khi thiếu p05_gate_decision_id."
            )
        if self.dispatch_event_id is not None:
            if self.p05_gate_decision_id is None or self.pre_commit_reverification_id is None:
                raise ValueError(
                    "dispatch_event_id bắt buộc phải đi kèm p05_gate_decision_id và pre_commit_reverification_id."
                )
        if self.playback_ack_event_id is not None:
            if (
                self.dispatch_event_id is None
                or self.p05_gate_decision_id is None
                or self.pre_commit_reverification_id is None
            ):
                raise ValueError(
                    "playback_ack_event_id bắt buộc phải đi kèm p05_gate_decision_id, "
                    "pre_commit_reverification_id và dispatch_event_id."
                )
        return self


class PartialMeasuredTokens(BaseModel):
    """Metadata chẩn đoán trung thực số token đo được một phần khi phiên có call `UNAVAILABLE` (`§10.1`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    measured_calls_count: StrictNonNegInt
    unavailable_calls_count: StrictNonNegInt
    partial_input_tokens: Optional[StrictNonNegInt] = None
    partial_output_tokens: Optional[StrictNonNegInt] = None
    partial_thinking_tokens: Optional[StrictNonNegInt] = None
    thinking_tokens_missing_count: StrictNonNegInt = 0

    @model_validator(mode="after")
    def validate_partial_token_invariants(self) -> PartialMeasuredTokens:
        """Bảo toàn tính trung thực của token đo một phần và cấm ép `thinking_tokens=None` thành `0`."""
        total_calls = self.measured_calls_count + self.unavailable_calls_count
        if self.thinking_tokens_missing_count > total_calls:
            raise ValueError(
                f"thinking_tokens_missing_count ({self.thinking_tokens_missing_count}) không được vượt quá "
                f"tổng số cuộc gọi ({total_calls})."
            )
        if self.measured_calls_count == 0:
            if (
                self.partial_input_tokens is not None
                or self.partial_output_tokens is not None
                or self.partial_thinking_tokens is not None
            ):
                raise ValueError(
                    "Khi measured_calls_count == 0, toàn bộ partial_*_tokens bắt buộc phải là None."
                )
        else:
            if self.partial_input_tokens is None or self.partial_output_tokens is None:
                raise ValueError(
                    "Khi measured_calls_count > 0, phải cung cấp partial_input_tokens và partial_output_tokens."
                )
            if self.thinking_tokens_missing_count == total_calls and self.partial_thinking_tokens is not None:
                raise ValueError(
                    "Khi mọi cuộc gọi đều thiếu thinking_tokens, partial_thinking_tokens bắt buộc phải là None."
                )
        return self


__all__ = [
    "AdvisoryApprovalStatus",
    "BlockKey",
    "BlockedTopicDelta",
    "BlockedTopicEntry",
    "BlockedTopicRegistrySnapshot",
    "CallRole",
    "ConflictSeverity",
    "ConflictStatus",
    "DEFAULT_FALLBACK_VERIFICATION_RESERVE_SEC",
    "DEFAULT_MAX_CONSECUTIVE_INFRA_ABORTS",
    "DEFAULT_MAX_CONSECUTIVE_LOGIC_ABORTS",
    "DEFAULT_MAX_TOTAL_SESSION_ABORTS",
    "DEFAULT_MIN_CALL_TIMEOUT_SEC",
    "DEFAULT_PLANNER_COMPUTE_DEADLINE_SEC",
    "DEFAULT_PLANNER_MAX_LOGICAL_CALLS",
    "DEFAULT_PLANNER_MAX_REWRITE_RETRIES",
    "DEFAULT_PLANNER_MAX_TRANSIENT_RETRIES",
    "DEFAULT_PLANNER_WALL_CLOCK_DEADLINE_SEC",
    "DegradationSignal",
    "DegradationType",
    "EvidenceConflictFinding",
    "EvidenceConflictGroup",
    "EvidenceConflictReport",
    "PartialMeasuredTokens",
    "PlannerBudgetConfig",
    "QualifierCategory",
    "QualifierCheckResult",
    "QualifierCheckStatus",
    "ReplanFlexibilityPolicy",
    "ReplanTier",
    "SessionAbortThresholds",
    "SnapshotVersions",
    "StoryReplanProposal",
    "TopicBlockReason",
    "TopicBlockScope",
    "TurnBudgetConfig",
    "TurnBudgetState",
    "VerificationProvenanceRecord",
]
