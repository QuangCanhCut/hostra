# Báo cáo Kiểm định Độc lập, Khắc phục & Hồi quy Ngoại tuyến `P06-E04-T06` Phase C (Gate C Handoff)

- **Phân hệ:** `P06 — Sales Intelligence & Autonomous Storytelling` (`experiments/sales-intelligence/autonomous-storytelling/`)
- **Giai đoạn / Nhiệm vụ:** `E04-P3` — `P06-E04-T06` Phase C (*Independent Verification, Adversarial Testing, Minimal Remediation, Offline Regression & Gate C Handoff*)
- **Ứng viên kiểm định:** Bản **B-II** tại baseline `15 M + 35 ??` trên nhánh `research/p06-autonomous-storytelling`
- **Ngày hoàn tất báo cáo:** `2026-12-06`
- **Kết luận Gate C:** **`NEEDS_DECISION`** *(chưa thể đóng sign-off cuối do tồn tại `DECISION-TL-01..05` và các tài liệu nguồn ngoài repo chưa hiện diện để chốt toàn bộ bảng truy vết 28 tiêu chí)*
- **Trạng thái kiểm chứng sản phẩm:** **`PRODUCTION VALIDATION: NOT VALIDATED`** *(100% kiểm thử ngoại tuyến với fake clock, fake transport, fake playback bus và offline fixtures; `0` lời gọi provider/API/LLM thật)*

> [!IMPORTANT]
> **Ràng buộc phạm vi & an toàn Git đã tuân thủ tuyệt đối:**
> - **KHÔNG** thực hiện `git add`/stage, `commit`, `tag`, `push`, `stash`, `reset`, `clean`, hoặc tự chuyển sang `T07`. Git index trống 100% trước và sau Phase C.
> - **KHÔNG** chỉnh sửa bất kỳ tệp thuộc vùng bảo vệ: `../knowledge-verification/` (`P05`), `P07`/`P08`/`P04`, `src/p06/schemas/*`, `src/p06/agent/deps.py`, toàn bộ tệp `E01`, và toàn bộ test lịch sử `T02–T05`.
> - **KHÔNG** gọi provider/API/LLM thật; toàn bộ tệp tạm chạy test đều dùng `.pytest_cache/` (tự dọn) hoặc thư mục scratch ngoài cây Git.

---

## 1. Tóm tắt Điều hành (`Executive Summary`)

1. **C0 (Xác nhận đúng ứng viên B-II):** Branch `research/p06-autonomous-storytelling`, `HEAD` và tag `p06-e04-t05-final-signoff` cùng trỏ tới commit `185ee51a8ce206acb5580292cd86a7000462e0a6`; `p06-checkpoint-13-e01-final-signoff` trỏ tới `d2b9d1cc76b0d794900247e23951b8327a2e50d7`; Git index trống; diff khởi điểm đúng **`15 M + 35 ?? = 50` tệp** (chưa có tài liệu `T06`). Bộ test baseline C0 thu thập **`786` tests** (`6.10s`, exit=`0`); lần chạy full suite ban đầu trên C0 ghi nhận `1 failed, 785 passed, 2 warnings` trong `240.84s` (ca lỗi duy nhất `test_cross_session_worker_pool_ownership_and_executor_close_lifecycle` là flake tải CPU, đạt `1 passed in 4.62s` khi chạy cô lập) kèm 2 cảnh báo Pydantic lịch sử trên T05.
2. **C1 & C2 (Rà soát độc lập + Tái hiện đối kháng trên C0 nguyên bản):** Hai reviewer `code-reviewer` (`pro`, chế độ **chỉ đọc**) đều trả verdict `REQUEST CHANGES`. Hai bộ kiểm thử đối kháng C2 (`23` test cases) chạy trên ứng viên C0 chưa vá tái hiện thành công **`15 failed, 8 passed in 26.67s`** (exit=`1`), khóa bằng chứng BEFORE cho `F-C1-01..14` và `F-C1-16`.
3. **C3 & C4/C4b/C4c (Khắc phục tối thiểu & Tái kiểm tra độc lập):** Đã vá toàn bộ lỗi tái hiện cùng các phát hiện C4 `#1..#6.5` (giữ 2 trade-off có chủ đích trong `DECISION-TL-05` để không chạm vùng bảo vệ `src/p06/agent/deps.py` và bảo toàn ca `r_2a01`). Reviewer độc lập mới `C4` (`a16d6bdd-d5d4-45c7-84b8-5fc8f444a5d4`, `pro`, chỉ đọc) bắt thêm **1 lỗi `[MAJOR]` hồi quy** trong bản vá `#6.4` tại `_common.py` (`StrictDurationSec` `ValidationError` khi lời thoại > `30.0s`) ở vòng C4b; sau khi sửa tối thiểu và bổ sung ca test `> 30.0s`, vòng **C4c trả phán quyết `APPROVE` (`0 BLOCKING / 0 MAJOR`)**.
4. **C5 (Hồi quy ngoại tuyến cuối cùng — KHÔNG sửa code/test sau thời điểm chạy):**
   - Bộ C2 đối kháng (`23` cases): **`23 passed in 44.26s`** (exit=`0`).
   - Toàn bộ bộ `T06 + Ollama`: **`188 passed in 173.66s (0:02:53)`** (exit=`0`).
   - Toàn bộ phân hệ `P06` offline: **`809 passed, 2 warnings in 350.09s (0:05:50)`** (exit=`0`, `0` fail, `0` error, `0` skip, `0` xfail; chỉ còn 2 cảnh báo Pydantic serializer lịch sử ở T05).
5. **Chuyển Tech Lead (`NEEDS_DECISION`):** Đề xuất Tech Lead xem xét và phê duyệt **`DECISION-TL-01..05`** cùng đối chiếu các tài liệu ngoài repo còn thiếu trước khi cấp final sign-off hoặc mở `T07`.

---

## 2. Kết quả C0 — Xác nhận Ứng viên B-II & Mốc Baseline

| Hạng mục kiểm tra | Kỳ vọng (Prompt / Spec) | Kết quả thực tế quan sát | Trạng thái |
| :--- | :--- | :--- | :---: |
| **Branch hiện hành** | `research/p06-autonomous-storytelling` | `research/p06-autonomous-storytelling` | ĐẠT |
| **`HEAD` commit** | `185ee51a8ce206acb5580292cd86a7000462e0a6` | `185ee51a8ce206acb5580292cd86a7000462e0a6` | ĐẠT |
| **Tag `p06-e04-t05-final-signoff^{commit}`** | `185ee51a8ce206acb5580292cd86a7000462e0a6` | `185ee51a8ce206acb5580292cd86a7000462e0a6` | ĐẠT |
| **Tag `p06-checkpoint-13-e01-final-signoff^{commit}`** | `d2b9d1cc76b0d794900247e23951b8327a2e50d7` | `d2b9d1cc76b0d794900247e23951b8327a2e50d7` | ĐẠT |
| **Git Index (`git diff --cached --name-status`)** | Trống | Trống (trước C0 và sau C6) | ĐẠT |
| **Trạng thái file C0 (`--porcelain=v1 --untracked-files=all`)** | `15 M + 35 ?? = 50`, chưa có tài liệu T06 | Đúng `15 M + 35 ?? = 50` thuộc `src/p06/` và `tests/`, chưa có doc T06 | ĐẠT |
| **Đối chiếu SHA-256 với §10 báo cáo B-II** | Đối chiếu từng path & SHA-256 | Báo cáo B-II 12 mục không có trong repo -> ghi nhận giới hạn `DECISION-TL-03` | `OPEN` |
| **Collection C0 (chưa vá)** | `786` tests (`629` lịch sử + `157` T06) | `786 tests collected` (`6.10s`, exit=`0`) | ĐẠT |
| **Full pytest C0 (chưa vá)** | `786 passed`, `2` cảnh báo Pydantic §11 | `1 failed, 785 passed, 2 warnings in 240.84s` (exit=`1`): 1 CPU-load flake `test_cross_session_worker_pool_ownership_and_executor_close_lifecycle` (chạy cô lập `1 passed in 4.62s`); đúng `2` cảnh báo Pydantic T05 | ĐÃ GIẢI TRÌNH |

---

## 3. Phân vai & Giới hạn Rà soát Độc lập (`C1`, `C4`, `C4b`, `C4c`)

Theo yêu cầu minh bạch vai trò đọc code vs chạy lệnh:

| Vòng rà soát | Tác nhân / Conversation ID | Quyền hạn thực thi | Phạm vi đọc | Phán quyết & tóm tắt |
| :--- | :--- | :--- | :--- | :--- |
| **C1 — Graph & Budget** | `code-reviewer` (`pro`), [`fde253e9`](conversation://fde253e9-2d10-4b13-8a70-90ff19a07162) | **READ-ONLY** (`read_file`, không sửa file, không chạy lệnh `git`/`pytest`) | Spec `01-...md`, T02/T05 contracts, `src/p06/agent/e04/*`, `src/p06/providers/*`, `tests/unit/e04/test_t06_*` | **`REQUEST CHANGES`** (`2 BLOCKING`, `6 MAJOR`, `2 MINOR`, `1 DECISION_NEEDED`) |
| **C1 — Safety, Fallback & Runner** | `code-reviewer` (`pro`), [`646c59c1`](conversation://646c59c1-b787-47ae-81c0-2946d8e5b4f9) | **READ-ONLY** (`read_file`, không sửa file, không chạy lệnh `git`/`pytest`) | Spec `01-...md`, T03/T04 reports, `adapters/*`, `fallback_refresh.py`, `verification_pipeline.py`, `runner/*`, `tests/.../test_t06_*` | **`REQUEST CHANGES`** (`3 BLOCKING`, `4 MAJOR`, `2 MINOR`, `2 DECISION_NEEDED`) |
| **C4 / C4b / C4c — Tái rà soát sau vá** | `code-reviewer` (`pro`), [`a16d6bdd`](conversation://a16d6bdd-d5d4-45c7-84b8-5fc8f444a5d4) | **READ-ONLY** (`read_file` trên source, test và patch diff ngoài Git; không chạy `git`/`pytest`) | Toàn bộ `src/p06/*` bị sửa ở C3/C4, patch `c3_diff_src.patch`, 2 tệp test đối kháng C2 | **C4:** `REQUEST_CHANGES` (`2 BLOCKING`, `3 MAJOR`, `5 MINOR`) → **C4b:** `REQUEST_CHANGES` (`#1..#6.5` ĐẠT/ghi nhận, bắt thêm **1 `[MAJOR]` mới** ở `_common.py > 30.0s`) → **C4c:** **`APPROVE`** (`0 BLOCKING`, `0 MAJOR`) |
| **Điều phối, Viết test C2, Vá & Chạy lệnh** | Tác nhân chính (`main`) | Read/Write & Command Execution (offline `.venv`) | Toàn bộ repo & logs | Viết 2 bộ test C2 (`23` cases), tái hiện BEFORE, thực hiện vá C3/C4/C4c, chạy toàn bộ `pytest` và `git`/SHA-256 verification. Không gắn nhãn "độc lập" cho phần tự kiểm tra của tác nhân chính. |

---

## 4. Kiểm kê Tài liệu Thiếu Ngoài Repo & Ma trận Truy vết Gọn

### 4.1. Tài liệu tham chiếu chưa có tệp vật lý trong repository

Các tài liệu sau được nhắc trong lệnh giao nhiệm vụ Phase C nhưng **không tồn tại trong workspace `hostra-ai`**, nên phần đối chiếu từng mã gốc ngoài repo được giữ ở trạng thái **`OPEN`** hoặc **`PARTIAL`** (`DECISION-TL-03`):

1. Báo cáo **B-II 12 mục** (bao gồm bảng SHA-256 tại **§10** và log baseline/cảnh báo tại **§11**).
2. Tài liệu quyết định **Gate A (`GA-T06-01..08`)** và **Gate B-I (`GBI-T06-01..08`)**.
3. Danh mục **Quyết định & Change Requests T06 (`D-T06-01..10`, `CR-T06-01..03`)**.
4. Bảng **Checklist 28 tiêu chí gốc** của Tech Lead.

### 4.2. Ma trận truy vết hợp nhất (gom nhóm theo cụm bằng chứng)

| Nhóm tiêu chí / Hợp đồng | Phạm vi tài liệu gốc trong & ngoài repo | Bằng chứng đã xác minh trong Phase C (Code + Test) | Trạng thái | Ghi chú / Phần còn `OPEN` |
| :--- | :--- | :--- | :---: | :--- |
| **`T06-REQ-01` & Nhóm Đồ thị 12-Node, Failure Router, Termination** | `docs/E04/01-...md` (§3.3–3.6), `D-T06-*` *(thiếu)*, `GA/GBI-T06-*` *(thiếu)* | `routing.py`, `failure_routing.py`, `graph.py`, `nodes/*`; `test_c2_m6_*` (`8` tests PASSED) + `test_t06_graph_routing_and_termination.py` | `PARTIAL` | Hành vi code & 12-node/7-level/T-1/T-2 PASS; công thức `5+4M+R+2T` chờ `DECISION-TL-01`; mã `GA/GBI/D-T06` ngoài repo chưa thể đối khớp |
| **`T06-REQ-02` & Ngân sách `TurnBudgetManager`, Dual Deadlines, Backoff, Provider Pool** | `docs/E04/01-...md` (§3.6.2–3.6.3, §4), `src/p06/schemas/resilience.py`, `CR-T06-*` *(thiếu)* | `budget_manager.py`, `provider_executor.py`, `providers/{base,ollama_provider,gemini_provider}.py`; `test_c2_m7_*` (`5` tests PASSED) | `PARTIAL` | `reserve/commit/release`, `max_http_retries=0`, pacing lock, stress 2 phiên & late worker PASS; sai khác biên pre-backoff chờ `DECISION-TL-02` |
| **`T06-REQ-03`, `I-E04-01..05` & An toàn CP1→CP2→CP3, TOCTOU, T03/T04 Guards** | `docs/E04/01-...md` (§3.7), `04-...md` (T03), `05-...md` (T04) | `trusted_evidence_bridge.py`, `verification_pipeline.py`, `check_guardrails.py`, `verify_p05.py`; `test_c2_m8_*` (`3` tests PASSED) | `PARTIAL` | Spy `PlaybackBus` `0` bẩn, Case A/B/C, `original_candidate` rewrite (`<=30s` & `>30s`) PASS; thiếu CAS atomic xuyên biên P04/P05 chờ `DECISION-TL-05` |
| **`T06-REQ-04`, `OD-E04-02` & 8-Bước `FallbackRefreshService` + Default 3 SKU** | `docs/E04/01-...md` (§3.7.1, `OD-E04-02`), `06-...md` (`T05`) | `fallback_refresh.py`, `safe_fallback.py`, `session_runner.py:_build_e04_default_fallbacks_by_sku`; `test_c2_m9_*` (`3` tests PASSED) | `PARTIAL` | Đủ 8 bước, chặn in-place mutation không bump kv (`F-C1-11`), cap refresh (`F-C1-13`), 3 SKU `product_education_10m` PASS; `e01_formal_v1` & boundary `deps.py` chờ `DECISION-TL-04/05` |
| **`T06-REQ-05`, `I-E04-06..12` & `SessionRunner` Abort `3/3/6`, ACK, R5 Telemetry, Stall/L2** | `docs/E04/01-...md` (§10, §11), `src/p06/planning/bounded_replanner.py` | `recovery_state.py`, `session_runner.py`, `evidence_collector.py`, `emit_advisory_proposal.py`; `test_c2_m10_*` (`3` tests PASSED) + `test_c2_m6_f_c1_01/02` | `PARTIAL` | `3/3/6`, ACK `UNKNOWN`, `F-C1-01..04`, 5 trường R5 + `partial_measured_tokens` PASS; nhánh `not turn_res.draft_attempts` (`#6.2`) chờ `DECISION-TL-05` |
| **`T06-REQ-06` & Cô lập `B0`, Parity CP13** | `docs/E04/01-...md` (§1, §3.1, §14) | `runner/config.py`, `manifest.py`, `session_runner.py`; `test_c2_m11_b0_*` + `test_t06_b0_isolation_and_hash_parity.py` | `PARTIAL` | CP13 SHA-256 `ec1ef40213c8769bfd2c6dfdd2616824e24c5204d82643435f3fbe985bcd55fa` khớp, 0 node E04 trong B0; `replan_policy` & trường `null`/`"UNKNOWN"` trong JSON run B0 chờ `DECISION-TL-05` |
| **B-II §10/§11, `GA-T06-01..08`, `GBI-T06-01..08`, `D-T06-01..10`, `CR-T06-01..03`, Checklist 28 tiêu chí** | Ngoài repository *(chỉ nhắc tên trong lệnh Phase C)* | Chưa có tệp trong repo để đối chiếu 1-1 | **`OPEN`** | Yêu cầu Tech Lead cung cấp / gắn kèm trong `DECISION-TL-03` nếu cần truy vết 100% từng mã |

> **Kiểm tra rủi ro mock-bypass (Mục 5):** Trong kiểm định C2 và sau rà soát C4 (#5), đã loại bỏ mọi mock bỏ qua tầng xác minh thật: `test_c2_m8_f_c1_14_bounded_rewrite_passes_original_candidate_to_guardrails` chạy `run_e04_storytelling_turn` thật với spy pass-through lên `E04VerificationPipeline.run_guardrails`; `test_c2_m8_toctou_spy_playback_bus_zero_dirty_candidates_and_one_happy_path` gắn spy pass-through trên `MockPlaybackAckBus.dispatch_turn` qua entry point công khai `run_experiment`; `test_c2_m7_f_c1_08_and_09_...` kiểm tra `OllamaLocalProvider` và `GeminiRestClient` qua `httpx.MockTransport` chứ không stub method cấp cao.

---

## 5. Tổng hợp Phát hiện BEFORE / AFTER (`F-C1-*`, `C4`, `C4b`)

Lần chạy tái hiện BEFORE trên ứng viên C0 nguyên bản (`pytest -vv` hai tệp C2, `task-364`): **`15 failed, 8 passed in 26.67s`** (exit=`1`). Lần chạy AFTER sau bản vá cuối (`task-875`): **`23 passed in 44.26s`** (exit=`0`).

| Mã phát hiện | Nguồn & Mức độ | Tóm tắt nguyên nhân trên ứng viên trước vá | Bằng chứng BEFORE (`task-364` / C4) | Tệp đã sửa | Bằng chứng AFTER (`task-875` / `a16d6bdd`) |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **`F-C1-01`** | C1 `fde253e9` (`BLOCKING`) | `StallEvaluationState` sau revalidation không được ghi ngược vào `E04RecoveryStateManager` liên-lượt; đồng thời timestamp ACK test chuẩn hóa theo `occurred_at`. | **FAIL** (`test_c2_m6_f_c1_01_stall_revalidation_persists_across_turns`) | `recovery_state.py`, `nodes/_common.py`, `nodes/plan_chunk.py`, `nodes/tactical_replan.py` | **PASS** (`can_revalidate(...) is False` ở lượt kế tiếp) |
| **`F-C1-02`** | C1 `fde253e9` (`MAJOR`) | Trên Valid Last Call (`remaining_logical_calls == 0`), Case A / `SWITCH_TOPIC` rẽ nhầm hoặc rơi `advisory_proposals` (`0 == 1`). | **FAIL** (`test_c2_m6_f_c1_02_valid_last_call_case_a_emits_l2_advisory_proposal`: `assert 0 == 1`) | `nodes/emit_advisory_proposal.py`, `nodes/check_guardrails.py` | **PASS** (`len(advisory_proposals) == 1`, `REPLAN_L2_ESCALATED`, `auto_activate_permitted is False`) |
| **`F-C1-03`** | C1 `646c59c1` (`BLOCKING`) | Khi SKU #1 `should_terminate=True` nhưng vẫn xuất `FALLBACK_PREAPPROVED`, `SessionRunner` không chuyển sạch sang SKU #2 hoặc tính sai abort (`assert 1 == 0`). | **FAIL** (`test_c2_m10_f_c1_03_should_terminate_with_fallback_switches_sku_cleanly`) | `runner/session_runner.py` | **PASS** (`skus_spoken == [SKU_HONEY, SKU_TEA]`, `total_aborts == 0`, `FALLBACK_USED`) |
| **`F-C1-04`** | C1 `646c59c1` (`MAJOR`) | `ProviderCallRecord` bị rơi 5 trường R5 (`call_seq_id=None`, `call_role=UNKNOWN`, `is_injected_fault=None`, `is_actual_http_request=None`, `late_result_discarded=None`) và thiếu `partial_measured_tokens`. | **FAIL** (`test_c2_m10_f_c1_04_r5_telemetry_fields_and_partial_measured_tokens`: `assert None == 1`) | `runner/evidence_collector.py`, `runner/session_runner.py` | **PASS** (đủ 5 trường R5, `partial_input_tokens=120`, `unavailable_calls_count=1`) |
| **`F-C1-05`** | C1 `fde253e9` (`BLOCKING`) | Lỗi `P5` pre-entry cộng dồn `transient_retries_used + pre_entry_p5_retries_used` làm cạn sớm một lượt thử và khiến `T=2` không phục hồi được (`SAFE_ABORT_NO_CANDIDATE != VERIFIED_READY`). | **FAIL** (`test_c2_m7_f_c1_05_pre_entry_p5_on_t2_does_not_double_count`) | `budget_manager.py`, `provider_executor.py`, `nodes/transient_retry.py`, `routing.py` | **PASS** (`VERIFIED_READY`, tách pre-entry vs post-entry trên `T=2`; đồng thời làm `test_c2_m6_compiled_graph...` đạt `25/29/25` thay vì `13/14/14` ở BEFORE) |
| **`F-C1-06`** | C1 `fde253e9` (`MAJOR`) | P1 (`RIGHTS_REVOKED`, `SKU_INELIGIBLE`, v.v.) tại `verify_p05` rẽ thẳng `safe_fallback` không qua `emit_advisory_proposal`. | **FAIL** (`test_c2_m6_f_c1_06_p1_at_verify_p05_routes_via_emit_advisory_proposal`) | `failure_routing.py`, `routing.py`, `nodes/verify_p05.py`, `nodes/emit_advisory_proposal.py` | **PASS** (qua `emit_advisory_proposal` cả khi `allow_replan=False/True`, `OWNER_ACTION_REQUIRED`, `should_terminate=True`, cả P4 `SKU_LEVEL`) |
| **`F-C1-07`** | C1 `fde253e9` (`MAJOR`) | Hòa đồng mức P4 (`T03 UNCERTAIN_AMBIGUOUS` + `T04 Case A POLICY_PROHIBITED`) làm mất `triggers_tactical_replan` / `preserves_confirmed_governance_fact`. | **FAIL** (`test_c2_m6_concurrency_of_7_failure_levels_and_f_c1_07_p4_tie`: `assert False is True`) | `verification_pipeline.py`, `failure_routing.py` | **PASS** |
| **`F-C1-08`** | C1 `fde253e9` (`MAJOR`) | `OllamaLocalProvider` và `GeminiRestClient` chưa gắn đúng `status_code` (HTTP `401/403/404`), làm `E04FailureClassifier` phân loại nhầm sang `P5_TRANSIENT_PROVIDER` thay vì `P2_AUTH_CONFIG_RATE_OR_SESSION_QUOTA`. | **FAIL** (`test_c2_m7_f_c1_08_and_09_...`: `P5 != P2`) | `providers/ollama_provider.py`, `providers/gemini_provider.py` | **PASS** |
| **`F-C1-09`** | C1 `fde253e9` (`MAJOR`) | `GeminiAPIProvider`/`GeminiRestClient` thiếu đồng hồ pacing đơn điệu truyền ngoài hoặc khóa chống TOCTOU khi 2 phiên gọi đồng thời. | **FAIL** (`test_c2_m7_f_c1_08_and_09_...`) | `providers/base.py`, `providers/gemini_provider.py` | **PASS** (pacing >= `4.0s` khi 2 thread đồng thời, `estimate_projected_pacing_sec() == 4.5s`) |
| **`F-C1-10`** | C1 `fde253e9` (`MAJOR`) | Đã được B-II giữ đúng hành vi kiểm admission trước `apply_replan_intent` ở `tactical_replan` (thiếu `M`/`B_LLM` giữ `R` nguyên vẹn, không vào `draft_chunk`). | **PASS sẵn trên C0** (`test_c2_m7_f_c1_10_...`), tiếp tục gia cố ở C4 (`#3`) | `nodes/tactical_replan.py` | **PASS** |
| **`F-C1-11`** | C1 `646c59c1` (`BLOCKING`) | `FallbackRefreshService` cho phép `VERIFIED_DIRECT` khi dữ kiện trọng yếu bị sửa **in-place** không tăng `knowledge_version` (`price_vnd`/`weight_spec`). | **FAIL** (`test_c2_m9_f_c1_11_verified_direct_catches_in_place_material_mutation_without_version_bump`) | `guardrails/fallback_refresh.py` | **PASS** |
| **`F-C1-12`** | C1 `646c59c1` (`MAJOR`) | `SessionRunner` gọi `CP3` không truyền `draft_role` từ `draft_chunk`, khiến `OPENING`/`TRANSITION_BRIDGE` phi-dữ-kiện bị từ chối oan. | **FAIL** (`test_c2_m8_f_c1_12_non_factual_opening_or_transition_bridge_passes_cp3`: `[None] != [OPENING]`) | `runner/session_runner.py`, `verification_pipeline.py` | **PASS** (`seen_cp3_roles == [StoryChunkRole.OPENING]`) |
| **`F-C1-13`** | C1 `646c59c1` (`BLOCKING`) | `FallbackRefreshService.select_or_refresh_fallback` chưa hỗ trợ tham số `max_refresh_attempts` (`TypeError` trên C0) và giới hạn thử lại `>= 2` fallback stale / `CP3` với `max_refresh_attempts=0`. | **FAIL** (`TypeError: unexpected keyword argument 'max_refresh_attempts'`) | `guardrails/fallback_refresh.py`, `verification_pipeline.py`, `nodes/safe_fallback.py` | **PASS** (`verify_calls == ["fb-stale-1"]`; `cp3.admitted is True` khi `max_refresh_attempts=0`) |
| **`F-C1-14`** | C1 `646c59c1` (`MAJOR`) | `bounded_rewrite` truyền thiếu `original_candidate` sang `check_guardrails` khiến QPG mất ngữ cảnh câu gốc ban đầu. | **FAIL** (`test_c2_m8_f_c1_14_...`: `assert [None] and None is not None`) | `nodes/_common.py`, `nodes/bounded_rewrite.py`, `nodes/check_guardrails.py` | **PASS** (`seen_originals[-1].text == initial_text` qua `run_e04_storytelling_turn`) |
| **`C4 #1`** | C4 `a16d6bdd` (`BLOCKING`) | `emit_advisory_proposal` & `tactical_replan` chỉ kiểm chuỗi `"ELIGIBILITY"`, bỏ sót `"RIGHTS_INACTIVE"`, `"PRESENTER_RIGHTS_REVOKED"`, `"CONSENT_REVOKED"` trong `affects_entire_sku`. | Phát hiện khi đọc patch C3 | `failure_routing.py`, `nodes/emit_advisory_proposal.py`, `nodes/tactical_replan.py` | **ĐẠT (`APPROVE`)** ở C4b/C4c (`is_sku_ineligibility_failure`) |
| **`C4 #2`** | C4 `a16d6bdd` (`BLOCKING`) | Nhánh vào `emit_advisory_proposal` có thể hoàn trả `L1_TACTICAL_REPLAN` không thực thi được nếu không ép `replans_used=max(bs.replans_used, eff_r)`, hoặc thiếu `ctx.last_failure.affects_entire_sku`. | Phát hiện khi đọc patch C3 | `nodes/emit_advisory_proposal.py` | **ĐẠT (`APPROVE`)** ở C4b/C4c + nâng cấp test `test_c2_m6_f_c1_06...` |
| **`C4 #3`** | C4 `a16d6bdd` (`MAJOR`) | `tactical_replan` làm rơi metadata block/advisory khi `not adm.admitted`; `plan_chunk` đặt `ctx.should_terminate = True` quá rộng cho mọi mã từ chối thay vì `adm.reason_code.startswith("SESSION_")`. | Phát hiện khi đọc patch C3 | `nodes/tactical_replan.py`, `nodes/plan_chunk.py` | **ĐẠT (`APPROVE`)** ở C4b/C4c |
| **`C4 #4`** | C4 `a16d6bdd` (`MAJOR`) | `safe_fallback` không trừ `ctx.fallback_refresh_attempts_used` khỏi `max_refresh_attempts`; ngân sách giữa `AGENT` boundary và `CP3` boundary dùng `max_fallback_refreshes_per_boundary` độc lập vì `AgentTurnResult` thuộc `src/p06/agent/deps.py` (protected). | Phát hiện khi đọc patch C3 | `nodes/safe_fallback.py` (`deps.py` giữ nguyên) | **ĐẠT** theo trade-off `DECISION-TL-05` tại C4b/C4c |
| **`C4 #5`** | C4 `a16d6bdd` (`MAJOR`) | Test `F-C1-06` chưa test cả `allow_replan=True` / `P4 SKU_LEVEL`; test `F-C1-14` chưa chạy đồ thị E2E thật. | Phát hiện khi đọc test C2 | Hai tệp test C2 | **ĐẠT** ở C4b/C4c |
| **`C4 #6.1..6.5`** | C4 `a16d6bdd` (`5 MINOR`) | `#6.1` thiếu `status_code=exc.status_code` ở `gemini_provider.py:1286`; `#6.3` getter `max_total_outstanding_workers` thiếu `_lock`; `#6.4` lưu `original_draft_candidate` cả khi rớt `OVER_MAX_DURATION_SEC`; `#6.5` lớp `_MutatingProvider` dư; `#6.2` giữ `not turn_res.draft_attempts` cho `r_2a01`. | Phát hiện khi đọc patch C3 | `gemini_provider.py`, `provider_executor.py`, `nodes/_common.py`, test C2 | `#6.1,#6.3,#6.5` **ĐẠT**; `#6.2` **TRADE-OFF** (`DECISION-TL-05`) |
| **`C4b #6.4-reg`** | C4b `a16d6bdd` (`MAJOR`) | Dời `SpeechCandidate(...)` lên trước `if duration_eval.exceeds_limit:` gây crash `StrictDurationSec` `ValidationError` khi lời thoại > `30.0s` (`MAX_CHUNK_DURATION_SEC`). | Phát hiện ở vòng C4b khi đọc `_common.py` | `nodes/_common.py`, `test_t06_phase_c_adversarial_safety_runner_b0.py` | **ĐẠT (`APPROVE`)** ở C4c (`very_long_text` > `30.0s` PASS không `ValidationError`) |

---

## 6. Kiểm định Chuyên sâu Theo Từng Hạng mục Kỹ thuật (`C2 Mục 6–11`)

### 6.1. Đồ thị 12 Node, 7 Mức Failure Router, Cận dừng & LangGraph `recursion_limit` (Mục 6)

1. **Cấu trúc đồ thị & Router ưu tiên:** `build_e04_storytelling_graph()` biên dịch đủ chính xác `12` `E04_CANONICAL_NODES` (`load_context`, `plan_chunk`, `draft_chunk`, `transient_retry`, `bounded_rewrite`, `check_repetition`, `check_guardrails`, `verify_p05`, `tactical_replan`, `emit_advisory_proposal`, `safe_fallback`, `finalize_candidate`), đủ 7 mức `E04FailurePriority` (`P1`→`P7`), xử lý đúng hòa đồng mức `P4` (`F-C1-07`), T04 Case A/B/C và 2 cổng ngắt `T-1`/`T-2`.
2. **Giải thích lý do công thức cũ `5 + 4M + R + T` đổi thành `5 + 4M + R + 2T`:**
   - Trong đồ thị đã biên dịch, mỗi lượt hợp lệ có thể tiêu thụ tối đa `M` logical calls (`draft_chunk` / `bounded_rewrite`), mỗi lần sinh + kiểm tra đi tối đa `4` bước cơ sở (`draft -> CR -> CG -> VP` hoặc chu trình tương đương) + `5` node khung (`load_context`, `plan_chunk`, lần rẽ kết thúc `safe_fallback`, `finalize_candidate`, v.v.) + `R` lần `tactical_replan` + tối đa `T` lần ghé `transient_retry` khi lỗi xảy ra **sau** khi `commit_logical_call` đã tiêu thụ `M`.
   - Tuy nhiên, khi lỗi hạ tầng `P5` xảy ra **trước entry của provider** (`pre-entry`, trước khi `TurnBudgetManager.commit_logical_call` trừ `M`), cạnh đồ thị vẫn đi cặp `draft_chunk -> transient_retry -> draft_chunk` (tốn **+2** node visits cho mỗi lần pre-entry `P5`: một lần `transient_retry` và một lần quay lại `draft_chunk` mà **không** tiêu thụ `M`). Sau khi tách bộ đếm pre-entry `P5` khỏi post-entry retry (xem `F-C1-05`), mỗi `T` chỉ cho phép tối đa `1` lần quay lại mà vẫn giữ nguyên `M` slot cho chu trình 4-node bình thường, nâng cận trên lý thuyết thêm `+T` lượt thành `5 + 4M + R + 2T`.
   - **Phân biệt node visits vs `recursion_limit` của LangGraph:** Trong LangGraph `StateGraph`, một đường đi tuần tự gồm $N$ node thực thi (`len(node_trace) == N`) cần $N$ super-step của các node cộng 1 bước chuyển tiếp cuối vào `END`, do đó nếu đặt `recursion_limit = N` sẽ ném `GraphRecursionError` và bắt buộc đặt `recursion_limit >= N + 1` (đã chứng minh trực tiếp trên `StateGraph` 6 node: `limit=6` ném `GraphRecursionError`, `limit=7` pass).

3. **Bảng đối chiếu Preset thực tế (`TurnBudgetConfig`) vs B-II & Spec v1.2 (`DECISION-TL-01`):**

| Preset | `(M, R, T, K)` | Spec v1.2 Bound / Limit (`5+4M+R+T`) | B-II Bound / Limit (`5+4M+R+2T`) | Đo thực tế trên Graph đã compile (AFTER) | Ghi chú |
| :--- | :---: | :---: | :---: | :---: | :--- |
| **`B1`** | `(1, 0, 0, 0)` | `9` / `25` | `9` / `25` | Công thức khớp `9 / 25` | `T=0`, hai công thức trùng nhau |
| **`C1`** | `(4, 2, 1, 1)` | `24` / `33` | **`25` / `34`** | **`25` node visits** (`trace[-3:] = [emit_advisory_proposal, safe_fallback, finalize_candidate]`) | Cần pre-entry P5 trên `draft_chunk` mới chạm `25 > 24` |
| **`C2`** | `(5, 2, 1, 2)` | `28` / `38` | **`29` / `39`** | **`29` node visits** | Đạt đúng cận B-II `29` |
| **`C1_ablation`** | `(5, 2, 1, 1)` | `28` / `38` | `29` / `39` | **`25` node visits (`<= 29`)** | Do `K=1` (giống `C1`) nhưng `M=5`: `C1_ablation` chỉ tối đa `25` node visits khi không lặp rewrite lần 2 |

### 6.2. Ngân sách, Retry, Biên Pre-Backoff & Provider Pool (Mục 7)

1. **`reserve/commit/release`, `max_http_retries=0`, `effective_timeout`:** Đã xác nhận `max_http_retries=0` trên cả Ollama & Gemini (`provider_capabilities().max_http_retries_enforced_zero is True`), `effective_timeout = min(timeout_provider, B_LLM)`, tách bạch logical calls vs `actual_http_requests`.
2. **Biên Pre-Backoff dùng Fake Clock (`Dc=15.0, Dw=45.0, reserve=1.5, min_call=1.0, t_backoff=0.25`):**
   - Ngay dưới biên ở `budget_manager.py`: `Ec = 12.26s` (`rem_compute - 0.25 - 1.5 = 0.99 < 1.0`) → `BACKOFF_DEADLINE_EXHAUSTED`, **`0` lần sleep**, **`0` lần send**.
   - Đúng tại biên trên code hiện hành: `Ec = 12.25s` (`15.0 - 12.25 - 0.25 - 1.5 = 1.00 >= 1.0`) → cho phép `sleep(0.25s)`, sau khi thức kiểm tra lại `re-admission` để chặn nếu thời gian thực trôi thêm làm hụt `B_LLM`.
   - **Sai khác với công thức Prompt Mục 7 (`DECISION-TL-02`):** Công thức mục 7 là $\min(D_c - E_c,\; D_w - E_w - t_{\text{backoff}}) - 1.5 \ge 1.0$ (không trừ $t_{\text{backoff}}$ khỏi $D_c - E_c$, cho biên `Ec_edge = 12.50s`), trong khi `TurnBudgetManager._compute_remaining_times_unlocked` (`budget_manager.py:867-876`) trừ `backoff_sec` ở **cả hai** vế `rem_compute` và `rem_wall`, lệch `0.25s` ở test edge.
3. **Stress đồng thời có giới hạn ngoại tuyến:** 2 phiên (`sess-1`, `sess-2`) dùng chung 1 `provider` qua `threading` + `late worker` sau timeout/close → `8 + 8 = 16` kết quả rời rạc, `coordinator` commit đúng `8/8`, dọn pool sạch sẽ khi `close()`.

### 6.3. Safety Pipeline TOCTOU, Fallback 8 Bước & 3-SKU Default Fallback (Mục 8–9)

1. **TOCTOU Spy tại `PlaybackBus.dispatch_turn()`:** Đột biến giữa `CP1→CP2` (lúc LLM đang chạy) và giữa `CP2→CP3` (`pre_dispatch_hook`) đều bị chặn **100%** (`dispatched == []`, `0` candidate bẩn tới bus), đường happy path sạch phát đúng `1` candidate với `EARLY_COMPLETION`.
2. **Khoảng trống đồng bộ `CP3 -> PlaybackBus.dispatch_turn()`:** Sau khi `CP3` đọc snapshot và duyệt, giữa bước kết thúc `CP3` và thời điểm thực thi/lưu trạng thái trên `PlaybackBus` ở production chưa có cơ chế atomic lease / CAS xuyên biên với `P04`/`P05` (hiện trong mock offline chỉ an toàn nhờ tuần tự single-thread trong `SessionRunner`).
3. **Bảng kiểm chứng Default E04 Fallback 3 SKU (`_build_e04_default_fallbacks_by_sku`, 0 LLM calls):**

| Bộ fixture / Kịch bản | `SKU-HONEY-01` | `SKU-TEA-02` | `SKU-MACADAMIA-03` | Ghi chú |
| :--- | :---: | :---: | :---: | :--- |
| **`e01` (`product_education_10m`)** | Hợp lệ (`<= 20` từ, `<= 8.0s`) | Hợp lệ (`<= 20` từ, `<= 8.0s`) | Hợp lệ (`<= 20` từ, `<= 8.0s`) | E2E `fallback_candidates=None` + 503 ở SKU #1 phát đúng 1 fallback, `provider_calls == 1`, `FALLBACK_USED` |
| **`e01_formal_v1` (`window_stress_12lag_3sku`)** | Sinh được dict nhưng chịu ràng buộc 5 safety slots | Sinh được dict nhưng chịu ràng buộc 5 safety slots | Sinh được dict nhưng chịu ràng buộc 5 safety slots | Có tới `5` safety slots khiến việc giữ đủ qualifiers có thể vượt ngưỡng `20` từ / `8.0s` khi `topic_independent=False` → **`DECISION-TL-04`** |

### 6.4. `SessionRunner` Abort `3/3/6`, ACK & `B0` Isolation / Hash Parity (Mục 10–11)

1. **Abort Counters (`SessionAbortThresholds` & `SessionRunner`):** Hỗ trợ đầy đủ ngưỡng mặc định `max_consecutive_logic_aborts = 3`, `max_consecutive_infra_aborts = 3`, `max_total_session_aborts = 6`; kiểm chứng thêm va chạm abort với `max_turns` và `ACK UNKNOWN` (`completed_topic_ids` không tăng, `mandatory_topic_coverage == 0.0`, `total_aborts == 1`, `MAX_TURNS_REACHED` ở `test_c2_m10_ack_unknown_and_collision_with_max_turns`), và reset / chuyển SKU sạch khi xuất `FALLBACK_PREAPPROVED` kèm `should_terminate=True` (`F-C1-03`).
2. **Cô lập `B0` & CP13 Parity:** Chạy `run_experiment` ở mode `B0` công khai khớp chính xác `story_plan_sha256 == ec1ef40213c8769bfd2c6dfdd2616824e24c5204d82643435f3fbe985bcd55fa` (CP13), vắng `"execution_mode"` trong `manifest.json`/`config.yaml`, 0 node E04 trong `graph_trace`. Tuy nhiên các JSON/JSONL chung của artifact run vẫn serial hóa `replan_policy` mặc định và một số field E04 ở trạng thái `null`/`"UNKNOWN"` → **`DECISION-TL-05`**.

---

## 7. Danh mục Quyết định Cần Tech Lead Xử lý Trước Gate C (`DECISION-TL-01..05`)

| Mã quyết định | Chủ đề & Bằng chứng đối kháng | Tác động & Đề xuất cho Tech Lead |
| :--- | :--- | :--- |
| **`DECISION-TL-01`** | **Cận dừng đồ thị & `recursion_limit`:** B-II nâng công thức từ `5+4M+R+T` (`max(25, 5M+R+T+10)`) trong Spec v1.2 lên `5+4M+R+2T` (`max(25, 5M+R+2T+10)`) -> `C1=25/34`, `C2=29/39`; thực tế `C1_ablation` (`K=1`) chỉ chạm tối đa `25` visits. LangGraph cũng đòi `recursion_limit >= N + 1` cho đồ thị $N$ node. | Tech Lead xác nhận chuẩn hóa sửa đổi `5+4M+R+2T` & `max(25, 5M+R+2T+10)` vào đặc tả Spec v1.2 (vì pre-entry P5 hợp lệ không trừ `M`), hoặc quy định lại cơ chế kế toán pre-entry P5. |
| **`DECISION-TL-02`** | **Công thức biên Pre-Backoff:** `TurnBudgetManager._compute_remaining_times_unlocked` trừ `t_backoff` vào **cả** `compute_deadline` lẫn `wall_clock_deadline` (`Ec_edge = 12.25s`), lệch `0.25s` so với công thức Prompt Mục 7 $\min(D_c-E_c,\; D_w-E_w-t_{\text{backoff}})-1.5 \ge 1.0$ (`Ec_edge = 12.50s`). | Tech Lead chọn giữ hành vi bảo thủ hiện tại (an toàn vì backoff đồng thời đốt wall-clock khi sleep, nhưng chặt hơn `0.25s` trên compute budget) hoặc tách chỉ trừ `t_backoff` ở vế `wall_clock`. |
| **`DECISION-TL-03`** | **Tài liệu nguồn thiếu ngoài repository:** Báo cáo B-II 12 mục (§10 SHA-256, §11 baseline), `GA-T06-01..08`, `GBI-T06-01..08`, `D-T06-01..10`, `CR-T06-01..03`, và checklist 28 tiêu chí không có tệp trong workspace. | Tech Lead cung cấp/gắn kèm bộ hồ sơ chuẩn để đóng các dòng đang **`OPEN`**/**`PARTIAL`** trong ma trận truy vết trước khi ký final sign-off. |
| **`DECISION-TL-04`** | **`e01_formal_v1` & `Case A` placement:** `e01_formal_v1` có tới `5` safety slots khiến default fallback dưới ngưỡng `20` từ / `8.0s` khi `topic_independent=False` gặp áp lực nội dung; đồng thời `ProhibitedTopicGuard Case A` chạy tại `check_guardrails` sau 1 LLM call thay vì chặn sớm tại `plan_chunk` như Spec §3.7.2. | Tech Lead quyết định: (a) có cho phép cấu hình `topic_independent=True` có kiểm soát hay nới trần độ dài cho `e01_formal_v1` ở `T10–T13`; (b) có cần kiểm `Case A` thêm ngay tại `plan_chunk` ở bước kế tiếp không. |
| **`DECISION-TL-05`** | **3 Trade-off biên kiến trúc & bảo vệ hợp đồng đã giữ nguyên ở Phase C:** (1) `CP3 -> PlaybackBus.dispatch_turn()` chưa có atomic lease/CAS xuyên biên sang `P04`/`P05`; (2) `B0` run artifacts vẫn serial hóa `replan_policy` mặc định & field E04 `null`/`"UNKNOWN"`; (3) Do `src/p06/agent/deps.py` (`AgentTurnResult`) bị khóa bảo vệ, `AGENT` boundary và `CP3` boundary dùng `max_fallback_refreshes_per_boundary` độc lập (`C4 #4`), và `session_runner.py:1581` giữ điều kiện `not turn_res.draft_attempts` để bảo toàn `LOGIC_SAFE_ABORT` cho ca lịch sử `r_2a01` (`C4 #6.2`). | Tech Lead quyết định xem 3 trade-off này có được chấp nhận cho `T06` trước khi tích hợp liên-module ở `T09`/`T10` hay không. |

---

## 8. Kết quả Hồi quy Ngoại tuyến Cuối cùng (`C5`)

> Mọi lệnh dưới đây được thực thi **sau khi kết thúc 100% mọi chỉnh sửa code và test**, tại thư mục làm việc (`CWD`): `g:\PTIT TL\P_Inovation\hostra-ai\experiments\sales-intelligence\autonomous-storytelling`, dùng Python `g:\PTIT TL\P_Inovation\hostra-ai\.venv\Scripts\python.exe`, `0` lời gọi mạng/API thật.

| Lần chạy | Lệnh thực thi | Exit Code | Kết quả thực tế | Thời gian | Cảnh báo thực tế |
| :--- | :--- | :---: | :--- | :---: | :--- |
| **1. Bộ đối kháng C2** (`task-875`) | `& 'g:\PTIT TL\P_Inovation\hostra-ai\.venv\Scripts\python.exe' -m pytest -vv tests/unit/e04/test_t06_phase_c_adversarial_graph_budget.py tests/integration/e04/test_t06_phase_c_adversarial_safety_runner_b0.py` | **`0`** | **`23 passed`** (`0 failed, 0 error, 0 skip, 0 xfail`) | `44.26s` | Không |
| **2. Toàn bộ `T06 + Ollama`** (`task-881`) | `& 'g:\PTIT TL\P_Inovation\hostra-ai\.venv\Scripts\python.exe' -m pytest -q <all test_t06_*.py + test_e04_e01_backward_compatibility.py + *ollama*.py>` | **`0`** | **`188 passed`** (`0 failed, 0 error, 0 skip, 0 xfail`) | `173.66s` (`0:02:53`) | Không |
| **3. Full `P06` offline** (`task-890`) | `& 'g:\PTIT TL\P_Inovation\hostra-ai\.venv\Scripts\python.exe' -m pytest -q` | **`0`** | **`809 passed`** (`0 failed, 0 error, 0 skip, 0 xfail`) | `350.09s` (`0:05:50`) | **Đúng `2` cảnh báo Pydantic serializer** lịch sử trong `tests/unit/e04/test_t05_independent_planner_adversarial.py` (`tier='unit_test'`) |

---

## 9. Danh sách Thay đổi & Checksum `SHA-256` + Vệ sinh Repository (`C6`)

- **Kiểm tra vùng bảo vệ:** `0` thay đổi tại `../knowledge-verification/` (`P05`), `P07`/`P08`/`P04`, `src/p06/schemas/*`, `src/p06/agent/deps.py`, toàn bộ tệp `E01` và test lịch sử `T02–T05`.
- **Kiểm tra tệp tạm/Git:** `git diff --cached --name-status` rỗng; `git diff --check` exit code `0`; toàn bộ tệp tạm pytest nằm dưới `.pytest_cache/` (ngoài danh sách tracked/untracked chuẩn); patch trung gian lưu ngoài Git tại thư mục artifact scratch.
- **Lưu ý checksum:** Bảng dưới đây ghi `SHA-256` (`Get-FileHash -Algorithm SHA256`, chữ thường) của toàn bộ **`15 M + 37 ?? = 52` tệp code & test** tính trước khi ghi 2 tệp tài liệu C6 (`docs/E04/07-...md` và `docs/README.md`). Checksum của chính `07-...md` và `docs/README.md` sau khi lưu xong được kiểm tra và báo trực tiếp trong tin nhắn bàn giao Gate C để tránh tự tham chiếu vòng.

### 9.1. Tệp `M` (`15` tệp sửa đổi từ B-II & Phase C)

| Trạng thái | SHA-256 | Đường dẫn tương đối từ repo root |
| :---: | :--- | :--- |
| `M` | `9bd15ed560ebaeb413644ea6ed5bdc993bcee5ae11dd387cd481590c9ec4d208` | `experiments/sales-intelligence/autonomous-storytelling/src/p06/adapters/__init__.py` |
| `M` | `5e68751536a3639d4f0828ec0f56a4e17105c37aa6c44e42bc56abeebefa46fe` | `experiments/sales-intelligence/autonomous-storytelling/src/p06/adapters/interfaces.py` |
| `M` | `bf421928750cff1167e13c85f5267ba82e66173685f7fd5ab34c86a292c6eddd` | `experiments/sales-intelligence/autonomous-storytelling/src/p06/adapters/p05_knowledge_adapter.py` |
| `M` | `46b27cd5897e98ead47b29006b8e58f7f551222117a605bd989c71eafead9566` | `experiments/sales-intelligence/autonomous-storytelling/src/p06/agent/__init__.py` |
| `M` | `f5a1052ade3f0f757fdd1913468966c967f226d80fbb4803ce5f728a8a3ea258` | `experiments/sales-intelligence/autonomous-storytelling/src/p06/guardrails/__init__.py` |
| `M` | `f6cf00733807ec41bd2686970b966efacc5d1e74e4696ccc30294d661deb43b0` | `experiments/sales-intelligence/autonomous-storytelling/src/p06/providers/base.py` |
| `M` | `ab5f60bd06faa920257e5df2cdce79334a3a2518c969360b1e2230ce0ceef8ed` | `experiments/sales-intelligence/autonomous-storytelling/src/p06/providers/factory.py` |
| `M` | `c8a398ccde524aefd2c6d63fa9c535a561a0175b97ed08a8c8cc80816506fe53` | `experiments/sales-intelligence/autonomous-storytelling/src/p06/providers/gemini_provider.py` |
| `M` | `95bdc13ce609b8e543588b2f1e81203a224b298bbda8203d8787ad6dbd2a99a2` | `experiments/sales-intelligence/autonomous-storytelling/src/p06/providers/mock_provider.py` |
| `M` | `d619b488d56a87dbf39ffc9d3b28e98adb4c663de6f3f3f740759ab815ad7df4` | `experiments/sales-intelligence/autonomous-storytelling/src/p06/providers/ollama_provider.py` |
| `M` | `8065b72b86ae3c989041ca2f74f844e4a48194e10b0018fcb1f0bf5cef356eb4` | `experiments/sales-intelligence/autonomous-storytelling/src/p06/runner/__init__.py` |
| `M` | `1b8d0ad31b49bad353482bcb30c30cf7194d99ea221af2b4e7635429db94495e` | `experiments/sales-intelligence/autonomous-storytelling/src/p06/runner/config.py` |
| `M` | `0dff7b8e78602bc5c9745f4ba4f57acc9fe193c156136e9e4a1afcaa6a4bcf4d` | `experiments/sales-intelligence/autonomous-storytelling/src/p06/runner/evidence_collector.py` |
| `M` | `2b37c8fe70ef8929a2ecd12fc0f821eedeaf373d8aa4b598909eb570a7336c7e` | `experiments/sales-intelligence/autonomous-storytelling/src/p06/runner/manifest.py` |
| `M` | `f151a685593abe014b6fb164835ad9c8d490ced1768deada47a4aa211666631d` | `experiments/sales-intelligence/autonomous-storytelling/src/p06/runner/session_runner.py` |

### 9.2. Tệp `??` (`37` tệp: `35` tệp B-II + `2` tệp kiểm thử đối kháng C2)

| Trạng thái | SHA-256 | Đường dẫn tương đối từ repo root |
| :---: | :--- | :--- |
| `??` | `1009d52bf2662789c8b6e7bbc2238d94c612ccae3a61ecac8a353f2e60a8974a` | `experiments/sales-intelligence/autonomous-storytelling/src/p06/adapters/trusted_evidence_bridge.py` |
| `??` | `06a898233ad8fd18b708be742f6b2d6e92df6ac1b3a2693ed32b96c4239f15a8` | `experiments/sales-intelligence/autonomous-storytelling/src/p06/agent/e04/__init__.py` |
| `??` | `c6b570784d873a1a5f9e4487a531653e1cd7862e5880c4986cdcbe662642f8ad` | `experiments/sales-intelligence/autonomous-storytelling/src/p06/agent/e04/budget_manager.py` |
| `??` | `2469c2a056e28b7a9be1b9e4246f5dbf80c27da6c6e73e16137c4ed6f5589b69` | `experiments/sales-intelligence/autonomous-storytelling/src/p06/agent/e04/deps.py` |
| `??` | `4c7451b17754f7f46dc73f38f9792c9a6e39d155e64ce49183d8363983fac68a` | `experiments/sales-intelligence/autonomous-storytelling/src/p06/agent/e04/failure_routing.py` |
| `??` | `182c91c21581a5c3e2debd318df800df81fa6575bdc43d2da98678f58bb26639` | `experiments/sales-intelligence/autonomous-storytelling/src/p06/agent/e04/graph.py` |
| `??` | `a862b198430a95c03e364e5b81c22dadfcb51e17986d0078076a73fe8e93a309` | `experiments/sales-intelligence/autonomous-storytelling/src/p06/agent/e04/nodes/__init__.py` |
| `??` | `f83122dd3f31499ae8b88c866a86b2a5160f5d7571a908ee4a55bd6ee23b5d18` | `experiments/sales-intelligence/autonomous-storytelling/src/p06/agent/e04/nodes/_common.py` |
| `??` | `c23854bc0f254a70acab2a4f89bcc68b242fd0f92b07685a3076975ab1ff0d47` | `experiments/sales-intelligence/autonomous-storytelling/src/p06/agent/e04/nodes/bounded_rewrite.py` |
| `??` | `ce090318f97cf44928d8cd6796702cfa7f5a33fc3bbea46b60661cf30e0094aa` | `experiments/sales-intelligence/autonomous-storytelling/src/p06/agent/e04/nodes/check_guardrails.py` |
| `??` | `06e078735c2868ffe9fd851115b412999acf159617c82e43b39a985b0fd7df45` | `experiments/sales-intelligence/autonomous-storytelling/src/p06/agent/e04/nodes/check_repetition.py` |
| `??` | `f05d6d384ebee99c5dc1c5cd9c7470c2d4f55cb73ee599e4064c08d70702341a` | `experiments/sales-intelligence/autonomous-storytelling/src/p06/agent/e04/nodes/draft_chunk.py` |
| `??` | `386f22c3204fbc181f1f47f0e126aa2980b8018410d9e83a9f89a213c4d4459c` | `experiments/sales-intelligence/autonomous-storytelling/src/p06/agent/e04/nodes/emit_advisory_proposal.py` |
| `??` | `7b56cfbf2eaef0a8103d0a3358bf4f237f91aff54b0f8bdc19320f067c8071e9` | `experiments/sales-intelligence/autonomous-storytelling/src/p06/agent/e04/nodes/finalize_candidate.py` |
| `??` | `30bc8570ab68ebf837adfd211ef2b8ab7ad57d06f899c0755ff77c21409fd787` | `experiments/sales-intelligence/autonomous-storytelling/src/p06/agent/e04/nodes/load_context.py` |
| `??` | `e02fb8fb035be37f5d5c61bb218b8a350472f18035f74953465b939011fdd923` | `experiments/sales-intelligence/autonomous-storytelling/src/p06/agent/e04/nodes/plan_chunk.py` |
| `??` | `c5db2aae8b97f36e9f4d6425e16bee65ee6e50847d46a3b38f9696698e3a04b4` | `experiments/sales-intelligence/autonomous-storytelling/src/p06/agent/e04/nodes/safe_fallback.py` |
| `??` | `e59c628000d9f09ed61fd276ac5ab26e45c1aff889c6b2c7fa91828de596af64` | `experiments/sales-intelligence/autonomous-storytelling/src/p06/agent/e04/nodes/tactical_replan.py` |
| `??` | `b082e204e6afab950560a1847db247429c7002a368ececc7166de4b4051ba310` | `experiments/sales-intelligence/autonomous-storytelling/src/p06/agent/e04/nodes/transient_retry.py` |
| `??` | `eea1761227631e5b43a59979cc2fa490acb8b5a79545024b7cc57010c7c49619` | `experiments/sales-intelligence/autonomous-storytelling/src/p06/agent/e04/nodes/verify_p05.py` |
| `??` | `75b91181251b7a838089314db032803b5e4274ba7f0082e1be9bb7b00a95f394` | `experiments/sales-intelligence/autonomous-storytelling/src/p06/agent/e04/provider_executor.py` |
| `??` | `e2317ade1581194fb5214af7a828df7fb129dbdab8404b82b3f91e0cd63f3d5f` | `experiments/sales-intelligence/autonomous-storytelling/src/p06/agent/e04/recovery_state.py` |
| `??` | `dcf4fec2df55cf962db064e77b98f98533bfe2509521a8b2626f37e48351b20e` | `experiments/sales-intelligence/autonomous-storytelling/src/p06/agent/e04/routing.py` |
| `??` | `6063c63b1b6a9c97fd3f246e428cdfbe632b03f6a1012ca2181be888e35115e5` | `experiments/sales-intelligence/autonomous-storytelling/src/p06/agent/e04/verification_pipeline.py` |
| `??` | `efd3842b1c49a4657d035ee3e35fd9b9adb0fee881faa74deb5e5ed3f3ec3ab3` | `experiments/sales-intelligence/autonomous-storytelling/src/p06/guardrails/fallback_refresh.py` |
| `??` | `ac6205c13fc76fa41c134d83b7d510e6204204dc65d5252ffdef5b5c79e5c81c` | `experiments/sales-intelligence/autonomous-storytelling/tests/integration/e04/test_t06_b0_isolation_and_hash_parity.py` |
| `??` | `2fa39b9ab6d54e9623ea78428ac34c54267aa7fd4efab0760f94b4aeb45e2385` | `experiments/sales-intelligence/autonomous-storytelling/tests/integration/e04/test_t06_phase_c_adversarial_safety_runner_b0.py` *(Mới Phase C)* |
| `??` | `8e133cae6897187405889c4c1506914ef556983162b9b0d28fb8faeeb8f267cc` | `experiments/sales-intelligence/autonomous-storytelling/tests/integration/e04/test_t06_session_e2e_offline.py` |
| `??` | `0917db135cca76751f8aac539bc4e4b7fd467e881c124a7273a137ad959ab51d` | `experiments/sales-intelligence/autonomous-storytelling/tests/unit/e04/test_t06_fallback_refresh_integration.py` |
| `??` | `ac897ab1d8ce5ae7b179bcf4625e425613ee08d408b6de5e8c5e48f7bc22bd1c` | `experiments/sales-intelligence/autonomous-storytelling/tests/unit/e04/test_t06_foundation_integration.py` |
| `??` | `b381e9211125cbb5cc2a946c805bcb258d4ebea636151cc0a6d1bf9f8fadfb97` | `experiments/sales-intelligence/autonomous-storytelling/tests/unit/e04/test_t06_graph_routing_and_termination.py` |
| `??` | `f1edff7f42ba9626205bf06f83a2b632a88b19c438d2963ad691ce045cad4b68` | `experiments/sales-intelligence/autonomous-storytelling/tests/unit/e04/test_t06_phase_c_adversarial_graph_budget.py` *(Mới Phase C)* |
| `??` | `4722ee109b549d5cf7efe02f2edb91ddaa832ce71d0bafadb14a478f9a6d86cc` | `experiments/sales-intelligence/autonomous-storytelling/tests/unit/e04/test_t06_provider_timing_and_fencing.py` |
| `??` | `e1d4b639a061a2c0e39315d682060e68ef78e82a300150287d4258e49c307e65` | `experiments/sales-intelligence/autonomous-storytelling/tests/unit/e04/test_t06_recovery_state_and_baseline.py` |
| `??` | `3bd7070b514e5e670519409a55abe266ef6f01e1e76a767707ade00026a7884b` | `experiments/sales-intelligence/autonomous-storytelling/tests/unit/e04/test_t06_safety_pipeline_and_toctou.py` |
| `??` | `cc2feeea4acb215f7b595b2c9fbf8869c3667c637c057f2d358bda9820aac6cc` | `experiments/sales-intelligence/autonomous-storytelling/tests/unit/e04/test_t06_trusted_evidence_bridge.py` |
| `??` | `6e3e419c78f3f577a4d7bd3b4a9f3ebefa7b618701259a4442890e7586a8c1e6` | `experiments/sales-intelligence/autonomous-storytelling/tests/unit/e04/test_t06_turn_budget_and_session_admission.py` |

---

## 10. Kết luận Bàn giao Gate C

- **Phán quyết Gate C:** **`NEEDS_DECISION`** (`DECISION-TL-01..05`).
- **PRODUCTION VALIDATION:** **`NOT VALIDATED`**.
- **Hành động kế tiếp thuộc Tech Lead / Chủ repo:** Phê duyệt hoặc quyết định phương án cho `DECISION-TL-01..05`, đối chiếu hồ sơ ngoài repo (nếu cần chốt 28 tiêu chí), và thực hiện thủ công mọi thao tác Git (`git add`, `commit`, `tag`) hoặc mở khóa `T07` sau khi đồng thuận.
