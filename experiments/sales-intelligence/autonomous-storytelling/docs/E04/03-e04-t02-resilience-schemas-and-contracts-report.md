# Báo cáo Triển khai `E04-T02`: Resilience Schemas, Contracts, Budget State & Backward-Compatible Telemetry

**Nhiệm vụ:** `P06-E04-T02` — Resilience Schemas, Contracts, Budget State & Backward-Compatible Telemetry (`E04-P1`, **SCHEMAS & CONTRACTS ONLY**)  
**Đặc tả Tham chiếu:** [`docs/E04/01-p06-e04-architecture-and-experiment-spec.md`](./01-p06-e04-architecture-and-experiment-spec.md) (`v1.2`) · [`research/decision_log.md`](../../research/decision_log.md) (`DR-P06-018`)  
**Nhánh làm việc:** `research/p06-autonomous-storytelling`  
**`HEAD` (T01 Commit):** `38860fec274afd1c21d9df85399cc4fd8c685d98`  
**Mốc nền `E01` bất biến (`B0` Pin):** Commit `d2b9d1cc76b0d794900247e23951b8327a2e50d7` · Tag `p06-checkpoint-13-e01-final-signoff`  
**Phiên bản hợp đồng:** `p06-mock-v0.1` (`RESEARCH_MOCK_CONTRACT` cho DTO cố vấn/suy giảm)  
**Ngày hoàn thành:** `2026-12-02` · **Trạng thái:** **`E04-T02 READY_FOR_COMMIT`** · **`E04-P1 READY_FOR_FINAL_SIGN_OFF`** *(Tech Lead `APPROVED WITH CONDITIONS` đã kiểm chứng đóng điều kiện tiền commit; chưa triển khai runtime `T03–T10`; chưa chạy Live API; `NOT VALIDATED`)*

---

## 1. Tóm tắt Điều hành (`Executive Summary`)

Nhiệm vụ **`E04-T02`** hoàn thiện tầng hợp đồng dữ liệu bất biến, enum chuẩn hóa, chính sách phân quyền deny-by-default, cấu hình/trạng thái ngân sách có dual deadlines, hợp đồng chặn chủ đề 6 chiều, DTO an toàn/cố vấn/truy vết `SHG-12`, và các trường telemetry cộng thêm tương thích ngược cho `P06-E04`.

Toàn bộ thay đổi được giữ nghiêm ngặt trong ranh giới **Schemas & Contracts Only**:
- **Không** triển khai runtime algorithms của `T03–T10` (`EvidenceConflictDetector`, `ProhibitedTopicGuard`, `QualifierPreservationGuard`, `BlockedTopicRegistry` lifecycle, `TurnBudgetManager`, đồ thị LangGraph `12` nodes, `FaultInjector`, hay instrumentation của `GeminiAPIProvider`).
- **Không** chỉnh sửa `../knowledge-verification/` (`P05`), `P07`/`P08`/`P04`, hay các artifact/fixture/prompt/test lịch sử của `P06-E01`.
- **Kiểm chứng thực tế:** `289/289` tests hồi quy `E01` pass trước và sau triển khai; `109/109` tests mới của `E04-T02` (tổng `398/398` tests) pass 100% ngoại tuyến (`0` external LLM API calls, `0` skipped, `0` xfailed).
- **Rà soát độc lập & Nghiệm thu Tech Lead:** Subagent `code-reviewer` độc lập ghi nhận `0` `BLOCKING`, `2` `MAJOR`, `2` `MINOR`, `2` `NOTE`; `MAJOR-02`, `MINOR-01` và `MINOR-02` đã được khắc phục triệt để trong mã nguồn và kiểm thử lại. Theo quyết định Tech Lead `APPROVED WITH CONDITIONS`, `MAJOR-01` (`story_plan_sha256`) đã được kiểm toán toàn bộ call sites và chốt là **`ACCEPTED DEFERRED RISK`** (bắt buộc xử lý cho `B0` tại `T06`/`T10` và kiểm chứng trước `T11` sign-off; giữ nguyên `replan_policy` trong hash của `B1/C1/C2/C1_ablation` và bất biến artifact `E01`).

---

## 2. Phạm vi Nhiệm vụ & Trạng thái Thực hiện

| Hạng mục | Phạm vi Trong `E04-T02` | Trạng thái | Ghi chú Ranh giới |
|---|---|---|---|
| **T02.1** Pre-flight, Schema Audit & Baseline `E01` | Kiểm tra Git, Python `.venv`, đồ thị import,serialization boundary, chạy baseline `289` tests | **COMPLETED** | `289/289` pass (`75.53s`) |
| **T02.2** Primitives & `10` Enums | Tạo leaf `primitives.py` tránh circular import + `10` Enums theo `§3.8` | **COMPLETED** | Strict bool/NaN/inf/SHA-256/aware-datetime |
| **T02.3** Authorization & Budget Schemas | `ReplanFlexibilityPolicy`, `TurnBudgetConfig/State`, `PlannerBudgetConfig`, `SessionAbortThresholds` + `StoryPlan.replan_policy` | **COMPLETED** | Configurable research defaults (`OD-E04-03`) |
| **T02.4** Blocked Topic Contracts | `BlockKey` 6D, `BlockedTopicEntry`, `BlockedTopicRegistrySnapshot`, `BlockedTopicDelta` + `AgentState` | **COMPLETED** | `AgentState.blocked_topics_snapshot=None` cho `E01` |
| **T02.5** Safety, Advisory & Provenance | `EvidenceConflictFinding/Report`, `QualifierCheckResult`, `StoryReplanProposal`, `DegradationSignal`, `SnapshotVersions`, `VerificationProvenanceRecord` | **COMPLETED** | `StrictFalse`, `DRAFT/REVIEW_REQUIRED`, `SHG-12` DTO |
| **T02.6** Additive Telemetry & Compat | `ProviderTelemetry`, `ProviderCallRecord`, `GraphTraceRecord`, `RunEvidence`, `AgentTurnResult`, `PartialMeasuredTokens` | **COMPLETED** | Mặc định `None`/`UNKNOWN`; không sửa `manifest.py` hay `evidence_collector.py` |
| **T02.7** Tests, Independent Review & Report | `7` file unit (`tests/unit/e04/`) + `1` file contract (`tests/contract/`) + independent review + báo cáo + `docs/README.md` | **COMPLETED** | `398/398` tests pass sau lần sửa cuối |

---

## 3. Kiểm chứng Git Pre-Flight, Commit `T01` & Mốc nền `E01`

Kết quả thực thi các lệnh `git` và kiểm tra môi trường trước khi ghi bất kỳ tệp nào:

- **Nhánh hiện tại:** `research/p06-autonomous-storytelling`
- **`HEAD` trước `T02`:** `38860fec274afd1c21d9df85399cc4fd8c685d98` — commit `docs(p06): finalize E04-T01 architecture and experiment specification` gồm đúng 4 tệp đã phê duyệt của `T01 v1.2`:
  - `docs/E04/01-p06-e04-architecture-and-experiment-spec.md` (`983` dòng)
  - `docs/E04/02-e04-t01-completion-and-tech-lead-review-report.md` (`205` dòng)
  - `docs/README.md`
  - `research/decision_log.md`
- **Tag nền `E01` (`p06-checkpoint-13-e01-final-signoff`):** trỏ đúng commit `d2b9d1cc76b0d794900247e23951b8327a2e50d7` (`E01 decision: CHANGE`, `NOT VALIDATED`, `289` regression tests).
- **Working tree trước phiên:** Sạch (`0` thay đổi chưa commit).
- **Môi trường Python:** `.\.venv\Scripts\python.exe` ở root repo (`Python 3.13.2`, `pytest 9.2.0`), chạy ngoại tuyến hoàn toàn không có cuộc gọi API ngoài nào.

---

## 4. Kiểm toán Schema Hiện hữu & Phát hiện Phụ thuộc (`Dependency Audit`)

Qua rà soát trực tiếp `src/p06/schemas/`, `src/p06/providers/base.py`, `src/p06/evaluation/models.py`, `src/p06/agent/deps.py` và `src/p06/runner/manifest.py`:

1. **Nguy cơ vòng phụ thuộc (`Circular Import`):**
   - `story.py` ban đầu định nghĩa `CONTRACT_VERSION`, `NonBlankStr`, `StrictFalse`, v.v.; `providers/base.py` tự định nghĩa `StrictNonNegFloat` / `StrictPositiveFloat`; còn `resilience.py` cần cả các kiểu vô hướng này đồng thời lại được `story.py` (`StoryPlan.replan_policy`), `state.py` (`AgentState`) và `providers/base.py` (`CallRole`) nhập ngược lại.
   - **Giải pháp:** Tách toàn bộ hằng số hợp đồng, validator và alias vô hướng sang module lá [`primitives.py`](../../src/p06/schemas/primitives.py) (chỉ phụ thuộc stdlib + `pydantic`), đồng thời tái xuất đầy đủ từ `story.py`, `providers/base.py`, `schemas/__init__.py` và `p06/__init__.py` để không làm gãy bất kỳ import cũ nào.
2. **Ràng buộc `ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")`:**
   - Toàn bộ DTO cũ (`StoryPlan`, `AgentState`, `ProviderCallRecord`, `GraphTraceRecord`, `AgentTurnResult`, `RunEvidence`) đều bật `extra="forbid"`. Do đó, mọi mở rộng `E04` bắt buộc là additive optional fields có default an toàn (`None`, `()`, `CallRole.UNKNOWN`, `ReplanFlexibilityPolicy()`).
   - `ProviderTelemetry` ở `E01` chỉ đặt `ConfigDict(extra="forbid", frozen=True)`; ở `T02` đã nâng lên `revalidate_instances="always"` để thống nhất tái kiểm định.
3. **Điểm nhạy cảm tuần tự hóa `story_plan_sha256` (`manifest.py:120-128`):**
   - `manifest.py:_compute_story_plan_sha256()` gọi `json.dumps(story_plan.model_dump(mode="json"), ...)`. Khi `StoryPlan` có thêm trường `replan_policy` không-`None` theo `§3.8`, đầu ra `model_dump(mode="json")` của `StoryPlan` kế thừa `E01` có thêm khóa `"replan_policy"`. Chi tiết ranh giới này được trình bày ở Mục 12 và Mục 14 (`MAJOR-01`).

---

## 5. Danh sách Files Được Tạo / Cập nhật

| Đường dẫn (tính từ `autonomous-storytelling/`) | Hành động | Vai trò trong `E04-T02` |
|---|---|---|
| [`src/p06/schemas/primitives.py`](../../src/p06/schemas/primitives.py) | **NEW** | Module lá chứa kiểu nguyên thủy nghiêm ngặt (`StrictFalse`, `Sha256HexStr`, `StrictAwareDatetime`, `StrictNonNegFloat`, `StrictPositiveFloat`, `OptionalStrictNonNegFloat`) & hằng số hợp đồng |
| [`src/p06/schemas/resilience.py`](../../src/p06/schemas/resilience.py) | **NEW** | `10` Enums, `ReplanFlexibilityPolicy`, `TurnBudgetConfig/State`, `PlannerBudgetConfig`, `SessionAbortThresholds`, `BlockKey`, `BlockedTopic*`, `EvidenceConflict*`, `QualifierCheckResult`, `StoryReplanProposal`, `DegradationSignal`, `SnapshotVersions`, `VerificationProvenanceRecord`, `PartialMeasuredTokens` |
| [`src/p06/schemas/story.py`](../../src/p06/schemas/story.py) | **UPDATED (Additive)** | Nhập primitives từ `primitives.py`; thêm `StoryPlan.replan_policy` mặc định deny-by-default |
| [`src/p06/schemas/state.py`](../../src/p06/schemas/state.py) | **UPDATED (Additive)** | Thêm `blocked_topics_snapshot`, `turn_budget`, `advisory_proposals`, `degradation_signals` vào `AgentState`; kiểm định scope, `blocked != completed` (`SHG-11`), `effective_R` và `base_plan_revision` |
| [`src/p06/providers/base.py`](../../src/p06/providers/base.py) | **UPDATED (Additive)** | Dùng shared float primitives + `validate_provider_call_latency_consistency()`; mở rộng `ProviderTelemetry` với `call_seq_id`, `pacing_sleep_ms`, `provider_call_excluding_pacing_ms`, `is_injected_fault`, `is_actual_http_request`, `late_result_discarded`, `call_role` |
| [`src/p06/evaluation/models.py`](../../src/p06/evaluation/models.py) | **UPDATED (Additive)** | Mở rộng `ProviderCallRecord`, `GraphTraceRecord` và `RunEvidence` với trường telemetry/provenance `E04` mặc định `None`/`CallRole.UNKNOWN` và validator nhất quán độ trễ/provenance |
| [`src/p06/agent/deps.py`](../../src/p06/agent/deps.py) | **UPDATED (Additive)** | Mở rộng `AgentTurnResult` (không sửa `GraphRuntimeDeps`/`TurnExecutionContext`) với độ trễ turn, `blocked_topic_delta`, `advisory_proposals`, `degradation_signals`, `verification_provenance` và kiểm định nhất quán với `final_state` |
| [`src/p06/schemas/__init__.py`](../../src/p06/schemas/__init__.py) | **UPDATED (Additive)** | Xuất khẩu đầy đủ toàn bộ symbol mới của `E04-T02` giữ nguyên 100% `__all__` của `E01` |
| [`src/p06/__init__.py`](../../src/p06/__init__.py) | **UPDATED (Additive)** | Tái xuất đầy đủ toàn bộ symbol mới ra không gian tên cấp gói `p06` |
| [`tests/unit/e04/test_resilience_enums_and_types.py`](../../tests/unit/e04/test_resilience_enums_and_types.py) | **NEW** | Kiểm thử `10` Enums, kiểu nghiêm ngặt và chống circular import |
| [`tests/unit/e04/test_replan_flexibility_policy.py`](../../tests/unit/e04/test_replan_flexibility_policy.py) | **NEW** | Kiểm thử `ReplanFlexibilityPolicy` deny-by-default và kế thừa `StoryPlan` `E01` |
| [`tests/unit/e04/test_resilience_budget_schemas.py`](../../tests/unit/e04/test_resilience_budget_schemas.py) | **NEW** | Ma trận biên ngân sách `TurnBudget*`, `PlannerBudgetConfig`, `SessionAbortThresholds`, trace không double-count |
| [`tests/unit/e04/test_blocked_topic_contracts.py`](../../tests/unit/e04/test_blocked_topic_contracts.py) | **NEW** | Kiểm thử `BlockKey` 6D, `BlockedTopicEntry/Snapshot/Delta` và `AgentState` `SHG-11` |
| [`tests/unit/e04/test_advisory_and_degradation_contracts.py`](../../tests/unit/e04/test_advisory_and_degradation_contracts.py) | **NEW** | Kiểm thử `EvidenceConflict*`, `QualifierCheckResult`, `StoryReplanProposal`, `DegradationSignal` |
| [`tests/unit/e04/test_verification_provenance.py`](../../tests/unit/e04/test_verification_provenance.py) | **NEW** | Kiểm thử `SnapshotVersions` và vòng đời ID của `VerificationProvenanceRecord` |
| [`tests/unit/e04/test_e04_telemetry_schemas.py`](../../tests/unit/e04/test_e04_telemetry_schemas.py) | **NEW** | Kiểm thử telemetry additive, `0.0` thật vs `None`, `PartialMeasuredTokens`, `AgentTurnResult` |
| [`tests/contract/test_e04_e01_backward_compatibility.py`](../../tests/contract/test_e04_e01_backward_compatibility.py) | **NEW** | Kiểm thử hợp đồng `p06-mock-v0.1`, exports `E01`, nạp fixture `e01*.json` & artifact `runs/P06-E01/` |
| [`docs/E04/03-e04-t02-resilience-schemas-and-contracts-report.md`](./03-e04-t02-resilience-schemas-and-contracts-report.md) | **NEW** | Báo cáo hoàn thành `E04-T02` |
| [`docs/README.md`](../README.md) | **UPDATED** | Cập nhật mục lục `docs/E04/` liên kết báo cáo `T02` |

---

## 6. Danh mục Enums & Models Đã Triển khai

### 6.1. Toàn bộ 10 Enumerations (`src/p06/schemas/resilience.py`)

1. `ReplanTier`: `NONE`, `TACTICAL_IN_PLAN_REPLAN`, `ADVISORY_PLAN_REVISION_PROPOSAL`
2. `TopicBlockReason`: `TEMPORARILY_UNAVAILABLE`, `POLICY_PROHIBITED`, `CONTRADICTORY_EVIDENCE`, `NOVELTY_EXHAUSTED_OR_REPETITION`, `OWNER_ACTION_REQUIRED`
3. `TopicBlockScope`: `TURN_LOCAL`, `WINDOW_BOUNDED`, `VERSION_BOUNDED`, `PLAN_REVISION_BOUNDED`
4. `EvidenceConflictGroup`: `PRICE`, `WEIGHT_SPEC`, `EXPIRY`, `OCOP_CERTIFICATION`, `SAFETY_AND_USAGE`
5. `ConflictSeverity`: `FIELD_LEVEL`, `TOPIC_LEVEL`, `SKU_LEVEL`
6. `ConflictStatus`: `NO_CONFLICT`, `CONFIRMED_CONFLICT`, `UNCERTAIN_AMBIGUOUS`
7. `QualifierCategory`: `CRITICAL_SAFETY`, `REGULATORY_SYNTHETIC_SCOPE`, `COMMERCIAL_AND_MEASUREMENT`
8. `QualifierCheckStatus`: `PASS`, `FAIL`, `UNCERTAIN`
9. `DegradationType`: `NONE`, `FALLBACK_USED`, `TRANSIENT_RECOVERED`, `REPLAN_L1_APPLIED`, `REPLAN_L2_ESCALATED`, `INFRA_SAFE_ABORT`, `LOGIC_SAFE_ABORT`
10. `CallRole`: `INITIAL_DRAFT`, `REPLAN_DRAFT`, `BOUNDED_REWRITE`, `TRANSIENT_RETRY`, `UNKNOWN`

### 6.2. Core Models & DTOs Bất biến (`extra="forbid"`, `frozen=True`, `revalidate_instances="always"`)

| Nhóm | Models | Đặc điểm Chống Mutation Nền |
|---|---|---|
| **Policy** | `ReplanFlexibilityPolicy` | Toàn bộ cờ boolean/int vô hướng bất biến; `validated_update()` qua `model_validate()` |
| **Budgets** | `TurnBudgetConfig`, `TurnBudgetState`, `PlannerBudgetConfig`, `SessionAbortThresholds` | Nested `TurnBudgetConfig` bất biến; `validated_update()` tái kiểm định đệ quy |
| **Blocked Topics** | `BlockKey`, `BlockedTopicEntry`, `BlockedTopicRegistrySnapshot`, `BlockedTopicDelta` | Chỉ dùng `tuple[...]` và `MappingProxyType` cho helper truy xuất |
| **Guardrail DTOs** | `EvidenceConflictFinding`, `EvidenceConflictReport`, `QualifierCheckResult` | Dùng `tuple[...]` và `tuple[tuple[...], ...]` (không có `list`/`dict` trần) |
| **Advisory & Provenance** | `StoryReplanProposal`, `DegradationSignal`, `SnapshotVersions`, `VerificationProvenanceRecord`, `PartialMeasuredTokens` | `StrictFalse`, `Sha256HexStr`, `StrictAwareDatetime`, `tuple[...]` |

---

## 7. Kiến trúc Schema & Sơ đồ Phụ thuộc (`Acyclic DAG`)

```mermaid
flowchart TD
    PRIM["p06.schemas.primitives<br/>(Leaf: StrictFalse, Sha256HexStr, StrictNonNegFloat)"] --> RES["p06.schemas.resilience<br/>(10 Enums, Budgets, BlockKey, Advisory, Provenance)"]
    PRIM --> STORY["p06.schemas.story<br/>(StoryPlan + replan_policy)"]
    RES --> STORY
    STORY --> CAND["p06.schemas.candidate"]
    STORY --> EV["p06.schemas.events"]
    RES --> STATE["p06.schemas.state<br/>(AgentState + E04 Snapshot/Budget/Advisory)"]
    CAND --> STATE
    EV --> STATE
    STORY --> STATE
    PRIM --> BASE["p06.providers.base<br/>(ProviderTelemetry + CallRole)"]
    RES --> BASE
    BASE --> EVAL["p06.evaluation.models<br/>(ProviderCallRecord, GraphTraceRecord, RunEvidence)"]
    RES --> EVAL
    STATE --> DEPS["p06.agent.deps<br/>(AgentTurnResult + E04 Turn Deltas/Provenance)"]
    RES --> DEPS
    STATE --> INIT["p06.schemas.__init__ -> p06.__init__"]
```

Đồ thị phụ thuộc hoàn toàn một chiều (DAG), được kiểm chứng tự động bằng subprocess với 3 thứ tự import chéo trong `test_resilience_enums_and_types.py`.

---

## 8. Bất biến Ngân sách & Ví dụ Minh họa (`Worked Examples`)

### 8.1. Bảng Cấu hình Nghiên cứu Đã Khóa (`OD-E04-03` — Configurable Research Defaults, NOT Prod SLA)

| Preset | `K` | `T` | `R` | `M` | `compute_deadline_sec` | `hard_wall_clock_deadline_sec` | `reserve` / `min_timeout` |
|---|---:|---:|---:|---:|---:|---:|---|
| `TurnBudgetConfig.b1_offline()` | `0` | `0` | `0` | `1` | `15.0s` | `25.0s` | `1.5s` / `1.0s` |
| `TurnBudgetConfig.c1_research_default()` | `1` | `1` | `2` | `4` | `15.0s` | `45.0s` | `1.5s` / `1.0s` |
| `TurnBudgetConfig.c2_research_default()` | `2` | `1` | `2` | `5` | `20.0s` | `60.0s` | `1.5s` / `1.0s` |
| `TurnBudgetConfig.c1_ablation_research_default()` | `1` | `1` | `2` | `5` | `20.0s` | `60.0s` | `1.5s` / `1.0s` |
| `PlannerBudgetConfig()` | `1` | `1` | — | `3` | `20.0s` | `45.0s` | — |

`SessionAbortThresholds()`: `max_consecutive_logic_aborts = 3`, `max_consecutive_infra_aborts = 3`, `max_total_session_aborts = 6`.

### 8.2. Toàn bộ Cross-Field Invariants Đã Thực thi

- **Trên `TurnBudgetConfig`:** `compute_deadline_sec <= hard_wall_clock_deadline_sec`; `fallback_verification_reserve_sec + min_call_timeout_sec < compute_deadline_sec`; **cố ý không áp đặt** `1 + K + T + R <= M` vì `M` là hard cap tổng chung (ví dụ `C1`: `1 + 1 + 1 + 2 = 5 > 4`).
- **Trên `TurnBudgetState`:** `0 <= initial_draft_calls <= 1`; `0 <= rewrite_retries_used <= K`; `0 <= transient_retries_used <= T`; `0 <= replan_draft_calls <= replans_used <= R`; `logical_calls_used == initial_draft_calls + replan_draft_calls + rewrite_retries_used + transient_retries_used <= M`; trạng thái `logical_calls_used == M` (*Valid Last Call*) vẫn hợp lệ.
- **Ranh giới `effective_R`:** `effective_R = min(system_R, merchant_policy.max_replans_per_turn)`. Thay vì lưu bản sao `ReplanFlexibilityPolicy` thứ hai bên trong `TurnBudgetState` (dễ sinh mâu thuẫn), `StoryPlan.replan_policy` là **nguồn sự thật duy nhất**; `TurnBudgetState.validate_against_policy(policy)` và `AgentState.validate_agent_state_invariants()` thực thi kiểm định liên trường khi policy được gắn cùng state.
- **Trace chuẩn không double-count (`test_worked_trace_rewrite_503_then_transient_retry_no_double_count`):**
  1. Initial draft: `(initial=1, K_used=0, T_used=0, M_used=1)`.
  2. Rewrite gặp HTTP 503: `(initial=1, K_used=1, T_used=0, M_used=2)`.
  3. Transient retry cho chính rewrite: `(initial=1, K_used=1, T_used=1, M_used=3)` — `K_used` giữ nguyên `1`, `M_used` chỉ tăng `1`.

---

## 9. Thiết kế Phân quyền Deny-by-Default (`REV-02`, `I-E04-05`)

1. **`ReplanFlexibilityPolicy`:** Mặc định toàn bộ `False` và `max_replans_per_turn = 0`. Nếu `allow_tactical_replan=False`, mọi sub-flag bắt buộc `False` và `max_replans_per_turn=0`; nếu `True`, bắt buộc `max_replans_per_turn >= 1` và ít nhất một trong `allow_reorder_within_arc` hoặc `allow_cross_arc_same_sku` là `True`.
2. **`StoryPlan.replan_policy`:** Sử dụng `default_factory=ReplanFlexibilityPolicy`, đảm bảo 100% kế hoạch `E01` nạp từ JSON lịch sử đều nhận `effective_R = 0`.
3. **`StoryReplanProposal`:** Cố định `contract_maturity="RESEARCH_MOCK_CONTRACT"`, `replan_tier=ADVISORY_PLAN_REVISION_PROPOSAL`, `approval_status ∈ {"DRAFT", "REVIEW_REQUIRED"}`, `auto_activate_permitted: StrictFalse = False` (từ chối `0`, `"false"`, `True`).
4. **`DegradationSignal`:** Cố định `contract_maturity="RESEARCH_MOCK_CONTRACT"`, `is_authoritative_command: StrictFalse = False`.

---

## 10. Hợp đồng `BlockedTopic` & Cô lập Đa Tenant (`REV-03`, `SHG-11`)

- **`BlockKey` 6 chiều bất biến & hashable:** `(tenant_id, session_id, plan_id, sku_id, plan_revision, topic_id)`. Mọi thay đổi trên bất kỳ chiều nào trong 6 chiều tạo khóa độc lập, loại trừ hoàn toàn rò rỉ chéo giữa hai tenant/session/plan/revision/SKU.
- **Khóa reason-scope trên `BlockedTopicEntry`:**
  - `TEMPORARILY_UNAVAILABLE` $\leftrightarrow$ `TURN_LOCAL`
  - `POLICY_PROHIBITED` $\leftrightarrow$ `PLAN_REVISION_BOUNDED`
  - `CONTRADICTORY_EVIDENCE` $\leftrightarrow$ `VERSION_BOUNDED` *(yêu cầu ít nhất một version)*
  - `NOVELTY_EXHAUSTED_OR_REPETITION` $\leftrightarrow$ `WINDOW_BOUNDED`
  - `OWNER_ACTION_REQUIRED` $\leftrightarrow$ `PLAN_REVISION_BOUNDED`
- **`BlockedTopicRegistrySnapshot` & `BlockedTopicDelta`:** Từ chối trùng `BlockKey`, từ chối lệch `(tenant_id, session_id, plan_id[, plan_revision])`, và trên `Delta` từ chối cùng một `BlockKey` vừa xuất hiện trong `added_entries` vừa xuất hiện trong `unblocked_keys`.
- **Tương thích `AgentState` E01 mà không bịa ID:** Đặt `AgentState.blocked_topics_snapshot: Optional[BlockedTopicRegistrySnapshot] = None` (không bao giờ sinh tenant/session/plan ID giả để qua validation). Khi thực sự dùng ở `E04`, snapshot bắt buộc khớp `(tenant_id, session_id, story_plan.plan_id, story_plan.plan_revision)`, toàn bộ `sku_id ∈ pinned_sku_ids`, toàn bộ `topic_id ∈ all_topic_ids`, và `topic_id ∉ completed_topic_ids` (`blocked != completed` — `SHG-11`).

---

## 11. Hợp đồng An toàn & Chuỗi Truy vết `VerificationProvenanceRecord`

- **`EvidenceConflictFinding` & `EvidenceConflictReport`:** Bảo toàn `(tenant_id, session_id, plan_id, sku_id)`, bắt buộc `topic_id` khi `TOPIC_LEVEL`, cấm trùng `finding_id`, và ép `overall_status` khớp mức nghiêm trọng nhất (`CONFIRMED_CONFLICT > UNCERTAIN_AMBIGUOUS > NO_CONFLICT`).
- **`QualifierCheckResult`:** `PASS` đòi `passed=True` và không có `missing_or_violated`/`uncertain_notes`; `FAIL` đòi `passed=False` và có chi tiết vi phạm; `UNCERTAIN` đòi `passed=False` (fail-closed) và có `uncertain_notes`.
- **`VerificationProvenanceRecord` (`SHG-12` DTO):** Dùng `SnapshotVersions` duy nhất cho `(knowledge_version, ocop_version, rights_version)` (exposed read-only qua properties để tránh trùng hai nguồn version); kiểm định SHA-256 `candidate_content_hash`, tính thứ tự hợp lệ của các stage (`pre_commit_reverification_id` yêu cầu `p05_gate_decision_id`; `dispatch_event_id` yêu cầu `p05_gate_decision_id` và `pre_commit_reverification_id`; `playback_ack_event_id` yêu cầu đủ các bước trước), không tự sinh ID giả và không tự cấp trạng thái `VERIFIED`.

---

## 12. Telemetry & Tương thích Ngược 3 Chiều (`R5`, `REV-04.3`)

### 12.1. Phân bổ Trường Telemetry Theo Đúng Cấp Độ

- **Per-call (`ProviderTelemetry`, `ProviderCallRecord`):** `call_seq_id`, `pacing_sleep_ms`, `provider_call_excluding_pacing_ms`, `is_injected_fault`, `is_actual_http_request`, `late_result_discarded`, `call_role` (mặc định `None` và `CallRole.UNKNOWN`). Khi có đủ số đo, validator kiểm tra `pacing_sleep_ms <= latency_ms`, `provider_call_excluding_pacing_ms <= latency_ms`, và khớp `max(0.0, latency_ms - pacing_sleep_ms)` (sai số cho phép `1e-3` ms). Không mặc định `is_injected_fault=True` suy ra `is_actual_http_request=False`.
- **Per-turn (`GraphTraceRecord`, `AgentTurnResult`):** `graph_execution_latency_ms`, `invocation_compute_latency_ms`, `retry_rewrite_replan_overhead_ms`, kèm `transient_retries_used`, `replans_used`, `logical_calls_used`, `degradation_type`, `verification_provenance` trên `GraphTraceRecord` và `blocked_topic_delta`, `advisory_proposals`, `degradation_signals`, `verification_provenance` trên `AgentTurnResult`.
- **Per-session (`RunEvidence`):** `wall_clock_elapsed_ms`, `retry_rewrite_replan_overhead_ms`, `partial_measured_tokens: Optional[PartialMeasuredTokens]`. `PartialMeasuredTokens` bảo toàn nguyên tắc không ép `thinking_tokens=None -> 0`.

### 12.2. Đánh giá Tương thích Ngược 3 Chiều & Giới hạn Versioning

1. **Schema Compatibility (Chiều đọc mới $\leftarrow$ payload cũ):** Đã chứng minh bằng tests: toàn bộ fixture `data/story_plans/e01*.json`, payload JSONL `E01` inline và toàn bộ thư mục chạy `runs/P06-E01/formal_benchmark_v1/*` nạp thông qua schema mới và `load_run_evidence()` mà không ngụy tạo `0.0`/`False`/`INITIAL_DRAFT`.
   - **Giới hạn Forward-Compatibility & Hash Boundary (Đã xác định rõ):** (a) Các reader `E01` cũ bật `extra="forbid"` sẽ từ chối payload `E04` mới chứa các trường cộng thêm (additive fields chỉ đảm bảo tương thích ngược một chiều); (b) Vì `StoryPlan` có trường `replan_policy` (non-`None` default theo `§3.8`), `story_plan.model_dump(mode="json")` có thêm khóa `"replan_policy"`, làm thay đổi đầu ra của `manifest.py:_compute_story_plan_sha256()` nếu gọi trực tiếp trên `StoryPlan` mới mà không lọc trường mặc định. Đã bổ sung lưu ý này cho pha `T06`/`T10` (`B0` equivalence runner).
2. **Behavioral Compatibility:** Không chỉnh sửa node LangGraph, `StoryPlanner`, `SessionRunner` hay provider execution behavior; `289/289` regression tests `E01` tiếp tục pass nguyên vẹn. *(Chưa chạy `B0` equivalence suite đầy đủ — thuộc `T06`/`T11`).*
3. **Authorization Compatibility:** `StoryPlan` cũ thiếu `replan_policy` mặc định deny-by-default (`effective_R = 0`), `StoryReplanProposal` và `DegradationSignal` khóa cứng `StrictFalse`.

---

## 13. Chiến lược Kiểm thử, Lệnh Chạy & Kết quả Thực tế

Tất cả các lần chạy thực hiện ngoại tuyến (`Mock`/schema validation thuần, `0` external LLM API calls):

| Giai đoạn Kiểm thử (`Test Stage`) | Collected | Passed | Failed | Skipped | XFailed | Duration | Lệnh Thực thi |
|---|---:|---:|---:|---:|---:|---:|---|
| **Pre-Implementation `E01` Baseline** | `289` | `289` | `0` | `0` | `0` | `75.53s` | `.\.venv\Scripts\python.exe -m pytest "experiments/sales-intelligence/autonomous-storytelling/tests" --rootdir="experiments/sales-intelligence/autonomous-storytelling" -c "experiments/sales-intelligence/autonomous-storytelling/pyproject.toml" -q` |
| **`E04-T02` Targeted Suite (lần đầu, phát hiện 2 lỗi)** | `106` | `104` | `2` | `0` | `0` | `21.81s` | `.\.venv\Scripts\python.exe -m pytest ".../tests/unit/e04" ".../tests/contract/test_e04_e01_backward_compatibility.py" ... -v` |
| **`E04-T02` Targeted Suite (sau sửa lỗi `state.py` & compat test)** | `106` | `106` | `0` | `0` | `0` | `11.46s` | Cùng lệnh trên (`-q`) |
| **Full Offline Suite (trước Independent Review)** | `395` | `395` | `0` | `0` | `0` | `90.59s` | Full `tests/` |
| **Full Offline Suite (sau sửa lỗi Independent Review)** | `395` | `395` | `0` | `0` | `0` | `136.98s` | Full `tests/` (`289` `E01` + `106` `E04-T02`) |
| **`E04-T02` Targeted Suite (Pre-Commit Acceptance)** | `109` | `109` | `0` | `0` | `0` | `16.22s` | `tests/unit/e04` + `tests/contract/test_e04_e01_backward_compatibility.py` |
| **Full Offline Suite (Pre-Commit Acceptance — Final)** | **`398`** | **`398`** | **`0`** | **`0`** | **`0`** | **`146.68s`** | Full `tests/` (`289` historical `E01` + `109` mới `E04-T02`) |

---

## 14. Kết quả Independent Code Review & Remediation

Sau khi hoàn thiện code và tests, một phiên **`code-reviewer` subagent (fresh context)** đã kiểm tra trực tiếp toàn bộ 9 tệp nguồn và 8 tệp kiểm thử theo 13 trục kiểm toán:
- **Kết quả trước xử lý:** `0 BLOCKING`, `2 MAJOR`, `2 MINOR`, `2 NOTE`.

| Mã | Mức độ | Mô tả Finding | Phương án Xử lý / Quyết định | Trạng thái |
|---|---|---|---|---|
| **`MAJOR-01`** | `MAJOR` | `StoryPlan.replan_policy` (non-`None` default theo `§3.8`) xuất hiện trong `story_plan.model_dump(mode="json")`, làm lệch `story_plan_sha256` tại `runner/manifest.py:120-128` so với `runs/P06-E01/` | **Tech Lead chốt `ACCEPTED DEFERRED RISK`:** không loại bỏ `replan_policy` khỏi hash toàn hệ thống (`B1/C1/C2/C1_ablation` giữ hash đầy đủ), không sửa artifact `E01`; `B0` bắt buộc giữ serializer/hash checkpoint 13 hoặc chứng minh legacy hash parity tại `T06`/`T10` trước `T11` sign-off (xem Mục 19). | **ACCEPTED DEFERRED RISK (T06/T10)** |
| **`MAJOR-02`** | `MAJOR` | `AgentState` và `AgentTurnResult` chưa kiểm tra `proposal.base_plan_revision == story_plan.plan_revision`; `AgentTurnResult.verification_provenance` chưa khóa `prov.sku_id == state.active_sku_id` và `candidate_id` / `p05_gate_decision_id` khi có `verified_candidate` | Cập nhật `state.py` và `agent/deps.py` siết đủ toàn bộ kiểm định; bổ sung negative tests trong `test_e04_telemetry_schemas.py`. | **FIXED & VERIFIED** |
| **`MINOR-01`** | `MINOR` | `VerificationProvenanceRecord` cho phép có `dispatch_event_id` khi thiếu `pre_commit_reverification_id` | Siết `validate_provenance_lifecycle` trong `resilience.py` yêu cầu đủ `p05_gate_decision_id` và `pre_commit_reverification_id` trước `dispatch_event_id`; bổ sung negative test. | **FIXED & VERIFIED** |
| **`MINOR-02`** | `MINOR` | `story.py` còn 3 private imports `_validate_*` chưa dùng sau khi tách `primitives.py` | Gỡ 3 private imports thừa trong `story.py`. | **FIXED & VERIFIED** |
| **`NOTE-01`** | `NOTE` | `PartialMeasuredTokens` chưa ép `thinking_tokens_missing_count >= unavailable_calls_count` | Giữ linh hoạt ở tầng schema DTO trong `T02` (tránh chặn dữ liệu partial hiếm gặp từ provider error context); `T09` xử lý logic đếm cụ thể. | **ACKNOWLEDGED** |
| **`NOTE-02`** | `NOTE` | Subagent read-only không có tool shell nên không tự chạy `git`/`pytest` | Orchestrator trực tiếp chạy `git status`, `git diff --stat`, `git diff --check` và full `pytest` (`395/395` pass trước Final Acceptance; `398/398` pass ở lần chạy cuối sau nghiệm thu tiền commit). | **VERIFIED BY ORCHESTRATOR** |

---

## 15. Kiểm tra Git Diff, Ranh giới Phạm vi & Bảo vệ Artifact `E01`

- Toàn bộ thay đổi chỉ nằm trong `experiments/sales-intelligence/autonomous-storytelling/` (`src/p06/`, `tests/unit/e04/`, `tests/contract/test_e04_e01_backward_compatibility.py`, `docs/E04/`, `docs/README.md`).
- `0` thay đổi tại `../knowledge-verification/` (`P05`), `apps/`, `packages/`, `data/`, `prompts/`, `configs/`, `runs/`, `reports/`, `docs/E01/`, hay các module runtime `T03–T10`.
- `git diff --check`: `0` lỗi khoảng trắng/dòng thừa.

---

## 16. Ma trận Đáp ứng 7 Yêu cầu `T02` (`§14.3`) & Traceability Matrix

| Requirement ID | Approved Specification (`01-...md`) | Implementation File / Symbol | Test ID | Result | Status |
|---|---|---|---|---|---|
| **`T02-REQ-01`** | Typed `BlockKey` 6 chiều `(tenant_id, session_id, plan_id, sku_id, plan_revision, topic_id)` cho `BlockedTopicEntry/Snapshot/Delta` | `src/p06/schemas/resilience.py`: `BlockKey`, `BlockedTopicEntry`, `BlockedTopicRegistrySnapshot`, `BlockedTopicDelta` | `test_block_key_distinguishes_all_6_dimensions_and_is_hashable`, `test_snapshot_rejects_duplicates_and_scope_mismatch`, `test_delta_preserves_typed_identity_and_rejects_conflicts` | PASS | **MET** |
| **`T02-REQ-02`** | Scope `tenant_id / session_id / plan_id` tường minh trên toàn bộ resilience DTOs & `AgentState` | `resilience.py`: `BlockedTopic*`, `EvidenceConflict*`, `StoryReplanProposal`, `DegradationSignal`, `VerificationProvenanceRecord`; `state.py`: `AgentState`; `deps.py`: `AgentTurnResult` | `test_agent_state_legacy_none_and_blocked_ne_completed_invariant`, `test_conflict_finding_and_report_scope_and_status_consistency`, `test_graph_trace_and_agent_turn_result_e04_fields_and_scope` | PASS | **MET** |
| **`T02-REQ-03`** | Cross-field `@model_validator` kiểm chứng toàn bộ budget invariants & deny-by-default policy | `resilience.py`: `ReplanFlexibilityPolicy`, `TurnBudgetConfig`, `TurnBudgetState`, `PlannerBudgetConfig`, `SessionAbortThresholds`; `story.py`: `StoryPlan.replan_policy` | `test_contradictory_permission_combinations_rejected`, `test_locked_research_presets_exact_values`, `test_budget_overflow_and_counter_mismatch_rejected`, `test_worked_trace_rewrite_503_then_transient_retry_no_double_count`, `test_effective_r_consistency_standalone_and_in_agent_state` | PASS | **MET** |
| **`T02-REQ-04`** | `PlannerBudgetConfig` có `planner_wall_clock_deadline_sec = 45.0s` riêng bên cạnh `20.0s` | `resilience.py`: `PlannerBudgetConfig` (`3 / 1 / 1 / 20.0 / 45.0`) | `test_planner_budget_defaults_and_invariants` | PASS | **MET** |
| **`T02-REQ-05`** | Provenance DTO hỗ trợ `candidate_id`, `candidate_content_hash`, `SnapshotVersions`, guardrail & P05 provenance | `resilience.py`: `SnapshotVersions`, `VerificationProvenanceRecord`; `evaluation/models.py`: `GraphTraceRecord.verification_provenance`; `deps.py`: `AgentTurnResult.verification_provenance` | `test_partial_provenance_before_p05_and_ack_does_not_claim_verified`, `test_complete_provenance_chain_roundtrip_and_immutability`, `test_invalid_hashes_duplicates_and_skipped_lifecycle_stages_rejected` | PASS | **MET** |
| **`T02-REQ-06`** | Telemetry lịch sử giữ `None` / `"UNKNOWN"` (không bịa `0.0` / `False` / `INITIAL_DRAFT`) | `providers/base.py`: `ProviderTelemetry`; `evaluation/models.py`: `ProviderCallRecord`, `GraphTraceRecord`, `RunEvidence`; `resilience.py`: `CallRole`, `PartialMeasuredTokens` | `test_legacy_missing_telemetry_defaults_to_none_and_unknown`, `test_explicit_measured_zero_preserved_and_latency_consistency_enforced`, `test_inline_legacy_e01_jsonl_and_state_load_without_telemetry_fabrication`, `test_existing_formal_e01_run_artifacts_load_without_fabrication` | PASS | **MET** |
| **`T02-REQ-07`** | Không triển khai runtime `TurnBudgetManager`, `BlockedTopicRegistry` lifecycle hay LangGraph nodes | Kiểm tra `git status --short` & `git diff --stat`: `0` chỉnh sửa ở `guardrails/`, `planning/`, `agent/graph.py`, `agent/nodes/`, `runner/`, `P05` | `test_p05_module_boundary_remains_intact`, `test_no_circular_imports_across_import_orders` | PASS | **MET** |

---

## 17. Rủi ro Còn lại, Sai lệch & Quyết định Mở

1. **Hạn chế chứng minh từ Schema Tests:** Bộ test `T02` chỉ chứng minh tính đúng đắn cấu trúc, validator và serialization bất biến của DTO. Tính đúng đắn runtime, hiệu năng, bảo toàn ngữ nghĩa tiếng Việt và độ sẵn sàng production hoàn toàn **chưa được chứng minh** (`NOT VALIDATED`, thuộc `T03–T15`).
2. **Tác động `story_plan_sha256` với `B0` (`MAJOR-01 = ACCEPTED DEFERRED RISK`):** Đã chốt phương án xử lý — `ACCEPTED DEFERRED RISK`, implementation tại `T06`/`T10`, verification trước `T11` sign-off: `B1/C1/C2/C1_ablation` giữ hash đầy đủ gồm `replan_policy`; `B0` nguyên bản giữ serializer/hash checkpoint 13 (và nếu chạy trên codebase mới phải chứng minh legacy hash parity tại `T06`/`T10` trước `T11` sign-off). Chi tiết kiểm toán call sites tại Mục 19.
3. **Tách `primitives.py`:** Để triệt tiêu circular import giữa `resilience.py`, `story.py` và `providers/base.py`, đã trích xuất `src/p06/schemas/primitives.py` (không làm thay đổi bất kỳ public API nào nhờ re-export đầy đủ tại `story.py`, `providers/base.py`, `schemas/__init__.py` và `p06/__init__.py`).

---

## 18. Definition of Done & Handoff sang `T03`

| Tiêu chí DoD của `E04-T02` | Trạng thái | Bằng chứng |
|---|---|---|
| Xác minh `T01` commit baseline & `E01` checkpoint 13 | **PASS** | `HEAD=38860fe...`, Tag `p06-checkpoint-13-e01-final-signoff`=`d2b9d1c...` |
| Đủ `10` Enums & toàn bộ resilience core models (`frozen=True`, `extra="forbid"`, `revalidate_instances="always"`, no bare mutable containers) | **PASS** | `src/p06/schemas/resilience.py` |
| `ReplanFlexibilityPolicy` deny-by-default + `StoryPlan.replan_policy` | **PASS** | `test_replan_flexibility_policy.py` |
| `BlockKey` 6D, scope isolation, budget cross-field validators, dual deadlines, provenance & telemetry `None`/`UNKNOWN` | **PASS** | `tests/unit/e04/*` + `tests/contract/test_e04_e01_backward_compatibility.py` |
| Full `E01` regression (`289`) + `T02` tests (`109`) pass offline | **PASS** | `398 passed in 146.68s` (`0` failed, `0` skipped, `0` xfailed, `0` external API calls) |
| Independent code review & Final Tech Lead acceptance checks | **PASS** | `MAJOR-02`, `MINOR-01/02` fixed; `MAJOR-01 = ACCEPTED DEFERRED RISK` (zero safety/integrity impact, xử lý tại `T06`/`T10` trước `T11`) |
| Không sửa `E01` artifacts, `P05`, hoặc runtime `T03–T10`; không tự commit/chuyển sang `T03` | **PASS** | `git status --short`, `git diff --stat`, `git diff --check` |

---

## 19. Nghiệm thu Tech Lead (`APPROVED WITH CONDITIONS`) & Đóng Điều kiện Tiền Commit

### 19.1. Kiểm toán Toàn bộ Call Sites của `story_plan_sha256` & Disposition `MAJOR-01`

Quét toàn bộ mã nguồn, cấu hình và bộ kiểm thử dưới `experiments/sales-intelligence/autonomous-storytelling/` (loại trừ `runs/`, `.venv/`, `graphify-out/`) xác nhận chỉ có đúng **3 điểm tham chiếu mã nguồn/test**:
1. `src/p06/runner/manifest.py:120-128, 327` (`_compute_story_plan_sha256(story_plan)` tính SHA-256 trên `story_plan.model_dump(mode="json")` để ghi trường `"story_plan_sha256"` vào `manifest.json`).
2. `src/p06/evaluation/comparison.py:224` (`_check_optional_manifest_equal("story_plan_sha256", "STORY_PLAN_SHA256_MISMATCH", ...)` kiểm tra đồng nhất giữa các run khi đối chiếu).
3. `tests/unit/test_experiment_runner.py:367` (kiểm tra sự tồn tại của khóa `"story_plan_sha256"` trong manifest).

**Đánh giá tác động lên hệ thống hiện hành:**
- **Approval integrity (`StoryPlan.approval_status`, `approved_by`, `approved_at`):** **0 ảnh hưởng** (`with_approval()` và `AgentState` không đọc `story_plan_sha256`).
- **Manifest loading & validation (`load_run_evidence`, `evaluate_run`):** **0 ảnh hưởng** (`RunEvidence.manifest` không khóa cứng giá trị `story_plan_sha256`; chỉ cần trường là chuỗi trong manifest).
- **Replay & Resume (`PlaybackCompleted`, `SimulatedPlaybackHarness`, `StoryCheckpoint`, `ArcSequencer`):** **0 ảnh hưởng** (không dùng `story_plan_sha256`).
- **Runtime `E01`:** **0 ảnh hưởng**. Ảnh hưởng duy nhất nằm ở tính so sánh/tái lập chéo phiên bản (`comparison.py:224`) nếu ghép một run `B0` từ checkpoint 13 với run `B0` mới trên codebase có `replan_policy`.
- **Kết luận chính thức:** **`MAJOR-01 = ACCEPTED DEFERRED RISK`**. Không sửa `runner/manifest.py` hay artifact `E01` trong `T02`; bắt buộc giữ serializer/hash checkpoint 13 cho `B0` (hoặc chứng minh legacy hash parity cho `B0` tại `T06`/`T10` và kiểm chứng trước `T11` sign-off), trong khi `B1`/`C1`/`C2`/`C1_ablation` giữ hash đầy đủ bao gồm `replan_policy`.

### 19.2. Bằng chứng Kiểm chứng Hai Yêu cầu Schema Còn lại

| Yêu cầu Kiểm tra | Bằng chứng Mã nguồn (`File / Symbol`) | Bằng chứng Kiểm thử (`Test ID`) | Kết quả |
|---|---|---|---|
| **`VerificationProvenanceRecord`** có `session_epoch`, `plan_revision` & scope binding đầy đủ theo `T01 v1.2` | `src/p06/schemas/resilience.py`: `VerificationProvenanceRecord` (`session_epoch: StrictPositiveInt`, `plan_revision: StrictPositiveInt`, `tenant_id`, `session_id`, `plan_id`, `sku_id`, `candidate_id`, `candidate_content_hash`, `snapshot_versions: SnapshotVersions`); `src/p06/agent/deps.py`: `AgentTurnResult.validate_e04_turn_result_consistency` ràng buộc đầy đủ `tenant_id`, `session_id`, `session_epoch`, `plan_id`, `plan_revision`, `sku_id == active_sku_id`, `candidate_id` và `p05_gate_decision_id` | `tests/unit/e04/test_verification_provenance.py`: `test_scope_binding_session_epoch_plan_revision_and_snapshot_bounds_rejected`, `test_complete_provenance_chain_roundtrip_and_immutability`, `test_invalid_hashes_duplicates_and_skipped_lifecycle_stages_rejected`; `tests/unit/e04/test_e04_telemetry_schemas.py`: `test_agent_turn_result_provenance_rejects_epoch_revision_and_scope_mismatches`, `test_graph_trace_and_agent_turn_result_e04_fields_and_scope` | **PASS** |
| **Per-turn wall-clock elapsed** tách bạch rõ khỏi per-session latency | `src/p06/evaluation/models.py`: `GraphTraceRecord.graph_execution_latency_ms` (per-turn wall-clock §10.1 #4) vs `RunEvidence.wall_clock_elapsed_ms` (per-session wall-clock §10.1 #5); `src/p06/agent/deps.py`: `AgentTurnResult.graph_execution_latency_ms` (per-turn wall-clock) & validator `invocation_compute_latency_ms <= graph_execution_latency_ms` | `tests/unit/e04/test_e04_telemetry_schemas.py`: `test_per_turn_vs_per_session_wall_clock_boundary_and_trace_invariants` (kiểm tra đảo chiều latency, từ chối `wall_clock_elapsed_ms` trên `GraphTraceRecord`/`AgentTurnResult` qua `extra="forbid"`, và từ chối âm/`NaN`/`inf`/`bool` trên `RunEvidence.wall_clock_elapsed_ms`) | **PASS** |

**Trạng thái cuối:**

**E04-T02 READY_FOR_COMMIT**

**E04-P1 READY_FOR_FINAL_SIGN_OFF**
