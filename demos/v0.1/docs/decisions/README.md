# HOSTRA AI Demo v0.1 — Architecture Decision Records

Mỗi Lightweight ADR giải thích một quyết định quan trọng, lý do và hệ quả để người đọc có thể truy vết mà không cần đọc toàn bộ nhật ký.

| ID | Quyết định | Ngày | Trạng thái |
| --- | --- | --- | --- |
| ADR-001 | [Repository Strategy](001-repository-strategy.md) | 2027-01-02 | ACCEPTED |
| ADR-002 | [Documentation Strategy](002-documentation-strategy.md) | 2027-01-02 | ACCEPTED |
| ADR-003 | [Git Branching Strategy](003-git-branching-strategy.md) | 2027-01-02 | ACCEPTED |

## Cách ghi nhận

1. Kiểm tra quyết định hiện có. Dùng số tiếp theo, đủ ba chữ số, không tái sử dụng số cũ. Đặt tên `NNN-short-decision-name.md`.
2. Ghi một quyết định mỗi tệp. Dùng `PROPOSED` khi đề xuất, `ACCEPTED` khi có xác nhận phê duyệt và `REJECTED` nếu bị bác bỏ.
3. Khi quyết định mới được duyệt thay thế quyết định cũ, giữ bản cũ, đánh dấu `SUPERSEDED` và liên kết hai chiều. Cập nhật bảng, [mục lục](../README.md) và [lịch sử](../changes/changelog.md).

## Mẫu

```markdown
- ADR ID: ADR-NNN
- Title: Tên quyết định
- Date: YYYY-MM-DD
- Status: PROPOSED
- Scope: Phạm vi ảnh hưởng

# Bối cảnh

Vấn đề và ràng buộc.

# Quyết định

Phương án và tình trạng phê duyệt.

# Lý do

Căn cứ lựa chọn.

# Hệ quả

Lợi ích, đánh đổi và việc cần theo dõi.
```
