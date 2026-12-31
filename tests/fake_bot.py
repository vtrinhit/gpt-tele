"""FakeChat: mô phỏng @GPTKian_bot đúng như quan sát thật (2026-12-26), để test không cần Telegram.

Câu chữ trong file này chép từ bot thật, trừ chỗ ghi "phỏng đoán".
"""
from __future__ import annotations

import asyncio
import copy
import io
import re
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from PIL import Image
from PIL.PngImagePlugin import PngInfo

from gpttele.bot_driver import CREATE_PREFIX
from gpttele.chat import BotMessage, ChatEvent

KEYBOARD = ["💬 Chat & Giải Đáp", "🖼️ Tạo Ảnh", "👤 Xem tài khoản"]
MENU = ("🖼️ Tạo Ảnh\n\nNhắn mô tả để tạo ảnh mới. Nếu có ảnh tham chiếu, hãy gửi tối đa 5 ảnh rồi nhắn yêu cầu, hoặc ghi "
        "yêu cầu trong chú thích ảnh.\n\nVí dụ: Giữ nguyên người và bố cục ở ảnh 1, thay chiếc túi bằng mẫu ở ảnh 2.\n\n"
        "📐 Tỷ lệ khung hình đang chọn: {name}\n👇 Bấm chọn tỷ lệ bên dưới trước khi nhắn mô tả hoặc gửi ảnh:")
RATIOS = {"9:16": "Dọc 9:16", "16:9": "Ngang 16:9", "1:1": "Vuông 1:1"}
WORKING = "🖼️ Đang tạo ảnh theo yêu cầu của bạn…"
DONE = "✨ Ảnh đã hoàn tất."
DONE_BUTTONS = [["✏️ Chỉnh sửa ảnh này", "🆕 Tạo ảnh mới"], ["📥 Tải file gốc không nén"]]
ORIGINAL = "📥 File gốc không nén."
ORIGINAL_GONE_ALERT = "File gốc đã hết hạn lưu (24 giờ) hoặc đã bị hủy."
ORIGINAL_GONE = "⚠️ Các file ảnh gốc không còn trong bộ nhớ tạm (quá 24 giờ hoặc đã bị hủy)."
REFS = "📎 Đã nhận {n} ảnh tham chiếu. Bạn có thể gửi thêm ảnh hoặc nhắn yêu cầu tạo/chỉnh ảnh."
TOO_MANY = "Mỗi yêu cầu nhận tối đa 5 ảnh. Bot sẽ dùng các ảnh đầu tiên đã nhận."
RENDER_ERROR = "Không thể xử lý yêu cầu lúc này. Vui lòng thử lại sau hoặc báo quản trị viên."
SLOW_ERROR = "❌ Hệ thống phản hồi chậm. Vui lòng thử lại sau."  # bot tự bỏ sau đúng 120 giây
WRONG_MODE = "Bạn đang ở Chat & Giải Đáp. Hãy bấm Tạo Ảnh để tạo hoặc chỉnh sửa ảnh."
NEEDS_IMAGE = "Hãy gửi ảnh cần chỉnh sửa. Bot đã giữ yêu cầu của bạn."  # từ 28/12/2026
# Bot bỏ dấu rồi dò nguyên từ: "them" (tiếng Anh) = "thêm". Đo thật 28/12, chưa chắc đủ danh sách.
EDIT_WORDS = re.compile(r"\b(them|add|edit|change|replace|remove|sua|doi|xoa|thay|chinh)\b")
CREATE_WORDS = re.compile(r"\b(tao anh|generate an image)\b")
CANCELLED = "✅ Đã bỏ ảnh và yêu cầu đang chờ. Chức năng đã chọn vẫn được giữ."
MAINTENANCE = "🛠 Bot đang tạm bảo trì để nâng cấp hệ thống. Vui lòng quay lại sau ít phút nhé!"
STATUS_ACTIVE = ("👑 THÔNG TIN TÀI KHOẢN & HẠN SỬ DỤNG\n\n🆔 ID Telegram: 100200300\n✅ Trạng thái: Đã gia hạn (Còn hạn sử "
                 "dụng)\n📅 Hết hạn lúc: 03:38 26/01/2027 (giờ VN)\n\nSử dụng tất cả tính năng không giới hạn!")
EXPIRED = "🔐 TÀI KHOẢN CHƯA ĐĂNG KÝ GIA HẠN\n\nBot không có lượt dùng thử miễn phí."
POLICY = "⚠️ Nội dung yêu cầu vi phạm chính sách nên không thể tạo ảnh."  # phỏng đoán, chưa thấy thật
RESTARTING = "🔄 Hệ thống đang chuẩn bị khởi động lại, vui lòng gửi lại sau khoảng 30 giây."  # phỏng đoán

MAX_REFS = 5


def png_bytes(size: tuple[int, int], prompt: str = "", fmt: str = "PNG") -> bytes:
    info = PngInfo()
    info.add_text("prompt", prompt)
    buf = io.BytesIO()
    im = Image.effect_noise((max(1, size[0] // 8), max(1, size[1] // 8)), 80).resize(size).convert("RGB")
    im.save(buf, fmt, **({"pnginfo": info} if fmt == "PNG" else {}))
    return buf.getvalue()


def wants_edit(text: str) -> bool:
    plain = unicodedata.normalize("NFD", text.lower().replace("đ", "d"))
    plain = "".join(ch for ch in plain if not unicodedata.combining(ch))
    return bool(EDIT_WORDS.search(plain)) and not CREATE_WORDS.search(plain)


def prompt_of(path: Path | str | bytes) -> str:
    """Phần prompt gốc (không gồm câu tỷ lệ) mà bot giả đã vẽ ra ảnh này."""
    with Image.open(io.BytesIO(path) if isinstance(path, bytes) else path) as im:
        return im.info.get("prompt", "").split("\n\nOutput image must be")[0].removeprefix(CREATE_PREFIX)


@dataclass
class Scenario:
    menu: str = "ok"              # ok | silent | maintenance | expired
    render: str = "image"         # image | error | slow | error_running | policy | silent | vanish | maintenance | restarting
    step: float = 0.02            # độ trễ giữa các tin của bot
    work: float = 0.05            # thời gian vẽ
    size: Optional[tuple[int, int]] = None  # None = đúng tỷ lệ ghi trong prompt
    original: str = "ok"          # ok | late (bấm lần đầu báo "không còn", lần sau mới có) | gone | silent
    cancel_kills: bool = True     # /huy có dừng render đang chạy không
    refs_seen: Optional[int] = None  # bot chỉ nhận ngần này ảnh ref
    drop_events: bool = False     # Telegram làm rơi sự kiện: tin chỉ có trong lịch sử


class FakeChat:
    """`scenarios`: mỗi lần mở bảng Tạo Ảnh (= mỗi lượt chạy job) dùng 1 kịch bản, hết thì chạy bình thường."""

    def __init__(self, scenarios: Optional[list[Scenario]] = None, status: str = "active", name: str = "acc1"):
        self.scenarios = list(scenarios or [])
        self.status = status  # active | expired | silent
        self.name = name
        self.next_id = 1000
        self.messages: dict[int, BotMessage] = {}
        self.queue: asyncio.Queue[ChatEvent] = asyncio.Queue()
        self.mode = "chat"
        self.has_keyboard = True
        self.ratio = "16:9"
        self.refs: list[str] = []
        self.albums: list[list[str]] = []
        self.texts: list[str] = []
        self.prompts: list[tuple[str, int]] = []  # (nguyên văn, số ảnh ref bot dùng)
        self.clicks: list[str] = []
        self.originals: dict[int, bytes] = {}
        self.closed = False
        self.keep_rendering = False
        self.ignore_ratio_clicks = False
        self.sc = Scenario()
        self._tasks: list[asyncio.Task] = []
        self._renders: list[tuple[asyncio.Task, Scenario, list[int]]] = []

    # ------------------------------------------------------------ helpers
    def _id(self) -> int:
        self.next_id += 1
        return self.next_id

    def _emit(self, kind: str, m: BotMessage) -> None:
        if not self.sc.drop_events:
            self.queue.put_nowait(ChatEvent(kind, copy.copy(m)))

    def bot_says(self, text: str = "", buttons: Optional[list[list[str]]] = None, image: Optional[bytes] = None,
                 document: bool = False) -> BotMessage:
        m = BotMessage(id=self._id(), text=text, buttons=buttons or [], has_image=image is not None,
                       is_document=document, raw=image, ts=time.time())
        self.messages[m.id] = m
        self._emit("new", m)
        return m

    def _later(self, fn: Callable[[], object], delay: Optional[float] = None) -> None:
        async def go() -> None:
            await asyncio.sleep(self.sc.step if delay is None else delay)
            fn()

        self._tasks.append(asyncio.ensure_future(go()))

    def _ratio_buttons(self) -> list[list[str]]:
        return [[f"{'✓ ' if r == self.ratio else ''}📐 {name}" for r, name in RATIOS.items()]]

    # ------------------------------------------------------------ BotChat
    async def last_message_id(self) -> int:
        return self.next_id

    async def keyboard(self) -> list[str]:
        return list(KEYBOARD) if self.has_keyboard else []

    async def send_photos(self, paths: list[str]) -> int:
        for path in paths:
            assert Path(path).exists(), path
        self.albums.append(list(paths))
        self.next_id += len(paths)
        assert self.mode == "image", "gửi ảnh ref khi chưa vào mục Tạo Ảnh"
        self.refs += paths
        if self.sc.refs_seen is not None:
            self.refs = self.refs[: self.sc.refs_seen]
        if len(self.refs) > MAX_REFS:
            self.refs = self.refs[:MAX_REFS]
            self._later(lambda: self.bot_says(TOO_MANY))
        self._later(lambda: self.bot_says(REFS.format(n=len(self.refs))))
        return self.next_id

    async def send_text(self, text: str) -> int:
        assert len(text.encode("utf-16-le")) // 2 <= 4096, "Telegram sẽ tách thành 2 tin"
        self.texts.append(text)
        my_id = self._id()
        self.messages[my_id] = BotMessage(id=my_id, text=text, ts=time.time(), out=True)
        if text == "/huy":
            for task, sc, ids in self._renders:
                if not task.done() and sc.cancel_kills:
                    task.cancel()
                    for i in ids:
                        self.messages.pop(i, None)
            self.refs = []
            self.originals.clear()
            self._later(lambda: self.bot_says(CANCELLED), 0.005)
        elif text == "/status":
            if self.status != "silent":
                self._later(lambda: self.bot_says(STATUS_ACTIVE if self.status == "active" else EXPIRED), 0.005)
        elif text == "/start":
            self.has_keyboard = True
        elif text.startswith("/"):
            raise AssertionError(f"lệnh lạ: {text[:30]}")
        elif text == KEYBOARD[1]:
            self._open_menu()
        else:
            self._prompt(text)
        return my_id

    def _open_menu(self) -> None:
        self.sc = self.scenarios.pop(0) if self.scenarios else Scenario()
        if self.sc.menu == "silent":
            return
        if self.sc.menu != "ok":
            text = MAINTENANCE if self.sc.menu == "maintenance" else EXPIRED
            self._later(lambda: self.bot_says(text))
            return
        self.mode = "image"
        self._later(lambda: self.bot_says(MENU.format(name=RATIOS[self.ratio]), self._ratio_buttons()))

    def _prompt(self, text: str) -> None:
        if self.mode != "image":
            self._later(lambda: self.bot_says(WRONG_MODE))
            return
        if not self.refs and wants_edit(text):
            self._later(lambda: self.bot_says(NEEDS_IMAGE))
            return
        self.prompts.append((text, len(self.refs)))
        self.refs = []
        ids: list[int] = []
        previous = self._renders[-1][0] if self._renders else None
        task = asyncio.ensure_future(self._render(self.sc, text, ids, previous))
        self._renders.append((task, self.sc, ids))

    async def _render(self, sc: Scenario, prompt: str, ids: list[int], previous: Optional[asyncio.Task]) -> None:
        if previous is not None and not previous.done():
            await asyncio.wait([previous])  # bot xếp hàng im lặng, mỗi tài khoản 1 ảnh một lúc
        await asyncio.sleep(sc.step)
        if sc.render == "restarting":
            self.bot_says(RESTARTING)
            return
        work = self.bot_says(WORKING)
        ids.append(work.id)
        if sc.render == "silent":
            await asyncio.sleep(3600)
        await asyncio.sleep(sc.work)
        if sc.render == "maintenance":
            self.messages.pop(work.id, None)
            self.bot_says(MAINTENANCE)
        elif sc.render in ("error", "slow", "policy"):
            self.bot_says({"error": RENDER_ERROR, "slow": SLOW_ERROR, "policy": POLICY}[sc.render])
            await asyncio.sleep(sc.step)
            self.messages.pop(work.id, None)
        elif sc.render == "error_running":  # báo lỗi nhưng vẫn vẽ tiếp rồi gửi ảnh
            self.bot_says(RENDER_ERROR)
            await asyncio.sleep(sc.work * 10)
            self._deliver(sc, prompt)
            self.messages.pop(work.id, None)
        elif sc.render == "vanish":
            self.messages.pop(work.id, None)
        else:
            self._deliver(sc, prompt)
            await asyncio.sleep(sc.step)
            self.messages.pop(work.id, None)

    def _deliver(self, sc: Scenario, prompt: str) -> None:
        m = re.search(r"exactly \S+ .*?\((\d+)x(\d+)\)", prompt)
        w, h = sc.size or ((int(m.group(1)), int(m.group(2))) if m else (1536, 1024))
        data = png_bytes((w // 4, h // 4), prompt)
        msg = self.bot_says(DONE, copy.deepcopy(DONE_BUTTONS), image=png_bytes((w // 8, h // 8), prompt))
        self.originals[msg.id] = data

    async def next_event(self, timeout: float) -> ChatEvent:
        return await asyncio.wait_for(self.queue.get(), timeout=max(0.01, timeout))

    def drain_events(self) -> None:
        while not self.queue.empty():
            self.queue.get_nowait()

    async def get_message(self, msg_id: int) -> Optional[BotMessage]:
        m = self.messages.get(msg_id)
        return copy.copy(m) if m else None

    async def history_after(self, min_id: int) -> list[BotMessage]:
        return [m for m in await self.recent() if m.id > min_id and not m.out]

    async def recent(self, limit: int = 100) -> list[BotMessage]:
        return [copy.copy(self.messages[i]) for i in sorted(self.messages)][-limit:]

    async def click(self, msg_id: int, row: int, col: int) -> Optional[str]:
        m = self.messages.get(msg_id)
        if m is None:
            raise LookupError("message deleted")
        label = m.buttons[row][col]
        self.clicks.append(label)
        if "Tải file gốc" in label:
            data = self.originals.get(msg_id)
            late = self.sc.original == "late"
            if late:
                self.sc.original = "ok"
            if data is None or late or self.sc.original == "gone":
                self._later(lambda: self.bot_says(ORIGINAL_GONE))
                return ORIGINAL_GONE_ALERT
            if self.sc.original == "ok":
                self._later(lambda: self.bot_says(ORIGINAL, image=data, document=True))
            return "Đang gửi 1 file gốc không nén…"
        ratio = next((r for r in RATIOS if r in label), None)
        if ratio and not self.ignore_ratio_clicks:
            self.ratio = ratio
            edited = BotMessage(id=msg_id, text=MENU.format(name=RATIOS[ratio]), buttons=self._ratio_buttons(),
                                ts=time.time())
            self.messages[msg_id] = edited
            self._emit("edit", edited)
            return f"✅ Đã chọn tỷ lệ: {RATIOS[ratio]}"
        return None

    async def download(self, msg: BotMessage, path: Path, progress=None) -> int:  # noqa: ANN001
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(msg.raw)
        if progress:
            progress(1.0)
        return path.stat().st_size

    async def close(self) -> None:
        self.closed = True
        if self.keep_rendering:
            return  # bot thật vẫn vẽ dù client ngắt kết nối
        for t in [*self._tasks, *(r[0] for r in self._renders)]:
            t.cancel()
