# HOSTRA AI Demo v0.1 — Quy ước làm việc

Áp dụng [chỉ dẫn gốc](../../../../AGENTS.md) và [chỉ dẫn demo](../../AGENTS.md). Quy ước Git dưới đây đã được Project Leader xác nhận trong [ADR-003](../decisions/003-git-branching-strategy.md).

## Tổ chức và sở hữu

- Dùng tiếng Anh cho tên tệp, thư mục, biến, hàm và lớp. Viết tài liệu tiếng Việt có dấu, UTF-8, dùng liên kết tương đối. Tuân theo cách đặt tên của module hiện có.
- Đặt tài nguyên riêng tại `demos/v0.1/`. Phần dùng lại lâu dài thuộc khu vực tương ứng theo [ADR-001](../decisions/001-repository-strategy.md). Xác định bên chịu trách nhiệm cho từng module và trạng thái trước khi sửa. Giữ thẩm quyền nghiệp vụ ở backend.
- Làm theo nguyên tắc contract-first. Thống nhất [hợp đồng và phiên bản](../architecture/api-contracts.md) trước khi triển khai liên module. Không sao chép định nghĩa sang nhiều nguồn độc lập.

## Git và review

Nhánh tích hợp là `demo/v0.1`. Kiểm tra nhánh, trạng thái và diff trước khi sửa và trước khi commit. Chỉ stage tệp đúng nhiệm vụ.

### Đặt tên branch

| Loại công việc | Mẫu tên |
| --- | --- |
| Tính năng | `feat/demo-<short-name>` |
| Sửa lỗi | `fix/demo-<short-name>` |
| Tài liệu | `docs/demo-<short-name>` |
| Kiểm thử | `test/demo-<short-name>` |
| Tái cấu trúc | `refactor/demo-<short-name>` |
| Bảo trì | `chore/demo-<short-name>` |

Mỗi branch tập trung vào một phạm vi. Chỉ tạo branch tương ứng khi bắt đầu nhiệm vụ. Danh sách sau là mapping dự kiến.

| Phạm vi | Branch dự kiến |
| --- | --- |
| Kiến trúc | `docs/demo-architecture` |
| Data Contract | `feat/demo-contracts` |
| Backend | `feat/demo-backend` |
| Điều phối | `feat/demo-orchestrator` |
| Điều khiển media | `feat/demo-media-controller` |
| Phát GStreamer | `feat/demo-gstreamer` |
| Truyền tải LiveKit | `feat/demo-livekit` |
| Frontend | `feat/demo-frontend` |
| Xử lý bình luận | `feat/demo-comment-processing` |

### Quy trình Git

1. Kiểm tra và bảo toàn thay đổi chưa commit. Đồng bộ `demo/v0.1` với `origin/demo/v0.1` trước khi tạo branch công việc.
2. Tách branch công việc từ `demo/v0.1` đã đồng bộ, đặt tên theo bảng trên.
3. Giới hạn thay đổi theo nhiệm vụ, kiểm tra diff, chạy kiểm thử phù hợp và cập nhật tài liệu.
4. Tạo Pull Request về `demo/v0.1`, nêu Step, phạm vi, ảnh hưởng đến contract, rủi ro, kiểm thử và liên kết báo cáo. Không tự động tạo PR về `main`.
5. Project Leader review và nghiệm thu trước khi merge. Không tự động merge research branch vào demo hoặc toàn bộ demo vào `main`. Giữ nguyên tên và mục đích của các research branch hiện tại.

Revision 01 của Step 00 được người giao việc cho phép commit và push trực tiếp lên `demo/v0.1`, gồm phần tài liệu local chưa commit. Quyền này chỉ áp dụng cho đợt hoàn thiện đó.

### Commit

Dùng Conventional Commits với dạng `type(scope): summary`. Scope thể hiện phần thay đổi như `demo` hoặc `media`.

```text
feat(demo): implement comment processing
feat(media): implement continuous gstreamer playout
docs(demo): update solution architecture
fix(demo): resolve playback interruption
test(demo): add integration tests
chore(demo): update workspace configuration
```

## Secrets và media

Giữ khóa và thông tin riêng tư ngoài Git. Dùng mẫu cấu hình an toàn. Kiểm tra quyền sử dụng, đồng ý của chủ thể và thời hạn trước khi dùng tài nguyên. Không commit hình ảnh cá nhân, giọng nói, video thô, media tự sinh hay đầu ra runtime. Rà soát manifest để loại bỏ thông tin nhạy cảm và URL riêng tư trước khi stage.

## Kết thúc phiên

1. Cập nhật đặc tả, checklist, mục lục, kiến trúc đã xác nhận và ADR liên quan theo [ADR-002](../decisions/002-documentation-strategy.md).
2. Với mỗi phiên lớn, tạo `YYYY-MM-DD-step-XX-short-description.md` tại `docs/changes/` của demo theo ngày Việt Nam. Bản sửa dùng `YYYY-MM-DD-step-XX-rev-YY-short-description.md`. Giữ nguyên lịch sử.
3. Ghi lệnh, kỳ vọng, kết quả thực tế, bằng chứng và trạng thái `PASS`, `FAIL`, `BLOCKED`, `NOT RUN` hoặc `NOT APPLICABLE`. Giải thích kiểm tra bị chặn, bỏ qua hoặc không áp dụng. Nêu rủi ro và TODO.
4. Thêm tóm tắt mới nhất lên đầu [Changelog](../changes/changelog.md) và liên kết báo cáo. Dành `artifacts/reports/` cho kết quả tự sinh.
