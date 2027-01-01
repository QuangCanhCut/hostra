# HOSTRA AI Demo v0.1 — Tổng quan kiến trúc

**DRAFT — PENDING STEP 01**

Mục tiêu là giữ luồng phát liên tục khi chuyển từ phần giới thiệu sang trả lời bình luận rồi quay lại đúng điểm trong kịch bản. Xem [hành trình dự kiến](../../README.md) và [Baseline v1.2 của dự án](../../../../docs/01-solution-architecture/HOSTRA_AI_Solution_Architecture_Baseline_v1.2.docx) để đối chiếu phạm vi demo với MVP.

## Ràng buộc đã xác nhận

- Một phòng riêng, một sản phẩm, phiên 3–5 phút. Chuẩn bị video, TTS và lip-sync trước phiên. Xử lý bình luận và điều phối trong phiên.
- Chỉ Workspace Owner được bắt đầu phiên. Operator được phân công chỉ điều khiển trong phạm vi được cấp. Người xem chỉ nhận luồng media và có thể bình luận.
- Backend giữ quyền quyết định trạng thái nghiệp vụ, xử lý lệnh đồng thời và phiên bản cũ. Cần kiểm tra quyền sử dụng còn hiệu lực, thông tin được chứng minh và SKU đủ điều kiện trước khi phát.
- Chỉ một đầu mối quyết định lượt nói và phát. Hoàn tất phát cần xác nhận từ khâu phát. Hoàn tất tổng hợp giọng nói chưa chứng minh người xem đã nghe.

## Phương án dự kiến

| Thành phần | Trách nhiệm cần xem xét |
| --- | --- |
| Điều khiển phiên và phòng xem | Điều khiển theo quyền, vào phòng qua QR và tiếp nhận bình luận. |
| Xử lý bình luận | Nhận diện câu hỏi về giá hoặc xuất xứ. |
| Orchestrator | Chọn nội dung đủ điều kiện, sắp lượt và xác định điểm tiếp tục. |
| Media Controller | Thực thi chuyển clip tại điểm hợp lệ, phản hồi kết quả phát và hỗ trợ dự phòng. |
| GStreamer và LiveKit | Thử nghiệm phát liên tục và truyền luồng đến phòng riêng. |

## Câu hỏi mở cho Step 01

- Thành phần nào chịu trách nhiệm cuối cùng cho mỗi quyết định chuyển lượt và xác nhận đã phát?
- Khi nào được ngắt, bỏ qua câu hỏi, dùng clip dự phòng hoặc tiếp tục nếu thiếu xác nhận phát?
- Có thể tái sử dụng phần nào của các PoC và cần bằng chứng gì để kiểm chứng toàn luồng?

## Trạng thái triển khai

Step 00 chỉ tạo tài liệu. Chưa kiểm chứng tích hợp hay chọn hạ tầng, công nghệ lưu trữ, giao thức, framework, cơ chế xác thực hoặc mô hình trạng thái chi tiết. [Hợp đồng dữ liệu](api-contracts.md) còn chờ Step 02.
