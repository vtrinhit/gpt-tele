"""Lớp nói chuyện với Telegram thật: các test khác dùng FakeChat nên không chạm tới lớp này."""
from __future__ import annotations

import ast
import inspect
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image
from telethon.tl import types as T

import gpttele
from fake_bot import KEYBOARD, FakeChat
from gpttele.bot_driver import MENU_IMAGE, find_button
from gpttele.chat import BotChat, TelethonChat

METHODS = [n for n, f in vars(BotChat).items() if inspect.isfunction(f) and not n.startswith("_")]


@pytest.mark.parametrize("cls", [TelethonChat, FakeChat])
def test_implements_the_whole_interface(cls: type) -> None:
    assert len(METHODS) >= 10
    for name in METHODS:
        want, got = getattr(BotChat, name), getattr(cls, name, None)
        assert got is not None, f"{cls.__name__} thiếu {name}"
        assert list(inspect.signature(got).parameters) == list(inspect.signature(want).parameters), name
        assert inspect.iscoroutinefunction(got) == inspect.iscoroutinefunction(want), name


def test_no_duplicate_definitions() -> None:
    for path in Path(gpttele.__file__).parent.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for scope in [tree, *(n for n in tree.body if isinstance(n, ast.ClassDef))]:
            names = Counter(n.name for n in scope.body
                            if isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)))
            assert [n for n, c in names.items() if c > 1] == [], path.name


class Client:
    """TelegramClient giả: giữ tin nhắn, ghi lại lệnh gửi."""

    def __init__(self) -> None:
        self.sent: list[tuple] = []
        self.messages: list = []

    def add_event_handler(self, *a) -> None:  # noqa: ANN002
        pass

    async def send_message(self, entity, text, **kw):  # noqa: ANN001, ANN003, ANN202
        self.sent.append(("text", text, kw))
        return SimpleNamespace(id=7)

    async def send_file(self, entity, files, **kw):  # noqa: ANN001, ANN003, ANN202
        self.sent.append(("file", files, kw))
        return [SimpleNamespace(id=8 + i) for i in range(len(files))] if isinstance(files, list) else SimpleNamespace(id=8)

    async def get_messages(self, entity, limit=None, ids=None, min_id=0):  # noqa: ANN001, ANN202
        if ids is not None:
            return next((m for m in self.messages if m.id == ids), None)
        return [m for m in sorted(self.messages, key=lambda m: -m.id) if m.id > min_id][:limit]


def _msg(i: int, text: str = "", out: bool = False, markup=None, buttons=None):  # noqa: ANN001, ANN202
    return SimpleNamespace(id=i, raw_text=text, message=text, out=out, reply_markup=markup, buttons=buttons, media=None,
                           date=datetime.now(timezone.utc), edit_date=None)


async def test_sending_reading_and_keyboard(tmp_path: Path) -> None:
    client = Client()
    chat = TelethonChat(client, SimpleNamespace(id=1))
    assert await chat.keyboard() == [] and await chat.last_message_id() == 0
    markup = T.ReplyKeyboardMarkup(rows=[T.KeyboardButtonRow([T.KeyboardButton(k, T.ButtonTypeDefault()) for k in KEYBOARD])])
    client.messages = [_msg(1, "chào", markup=markup), _msg(2, "🖼️ Đang tạo ảnh", out=True),
                       _msg(3, "bảng", buttons=[[SimpleNamespace(text="📐 Dọc 9:16")]])]
    assert await chat.keyboard() == KEYBOARD and MENU_IMAGE in KEYBOARD
    assert [m.id for m in await chat.history_after(0)] == [1, 3]  # tin mình gửi không được tính là tin của bot
    assert await chat.get_message(99) is None
    assert find_button(await chat.get_message(3), "9:16")[:2] == (0, 0)

    assert await chat.send_text("a **b** __c__") == 7
    assert client.sent[-1] == ("text", "a **b** __c__", {"parse_mode": None, "link_preview": False})
    paths = []
    for n in ("a.png", "b.webp"):
        Image.new("RGB", (5, 5)).save(tmp_path / n)
        paths.append(str(tmp_path / n))
    assert await chat.send_photos(paths[:1]) == 8 and client.sent[-1][1] == paths[0]
    assert await chat.send_photos(paths) == 9
    kind, files, kw = client.sent[-1]
    assert files[0] == paths[0] and files[1].name == "ref.jpg" and "caption" not in kw
