# Báo cáo Hoàn thành `E04-T01`, Tu chỉnh (`REV-01..07`) & Hồ sơ Final Tech Lead Sign-Off (`P06-E04`)

**Nhiệm vụ:** `P06-E04-T01` — Architecture & Experiment Specification (`E04-P1`, **DESIGN & DOCUMENTATION ONLY**)  
**Phiên bản Hồ sơ:** `v1.2` *(Final Tech Lead Sign-Off & Documentation Lock — `APPROVED WITH FINAL CONDITIONS`)*  
**Nhánh làm việc:** `research/p06-autonomous-storytelling`  
**Mốc nền Gate 0:** Commit `d2b9d1cc76b0d794900247e23951b8327a2e50d7` · Tag `p06-checkpoint-13-e01-final-signoff`  
**Ngày khóa tài liệu:** `2026-12-01` · **Trạng thái:** **`E04-T01 FINAL TECH LEAD SIGN-OFF — APPROVED FOR T02 (SCHEMAS & CONTRACTS ONLY)`** *(Chưa triển khai `T02`; chưa chạy Live API; `NOT VALIDATED`; **`READY_FOR_T01_COMMIT`**)*

---

## 1. Tóm tắt Điều hành (`Executive Summary`)

Sau vòng rà soát tu chỉnh `v1.1` (`REV-01..07`), Tech Lead đã ban hành kết luận **`APPROVED WITH FINAL CONDITIONS`**: kiến trúc tổng thể `P06-E04` được phê duyệt và không yêu cầu thêm một vòng thiết kế hay kiểm toán toàn diện mới.

Phiên bản khóa cuối **`v1.2`** hoàn tất đồng bộ toàn bộ điều kiện ký duyệt trên đúng `4` tệp tài liệu được phép:
1. **Khôi phục đúng mã quyết định gốc `OD-E04-01..04`:** `OD-E04-01` (`C1_ablation`) = `APPROVED`; `OD-E04-02` (**Conditional Fallback Refresh**) = `APPROVED WITH SAFETY CONDITIONS`; `OD-E04-03` (**`PlannerBudgetConfig` & Research Targets**) = `APPROVED AS RESEARCH CONFIGURATION`; `OD-E04-04` (Independent Reviewer, `GoldFactualLabel` & `P05` maintenance dependency) = `DEFERRED DEPENDENCY`. Chiến lược **Multi-day Benchmark** được ghi nhận là **quyết định bổ sung trong `DR-P06-018`**, không ghi đè ý nghĩa lịch sử của `OD-E04-02`.
2. **Khóa toàn bộ Configurable Research Defaults** *(KHÔNG phải production defaults hay production SLA)* cho `C1`, `C2`, `C1_ablation`, `PlannerBudgetConfig` (`wall-clock=45s`), `fallback_verification_reserve=1.5s`, `min_call_timeout=1.0s`, và ngưỡng aborts (`3 / 3 / 6`).
3. **Khóa `7` yêu cầu bàn giao `T02` (`Schemas & Contracts Only`)** và toàn bộ **implementation backlog bắt buộc cho `T05`, `T06`, `T09`, `T10`**.

---

## 2. Phạm vi Nhiệm vụ Đã Thực hiện (`v1.0 -> v1.1 -> v1.2 Final Lock`)

- **Đã thực hiện:**
  1. *(v1.0)* Kiểm chứng pre-flight Git Gate 0 (read-only), đọc toàn bộ tài liệu quản trị/`E01`, và kiểm toán mã nguồn thực tế `src/p06/` & `../knowledge-verification/`.
  2. *(v1.1)* Khắc phục trọn vẹn **`REV-01..07`**, rà soát độc lập bằng fresh-context reviewer và xử lý cả 2 góp ý chi tiết.
  3. *(v1.2 Final Lock)* Ghi nhận đầy đủ các điều kiện Final Tech Lead Sign-Off (`OD-E04-01..04`, Multi-day Benchmark bổ sung trong `DR-P06-018`, Configurable Research Defaults, `7` yêu cầu `T02`, backlog `T05/T06/T09/T10`) trực tiếp vào [`01-p06-e04-architecture-and-experiment-spec.md`](./01-p06-e04-architecture-and-experiment-spec.md) (`983` dòng), [`research/decision_log.md`](../../research/decision_log.md#L48), [`docs/README.md`](../README.md) và báo cáo này.
- **Không thực hiện:** Không sửa `src/p06/`, `tests/`, `prompts/`, `configs/`, `data/`, `P05/P08/P04`, `AGENTS.md` hoặc `E01` artifacts; không gọi Live LLM API; không chạy benchmark; không tự tuyên bố chạy lại `289` tests trong phiên tài liệu; không chạy `git commit`/`push`/`merge`/`checkout`/`tag`; không tự chuyển sang `T02`.

---

## 3. Kiểm chứng Pre-Flight Repository & Git (Read-Only)

Kết quả thực thi lệnh `git` trước khi tạo/sửa bất kỳ tệp nào trong phiên làm việc:

- **Branch hiện tại:** `research/p06-autonomous-storytelling` (đồng bộ với `origin/research/p06-autonomous-storytelling`).
- **`HEAD` commit:** `d2b9d1cc76b0d794900247e23951b8327a2e50d7` (khớp chính xác E01 baseline commit).
- **Tags hiện có:** `p06-checkpoint-01-scaffold` ... `p06-checkpoint-12-e01-final`, **`p06-checkpoint-13-e01-final-signoff`** (tồn tại và sạch).
- **Working tree trước phiên:** Sạch (`0` tệp sửa đổi chưa commit); thư mục `docs/E04/` chỉ có `.gitkeep`.

---

## 4. Danh mục Tài liệu & Mã nguồn Đã Kiểm tra

- **Quy tắc & Nghiên cứu:** Root `AGENTS.md` (system rule), `.agents/rules/p06-autonomous-storytelling.md`, `autonomous-storytelling/AGENTS.md`, `README.md`, `docs/README.md`, `research/{methodology,problem_definition,research_questions,decision_log,context_and_dependencies}.md`, `configs/default.yaml`.
- **Tài liệu & Kết quả `E01`:** `docs/E01/{12,13,15,16,17,18}-*.md`, `reports/E01/p06_e01_research_report.md`, `experiments/p06_e01_no_comments/run_gemini_formal_batch.py`.
- **Mã nguồn `src/p06/` (Kiểm toán trực tiếp):**
  - `schemas/{story,candidate,events,state}.py`
  - `agent/{graph,routing,deps}.py` và toàn bộ 9 tệp trong `agent/nodes/` (`_common.py`, `load_context.py`, `plan_chunk.py`, `draft_chunk.py`, `check_repetition.py`, `verify_p05.py`, `bounded_rewrite.py`, `safe_fallback.py`, `finalize_candidate.py`)
  - `guardrails/{prohibited_echo_guard,fallback_selector,spoken_text_hygiene,evidence_attribution}.py`
  - `planning/{story_planner,arc_sequencer,draft_dtos,prompt_loader}.py`
  - `memory/{played_history,topic_coverage,repetition_detector}.py`
  - `adapters/{interfaces,p05_knowledge_adapter}.py`
  - `providers/{base,gemini_provider,mock_provider,ollama_provider,factory}.py`
  - `runner/{config,session_runner,evidence_collector,manifest,mock_fixtures,sweep}.py`
  - `evaluation/{models,evaluator,comparison}.py` và `evaluation/metrics/{safety,reliability,performance,coverage,repetition}.py`
  - `simulation/{playback_harness,virtual_clock}.py` và `baselines/script_first.py`
- **Hợp đồng `P05` (Đọc chỉ-đọc):** `experiments/sales-intelligence/knowledge-verification/{schemas,publication_gate}.py`.

---

## 5. Các Findings Kỹ thuật Mới Phát hiện (Xác minh Trực tiếp Từ Mã nguồn)

Ngoài các lỗi đã biết từ `E01` (`ctx.excluded_topic_ids` mất sau turn, `HTTP 503` tăng `consecutive_aborts`, mất qualifier khi nén), kiểm toán mã nguồn xác minh thêm **10 findings kỹ thuật cốt lõi** ảnh hưởng trực tiếp tới thiết kế `E04`:

1. **`F-T01-01` — P05 `PublicationGate` thiếu lọc `claim.tenant_id` trên `ClaimCategory.PROHIBITED`:** Tại [`publication_gate.py:296-304`](../../../knowledge-verification/publication_gate.py#L296-L304), vòng lặp kiểm tra `claim.sku_id == candidate.sku_id and claim.category == ClaimCategory.PROHIBITED` nhưng **không** kiểm tra `claim.tenant_id == candidate.tenant_id`. Vì không được sửa `P05` trong `E04`, `ProhibitedTopicGuard` và `P05KnowledgeAdapter` (`_collect_sku_prohibited_phrases` đã lọc `tenant_id` ở dòng `606`, nhưng chưa lọc `approval_status`) phải đóng vai trò rào chắn bổ sung.
2. **`F-T01-02` — `verify_p05.py` gọi `validate_draft_evidence_attribution` với `strict_claim_ids=False`:** Tại [`verify_p05.py:102-111`](../../src/p06/agent/nodes/verify_p05.py#L102-L111) và [`evidence_attribution.py:200`](../../src/p06/guardrails/evidence_attribution.py#L200), mọi `claim_id` bịa đặt không bắt đầu bằng `"clm-"` đều lọt qua im lặng; đồng thời dòng `170` có `del text` (không đối chiếu hỗ trợ ngữ nghĩa). Đặc tả `E04` khóa bật `strict_claim_ids=True`.
3. **`F-T01-03` — `bounded_rewrite.py` lẫn lộn `SWITCH_TOPIC` với `rewrite`, tốn `retries_used` giả & dùng nhầm `rewrite.txt`:** Tại [`bounded_rewrite.py:51-89`](../../src/p06/agent/nodes/bounded_rewrite.py#L51-L89), khi `ArcSequencer` trả `should_terminate=True`, node vẫn ghi `retries_used = new_retries_used` dù không gọi LLM; khi chuyển sang topic mới, node lại gọi `rewrite.txt` kèm `previous_draft_text` của topic cũ. Thiết kế `E04` tách hẳn node `tactical_replan` (dùng `R`) rồi quay về `draft_chunk` (`story_generation.txt`).
4. **`F-T01-04` — Đồ thị `graph.py` thiếu `recursion_limit` và bắt `GraphRecursionError`:** [`graph.py:174`](../../src/p06/agent/graph.py#L174) gọi `compiled_graph.invoke(validated_initial)` không truyền `config={"recursion_limit": ...}`. Với `MAX_REWRITE_RETRIES_LIMIT = 5`, đường chạy dài nhất hiện tại chạm `22` bước (sát ngưỡng mặc định `25` của LangGraph). Đặc tả `v1.1` chứng minh đường dài nhất hợp lệ của `C2` là `23` bước (chặn trên lý thuyết `5 + 4M + R + T = 28`), đặt `recursion_limit = max(25, 5*M + R + T + 10)` (`33` cho `C1`, `38` cho `C2`) và bắt tường minh `GraphRecursionError`.
5. **`F-T01-05` — `StoryPlanner.draft_plan()` không có budget/retry & gộp cross-SKU ở topic chung:** Tại [`story_planner.py:223-235, 320`](../../src/p06/planning/story_planner.py#L223-L235), hàm chỉ gọi LLM `1` lần không có retry/deadline/budget; khi `arc.sku_id=None` và `topic.sku_id=None`, `allowed_ev_ids`/`allowed_clm_ids` gộp cả tập SKU ghim. Đặc tả đề xuất `PlannerBudgetConfig` (`PROPOSED`) và kiểm tra `prohibited_topics` + chặn trộn cross-SKU ngay tại `T05`.
6. **`F-T01-06` — `SafeFallbackSelector` bị khóa version tĩnh khi TOCTOU đổi phiên bản hợp pháp:** [`session_runner.py:233-249`](../../src/p06/runner/session_runner.py#L233-L249) tạo `fallback_candidates` gắn `knowledge_version` lúc đầu phiên; [`safe_fallback.py:44-53`](../../src/p06/agent/nodes/safe_fallback.py#L44-L53) tái kiểm định bằng binding cũ nên nếu `kv` tăng hợp pháp giữa phiên, fallback sụp hết với `STALE_KNOWLEDGE_VERSION`. Đặc tả `v1.1` khóa quy trình **`8` bước `refresh_fallback_binding`** có điều kiện (chặn làm mới nếu đổi giá/quyền/OCOP/cảnh báo) và ép fallback đi qua đủ guards `E04` + `P05`.
7. **`F-T01-07` — `session_runner.py` vứt bỏ fallback khi gặp `ProviderRateLimitError` / `GLOBAL_REQUEST_BUDGET_EXCEEDED` và để lọt overshoot `max_llm_calls`:** Tại [`session_runner.py:639-643`](../../src/p06/runner/session_runner.py#L639-L643), lệnh `return RunTerminationReason.BUDGET_LIMIT_REACHED` chạy trước khi kiểm tra `outcome == FALLBACK_PREAPPROVED`, làm mất ứng viên fallback hợp lệ đã chọn; đồng thời `_budget_limit_reached()` (`L285-315`) chỉ kiểm tra đầu mỗi turn nên `1` turn có thể vượt trần `max_llm_calls` tới `K` lần. Đặc tả `v1.1` xử lý bằng `TurnBudgetManager` kiểm tra trước từng request.
8. **`F-T01-08` — `GeminiAPIProvider` đo `latency_ms` gộp `time.sleep(wait_sec)`:** [`gemini_provider.py:690`](../../src/p06/providers/gemini_provider.py#L690) bấm giờ trước `_client.generate_json()`, trong đó `_preflight_and_pace()` (`L334-338`) ngủ giữ nhịp RPM. Đặc tả `R5` tách rạch ròi `pacing_sleep_ms`, `provider_call_latency_ms`, `provider_call_excluding_pacing_ms` *(cấm suy diễn proxy thành SLA `W1`)* và yêu cầu mặc định `None`/`"UNKNOWN"` cho trường chưa đo.
9. **`F-T01-09` — `AgentState` và `ProviderCallRecord` dùng `extra="forbid"` (`schemas/state.py:244`, `evaluation/models.py:235`):** Mọi mở rộng schema cho `E04` ở `T02` bắt buộc dùng `Optional`/`None`/`"UNKNOWN"` và cấu trúc bất biến `tuple`/`frozenset` để tương thích ngược `3` chiều dưới `contract_version = "p06-mock-v0.1"`.
10. **`F-T01-10` — Khác biệt ẩn giữa `C1` và `C2` gây nhiễu biến `K`:** `C1 (K=1, M=4, 15s)` và `C2 (K=2, M=5, 20s)` thay đổi đồng thời `3` tham số. Tech Lead đã phê duyệt chính thức **`C1_ablation (K=1, M=5, 20s)`** (`OD-E04-01 = APPROVED`) để cô lập biến `K`.

---

## 6. Trạng thái Quyết định Kiến trúc (`DR-P06-018` & `OD-E04-01..04`) & Cấu hình Nghiên cứu Đã Khóa

### 6.1. Bảng Quyết định Chính thức (Khôi phục Đúng Mã Gốc `OD-E04-01..04` + Multi-day Bổ sung)

| Mã / Mục | Nội dung Quyết định | Trạng thái Chính thức (`v1.2`) | Điều kiện / Ràng buộc Khóa |
|---|---|---|---|
| **Core Architecture** | Two-Tier Replan (`L1` + `L2`), Deny-by-Default `ReplanFlexibilityPolicy`, `3` Guardrails tighten-only tại `src/p06/guardrails/`, lộ trình `6` Phases / `15` Tasks (`T01–T15`), `T02` Schema-Only | **`APPROVED FOR T02`** | `T02` chỉ triển khai schemas, contracts, budget state DTOs & telemetry additive |
| **`OD-E04-01`** | **`C1_ablation`** (`K=1, T=1, R=2, M=5, compute=20s, wall-clock=60s`) | **`APPROVED`** | Cô lập `K=1 vs K=2`; `C1` vs `C2` chỉ so cấu hình hệ thống |
| **`OD-E04-02`** | **Conditional Fallback Refresh (`8`-step `refresh_fallback_binding`)** | **`APPROVED WITH SAFETY CONDITIONS`** | Không bypass plan approval hoặc eligibility; guardrails & P05 kiểm cùng `candidate_content_hash` + snapshot *(KHÔNG bị ghi đè bởi Multi-day Benchmark)* |
| **`OD-E04-03`** | **`PlannerBudgetConfig` & Research Targets** (cùng tham số cấu hình `C1/C2`) | **`APPROVED AS RESEARCH CONFIGURATION`** | Tất cả là **configurable research defaults**, **KHÔNG** phải prod defaults/SLA; ngưỡng số Targets khóa trước `T13` |
| **`OD-E04-04`** | **Independent Reviewer, `GoldFactualLabel` & `P05` maintenance dependency** (`publication_gate.py:296-304`) | **`DEFERRED DEPENDENCY`** | Giữ bất biến `P05` trong `E04`; P06 lọc pass-through theo `(tenant_id, sku_id)`, tách `sku_id` ở fixture; chuyển ticket bảo trì `P05` |
| **Multi-day Benchmark** *(Quyết định bổ sung trong `DR-P06-018`)* | **APPROVED:** `SYNTHETIC`-only, `0 USD`, `daily_cap <= 400` *(tùy quota thực còn lại)*, `Pilot <= 40`, ưu tiên full scenarios + `3` seeds, bỏ hard cap `360` cho Formal Benchmark.<br>**PROVISIONAL:** `2,000` total HTTP reqs chỉ là **planning estimate**. | **`APPROVED` (Policy) / `PROVISIONAL` (`2,000` Estimate)** | Ma trận cuối, total campaign cap, quota windows & số seeds chính thức khóa trước `T13`; `Live Approval` (sau `T11`) & `Pilot Review` (trước `T13`) bắt buộc |

### 6.2. Tham số Configurable Research Defaults Đã Khóa *(NOT Production Defaults / NOT Production SLA)*

| Thành phần | Tham số Đã Khóa Trong Đặc tả (`v1.2`) |
|---|---|
| **`C1`** | `K=1, T=1, R=2, M=4, compute=15.0s, wall-clock=45.0s` |
| **`C2`** | `K=2, T=1, R=2, M=5, compute=20.0s, wall-clock=60.0s` |
| **`C1_ablation`** | `K=1, T=1, R=2, M=5, compute=20.0s, wall-clock=60.0s` |
| **`Planner` (`PlannerBudgetConfig`)** | `max_logical_calls=3, rewrite_retries=1, transient_retries=1, compute_deadline=20.0s, wall-clock_deadline=45.0s` |
| **Shared Turn & Session Thresholds** | `fallback_verification_reserve=1.5s`, `min_call_timeout=1.0s`, `max_consecutive_logic_aborts=3`, `max_consecutive_infra_aborts=3`, `max_total_session_aborts=6` |

---

## 7. Ma trận Khắc phục Tech Lead Review (`REV-01..07`)

| Review ID | Vấn đề Tech Lead Nêu | Cách Sửa Trong `v1.1` & Khóa `v1.2` | Vị trí Trong Spec (`01-...md`) | Validation Evidence | Status |
|---|---|---|---|---|---|
| **`REV-01`** | Tự ý gộp lộ trình thành `4` Phases / `8` Tasks; giao quá nhiều logic runtime (`BlockedTopicRegistry` lifecycle) cho `T02` | Khôi phục chính xác **`6` Phases (`E04-P1..P6`) / `15` Tasks (`T01..T15`)**; giới hạn **`T02` chỉ triển khai schemas, contracts, budget state và telemetry additive**; giữ cổng `Live Approval` (sau `T11`) & `Pilot Review` (trước `T13`); phân tách engineering dev days (`~20.5–27` ngày) vs quota-wait calendar (`~3.5–5.5` ngày). | Header [`L4-L26`](./01-p06-e04-architecture-and-experiment-spec.md#L4-L26), Mapping [`L43, L49`](./01-p06-e04-architecture-and-experiment-spec.md#L43), [`§8.3 L732-L753`](./01-p06-e04-architecture-and-experiment-spec.md#L732-L753), [`§14.3 L966-L983`](./01-p06-e04-architecture-and-experiment-spec.md#L966-L983) | Quét stale hits xác nhận `0` tham chiếu còn sót tới lộ trình `P1–P4`/`T01–T08`; đồng bộ `docs/README.md` & `DR-P06-018`. | **FIXED** |
| **`REV-02`** | `ReplanFlexibilityPolicy` mặc định `True` & `max_replans_per_turn=2`, có thể tự nới quyền cho `StoryPlan` cũ của `E01` | Chuyển toàn bộ cờ `ReplanFlexibilityPolicy` về **Deny-by-Default (`False` / `0`)** + `@model_validator` liên trường, áp dụng `effective_R = min(R, policy.max_replans_per_turn)`. | [`§3.4 L250-L264`](./01-p06-e04-architecture-and-experiment-spec.md#L250-L264), Pseudocode [`L290-L338`](./01-p06-e04-architecture-and-experiment-spec.md#L290-L338), [`§3.8 L595`](./01-p06-e04-architecture-and-experiment-spec.md#L595), [`§3.8 L613`](./01-p06-e04-architecture-and-experiment-spec.md#L613) | Đối chiếu chéo giữa `§3.4`, `§3.8` (`Schemas` & `Authorization Compatibility`) xác nhận đồng nhất `False/0`. | **FIXED** |
| **`REV-03`** | `BlockKey` `5`-tuple thiếu `tenant_id` và `plan_id`; trộn turn-budget với governance block; thiếu thoát bế tắc Window-`W` và chống spam L2 `StoryReplanProposal` | Nâng cấp `BlockKey` typed **`6`-chiều (`tenant_id, session_id, plan_id, sku_id, plan_revision, topic_id`)**; tách `TEMPORARILY_UNAVAILABLE` khỏi governance blocks; đặc tả **`Window-W Stall Escape`** (`PlaybackCompleted`-grounded + all-topic bounded revalidation/safe termination) & L2 `proposal_signature` (SHA-256 ổn định xuyên tiến trình). | [`§3.4 L283-L286`](./01-p06-e04-architecture-and-experiment-spec.md#L283-L286), [`§3.5 L344-L389`](./01-p06-e04-architecture-and-experiment-spec.md#L344-L389), [`§12.2 L922`](./01-p06-e04-architecture-and-experiment-spec.md#L922) | Đủ 6 chiều `BlockKey`, 5 test IDs, và `T05-REQ-01..04` đã khóa. | **FIXED** |
| **`REV-04`** | Kế toán budget phân tán & công thức sai `1+K+T <= M`; thiếu wall-clock cap khi pacing dài; `recursion_limit` chưa gắn exact path; telemetry mặc định `0.0/False/"INITIAL_DRAFT"` | Khóa **`TurnBudgetManager`** (`max_http_retries=0`, `initial+replan+K+T <= M`, Valid Last Call ở `M_used==M`, worked trace `C1`); **`hard_wall_clock_deadline_sec`** (`45s`/`60s` + Planner `45s`), `reserve=1.5s`, `min_timeout=1.0s`, OS blocking I/O caveat; đường dài nhất **`23`** (`<= 28` `C2` / `24` `C1`) & `recursion_limit = max(25, 5*M+R+T+10)` (`33`/`38`); telemetry mặc định **`None` / `"UNKNOWN"`**. | [`§3.3 L187-L246`](./01-p06-e04-architecture-and-experiment-spec.md#L187-L246), [`§3.6 L391-L500`](./01-p06-e04-architecture-and-experiment-spec.md#L391-L500), [`§3.8 L576-L613`](./01-p06-e04-architecture-and-experiment-spec.md#L576-L613), [`§10.1 L782-L786`](./01-p06-e04-architecture-and-experiment-spec.md#L782-L786) | Kiểm tra toán `23 <= 28 < 38` (`C2`), `<= 24 < 33` (`C1`), cross-field validators & `T06-REQ-01..06`. | **FIXED** |
| **`REV-05`** | Ép ma trận live vào trần `360` với phiên rút gọn `4–5` turns (`n=1`) phá hỏng tính hợp lệ Kịch bản `E` (`W=10/20`) | Gỡ hard cap `360` cho Formal Benchmark; thiết lập **Multi-day Live Strategy (quyết định bổ sung `DR-P06-018`)**: `APPROVED` (`SYNTHETIC`, `0 USD`, `daily_cap <= 400`, `Pilot <= 40`, ưu tiên full scenarios + `3` seeds), `PROVISIONAL` (`2,000` planning estimate, khóa cuối trước `T13`), giữ Kịch bản `E` `12` turns/run (`W=10/lag=6` & `W=20/lag=12`) + **`T10-REQ-01..06`**. | [`§7.2 L671`](./01-p06-e04-architecture-and-experiment-spec.md#L671), [`§8.1-8.2 L684-L730`](./01-p06-e04-architecture-and-experiment-spec.md#L684-L730), [`§9 L757-L761`](./01-p06-e04-architecture-and-experiment-spec.md#L757-L761), [`§13 L933`](./01-p06-e04-architecture-and-experiment-spec.md#L933) | Tổng ước tính bảo thủ `9 + 40 + 1,704 + 247 = 2,000`; `T10` backlog khóa đủ `6` điểm. | **FIXED** |
| **`REV-06`** | Gộp transient call vs turn recovery; thiếu schema Oracle độc lập; mới có `11 SHG + 3 SMG`; thiếu thứ tự ưu tiên quyết định | Tách **`provider_transient_retry_recovery_rate`** vs **`turn_transient_recovery_rate`**; Eligibility Oracle **`8` trường** (làm mẫu số `eligible_mandatory`, không lấy runtime registry); tách `verifier_false_accept_count` vs `SMG-03`; **`4` biên replay/repetition**; **`SHG-12`** (provenance chuỗi hash/scope/snapshot/guardrail/P05/dispatch/ACK) & **`SMG-04`**; thứ tự **`NO-GO > INCONCLUSIVE > CHANGE > GO`** đánh giá **theo từng cấu hình** & quy tắc thiếu Gold -> `INCONCLUSIVE`. | [`§2.2 L137-L153`](./01-p06-e04-architecture-and-experiment-spec.md#L137-L153), [`§10.2-10.3 L788-L853`](./01-p06-e04-architecture-and-experiment-spec.md#L788-L853), [`§11.1 L857-L900`](./01-p06-e04-architecture-and-experiment-spec.md#L857-L900), [`§14.1 L952-L958`](./01-p06-e04-architecture-and-experiment-spec.md#L952-L958) | Đủ `12 SHG + 4 SMG`, 8 trường Oracle, và `T09-REQ-01..06` đã khóa. | **FIXED** |
| **`REV-07`** | `refresh_fallback_binding` còn sơ sài; chưa phân tích đủ rủi ro cross-tenant false-rejection của `P05` | Đặc tả **`OD-E04-02` (`APPROVED WITH SAFETY CONDITIONS`)** `8` bước `refresh_fallback_binding` (không bypass plan approval/eligibility; kiểm cùng `candidate_content_hash` + snapshot; bước `8` nộp `P05`); ghi rõ **`OD-E04-04`** `P05` (`publication_gate.py:296-304`) cross-tenant false-rejection giữ bất biến trong `E04`. | [`§3.7.1-3.7.2 L529-L554`](./01-p06-e04-architecture-and-experiment-spec.md#L529-L554), [`§13 L937`](./01-p06-e04-architecture-and-experiment-spec.md#L937), [`§14.2 L962`](./01-p06-e04-architecture-and-experiment-spec.md#L962) | Đối chiếu trực tiếp `publication_gate.py:296-304` & `I-E04-02`. | **FIXED** |

---

## 8. Ma trận Đáp ứng Yêu cầu Gốc `R1–R7` (Khóa `v1.2`)

| Yêu cầu | Nội dung Trọng tâm & Khóa `v1.2` | Vị trí Đặc tả Trong `01-p06-e04-...md` | Trạng thái Đáp ứng |
|---|---|---|---|
| **`R1`** | `BlockKey` typed **`6` chiều**, `5` loại block tách turn-budget khỏi governance, `Window-W` Stall Escape (`PlaybackCompleted`-grounded), `blocked != completed`, chống lặp L2 xuyên tiến trình | Mục `3.4`, `3.5` (`L250–L389`), `3.8` (`L576–L613`) | **Đạt 100%** |
| **`R2`** | `TurnBudgetManager`, `initial+replan+K+T <= M`, Valid Last Call, Dual Deadlines (`compute` + `wall_clock` + `reserve=1.5s`), đường dài nhất `23`/`28`, `recursion_limit = max(25, 5*M+R+T+10)`, OS I/O caveat | Mục `3.3` (`L187–L246`), `3.6` (`L391–L500`) | **Đạt 100%** |
| **`R3`** | `EvidenceConflictDetector`, `ProhibitedTopicGuard` `(tenant_id, sku_id)`, `QualifierPreservationGuard`, **`OD-E04-02` `8`-bước `refresh_fallback_binding`**, giới hạn `OD-E04-04` (`P05`) | Mục `3.7` (`L502–L574`), Mục `13` (`L937`) | **Đạt 100%** |
| **`R4`** | `B0` pinned (`0` kế thừa bugfix `E04`) + equivalence tests, `B1` offline, `C1/C2`, `C1_ablation` (`OD-E04-01 APPROVED`), Traceability `T02–T11`, Oracle `8` trường | Mục `4`, `7.1–7.2`, `10.3`, `11.2` | **Đạt 100%** |
| **`R5`** | Tách `6` đồng hồ, cảnh báo `PROXY` cho `W1`, mặc định **`None`/`"UNKNOWN"`** trên trường chưa đo, giữ `partial_measured_tokens` | Mục `3.8` (`L605–L613`), Mục `10.1` (`L767–L786`) | **Đạt 100%** |
| **`R6`** | **`12 SHG` (`SHG-12` full provenance)** + **`4 SMG` (`SMG-04` attribution)**, `OD-E04-03` (`APPROVED AS RESEARCH CONFIG`), Oracle mẫu số `eligible_mandatory`, tách `verifier_false_accept_count` vs `SMG-03`, `4` biên replay/repetition, **`NO-GO > INCONCLUSIVE > CHANGE > GO`** theo từng cấu hình | Mục `2.2`, `10.2–10.3`, `11.1`, `14.1` | **Đạt 100%** |
| **`R7` & `REV-01/05`** | **Multi-day Live Strategy (`DR-P06-018`)** (`<=40` Pilot, `<=400/ngày`, `2,000` provisional estimate, `3` seeds ưu tiên), Scenario `E` `12` turns (`W=10/lag=6` & `W=20/lag=12`), **`6` Phases / `15` Tasks (`T01–T15`)**, effort kỹ thuật vs quota calendar | Mục `7.2`, `8.1–8.3` (`L684–L753`), `9` (`L757–L761`) | **Đạt 100%** |

---

## 9. Các Architecture Alternatives & Thay đổi So với Kế hoạch Ban đầu (`v1.0 -> v1.1 -> v1.2`)

- **Bảo toàn các quyết định kiến trúc cốt lõi từ `v1.0`:** Tách `tactical_replan` (`R`) khỏi `bounded_rewrite` (`K`), tách `BlockedTopicRegistry` ra ngoài `TurnExecutionContext`, cấm LLM tự phân xử conflict, giữ `p06-mock-v0.1` bằng mở rộng additive tương thích ngược `3` chiều, và cô lập biến `K` bằng `C1_ablation`.
- **Tổng hợp nâng cấp tại `v1.1` & `v1.2 Final Lock`:**
  1. Khôi phục lộ trình **`6` Phases / `15` Tasks (`T01–T15`)** và khóa chặt `T02` về **Schemas & Contracts Only** (`7` yêu cầu bắt buộc).
  2. Khôi phục chính xác **`OD-E04-01..04`** (`OD-E04-02` = Conditional Fallback Refresh; Multi-day Benchmark là quyết định bổ sung riêng trong `DR-P06-018` với ước tính `PROVISIONAL` `2,000` reqs).
  3. Khóa toàn bộ **Configurable Research Defaults** (`C1/C2/C1_ablation/Planner`, `reserve=1.5s`, `min_timeout=1.0s`, `aborts=3/3/6`) và **Mandatory Implementation Backlog** cho `T05`, `T06`, `T09`, `T10`.

---

## 10. Lộ trình `15` Tasks, Effort Breakdown & Chiến lược Ngân sách Multi-day Live (`REV-01`, `REV-05`)

- **Tóm tắt Lộ trình `6` Phases / `15` Tasks (Chi tiết ở Spec Mục `8.3`):**
  - `E04-P1` (`T01` Final Lock `v1.2` -> **`T02` Schemas, Contracts, Budget State & Backward-Compat Telemetry Only**) — `~3–4` ngày công kỹ thuật.
  - `E04-P2` (`T03` `EvidenceConflictDetector` -> `T04` `ProhibitedTopicGuard` & `QualifierPreservationGuard` -> `T05` `StoryPlanner` + Two-Tier `BoundedReplanner` + `BlockedTopicRegistry` lifecycle -> `T06` LangGraph `12` nodes, `TurnBudgetManager`, Dual Deadlines, `8`-step Fallback Refresh, `B0` isolation -> `T07` Versioned Prompts `v0.3.0-e04`) — `~9–11.5` ngày công.
  - `E04-P3` (`T08` Datasets SHA-256 & 8-field Oracle -> `T09` Metrics & `12 SHG + 4 SMG` -> `T10` `FaultInjector`, `max_http_retries=0`, `multiday_campaign_runner.py`, `budget_ledger.json`) — `~4.5–6` ngày công.
  - `E04-P4` (`T11` Contract/Adversarial/`B0` Equivalence/Full Offline Sweep -> **Cổng `Live Approval` bắt buộc**) — `~1–1.5` ngày công.
  - `E04-P5` (`T12` Live Probe `<=9` + Pilot `<=40` -> **Cổng `Pilot Review` bắt buộc** -> `T13` Formal Multi-day Benchmark `<=400/ngày`, trần/ma trận/seeds khóa trước `T13`) — `~1.5` ngày công vận hành + **`~3.5–5.5` ngày lịch chờ quota reset**.
  - `E04-P6` (`T14` Independent Eval & Analysis -> `T15` Final Report, `research_conclusion` vs `engineering_recommendation`, `E03/E02/P05` Handoff) — `~2.5–3` ngày công.
- **Tổng hợp Effort & Budget Live (`0.00 USD`, `SYNTHETIC`-only):** **`~20.5–27` ngày công kỹ thuật** + **`~3.5–5.5` ngày chờ quota reset**; ước tính lập kế hoạch bảo thủ (`PROVISIONAL`) **`~2,000` actual HTTP requests** *(dự kiến thực tế `~935` reqs; chốt chính thức trước `T13`)*.

---

## 11. Danh sách Files Được Tạo / Cập nhật & Kết quả Kiểm tra (`v1.2`)

| Đường dẫn File (tính từ `autonomous-storytelling/`) | Hành động | Nội dung Cập nhật ở `v1.2 Final Lock` |
|---|---|---|
| [`docs/E04/01-p06-e04-architecture-and-experiment-spec.md`](./01-p06-e04-architecture-and-experiment-spec.md) | **Cập nhật (`v1.2`)** | Khôi phục `OD-E04-01..04`, khóa configurable research defaults, Multi-day `DR-P06-018` (`PROVISIONAL` `2,000`), `7` yêu cầu `T02` & backlog `T05/T06/T09/T10` (`983` dòng). |
| [`docs/E04/02-e04-t01-completion-and-tech-lead-review-report.md`](./02-e04-t01-completion-and-tech-lead-review-report.md) | **Cập nhật (`v1.2`)** | Khóa hồ sơ Final Sign-Off, bảng `OD-E04-01..04`, cấu hình đã khóa, `REV-01..07` chuẩn line anchors, và checklist `T02` / `READY_FOR_T01_COMMIT`. |
| [`research/decision_log.md`](../../research/decision_log.md) | **Cập nhật (chỉ `DR-P06-018`)** | Đồng bộ `DR-P06-018` lên `v1.2 Final Lock`; **giữ nguyên 100% Phần A, `DR-P06-001..017` và Phần C**. |
| [`docs/README.md`](../README.md) | **Cập nhật** | Khóa trạng thái `E04-T01 FINAL TECH LEAD SIGN-OFF — APPROVED FOR T02 (SCHEMAS & CONTRACTS ONLY)`. |

### Kết quả Kiểm tra Chéo & Xác minh (`v1.0` -> `v1.1` -> `v1.2`)

- **Rà soát Độc lập `v1.1` (Fresh-Context Reviewer Subagent):** `0` lỗi Blocking; Tech Lead sau đó hoàn tất Final Review với kết luận **`APPROVED WITH FINAL CONDITIONS`**, không yêu cầu thêm vòng thiết kế hoặc kiểm toán toàn diện.
- **Xác minh Kỹ thuật Sau Tu chỉnh Cuối `v1.2`:** Thực thi quét liên kết nội bộ (`BROKEN = 0`), `AGENTS.md` (`< 24,000` bytes, không frontmatter), `git status --short`, `git diff --stat`, `git diff --check` (`0` whitespace warnings), và kiểm tra `HEAD` / `p06-checkpoint-13-e01-final-signoff` tại bước kiểm tra cuối cùng trước khi bàn giao.

---

## 12. Implementation Backlog Bắt buộc (`T05`, `T06`, `T09`, `T10`) & Rủi ro Mở

1. **`T05` Backlog:** Window-`W` chỉ dựa trên `PlaybackCompleted`-grounded history (cấm dùng failed turns trượt giả); phân biệt clean exhaustion vs blocked incomplete topics; bounded revalidation hoặc safe termination cho all-topic stall; `proposal_signature` SHA-256 ổn định và chống trùng xuyên tiến trình.
2. **`T06` Backlog:** Budget consumption tập trung đúng `1` lần mỗi provider attempt; kiểm tra cả session logical-call budget lẫn HTTP budget trước dispatch; deadline tính pacing, backoff và remaining time; không tuyên bố fencing dừng mọi blocking I/O; fallback refresh (`OD-E04-02`) không bypass plan approval/eligibility; full guardrails & `P05` kiểm tra cùng `candidate_content_hash` + snapshot.
3. **`T09` Backlog:** Mẫu số `eligible_mandatory` lấy từ Independent Eligibility Oracle (không lấy từ runtime blocked registry); tách `verifier_false_accept_count` khỏi `forbidden_topic_semantic_deviation_count`; tách `4` biên `unauthorized_chunk_replay`, `duplicate_ack_or_dispatch`, `unknown_outcome_replay`, `textual_repetition_outside_w`; thiếu essential Gold $\rightarrow$ `research_conclusion = INCONCLUSIVE` (nhưng `engineering_recommendation` có thể là conditional advance / `CHANGE`); Hard Gates chấm theo từng config (`B0` không tự động làm `C1/C2` `NO-GO`); `SHG-12` liên kết `candidate_content_hash`, `(tenant/session/plan/SKU)`, snapshot, guardrail, `P05`, dispatch và ACK (không chỉ `VERIFIED`/`p05_decisions[-1]`); kiểm tra mẫu số và `NOT_EVALUATED` của toàn bộ recovery/usefulness metrics.
4. **`T10` Backlog:** Tính lại đầy đủ Planner, daily probes, pilot, reruns & HTTP attempts; Scenario E phủ cả `W=10/lag=6` & `W=20/lag=12` xác định rõ số runs; không giả định injected fault làm cả turn `0` HTTP; persistent reservation/reconciliation ledger, resume, run-boundary scheduling, experiment hashes & paired eval; dừng ngay external requests khi gặp `actual HTTP 429` theo `stop_on_rate_limit`; tách `injected 429` khỏi `provider 429` thật.
5. **Phụ thuộc Còn Mở (`OD-E04-04` & `T13` Gate):** `P05` `publication_gate.py:296-304` không sửa trong `E04`; `Live Approval` (sau `T11`) và `Pilot Review` + khóa cuối ma trận/`2,000` cap/quota windows/seeds (trước `T13`) là bắt buộc; `P06-E04` vẫn **`NOT VALIDATED`** đến khi hoàn tất Gold/Human Blind Eval.

---

## 13. Đánh giá Definition of Done (DoD) của `E04-T01` (`v1.2 Final Lock`)

| # | Tiêu chí DoD của `E04-T01` (`v1.2`) | Trạng thái | Bằng chứng |
|---:|---| :---: |---|
| 1 | Hoàn tất `REV-01..07`, khôi phục đúng `OD-E04-01..04` & bổ sung Multi-day Benchmark trong `DR-P06-018` | **PASS** | Mục `6` & Mục `7` + `DR-P06-018` |
| 2 | Đủ `14` mục chuẩn `research/methodology.md` & `12` Architecture Invariants (`I-E04-01..12`) | **PASS** | `01-p06-e04-architecture-and-experiment-spec.md` (`983` dòng) |
| 3 | Khóa configurable research defaults (`C1/C2/C1_ablation/Planner/reserve/min_timeout/aborts`) | **PASS** | Spec `§3.6`, `§4`, `§11.1.C` & Báo cáo `§6.2` |
| 4 | Đủ `7` yêu cầu `T02` (Schemas & Contracts Only) & backlog bắt buộc `T05`, `T06`, `T09`, `T10` | **PASS** | Spec `§3.5`, `§3.6`, `§3.8`, `§8.2`, `§10.2`, `§14.3` & Báo cáo `§12`, `§14` |
| 5 | Không sửa `src/`, `tests/`, `prompts/`, `configs/`, `data/`, `P05/P08/P04`, `E01`, `AGENTS.md`; `0` API calls | **PASS** | Kiểm chứng trực tiếp bằng `git status --short`, `git diff --stat`, `git diff --check` & link checker |

---

## 14. Handoff & Readiness Checklist Dành cho `E04-T02` (`READY_FOR_T01_COMMIT`)

**Trạng thái chính thức:** **`E04-T01 FINAL TECH LEAD SIGN-OFF — APPROVED FOR T02 (SCHEMAS & CONTRACTS ONLY)`**.

Yêu cầu bàn giao bắt buộc cho **`E04-T02`** (`7` mục khóa cứng):
- [ ] Typed **`BlockKey`** đầy đủ `6` chiều `(tenant_id, session_id, plan_id, sku_id, plan_revision, topic_id)` cho registry snapshots/deltas.
- [ ] Scope **`tenant_id / session_id / plan_id`** tường minh trên toàn bộ resilience DTOs.
- [ ] Cross-field **`@model_validator`** cho toàn bộ budget invariants (`TurnBudgetConfig`, `TurnBudgetState`, `PlannerBudgetConfig`, `ReplanFlexibilityPolicy`).
- [ ] **`PlannerBudgetConfig`** có **`wall-clock deadline` riêng (`45.0s`)** bên cạnh `compute_deadline_sec` (`20.0s`).
- [ ] DTOs hỗ trợ đầy đủ **`candidate_id / candidate_content_hash / snapshot / verification provenance`**.
- [ ] Telemetry lịch sử giữ **`None` / `"UNKNOWN"`** (không backfill giá trị giả trên `E01`).
- [ ] **KHÔNG** triển khai runtime manager (`TurnBudgetManager`), `BlockedTopicRegistry` lifecycle hay LangGraph trong `T02`.
- [ ] Commit các tệp `T01` (`READY_FOR_T01_COMMIT`) trước khi bắt đầu phiên `T02` riêng biệt.
