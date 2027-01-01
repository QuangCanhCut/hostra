# HOSTRA AI Demo v0.1 — Phạm vi Data Contract

**DRAFT — PENDING STEP 02**

Tài liệu này tập hợp câu hỏi cho các bên trao đổi dữ liệu sau khi làm rõ [kiến trúc](overview.md). Demo chưa có hợp đồng được phê duyệt.

## Ranh giới cần làm rõ

| Giữa các bên dự kiến | Câu hỏi cho Step 02 |
| --- | --- |
| Điều khiển và quản lý phiên | Ai xác nhận quyền, phiên bản và kết quả áp dụng lệnh? Xử lý lệnh trùng hoặc cũ thế nào? |
| Phòng xem và xử lý bình luận | Cần giữ thông tin nào để hiểu câu hỏi và hạn chế dữ liệu cá nhân? |
| Xử lý bình luận và điều phối | Làm sao phân biệt ý định rõ ràng, không chắc chắn và ngoài phạm vi? |
| Tri thức, tài nguyên và điều phối | Làm sao đối chiếu phiên bản sản phẩm, bằng chứng và quyền sử dụng clip? |
| Điều phối và phát media | Dựa vào đâu để xác nhận kết quả phát, xử lý lỗi và tiếp tục đúng đoạn? |

## Phiên bản và nguồn tham chiếu

- Xác định bên sở hữu, bên sử dụng, cách quản lý phiên bản và kiểm tra tương thích trước khi triển khai. Thay đổi phá vỡ tương thích cần phiên bản mới, kế hoạch chuyển đổi, cập nhật bên sử dụng, kiểm thử và tài liệu.
- Theo [quy ước monorepo](../../../../README.md), schema dùng chung sau phê duyệt được tham chiếu từ [packages/contracts](../../../../packages/contracts/). Bổ sung liên kết chính xác và phiên bản tại đây khi có tệp thật. Vị trí schema riêng của demo còn chờ quyết định.
- Định dạng, tên giao diện và cấu trúc dữ liệu còn để mở. Ghi nhận quyết định qua [ADR](../decisions/README.md) và thay đổi qua [Changelog](../changes/changelog.md).
