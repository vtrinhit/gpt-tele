"""/v1/images/*: hợp đồng kiểu OpenAI, rồi chạy bằng ImageService THẬT của ReelFB Studio."""
from __future__ import annotations

import asyncio
import base64
import importlib
import socket
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
import uvicorn

from fake_bot import Scenario, prompt_of
from gpttele.bot_driver import CREATE_PREFIX
from gpttele.app import build_app
from gpttele.config import Settings
from gpttele.db import DB
from helpers import Factory, nodelay, running, wait_rendering

REELFB = Path(r"D:\MMO\ReelFB_Studio")


def _leftovers(settings: Settings) -> list[Path]:
    return [f for d in (settings.uploads_dir, settings.outputs_dir) if d.exists() for f in d.rglob("*") if f.is_file()]


async def test_generations_and_edits(settings: Settings, images: list[Path]) -> None:
    f = Factory()
    async with running(settings, f) as (client, _):
        r = await client.post("/v1/images/generations", json={"model": "gpt-image-2", "prompt": "a cat", "n": 1,
                                                              "size": "1440x2560", "quality": "medium"})
        assert r.status_code == 200, r.text
        assert prompt_of(base64.b64decode(r.json()["data"][0]["b64_json"])) == "a cat"
        assert r.json()["size"] == "270x480" and "9:16" in f.chats["acc1"].prompts[0][0]
        files = [("image[]", (p.name, p.read_bytes(), "image/png")) for p in images[:2]]
        r = await client.post("/v1/images/edits", data={"prompt": "edit", "size": "1024x1024", "n": "1"}, files=files)
        assert r.status_code == 200 and f.chats["acc1"].prompts[1][1] == 2
        assert _leftovers(settings) == []  # ảnh trả qua HTTP, không để lại trên đĩa
        assert (await client.get("/v1/balance")).json()["unlimited"] is True
        assert (await client.get("/v1/models")).json()["data"][0]["id"] == "gpt-image-2"


async def test_errors(settings: Settings, images: list[Path]) -> None:
    settings.max_attempts = 1
    f = Factory({"acc1": [Scenario(render="error")]})
    async with running(settings, f) as (client, _):
        async def gen(**kw) -> tuple[int, str]:  # noqa: ANN003
            r = await client.post("/v1/images/generations", json={"prompt": "x", **kw})
            return r.status_code, r.json()["error"]["code"]

        r = await client.post("/v1/images/generations", json={"prompt": "x"})
        assert r.status_code == 502 and "Không thể xử lý yêu cầu" in r.json()["error"]["message"]
        assert await gen(size="abc") == (400, "invalid_size")
        assert await gen(n=2) == (400, "invalid_input")
        assert await gen(prompt="") == (400, "invalid_input")
        assert await gen(output_format="gif") == (400, "invalid_input")
        png = images[0].read_bytes()
        for files in ([], [("image", ("a.png", b"junk", "image/png"))], [("image[]", ("a.png", png))] * 6,
                      [("image", ("a.png", png)), ("mask", ("m.png", png))]):
            r = await client.post("/v1/images/edits", data={"prompt": "x"}, files=files or None)
            assert r.status_code == 400, r.text


async def test_sync_timeout_cancels_the_job(settings: Settings) -> None:
    settings.sync_timeout = 0.6
    async with running(settings, Factory({"acc1": [Scenario(render="silent")]})) as (client, db):
        r = await client.post("/v1/images/generations", json={"prompt": "x"})
        assert r.status_code == 504 and db.list_jobs()[0]["status"] == "cancelled"


async def test_sync_job_from_a_previous_run_is_dropped(settings: Settings) -> None:
    db = DB(settings.db_path)
    old = db.create_job(prompt="x", aspect="1:1", output_path="C:/x.png", sync=True)
    kept = db.create_job(prompt="y", aspect="1:1", output_path=str(settings.root / "y.png"))
    async with running(settings, Factory()) as (_, db2):
        assert db2.get_job(old["id"])["error_kind"] == "abandoned"
        assert db2.get_job(kept["id"])["status"] in ("queued", "running", "succeeded")


@asynccontextmanager
async def _server(settings: Settings, factory: Factory):  # noqa: ANN202
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    db = DB(settings.db_path)
    server = uvicorn.Server(uvicorn.Config(build_app(settings, db=db, chat_factory=factory, delay=nodelay),
                                           host="127.0.0.1", port=port, log_level="warning"))
    task = asyncio.create_task(server.serve())
    try:
        while not server.started:
            await asyncio.sleep(0.02)
        yield f"http://127.0.0.1:{port}", db
    finally:
        server.should_exit = True
        await task


async def test_client_disconnect_cancels_the_job(settings: Settings) -> None:
    f = Factory({"acc1": [Scenario(render="silent")]})
    async with _server(settings, f) as (base, db):
        async with httpx.AsyncClient(timeout=30) as client:
            t = asyncio.create_task(client.post(f"{base}/v1/images/generations", json={"prompt": "x"}))
            await wait_rendering(lambda: f.chats.get("acc1"))
            t.cancel()
        for _ in range(100):
            job = db.list_jobs()[0]
            if job["status"] == "cancelled":
                break
            await asyncio.sleep(0.05)
        assert (job["status"], job["error_kind"]) == ("cancelled", "abandoned")


@pytest.mark.skipif(not (REELFB / "backend" / "services" / "step2_image.py").exists(),
                    reason="Không có ReelFB Studio trên máy này")
@pytest.mark.parametrize("suffix", ["", "/v1", "/v1/"])  # README hướng dẫn điền dạng có /v1
async def test_reelfb_image_service(settings: Settings, image: Path, tmp_path: Path, suffix: str) -> None:
    sys.path.insert(0, str(REELFB))
    try:
        step2 = importlib.import_module("backend.services.step2_image")
    except ImportError as exc:
        pytest.skip(f"Thiếu thư viện của ReelFB: {exc}")
    finally:
        sys.path.remove(str(REELFB))
    f = Factory()
    async with _server(settings, f) as (base, _):
        base += suffix
        svc = step2.ImageService(provider="gpt2store", api_key="bat-ky", base_url=base, aspect="9:16", resolution="2K")
        a, b = tmp_path / "a.png", tmp_path / "b.png"
        await svc.generate_single_image("scene one", a)
        await svc.generate_single_image("scene two", b, str(image))
        assert a.stat().st_size > 1024 and b.stat().st_size > 1024
        assert [(p.split("\n")[0], n) for p, n in f.chats["acc1"].prompts] == [(f"{CREATE_PREFIX}scene one", 0), ("scene two", 1)]
        assert (await step2.ImageService.check_gpti2_balance("bat-ky", base))["unlimited"] is True
