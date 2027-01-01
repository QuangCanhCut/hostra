# HOSTRA AI Demo v0.1 — Hướng dẫn cấu trúc thư mục

## 1. Tổng quan cấu trúc thư mục

Cây thư mục ở Step 00 gồm `demos/v0.1/` và 33 thư mục con. Các đường dẫn bên dưới tính từ thư mục demo, trừ khi ghi rõ gốc repository.

```text
demos/v0.1/                     # Không gian làm việc của bản demo
├── docs/                       # Mục lục và hồ sơ dự án demo
│   ├── architecture/           # Kiến trúc và ranh giới trao đổi
│   ├── decisions/              # Các quyết định và lý do
│   ├── changes/                # Nhật ký và báo cáo nghiệm thu
│   ├── guides/                 # Hướng dẫn thực hành
│   └── specs/                  # Yêu cầu và tiêu chí nghiệm thu
├── configs/                    # Cấu hình phiên demo
├── data/                       # Dữ liệu nghiệp vụ
│   ├── products/               # Hồ sơ sản phẩm
│   ├── knowledge/              # Căn cứ cho câu trả lời
│   ├── intents/                # Nhóm ý định của người xem
│   └── comments/               # Bình luận mẫu
├── scenarios/                  # Kịch bản và trình tự nội dung
├── assets/                     # Tài nguyên đa phương tiện đầu vào
│   ├── videos/                 # Thư viện clip người dẫn
│   │   ├── storytelling/       # Clip giới thiệu sản phẩm
│   │   ├── responses/          # Clip trả lời bình luận
│   │   ├── fallback/           # Clip dự phòng khi gặp sự cố
│   │   └── idle/               # Clip chờ trong phiên
│   ├── audios/                 # Âm thanh chuẩn bị trước
│   ├── images/                 # Hình ảnh sản phẩm và người dẫn
│   └── samples/                # Mẫu media để thử
├── scripts/                    # Tiện ích riêng của demo
├── tests/                      # Kiểm thử demo
│   ├── fixtures/               # Đầu vào kiểm thử cố định
│   ├── integration/            # Kiểm tra phối hợp module
│   ├── e2e/                    # Kiểm tra toàn bộ hành trình
│   └── smoke/                  # Kiểm tra nhanh trước buổi diễn
└── artifacts/                  # Đầu ra cục bộ của từng lần chạy
    ├── logs/                   # Nhật ký thực thi
    ├── metrics/                # Số đo trong phiên
    ├── recordings/             # Bản ghi phiên diễn tập
    └── reports/                # Báo cáo sinh tự động
```

## 2. Chức năng và nhiệm vụ từng thư mục

**Hiện có** là tệp trên nhánh `demo/v0.1` trong workspace này. **Dự kiến** chỉ là ví dụ về cách đặt tên và sử dụng sau này. Hiện 22 thư mục lá ngoài `docs/` chỉ có `.gitkeep` để Git giữ đường dẫn.

Các module liên quan là bên dự kiến sử dụng hoặc phụ trách nội dung. Các ví dụ về tệp và mốc thực hiện không phải quyết định về [kiến trúc](../architecture/overview.md) hay [Data Contract](../architecture/api-contracts.md).

### Workspace và tài liệu

#### `demos/v0.1/`

- **Chức năng** — Tập hợp tài liệu và tài nguyên riêng cho phiên trình diễn 3–5 phút.
- **Nhiệm vụ** — Kiểm tra nhánh và đọc phạm vi trước khi sửa.
- **Nội dung lưu trữ** — Hướng dẫn chung, quy tắc Git và mẫu môi trường.
- **Ví dụ hiện có** — `README.md`, `AGENTS.md`, `.gitignore`, `.env.example`.
- **Module liên quan** — Tất cả nhóm tham gia demo.

#### `docs/`

- **Chức năng** — Giúp thành viên và Agent tìm đúng tài liệu theo Step.
- **Nhiệm vụ** — Đồng bộ tiến độ với đặc tả và báo cáo.
- **Nội dung lưu trữ** — Mục lục, bảng tiến độ và năm nhóm tài liệu bên dưới.
- **Ví dụ hiện có** — `README.md`.
- **Module liên quan** — Tất cả module và AI Agent.

#### `docs/architecture/`

- **Chức năng** — Phân biệt ràng buộc đã xác nhận với câu hỏi thiết kế.
- **Nhiệm vụ** — Làm rõ trách nhiệm ở Step 01 và contract ở Step 02.
- **Nội dung lưu trữ** — Hai bản nháp về kiến trúc và trao đổi dữ liệu.
- **Ví dụ hiện có** — `overview.md`, `api-contracts.md`.
- **Module liên quan** — Điều khiển phiên, Orchestrator, Media Controller.

#### `docs/decisions/`

- **Chức năng** — Ghi lại vì sao nhóm chọn một phương án.
- **Nhiệm vụ** — Lập ADR riêng, ghi trạng thái và giữ lịch sử thay thế.
- **Nội dung lưu trữ** — Danh mục, mẫu ADR và ba quyết định đã duyệt.
- **Ví dụ hiện có** — `001-repository-strategy.md`, `002-documentation-strategy.md`.
- **Module liên quan** — Nhóm phụ trách module và Project Leader.

#### `docs/changes/`

- **Chức năng** — Truy vết thay đổi, kết quả kiểm tra và rủi ro.
- **Nhiệm vụ** — Tạo nhật ký mỗi phiên lớn, thêm liên kết vào Changelog.
- **Nội dung lưu trữ** — Lịch sử tóm tắt và báo cáo do người hoặc Agent viết.
- **Ví dụ hiện có** — `changelog.md`, `2027-01-02-step-00-initialization.md`.
- **Module liên quan** — Nhóm tích hợp, kiểm thử và AI Agent.

#### `docs/guides/`

- **Chức năng** — Giúp người mới lấy đúng nhánh và tìm nơi làm việc.
- **Nhiệm vụ** — Cập nhật hướng dẫn khi quy trình thay đổi.
- **Nội dung lưu trữ** — Hướng dẫn thiết lập, quy ước và bản đồ thư mục.
- **Ví dụ hiện có** — `setup.md`, `coding-conventions.md`, `folder-structure.md`.
- **Module liên quan** — Thành viên mới và AI Agent.

#### `docs/specs/`

- **Chức năng** — Xác định việc cần làm và giới hạn từng Step.
- **Nhiệm vụ** — Viết yêu cầu, tiêu chí và trình duyệt đặc tả.
- **Nội dung lưu trữ** — Đặc tả, kế hoạch, checklist và mẫu cho Step sau.
- **Ví dụ hiện có** — `README.md`, `step-00-initialization.md`.
- **Module liên quan** — Nhóm sản phẩm, triển khai và kiểm thử.

### Cấu hình, dữ liệu và kịch bản

#### `configs/`

- **Chức năng** — Tách lựa chọn vận hành khỏi nội dung bán hàng.
- **Nhiệm vụ** — Chuẩn bị mẫu cấu hình điều phối sau phê duyệt.
- **Nội dung lưu trữ** — Tham số phiên và tùy chọn phát không nhạy cảm.
- **Ví dụ dự kiến** — `session.example.yaml`, `playout.example.yaml`.
- **Module liên quan** — Điều khiển phiên, Orchestrator, Media Controller.

#### `data/`

- **Chức năng** — Tập hợp đầu vào cho phần giới thiệu và hỏi đáp.
- **Nhiệm vụ** — Soát nguồn dữ liệu và phiên bản dùng cùng nhau.
- **Nội dung lưu trữ** — Bốn nhóm dữ liệu bên dưới và danh mục nguồn nếu cần.
- **Ví dụ dự kiến** — `sources.md`.
- **Module liên quan** — Danh mục sản phẩm, tri thức, xử lý bình luận.

#### `data/products/`

- **Chức năng** — Xác định đúng sản phẩm đang được giới thiệu.
- **Nhiệm vụ** — Đối chiếu SKU, giá và xuất xứ với nguồn hợp lệ.
- **Nội dung lưu trữ** — Hồ sơ sản phẩm và các phiên bản thông tin thương mại.
- **Ví dụ dự kiến** — `honey.json`.
- **Module liên quan** — Danh mục sản phẩm và kiểm tra điều kiện SKU.

#### `data/knowledge/`

- **Chức năng** — Giúp đối chiếu nội dung có thể nói về sản phẩm.
- **Nhiệm vụ** — Gắn từng thông tin với nguồn và kiểm tra hiệu lực.
- **Nội dung lưu trữ** — Tri thức được phép dùng và tham chiếu bằng chứng.
- **Ví dụ dự kiến** — `honey-facts.md`, `price-sources.md`.
- **Module liên quan** — Kiểm chứng tri thức và điều phối nội dung.

#### `data/intents/`

- **Chức năng** — Mô tả cách phân biệt hỏi giá và hỏi xuất xứ.
- **Nhiệm vụ** — Chọn cách diễn đạt điển hình và trường hợp dễ nhầm.
- **Nội dung lưu trữ** — Mô tả nhóm ASK_PRICE, ASK_ORIGIN và câu minh họa.
- **Ví dụ dự kiến** — `ask-price.json`, `ask-origin.json`.
- **Module liên quan** — Xử lý bình luận P07.

#### `data/comments/`

- **Chức năng** — Cung cấp lời nhắn tự nhiên để diễn tập.
- **Nhiệm vụ** — Soạn câu hỏi đa dạng và loại thông tin cá nhân.
- **Nội dung lưu trữ** — Bình luận giả lập hoặc mẫu được phép sử dụng.
- **Ví dụ dự kiến** — `viewer-questions.csv`.
- **Module liên quan** — Phòng xem và xử lý bình luận P07.

#### `scenarios/`

- **Chức năng** — Mô tả diễn biến phiên từ giới thiệu đến hỏi đáp.
- **Nhiệm vụ** — Chia đoạn, soạn lời đáp, dự phòng và điểm tiếp tục.
- **Nội dung lưu trữ** — Kịch bản chính, nhánh trả lời và trình tự phát dự kiến.
- **Ví dụ dự kiến** — `main-script.json`, `price-response.json`, `fallback.md`.
- **Module liên quan** — Orchestrator và Media Controller.

### Tài nguyên đa phương tiện

#### `assets/`

- **Chức năng** — Tập hợp tài nguyên chuẩn bị trước phiên.
- **Nhiệm vụ** — Đối chiếu phiên bản, quyền sử dụng và sự đồng ý còn hiệu lực.
- **Nội dung lưu trữ** — Media cục bộ và danh mục tài nguyên an toàn nếu cần.
- **Ví dụ dự kiến** — `manifest.json`.
- **Module liên quan** — Nhóm chuẩn bị AI Presenter và Media Controller.

#### `assets/videos/`

- **Chức năng** — Phân loại video theo vai trò trong phiên.
- **Nhiệm vụ** — Kiểm tra tính tương thích giữa các nhóm clip.
- **Nội dung lưu trữ** — Bốn nhóm video bên dưới và danh mục clip nếu cần.
- **Ví dụ dự kiến** — `manifest.json`.
- **Module liên quan** — Chuẩn bị video và Media Controller.

#### `assets/videos/storytelling/`

- **Chức năng** — Minh họa từng đoạn trong kịch bản chính.
- **Nhiệm vụ** — Ghép đúng clip với đoạn kể và kiểm tra điểm chuyển.
- **Nội dung lưu trữ** — Video mở đầu, giới thiệu và kết thúc.
- **Ví dụ dự kiến** — `opening.mp4`, `honey-intro.mp4`.
- **Module liên quan** — Orchestrator và Media Controller.

#### `assets/videos/responses/`

- **Chức năng** — Cung cấp lời đáp đã chuẩn bị cho từng nhóm câu hỏi.
- **Nhiệm vụ** — Soát lời đáp theo SKU, bằng chứng và giá còn hiệu lực.
- **Nội dung lưu trữ** — Video trả lời giá hoặc xuất xứ.
- **Ví dụ dự kiến** — `ask-price.mp4`, `ask-origin.mp4`.
- **Module liên quan** — Orchestrator và Media Controller.

#### `assets/videos/fallback/`

- **Chức năng** — Cung cấp nội dung an toàn nếu clip dự kiến không dùng được.
- **Nhiệm vụ** — Kiểm tra lời thay thế tránh khẳng định chưa xác minh.
- **Nội dung lưu trữ** — Clip chuyển tiếp hoặc lời hẹn kiểm tra lại.
- **Ví dụ dự kiến** — `check-information.mp4`.
- **Module liên quan** — Orchestrator và Media Controller.

#### `assets/videos/idle/`

- **Chức năng** — Duy trì hình ảnh người dẫn trong khoảng chờ bình thường.
- **Nhiệm vụ** — Rà soát chuyển động và điểm nối khi chờ.
- **Nội dung lưu trữ** — Đoạn người dẫn tạm dừng hoặc lắng nghe.
- **Ví dụ dự kiến** — `listening.mp4`.
- **Module liên quan** — Media Controller.

#### `assets/audios/`

- **Chức năng** — Cung cấp lời đọc cho các clip trình diễn.
- **Nhiệm vụ** — Đối chiếu quyền dùng giọng, phát âm và đồng bộ khẩu hình.
- **Nội dung lưu trữ** — Âm thanh đã được phép sử dụng cho từng đoạn.
- **Ví dụ dự kiến** — `honey-intro.wav`, `ask-price.wav`.
- **Module liên quan** — Chuẩn bị TTS và lip-sync.

#### `assets/images/`

- **Chức năng** — Cung cấp hình tham chiếu khi chuẩn bị nội dung.
- **Nhiệm vụ** — Kiểm tra nguồn ảnh, quyền và phạm vi đồng ý.
- **Nội dung lưu trữ** — Ảnh sản phẩm hoặc hình người dẫn được cấp phép.
- **Ví dụ dự kiến** — `honey-jar.png`, `presenter.png`.
- **Module liên quan** — Chuẩn bị AI Presenter và giao diện phòng xem.

#### `assets/samples/`

- **Chức năng** — Cho phép thử chuyển clip trước khi có bộ media chính.
- **Nhiệm vụ** — Chọn mẫu ngắn, có quyền dùng và dễ phân biệt.
- **Nội dung lưu trữ** — Đoạn video hoặc âm thanh thử cục bộ.
- **Ví dụ dự kiến** — `transition-sample.mp4`.
- **Module liên quan** — Media Controller và kiểm thử tích hợp.

### Tiện ích và kiểm thử

#### `scripts/`

- **Chức năng** — Hỗ trợ thao tác lặp lại khi chuẩn bị trình diễn.
- **Nhiệm vụ** — Xác định bước kiểm tra tài nguyên có thể tự động hóa.
- **Nội dung lưu trữ** — Tiện ích kiểm tra đầu vào hoặc hỗ trợ diễn tập.
- **Ví dụ dự kiến** — `check-assets.py`.
- **Module liên quan** — Nhóm tích hợp và vận hành demo.

#### `tests/`

- **Chức năng** — Tổ chức các phép kiểm tra theo phạm vi.
- **Nhiệm vụ** — Đối chiếu ca kiểm thử với tiêu chí nghiệm thu.
- **Nội dung lưu trữ** — Danh mục ca kiểm thử và bốn nhóm bên dưới.
- **Ví dụ dự kiến** — `test-plan.md`.
- **Module liên quan** — Nhóm kiểm thử và các module tích hợp.

#### `tests/fixtures/`

- **Chức năng** — Tái hiện cùng một tình huống qua nhiều lần chạy.
- **Nhiệm vụ** — Cố định bình luận, bối cảnh và kỳ vọng kiểm thử.
- **Nội dung lưu trữ** — Dữ liệu giả lập, kể cả trường hợp thiếu giá hợp lệ.
- **Ví dụ dự kiến** — `price-question.json`, `missing-price.json`.
- **Module liên quan** — Kiểm thử P07 và Orchestrator.

#### `tests/integration/`

- **Chức năng** — Kiểm tra chuyển giao giữa nhận diện, điều phối và phát.
- **Nhiệm vụ** — Thử chọn clip, nhận xác nhận phát và tiếp tục kịch bản.
- **Nội dung lưu trữ** — Ca kiểm thử giữa các thành phần liên quan.
- **Ví dụ dự kiến** — `price-response-flow.md`.
- **Module liên quan** — P07, Orchestrator và Media Controller.

#### `tests/e2e/`

- **Chức năng** — Theo dõi trải nghiệm từ vào phòng đến kết thúc phiên.
- **Nhiệm vụ** — Diễn tập hỏi giá giữa lời giới thiệu và kiểm tra phần tiếp nối.
- **Nội dung lưu trữ** — Kịch bản đầu cuối cùng kết quả mong đợi.
- **Ví dụ dự kiến** — `ask-price-during-story.md`.
- **Module liên quan** — Phòng xem, điều khiển phiên và phát media.

#### `tests/smoke/`

- **Chức năng** — Phát hiện sớm lỗi khiến phiên không thể bắt đầu.
- **Nhiệm vụ** — Kiểm tra vào phòng, clip mở đầu và gửi bình luận.
- **Nội dung lưu trữ** — Danh sách kiểm tra tối thiểu trước diễn tập.
- **Ví dụ dự kiến** — `preflight.md`.
- **Module liên quan** — Vận hành, phòng xem và Media Controller.

### Kết quả thực thi

#### `artifacts/`

- **Chức năng** — Gom bằng chứng thực thi để phân tích sau phiên.
- **Nhiệm vụ** — Phân biệt các lần chạy và hạn chế dữ liệu nhạy cảm.
- **Nội dung lưu trữ** — Bốn nhóm kết quả bên dưới và thông tin lần chạy nếu cần.
- **Ví dụ dự kiến** — `run-summary.txt`.
- **Module liên quan** — Nhóm vận hành và kiểm thử.

#### `artifacts/logs/`

- **Chức năng** — Truy vết trình tự xử lý một bình luận.
- **Nhiệm vụ** — Đối chiếu thời điểm nhận câu hỏi, chọn clip và xác nhận phát.
- **Nội dung lưu trữ** — Nhật ký kỹ thuật đã lọc thông tin riêng tư.
- **Ví dụ dự kiến** — `runtime.log`, `playout.log`.
- **Module liên quan** — Xử lý bình luận, điều phối và phát media.

#### `artifacts/metrics/`

- **Chức năng** — Đánh giá thời gian phản hồi và độ liên tục của luồng phát.
- **Nhiệm vụ** — Đo từ lúc nhận câu hỏi đến lúc bắt đầu phát câu trả lời.
- **Nội dung lưu trữ** — Số đo độ trễ, gián đoạn và lượt dùng dự phòng.
- **Ví dụ dự kiến** — `response-latency.csv`.
- **Module liên quan** — Nhóm đo lường và kiểm thử tích hợp.

#### `artifacts/recordings/`

- **Chức năng** — Giúp xem lại điều người xem thực sự thấy và nghe.
- **Nhiệm vụ** — Kiểm tra quyền ghi và rà soát chỗ chuyển đoạn.
- **Nội dung lưu trữ** — Bản ghi hình và âm thanh được phép lưu cục bộ.
- **Ví dụ dự kiến** — `rehearsal.mp4`.
- **Module liên quan** — Vận hành và kiểm thử đầu cuối.

#### `artifacts/reports/`

- **Chức năng** — Tổng hợp kết quả kiểm thử hoặc đo lường của một lần chạy.
- **Nhiệm vụ** — Đối chiếu kết quả với tiêu chí và trích dẫn khi nghiệm thu.
- **Nội dung lưu trữ** — Báo cáo kiểm thử, thống kê hoặc benchmark tự sinh.
- **Ví dụ dự kiến** — `smoke-results.html`, `latency-summary.csv`.
- **Module liên quan** — Bộ kiểm thử và nhóm nghiệm thu.

## 3. Phân biệt các thư mục dễ nhầm

| Khi cần phân biệt | Chọn thư mục thứ nhất khi… | Chọn thư mục thứ hai khi… |
| --- | --- | --- |
| `configs/` và `data/` | Điều chỉnh cách điều phối phiên. | Thay đổi thông tin sản phẩm hoặc mẫu câu hỏi. |
| `data/` và `scenarios/` | Lưu giá và căn cứ về giá. | Soạn cách trả lời và điểm quay lại câu chuyện. |
| `scenarios/` và `assets/` | Xác định đoạn nào cần phát tiếp. | Chuẩn bị chính clip sẽ phát. |
| `assets/` và `artifacts/` | Dùng clip có sẵn làm đầu vào. | Xem lại bản ghi sinh ra trong buổi diễn tập. |
| `tests/fixtures/` và `data/` | Cố định câu hỏi để lặp lại một phép thử. | Chuẩn bị bộ bình luận dùng cho phiên demo. |
| `docs/specs/` và `docs/architecture/` | Nêu yêu cầu và cách nghiệm thu. | Tra cứu trách nhiệm, ràng buộc và thiết kế theo trạng thái phê duyệt. |
| `docs/decisions/` và `docs/changes/` | Tìm lý do nhóm chọn phương án. | Tìm việc đã làm, thời điểm và kết quả kiểm tra. |
| `docs/changes/` và `artifacts/reports/` | Viết kết luận nghiệm thu có người chịu trách nhiệm. | Lưu đầu ra tự động của một lần kiểm thử. |
| `assets/videos/fallback/` và `assets/videos/idle/` | Cần thay thế nội dung gặp sự cố. | Có khoảng chờ bình thường trong kịch bản. |
| `demos/v0.1/scripts/` và `scripts/` ở gốc repository | Tiện ích phụ thuộc riêng vào bản demo này. | Tiện ích dùng chung cho nhiều khu vực của monorepo. |

Theo [quy ước Git](coding-conventions.md) và [quy tắc ignore](../../.gitignore), giữ media và đầu ra thực thi ở máy cục bộ. Chỉ đưa manifest an toàn vào Git sau khi rà soát. Không lưu khóa, URL riêng tư hay thông tin cá nhân trong mẫu hoặc báo cáo.

## 4. Ví dụ hỏi giá giữa phần giới thiệu

> Người xem bình luận “Mật ong này giá bao nhiêu?” khi AI Presenter đang nói.

Đây là tình huống dự kiến để tra cứu thư mục. Mật ong vẫn là sản phẩm đề xuất, chưa có giá thương mại xác nhận. Việc gửi bình luận không bảo đảm có lượt trả lời.

1. **Nhận diện câu hỏi.** Khi diễn tập, có thể lấy câu mẫu từ `data/comments/` và đối chiếu mô tả `ASK_PRICE` trong `data/intents/`.
2. **Kiểm tra thông tin.** Tra đúng SKU và phiên bản giá ở `data/products/`, đối chiếu căn cứ tại `data/knowledge/`. Nếu thiếu bằng chứng, không đọc giá. Có thể cân nhắc lời dự phòng phù hợp trong `scenarios/` và clip ở `assets/videos/fallback/`.
3. **Chọn lượt trả lời.** Nếu đủ điều kiện, Orchestrator dự kiến tham chiếu cấu hình ở `configs/` và kịch bản trong `scenarios/` để chọn thời điểm trả lời và điểm tiếp tục.
4. **Phát và quay lại.** Cần kiểm tra quyền sử dụng và mức giá được đọc trong clip ở `assets/videos/responses/` trước khi chuyển tại điểm hợp lệ. Media Controller dự kiến thực hiện lượt phát theo một đầu mối điều phối. Chỉ sau xác nhận phát xong mới tính lời đáp đã hoàn tất và tiếp tục đoạn trong `assets/videos/storytelling/`.
5. **Đối chiếu kết quả.** Tìm trình tự trong `artifacts/logs/`, độ trễ trong `artifacts/metrics/`, bản ghi được phép lưu trong `artifacts/recordings/` và báo cáo tự sinh trong `artifacts/reports/`.
6. **Tái hiện khi kiểm thử.** Đặt câu hỏi cố định tại `tests/fixtures/`, thử phối hợp giữa các module ở `tests/integration/` và mô tả hành trình người xem trong `tests/e2e/ask-price-during-story.md` (tên dự kiến). Kiểm tra cả trường hợp giá chưa được xác minh.

## 5. Bảng tổng hợp nhiệm vụ phát triển

Cột Step gợi ý thời điểm làm việc theo [kế hoạch 00–08](../README.md). Step 00 chỉ khởi tạo workspace và tài liệu. Các Step sau vẫn ở trạng thái `PLANNED`. Bảng dưới mô tả **hiện trạng nội dung từng thư mục** và việc cần làm tiếp theo.

| Trạng thái | Cách hiểu trong bảng |
| --- | --- |
| EMPTY | Thư mục lá chỉ có `.gitkeep`. |
| INITIALIZED | Đã có tài liệu hoặc tệp hướng dẫn nền tảng. |
| PLANNED | Đã dành nhóm thư mục cho công việc tương lai, các thư mục lá còn trống. |
| IN PROGRESS | Đang thực hiện nhiệm vụ có ghi nhận tiến độ. |
| IMPLEMENTED | Có phần triển khai thực tế đối chiếu được với yêu cầu. |
| VERIFIED | Có kết quả kiểm tra chứng minh phần triển khai đạt tiêu chí. |

| Thư mục | Chức năng chính | Nhiệm vụ cần làm | Step dự kiến | Trạng thái |
| --- | --- | --- | --- | --- |
| `demos/v0.1/` | Không gian làm việc của bản demo | Kiểm tra nhánh và đọc phạm vi trước khi sửa. | 00–08 | INITIALIZED |
| `docs/` | Mục lục và hồ sơ dự án demo | Đồng bộ tiến độ với đặc tả và báo cáo. | 00–08 | INITIALIZED |
| `docs/architecture/` | Kiến trúc và ranh giới trao đổi | Làm rõ trách nhiệm ở Step 01 và contract ở Step 02. | 00–02 | INITIALIZED |
| `docs/decisions/` | Các quyết định và lý do | Lập ADR riêng, ghi trạng thái và giữ lịch sử thay thế. | 00–08 | INITIALIZED |
| `docs/changes/` | Nhật ký và báo cáo nghiệm thu | Tạo nhật ký mỗi phiên lớn, thêm liên kết vào Changelog. | 00–08 | INITIALIZED |
| `docs/guides/` | Hướng dẫn thực hành | Cập nhật hướng dẫn khi quy trình thay đổi. | 00–08 | INITIALIZED |
| `docs/specs/` | Yêu cầu và tiêu chí nghiệm thu | Viết yêu cầu, tiêu chí và trình duyệt đặc tả. | 00–08 | INITIALIZED |
| `configs/` | Cấu hình phiên demo | Chuẩn bị mẫu cấu hình điều phối sau phê duyệt. | 02–05 | EMPTY |
| `data/` | Dữ liệu nghiệp vụ | Soát nguồn dữ liệu và phiên bản dùng cùng nhau. | 02–03 | PLANNED |
| `data/products/` | Hồ sơ sản phẩm | Đối chiếu SKU, giá và xuất xứ với nguồn hợp lệ. | 03 | EMPTY |
| `data/knowledge/` | Căn cứ cho câu trả lời | Gắn từng thông tin với nguồn và kiểm tra hiệu lực. | 03–04 | EMPTY |
| `data/intents/` | Nhóm ý định của người xem | Chọn cách diễn đạt điển hình và trường hợp dễ nhầm. | 03, 06 | EMPTY |
| `data/comments/` | Bình luận mẫu | Soạn câu hỏi đa dạng và loại thông tin cá nhân. | 03, 06 | EMPTY |
| `scenarios/` | Kịch bản và trình tự nội dung | Chia đoạn, soạn lời đáp, dự phòng và điểm tiếp tục. | 03–05 | EMPTY |
| `assets/` | Tài nguyên đa phương tiện đầu vào | Đối chiếu phiên bản, quyền sử dụng và sự đồng ý còn hiệu lực. | 03, 07 | PLANNED |
| `assets/videos/` | Thư viện clip người dẫn | Kiểm tra tính tương thích giữa các nhóm clip. | 03, 07 | PLANNED |
| `assets/videos/storytelling/` | Clip giới thiệu sản phẩm | Ghép đúng clip với đoạn kể và kiểm tra điểm chuyển. | 03, 07 | EMPTY |
| `assets/videos/responses/` | Clip trả lời bình luận | Soát lời đáp theo SKU, bằng chứng và giá còn hiệu lực. | 03, 07 | EMPTY |
| `assets/videos/fallback/` | Clip dự phòng khi gặp sự cố | Kiểm tra lời thay thế tránh khẳng định chưa xác minh. | 03, 07–08 | EMPTY |
| `assets/videos/idle/` | Clip chờ trong phiên | Rà soát chuyển động và điểm nối khi chờ. | 03, 07 | EMPTY |
| `assets/audios/` | Âm thanh chuẩn bị trước | Đối chiếu quyền dùng giọng, phát âm và đồng bộ khẩu hình. | 03, 07 | EMPTY |
| `assets/images/` | Hình ảnh sản phẩm và người dẫn | Kiểm tra nguồn ảnh, quyền và phạm vi đồng ý. | 03, 06–07 | EMPTY |
| `assets/samples/` | Mẫu media để thử | Chọn mẫu ngắn, có quyền dùng và dễ phân biệt. | 03–05 | EMPTY |
| `scripts/` | Tiện ích riêng của demo | Xác định bước kiểm tra tài nguyên có thể tự động hóa. | 04–08 | EMPTY |
| `tests/` | Kiểm thử demo | Đối chiếu ca kiểm thử với tiêu chí nghiệm thu. | 03–08 | PLANNED |
| `tests/fixtures/` | Đầu vào kiểm thử cố định | Cố định bình luận, bối cảnh và kỳ vọng kiểm thử. | 03–06 | EMPTY |
| `tests/integration/` | Kiểm tra phối hợp module | Thử chọn clip, nhận xác nhận phát và tiếp tục kịch bản. | 05–07 | EMPTY |
| `tests/e2e/` | Kiểm tra toàn bộ hành trình | Diễn tập hỏi giá giữa lời giới thiệu và kiểm tra phần tiếp nối. | 06–08 | EMPTY |
| `tests/smoke/` | Kiểm tra nhanh trước buổi diễn | Kiểm tra vào phòng, clip mở đầu và gửi bình luận. | 05–08 | EMPTY |
| `artifacts/` | Đầu ra cục bộ của từng lần chạy | Phân biệt các lần chạy và hạn chế dữ liệu nhạy cảm. | 04–08 | PLANNED |
| `artifacts/logs/` | Nhật ký thực thi | Đối chiếu thời điểm nhận câu hỏi, chọn clip và xác nhận phát. | 04–08 | EMPTY |
| `artifacts/metrics/` | Số đo trong phiên | Đo từ lúc nhận câu hỏi đến lúc bắt đầu phát câu trả lời. | 05–08 | EMPTY |
| `artifacts/recordings/` | Bản ghi phiên diễn tập | Kiểm tra quyền ghi và rà soát chỗ chuyển đoạn. | 07–08 | EMPTY |
| `artifacts/reports/` | Báo cáo sinh tự động | Đối chiếu kết quả với tiêu chí và trích dẫn khi nghiệm thu. | 05–08 | EMPTY |
