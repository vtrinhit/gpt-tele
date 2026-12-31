# GPTTele

Tạo ảnh ChatGPT hàng loạt qua bot Telegram **@GPTKian_bot**, chạy nền 24/7 trên Windows. Anh em với GrokTele (video):
cùng cách dùng, khác bot và khác cổng (**8889**, GrokTele là 8888) nên chạy song song được.

- Chỉ prompt → ảnh, hoặc prompt + 1–5 ảnh tham chiếu → ảnh.
- Mỗi tài khoản Telegram là 1 luồng: bot chỉ vẽ 1 ảnh một lúc cho mỗi tài khoản, thường 20–45 giây/ảnh.
- ReelFB Studio dùng ngay provider **GPT2Store** có sẵn, chỉ đổi URL.

## Script nhanh (nháy đúp)

| File | Việc |
|---|---|
| `01.setup.bat` | Cài lần đầu: tạo `.venv`, cài thư viện, tạo `.env` và mở để điền |
| `02.login.bat` | Thêm 1 tài khoản Telegram (hỏi tên, proxy, rồi số điện thoại + mã OTP) |
| `03.start.bat` | Chạy server có cửa sổ, tự khởi động lại nếu bị tắt |
| `04.start-hidden.vbs` | Chạy server ẩn, không có cửa sổ |
| `05.status.bat` | Xem tài khoản, hạn dùng, thống kê job |
| `06.stop.bat` | Dừng server (cả bản chạy ẩn) |
| `07.install-autostart.bat` | Tự chạy ẩn mỗi khi đăng nhập Windows (`07.install-autostart.bat remove` để gỡ) |
| `08.cancel-all.bat` | Huỷ mọi job đang chờ / đang chạy |

Bắt đầu nhanh: `01.setup.bat` → điền `.env` → `02.login.bat` → `03.start.bat`.

Đặt source ở thư mục nào cũng được. Mọi dữ liệu (`.env`, `accounts.yaml`, `data\`) nằm ngay trong đó. Cần Python 3.11+.

## Tài khoản Telegram

- `TG_API_ID` / `TG_API_HASH` lấy tại https://my.telegram.org → API development tools (dùng chung với GrokTele được).
- **Phải login riêng cho GPTTele, đừng copy `accounts.yaml` của GrokTele sang.** Cùng một session chạy ở 2 nơi thì
  Telegram huỷ session đó, cả hai tool cùng chết. Cùng một số điện thoại thì được: mỗi lần login là một session riêng.
- Sau khi login, Telegram hỏi "Someone just got access to your messages… Is it you?" với tên **GPTTele**: bấm
  **Yes, it's me**. Bấm *No* hoặc xoá "GPTTele" trong Settings → Devices là tài khoản thành `dead`, phải login lại.
- `accounts.yaml` = toàn quyền tài khoản, không chia sẻ.
- Tài khoản phải còn hạn gói của bot (`/status` trong bot báo "Còn hạn sử dụng").
- Có session string Telethon sẵn: `.venv\Scripts\python -m gpttele import-session acc2 <chuỗi>`.

## Nối ReelFB Studio

ReelFB → Settings → **Tạo ảnh** → tab **GPT2Store**:

- Base URL: `http://127.0.0.1:8889/v1`
- API key: gõ bất kỳ (chỉ kiểm tra khi đặt `GPTTELE_API_KEY` trong `.env`), không để trống.
- Tỷ lệ: chọn như bình thường. ReelFB gửi kích thước (vd `1440x2560`), GPTTele đổi thành tỷ lệ (9:16).
  Chất lượng và 1K/2K/4K không có tác dụng: bot luôn trả ảnh khoảng 941×1672 với 9:16.
- Settings → **Luồng** → "Step 2 · Ảnh": khoảng **5 × số tài khoản Telegram**. ReelFB chờ mỗi ảnh tối đa 7 phút tính cả xếp
  hàng; đặt cao quá thì các ảnh cuối hàng bị huỷ và phải làm lại.

Muốn quay lại GPT2Store thì đổi URL về `https://gpti2.store/v1`.

## Tỷ lệ ảnh

Nút tỷ lệ của bot gần như không có tác dụng: chọn Dọc 9:16 mà prompt không ghi gì thì 0/11 ảnh ra 9:16. Vì vậy GPTTele:

1. bấm nút gần nhất (dọc / ngang / vuông),
2. tự thêm một câu tỷ lệ vào cuối prompt (nên các tỷ lệ khác như `4:5`, `3:4` cũng dùng được),
3. đo ảnh nhận về, lệch quá 5% thì vẽ lại; đủ 3 lượt vẫn sai thì job `failed` với `wrong_aspect`.

## API kiểu OpenAI

| Method | Path | Việc |
|---|---|---|
| POST | `/v1/images/generations` | JSON: `prompt`, `size` (`1080x1920` hoặc `9:16`), `output_format` |
| POST | `/v1/images/edits` | multipart: thêm 1–5 file `image` hoặc `image[]` |
| GET | `/v1/balance`, `/v1/models` | Để ReelFB kiểm tra kết nối |

Giữ kết nối tới khi có ảnh, trả `data[0].b64_json`. Chỉ `n=1`. Client ngắt kết nối, hoặc quá `GPTTELE_SYNC_TIMEOUT`
(390 giây, trả 504) thì job bị huỷ. Ảnh loại này không lưu lại trên đĩa.

## API hàng đợi

Cùng hình dạng với `/grok/jobs` của GrokTele, đổi tiền tố thành `/image`.

```json
POST /image/jobs
{ "prompt": "...", "aspectRatio": "9:16", "imagePaths": ["D:\\a\\1.png"], "outputPath": "D:\\out\\1.png", "clientRef": "bai-1" }
```

| Method | Path | Việc |
|---|---|---|
| GET | `/health` | App đang chạy |
| POST | `/image/jobs` | Tạo job. Ảnh ref (không bắt buộc) dùng một trong `imagePath`, `imagePaths`, `imageBase64`, `imagesBase64`: tối đa 5 ảnh, 10 MB/ảnh. Còn có `outputDir`, `priority`, `accountId` |
| POST | `/image/jobs/batch` | `{ defaults, jobs: [...] }`, lỗi 1 phần tử thì không tạo gì |
| GET | `/image/jobs/{id}` | `status` queued/running/succeeded/failed/cancelled, `stage`, `progress`, `result.filePath` |
| GET | `/image/jobs?status=&batchId=&clientRef=&limit=&cursor=` | Danh sách |
| DELETE | `/image/jobs/{id}` | Huỷ |
| POST | `/image/jobs/{id}/retry` | Chạy lại job failed/cancelled |
| POST | `/image/jobs/cancel-all` | Huỷ mọi job |
| GET | `/image/accounts` · `/image/stats` | Tài khoản, thống kê |
| POST | `/image/accounts/{name}/pause` · `/resume` | Tạm dừng / chạy lại |

- Gửi lại cùng `clientRef` khi job cũ còn đang chạy hoặc đã xong thì nhận lại job cũ, không vẽ thêm.
- Đuôi `outputPath` quyết định định dạng: `.png`, `.jpg`, `.webp`. Không ghi thì lưu vào `data\outputs`.
- `result.original = false` nghĩa là bot không đưa được file gốc nên dùng bản Telegram đã nén.
- `progress` lúc vẽ chỉ là ước lượng theo thời gian, vì bot không báo %.
- Prompt dài hơn 4.000 ký tự bị cắt bớt phần cuối (Telegram sẽ tách thành 2 tin → bot vẽ 2 ảnh khác nhau).

## Lệnh

```bat
.venv\Scripts\python -m gpttele status
.venv\Scripts\python -m gpttele try acc1 "bó hoa hồng trên bàn gỗ" --aspect 9:16 --image D:\a\1.png --out D:\out.png
.venv\Scripts\python -m gpttele resume acc1
.venv\Scripts\python -m gpttele pause acc1
```

`try` vẽ thử 1 ảnh không qua server; tắt server trước. Sau khi gia hạn gói thì `resume`. Log: `data\gpttele.log`.

## Tự xử lý lỗi

| Tình huống | GPTTele làm gì |
|---|---|
| Bot báo "Không thể xử lý yêu cầu lúc này" | Bot dùng chung câu này cho cả lỗi máy chủ lẫn prompt bị từ chối. Thử tối đa 3 lượt rồi `failed`. 3 lỗi liên tiếp thì tài khoản nghỉ 30 giây, 1 phút, 2 phút... (tối đa 5 phút) để hàng đợi không bị đốt hết |
| Bot báo "Hệ thống phản hồi chậm" (sau đúng 120 giây) | Hay gặp với prompt tả nhiều người rất kỹ, gửi lại y nguyên thường kẹt tiếp. Lượt 1 gửi nguyên văn, từ lượt 2 tự rút gọn còn khoảng 650 ký tự: giữ bối cảnh và nhân vật chính, bớt chi tiết ngoại hình, trang phục |
| Ảnh sai tỷ lệ hoặc hỏng | Vẽ lại, tối đa 3 lượt |
| Quá 4 phút chưa có ảnh (`GPTTELE_IMAGE_TIMEOUT`) | Gửi `/huy` rồi thử lại. Nếu ảnh vẫn về muộn thì dùng luôn |
| Job bị huỷ khi bot đang vẽ | Gửi `/huy`, chờ bot dừng hẳn mới nhận job mới, để ảnh không bị gán nhầm job |
| Job trước lỗi giữa chừng, app vừa bật | Gửi `/huy` trước job kế tiếp, để ảnh ref cũ không dính sang |
| Bạn tự nhắn bot bằng cùng tài khoản | Chờ bot vẽ xong ảnh của bạn rồi mới gửi job, để không nhận nhầm. Ảnh ref bạn gửi mà chưa dùng sẽ bị `/huy`. Đừng nhắn `/huy` khi tool đang chạy: job đang vẽ sẽ mất và phải vẽ lại |
| Bot bảo trì | Trả job về hàng đợi (không mất lượt), nghỉ 5 phút rồi hỏi `/status` |
| FloodWait của Telegram | Nghỉ đúng số giây Telegram yêu cầu |
| Mất mạng | Tự kết nối lại, tải tiếp ảnh đã vẽ |
| Hết hạn gói | Tài khoản `expired`, job chuyển sang tài khoản khác. Gia hạn xong chạy `resume` |
| Session bị đăng xuất | Tài khoản `dead`. Chạy lại `02.login.bat` rồi khởi động lại server |
| Tắt app giữa chừng | Mở lại, job dở chạy tiếp (job `/v1` thì huỷ vì client đã mất kết nối) |
| Client bỏ job | 5 phút không ai hỏi trạng thái (`GPTTELE_ABANDON_AFTER`) thì tự huỷ |
| Ổ đĩa sắp đầy (dưới 1 GB) | Job fail ngay với `disk_full`, job mới bị từ chối với mã 507 |
| Gói của bot còn dưới 24 giờ | Cảnh báo trong log và `05.status.bat` |
| Không còn tài khoản dùng được | `/image/jobs` trả 409, `/v1` trả 503, job đang chờ fail ngay với `no_account_available` |

## Khi bot đổi giao diện

Mọi hiểu biết về bot nằm trong `gpttele/bot_driver.py` (từ khoá tin nhắn, tên nút). Bot giả lập để test ở
`tests/fake_bot.py`. Chạy test: `.venv\Scripts\python -m pytest`.
