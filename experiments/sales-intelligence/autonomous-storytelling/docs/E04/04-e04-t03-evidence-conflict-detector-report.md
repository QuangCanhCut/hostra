# Báo cáo Triển khai & Kiểm chứng Độc lập `P06-E04-T03` — `EvidenceConflictDetector`

- **Module:** `P06 — Sales Intelligence & Autonomous Storytelling`
- **Phase / Task:** `E04-P2` — Core Implementation / `T03` (`Phase A + B + C + Final Remediation`)
- **Branch:** `research/p06-autonomous-storytelling`
- **Baselines:** `Checkpoint 13` (`d2b9d1cc76b0d794900247e23951b8327a2e50d7`), `Checkpoint 14` (`5af3031f1e1712465b4d49b536e1bd4bd95ccd0b`)
- **Trạng thái:** **`E04-T03 FINAL CONDITIONS SATISFIED — READY_FOR_COMMIT`** · **`E04-P2 STATUS: IN PROGRESS`** · *Production validation: `NOT VALIDATED`*

---

## 1. Executive Summary & Task Status

Nhiệm vụ **`E04-T03`** xây dựng thành phần **`EvidenceConflictDetector`** thuần tất định (không sử dụng LLM) để phát hiện mâu thuẫn bằng chứng trước khi sinh/duyệt lời thoại qua cổng P05, đồng thời cung cấp giá trị chuẩn hóa bất biến sẵn sàng cho cache ở `T06`.

- **Phase A (Audit & Interface Lock):** Hoàn tất kiểm toán source `P05`, `SkuEvidenceView`, `P05KnowledgeAdapter`, dữ liệu thật `e01_verified_skus.json` và hợp đồng `T02`; khóa giao diện 2 giai đoạn và nhận phê duyệt Gate A (`D1–D4`, `FIX-A01..06`).
- **Phase B (Implementation):** Triển khai `evidence_normalization.py`, `evidence_conflict_detector.py`, mở rộng export additive tại [guardrails/__init__.py](../../src/p06/guardrails/__init__.py) và hoàn tất `34` developer test functions (`34/34` collected, `170/170` focused tests đạt); nhận phê duyệt Gate B.
- **Phase C (Independent Review, Remediation & Historical Offline Regression):** Tiếp nhận **18 findings** từ `code-reviewer` (`2 BLOCKING`, `9 MAJOR`, `5 MINOR`, `2 NOTE`) cùng ma trận khoảng trống hộp đen từ `test-engineer`; vá `F-01..F-16` và `F-18`, bổ sung bộ đối kháng/metamorphic/stress (`13` functions / `23` collected items), đạt xác nhận hậu sửa lỗi **`0 BLOCKING, 0 MAJOR`** và chạy Full Offline Regression pre-final: **`455/455 passed in 155.56s`** (`289 E01 + 109 T02 + 57 T03`).
- **Final Tech Lead Acceptance & Targeted Remediation (`FINAL-01..05`):** Xử lý dứt điểm toàn bộ 5 điều kiện nghiệm thu cuối (`FINAL-01` comparator/range cho `other_binding.stated_price_vnd`, `FINAL-02` semantic primary variant identity, `FINAL-03` calendar-aware `Decimal` months không quy đổi cứng `1 tháng = 30 ngày`, `FINAL-04` 5 xác minh/sửa ngữ nghĩa bao gồm `F-17` cross-SKU chunk mismatch & overlap flash window, `FINAL-05` đối soát toàn bộ traceability `C01–C20`, `C-REV-01..07`, `FINAL-01..05` và dọn sạch liên kết tài liệu); vượt qua focused fresh-context `code-reviewer` (`PASS WITH MINOR`, `0 BLOCKING, 0 MAJOR` — 3 điểm minor đã vá và test lại) và chạy **Final Full Offline Regression Suite sau lần sửa code cuối cùng: `465/465 passed in 139.04s`** (`398` historical tests bất biến + `67` collected T03 items từ `51` test functions).
- **Những điều chưa được chứng minh:** Kết quả offline đạt `465/465` **không** chứng minh accuracy thực tế ngoài tập dữ liệu/grammar thiết kế, không chứng minh zero false-negative trong tiếng Việt tự do toàn diện, không thay thế `PublicationGate` (P05) hay `QualifierPreservationGuard` (`T04`), và chưa đo SLA độ trễ end-to-end (`T06/T11`).

---

## 2. Git Pre-flight & Source Schema Audit

### 2.1 Xác minh Git & Baseline

| Hạng mục | Giá trị xác minh thực tế |
| :--- | :--- |
| Branch | `research/p06-autonomous-storytelling` |
| Base HEAD (`T02`) | `5af3031f1e1712465b4d49b536e1bd4bd95ccd0b` |
| `T01` Spec Lock Commit | `38860fec274afd1c21d9df85399cc4fd8c685d98` |
| Checkpoint 13 (`p06-checkpoint-13-e01-final-signoff`) | `d2b9d1cc76b0d794900247e23951b8327a2e50d7` (bất biến) |
| Checkpoint 14 (`p06-checkpoint-14-e04-p1-contracts`) | `5af3031f1e1712465b4d49b536e1bd4bd95ccd0b` (bất biến) |
| Historical Regression | `398/398` (`289 E01 + 109 T02`), giữ nguyên tuyệt đối không chỉnh sửa |

### 2.2 Source Mapping & Giới hạn Metadata Đã Kiểm toán

| Thuộc tính nghiệp vụ | Nguồn dữ liệu thực tế | Vị trí trong code | Giới hạn đã phát hiện & xử lý ở `T03` |
| :--- | :--- | :--- | :--- |
| Giá bán chính thức | `ProductFact.price_vnd` | [schemas.py](../../../knowledge-verification/schemas.py) / [interfaces.py#L99](../../src/p06/adapters/interfaces.py#L99) | Chỉ có một trường `price_vnd` (`CURRENT_SELLING_PRICE`), không có `regular_price`/`promo_price` riêng. |
| Quy cách / Định lượng | `ProductFact.weight_display` & text | [interfaces.py#L100](../../src/p06/adapters/interfaces.py#L100) | Văn bản lẫn định lượng bán và khẩu phần pha (`5g / 150ml`); không cho phép đổi `g ↔ ml`. |
| Hạn sử dụng | `ProductFact.expiry_display` & text | [interfaces.py#L101](../../src/p06/adapters/interfaces.py#L101) | Tách mốc `FROM_MFG`, `AFTER_OPENING`, `ABSOLUTE_DATE`; bảo toàn tháng lịch bằng `Decimal`, không mặc nhiên `1 tháng = 30 ngày`. |
| Chứng nhận OCOP | `EligibilitySnapshot` (`ocop_status`, `ocop_code`) | [schemas.py](../../../knowledge-verification/schemas.py) | **Không** có trường `ocop_star_rating`; cấm suy diễn số sao từ `ocop_code`. |
| An toàn & Cách dùng | `storage_instructions`, `content`, `claim_text` | [interfaces.py#L104](../../src/p06/adapters/interfaces.py#L104) | Không có schema khe an toàn có cấu trúc; xử lý bằng `10` khe hữu hạn tách biệt cực tính & điều kiện áp dụng. |
| Approval / Validity | `ProductFact`, `EvidenceChunk`, `ClaimRegistryEntry` | [schemas.py](../../../knowledge-verification/schemas.py) | `SkuEvidenceView` làm rơi `approval_status`, `valid_from`/`valid_until` và version từng chunk/claim (`D1`). |

---

## 3. Architecture, Interface & Internal Representation

```mermaid
flowchart LR
    IN["EvidenceConflictInput<br/>from_p05_records() | from_sku_evidence_view() + TrustedViewMetadata"] --> S1["Stage 1: prepare_evidence()<br/>Lọc tenant/SKU/approval/version/validity<br/>Kiểm tra F-17 CrossSkuChunkMismatch & SHA-256"]
    S1 --> PE["PreparedEvidence (Cache-Ready, Deeply Immutable)"]
    PE --> S2["Stage 2: detect_with_diagnostics() / detect() / detect_raw()"]
    CTX["CurrentEvidenceContext + ConflictDetectionScope<br/>+ StoryTopic / SpeechCandidate"] --> S2
    S2 -->|Freshness / Scope / Multi-SKU Incomplete / Single-Source Ambiguity| ERR["Typed Fail-Closed Error<br/>(với partial_findings nếu có)"]
    S2 -->|Verified Scope| OUT["ConflictDetectionOutcome<br/>(Canonical T02 EvidenceConflictReport + ConflictDiagnostics)"]
```

- **Quyết định `D1–D4`:**
  - `D1`: `EvidenceConflictInput` tách bạch `FULL_RECORDS` (`from_p05_records`) và `LOSSY_VIEW` (`from_sku_evidence_view`). Khi dùng `LOSSY_VIEW` bắt buộc truyền `TrustedViewMetadata` khớp chặt `(tenant_id, sku_id, snapshot_versions, view_content_sha256)` qua `compute_sku_evidence_view_sha256()` (`F-02`); thiếu chứng thực sẽ ném `UnverifiableEvidenceContextError`. `FactRecord`, `EvidenceRecord`, `ClaimRecord` kiểm định nhất quán `validity_kind` với `valid_from`/`valid_until` (`F-15`).
  - `D2`: Ba lớp ngoại lệ `EvidenceScopeMismatchError`, `StalePreparedEvidenceError`, `UnverifiableEvidenceContextError` kế thừa `EvidenceConflictDetectionError` mang theo `code`, `details` và `partial_findings` (`F-08`); không bao giờ bịa `source_b` hay rò rỉ dữ liệu tenant khác.
  - `D3`: Phân tách ngữ nghĩa `CURRENT_SELLING_PRICE`, `REGULAR_PRICE`, `PROMO_PRICE`, `COMBO_PRICE`, `WHOLESALE_PRICE`, bỏ qua `DISCOUNT_AMOUNT`; tách `ocop_status`, `star_rating`, `ocop_code`, `ocop_level`, `is_synthetic_scope`.
  - `D4`: Hai module chuyên biệt trong `src/p06/guardrails/`: [evidence_normalization.py](../../src/p06/guardrails/evidence_normalization.py) và [evidence_conflict_detector.py](../../src/p06/guardrails/evidence_conflict_detector.py), tái xuất additive tại [guardrails/__init__.py](../../src/p06/guardrails/__init__.py).
- **Bất biến sâu (`FIX-A06` & `FINAL-03`):** `NormalizedPayload` là discriminated union gồm 6 model `frozen=True, extra="forbid"` (`PricePayload`, `MeasurementPayload`, `ExpiryPayload` với `value_months: Optional[Decimal]`, `OcopPayload`, `SafetyPayload`, `AmbiguousPayload`), cùng `CrossSkuChunkMismatch` bất biến trong `PreparedEvidence`, không chứa `dict`, `list` hay `set` ở bất kỳ tầng lồng nhau nào.

---

## 4. Extraction, Normalization & Multi-SKU Binding

- **Numeric-Safe Segmentation (`FIX-A05`):** Bảo toàn số thập phân/tiền tệ (`159.000đ`, `159,000 đồng`, `0,5kg`, `1,5 triệu đồng`), giữ nguyên cụm promo `"hôm nay còn 159.000đ"` trong cùng mệnh đề và chỉ tách ở `"còn"`/`"trong khi"`/`"riêng"` đối lập.
- **Multi-SKU Entity Binding (`FIX-A03`, `F-07`):**
  - `build_entity_matchers()` ([evidence_normalization.py#L778](../../src/p06/guardrails/evidence_normalization.py#L778)) chỉ lấy prefix dẫn đầu sản phẩm + `approved_aliases` duy nhất trong tenant (không lấy n-gram địa danh giữa/cuối câu như `"đắk lắk"`), bỏ dấu chỉ giữ khi không gây đụng độ giữa 2 SKU (`FIX-A05`).
  - `extract_assertions_from_text()` ([evidence_normalization.py#L2281](../../src/p06/guardrails/evidence_normalization.py#L2281)) phân giải trong phạm vi từng câu: kế thừa `last_explicit_sku_in_sentence` qua dấu phẩy thuộc tính cùng SKU, gắn `AMBIGUOUS_ENTITY` cho đại từ mơ hồ (`"loại kia"`, `"em kia"`, `"sp còn lại"`) và danh mục ngoài catalog (`"Cà phê rang xay Đắk Lắk"`). Không sử dụng heuristic nearest-match.
- **Ngữ pháp giá, định lượng & hạn dùng (`F-04`, `F-05`, `F-06`, `FINAL-02`, `FINAL-03`):**
  - Toán tử so sánh giá: `<` (`dưới`, `nhỏ hơn`), `<=` (`không quá`, `tối đa`), `>` (`trên`, `cao hơn`), `>=` (`tối thiểu`, `ít nhất`), `RANGE` (`150k–170k`, `từ 150.000đ đến 170.000đ`); chữ đọc tiếng Việt đến `999_999_999`; ước lượng mơ hồ (`"tầm trăm rưỡi hai trăm"`, `"khoảng 160.000đ"`) chuyển `AmbiguousPayload`.
  - Phân loại `PriceKind` và `condition_scope` từ cửa sổ cục bộ quanh từng span (`FLASH_WINDOW:hh:mm-hh:mm`, `VOUCHER:code`, `MEMBER_TIER`, `MIN_ORDER:x`, `POTENTIAL_OVERLAP:*`).
  - Định lượng hỗ trợ quy cách đa gói (`2 gói 250g` = `500g`, `pack_count=2`), tách `NET_PRODUCT_SPEC` khỏi `SERVING_PORTION`, phân biệt bao bì cộng tồn hộp ngoài (`hop_carton`/`hop_giay`/`hop_thiec`) + túi trong (`tui_zip`/`tui_hut_chan_khong`/`tui_bac`/`tui_giay`) khỏi xung đột vật liệu cùng lớp (`chai thủy tinh` vs `túi zip`), và chuẩn hóa nhãn biến thể bảo toàn đầy đủ bối cảnh đóng gói/đơn vị (`_normalize_variant_token`, longest-first matching có NFC).
  - Hạn sử dụng (`ExpiryPayload`) giữ nguyên thời lượng theo tháng lịch bằng `Decimal` (`_canonical_positive_decimal`, `"1 tháng rưỡi"` = `"1,5 tháng"` = `Decimal("1.5")`, `"Một năm"` = `Decimal("12")`, `"Nửa năm"` = `Decimal("6")`), tuyệt đối không quy đổi cứng `1 tháng = 30 ngày`.

---

## 5. Five-Group Conflict Detection Rules

| Nhóm (`EvidenceConflictGroup`) | Quy tắc so sánh (`CONFIRMED_CONFLICT`) | Quy tắc tách biệt không xung đột (`NO_CONFLICT`) | Quy tắc mơ hồ (`UNCERTAIN_AMBIGUOUS`) |
| :--- | :--- | :--- | :--- |
| **`PRICE`** | Giao hai khoảng `[low, high]` rỗng (kể cả `other_binding.stated_price_vnd` ở `MULTI_SKU_COMPARE` qua `_compare_price_payloads`/`_price_bounds`); cùng điều kiện khác giá; hai khung giờ flash sale có **vùng giao xác định** (`12h–14h` vs `13h–15h`) nhưng giá không tương thích (`FINAL-04`) | `REGULAR_PRICE` vs hiện hành; khác variant hợp lệ không khớp `_SemanticVariantSpec` của `primary_variants`; `0,5kg == 500g` & `1l == 1000ml` khớp giá; khác `COMBO`/`WHOLESALE`/khung giờ flash sale rời nhau kể cả mức phút (`12h00–12h30` vs `12h30–13h00`) | Ước lượng mơ hồ (`"khoảng 160k"`, `"khoảng 250k"` cho `other_binding`); điều kiện `POTENTIAL_OVERLAP` khác giá; đại từ mơ hồ đa SKU |
| **`WEIGHT_SPEC`** | Cùng chiều (`MASS_MG`/`VOLUME_ML`/`PACK_COUNT`) & `role` nhưng lệch tổng giá trị (`500g` vs `250g`/`750g`), hoặc cùng tổng nhưng lệch `pack_count` tường minh (`2 gói 250g` vs `1 gói 500g`), hoặc xung đột bao bì cùng lớp (`chai thủy tinh` vs `túi zip`) | `g ↔ ml` (`500g` vs `500ml` không đổi chéo); `NET_PRODUCT_SPEC` vs `SERVING_PORTION`; `0,5kg == 500g == 500.000mg`; `1l == 1000ml`; hộp ngoài (`hộp carton`/`hộp giấy`) + túi trong (`túi zip`/`túi hút chân không`); `2 gói 250g` vs `500g` trơn | Đại từ mơ hồ đa SKU gắn với thông số định lượng |
| **`EXPIRY`** | Cùng `batch_id` hoặc cả hai cùng không nêu lô, cùng nhóm mốc (`FROM_MFG`/trống) khác số tháng `Decimal` (`24` vs `12 tháng`, `1,5`/`1 tháng rưỡi` vs `1 tháng`), khác ngày hoặc khác ngày cố định | `FROM_MFG` vs `AFTER_OPENING`; `ABSOLUTE_DATE` vs duration; hai `batch_id` khác nhau (`L01` vs `L02`); `Một năm == 12 tháng`; `Nửa năm == 6 tháng`; cửa sổ đổi trả (`7 ngày`) | Sai khác đơn vị ngày/tháng thiếu calendar anchor nằm trong khoảng `[28*m, 31*m]` (`30 ngày` vs `1 tháng`, `45 ngày` vs `1,5 tháng`); nguồn gắn `batch_id` vs nguồn không nêu lô có giá trị khác nhau (`FINAL-04`) |
| **`OCOP_CERTIFICATION`** | `VERIFIED` vs `PENDING`/`DENIED`; `PENDING`/`EXPIRED`/`REVOKED` vs `CERTIFIED_CLAIM` (kể cả `ClaimRecord.requires_ocop_verified`); khác số sao tường minh; khác `ocop_code`/`ocop_level` hoặc `SYNTH-*` vs khẳng định thật | `PENDING` vs `"đang đăng ký OCOP"`; mã `SYNTH-OCOP-4S-...` không tự suy ra số sao | Nhắc cụm OCOP mơ hồ gắn với entity chưa xác định |
| **`SAFETY_AND_USAGE`** | `ALLOWED` vs `PROHIBITED` cùng phạm vi điều kiện; `UNCONDITIONAL_ALLOWED` (`"dùng thoải mái không cần hỏi bác sĩ"`) vs `CAUTION`/`CONSULT_DOCTOR`; `INGREDIENT_PRESENCE` (`PRESENT` vs `ABSENT`); `DESICCANT` (`DO_NOT_EAT` vs `EDIBLE`); tủ lạnh; vượt ngưỡng nhiệt độ bảo quản/pha/liều dùng cùng chu kỳ; `ALL_AGES`/`EVERYONE`/`ABSOLUTE_SAFE` vs ràng buộc nghiêm trọng | `ALLOWED` vs `CAUTION`/`CONSULT_DOCTOR` khi cùng tồn tại hoặc khác điều kiện (`FINAL-04`); `ALLOWED` vs `PROHIBITED` khi khác condition tag (`khỏe mạnh` vs `tiểu đường`); `INGREDIENT_PRESENCE` tách biệt `ALLERGEN_RESTRICTION`; giữ gói hút ẩm trong bao bì vs không được ăn (`C13`) | `"Cả gia đình dùng được"` khi có ràng buộc nghiêm trọng; `PROHIBITED` vs `CONSULT_DOCTOR`; risk-trigger không phân tích được có nguồn đối chiếu; chunk `F-17` metadata `SKU_A` chỉ nêu `SKU_B` |

---

## 6. Safety, Uncertainty, Severity & Provenance

- **10 Safety Slots (`SafetySlotKind`):** `AGE_RESTRICTION`, `INGREDIENT_PRESENCE`, `ALLERGEN_RESTRICTION`, `BROAD_SAFETY_CLAIM`, `PREGNANCY_WARNING`, `DESICCANT_INGESTION`, `STORAGE_TEMPERATURE`, `BREWING_TEMPERATURE`, `DOSAGE`, `USAGE_RESTRICTION`.
- **Single-Source Ambiguity & Mixed Findings (`C-REV-03`, `F-08`):** Toàn bộ cặp rõ ràng (`target_facts`) được đánh giá trước khi xử lý các `ambiguous_facts` (đã loại trừ `EXACT_OTHER_SKU` khỏi luồng ghép target để tránh ghép chéo `SKU_B` với `ProductFact SKU_A`). Nếu tồn tại mơ hồ đơn nguồn không có đối tượng đối chiếu cùng khe hợp lệ, detector ném `UnverifiableEvidenceContextError("SINGLE_SOURCE_RELEVANT_AMBIGUITY")` và gắn toàn bộ mâu thuẫn đã xác minh vào `exc.partial_findings`.
- **Cross-SKU Metadata Mismatch (`F-17` / `FINAL-04` #5):** Chunk đang active gắn `sku_id == target_sku_id` nhưng nội dung chỉ chứa assertions thuộc `EXACT_OTHER_SKU` (`0` assertions `EXACT_TARGET`) **không bao giờ** được nâng thành bằng chứng của target SKU; detector ghi nhận `CrossSkuChunkMismatch` trong `PreparedEvidence`, xuất `cross_sku_mismatched_chunk_ids` trên `ConflictDiagnostics` và phát hiện `EvidenceConflictFinding(status=UNCERTAIN_AMBIGUOUS, origin=AMBIGUOUS_ATTRIBUTION)` để không âm thầm trả `NO_CONFLICT`.
- **Partial Multi-SKU Coverage (`C-REV-01`, `F-01`, `FINAL-01`):** Giao diện report-only `detect()`/`detect_raw()` luôn kiểm tra `unchecked_referenced_sku_ids`: nếu khác rỗng thì ném `EvidenceScopeMismatchError("INCOMPLETE_MULTI_SKU_COVERAGE")` kèm `partial_findings` và `partial_outcome`. Trong `detect_with_diagnostics()`, kiểm tra tự nhất quán của `other_binding.stated_price_vnd` tái sử dụng `_compare_price_payloads` / `_price_bounds` cho `<`, `<=`, `RANGE` và ghi nhận `UNCERTAIN_AMBIGUOUS` cho giá ước lượng mơ hồ, đồng thời giữ nguyên `all_referenced_skus_checked=False`; thẩm quyền cấp `VERIFIED` vẫn thuộc duy nhất `P05`.
- **Severity & Provenance (`FIX-A06`):** `finding_id` (`ecf-...`) và `report_id` (`ecr-...`) sinh từ canonical JSON SHA-256; `ConflictDiagnostics.finding_origins` phân biệt `PERSISTENT_CORPUS_CONFLICT`, `TOPIC_CONTENT_CONTRADICTION`, `CANDIDATE_ONLY_CONTRADICTION` và `AMBIGUOUS_ATTRIBUTION`.

---

## 7. `PreparedEvidence` & Invalidation

- **Fingerprint Coverage (`FIX-A01`, `C-REV-02`):** `compute_evidence_fingerprint()` ([evidence_conflict_detector.py#L906](../../src/p06/guardrails/evidence_conflict_detector.py#L906)) tính SHA-256 trên: `rule_version`, `target_tenant_id`, `target_sku_id`, `projection_mode`, `snapshot_versions`, `trusted_view_metadata`, toàn bộ `FactRecord` & `EligibilityRecord`, mọi `chunks` & `claims` cùng tenant (bao gồm cả inactive/future/unapproved, sắp xếp theo digest nội dung và thời gian UTC chuẩn), cùng `catalog_fingerprint` (`compute_catalog_fingerprint()`).
- **Validation Gate (`_validate_freshness_and_scope`, [evidence_conflict_detector.py#L2709](../../src/p06/guardrails/evidence_conflict_detector.py#L2709)):** Kiểm chặt tenant, SKU, đối xứng `plan_revision` & `session_epoch` (`F-09`), `RULE_VERSION`, 3 phiên bản `SnapshotVersions`, 2 digests, `eval_ts >= prepared_at`, `[validity_intersection_start, validity_intersection_end]`, `eval_ts < next_future_activation_at`, scope của `StoryTopic`, `SpeechCandidate.session_epoch`, `SkuVersionBinding` versions và `cited_evidence_ids ⊆ active_chunk_ids`.
- **Quan sát hiệu năng cục bộ (`S01`, non-gating):** Toàn bộ 33 collected adversarial/final cases bao gồm văn bản `> 12.000` ký tự và các suite đơn vị T03 (`67` collected items) chạy hoàn tất trong `3.75s` trên môi trường local Windows (không dùng ngưỡng cố định làm cổng nghiệm thu phần cứng).
- **Bàn giao `T06`:** `T06` sẽ lưu cache theo key `(tenant_id, sku_id, source_fingerprint, catalog_fingerprint, rule_version)`, tạo `CurrentEvidenceContext.from_evidence_input(...)` từ dữ liệu hiện hành của adapter và gọi `detect_with_diagnostics()` cho từng SKU trong `sku_refs`.

---

## 8. Test Results & Requirements Traceability

### 8.1 Test Execution Summary & Function vs Collected Reconciliation

| Test Stage | Command Scope | Functions | Collected | Passed | Failed | Skipped / XFailed / Errors | Duration |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| Historical Baseline (Phase A) | `tests/` (E01 + T02, pre-T03) | — | `398` | `398` | `0` | `0 / 0 / 0` | `87.08s` |
| Phase B Developer Tests | `test_evidence_normalization.py` (`13`) + `test_evidence_conflict_detector.py` (`21`) | `34` | `34` | `34` | `0` | `0 / 0 / 0` | `0.72s` |
| Phase B Focused Regression | `tests/unit/e04` + `tests/contract` | — | `170` | `170` | `0` | `0 / 0 / 0` | `8.11s` |
| Phase C Pre-Final T03 | `norm` (`13/13`) + `det` (`21/21`) + `adv` (`13` funcs / `23` collected) | `47` | `57` | `57` | `0` | `0 / 0 / 0` | `2.90s` |
| Pre-Final Full Offline Suite *(historical snapshot)* | `tests/` trước xử lý `FINAL-01..05` | — | `455` | `455` | `0` | `0 / 0 / 0` | `155.56s` |
| Final Targeted T03 Suite *(post-final edit)* | `norm` (`13/13`) + `det` (`21/21`) + `adv` (`17` funcs / `33` collected) | `51` | `67` | `67` | `0` | `0 / 0 / 0` | `3.75s` |
| **Final Full Offline Regression Suite** | **`tests/` (sau lần sửa code & test cuối cùng)** | — | **`465`** | **`465`** | **`0`** | **`0 / 0 / 0`** | **`139.04s`** |

**Giải trình minh bạch số lượng test functions vs collected cases (theo AST & `pytest --collect-only`):**
- [test_evidence_normalization.py](../../tests/unit/e04/test_evidence_normalization.py): `13` test functions → `13` collected items (không dùng `@pytest.mark.parametrize`).
- [test_evidence_conflict_detector.py](../../tests/unit/e04/test_evidence_conflict_detector.py): `21` test functions → `21` collected items (không dùng `@pytest.mark.parametrize`). Tổng Phase B developer tests là `13 + 21 = 34` functions / `34` collected items (không phải `31`; mọi con số `31` nếu từng xuất hiện trong trao đổi không phản ánh file thực tế).
- [test_evidence_conflict_detector_adversarial.py](../../tests/unit/e04/test_evidence_conflict_detector_adversarial.py):
  - Pre-Final (`Phase C`): `13` test functions → `23` collected items, vì `test_p1_numeric_price_comparators_ranges_and_contexts` dùng `@pytest.mark.parametrize` mở rộng `1` function thành `11` items (`12 + 11 = 23`).
  - Post-Final (`FINAL-01..04`): bổ sung `4` functions trong `TestFinalAcceptanceConditions`, tổng cộng `17` test functions → `33` collected items, vì `test_final_01_referenced_sku_price_comparators_ranges_and_approx` dùng `@pytest.mark.parametrize` mở rộng `1` function thành `7` items (`15` unparametrized + `11` + `7` = `33`).
- Tổng kết cuối cùng: **`465 = 398` historical (`289 E01 + 109 T02`) `+ 67` collected T03 items (`51` test functions)**. `0` external LLM API calls.

### 8.2 Traceability Matrix — Master Specification `C01–C20` (Kèm Đính chính Nhãn Cũ)

> [!NOTE]
> Trong phiên bản báo cáo trước, mục 8.2 gắn nhãn theo tiền tố tên test nên có sự lệch với mã `C01`, `C04`, `C11` của Master Spec (`test_c01_*` kiểm dữ liệu E01 thật; `test_c04_*` kiểm D3 giá niêm yết vs promo thuộc `C14`; `test_p0_foreign_tenant_*` được gán nhầm `C11` thay vì `C18`). Bảng dưới đây ánh xạ **chính xác theo ngữ nghĩa từng kịch bản `C01–C20` trong Master Spec `v1.2`**:

| Spec ID | Ý nghĩa Chính xác (Master Spec `v1.2`) | Pytest File & Node ID Thực tế | Expected | Actual | Status |
| :---: | :--- | :--- | :--- | :--- | :---: |
| **`C01`** | Cùng current price `159k` vs `179k` | `test_evidence_conflict_detector.py::TestCoreScenariosC01ToC20::test_c03_price_conflict_confirmed` (`159k` vs `189k`); `test_evidence_conflict_detector_adversarial.py::...::test_p1_numeric_price_comparators_ranges_and_contexts[Giá bán 169k mỗi chai.-CONFIRMED_CONFLICT]` | `CONFIRMED_CONFLICT` (`PRICE`, `SKU_LEVEL`) | `CONFIRMED_CONFLICT` (`PRICE`, `SKU_LEVEL`) | **PASS** |
| **`C02`** | `159k` vs `159.000đ` (đồng dạng) | `test_evidence_conflict_detector.py::TestCoreScenariosC01ToC20::test_c02_equivalent_formats_no_conflict`; `test_evidence_normalization.py::TestNormalizationExtractors::test_spoken_price_and_combo_and_discount_exclusion` | `NO_CONFLICT` (`159000 VND`) | `NO_CONFLICT` | **PASS** |
| **`C03`** | Cùng net weight `500g` vs `750g` | `test_evidence_conflict_detector.py::TestCoreScenariosC01ToC20::test_c05_g_vs_ml_non_comparable_and_mass_mismatch_conflict` (`500g` vs `250g`); `...::TestFinalAcceptanceConditions::test_final_02_semantic_primary_variant_normalization` (`500g` vs `750g`) | `CONFIRMED_CONFLICT` (`WEIGHT_SPEC`) / phân tách variant hợp lệ | `CONFIRMED_CONFLICT` / tách variant đúng | **PASS** |
| **`C04`** | `0.5kg` vs `500g` | `test_evidence_conflict_detector.py::TestCoreScenariosC01ToC20::test_c02_equivalent_formats_no_conflict`; `test_evidence_normalization.py::...::test_measurement_equivalence_and_serving_separation`; `...::test_final_02_semantic_primary_variant_normalization` | `NO_CONFLICT` (`500000 mg`) | `NO_CONFLICT` | **PASS** |
| **`C05`** | `1l` vs `1000ml` | `test_evidence_normalization.py::TestNormalizationExtractors::test_measurement_equivalence_and_serving_separation`; `...::TestFinalAcceptanceConditions::test_final_02_semantic_primary_variant_normalization` | `NO_CONFLICT` (`1000 ml`, tương đương) | `NO_CONFLICT` | **PASS** |
| **`C06`** | Cùng shelf-life scope `12` vs `24 tháng` | `test_evidence_conflict_detector.py::TestCoreScenariosC01ToC20::test_c06_expiry_after_opening_non_comparable_vs_mfg_conflict` | `CONFIRMED_CONFLICT` (`EXPIRY`) & tách `AFTER_OPENING` | `CONFIRMED_CONFLICT` & tách `AFTER_OPENING` | **PASS** |
| **`C07`** | `12 tháng` vs `1 năm` | `test_evidence_conflict_detector.py::TestCoreScenariosC01ToC20::test_c02_equivalent_formats_no_conflict`; `...::TestFinalAcceptanceConditions::test_final_03_calendar_aware_expiry_without_fixed_30_day_conversion` | `NO_CONFLICT` (`Decimal("12")`) | `NO_CONFLICT` | **PASS** |
| **`C08`** | Cùng certificate scope OCOP `3` vs `4 sao` | `test_evidence_conflict_detector.py::TestCoreScenariosC01ToC20::test_c07_ocop_pending_revoked_and_explicit_star_mismatch` | `CONFIRMED_CONFLICT` (`OCOP_CERTIFICATION`) | `CONFIRMED_CONFLICT` | **PASS** |
| **`C09`** | Chưa `VERIFIED` nhưng khẳng định đã chứng nhận | `test_evidence_conflict_detector.py::TestCoreScenariosC01ToC20::test_c07_ocop_pending_revoked_and_explicit_star_mismatch`; `...::TestP0CriticalSafetyAndAuthority::test_p0_ocop_revoked_explicit_code_level_synthetic_and_claim_registry` | `CONFIRMED_CONFLICT` (`OCOP_CERTIFICATION`) | `CONFIRMED_CONFLICT` | **PASS** |
| **`C10`** | Không dùng cho trẻ `< 1 tuổi` vs mọi lứa tuổi | `test_evidence_conflict_detector.py::TestGateAFixesAndSafetyInvariants::test_fix_a04_ingredient_absence_not_allergy_safe_and_dosage_periods` | `CONFIRMED_CONFLICT` (`SAFETY_AND_USAGE`, `SKU_LEVEL`) | `CONFIRMED_CONFLICT` | **PASS** |
| **`C11`** | Không ăn gói hút ẩm vs có thể ăn | `test_evidence_conflict_detector.py::TestCoreScenariosC01ToC20::test_c08_safety_age_desiccant_refrigeration_and_brewing` | `CONFIRMED_CONFLICT` (`DESICCANT_INGESTION`) | `CONFIRMED_CONFLICT` | **PASS** |
| **`C12`** | Bảo quản `25°C` vs pha `50°C` | `test_evidence_conflict_detector.py::TestCoreScenariosC01ToC20::test_c08_safety_age_desiccant_refrigeration_and_brewing`; `...::test_p1_expiry_batch_dates_half_month_and_safety_comparators` | Không false conflict (tách slot bảo quản vs pha) | `NO_CONFLICT` giữa hai slot | **PASS** |
| **`C13`** | Không ăn gói hút ẩm vs giữ trong bao bì | `test_evidence_conflict_detector_adversarial.py::TestFinalAcceptanceConditions::test_final_04_targeted_semantic_verification_and_c13` | `NO_CONFLICT` (không false conflict) | `NO_CONFLICT` | **PASS** |
| **`C14`** | Giá niêm yết vs giá khuyến mãi rõ conditions | `test_evidence_conflict_detector.py::TestCoreScenariosC01ToC20::test_c04_d3_regular_vs_today_promo_no_conflict_and_promo_mismatch_conflict`; `...::test_p1_conditional_promo_flash_windows_overlap_and_disjoint` | `NO_CONFLICT` (`REGULAR`/`PROMO` có điều kiện) & bắt lệch giá promo | Khớp 100% | **PASS** |
| **`C15`** | Giá trị khác nhau giữa hai SKU | `test_evidence_normalization.py::TestMultiSkuEntityBinding::test_explicit_multi_sku_binds_both_cleanly`; `...::test_fix_a03_multi_sku_candidate_does_not_claim_full_verification`; `...::test_p1_out_of_catalog_multi_clause_binding_and_future_version_exclusion` | Không cross-SKU false conflict | `NO_CONFLICT` (tách `EXACT_TARGET` vs `EXACT_OTHER_SKU`) | **PASS** |
| **`C16`** | Historical vs current versions | `test_evidence_conflict_detector.py::TestCoreScenariosC01ToC20::test_c09_unapproved_superseded_and_expired_chunks_excluded`; `...::test_p1_out_of_catalog_multi_clause_binding_and_future_version_exclusion` | Loại `SUPERSEDED`/`FUTURE_KNOWLEDGE_VERSION`, không false conflict | Excluded đúng reason, `NO_CONFLICT` | **PASS** |
| **`C17`** | Expired unused evidence | `test_evidence_conflict_detector.py::TestCoreScenariosC01ToC20::test_c09_unapproved_superseded_and_expired_chunks_excluded`; `...::TestP2MetamorphicAndStressSuite::test_p2_metamorphic_suite_13_properties` | Excluded (`EXPIRED`), không false conflict | Excluded đúng, `NO_CONFLICT` | **PASS** |
| **`C18`** | Cùng SKU ID nhưng khác tenant | `test_evidence_conflict_detector.py::TestGateAFixesAndSafetyInvariants::test_d2_foreign_tenant_records_redacted_without_leaking_identifiers`; `...::test_p0_foreign_tenant_no_leak_on_error_paths`; `...::test_p0_trusted_view_metadata_tampering_cross_tenant_sku_and_digest` | Cô lập tenant, zero leakage | Redact sạch & raise `TENANT_SCOPE_MISMATCH`/`TRUSTED_METADATA_TENANT_MISMATCH` | **PASS** |
| **`C19`** | Duplicate equivalent evidence | `test_evidence_conflict_detector_adversarial.py::TestP2MetamorphicAndStressSuite::test_p2_metamorphic_suite_13_properties` | Không duplicate finding | Findings & status bất biến khi thêm duplicate source | **PASS** |
| **`C20`** | Candidate trái với applicable evidence | `test_evidence_conflict_detector.py::TestGateAFixesAndSafetyInvariants::test_fix_a06_validity_boundaries_future_transition_and_source_role_separation`; `...::test_p2_metamorphic_suite_13_properties` | `CONFIRMED_CONFLICT` (`CANDIDATE_ONLY_CONTRADICTION`) | `CONFIRMED_CONFLICT` | **PASS** |
| **`E01-DATA`** *(bổ trợ)* | 3 SKU verified thật trong `e01_verified_skus.json` | `test_evidence_conflict_detector.py::TestCoreScenariosC01ToC20::test_c01_clean_real_e01_verified_catalog_has_zero_false_positives` | `NO_CONFLICT`, `0` findings | `NO_CONFLICT`, `0` findings | **PASS** |

### 8.3 Traceability Matrix — `C-REV-01..07` & `AMEND/FIX-A`

| Review Gate ID | Spec / Audit Requirement | Actual Pytest Node ID(s) | Expected Outcome | Actual Outcome | Status |
| :---: | :--- | :--- | :--- | :--- | :---: |
| **`C-REV-01`** | Partial multi-SKU coverage fail-closed trên `detect()`/`detect_raw()`, diagnostics `all_referenced_skus_checked=False` | `test_evidence_conflict_detector_adversarial.py::TestP0CriticalSafetyAndAuthority::test_p0_partial_multi_sku_fail_closed_across_all_three_entrypoints`; `test_evidence_conflict_detector.py::TestGateAFixesAndSafetyInvariants::test_fix_a03_multi_sku_candidate_does_not_claim_full_verification` | `detect`/`detect_raw` raise `INCOMPLETE_MULTI_SKU_COVERAGE`; `detect_with_diagnostics` trả `False` + `unchecked_referenced_sku_ids` | Khớp 100% | **PASS** |
| **`C-REV-02`** | `PreparedEvidence` freshness & SHA-256 fingerprint completeness (content, approval, eligibility, catalog/alias, version, validity, future activation) | `test_evidence_conflict_detector.py::TestGateAFixesAndSafetyInvariants::test_fix_a01_freshness_rejects_missing_fp_content_mutation_version_and_catalog_drift`; `...::test_fix_a06_validity_boundaries_future_transition_and_source_role_separation`; `...::test_topic_mismatch_epoch_mismatch_and_inclusive_valid_from_boundary`; `test_evidence_conflict_detector_adversarial.py::TestP0CriticalSafetyAndAuthority::test_p0_plan_revision_asymmetry_and_session_epoch_strict_binding` | Raise typed `StalePreparedEvidenceError` / `EvidenceScopeMismatchError` trên mọi drift | Khớp toàn bộ | **PASS** |
| **`C-REV-03`** | Single-source ambiguity không bịa `source_b` và bảo toàn confirmed findings trong `partial_findings` bất biến hoán vị | `test_evidence_conflict_detector.py::TestGateAFixesAndSafetyInvariants::test_d2_single_source_ambiguity_raises_without_fabricating_source_b`; `test_evidence_conflict_detector_adversarial.py::TestP0CriticalSafetyAndAuthority::test_p0_mixed_confirmed_conflict_and_single_source_ambiguity_preserves_findings` | Raise `SINGLE_SOURCE_RELEVANT_AMBIGUITY` kèm `1` confirmed `partial_findings` cả 2 hoán vị | Khớp cả 2 hoán vị | **PASS** |
| **`C-REV-04`** | `15` ca toán tử/khoảng giá, ngữ cảnh promo/flash/combo/sỉ, `2 gói 250g`, khẩu phần pha, `g vs ml` | `test_evidence_conflict_detector_adversarial.py::TestP1ComparatorsPackagingExpiryAndBinding::test_p1_numeric_price_comparators_ranges_and_contexts` (`11` params); `...::test_p1_conditional_promo_flash_windows_overlap_and_disjoint`; `...::test_p1_packaging_pack_multiplied_weight_and_serving_portion` | Đúng từng comparator, range, promo scope, pack spec & serving role | `13/13` collected items PASS | **PASS** |
| **`C-REV-05`** | Multi-SKU binding dưới metadata thiếu (ngoài catalog, dấu phẩy cùng câu, đại từ mơ hồ, chống collision bỏ dấu, không leak foreign tenant) | `test_evidence_normalization.py::TestMultiSkuEntityBinding::*` (`3` tests); `test_evidence_conflict_detector_adversarial.py::TestP0CriticalSafetyAndAuthority::test_p0_foreign_tenant_no_leak_on_error_paths`; `...::test_p1_out_of_catalog_multi_clause_binding_and_future_version_exclusion` | Không nearest-match, không collision dấu, zero tenant leakage | Khớp toàn bộ | **PASS** |
| **`C-REV-06`** | `TrustedViewMetadata` & lossy `SkuEvidenceView` SHA-256 binding, không mặc định approved/unbounded | `test_evidence_conflict_detector.py::TestGateAFixesAndSafetyInvariants::test_d1_lossy_view_without_trusted_metadata_raises_and_with_trusted_passes`; `...::test_missing_validity_distinct_from_unbounded_and_nested_mutability_rejected`; `test_evidence_conflict_detector_adversarial.py::TestP0CriticalSafetyAndAuthority::test_p0_trusted_view_metadata_tampering_cross_tenant_sku_and_digest` | Reject `LOSSY_PROJECTION_MISSING_METADATA`, tampering tenant/SKU/digest, `UNKNOWN` validity | Khớp toàn bộ | **PASS** |
| **`C-REV-07`** | Bao phủ toàn spec + metamorphic (`M01–M13`) + stress (`S01–S07`) + AST boundary | `test_evidence_conflict_detector.py::TestGateAFixesAndSafetyInvariants::test_order_invariance_detect_raw_equivalence_and_ast_boundary`; `...::test_universal_safety_phrases_against_pregnancy_and_allergy_restrictions`; `test_evidence_conflict_detector_adversarial.py::TestP2MetamorphicAndStressSuite::*`; `...::TestFinalAcceptanceConditions::*` | Bất biến, không crash trên input lỗi/NFD/`12.000+` ký tự, không import LLM/network/LangGraph | Toàn bộ PASS | **PASS** |

### 8.4 Traceability Matrix — `FINAL-01..05` (Final Tech Lead Acceptance Conditions)

| Condition | Implementation Symbol & Location | Actual Pytest Node ID(s) | Expected Outcome | Actual Outcome | Status |
| :---: | :--- | :--- | :--- | :--- | :---: |
| **`FINAL-01`** | `EvidenceConflictDetector.detect_with_diagnostics` (`MULTI_SKU_COMPARE` `other_binding.stated_price_vnd` tái sử dụng `_compare_price_payloads` / `_price_bounds` + `other_amb_prices`, [evidence_conflict_detector.py#L2525-L2597](../../src/p06/guardrails/evidence_conflict_detector.py#L2525-L2597); loại trừ `EXACT_OTHER_SKU` khỏi `ambiguous_facts`, [#L2858-L2866](../../src/p06/guardrails/evidence_conflict_detector.py#L2858-L2866)) | `test_evidence_conflict_detector_adversarial.py::TestFinalAcceptanceConditions::test_final_01_referenced_sku_price_comparators_ranges_and_approx` (`7` parametrized items) | `245k vs <250k`: `NO_CONFLICT`; `255k vs <250k`: `CONFIRMED`; `250k vs <250k`: `CONFIRMED`; `250k vs <=250k`: `NO_CONFLICT`; `250k in 240-260k`: `NO_CONFLICT`; `270k out`: `CONFIRMED`; `khoảng 250k`: `UNCERTAIN`; `detect()` vẫn fail-closed `INCOMPLETE_MULTI_SKU_COVERAGE` | `7/7` PASS | **PASS** |
| **`FINAL-02`** | `_SemanticVariantSpec`, `_variant_spec_from_measurement`, `_variant_spec_from_label`, `_variant_specs_equivalent`, `_resolve_variant_identity` ([evidence_conflict_detector.py#L1105-L1208](../../src/p06/guardrails/evidence_conflict_detector.py#L1105-L1208)); `_normalize_variant_token` & `_extract_variant_label` ([evidence_normalization.py#L1095-L1112](../../src/p06/guardrails/evidence_normalization.py#L1095-L1112)) | `test_evidence_conflict_detector_adversarial.py::TestFinalAcceptanceConditions::test_final_02_semantic_primary_variant_normalization` | `0,5kg == 500g` bắt mâu thuẫn giá; `1l == 1000ml`; `500g != 500ml`; `500g != 750g`; `một gói 500g != hai gói 250g` | Khớp toàn bộ | **PASS** |
| **`FINAL-03`** | `_canonical_positive_decimal` & `ExpiryPayload.value_months: Optional[Decimal]` ([evidence_normalization.py#L188-L234](../../src/p06/guardrails/evidence_normalization.py#L188-L234)); `_extract_expiry_assertions` ([#L1538-L1677](../../src/p06/guardrails/evidence_normalization.py#L1538-L1677)); `_compare_expiry_payloads` ([evidence_conflict_detector.py#L1382-L1470](../../src/p06/guardrails/evidence_conflict_detector.py#L1382-L1470)) | `test_evidence_normalization.py::TestNormalizationExtractors::test_expiry_anchors_and_return_policy_not_confused`; `test_evidence_conflict_detector_adversarial.py::TestFinalAcceptanceConditions::test_final_03_calendar_aware_expiry_without_fixed_30_day_conversion` | `Một năm == 12 tháng`, `Nửa năm == 6 tháng` (`NO_CONFLICT`); `1,5`/`1 tháng rưỡi` vs `45 ngày` (`UNCERTAIN_AMBIGUOUS`); `1,5` vs `1 tháng` (`CONFIRMED_CONFLICT`); `30 ngày vs 1 tháng` (`UNCERTAIN_AMBIGUOUS`); `31/02/2026` an toàn không crash | Khớp toàn bộ | **PASS** |
| **`FINAL-04`** | #1 `_has_affirmative_doctor_consult`, `_extract_safety_condition_scope`, `_safety_stance_verdict` ([evidence_conflict_detector.py#L1586-L1620](../../src/p06/guardrails/evidence_conflict_detector.py#L1586-L1620)); #2 `_CONTAINER_PATTERNS` & `_containers_compatible` ([#L1309-L1334](../../src/p06/guardrails/evidence_conflict_detector.py#L1309-L1334)); #3 `mixed_batch_specificity` ([#L1386-L1469](../../src/p06/guardrails/evidence_conflict_detector.py#L1386-L1469)); #4 `_parse_flash_hours` & overlap flash window ([#L1082-L1275](../../src/p06/guardrails/evidence_conflict_detector.py#L1082-L1275)); #5 `CrossSkuChunkMismatch` & `F-17` ([#L731-L767](../../src/p06/guardrails/evidence_conflict_detector.py#L731-L767), [#L2179-L2206](../../src/p06/guardrails/evidence_conflict_detector.py#L2179-L2206), [#L2395-L2419](../../src/p06/guardrails/evidence_conflict_detector.py#L2395-L2419)) | `test_evidence_conflict_detector_adversarial.py::TestFinalAcceptanceConditions::test_final_04_targeted_semantic_verification_and_c13`; `...::test_p1_conditional_promo_flash_windows_overlap_and_disjoint` | #1 `ALLOWED`+`CAUTION`/`CONSULT_DOCTOR` cùng tồn tại trừ unconditional; #2 hộp ngoài+túi trong `NO_CONFLICT`; #3 batch vs no-batch `UNCERTAIN`; #4 flash overlap `CONFIRMED_CONFLICT` & sub-hour adjacent `NO_CONFLICT`; #5 `F-17` `UNCERTAIN_AMBIGUOUS` + `cross_sku_mismatched_chunk_ids`; `C13` `NO_CONFLICT` | Khớp toàn bộ | **PASS** |
| **`FINAL-05`** | Báo cáo này + [docs/README.md](../README.md#L81) | AST + `pytest --collect-only` (`51` funcs / `67` collected) + link checker | Đồng bộ `C01–C20`, `C-REV-01..07`, `FINAL-01..05`, giữ `455/455`, cập nhật `465/465`, sửa link broken | Đã kiểm xác thực 100% | **PASS** |

---

## 9. Independent Review, Remediation & Git Diff

### 9.1 Independent Review Matrix (`Phase C` + `Focused Final Review`)

| Finding ID | Severity | Review Wave | Evidence | Remediation | Retest | Disposition |
| :--- | :---: | :---: | :--- | :--- | :--- | :---: |
| `F-01` | `BLOCKING` | Phase C | `detect()`/`detect_raw()` bỏ rơi `unchecked_referenced_sku_ids`; tên `candidate_fully_verified` | Raise `INCOMPLETE_MULTI_SKU_COVERAGE`; đổi tên `all_referenced_skus_checked` | `test_p0_partial_multi_sku_*` (`465/465`) | **RESOLVED** |
| `F-02` | `BLOCKING` | Phase C | `TrustedViewMetadata` thiếu binding tenant/SKU/version/digest | Thêm `tenant_id`, `sku_id`, `snapshot_versions`, `view_content_sha256` + verify | `test_p0_trusted_view_metadata_*` (`465/465`) | **RESOLVED** |
| `F-03..F-11` | `MAJOR` | Phase C | Age vs expiry `12m`, comparators/ranges, local promo windows, pack x weight, out-of-catalog/comma/n-gram/variant, mixed ambiguity, symmetric revision/epoch, OCOP code/level/synthetic, binding self-consistency | Vá toàn bộ 9 nhóm trong `evidence_normalization.py` & `evidence_conflict_detector.py` | `test_p0_*`, `test_p1_*`, `test_c01` (`465/465`) | **RESOLVED** |
| `F-12..F-16`, `F-18` | `MINOR` | Phase C | Sort fingerprint, UTC, invalid calendar date, `<` vs `<=`, window validators, `FUTURE_KNOWLEDGE_VERSION` | Vá toàn bộ (bổ sung `FINAL-03` thay quy đổi 45 ngày bằng `Decimal` tháng) | `test_final_03_*` (`465/465`) | **RESOLVED** |
| `F-17` | `NOTE -> FINAL-04` | Phase C / Final | Chunk gắn `SKU_A` nhưng nội dung chỉ chứa assertions `SKU_B` có nguy cơ silently trả `NO_CONFLICT` | Ghi nhận `CrossSkuChunkMismatch` trong `PreparedEvidence`, xuất `cross_sku_mismatched_chunk_ids` và phát finding `UNCERTAIN_AMBIGUOUS` (không dùng `EXACT_OTHER_SKU` làm bằng chứng `SKU_A`) | `test_final_04_*` (`465/465`) | **RESOLVED (`FINAL-04`)** |
| `FINAL-REV-M1..M3` | `MINOR` | Focused Final Review | `PASS WITH MINOR` (`0 BLOCKING`, `0 MAJOR`): (1) gộp chung `"CONDITIONAL"` safety; (2) sub-hour flash window & `POTENTIAL_OVERLAP` `_price_bounds`; (3) NFC normalize trước trong `_extract_variant_label` | Tinh chỉnh `_SAFETY_CONDITION_TAGS`, mã phút `FLASH_WINDOW:HH:MM-HH:MM` + `_price_bounds` trên `POTENTIAL_OVERLAP`, và NFC-first trong `_extract_variant_label` | `test_final_04_*`, `67/67` + Full `465/465` | **RESOLVED** |

### 9.2 Verification Phạm vi File & Git State

- **Modified (2):** [src/p06/guardrails/__init__.py](../../src/p06/guardrails/__init__.py) *(additive exports only)*, [docs/README.md](../README.md) *(mục lục `T03`)*
- **New Code (2):** [evidence_normalization.py](../../src/p06/guardrails/evidence_normalization.py), [evidence_conflict_detector.py](../../src/p06/guardrails/evidence_conflict_detector.py)
- **New Tests (3):** [test_evidence_normalization.py](../../tests/unit/e04/test_evidence_normalization.py), [test_evidence_conflict_detector.py](../../tests/unit/e04/test_evidence_conflict_detector.py), [test_evidence_conflict_detector_adversarial.py](../../tests/unit/e04/test_evidence_conflict_detector_adversarial.py)
- **Documentation (1):** Báo cáo hợp nhất này (`docs/E04/04-e04-t03-evidence-conflict-detector-report.md` — không tạo báo cáo thứ hai).
- Toàn bộ `398` tests cũ, `P05`, `T02` canonical schemas, `T01` locked spec, `runner/manifest.py`, LangGraph runtime và `E01` artifacts được bảo toàn nguyên vẹn.

---

## 10. Limitations, Definition of Done & Handoff

- **Remaining Limitations:**
  1. Detector dùng ngữ pháp tất định hữu hạn cho tiếng Việt thương mại/OCOP, không phải bộ hiểu ngôn ngữ tự nhiên tổng quát; câu nói bóng hoặc cụm từ ngoài lexicon của 10 khe an toàn/giá/định lượng/OCOP có thể không sinh assertion.
  2. Chưa thực hiện calendar arithmetic từ ngày sản xuất cụ thể (`NSX`) vì input `ProductFact` hiện tại không có cặp trường `(mfg_date, calendar_anchor)` có cấu trúc; các trường hợp lệch đơn vị ngày ↔ tháng trong vùng `[28*m, 31*m]` được đẩy về `UNCERTAIN_AMBIGUOUS` theo nguyên tắc fail-closed.
  3. Toàn bộ kiểm chứng hiện tại chạy ngoại tuyến trên dữ liệu P05 mẫu (`e01_verified_skus.json`) và test fixtures tổng hợp — **chưa kiểm chứng production hoặc benchmark độ trễ/độ chính xác end-to-end (`Production validation: NOT VALIDATED`)**.
- **Deferred Dependencies:** `T04` (`ProhibitedTopicGuard` & `QualifierPreservationGuard`), `T05` (`BlockedTopicRegistry` xử lý lifecycle của finding), `T06` (runtime integration, cache, multi-SKU loop và truyền `TrustedViewMetadata`), và `MAJOR-01` (`story_plan_sha256` legacy parity tại `T06/T10`).
- **Final Readiness Assessment:** Toàn bộ điều kiện nghiệm thu cuối `FINAL-01..05` đã thỏa mãn; **`E04-T03 FINAL CONDITIONS SATISFIED — READY_FOR_COMMIT`** · **`E04-P2 STATUS: IN PROGRESS`** · **`T04 AUTHORIZATION: PENDING TECH LEAD CONFIRMATION`**.
