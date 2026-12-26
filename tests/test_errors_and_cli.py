from __future__ import annotations

from pathlib import Path

import pytest

import gpttele.cli as cli
from fake_bot import FakeChat
from gpttele.config import Settings, load_accounts
from gpttele.db import DB
from helpers import Factory, post, running, wait_account, wait_status


def _raise_once(monkeypatch: pytest.MonkeyPatch, exc: Exception, times: int = 1) -> None:
    real, calls = FakeChat.send_text, []

    async def send(self, text: str) -> int:  # noqa: ANN001
        if not text.startswith("/") and "Tạo Ảnh" not in text and len(calls) < times:
            calls.append(1)
            raise exc
        return await real(self, text)

    monkeypatch.setattr(FakeChat, "send_text", send)


async def test_floodwait_rests_and_keeps_the_attempt(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    from telethon.errors import FloodWaitError

    exc = FloodWaitError(request=None, capture=0)
    exc.seconds = -4  # +5 giây dự phòng của worker → nghỉ 1 giây
    _raise_once(monkeypatch, exc)
    async with running(settings, Factory()) as (client, _):
        a = await post(client, "p")
        assert "FloodWait" in (await wait_account(client, "acc1", "cooldown"))["reason"]
        job = await wait_status(client, a)
        assert (job["status"], job["attempts"]) == ("succeeded", 1)


async def test_telegram_input_error_fails_without_retry(settings: Settings, image: Path,
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    from telethon.errors import PhotoInvalidDimensionsError

    async def boom(self, paths):  # noqa: ANN001, ANN202
        raise PhotoInvalidDimensionsError(request=None)

    monkeypatch.setattr(FakeChat, "send_photos", boom)
    async with running(settings, Factory()) as (client, _):
        job = await wait_status(client, await post(client, "p", imagePath=str(image)))
        assert (job["status"], job["attempts"], job["error"]["kind"]) == ("failed", 1, "invalid_input")


async def test_session_revoked_marks_account_dead(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    from telethon.errors import AuthKeyDuplicatedError

    _raise_once(monkeypatch, AuthKeyDuplicatedError(request=None))
    async with running(settings, Factory()) as (client, _):
        a = await post(client, "p")
        await wait_account(client, "acc1", "dead")
        assert (await wait_status(client, a))["error"]["kind"] == "no_account_available"


async def test_pause_and_resume(settings: Settings) -> None:
    async with running(settings, Factory()) as (client, _):
        await wait_account(client, "acc1", "active")
        assert (await client.post("/image/accounts/acc1/pause")).status_code == 200
        await wait_account(client, "acc1", "paused")
        assert (await client.post("/image/jobs", json={"prompt": "p"})).status_code == 409
        assert (await client.post("/image/accounts/acc1/resume")).status_code == 200
        assert (await wait_status(client, await post(client, "p")))["status"] == "succeeded"
        assert (await client.post("/image/accounts/la/pause")).status_code == 404


async def test_very_long_prompt_is_sent_as_one_message(settings: Settings) -> None:
    f = Factory()
    async with running(settings, f) as (client, _):
        job = await wait_status(client, await post(client, "SCENE: forest at dawn. " * 600))
        assert job["status"] == "succeeded" and len(f.chats["acc1"].prompts) == 1


def test_cli_commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """Đi qua main() như các file .bat: lệnh nào mất nhánh xử lý thì lộ ra ở đây."""
    settings = Settings(root=tmp_path, api_id=1, api_hash="x", port=1)
    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    db = DB(settings.db_path)
    db.ensure_account("acc1")
    job = db.create_job(prompt="x", aspect="1:1", output_path=str(tmp_path / "x.png"))
    cli.main(["cancel-all"])
    assert db.get_job(job["id"])["status"] == "cancelled"
    cli.main(["pause", "acc1"])
    assert db.get_account("acc1")["status"] == "paused"
    cli.main(["resume", "acc1"])
    assert db.get_account("acc1")["status"] == "connecting"
    cli.main(["status"])
    assert "acc1" in capsys.readouterr().out
    db.close()

    from telethon.crypto import AuthKey
    from telethon.sessions import StringSession

    s = StringSession()
    s.set_dc(2, "149.154.167.51", 443)
    s.auth_key = AuthKey(b"\x01" * 256)
    cli.main(["import-session", "acc9", s.save(), "--proxy", "socks5://u:p@h:1080"])
    acc = load_accounts(tmp_path / "accounts.yaml")
    assert [(a.name, a.proxy) for a in acc] == [("acc9", "socks5://u:p@h:1080")]
    for bad in (["try", "acc1", "x", "--aspect", "dọc"], ["try", "acc1", "x", "--out", "a.gif"],
                ["try", "acc1", "x", "--image", *"123456"]):
        with pytest.raises(SystemExit):
            cli.main(bad)
