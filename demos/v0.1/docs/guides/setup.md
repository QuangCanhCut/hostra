# HOSTRA AI Demo v0.1 — Thiết lập workspace

## Lấy nhánh tích hợp

Step 00 chỉ cần Git để lấy tài liệu. Sau khi nhánh được công bố trên GitHub, dùng các lệnh sau cho bản clone mới.

```powershell
git clone https://github.com/QuangCanhCut/hostra.git hostra-ai
Set-Location hostra-ai
git switch --track origin/demo/v0.1
git status -sb
```

Với bản clone sẵn có, kiểm tra `git status -sb` trước. Giữ nguyên công việc chưa lưu nếu chuyển nhánh có thể ảnh hưởng đến nó. Chạy `git fetch origin` rồi dùng `git switch demo/v0.1` nếu đã có nhánh local, hoặc `git switch --track origin/demo/v0.1` nếu chỉ có nhánh remote. Xác nhận nhánh hiện tại và upstream là `demo/v0.1` và `origin/demo/v0.1`.

## Bắt đầu nhiệm vụ demo

Theo [quy ước branch đã duyệt](coding-conventions.md) và [ADR-003](../decisions/003-git-branching-strategy.md), đồng bộ nhánh tích hợp trước khi tách branch công việc. Các lệnh sau dùng khi cây làm việc sạch và đã có nhánh local `demo/v0.1`.

```powershell
git status -sb
git fetch origin
git switch demo/v0.1
git merge --ff-only origin/demo/v0.1
git status -sb
```

Chỉ tiếp tục khi nhánh đã đồng bộ. Nếu fast-forward thất bại hoặc local đi trước remote, kiểm tra lịch sử và xử lý trạng thái đồng bộ trước khi tạo branch. Bảo toàn thay đổi chưa commit, không tự stash, reset hay ghi đè.

Khi bắt đầu nhiệm vụ cụ thể, tạo một branch theo mẫu `feat/demo-<short-name>`, `fix/demo-<short-name>`, `docs/demo-<short-name>`, `test/demo-<short-name>`, `refactor/demo-<short-name>` hoặc `chore/demo-<short-name>`. Ví dụ lệnh dưới chỉ dành cho lúc bắt đầu nhiệm vụ kiến trúc.

```powershell
git switch -c docs/demo-architecture demo/v0.1
```

Tạo PR về `demo/v0.1` và chờ Project Leader review, nghiệm thu trước khi merge. Giữ nguyên các research branch. Riêng Step 00 Revision 01 được phép hoàn thiện và push trực tiếp trên nhánh tích hợp theo yêu cầu, không tạo branch công việc trong đợt này.

## Kiểm tra môi trường

- [README gốc](../../../../README.md) mô tả frontend mock trong `apps/web/` và PoC độc lập trong `experiments/`. Các môi trường đó có phạm vi riêng.
- Mở [README demo](../../README.md) và [Documentation Index](../README.md). Chọn đặc tả, quyết định và báo cáo theo Step.
- `demos/v0.1/.env.example` chỉ có chú thích. Chưa cần tạo tệp môi trường hoặc cài dependency cho Step 00.

## Điều kiện còn thiếu

Chưa có lệnh chạy demo, luồng GStreamer–LiveKit tích hợp hay phiên livestream end-to-end. Sau khi có thiết kế và bằng chứng thử nghiệm, bổ sung công cụ, phiên bản, cấu hình an toàn, cách lấy media hợp lệ và quy trình kiểm tra khởi chạy.
