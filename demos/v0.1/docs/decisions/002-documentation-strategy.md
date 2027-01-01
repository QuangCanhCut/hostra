- ADR ID: ADR-002
- Title: Documentation Strategy
- Date: 2027-01-02
- Status: ACCEPTED
- Scope: Tài liệu và nghiệm thu HOSTRA AI Demo v0.1

# Bối cảnh

Nhiều người và AI Agent cùng làm việc qua nhiều phiên. Nhóm cần tìm được trạng thái hiện tại và căn cứ cho từng thay đổi.

# Quyết định

Dùng `demos/v0.1/docs/` làm trung tâm, với [docs/README.md](../README.md) là Documentation Index. Tách Architecture, Decisions, Changes, Guides và Specs. Ghi quyết định bằng Lightweight ADR, lịch sử bằng Session Logs và Changelog. Mọi Step quan trọng phải có hồ sơ. Lưu báo cáo nghiệm thu trong `docs/changes/` của demo.

# Lý do

Mục lục giúp tìm đúng tài liệu. Việc tách đề xuất, quyết định và bằng chứng giúp người đọc đánh giá mức độ sẵn sàng.

# Hệ quả

AI Agent cập nhật tài liệu liên quan sau mỗi nhiệm vụ. Giữ lịch sử nghiệm thu, liên kết đến báo cáo từ Changelog và tách kết quả tự sinh sang `artifacts/reports/`.
