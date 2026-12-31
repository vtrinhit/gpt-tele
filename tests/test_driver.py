from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest
from PIL import Image

import fake_bot as fb
from fake_bot import FakeChat, Scenario, prompt_of
from gpttele.bot_driver import (
    CREATE_PREFIX, TEXT_LIMIT, AccountExpired, BotMaintenance, BotRestarting, JobParams, JobState, PolicyViolation, RetryableError,
    Timing, check_status, classify, clip_prompt, compose_prompt, find_button, find_orphan_outcome, hours_left, is_result,
    is_selected, nearest_button, norm, received_count, run_job, shorten_prompt,
)
from gpttele.chat import BotMessage

FAST = Timing(ui=1.0, image=3.0, original=0.6, vanish=0.2, poll=0.05)

REAL_TEXTS = {
    fb.WORKING: "working",
    fb.DONE: "done",
    fb.MENU.format(name="Dọc 9:16"): "menu",
    fb.REFS.format(n=3): "refs",
    fb.TOO_MANY: None,
    fb.ORIGINAL: "original",
    fb.ORIGINAL_GONE: "original_gone",
    fb.ORIGINAL_GONE_ALERT: "original_gone",
    "Đang gửi 1 file gốc không nén…": "original",
    fb.WRONG_MODE: "wrong_mode",
    fb.CANCELLED: "cancelled",
    fb.NEEDS_IMAGE: "needs_image",
    fb.STATUS_ACTIVE: "status",
    fb.EXPIRED: "expired",
    fb.RENDER_ERROR: "error",
    fb.SLOW_ERROR: "error",
    fb.MAINTENANCE: "maintenance",
    fb.POLICY: "policy",
    fb.RESTARTING: "restarting",
    "⚡ Đang xử lý...": None,
    "bot đã quay trở lại, ae hỏi bot đi nè": "back_online",
    "🎁 Tài khoản của bạn vừa được cộng thêm +30 ngày sử dụng. Hạn sử dụng mới: 03:38 26/01/2027": "back_online",
    "ĐÃ CỘNG 12 GIỜ SỬ DỤNG CHO TOÀN BỘ AE": "back_online",
}


@pytest.mark.parametrize("text,expected", list(REAL_TEXTS.items()))
def test_classify_bot_texts(text: str, expected: str) -> None:
    assert classify(text) == expected


def test_buttons_and_text_helpers() -> None:
    msg = BotMessage(id=1, buttons=[["✓ 📐 Dọc 9:16", "📐 Ngang 16:9", "📐 Vuông 1:1"]])
    assert find_button(msg, "16:9")[:2] == (0, 1) and is_selected(find_button(msg, "9:16")[2])
    assert not is_selected(find_button(msg, "1:1")[2]) and find_button(None, "x") is None
    assert norm("🖼️ Tạo Ảnh") == "tạo ảnh"
    assert received_count(fb.REFS.format(n=4)) == 4 and received_count("hello") is None
    assert [nearest_button(a) for a in ("9:16", "4:5", "1:1", "3:2", "16:9")] == ["9:16", "9:16", "1:1", "16:9", "16:9"]


def test_only_result_images_count() -> None:
    assert is_result(BotMessage(1, fb.DONE, fb.DONE_BUTTONS, has_image=True))
    assert not is_result(BotMessage(1, "🔥 Khuyến mãi gói tháng", has_image=True))  # ảnh quảng cáo của admin
    assert not is_result(BotMessage(1, fb.ORIGINAL, has_image=True, is_document=True))
    assert not is_result(BotMessage(1, fb.DONE))


def test_prompt_always_keeps_the_aspect_sentence() -> None:
    p = compose_prompt("a cat", "9:16", False)
    assert p == f"{CREATE_PREFIX}a cat\n\nOutput image must be exactly 9:16 vertical portrait aspect ratio (1080x1920)."
    assert "regardless of the reference image size" in compose_prompt("a cat", "9:16", True)
    assert "16:9 horizontal landscape aspect ratio (1920x1080)" in compose_prompt("x", "16:9", False)
    assert "1:1 square" in compose_prompt("x", "1:1", False) and "(1080x1350)" in compose_prompt("x", "4:5", False)
    for text in ("word " * 3000, "🎨" * 5000):  # emoji = 2 đơn vị UTF-16 của Telegram
        plain = compose_prompt(text, "9:16", False)
        assert len(plain.encode("utf-16-le")) // 2 <= TEXT_LIMIT and plain.endswith("(1080x1920).")
        long = compose_prompt(text, "9:16", True)
        assert len(long.encode("utf-16-le")) // 2 <= TEXT_LIMIT and long.endswith("reference image size.")
    assert clip_prompt("word " * 1000).endswith("word")
    # "/..." không thành lệnh của bot
    assert compose_prompt("/huy everything", "1:1", False).startswith(f"{CREATE_PREFIX}huy everything")


def _p(tmp_path: Path, prompt: str = "a red cube", **kw) -> JobParams:
    return JobParams(prompt=prompt, output_path=str(tmp_path / "out" / kw.pop("name", "a.png")), **kw)


async def test_text_to_image(tmp_path: Path) -> None:
    chat, stages, state = FakeChat(), [], JobState()
    res = await run_job(chat, _p(tmp_path), timing=FAST, state=state, on_stage=lambda s, p: stages.append(s))
    assert (res.width, res.height, res.original) == (270, 480, True)
    assert prompt_of(res.path) == "a red cube" and res.bytes == res.path.stat().st_size
    assert chat.ratio == "9:16" and chat.prompts[0][1] == 0 and not state.orphaned
    assert stages[0] == "upload" and "generate" in stages and stages[-1] == "download"
    assert [f.name for f in res.path.parent.iterdir()] == ["a.png"]  # không để lại file tạm


async def test_refs_are_sent_before_the_prompt(tmp_path: Path, images: list[Path]) -> None:
    chat = FakeChat()
    refs = [str(p) for p in images[:3]]
    res = await run_job(chat, _p(tmp_path, images=refs, aspect="4:5"), timing=FAST)
    assert chat.albums == [refs] and chat.prompts[0][1] == 3
    assert abs(res.width / res.height - 0.8) < 0.02


async def test_jpg_and_webp_output(tmp_path: Path) -> None:
    for name, fmt in (("a.jpg", "JPEG"), ("b.webp", "WEBP")):
        res = await run_job(FakeChat(), _p(tmp_path, name=name), timing=FAST)
        assert Image.open(res.path).format == fmt


async def test_long_prompt_is_one_message(tmp_path: Path) -> None:
    chat = FakeChat()
    await run_job(chat, _p(tmp_path, "CHARACTERS: woman, silver hair. " * 400), timing=FAST)
    assert len(chat.prompts) == 1


async def test_original_missing_falls_back_to_compressed(tmp_path: Path) -> None:
    for mode in ("gone", "silent"):
        res = await run_job(FakeChat([Scenario(original=mode)]), _p(tmp_path), timing=FAST)
        assert res.original is False and res.width == 135  # bản nén của bot giả nhỏ bằng nửa


async def test_original_not_ready_yet_is_asked_again(tmp_path: Path) -> None:
    """Thật 27/12: bấm ngay khi ảnh vừa về thì bot báo "không còn file gốc", vài giây sau bấm lại thì có."""
    chat = FakeChat([Scenario(original="late")])
    res = await run_job(chat, _p(tmp_path), timing=FAST)
    assert res.original is True and res.width == 270


async def test_wrong_aspect_is_rejected_and_keeps_old_file(tmp_path: Path) -> None:
    old = tmp_path / "out" / "a.png"
    old.parent.mkdir()
    old.write_bytes(b"old")
    state = JobState()
    with pytest.raises(RetryableError) as ei:
        await run_job(FakeChat([Scenario(size=(1536, 1024))]), _p(tmp_path), timing=FAST, state=state)
    assert ei.value.kind == "wrong_aspect" and old.read_bytes() == b"old" and not state.orphaned


async def test_broken_image_is_retryable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = fb.png_bytes
    monkeypatch.setattr(fb, "png_bytes", lambda *a, **k: real(*a, **k)[:-3000])
    with pytest.raises(RetryableError) as ei:
        await run_job(FakeChat(), _p(tmp_path), timing=FAST)
    assert ei.value.kind == "broken_image" and list((tmp_path / "out").iterdir()) == []


async def test_errors(tmp_path: Path) -> None:
    cases = [
        (Scenario(render="error"), RetryableError, "bot_error", False),
        (Scenario(render="slow"), RetryableError, "bot_slow", False),
        (Scenario(render="error_running", work=0.3), RetryableError, "bot_error", True),  # tin "Đang tạo" còn đó → cần /huy
        (Scenario(render="vanish"), RetryableError, "bot_error", False),
        (Scenario(render="silent"), RetryableError, "timeout", True),
        (Scenario(render="policy"), PolicyViolation, "content_policy", False),
        (Scenario(render="maintenance"), BotMaintenance, "maintenance", True),
        (Scenario(render="restarting"), BotRestarting, "maintenance", True),
        (Scenario(menu="maintenance"), BotMaintenance, "maintenance", False),
        (Scenario(menu="expired"), AccountExpired, "quota_exceeded", False),
    ]
    for sc, exc_type, kind, orphaned in cases:
        state = JobState()
        with pytest.raises(exc_type) as ei:
            await run_job(FakeChat([sc]), _p(tmp_path), timing=Timing(1.0, 1.0, 0.5, 0.2, 0.05), state=state)
        assert (ei.value.kind, state.orphaned) == (kind, orphaned), sc


async def test_error_text_is_reported_verbatim(tmp_path: Path) -> None:
    with pytest.raises(RetryableError, match="Không thể xử lý yêu cầu lúc này"):
        await run_job(FakeChat([Scenario(render="error")]), _p(tmp_path), timing=FAST)


async def test_start_command_restores_a_lost_keyboard(tmp_path: Path) -> None:
    chat = FakeChat([Scenario(menu="silent")])
    chat.has_keyboard = False
    res = await run_job(chat, _p(tmp_path), timing=FAST)
    assert "/start" in chat.texts and res.path.exists()


async def test_ratio_button_failure_does_not_stop_the_job(tmp_path: Path) -> None:
    chat = FakeChat()
    chat.ignore_ratio_clicks = True
    assert (await run_job(chat, _p(tmp_path), timing=FAST)).width == 270


async def test_ref_count_mismatch(tmp_path: Path, images: list[Path]) -> None:
    refs = [str(p) for p in images[:2]]
    with pytest.raises(RetryableError) as ei:
        await run_job(FakeChat([Scenario(refs_seen=1)]), _p(tmp_path, images=refs), timing=Timing(0.3, 1, 1, 0.2, 0.05))
    assert ei.value.kind == "refs_missing"
    chat = FakeChat()
    chat.refs = ["leftover"]  # ảnh cũ còn sót: không được vẽ với 3 ảnh
    with pytest.raises(RetryableError) as ei:
        await run_job(chat, _p(tmp_path, images=refs), timing=FAST)
    assert ei.value.kind == "refs_mismatch" and chat.prompts == []


async def test_lost_events_are_recovered_from_history(tmp_path: Path, image: Path) -> None:
    res = await run_job(FakeChat([Scenario(drop_events=True)]), _p(tmp_path, images=[str(image)]), timing=FAST)
    assert res.original


async def test_ignores_late_image_of_previous_job(tmp_path: Path) -> None:
    chat = FakeChat()
    chat.bot_says(fb.DONE, fb.DONE_BUTTONS, image=fb.png_bytes((90, 160), "OLD"))
    res = await run_job(chat, _p(tmp_path, "NEW"), timing=FAST)
    assert prompt_of(res.path) == "NEW"


async def test_check_status() -> None:
    info = await check_status(FakeChat(), timeout=1)
    assert info.active is True and info.expires_at == "03:38 26/01/2027"
    assert (await check_status(FakeChat(status="expired"), timeout=1)).active is False
    assert (await check_status(FakeChat(status="silent"), timeout=0.2)).active is None


def test_hours_left_vietnam_time() -> None:
    from datetime import datetime, timedelta, timezone

    now = datetime(2026, 10, 24, 18, 24, tzinfo=timezone(timedelta(hours=7))).timestamp()
    assert hours_left("18:24 25/10/2026", now=now) == 24.0
    assert hours_left("bad", now=now) is None and hours_left(None) is None


async def test_find_orphan_outcome() -> None:
    chat, t = FakeChat(), time.time()
    base = await chat.last_message_id()

    async def look(**kw) -> str:
        return (await find_orphan_outcome(chat, base, since=t, vanish=15, cancel_quiet=10, **kw))[0]

    assert await look(now=t + 5) == "pending"       # vừa gửi, bot chưa kịp trả lời
    assert await look(now=t + 16) == "ended"        # không có tin "Đang tạo ảnh" nào
    work = chat.bot_says(fb.WORKING)
    assert await look(now=t + 100) == "pending"     # còn đang vẽ
    assert await look(now=t + 100, cancel_at=t) == "pending"  # /huy mà tin vẫn còn → chưa dừng
    del chat.messages[work.id]
    assert await look(now=t + 5, cancel_at=t) == "pending" and await look(now=t + 11, cancel_at=t) == "ended"
    chat.bot_says(fb.RENDER_ERROR)
    assert await look(now=t + 1) == "ended"
    chat.bot_says(fb.DONE, fb.DONE_BUTTONS, image=b"x")
    assert await look(now=t + 1) == "image"


# ------------------------------------------------- người dùng nhắn tay cùng tài khoản
async def _by_hand(chat: FakeChat, prompt: str, work: float = 0.3) -> None:
    """Người dùng tự vẽ 1 ảnh trong app Telegram ngay trước khi tool chạy job."""
    await chat.send_text(fb.KEYBOARD[1])
    chat.sc = Scenario(work=work)
    await chat.send_text(prompt)
    await asyncio.sleep(0.05)


async def test_waits_for_an_image_requested_by_hand(tmp_path: Path) -> None:
    """Bot xếp hàng im lặng: không chờ thì ảnh của người dùng bị nhận nhầm thành ảnh của job."""
    chat = FakeChat()
    await _by_hand(chat, "by hand, exactly 9:16 x (1080x1920)")
    res = await run_job(chat, _p(tmp_path, "tool job"), timing=FAST)
    assert prompt_of(res.path) == "tool job"


async def test_prompt_by_hand_during_a_job_does_not_leak_into_the_next_job(tmp_path: Path) -> None:
    """Nhắn tay lúc tool đang vẽ: bot im lặng xếp hàng, chưa có tin "Đang tạo ảnh" nào khi job kế tiếp bắt đầu."""
    chat = FakeChat([Scenario(work=0.2), Scenario(step=0.0)])
    first = asyncio.ensure_future(run_job(chat, _p(tmp_path, "job one"), timing=FAST))
    while not chat.prompts:
        await asyncio.sleep(0.01)
    chat.sc = Scenario(work=0.2, step=0.15)  # bot chậm hiện "Đang tạo ảnh" cho ảnh nhắn tay
    await chat.send_text("by hand, exactly 9:16 x (1080x1920)")
    await first
    res = await run_job(chat, _p(tmp_path, "job two", name="b.png"), timing=FAST)
    assert prompt_of(res.path) == "job two"


async def test_unanswered_chat_message_only_costs_a_short_wait(tmp_path: Path) -> None:
    chat = FakeChat()
    await chat.send_text("hello bot")
    chat.messages[max(chat.messages)].text = "xin chào"
    started = time.monotonic()
    await run_job(chat, _p(tmp_path), timing=FAST)
    assert time.monotonic() - started < 2.5


async def test_refs_left_by_hand_are_cleared(tmp_path: Path, images: list[Path]) -> None:
    chat = FakeChat()
    await chat.send_text(fb.KEYBOARD[1])
    await chat.send_photos([str(images[0])])
    await asyncio.sleep(0.05)
    await run_job(chat, _p(tmp_path, "tool job"), timing=FAST)
    assert chat.prompts[-1][1] == 0


async def test_old_stuck_working_message_does_not_block(tmp_path: Path) -> None:
    chat = FakeChat()
    chat.bot_says(fb.WORKING).ts -= 3600
    started = time.monotonic()
    await run_job(chat, _p(tmp_path), timing=FAST)
    assert time.monotonic() - started < 2


async def test_endless_foreign_queue_requeues_the_job(tmp_path: Path) -> None:
    chat = FakeChat()
    chat.bot_says(fb.WORKING).ts += 3600
    with pytest.raises(BotRestarting) as ei:
        await run_job(chat, _p(tmp_path), timing=Timing(ui=1, image=0.3, poll=0.05))
    assert ei.value.kind == "busy" and not chat.prompts


# ------------------------------------------------- bot tưởng prompt là yêu cầu sửa ảnh
@pytest.mark.parametrize("prompt", ["a cat looks at them", "Do not add any text", "thêm một con mèo"])
async def test_edit_like_words_still_create_a_new_image(tmp_path: Path, prompt: str) -> None:
    res = await run_job(FakeChat(), _p(tmp_path, prompt), timing=FAST)
    assert prompt_of(res.path) == prompt


def test_create_prefix_only_without_refs() -> None:
    assert compose_prompt("a cat", "1:1", False).startswith(f"{CREATE_PREFIX}a cat")
    assert compose_prompt("replace the bag", "1:1", True).startswith("replace the bag")  # có ảnh ref: đúng là sửa


async def test_needs_image_reply_fails_fast(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fb, "wants_edit", lambda text: True)
    chat, state, started = FakeChat(), JobState(), time.monotonic()
    with pytest.raises(RetryableError) as ei:
        await run_job(chat, _p(tmp_path), timing=Timing(ui=5, image=5, poll=0.05), state=state)
    assert ei.value.kind == "edit_mode" and not state.orphaned and time.monotonic() - started < 2
    assert (await find_orphan_outcome(chat, state.render_baseline, since=time.time()))[0] == "ended"


# ------------------------------------------------- bot báo "phản hồi chậm": gửi lại bản ngắn
def test_shorten_keeps_the_scene_and_every_character() -> None:
    detail = ", with warm olive skin, deep brown eyes, long dark wavy hair and a very carefully described linen outfit"
    text = (f"A wedding dinner in a vineyard hall{detail}. Stage the confrontation: Luciana, a woman of 59{detail}. "
            f"Clara, her adult daughter{detail}. Marcelo, the groom{detail}. " + f"Guests watch{detail}. " * 20
            + "No captions or watermarks.")
    out = shorten_prompt(text)
    assert all(w in out for w in ("wedding dinner", "confrontation", "Luciana", "Clara", "Marcelo"))
    assert "linen outfit" not in out and out.endswith("No text, captions, logos or watermarks.") and len(out) < 700


def test_shorten_edge_cases() -> None:
    assert shorten_prompt("A short prompt, clearly fine.") == "A short prompt, clearly fine."
    assert 0 < len(shorten_prompt("word " * 800)) <= 650  # không có dấu câu nào
    assert 0 < len(shorten_prompt("x" * 3000)) <= 650
    assert "watermarks" not in shorten_prompt("A cat sits. " * 200)  # prompt không cấm chữ thì không tự thêm
