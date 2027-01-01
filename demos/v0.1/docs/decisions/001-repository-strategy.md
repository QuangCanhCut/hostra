- ADR ID: ADR-001
- Title: Repository Strategy
- Date: 2027-01-02
- Status: ACCEPTED
- Scope: Repository và tích hợp HOSTRA AI Demo v0.1

# Bối cảnh

Demo cần tận dụng công việc hiện có trong khi các nhóm vẫn thử nghiệm trên những nhánh độc lập.

# Quyết định

Project Leader xác nhận dùng monorepo `QuangCanhCut/hostra`, nhánh tích hợp `demo/v0.1` và thư mục `demos/v0.1/`. Tái sử dụng thành phần phù hợp. Phát triển module có giá trị lâu dài tại khu vực tương ứng trong monorepo. Không tự động merge toàn bộ demo vào `main`.

# Lý do

Nhóm có thể dùng chung lịch sử và ranh giới module, đồng thời tách tài nguyên của phiên trình diễn khỏi phần sản phẩm.

# Hệ quả

Mỗi thành phần cần được review trước khi chuyển sang sản phẩm chính thức. Thay đổi ngoài thư mục demo cần xác định rõ phạm vi và tuân thủ chỉ dẫn tại nơi sửa.
