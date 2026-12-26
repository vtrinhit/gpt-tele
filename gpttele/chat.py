"""Lớp trừu tượng "chat với bot" + bản cài đặt Telethon.

`bot_driver` chỉ nói chuyện qua `BotChat`, nên test dùng `FakeChat` mô phỏng bot mà không cần Telegram.
"""
from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional, Protocol

from gpttele.images import telegram_ready

log = logging.getLogger("gpttele.chat")


@dataclass
class BotMessage:
    id: int
    text: str = ""
    buttons: list[list[str]] = field(default_factory=list)
    has_image: bool = False    # ảnh thường hoặc file ảnh
    is_document: bool = False  # gửi dạng file (ảnh gốc không nén)
    raw: Any = None
    ts: float = 0.0  # thời điểm gửi hoặc sửa gần nhất (epoch giây)
    out: bool = False  # tin do tài khoản này gửi (tool hoặc người dùng nhắn tay)


@dataclass
class ChatEvent:
    kind: str  # "new" | "edit"
    msg: BotMessage


class BotChat(Protocol):
    async def last_message_id(self) -> int: ...
    async def send_photos(self, paths: list[str]) -> int: ...
    async def send_text(self, text: str) -> int: ...
    async def keyboard(self) -> list[str]: ...
    async def next_event(self, timeout: float) -> ChatEvent: ...
    def drain_events(self) -> None: ...
    async def get_message(self, msg_id: int) -> Optional[BotMessage]: ...
    async def history_after(self, min_id: int) -> list[BotMessage]: ...
    async def recent(self, limit: int = 100) -> list[BotMessage]: ...
    async def click(self, msg_id: int, row: int, col: int) -> Optional[str]: ...
    async def download(self, msg: BotMessage, path: Path,
                       progress: Optional[Callable[[float], None]] = None) -> int: ...
    async def close(self) -> None: ...


class AuthRequired(Exception):
    """Session không còn hợp lệ, cần chạy lại `login`."""


class TelegramStall(ConnectionError):
    """Một lệnh Telegram không trả lời trong thời hạn (kết nối chết lửng). Worker coi như mất mạng: kết nối lại."""


# Hạn cho từng loại lệnh Telegram (giây). Không có hạn thì 1 kết nối chết lửng làm job đứng mãi.
IO_TIMEOUT = {"read": 30.0, "send": 30.0, "upload": 180.0, "download": 600.0, "connect": 60.0}


async def _io(awaitable: Any, kind: str, what: str, scale: float = 1.0) -> Any:
    timeout = IO_TIMEOUT[kind] * scale
    try:
        return await asyncio.wait_for(awaitable, timeout=timeout)
    except asyncio.TimeoutError as exc:
        raise TelegramStall(f"Telegram không phản hồi sau {int(timeout)}s khi {what}") from exc


def _to_bot_message(m: Any) -> BotMessage:
    # Đọc thẳng media: `m.photo` của Telethon trả cả ảnh xem trước của link trong tin chữ.
    media = getattr(m, "media", None)
    photo = getattr(media, "photo", None) if type(media).__name__ == "MessageMediaPhoto" else None
    doc = getattr(media, "document", None) if type(media).__name__ == "MessageMediaDocument" else None
    mime = getattr(doc, "mime_type", "") or ""
    when = getattr(m, "edit_date", None) or getattr(m, "date", None)
    return BotMessage(
        id=int(m.id),
        text=m.raw_text or m.message or "",
        buttons=[[b.text for b in row] for row in (m.buttons or [])],
        has_image=photo is not None or mime.startswith("image/"),
        is_document=doc is not None,
        raw=m,
        ts=when.timestamp() if when else 0.0,
        out=bool(getattr(m, "out", False)),
    )


class TelethonChat:
    """Chat với bot qua 1 tài khoản Telegram (TelegramClient đã đăng nhập)."""

    def __init__(self, client: Any, bot_entity: Any):
        from telethon import events

        self.client = client
        self.bot = bot_entity
        self.bot_id = int(getattr(bot_entity, "id"))
        self._queue: asyncio.Queue[ChatEvent] = asyncio.Queue()
        self._handlers = [
            (self._on_new, events.NewMessage(chats=self.bot_id, incoming=True)),
            (self._on_edit, events.MessageEdited(chats=self.bot_id, incoming=True)),
        ]
        for handler, ev in self._handlers:
            client.add_event_handler(handler, ev)

    @classmethod
    async def connect(cls, *, session: str, api_id: int, api_hash: str, bot: str,
                      proxy: Optional[dict] = None) -> "TelethonChat":
        from telethon import TelegramClient
        from telethon.sessions import StringSession

        client = TelegramClient(
            StringSession(session), api_id, api_hash,
            proxy=proxy,
            device_model="GPTTele",
            system_version="Windows",
            app_version="1.0",
            flood_sleep_threshold=30,  # FloodWait ngắn thì Telethon tự ngủ, dài hơn thì raise
            connection_retries=5,
            retry_delay=3,
            auto_reconnect=True,
        )
        try:
            await _io(client.connect(), "connect", "kết nối")
            if not await _io(client.is_user_authorized(), "read", "kiểm tra đăng nhập"):
                raise AuthRequired("Session không hợp lệ hoặc đã bị đăng xuất, chạy lại: python -m gpttele login <tên>")
            entity = await _io(client.get_entity(bot), "read", "tìm bot")
        except BaseException:
            # Không để lại kết nối treo khi thử lại nhiều lần.
            try:
                await client.disconnect()
            except Exception:
                pass
            raise
        return cls(client, entity)

    async def me(self) -> str:
        me = await _io(self.client.get_me(), "read", "đọc thông tin tài khoản")
        name = " ".join(x for x in (me.first_name, me.last_name) if x)
        return f"{name} (@{me.username}, id {me.id})" if me.username else f"{name} (id {me.id})"

    async def _on_new(self, event: Any) -> None:
        self._queue.put_nowait(ChatEvent("new", _to_bot_message(event.message)))

    async def _on_edit(self, event: Any) -> None:
        self._queue.put_nowait(ChatEvent("edit", _to_bot_message(event.message)))

    def is_connected(self) -> bool:
        return bool(self.client.is_connected())

    async def last_message_id(self) -> int:
        msgs = await _io(self.client.get_messages(self.bot, limit=1), "read", "đọc tin cuối")
        return int(msgs[0].id) if msgs else 0

    async def send_photos(self, paths: list[str]) -> int:
        """Gửi 1 ảnh hoặc album, không chú thích. Trả về id tin cuối."""
        files = [await asyncio.to_thread(telegram_ready, p) for p in paths]
        msgs = await _io(self.client.send_file(self.bot, files if len(files) > 1 else files[0], force_document=False),
                         "upload", f"gửi {len(files)} ảnh", scale=len(files))
        return max(int(m.id) for m in (msgs if isinstance(msgs, list) else [msgs]))

    async def send_text(self, text: str) -> int:
        # parse_mode=None: gửi đúng nguyên văn, không để Telethon hiểu ** hay __ trong prompt là định dạng.
        m = await _io(self.client.send_message(self.bot, text, parse_mode=None, link_preview=False),
                      "send", "gửi tin nhắn")
        return int(m.id)

    async def keyboard(self) -> list[str]:
        """Nhãn bàn phím dưới ô chat (tin gần nhất có gắn bàn phím), [] nếu không thấy."""
        msgs = await _io(self.client.get_messages(self.bot, limit=100), "read", "đọc bàn phím bot")
        for m in msgs:
            if type(getattr(m, "reply_markup", None)).__name__ == "ReplyKeyboardMarkup":
                return [b.text for row in m.reply_markup.rows for b in row.buttons]
        return []

    async def next_event(self, timeout: float) -> ChatEvent:
        return await asyncio.wait_for(self._queue.get(), timeout=max(0.01, timeout))

    def drain_events(self) -> None:
        while not self._queue.empty():
            self._queue.get_nowait()

    async def get_message(self, msg_id: int) -> Optional[BotMessage]:
        m = await _io(self.client.get_messages(self.bot, ids=msg_id), "read", "đọc tin")
        return _to_bot_message(m) if m else None

    async def history_after(self, min_id: int) -> list[BotMessage]:
        """Tin của bot có id > min_id, cũ trước mới sau (đọc lịch sử, không phụ thuộc sự kiện đang chạy)."""
        msgs = await _io(self.client.get_messages(self.bot, min_id=int(min_id), limit=100), "read", "đọc lịch sử")
        return [_to_bot_message(m) for m in reversed(msgs) if not m.out]

    async def recent(self, limit: int = 100) -> list[BotMessage]:
        """Các tin gần nhất của cả hai bên, cũ trước mới sau."""
        msgs = await _io(self.client.get_messages(self.bot, limit=limit), "read", "đọc lịch sử")
        return [_to_bot_message(m) for m in reversed(msgs)]

    async def click(self, msg_id: int, row: int, col: int) -> Optional[str]:
        """Bấm nút; trả về câu trả lời callback của bot (toast / popup) nếu có."""
        from telethon.errors import BotResponseTimeoutError, MessageIdInvalidError

        m = await _io(self.client.get_messages(self.bot, ids=msg_id), "read", "đọc tin có nút")
        if not m:
            raise LookupError(f"Tin {msg_id} không còn (bot đã xoá)")
        try:
            # Bot trả lời callback bằng toast; chậm cũng không sao, ta kiểm tra kết quả qua tin đã sửa.
            answer = await asyncio.wait_for(m.click(row, col), timeout=20)
        except (BotResponseTimeoutError, asyncio.TimeoutError):
            log.debug("callback %s/%s,%s không có trả lời, bỏ qua", msg_id, row, col)
            return None
        except MessageIdInvalidError as exc:
            raise LookupError(f"Tin {msg_id} không còn bấm được") from exc
        return getattr(answer, "message", None) or None

    async def download(self, msg: BotMessage, path: Path,
                       progress: Optional[Callable[[float], None]] = None) -> int:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".part")

        def _cb(done: int, total: int) -> None:
            if progress and total:
                progress(done / total)

        doc = getattr(msg.raw, "document", None)
        try:
            if doc is not None:
                # Gói 512 KB (mặc định Telethon 128 KB) → ít vòng gọi hơn, tải nhanh hơn nhiều.
                await _io(self.client.download_file(doc, str(tmp), part_size_kb=512, file_size=doc.size,
                                                    progress_callback=_cb), "download", "tải ảnh")
            else:
                await _io(self.client.download_media(msg.raw, file=str(tmp), progress_callback=_cb),
                          "download", "tải ảnh")
            os.replace(tmp, path)
        except BaseException:
            # Không để file .part dở dang chiếm chỗ (nhất là khi ổ đầy).
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return path.stat().st_size

    async def close(self) -> None:
        for handler, ev in self._handlers:
            self.client.remove_event_handler(handler, ev)
        try:
            await asyncio.wait_for(self.client.disconnect(), timeout=10)
        except Exception:  # pragma: no cover - best effort
            pass
