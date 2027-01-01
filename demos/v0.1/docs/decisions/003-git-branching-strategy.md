- ADR ID: ADR-003
- Title: Git Branching Strategy
- Date: 2027-01-02
- Status: ACCEPTED
- Scope: Branch, commit và review dành riêng cho HOSTRA AI Demo v0.1

# Bối cảnh

Demo đã có nhánh tích hợp và nhiều phần cần phát triển độc lập. Quy ước Git trong hướng dẫn ban đầu còn ở mức đề xuất. Project Leader đã xác nhận quy ước dưới đây trong yêu cầu Step 00 Revision 01.

# Quyết định

Dùng `demo/v0.1` làm integration branch. Các branch công việc tách từ nhánh này sau khi đồng bộ, mỗi branch có một phạm vi cụ thể. Tên branch dùng `feat/demo-<short-name>`, `fix/demo-<short-name>`, `docs/demo-<short-name>`, `test/demo-<short-name>`, `refactor/demo-<short-name>` hoặc `chore/demo-<short-name>`.

Mapping dự kiến gồm `docs/demo-architecture`, `feat/demo-contracts`, `feat/demo-backend`, `feat/demo-orchestrator`, `feat/demo-media-controller`, `feat/demo-gstreamer`, `feat/demo-livekit`, `feat/demo-frontend` và `feat/demo-comment-processing`. Chỉ tạo branch tương ứng khi bắt đầu nhiệm vụ.

Tạo PR về `demo/v0.1`. Project Leader review và nghiệm thu trước khi merge. Không tự động tạo PR về `main`, merge research branch vào demo hoặc merge toàn bộ demo vào `main`. Các research branch hiện tại giữ nguyên tên và mục đích.

Dùng Conventional Commits theo dạng `type(scope): summary`. [Quy ước làm việc](../guides/coding-conventions.md) liệt kê mapping, workflow và ví dụ commit. [Hướng dẫn thiết lập](../guides/setup.md) trình bày cách đồng bộ và bắt đầu nhiệm vụ.

Riêng Step 00 Revision 01 được người giao việc cho phép commit các tài liệu đúng phạm vi, gồm nội dung local chưa commit, và push trực tiếp lên `demo/v0.1` sau khi các kiểm tra bắt buộc PASS. Đợt này không tạo branch mới.

# Lý do

Tiền tố demo giúp nhận diện nhánh công việc trong monorepo. Một đích tích hợp chung giúp review các phần phụ thuộc và đối chiếu tiêu chí nghiệm thu trước khi hợp nhất.

# Hệ quả

Cập nhật hướng dẫn và chỉ dẫn Agent theo quyết định này. Bảng mapping thể hiện dự kiến công việc, không xác nhận các branch hoặc module đã tồn tại. Việc chuyển thành phần sang sản phẩm chính thức tiếp tục theo [ADR-001](001-repository-strategy.md).
