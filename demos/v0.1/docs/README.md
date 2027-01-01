# HOSTRA AI Demo v0.1 — Documentation Index

## 1. Tổng quan

[HOSTRA AI Interactive Demo v0.1](../README.md) hướng tới phiên trình diễn 3–5 phút trong phòng riêng. Mục lục này giúp chọn tài liệu theo nhiệm vụ và tìm bằng chứng của từng Step.

## 2. Trạng thái phát triển hiện tại

Các hạng mục chính của Step 00 đã được Tech Lead nghiệm thu theo thông tin người giao việc. Phần hoàn thiện Revision 01 về tài liệu và quy trình Git đang chờ Tech Lead nghiệm thu. Step 00 giữ trạng thái READY FOR REVIEW. Chưa có runtime hoàn chỉnh, Data Contract được duyệt hoặc livestream end-to-end.

| Step | Name | Status | Specification | Report |
| --- | --- | --- | --- | --- |
| 00 | Repository Initialization | READY FOR REVIEW | [Đặc tả](specs/step-00-initialization.md) | [Revision 01](changes/2027-01-02-step-00-rev-01-documentation-and-git-workflow.md) |
| 01 | Demo Solution Architecture | PLANNED | — | — |
| 02 | Data Contract Design | PLANNED | — | — |
| 03 | Mock Data & Assets | PLANNED | — | — |
| 04 | Independent Module Development | PLANNED | — | — |
| 05 | Core Integration | PLANNED | — | — |
| 06 | Frontend & P07 Integration | PLANNED | — | — |
| 07 | Real Presenter Assets Integration | PLANNED | — | — |
| 08 | Validation & Rehearsal | PLANNED | — | — |

## 3. Quick Navigation

[Bắt đầu](guides/setup.md) · [Cấu trúc thư mục](guides/folder-structure.md) · [Chỉ dẫn Agent](../AGENTS.md) · [Quyết định](decisions/README.md) · [Thay đổi](changes/changelog.md) · [Đặc tả](specs/README.md)

## 4. Documentation Map

| Document | Purpose | Status | When to Read |
| --- | --- | --- | --- |
| [Tổng quan demo](../README.md) | Hành trình và phạm vi | Khởi tạo | Khi mới tham gia |
| [AGENTS.md](../AGENTS.md) | Quy trình và giới hạn sửa đổi | Áp dụng | Mỗi nhiệm vụ |
| [Tổng quan kiến trúc](architecture/overview.md) | Ràng buộc và câu hỏi mở | DRAFT — PENDING STEP 01 | Khi xác định trách nhiệm |
| [Data Contract](architecture/api-contracts.md) | Ranh giới trao đổi dữ liệu | DRAFT — PENDING STEP 02 | Trước thiết kế giao diện |
| [Danh mục ADR](decisions/README.md) | Mẫu và vòng đời quyết định | Hiện hành | Khi tra cứu hoặc lập ADR |
| [ADR-001](decisions/001-repository-strategy.md) | Chiến lược repository | ACCEPTED | Khi chọn nhánh hay vị trí module |
| [ADR-002](decisions/002-documentation-strategy.md) | Chiến lược tài liệu | ACCEPTED | Khi ghi nhận thay đổi |
| [ADR-003](decisions/003-git-branching-strategy.md) | Branch, commit và quy trình review demo | ACCEPTED | Trước khi bắt đầu nhiệm vụ |
| [Changelog](changes/changelog.md) | Lịch sử tóm tắt | Hiện hành | Khi tiếp nhận công việc |
| [Báo cáo Step 00](changes/2027-01-02-step-00-initialization.md) | Danh sách tệp, kiểm tra và checklist | READY FOR REVIEW | Khi nghiệm thu |
| [Nhật ký hướng dẫn thư mục](changes/2027-01-02-step-00-rev-01-folder-structure.md) | Kiểm tra phạm vi hướng dẫn thư mục | READY FOR REVIEW | Khi rà soát tài liệu bổ sung |
| [Báo cáo Revision 01](changes/2027-01-02-step-00-rev-01-documentation-and-git-workflow.md) | Hai issue về thư mục và quy trình Git | READY FOR REVIEW | Khi nghiệm thu Revision 01 |
| [Thiết lập](guides/setup.md) | Lấy nhánh tích hợp | Step 00 | Trước khi làm việc |
| [Cấu trúc thư mục](guides/folder-structure.md) | Cây thư mục, nhiệm vụ và ví dụ hỏi giá | Step 00 | Khi tìm hoặc đặt tệp |
| [Quy ước](guides/coding-conventions.md) | Git, media và báo cáo | Git đã duyệt theo ADR-003 | Trước khi sửa và bàn giao |
| [Danh mục đặc tả](specs/README.md) | Mẫu và quy trình duyệt | Hiện hành | Khi lập kế hoạch |
| [Đặc tả Step 00](specs/step-00-initialization.md) | Phạm vi và tiêu chí | READY FOR REVIEW | Khi đối chiếu bàn giao |

## 5. Architecture

Đọc [tổng quan](architecture/overview.md) để phân biệt ràng buộc và đề xuất. [Phạm vi contract](architecture/api-contracts.md) chỉ nêu những điểm cần giải quyết.

## 6. Architecture Decision Records

Tra [danh mục ADR](decisions/README.md) trước khi đề xuất thay đổi. Ba quyết định đã duyệt áp dụng cho repository, tài liệu và quy trình Git. [ADR-003](decisions/003-git-branching-strategy.md) quy định nhánh công việc tách từ `demo/v0.1` đã đồng bộ, PR về `demo/v0.1` và Project Leader review, nghiệm thu trước merge.

## 7. Changes & Session Logs

Từ [Changelog](changes/changelog.md), chọn nhật ký theo ngày và Step để xem kết quả thực tế, giới hạn và việc còn lại.

## 8. Development Guides

[Thiết lập](guides/setup.md) dành cho bản clone mới và bản có sẵn. [Cấu trúc thư mục](guides/folder-structure.md) giải thích nơi lưu dữ liệu, kịch bản, media và kết quả kiểm thử. [Quy ước làm việc](guides/coding-conventions.md) nêu cách chia phạm vi, kiểm tra và báo cáo.

## 9. Specifications & Tasks

Tìm mục tiêu và tiêu chí nghiệm thu qua [danh mục đặc tả](specs/README.md). Dấu gạch ngang trong bảng tiến độ nghĩa là chưa có tài liệu.

## 10. Quy trình đọc cho AI Agent

Đọc [chỉ dẫn gốc](../../../AGENTS.md), [chỉ dẫn demo](../AGENTS.md) và mục lục này. Chọn Step được giao, mở đặc tả, ADR, phần kiến trúc liên quan và nhật ký gần nhất cùng phạm vi. Kiểm tra Git trước khi sửa. Chỉ mở rộng việc tra cứu khi có phụ thuộc hoặc mâu thuẫn.

## 11. Quy trình cập nhật tài liệu

Cập nhật đặc tả và checklist, ghi quyết định theo đúng trạng thái, đưa kiến thức đã xác nhận vào kiến trúc. Tạo nhật ký, thêm mục vào Changelog rồi đồng bộ bảng tiến độ, bản đồ tài liệu và liên kết. Giữ lịch sử cũ.

## 12. Công việc tiếp theo

Tech Lead xem xét [báo cáo Revision 01](changes/2027-01-02-step-00-rev-01-documentation-and-git-workflow.md). Sau nghiệm thu và khi được giao, Step 01 sẽ làm rõ các câu hỏi kiến trúc.
