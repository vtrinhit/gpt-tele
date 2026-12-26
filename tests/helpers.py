from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator, Optional

import httpx

from fake_bot import FakeChat, Scenario
from gpttele.app import build_app
from gpttele.config import AccountConfig, Settings
from gpttele.db import DB


class Factory:
    def __init__(self, scenarios: Optional[dict[str, list[Scenario]]] = None, status: str = "active",
                 fail_connect: Optional[Exception] = None, shared: Optional[FakeChat] = None):
        self.shared = shared  # dùng chung 1 chat qua nhiều lần khởi động app (mô phỏng lịch sử Telegram)
        self.scenarios = scenarios or {}
        self.status = status
        self.fail_connect = fail_connect
        self.chats: dict[str, FakeChat] = {}

    async def __call__(self, account: AccountConfig) -> FakeChat:
        if self.fail_connect:
            raise self.fail_connect
        chat = self.shared or FakeChat(self.scenarios.get(account.name), status=self.status, name=account.name)
        self.chats[account.name] = chat
        return chat


async def nodelay() -> None:
    return None


@asynccontextmanager
async def running(settings: Settings, factory: Factory) -> AsyncIterator[tuple[httpx.AsyncClient, DB]]:
    db = DB(settings.db_path)
    app = build_app(settings, db=db, chat_factory=factory, delay=nodelay)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                     timeout=30) as client:
            yield client, db


async def post(client: httpx.AsyncClient, prompt: str, out: Optional[Path] = None, **extra) -> str:  # noqa: ANN003
    body = {"prompt": prompt, **({"outputPath": str(out)} if out else {}), **extra}
    r = await client.post("/image/jobs", json=body)
    assert r.status_code == 202, r.text
    return r.json()["jobId"]


async def _until(fn, what: str, timeout: float):  # noqa: ANN001, ANN202
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        ok, value = await fn()
        if ok:
            return value
        await asyncio.sleep(0.02)
    raise AssertionError(f"chờ {what} quá {timeout}s: {value}")


async def wait_status(client: httpx.AsyncClient, job_id: str, statuses: tuple[str, ...] = ("succeeded", "failed"),
                      timeout: float = 10.0) -> dict:
    async def look():  # noqa: ANN202
        job = (await client.get(f"/image/jobs/{job_id}")).json()
        return job["status"] in statuses, job

    return await _until(look, f"{job_id} -> {statuses}", timeout)


async def wait_rendering(chat_of, n: int = 1, timeout: float = 5.0) -> None:  # noqa: ANN001
    """Chờ tới khi bot giả đã nhận `n` prompt."""
    async def look():  # noqa: ANN202
        chat = chat_of()
        got = len(chat.prompts) if chat else 0
        return got >= n, got

    await _until(look, f"{n} prompt", timeout)


async def wait_account(client: httpx.AsyncClient, name: str, status: str, timeout: float = 5.0) -> dict:
    async def look():  # noqa: ANN202
        accs = {a["id"]: a for a in (await client.get("/image/accounts")).json()["accounts"]}
        return accs.get(name, {}).get("status") == status, accs.get(name)

    return await _until(look, f"{name} -> {status}", timeout)
