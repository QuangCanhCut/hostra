# Chỉ dẫn cho AI Agent trong HOSTRA AI Demo v0.1

Áp dụng trong `demos/v0.1/`, bổ sung cho [AGENTS.md ở gốc](../../AGENTS.md). Giữ nguyên mọi quy định cấp cao hơn. Khi giao việc demo có sửa tệp ở thư mục khác, người giao việc cần yêu cầu Agent đọc rõ tệp này và [Documentation Index](docs/README.md) vì phạm vi tự động có thể chỉ bao phủ cây thư mục này.

## Trước khi bắt đầu

1. Đọc chỉ dẫn ở gốc, sau đó đọc tệp này và mục lục tài liệu demo.
2. Xác định Step được giao. Đọc đặc tả, ADR, tài liệu kiến trúc và nhật ký gần nhất liên quan. Chỉ đọc phần cần thiết.
3. Kiểm tra `git branch --show-current`, `git status -sb` và các thay đổi staged, unstaged, untracked. Xác định danh sách tệp được phép sửa trước khi làm.
4. Đối với nhiệm vụ demo tiếp theo, làm theo [ADR-003](docs/decisions/003-git-branching-strategy.md) và [quy ước Git](docs/guides/coding-conventions.md). Đồng bộ `demo/v0.1`, chỉ tạo branch khi bắt đầu nhiệm vụ và mở PR về `demo/v0.1`. Project Leader review và nghiệm thu trước khi merge. Giữ nguyên tên, mục đích các research branch. Step 00 Revision 01 được phép commit và push trực tiếp lên nhánh tích hợp theo yêu cầu.

## Trong khi thực hiện

- Giữ đúng phạm vi Step và module. Bảo toàn công việc dở dang của người khác. Tránh thêm dependency không cần thiết.
- Tôn trọng quyết định `ACCEPTED`. Bản `DRAFT` còn chờ xét duyệt. Không tự thay đổi Data Contract. Nếu có mâu thuẫn với tài liệu đã duyệt, nêu rõ điểm xung đột và phạm vi ảnh hưởng trước khi xử lý phần liên quan.
- Không hardcode secrets hoặc đưa dữ liệu nhạy cảm vào Git. Kiểm tra quyền sử dụng media, bằng chứng cho thông tin sản phẩm và điều kiện SKU trước khi phát.
- Giữ một đầu mối điều phối lời nói và phát nội dung. Chỉ xác nhận phát xong dựa trên phản hồi từ khâu phát. TTS hoàn tất chưa đủ. Chỉ báo tính năng hoạt động khi có kiểm thử chứng minh.

## Sau mỗi nhiệm vụ lớn

1. Rà soát toàn bộ thay đổi, chạy các kiểm tra liên quan và khả thi. Ghi lệnh, kết quả, giới hạn và lý do nếu bỏ qua.
2. Cập nhật tài liệu theo thực tế, gồm mục lục khi cần, `specs/` và checklist. Cập nhật `architecture/` khi thay đổi đã xác nhận. Ghi quyết định quan trọng vào ADR và phản ánh đúng trạng thái phê duyệt.
3. Lưu mọi báo cáo công việc và nghiệm thu tại `demos/v0.1/docs/changes/`. Tạo nhật ký mới theo [quy ước](docs/guides/coding-conventions.md) và cập nhật [Changelog](docs/changes/changelog.md). Giữ lịch sử cũ.
4. Báo cáo kết quả kèm đường dẫn nhật ký, rủi ro và việc còn lại. Chỉ commit, push hoặc merge khi được phép cho nhiệm vụ đó.

## Điều kiện hoàn thành

Chỉ đặt `READY FOR REVIEW` khi đủ bàn giao, đã thực hiện các kiểm tra bắt buộc, ghi rõ các kiểm tra chưa thể chạy, cập nhật tài liệu, nhật ký và Changelog, giải thích mọi thay đổi ngoài phạm vi và báo cáo rủi ro cùng TODO. Chỉ Project Leader hoặc người được ủy quyền mới xác nhận `ACCEPTED`. Step 00 chờ Project Leader nghiệm thu.
