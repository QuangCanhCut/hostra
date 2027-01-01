# HOSTRA AI Demo v0.1 — Quy ước làm việc

Áp dụng [chỉ dẫn gốc](../../../../AGENTS.md) và [chỉ dẫn demo](../../AGENTS.md). Các đề xuất bên dưới cần được nhóm xác nhận.

## Tổ chức và sở hữu

- Dùng tiếng Anh cho tên tệp, thư mục, biến, hàm và lớp. Viết tài liệu tiếng Việt có dấu, UTF-8, dùng liên kết tương đối. Tuân theo cách đặt tên của module hiện có.
- Đặt tài nguyên riêng tại `demos/v0.1/`. Phần dùng lại lâu dài thuộc khu vực tương ứng theo [ADR-001](../decisions/001-repository-strategy.md). Xác định bên chịu trách nhiệm cho từng module và trạng thái trước khi sửa. Giữ thẩm quyền nghiệp vụ ở backend.
- Làm theo nguyên tắc contract-first. Thống nhất [hợp đồng và phiên bản](../architecture/api-contracts.md) trước khi triển khai liên module. Không sao chép định nghĩa sang nhiều nguồn độc lập.

## Git và review

Kiểm tra nhánh, trạng thái và diff trước khi sửa và trước khi commit. Chỉ stage tệp đúng nhiệm vụ. Nhánh tích hợp là `demo/v0.1`. Giữ riêng các nhánh nghiên cứu. Không tự merge vào `main`.

**PROPOSED** cho các Step sau, dựa trên lịch sử Git hiện có.

- Nhánh công việc khi cần dùng `feat/<short-name>` hoặc `fix/<short-name>`.
- Commit theo `type(scope): summary`, ví dụ `docs(demo): update setup guide`.
- PR tích hợp hướng tới `demo/v0.1`. Nêu Step, phạm vi, ảnh hưởng đến contract, rủi ro, kiểm thử và liên kết báo cáo. Mời người phụ trách module liên quan review.

## Secrets và media

Giữ khóa và thông tin riêng tư ngoài Git. Dùng mẫu cấu hình an toàn. Kiểm tra quyền sử dụng, đồng ý của chủ thể và thời hạn trước khi dùng tài nguyên. Không commit hình ảnh cá nhân, giọng nói, video thô, media tự sinh hay đầu ra runtime. Rà soát manifest để loại bỏ thông tin nhạy cảm và URL riêng tư trước khi stage.

## Kết thúc phiên

1. Cập nhật đặc tả, checklist, mục lục, kiến trúc đã xác nhận và ADR liên quan theo [ADR-002](../decisions/002-documentation-strategy.md).
2. Với mỗi phiên lớn, tạo `YYYY-MM-DD-step-XX-short-description.md` tại `docs/changes/` của demo theo ngày Việt Nam. Bản sửa dùng `YYYY-MM-DD-step-XX-rev-YY-short-description.md`. Giữ nguyên lịch sử.
3. Ghi lệnh, kỳ vọng, kết quả thực tế, bằng chứng và trạng thái `PASS`, `FAIL`, `BLOCKED`, `NOT RUN` hoặc `NOT APPLICABLE`. Giải thích kiểm tra bị chặn, bỏ qua hoặc không áp dụng. Nêu rủi ro và TODO.
4. Thêm tóm tắt mới nhất lên đầu [Changelog](../changes/changelog.md) và liên kết báo cáo. Dành `artifacts/reports/` cho kết quả tự sinh.
