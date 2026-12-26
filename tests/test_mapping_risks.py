"""Chống gán nhầm ảnh khi bot vẫn vẽ job đã bị huỷ / timeout / app tắt giữa chừng, và ảnh ref còn sót."""
from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path

import pytest

from fake_bot import FakeChat, Scenario, prompt_of
from gpttele.bot_driver import JobParams, JobState, Timing, run_job
from gpttele.config import Settings
from gpttele.db import DB
from helpers import Factory, post, running, wait_account, wait_rendering, wait_status


@pytest.mark.parametrize("cancel_kills", [True, False])
async def test_cancelled_render_not_given_to_next_job(settings: Settings, tmp_path: Path, cancel_kills: bool) -> None:
    f = Factory({"acc1": [Scenario(work=0.8, cancel_kills=cancel_kills)]})
    async with running(settings, f) as (client, db):
        a = await post(client, "JOB-A", tmp_path / "a.png")
        await wait_rendering(lambda: f.chats.get("acc1"))
        await asyncio.sleep(0.1)
        assert (await client.delete(f"/image/jobs/{a}")).json() == {"status": "cancelled"}
        job_b = await wait_status(client, await post(client, "JOB-B", tmp_path / "b.png"))
        assert job_b["status"] == "succeeded" and prompt_of(tmp_path / "b.png") == "JOB-B"
        assert not (tmp_path / "a.png").exists() and db.get_account("acc1")["orphan_job"] is None
        assert "/huy" in f.chats["acc1"].texts


async def test_timeout_rescued_by_late_image(settings: Settings, tmp_path: Path) -> None:
    settings.image_timeout = 0.4  # /huy không dừng được render → dùng luôn ảnh về muộn cho chính job đó
    f = Factory({"acc1": [Scenario(work=1.0, cancel_kills=False, original="gone")]})
    async with running(settings, f) as (client, _):
        job = await wait_status(client, await post(client, "JOB-A", tmp_path / "a.png"))
        assert job["status"] == "succeeded" and prompt_of(tmp_path / "a.png") == "JOB-A"
        assert len(f.chats["acc1"].prompts) == 1  # không vẽ lại
        assert job["result"]["original"] is False  # /huy đã xoá file gốc → dùng bản nén


async def test_timeout_cancels_and_retries(settings: Settings, tmp_path: Path) -> None:
    settings.image_timeout = 0.5
    settings.orphan_grace = 60  # nếu không nhờ /huy thì sẽ phải chờ rất lâu
    f = Factory({"acc1": [Scenario(render="silent")]})
    async with running(settings, f) as (client, db):
        job = await wait_status(client, await post(client, "JOB-A", tmp_path / "a.png"))
        assert job["status"] == "succeeded" and job["attempts"] == 2
        assert db.get_account("acc1")["orphan_job"] is None


async def test_lost_render_released_after_grace(settings: Settings, tmp_path: Path) -> None:
    settings.max_attempts, settings.image_timeout, settings.orphan_grace = 1, 0.3, 0.8
    f = Factory({"acc1": [Scenario(render="silent", cancel_kills=False)]})  # tin "Đang tạo" kẹt lại mãi
    async with running(settings, f) as (client, db):
        a = await post(client, "JOB-A")
        assert (await wait_status(client, a))["error"]["kind"] == "timeout"
        for _ in range(100):
            if db.get_account("acc1")["orphan_job"] is None:
                return
            await asyncio.sleep(0.05)
        raise AssertionError("tài khoản kẹt mãi vì render dở")


async def test_error_while_still_rendering(settings: Settings, tmp_path: Path) -> None:
    # Bot báo lỗi nhưng tin "Đang tạo" còn đó và vẫn gửi ảnh: ảnh đó không được lọt sang job B.
    settings.max_attempts = 1
    f = Factory({"acc1": [Scenario(render="error_running", work=0.2, cancel_kills=False)]})
    async with running(settings, f) as (client, _):
        a, b = await post(client, "JOB-A"), await post(client, "JOB-B", tmp_path / "b.png")
        assert (await wait_status(client, a))["status"] == "failed"
        assert (await wait_status(client, b))["status"] == "succeeded" and prompt_of(tmp_path / "b.png") == "JOB-B"


async def test_restart_uses_late_image(settings: Settings, tmp_path: Path) -> None:
    chat = FakeChat([Scenario(work=1.0)])
    chat.keep_rendering = True
    async with running(settings, Factory(shared=chat)) as (client, _):
        a = await post(client, "JOB-A", tmp_path / "a.png")
        await wait_rendering(lambda: chat)
    assert DB(settings.db_path).get_account("acc1")["orphan_job"] == a
    async with running(settings, Factory(shared=chat)) as (client, _):
        assert (await wait_status(client, a))["status"] == "succeeded"
        assert prompt_of(tmp_path / "a.png") == "JOB-A" and len(chat.prompts) == 1


async def test_hard_kill_then_restart(settings: Settings, tmp_path: Path) -> None:
    # taskkill /F: DB còn job 'running' + dấu render dở, không có bước dọn dẹp nào.
    chat = FakeChat([Scenario(work=1.0)])
    chat.keep_rendering = True
    db = DB(settings.db_path)
    job = db.create_job(prompt="JOB-A", aspect="9:16", output_path=str(tmp_path / "a.png"))
    db.ensure_account("acc1")
    db.claim_job("acc1")
    state = JobState(on_render_start=lambda b: db.set_orphan("acc1", job["id"], b))
    t = asyncio.create_task(run_job(chat, JobParams("JOB-A", output_path=str(tmp_path / "x.png")),
                                    timing=Timing(2, 5, 1, 1, 0.1), state=state))
    await wait_rendering(lambda: chat)
    t.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await t
    db.close()
    async with running(settings, Factory(shared=chat)) as (client, _):
        assert (await wait_status(client, job["id"]))["status"] == "succeeded"
        assert prompt_of(tmp_path / "a.png") == "JOB-A" and len(chat.prompts) == 1


async def test_network_drop_while_downloading_keeps_the_image(settings: Settings, tmp_path: Path, monkeypatch) -> None:  # noqa: ANN001
    real, calls = FakeChat.download, []

    async def flaky(self, msg, path, progress=None):  # noqa: ANN001, ANN202
        calls.append(1)
        if len(calls) == 1:
            raise ConnectionResetError("rớt mạng")
        return await real(self, msg, path, progress)

    monkeypatch.setattr(FakeChat, "download", flaky)
    chat = FakeChat()
    async with running(settings, Factory(shared=chat)) as (client, _):
        job = await wait_status(client, await post(client, "JOB-A", tmp_path / "a.png"))
        assert job["status"] == "succeeded" and job["attempts"] <= 1 and len(chat.prompts) == 1  # tải lại, không vẽ lại


async def test_leftover_refs_never_reach_the_next_job(settings: Settings, images: list[Path], tmp_path: Path) -> None:
    chat = FakeChat()
    chat.refs = ["ảnh cũ do lần chạy trước để lại"]
    settings.ui_timeout = 0.5
    async with running(settings, Factory(shared=chat)) as (client, _):
        assert (await wait_status(client, await post(client, "chỉ prompt")))["status"] == "succeeded"
        chat.scenarios = [Scenario(refs_seen=1)]  # bot nhận thiếu ảnh: lượt lỗi để lại 1 ref
        job = await wait_status(client, await post(client, "có ref", imagePaths=[str(p) for p in images[:2]]))
        assert job["status"] == "succeeded" and job["attempts"] == 2
        assert [n for _, n in chat.prompts] == [0, 2]


async def test_queued_jobs_fail_fast_when_no_account_left(settings: Settings) -> None:
    f = Factory({"acc1": [Scenario(menu="expired")]})
    async with running(settings, f) as (client, _):
        await wait_account(client, "acc1", "active")
        for jid in [await post(client, f"p{i}") for i in range(3)]:
            assert (await wait_status(client, jid))["error"]["kind"] == "no_account_available"


async def test_policy_violation_retries_then_fails(settings: Settings) -> None:
    f = Factory({"acc1": [Scenario(render="policy"), Scenario(render="policy")]})
    async with running(settings, f) as (client, _):
        job = await wait_status(client, await post(client, "p"))
        assert (job["attempts"], job["error"]["kind"]) == (2, "content_policy")


async def test_restart_notice_waits_the_stated_time_without_losing_an_attempt(settings: Settings) -> None:
    settings.maintenance_cooldown = 1.0  # bot nói 30 giây; mức trần rút ngắn cho test
    chat = FakeChat([Scenario(render="restarting")])
    async with running(settings, Factory(shared=chat)) as (client, _):
        a = await post(client, "p")
        assert "khởi động lại" in (await wait_account(client, "acc1", "cooldown"))["reason"]
        job = await wait_status(client, a)
        assert (job["status"], job["attempts"]) == ("succeeded", 1)


async def test_stalled_telegram_call_never_hangs_the_job(settings: Settings, monkeypatch) -> None:  # noqa: ANN001
    async def hang(self, msg, path, progress=None):  # noqa: ANN001, ANN202
        await asyncio.sleep(3600)

    monkeypatch.setattr(FakeChat, "download", hang)
    settings.max_attempts, settings.ui_timeout, settings.image_timeout = 1, 0.3, 0.5
    settings.original_timeout, settings.job_overhead = 0.3, 0.5
    async with running(settings, Factory()) as (client, _):
        assert (await wait_status(client, await post(client, "p")))["error"]["kind"] == "timeout"


async def test_io_timeout_raises_stall(monkeypatch) -> None:  # noqa: ANN001
    from gpttele.chat import IO_TIMEOUT, TelegramStall, _io

    monkeypatch.setitem(IO_TIMEOUT, "read", 0.05)
    with pytest.raises(TelegramStall):
        await _io(asyncio.sleep(5), "read", "test")
