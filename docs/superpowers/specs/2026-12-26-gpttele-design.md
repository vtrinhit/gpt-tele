# GPTTele — tạo ảnh hàng loạt qua @GPTKian_bot

Người dùng duyệt ngày 2026-12-26: project riêng, cổng khác GrokTele, giữ mọi cơ chế của GrokTele.

## Mục tiêu
Biến bot Telegram @GPTKian_bot ("Trợ Lý GPT") thành API tạo ảnh chạy nền trên Windows, từ prompt hoặc prompt + 1–5 ảnh ref.
ReelFB Studio dùng được ngay bằng provider GPT2Store, chỉ đổi URL.

Ngoài phạm vi: sửa GrokTele hoặc ReelFB; ảnh 2K/4K (bot không có); chế độ Chat của bot; nút "Chỉnh sửa ảnh này".

## Các cách đã cân nhắc
1. **Project riêng, chép khung GrokTele (chọn).** GrokTele đang chạy video không bị ảnh hưởng. Đổi lại: sửa lỗi chung phải sửa 2 nơi.
2. Một project phục vụ 2 bot: ít code hơn, nhưng lỗi bên ảnh kéo sập video.
3. Tách thư viện chung: sạch, nhưng phải sửa cả GrokTele.

## Bot hoạt động thế nào (đo thật 26/12, ~40 ảnh, qua Telegram Web)
- Bàn phím: `💬 Chat & Giải Đáp | 🖼️ Tạo Ảnh / 👤 Xem tài khoản`. Lệnh: `/start /status /clear /huy /id`.
- Bấm Tạo Ảnh → tin "Tỷ lệ khung hình đang chọn: ..." + nút `✓ Dọc 9:16 | Ngang 16:9 | Vuông 1:1`. Bot nhớ chế độ.
- Gửi prompt → "Đang tạo ảnh theo yêu cầu của bạn…" (không có %) → ảnh "✨ Ảnh đã hoàn tất." + nút `📥 Tải file gốc không nén`;
  tin "Đang tạo" bị xoá. 9–57 giây/ảnh.
- Lỗi: "Không thể xử lý yêu cầu lúc này. Vui lòng thử lại sau hoặc báo quản trị viên.", tin "Đang tạo" bị xoá cùng lúc.
  Câu này chung chung: không phân biệt được bot từ chối nội dung hay lỗi máy chủ.
- **Nút tỷ lệ gần như vô tác dụng**: nút 9:16, prompt không nhắc tỷ lệ, 0/11 ảnh ra 9:16. Ghi tỷ lệ vào prompt: đúng 8/8.
- Tối đa 5 ảnh ref. Album không chú thích → "📎 Đã nhận 3 ảnh tham chiếu...".
- Mỗi tài khoản 1 ảnh một lúc; prompt gửi thêm được xếp hàng im lặng, chạy đúng thứ tự.
- Telegram tách tin quá 4096 ký tự thành 2 tin → 2 ảnh.
- File gốc là PNG 941×1672 cho ảnh 9:16. `/huy` dừng render, xoá ref đang chờ VÀ xoá file gốc của ảnh trước đó.

## Luồng 1 job
1. Nhắn "🖼️ Tạo Ảnh" (nhãn đọc từ bàn phím bot), chờ bảng tỷ lệ, bấm tỷ lệ gần nhất (không bấm được vẫn đi tiếp).
2. Có ref: gửi ảnh không chú thích, chờ bot báo đủ N ảnh.
3. Ghi dấu render dở vào DB, nhắn prompt + câu tỷ lệ (tổng ≤ 4000).
4. Chờ ảnh kết quả. Tin "Đang tạo" biến mất mà không có ảnh → lỗi thử lại được.
5. Bấm "Tải file gốc", tải PNG; không lấy được thì dùng bản nén (`result.original = false`).
6. Kiểm tra ảnh mở được và đúng tỷ lệ (lệch ≤ 5%), chuyển đúng định dạng của `outputPath`. Sai tỷ lệ → tạo lại, hết lượt → `wrong_aspect`.

## Giữ từ GrokTele
Hàng đợi SQLite (claim nguyên tử, ưu tiên, batch, clientRef, ghim tài khoản), 3 lượt, bảo trì, FloodWait, mất mạng, hết hạn / dead /
paused, nghỉ tăng dần khi lỗi liên tiếp, render dở + kết quả về muộn, huỷ, job bị bỏ, không còn tài khoản, ổ đầy, `/status` định kỳ,
hạn chót tổng, proxy, API key, log xoay vòng, script `.bat`/`.vbs`.

Bỏ: thời lượng, 720p/1080p, kiểu ghép 2 ảnh, % tiến độ. `/cancel` → `/huy`.

## API
- `/image/jobs...`: cùng hình dạng với `/grok/jobs` của GrokTele.
- `/v1/images/generations`, `/v1/images/edits`: kiểu OpenAI, chờ tới khi có ảnh (tối đa 390 giây vì ReelFB chờ 420 giây), client ngắt
  kết nối thì huỷ job. `/v1/balance`, `/v1/models`.

## Đo thật qua Telethon (27/12, tài khoản acc1)
- Ảnh, file gốc, bàn phím, callback đều đọc được như dự tính. 1 ảnh ref không chú thích → "📎 Đã nhận 1 ảnh tham chiếu...".
- 8 tỷ lệ (9:16, 3:4, 4:5, 2:3, 1:1, 3:2, 16:9, 21:9), 0–5 ref, prompt 10.000 ký tự: 16/16 ảnh đúng tỷ lệ ngay lượt đầu, 20–45 giây/ảnh.
- **Bot xếp hàng im lặng và tin ảnh không ghi thuộc prompt nào** (bot Grok thì từ chối khi bận). Người dùng nhắn tay trước job
  → ảnh của họ về trước. Vì vậy driver (`wait_idle`) chờ hết tin "Đang tạo ảnh" và mọi prompt chưa được trả lời, /huy ảnh ref bị bỏ lại,
  rồi mới gửi.
- **File gốc có khi chưa sẵn ngay khi ảnh về** (gặp 1 lần trong ~20 ảnh, 30 giây sau bấm lại thì có): bot báo "không còn / đã bị hủy" y như mất thật → bấm lại tối đa 4 lần.
- Tắt ngang lúc đang vẽ: lần chạy sau nhận luôn ảnh đó, không vẽ lại.

## Bot tự đoán "sửa ảnh" (đo thật 28/12)
- Prompt không có ảnh ref mà chứa từ khoá sửa → bot không vẽ, trả lời "Hãy gửi ảnh cần chỉnh sửa. Bot đã giữ yêu cầu của bạn.".
- Bot bỏ dấu rồi dò nguyên từ, nên "them" (tiếng Anh) bị hiểu là "thêm". Đã gặp: them, add, edit, change, replace, remove, sua, doi, xoa,
  thay, chinh. Danh sách có thể chưa đủ.
- Có "Generate an image" hoặc "Tạo ảnh" ở đầu thì bot luôn tạo mới, kể cả khi đủ mọi từ khoá trên ("Create a new image" thì không).
  Vì vậy driver mở đầu prompt không ref bằng `CREATE_PREFIX`. Có ref thì giữ nguyên prompt.
- "❌ Hệ thống phản hồi chậm. Vui lòng thử lại sau." = máy chủ bot hết 120 giây mà chưa xong → lỗi thử lại được.
