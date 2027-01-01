# HOSTRA AI Demo v0.1 — Step 00 — Repository Initialization & Documentation Foundation

## 1. Mục tiêu

Tạo nơi tích hợp độc lập và hệ thống tài liệu để thành viên và AI Agent tra cứu, làm việc và bàn giao từng Step.

## 2. Bối cảnh

Nhóm có 14 ngày chuẩn bị [phiên trình diễn tương tác](../../README.md). Các nhánh nghiên cứu đang phát triển độc lập. Cần bảo toàn công việc đó và phân biệt hướng thử nghiệm với năng lực đã kiểm chứng.

## 3. Phạm vi

Kiểm tra repository, lập nhánh tích hợp, khởi tạo `demos/v0.1/`, quy ước Git, tài liệu, theo dõi tiến độ, kiểm tra và báo cáo nghiệm thu.

## 4. Ngoài phạm vi

Không triển khai API, frontend, logic nghiệp vụ, Orchestrator, Media Controller, GStreamer, LiveKit, runtime kể cả mock, hạ tầng Docker hoặc mã production. Không tạo schema, model Pydantic, contract chính thức, dữ liệu giả hoặc quyết định kiến trúc chi tiết. Không cài dependency.

## 5. Yêu cầu

- Dùng `QuangCanhCut/hostra`. Xác minh remote và `origin/main`. Tạo `demo/v0.1` từ đó trước khi tạo thư mục. Nếu nhánh đã tồn tại, kiểm tra lịch sử, upstream và độ lệch trước khi dùng lại.
- Chỉ thêm tệp trong `demos/v0.1/`. Giữ thư mục lá trống bằng `.gitkeep`. Mẫu môi trường chỉ có chú thích. Bỏ qua dữ liệu riêng tư, media và đầu ra runtime, giữ tài liệu, mẫu cấu hình và manifest hợp lệ.
- Dùng tiếng Việt có dấu, UTF-8, tên tệp tiếng Anh và liên kết tương đối. Báo cáo tại `docs/changes/` của demo theo ngày `Asia/Ho_Chi_Minh`.

## 6. Nhiệm vụ

| Giai đoạn | Công việc |
| --- | --- |
| 00A–B | Kiểm tra Git, chỉ dẫn, tài liệu gốc, xác minh base và chuyển nhánh an toàn. |
| 00C–D | Tạo cây thư mục, README, mục lục và năm nhóm tài liệu. |
| 00E–F | Bổ sung AGENTS.md, mẫu môi trường và quy tắc ignore cục bộ. |
| 00G–H | Kiểm tra phạm vi, định dạng, nội dung, tracking và hoàn thiện báo cáo. |

## 7. Bàn giao

[Documentation Index](../README.md) theo dõi Step 00–08, hai bản nháp kiến trúc và contract, [hai ADR](../decisions/README.md), hướng dẫn, đặc tả, [Changelog](../changes/changelog.md) và [báo cáo kèm cây thư mục và danh sách tệp](../changes/2027-01-02-step-00-initialization.md).

## 8. Tiêu chí nghiệm thu

- Nhánh, base, phạm vi và toàn bộ thư mục, tệp khớp yêu cầu. Không có Git lồng nhau, thay đổi vào nhánh nghiên cứu hay tệp ngoài phạm vi.
- Mọi tài liệu truy cập được từ mục lục, liên kết hợp lệ, đúng trạng thái và không nhận định vượt bằng chứng.
- Sáu trường hợp phải loại trừ và bảy trường hợp phải cho phép đều đúng. Kiểm tra UTF-8, Markdown, khoảng trắng, tệp trống và secrets đạt yêu cầu.
- Báo cáo đủ kết quả, giới hạn, checklist và đề xuất. Chỉ chuyển sang `READY FOR REVIEW` sau kiểm tra. Project Leader quyết định nghiệm thu.

## 9. Phụ thuộc

Git, quyền truy cập origin, [quy định dự án](../../../../AGENTS.md) và hai quyết định về repository và tài liệu.

## 10. Ràng buộc

Dừng nếu việc đổi nhánh có thể ảnh hưởng thay đổi chưa lưu. Không tự stash, reset, ghi đè, xóa lịch sử, merge, force push, đổi cấu hình Git toàn cục hay quyền hiển thị repository.

Theo chỉ dẫn bổ sung, chỉ sau khi các kiểm tra bắt buộc đều PASS mới commit riêng Step 00 với thông điệp `chore(demo): initialize demo v0.1 workspace and documentation foundation` và chạy `git push -u origin demo/v0.1`. Báo SHA và đường dẫn nhánh, dừng trước Step 01.

## 11. Trạng thái

**READY FOR REVIEW** · [Checklist và kết quả](../changes/2027-01-02-step-00-initialization.md).
