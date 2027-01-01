# HOSTRA AI Demo v0.1 — Step 00, bản bổ sung 01

Ngày 2027-01-02 · Codex · Nhánh `demo/v0.1` · Mốc ban đầu `fcdf0d1` · READY FOR REVIEW

## Phạm vi

Bổ sung [hướng dẫn cấu trúc thư mục](../guides/folder-structure.md) sau [phiên khởi tạo](2027-01-02-step-00-initialization.md). Giữ nguyên báo cáo gốc, cấu trúc thư mục, đặc tả, ADR, kiến trúc và Data Contract.

- Tạo hướng dẫn và nhật ký này.
- Cập nhật [README demo](../../README.md), [Documentation Index](../README.md) và [Changelog](changelog.md).
- Phân biệt tệp thật với ví dụ dự kiến, đối chiếu mười cặp thư mục và minh họa tình huống hỏi giá mật ong.

## Kiểm tra

Kiểm tra trực tiếp bằng `Get-ChildItem -Force -Recurse demos/v0.1`, đối chiếu với `git ls-tree -r -d --name-only HEAD -- demos/v0.1` và dùng Python chuẩn trong bộ nhớ (`python -B -`) để kiểm tra tài liệu.

| Nội dung | Kỳ vọng và kết quả thực tế | Kết quả |
| --- | --- | --- |
| Cây thư mục | Gốc và 33 thư mục con khớp Git. Cả 34 đường dẫn đều có chú thích, năm mục giải thích và một dòng nhiệm vụ. | PASS |
| Trạng thái và ví dụ | 22 EMPTY, 7 INITIALIZED, 5 PLANNED khớp nội dung trên đĩa. Các tệp minh họa dự kiến chưa được tạo. | PASS |
| Nội dung nghiệp vụ | Đủ 10 cặp so sánh và tình huống hỏi giá, gồm cả trường hợp thiếu bằng chứng. | PASS |
| Điều hướng | 100/100 liên kết hợp lệ trong 16 tệp Markdown. Mục lục dẫn trực tiếp đến 15 tài liệu còn lại. | PASS |
| Phạm vi và định dạng | `git status -sb -uall` chỉ có 5 tệp Markdown. UTF-8, bảng, khối mã và khoảng trắng đạt yêu cầu. `git diff --check` không báo lỗi. | PASS |
| Kiểm thử runtime | Chỉ cập nhật tài liệu, không thay đổi ứng dụng. | NOT APPLICABLE |

## Giới hạn

Các mốc phân bổ theo thư mục là gợi ý dựa trên kế hoạch hiện có. Chưa có giá mật ong được xác minh hoặc luồng trả lời chạy thực tế. Không bắt đầu Step 01.
