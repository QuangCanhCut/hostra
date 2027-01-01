# HOSTRA AI Interactive Demo v0.1

**Đang khởi tạo.** Step 00 chỉ thiết lập nền tảng phát triển và tài liệu. Demo chưa có runtime hoàn chỉnh hay Data Contract được phê duyệt. Chưa thể chạy livestream end-to-end.

## Mục tiêu và phạm vi dự kiến

Trong 14 ngày, nhóm hướng tới một phiên trình diễn 3–5 phút trước vòng bán kết. Workspace Owner bắt đầu phiên trong phòng riêng của HOSTRA. Người xem quét mã QR, nhập biệt danh và bình luận khi AI Presenter đang giới thiệu một sản phẩm.

- Mật ong là ứng viên. Giá, xuất xứ và dữ liệu thương mại còn chờ xác minh.
- Video, TTS và lip-sync được chuẩn bị trước theo kế hoạch. Hai nhóm câu hỏi trọng tâm là `ASK_PRICE` và `ASK_ORIGIN`.
- Trong phiên, hệ thống dự kiến nhận diện ý định và điều phối câu trả lời theo thời gian thực. Media Controller chuyển clip tại điểm hợp lệ, có phương án dự phòng và tiếp tục kịch bản. Người vận hành có quyền có thể kết thúc phiên.
- GStreamer và LiveKit lần lượt là hướng thử nghiệm cho phát liên tục và truyền tải. Nhóm chưa xác thực luồng tích hợp.

## Ngoài phạm vi

Tích hợp TikTok Shop, Shopee, tạo video, TTS hay lip-sync trong thời gian thực, RAG và Autonomous Sales Agent hoàn chỉnh, hạ tầng production và triển khai đa tenant.

## Cấu trúc trong `demos/v0.1/`

Xem [hướng dẫn cấu trúc thư mục](docs/guides/folder-structure.md) để tìm nơi lưu từng loại tệp và theo dõi ví dụ người xem hỏi giá khi AI Presenter đang nói.

| Thư mục | Vai trò |
| --- | --- |
| `docs/` | Mục lục, kiến trúc, quyết định, lịch sử, hướng dẫn và đặc tả. |
| `configs/` | Cấu hình mẫu không nhạy cảm khi có thiết kế. |
| `data/` | Dữ liệu sản phẩm, tri thức, ý định và bình luận được phép dùng. |
| `scenarios/` | Kịch bản trình diễn. |
| `assets/` | Video kể chuyện, trả lời, dự phòng, chờ, cùng âm thanh, hình ảnh và mẫu. |
| `scripts/` | Tiện ích riêng của demo khi cần. |
| `tests/` | Dữ liệu kiểm thử, kiểm thử tích hợp, end-to-end và smoke. |
| `artifacts/` | Log, số đo, bản ghi và báo cáo tự sinh cục bộ. |

## Bắt đầu

1. Theo [hướng dẫn thiết lập](docs/guides/setup.md) để kiểm tra nhánh.
2. Mở [Documentation Index](docs/README.md), chọn Step và đọc đặc tả tương ứng.
3. Đối chiếu [danh sách ADR](docs/decisions/README.md) và [Changelog](docs/changes/changelog.md) trước khi sửa. AI Agent cần tuân thủ [chỉ dẫn cục bộ](AGENTS.md).
