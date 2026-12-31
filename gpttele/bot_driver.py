"""Toàn bộ hiểu biết về bot @GPTKian_bot nằm ở file này. Bot đổi giao diện → chỉ sửa ở đây.

Luồng (quan sát thật 2026-12-26):
  1. nhắn "🖼️ Tạo Ảnh" (nút bàn phím) → tin "Tỷ lệ khung hình đang chọn: Dọc 9:16" + nút 9:16 | 16:9 | 1:1.
     Nút đang chọn có "✓"; bấm → bot sửa tin đó. Bot nhớ chế độ; ở mục Chat thì prompt chỉ nhận lời nhắc.
  2. (nếu có) gửi 1–5 ảnh không chú thích → "📎 Đã nhận N ảnh tham chiếu..."
  3. nhắn prompt (không có ảnh ref thì mở đầu bằng CREATE_PREFIX, kẻo bot tưởng là yêu cầu sửa ảnh)
     → "🖼️ Đang tạo ảnh theo yêu cầu của bạn…" (không có %)
  4. bot gửi ảnh "✨ Ảnh đã hoàn tất." + nút "📥 Tải file gốc không nén", rồi xoá tin "Đang tạo ảnh".
     Lỗi: gửi "Không thể xử lý yêu cầu lúc này..." và xoá tin "Đang tạo ảnh".
     Sau đúng 120 giây chưa xong: "Hệ thống phản hồi chậm", thường do nội dung prompt (xem shorten_prompt).
  5. bấm nút file gốc → bot gửi file PNG "📥 File gốc không nén."

Nút tỷ lệ gần như vô tác dụng (0/11 ảnh đúng 9:16), nên tỷ lệ được ghi vào cuối prompt (đúng 8/8).
/huy dừng render, xoá ảnh ref đang chờ và xoá cả file gốc của ảnh trước → chỉ gửi khi đã tải xong file gốc.
"""
from __future__ import annotations

import asyncio
import logging
import random
import re
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import AsyncIterator, Awaitable, Callable, Optional

from gpttele.chat import BotChat, BotMessage
from gpttele.images import BrokenImage, aspect_ok, finalize, parse_aspect

log = logging.getLogger("gpttele.driver")

TEXT_LIMIT = 4000  # Telegram tách tin quá 4096 ký tự thành 2 tin → bot vẽ 2 ảnh
# Không có ảnh ref mà prompt chứa từ "sửa ảnh" thì bot đòi gửi ảnh thay vì vẽ. Bot bỏ dấu rồi dò từ, nên dính cả từ
# tiếng Anh thường gặp: "them" (= thêm), add, change, replace, remove. Mở đầu bằng câu này thì bot luôn tạo ảnh mới.
CREATE_PREFIX = "Generate an image: "
MENU_IMAGE = "🖼️ Tạo Ảnh"  # dùng khi không đọc được bàn phím của bot


# ------------------------------------------------------------------ errors
class DriverError(Exception):
    kind = "unknown"

    def __init__(self, message: str, kind: Optional[str] = None):
        super().__init__(message)
        if kind:
            self.kind = kind


class RetryableError(DriverError):
    """Lỗi của lần chạy này (timeout, bot báo lỗi, sai tỷ lệ). Tính 1 lượt, retry tới max_attempts."""


class PolicyViolation(DriverError):
    """Bot nói rõ là từ chối nội dung. Render đã dừng hẳn → không cần /huy, tạo lại ngay."""

    kind = "content_policy"


class BotMaintenance(DriverError):
    """Bot bảo trì / khởi động lại. Job quay lại hàng đợi, không tính lượt; tài khoản nghỉ một lúc."""

    kind = "maintenance"


class BotRestarting(BotMaintenance):
    """Bot báo rõ số giây cần chờ rồi gửi lại."""

    def __init__(self, message: str, retry_after: float, kind: Optional[str] = None):
        super().__init__(message, kind)
        self.retry_after = retry_after


class AccountExpired(DriverError):
    """Tài khoản chưa đăng ký hoặc hết hạn gói."""

    kind = "quota_exceeded"


# --------------------------------------------------------------- text utils
def norm(text: str) -> str:
    """Chữ thường, NFC, bỏ emoji/ký hiệu, gộp khoảng trắng. Giữ chữ Việt, số, ':', '%', '(', ')', '|'."""
    text = unicodedata.normalize("NFC", text or "").lower()
    kept = []
    for ch in text:
        if ch.isalnum() or ch in ":%()|+/.,-" or ch.isspace() or unicodedata.category(ch).startswith("M"):
            kept.append(ch)
        else:
            kept.append(" ")
    # U+FE0F (biến thể emoji) thuộc nhóm M nhưng không phải dấu tiếng Việt.
    return re.sub(r"\s+", " ", "".join(kept).replace("\ufe0f", " ")).strip()


def is_selected(button_text: str) -> bool:
    return any(mark in button_text for mark in "✓✔☑✅")


_RECEIVED_RE = re.compile(r"đã nhận (\d+) ảnh")
_EXPIRES_RE = re.compile(r"hết hạn lúc:\s*([0-9:]+\s+[0-9/]+)")
_RESTART_RE = re.compile(r"khởi động lại.*sau(?: khoảng)? (\d+)\s*giây")

# Thứ tự kiểm tra quan trọng: "hoạt động trở lại" có thể đi cùng chữ "bảo trì" nên phải xét trước.
_BACK_ONLINE = ("hoạt động trở lại", "đã quay trở lại", "hết bảo trì", "bảo trì xong", "được cộng thêm", "đã cộng")
_MAINTENANCE = ("bảo trì", "đóng bot", "tạm đóng", "tạm dừng hoạt động", "nâng cấp hệ thống")
_RESET = ("reset mạng", "gửi lại giúp", "tác vụ chưa hoàn thành")
_EXPIRED = ("chưa đăng ký gia hạn", "chưa gia hạn", "đã hết hạn", "hết hạn sử dụng", "vui lòng gia hạn")
_POLICY = ("vi phạm", "kiểm duyệt", "chính sách nội dung", "nội dung không phù hợp", "nội dung bị từ chối")
_ERROR = ("không thể xử lý", "lỗi", "thất bại", "không thể tạo", "không tạo được", "không hoàn tất", "báo quản trị viên",
          "hệ thống phản hồi chậm", "failed", "error", "timeout")


def received_count(text: str) -> Optional[int]:
    """Số ảnh bot báo đã nhận ("📎 Đã nhận 3 ảnh tham chiếu..."), None nếu không phải tin đó."""
    m = _RECEIVED_RE.search(norm(text))
    return int(m.group(1)) if m else None


def classify(text: str) -> Optional[str]:
    """Phân loại 1 tin chữ của bot.

    Trả về: menu | refs | working | done | original | original_gone | wrong_mode | needs_image | cancelled | status
            | back_online | expired | restarting | reset | maintenance | policy | error | None
    """
    t = norm(text)
    if not t:
        return None
    if "đang tạo ảnh theo yêu cầu" in t:
        return "working"
    if "ảnh đã hoàn tất" in t:
        return "done"
    if "tỷ lệ khung hình đang chọn" in t:
        return "menu"
    if _RECEIVED_RE.search(t):
        return "refs"
    # Trước "expired": "File gốc đã hết hạn lưu (24 giờ)", "Các file ảnh gốc không còn trong bộ nhớ tạm".
    if "file gốc" in t or "file ảnh gốc" in t:
        return "original_gone" if "hết hạn" in t or "không còn" in t or "bị hủy" in t else "original"
    if "bạn đang ở" in t and "tạo ảnh" in t:
        return "wrong_mode"
    if "gửi ảnh cần chỉnh sửa" in t:
        return "needs_image"
    if "đã bỏ ảnh và yêu cầu" in t or "đã hủy yêu cầu" in t or "đã huỷ yêu cầu" in t:
        return "cancelled"
    if "thông tin tài khoản" in t or "trạng thái:" in t:
        return "status"
    if any(k in t for k in _BACK_ONLINE):
        return "back_online"
    if any(k in t for k in _EXPIRED):
        return "expired"
    if _RESTART_RE.search(t):
        return "restarting"
    if any(k in t for k in _RESET):
        return "reset"
    if any(k in t for k in _MAINTENANCE):
        return "maintenance"
    if any(k in t for k in _POLICY):
        return "policy"
    if any(k in t for k in _ERROR):
        return "error"
    return None


def find_button(msg: Optional[BotMessage], text: str) -> Optional[tuple[int, int, str]]:
    for r, row in enumerate(msg.buttons if msg else []):
        for c, label in enumerate(row):
            if text in norm(label):
                return r, c, label
    return None


def is_result(msg: BotMessage) -> bool:
    """Ảnh kết quả của một yêu cầu (không nhầm với ảnh quảng cáo / thông báo hay file gốc)."""
    if not msg.has_image or classify(msg.text) in ("original", "original_gone"):
        return False
    return classify(msg.text) == "done" or find_button(msg, "file gốc") is not None


# ------------------------------------------------------------------ prompt
def _tg_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2  # Telegram đếm theo UTF-16: emoji = 2


def clip_prompt(prompt: str, limit: int = TEXT_LIMIT) -> str:
    """Cắt prompt dài về `limit` ký tự (đếm như Telegram), ưu tiên cắt ở khoảng trắng."""
    if _tg_len(prompt) <= limit:
        return prompt
    cut = prompt.encode("utf-16-le")[: limit * 2].decode("utf-16-le", errors="ignore")
    space = max(cut.rfind(" "), cut.rfind("\n"))
    if space >= len(cut) - 200:
        cut = cut[:space]
    return cut.rstrip()


# Bot tự bỏ cuộc sau đúng 120 giây ("Hệ thống phản hồi chậm") với một số prompt tả nhiều người rất kỹ; bot không nói lý do.
# Đo thật 31/12/2026 trên các prompt hay kẹt nhất: nguyên văn thường kẹt lại, rút còn ~1.000 ký tự vẫn có thể kẹt, còn
# 350–700 ký tự thì ra ảnh 15/15 lần. Không chỉ do dài: prompt phong cảnh 3.351 ký tự vẫn ra ảnh. Bỏ các câu "no children",
# "over 18" không giúp gì.
SHORT_LIMIT = 650
_TEXT_RULE = re.compile(r"\b(?:text|captions?|subtitles?|logos?|watermarks?)\b", re.I)
_NO_TEXT = " No text, captions, logos or watermarks."


def _cut_clause(sentence: str, limit: int) -> str:
    """Phần đầu của câu, cắt ở dấu phẩy / chấm phẩy (không có thì ở khoảng trắng)."""
    if len(sentence) <= limit:
        return sentence
    head = sentence[:limit]
    end = max(head.rfind(", "), head.rfind("; "))
    if end < limit // 3:
        end = head.rfind(" ")
    return head[: end if end > 0 else limit].rstrip(" ,;:") + "."


def shorten_prompt(prompt: str) -> str:
    """Bản ngắn để gửi lại sau khi bot "phản hồi chậm": giữ phần đầu của từng câu, nên còn bối cảnh và các nhân vật
    chính, chỉ bớt phần tả chi tiết. Câu quá SHORT_LIMIT thì bỏ."""
    if len(prompt) <= SHORT_LIMIT:
        return prompt
    out = ""
    for sentence in re.split(r"(?<=[.!?])\s+", prompt.strip()):
        part = _cut_clause(sentence, 110)
        if out and len(out) + 1 + len(part) > SHORT_LIMIT:
            break
        out = f"{out} {part}".strip()
    if _TEXT_RULE.search(prompt) and not _TEXT_RULE.search(out):
        out += _NO_TEXT
    return out


def aspect_sentence(aspect: str, has_refs: bool) -> str:
    """Câu ép tỷ lệ. Đã thử thật: "Output image must be exactly 9:16 vertical portrait aspect ratio (1080x1920)."."""
    ratio = parse_aspect(aspect) or 1.0
    if ratio < 1:
        shape, w, h = "vertical portrait", 1080, round(1080 / ratio)
    elif ratio > 1:
        shape, w, h = "horizontal landscape", round(1080 * ratio), 1080
    else:
        shape, w, h = "square", 1080, 1080
    tail = ", regardless of the reference image size" if has_refs else ""
    return f"Output image must be exactly {aspect} {shape} aspect ratio ({w}x{h}){tail}."


def compose_prompt(prompt: str, aspect: str, has_refs: bool) -> str:
    """Prompt gửi cho bot: chừa chỗ cho câu tỷ lệ trước khi cắt, để câu đó không bao giờ bị mất."""
    sentence = aspect_sentence(aspect, has_refs)
    body = prompt.strip().lstrip("/").strip()  # "/..." sẽ bị bot hiểu là lệnh
    prefix = "" if has_refs else CREATE_PREFIX  # có ảnh ref thì "sửa ảnh" là đúng ý
    return f"{prefix}{clip_prompt(body, TEXT_LIMIT - len(prefix) - len(sentence) - 2)}\n\n{sentence}"


def nearest_button(aspect: str) -> str:
    ratio = parse_aspect(aspect) or 1.0
    return "9:16" if ratio < 0.9 else "16:9" if ratio > 1.1 else "1:1"


# ------------------------------------------------------------------ driver
@dataclass
class JobParams:
    prompt: str
    aspect: str = "9:16"
    output_path: str = ""
    images: list[str] = field(default_factory=list)


@dataclass
class JobResult:
    path: Path
    bytes: int
    width: int
    height: int
    original: bool  # False = không lấy được file gốc, đây là bản Telegram nén


@dataclass
class Timing:
    ui: float = 60.0
    image: float = 240.0
    original: float = 60.0
    vanish: float = 15.0
    poll: float = 4.0


@dataclass
class JobState:
    """Driver ghi lại để worker biết job có để lại một render dở trên bot hay không.

    render_baseline: id tin cuối trước khi nhắn prompt, có giá trị khi bot có thể đang render.
    render_ended: bot đã trả ảnh hoặc bỏ render đó → không còn gì về muộn.
    """

    render_baseline: Optional[int] = None
    render_ended: bool = False
    # Gọi ngay trước khi nhắn prompt để worker ghi dấu render dở vào DB (sống sót cả khi app bị kill).
    on_render_start: Optional[Callable[[int], None]] = None

    @property
    def orphaned(self) -> bool:
        return self.render_baseline is not None and not self.render_ended


@dataclass
class StatusInfo:
    active: Optional[bool]
    expires_at: Optional[str]
    text: str


StageCallback = Callable[[str, float], None]
Delay = Callable[[], Awaitable[None]]


async def human_delay(lo: float = 0.6, hi: float = 1.5) -> None:
    await asyncio.sleep(random.uniform(lo, hi))


async def _no_delay() -> None:
    return None


async def _incoming(chat: BotChat, baseline: int, timeout: float, poll: float,
                    ) -> AsyncIterator[Optional[tuple[BotMessage, Optional[str]]]]:
    """Tin của bot sau `baseline` cho tới hết `timeout`; None ở mỗi nhịp đọc lại lịch sử.

    Nghe sự kiện là chính; mỗi `poll` giây đọc lại lịch sử để không kẹt khi Telegram làm rơi sự kiện.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    next_poll = loop.time() + poll
    seen: dict[int, tuple] = {}

    def fresh(msg: BotMessage) -> bool:
        key = (msg.text, msg.has_image, tuple(map(tuple, msg.buttons)))
        if msg.id <= baseline or seen.get(msg.id) == key:
            return False
        seen[msg.id] = key
        return True

    while loop.time() < deadline:
        try:
            ev = await chat.next_event(min(deadline, next_poll) - loop.time())
        except asyncio.TimeoutError:
            if loop.time() < next_poll:
                continue
            next_poll = loop.time() + poll
            for msg in await chat.history_after(baseline):
                if fresh(msg):
                    yield msg, classify(msg.text)
            yield None
            continue
        if fresh(ev.msg):
            yield ev.msg, classify(ev.msg.text)


def _raise_common(msg: BotMessage, cls: Optional[str]) -> None:
    """Tín hiệu có nghĩa ở mọi bước: hết hạn, bảo trì, khởi động lại."""
    if cls == "expired":
        raise AccountExpired(f"Bot báo hết hạn: {msg.text[:200]}")
    if cls == "restarting":
        wait = float(_RESTART_RE.search(norm(msg.text)).group(1))  # type: ignore[union-attr]
        raise BotRestarting(f"Bot sắp khởi động lại: {msg.text[:200]}", retry_after=wait + 5)
    if cls == "maintenance":
        raise BotMaintenance(f"Bot đang bảo trì: {msg.text[:200]}")
    if cls == "reset":
        raise BotMaintenance(f"Bot reset, cần gửi lại: {msg.text[:200]}", kind="reset")


async def _wait_for(chat: BotChat, baseline: int, want: Callable[[BotMessage, Optional[str]], bool], timeout: float,
                    poll: float, what: str) -> BotMessage:
    async for item in _incoming(chat, baseline, timeout, poll):
        if item is None:
            continue
        msg, cls = item
        if want(msg, cls):
            return msg
        _raise_common(msg, cls)
    raise RetryableError(f"Quá {timeout:g}s không thấy {what}", kind="timeout")


_MENU_LABELS = ("tạo ảnh", "chat & giải đáp", "chat giải đáp", "xem tài khoản")


def _is_prompt(msg: BotMessage) -> bool:
    """Tin gửi đi mà bot có thể vẽ (không phải lệnh hay nút bàn phím; ảnh ref không chú thích thì chưa vẽ)."""
    text = msg.text.strip()
    return bool(text) and not text.startswith("/") and norm(text) not in _MENU_LABELS


def _bot_queue(messages: list[BotMessage], max_age: float, now: float) -> tuple[bool, int, bool]:
    """(bot đang vẽ, số prompt bot chưa trả lời, còn ảnh ref chưa dùng) — đọc từ chat, cũ trước mới sau."""
    working = refs = False
    pending = 0
    for msg in messages:
        fresh = now - msg.ts < max_age  # quá cũ = kẹt lại do bot chết giữa chừng, không phải đang vẽ
        if msg.out:
            if _is_prompt(msg):
                pending, refs = pending + fresh, False
            continue
        cls = classify(msg.text)
        if cls == "working":
            working = working or fresh
        elif cls == "refs":
            refs = True
        elif cls == "needs_image":  # bot giữ prompt đó để chờ ảnh → cũng phải /huy trước job mới
            pending, refs = max(0, pending - 1), True
        elif cls == "cancelled":
            pending, refs = 0, False
        elif is_result(msg) or cls in ("error", "policy", "wrong_mode") or (cls is None and msg.text):
            pending = max(0, pending - 1)  # cls None: câu trả lời ở mục Chat
    return working, pending, refs


async def wait_idle(chat: BotChat, t: Timing) -> bool:
    """Chờ bot vẽ xong ảnh do người dùng tự nhắn tay cùng tài khoản. True khi còn ảnh ref bị bỏ lại.

    Bot xếp hàng im lặng (bot Grok thì từ chối), và tin ảnh không ghi thuộc prompt nào: gửi prompt lúc này thì ảnh
    đầu tiên trả về là của người dùng, không phải của job. Prompt gửi SAU job thì xếp sau nên không gây nhầm.
    Ảnh kế tiếp trong hàng của bot cần một nhịp mới hiện "Đang tạo ảnh", nên prompt chưa được trả lời cũng tính là
    bận, nhưng chỉ chờ thêm tối đa `t.vanish` giây (có thể đó là tin bot không bao giờ trả lời).
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + t.image
    quiet_since: Optional[float] = None
    logged = False
    while True:
        working, pending, refs = _bot_queue(await chat.recent(), t.image, time.time())
        now = loop.time()
        if working:
            quiet_since = None
        elif not pending:
            return refs
        else:
            quiet_since = quiet_since if quiet_since is not None else now
            if now - quiet_since >= t.vanish:
                return refs
        if now >= deadline:
            raise BotRestarting("Bot còn đang vẽ ảnh khác (có người dùng cùng tài khoản này?)", retry_after=60,
                                kind="busy")
        if not logged:
            logged = True
            log.info("Bot đang vẽ ảnh do người khác yêu cầu, chờ xong rồi mới gửi job")
        await asyncio.sleep(min(1.0, t.poll))


async def _menu_label(chat: BotChat) -> str:
    for label in await chat.keyboard():
        if "tạo ảnh" in norm(label):
            return label
    return MENU_IMAGE


async def _open_image_menu(chat: BotChat, t: Timing, delay: Delay) -> BotMessage:
    """Vào mục Tạo Ảnh, trả về tin có nút tỷ lệ. Bot im lặng thì /start để bot gửi lại bàn phím rồi thử lần nữa."""
    for attempt in range(2):
        baseline = await chat.last_message_id()
        await chat.send_text(await _menu_label(chat))
        try:
            return await _wait_for(chat, baseline, lambda m, c: c == "menu", t.ui / (2 - attempt), t.poll,
                                   "bảng Tạo Ảnh")
        except RetryableError:
            if attempt:
                raise
            log.warning("Bot không mở bảng Tạo Ảnh, gửi /start rồi thử lại")
            await chat.send_text("/start")
            await asyncio.sleep(min(3.0, t.ui / 10))
            await delay()
    raise AssertionError("unreachable")


async def _choose_aspect(chat: BotChat, menu: BotMessage, aspect: str, delay: Delay) -> None:
    """Bấm nút tỷ lệ gần nhất. Tỷ lệ thật do câu trong prompt quyết định nên bấm không được cũng đi tiếp."""
    value = nearest_button(aspect)
    try:
        for _ in range(2):
            btn = find_button(menu, value)
            if btn is None:
                log.warning("Không thấy nút tỷ lệ %s: %s", value, menu.buttons)
                return
            if is_selected(btn[2]):
                return
            await delay()
            await chat.click(menu.id, btn[0], btn[1])
            for _ in range(8):
                await asyncio.sleep(0.3)
                now = await chat.get_message(menu.id)
                if now is None:
                    return
                menu = now
                btn = find_button(menu, value)
                if btn and is_selected(btn[2]):
                    return
        log.warning("Bấm nút tỷ lệ %s mà bot không chọn, dựa vào câu tỷ lệ trong prompt", value)
    except LookupError as exc:
        log.warning("Bảng tỷ lệ không bấm được (%s), dựa vào câu tỷ lệ trong prompt", exc)


async def _working_gone(chat: BotChat, working_id: Optional[int], tries: int = 6) -> bool:
    """Tin "Đang tạo ảnh" đã bị bot xoá (= render đã kết thúc) chưa. Bot xoá chậm hơn tin lỗi một chút."""
    if working_id is None:
        return False
    for i in range(tries):
        if await chat.get_message(working_id) is None:
            return True
        if i < tries - 1:
            await asyncio.sleep(0.3)
    return False


async def _wait_result(chat: BotChat, baseline: int, t: Timing, state: JobState, stage: StageCallback) -> BotMessage:
    """Chờ ảnh của prompt vừa gửi."""
    loop = asyncio.get_running_loop()
    started = loop.time()
    working: Optional[int] = None
    vanished_at: Optional[float] = None
    last_text = ""
    async for item in _incoming(chat, baseline, t.image, t.poll):
        if item is not None:
            msg, cls = item
            if is_result(msg):
                return msg
            if cls == "working":
                working = msg.id
                stage("generate", 0.1)
                continue
            if msg.text:
                last_text = msg.text
            if cls == "wrong_mode":
                state.render_ended = True
                raise RetryableError(f"Bot không ở mục Tạo Ảnh: {msg.text[:200]}", kind="wrong_mode")
            if cls == "needs_image":
                state.render_ended = True
                raise RetryableError(f"Bot tưởng prompt là yêu cầu sửa ảnh: {msg.text[:200]}", kind="edit_mode")
            if cls == "policy":
                state.render_ended = True
                raise PolicyViolation(f"Bot từ chối nội dung: {msg.text[:300]}")
            if cls == "error":
                # Tin "Đang tạo ảnh" còn đó thì có thể bot vẫn đang vẽ → để worker /huy.
                state.render_ended = await _working_gone(chat, working)
                slow = "phản hồi chậm" in norm(msg.text)
                raise RetryableError(f"Bot báo lỗi: {msg.text[:300]}", kind="bot_slow" if slow else "bot_error")
            _raise_common(msg, cls)
            if cls is None and msg.text:
                log.info("Tin lạ của bot khi chờ ảnh: %s", msg.text[:300])
            continue

        now = loop.time()
        # Bot không báo %, nên tiến độ chỉ là ước lượng theo thời gian (thường ~25 giây/ảnh).
        if working is not None:
            stage("generate", 0.1 + 0.75 * min(1.0, (now - started) / 40))
        if working is None:
            if now - started > t.ui:
                raise RetryableError(f"Quá {t.ui:g}s bot không nhận prompt. Tin cuối: {last_text[:200] or '(không có)'}",
                                     kind="timeout")
        elif await chat.get_message(working) is None:
            vanished_at = vanished_at or now
            if now - vanished_at >= t.vanish:
                state.render_ended = True
                raise RetryableError("Bot bỏ yêu cầu mà không gửi ảnh. Tin cuối: "
                                     f"{last_text[:300] or '(không có)'}", kind="bot_error")
    raise RetryableError(f"Quá {t.image:g}s không thấy ảnh. Tin cuối: {last_text[:200] or '(không có)'}",
                         kind="timeout")


async def _original_file(chat: BotChat, result: BotMessage, t: Timing) -> Optional[BotMessage]:
    """Bấm "Tải file gốc không nén" và chờ file. None = không lấy được, dùng bản nén.

    Bot gửi ảnh trước, file gốc có khi vài giây sau mới sẵn: bấm sớm thì bot báo "không còn / đã bị hủy" y như khi mất
    thật → báo vậy thì bấm lại vài lần rồi mới bỏ.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + t.original
    for attempt in range(4):
        if attempt:
            if loop.time() + t.poll >= deadline:
                break
            await asyncio.sleep(t.poll)
        btn = find_button(result, "file gốc")
        if btn is None:  # nút có thể được gắn trễ một chút
            await asyncio.sleep(1.0)
            result = await chat.get_message(result.id) or result
            btn = find_button(result, "file gốc")
        if btn is None:
            log.warning("Ảnh kết quả không có nút tải file gốc: %s", result.buttons)
            return None
        before = await chat.last_message_id()
        try:
            answer = await chat.click(result.id, btn[0], btn[1])
        except LookupError as exc:
            log.warning("Không bấm được nút tải file gốc: %s", exc)
            return None
        gone = classify(answer or "") == "original_gone"
        async for item in _incoming(chat, result.id, t.poll if gone else t.original / 2, t.poll):
            if item is None:
                continue
            msg, cls = item
            if msg.has_image and msg.is_document:
                return msg
            if cls == "original_gone" and msg.id > before:
                gone = True
                break
        if gone:
            log.info("Bot chưa có file gốc (lần %d)", attempt + 1)
        else:
            log.warning("Bấm tải file gốc nhưng sau %gs bot chưa gửi", t.original / 2)
    log.warning("Không lấy được file gốc của ảnh %d", result.id)
    return None


async def fetch_result(chat: BotChat, result: BotMessage, output: Path, aspect: str, t: Timing,
                       on_progress: Optional[Callable[[float], None]] = None) -> JobResult:
    """Tải ảnh của tin kết quả (ưu tiên file gốc), kiểm tra tỷ lệ rồi ghi vào `output`."""
    original = await _original_file(chat, result, t)
    if original is None:
        log.warning("Dùng bản ảnh Telegram đã nén cho %s", output.name)
    raw = output.with_name(output.name + ".download")
    checked = output.with_name(f"{output.stem}.checking{output.suffix}")
    try:
        await chat.download(original or result, raw, on_progress)
        try:
            size, width, height = await asyncio.to_thread(finalize, raw, checked)
        except BrokenImage as exc:
            raise RetryableError(str(exc), kind="broken_image") from exc
        if not aspect_ok(width, height, aspect):
            raise RetryableError(f"Bot trả ảnh {width}x{height}, sai tỷ lệ {aspect}", kind="wrong_aspect")
        checked.replace(output)  # chỉ ghi đè file đích khi ảnh đã đạt
        return JobResult(output, size, width, height, original is not None)
    finally:
        for f in (raw, checked):
            try:
                f.unlink(missing_ok=True)
            except OSError:
                pass


async def run_job(chat: BotChat, p: JobParams, *, timing: Optional[Timing] = None,
                  on_stage: Optional[StageCallback] = None, delay: Optional[Delay] = None,
                  state: Optional[JobState] = None) -> JobResult:
    """Chạy trọn 1 job trên 1 tài khoản. Raise DriverError (hoặc lỗi Telethon) khi thất bại."""
    t = timing or Timing()
    stage = on_stage or (lambda s, p_: None)
    delay = delay or _no_delay
    state = state if state is not None else JobState()

    stage("upload", 0.0)
    if await wait_idle(chat, t):
        log.info("Còn ảnh ref chưa dùng trong chat, /huy để không dính vào job này")
        await send_cancel(chat, timeout=min(15.0, t.ui))
    chat.drain_events()
    menu = await _open_image_menu(chat, t, delay)
    await _choose_aspect(chat, menu, p.aspect, delay)
    baseline = menu.id

    if p.images:
        await chat.send_photos(p.images)
        # Chờ bot gom đủ ảnh rồi mới nhắn prompt, kẻo prompt chỉ gắn với một phần ảnh.
        try:
            ack = await _wait_for(chat, baseline, lambda m, c: (received_count(m.text) or 0) >= len(p.images), t.ui,
                                  t.poll, f"bot nhận đủ {len(p.images)} ảnh ref")
        except RetryableError as exc:
            raise RetryableError(str(exc), kind="refs_missing") from exc
        got = received_count(ack.text)
        if got != len(p.images):
            raise RetryableError(f"Bot báo {got} ảnh ref, tool chỉ gửi {len(p.images)} (còn sót ảnh cũ)",
                                 kind="refs_mismatch")
        baseline = ack.id
    await delay()
    await wait_idle(chat, t)  # người dùng có thể vừa nhắn tay trong lúc tool gửi ảnh ref

    # Từ đây bot có thể đang render: nếu job dừng giữa chừng, ảnh sẽ về muộn.
    state.render_baseline = baseline
    if state.on_render_start is not None:
        state.on_render_start(baseline)
    stage("generate", 0.05)
    await chat.send_text(compose_prompt(p.prompt, p.aspect, bool(p.images)))
    result = await _wait_result(chat, baseline, t, state, stage)

    stage("download", 0.9)
    try:
        done = await fetch_result(chat, result, Path(p.output_path), p.aspect, t,
                                  lambda frac: stage("download", 0.9 + 0.1 * frac))
    except RetryableError:
        state.render_ended = True  # ảnh đã về nhưng không đạt (sai tỷ lệ, hỏng): vẽ lại, đừng nhận lại chính nó
        raise
    # Lỗi mạng lúc tải thì giữ dấu render dở: kết nối lại xong sẽ tải tiếp ảnh này, không phải vẽ lại.
    state.render_ended = True
    return done


async def find_orphan_outcome(chat: BotChat, baseline: int, *, since: float, cancel_at: Optional[float] = None,
                              cancel_quiet: float = 10.0, vanish: float = 15.0,
                              now: Optional[float] = None) -> tuple[str, Optional[BotMessage]]:
    """Render dở bắt đầu sau tin `baseline` đã có kết quả chưa (đọc lịch sử chat).

    ("image", msg): ảnh đã về. ("ended", None): render đã dừng, không có ảnh. ("pending", None): còn đang render.
    Bot giữ tin "Đang tạo ảnh" suốt lúc render và xoá khi xong / lỗi / bị huỷ → tin đó còn hay mất là dấu hiệu chính.
    """
    now = now if now is not None else time.time()
    working = failed = False
    for msg in await chat.history_after(baseline):
        if is_result(msg):
            return "image", msg
        cls = classify(msg.text)
        if cls == "working":
            working = True
        elif cls in ("error", "policy", "wrong_mode", "needs_image"):
            failed = True
    if working:
        return "pending", None
    if failed:
        return "ended", None
    if cancel_at is not None:
        return ("ended" if now - cancel_at >= cancel_quiet else "pending"), None
    return ("ended" if now - since >= vanish else "pending"), None


async def send_cancel(chat: BotChat, timeout: float = 15.0) -> bool:
    """Gửi /huy: dừng render, bỏ ảnh ref đang chờ. True khi bot xác nhận."""
    baseline = await chat.last_message_id()
    await chat.send_text("/huy")
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        await asyncio.sleep(0.3)
        for msg in await chat.history_after(baseline):
            if classify(msg.text) == "cancelled":
                return True
    return False


def hours_left(expires_at: Optional[str], now: Optional[float] = None) -> Optional[float]:
    """'18:24 25/10/2026' (giờ Việt Nam, UTC+7) → số giờ còn lại; None nếu không đọc được."""
    from datetime import datetime, timedelta, timezone

    if not expires_at:
        return None
    try:
        dt = datetime.strptime(expires_at.strip(), "%H:%M %d/%m/%Y").replace(tzinfo=timezone(timedelta(hours=7)))
    except ValueError:
        return None
    return round((dt.timestamp() - (now if now is not None else time.time())) / 3600, 1)


async def check_status(chat: BotChat, timeout: float = 30.0) -> StatusInfo:
    """Gửi /status, đọc hạn dùng. active=None khi bot không trả lời (bảo trì, mạng)."""
    chat.drain_events()
    baseline = await chat.last_message_id()
    await chat.send_text("/status")
    try:
        msg = await _wait_for(chat, baseline, lambda m, c: c in ("status", "expired"), timeout, min(5.0, timeout / 2),
                              "trả lời /status")
    except (RetryableError, BotMaintenance) as exc:
        return StatusInfo(active=None, expires_at=None, text=str(exc))
    t = norm(msg.text)
    m = _EXPIRES_RE.search(t)
    active = "còn hạn" in t or "đã gia hạn" in t
    return StatusInfo(active=active, expires_at=m.group(1) if m else None, text=msg.text)
