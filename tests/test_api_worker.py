from __future__ import annotations

import asyncio
import base64
from pathlib import Path

from PIL import Image

from fake_bot import FakeChat, Scenario, prompt_of
from gpttele.api import aspect_from_size, resolve_aspect
from gpttele.config import AccountConfig, Settings
from helpers import Factory, post, running, wait_account, wait_rendering, wait_status


async def test_health(settings: Settings) -> None:
    async with running(settings, Factory()) as (client, _):
        r = (await client.get("/health")).json()
        assert r["ok"] is True and r["app"] == "GPTTele" and r["features"] == ["image"]


async def test_prompt_only_job_end_to_end(settings: Settings, tmp_path: Path) -> None:
    out = tmp_path / "reelfb" / "p1.png"
    async with running(settings, Factory()) as (client, _):
        body = {"prompt": "a cat", "aspectRatio": "16:9", "outputPath": str(out), "clientRef": "r1", "duration": 9}
        r = (await client.post("/image/jobs", json=body)).json()
        assert r["status"] == "queued" and r["deduplicated"] is False
        job = await wait_status(client, r["jobId"])
        assert job["status"] == "succeeded", job
        res = job["result"]
        assert res["filePath"] == str(out) and res["bytes"] == out.stat().st_size and res["mimeType"] == "image/png"
        assert (res["width"], res["height"], res["original"]) == (480, 270, True)
        assert (job["accountLabel"], job["attempts"], job["progress"]) == ("acc1", 1, 1)
        again = (await client.post("/image/jobs", json=body)).json()
        assert again == {"jobId": r["jobId"], "status": "succeeded", "deduplicated": True}
        assert (await client.get("/image/stats")).json()["jobs"]["succeeded"] == 1


async def test_refs_by_path_and_base64(settings: Settings, images: list[Path], tmp_path: Path) -> None:
    f = Factory()
    b64 = ["data:image/png;base64," + base64.b64encode(p.read_bytes()).decode() for p in images[:2]]
    async with running(settings, f) as (client, _):
        a = await wait_status(client, await post(client, "A", imagePaths=[str(p) for p in images[:5]]))
        b = await wait_status(client, await post(client, "B", imagesBase64=b64, outputDir=str(tmp_path / "o"),
                                                 clientRef="s/1"))
        c = await wait_status(client, await post(client, "C", imagePath=str(images[0])))
        assert [j["status"] for j in (a, b, c)] == ["succeeded"] * 3
        assert [n for _, n in f.chats["acc1"].prompts] == [5, 2, 1]
        assert Path(b["result"]["filePath"]) == tmp_path / "o" / "s_1.png"
        assert all(Path(p).parent == settings.uploads_dir for p in b["input"]["imagePaths"])


async def test_validation_errors(settings: Settings, images: list[Path], tmp_path: Path) -> None:
    fake = tmp_path / "fake.png"
    fake.write_bytes(b"not an image")
    img = str(images[0])
    cases = [
        ({"imagePath": img}, "prompt"),
        ({"prompt": " / "}, "prompt"),
        ({"prompt": "x" * 32_001}, "prompt"),
        ({"prompt": "x", "imagePath": "relative.png"}, "imagePath"),
        ({"prompt": "x", "imagePath": str(fake)}, "imagePath"),
        ({"prompt": "x", "imageBase64": "aGVsbG8="}, "imageBase64"),
        ({"prompt": "x", "imagePaths": [str(p) for p in images]}, "imagePaths"),
        ({"prompt": "x", "imagePaths": [img], "imagePath": img}, "imagePaths"),
        ({"prompt": "x", "aspectRatio": "dọc"}, "aspectRatio"),
        ({"prompt": "x", "aspectRatio": "1:9"}, "aspectRatio"),
        ({"prompt": "x", "outputPath": "C:/a.mp4"}, "outputPath"),
        ({"prompt": "x", "outputPath": "a.png"}, "outputPath"),
        ({"prompt": "x", "priority": "cao"}, "priority"),
    ]
    async with running(settings, Factory()) as (client, _):
        for body, field in cases:
            r = await client.post("/image/jobs", json=body)
            assert r.status_code == 400 and r.json()["error"]["details"]["field"] == field, (field, r.text)
        assert (await client.post("/image/jobs", content=b"{")).status_code == 400
        assert (await client.get("/image/jobs/nope")).status_code == 404


def test_aspect_parsing() -> None:
    assert [aspect_from_size(*s) for s in ((1440, 2560), (2048, 2560), (1536, 2048), (941, 1672), (1024, 1024))] == \
        ["9:16", "4:5", "3:4", "9:16", "1:1"]
    assert resolve_aspect(" 4:5 ") == "4:5" and resolve_aspect("1080x1920") == "9:16"
    assert resolve_aspect("0:5") is None and resolve_aspect("100x900") is None


async def test_retry_then_success(settings: Settings) -> None:
    f = Factory({"acc1": [Scenario(render="error"), Scenario(size=(1536, 1024))]})  # lỗi, rồi sai tỷ lệ, rồi đúng
    async with running(settings, f) as (client, _):
        job = await wait_status(client, await post(client, "p"))
        assert job["status"] == "succeeded" and job["attempts"] == 3


async def test_fail_after_max_attempts_then_manual_retry(settings: Settings) -> None:
    f = Factory({"acc1": [Scenario(size=(1536, 1024))] * 3})
    async with running(settings, f) as (client, _):
        job = await wait_status(client, await post(client, "p"))
        assert job["status"] == "failed" and job["attempts"] == 3 and job["error"]["kind"] == "wrong_aspect"
        assert (await client.post(f"/image/jobs/{job['jobId']}/retry")).json() == {"status": "queued"}
        assert (await wait_status(client, job["jobId"], ("succeeded",)))["attempts"] == 1


async def test_maintenance_requeues_without_attempt(settings: Settings) -> None:
    f = Factory({"acc1": [Scenario(menu="maintenance")]})
    async with running(settings, f) as (client, _):
        job = await wait_status(client, await post(client, "p"))
        assert job["status"] == "succeeded" and job["attempts"] == 1
        assert f.chats["acc1"].texts.count("/status") >= 2  # hỏi lại /status sau khi hết nghỉ


async def test_expired_account_pauses_and_job_moves(settings: Settings) -> None:
    settings.accounts = [AccountConfig("acc1", "a"), AccountConfig("acc2", "b")]
    f = Factory({"acc1": [Scenario(menu="expired")], "acc2": [Scenario(work=0.4)]})
    async with running(settings, f) as (client, _):
        await wait_account(client, "acc1", "active")
        await wait_account(client, "acc2", "active")
        for jid in [await post(client, f"p{i}") for i in range(3)]:
            assert (await wait_status(client, jid))["status"] == "succeeded"
        assert "hết hạn" in (await wait_account(client, "acc1", "expired"))["reason"]
        assert (await client.post("/image/accounts/acc1/resume")).status_code == 200
        await wait_account(client, "acc1", "active")


async def test_no_usable_account(settings: Settings) -> None:
    async with running(settings, Factory(status="expired")) as (client, _):
        await wait_account(client, "acc1", "expired")
        r = await client.post("/image/jobs", json={"prompt": "p"})
        assert r.status_code == 409 and r.json()["error"]["details"]["why"] == "needs_human"
        v1 = await client.post("/v1/images/generations", json={"prompt": "p"})
        assert v1.status_code == 503 and v1.json()["error"]["code"] == "no_account_available"
    settings.accounts = []
    async with running(settings, Factory()) as (client, _):
        r = await client.post("/image/jobs", json={"prompt": "p"})
        assert r.status_code == 409 and r.json()["error"]["details"]["why"] == "no_account"


async def test_dead_session(settings: Settings) -> None:
    from gpttele.chat import AuthRequired

    async with running(settings, Factory(fail_connect=AuthRequired("login lại"))) as (client, _):
        assert "login" in (await wait_account(client, "acc1", "dead"))["reason"]


async def test_batch_runs_in_parallel_on_two_accounts(settings: Settings, tmp_path: Path) -> None:
    settings.accounts = [AccountConfig("acc1", "a"), AccountConfig("acc2", "b")]
    async with running(settings, Factory()) as (client, _):
        r = await client.post("/image/jobs/batch", json={
            "defaults": {"aspectRatio": "1:1"},
            "jobs": [{"prompt": f"p{i}", "outputPath": str(tmp_path / f"o{i}.png")} for i in range(6)]})
        jobs = [await wait_status(client, i, timeout=20) for i in r.json()["jobIds"]]
        assert {j["accountLabel"] for j in jobs} == {"acc1", "acc2"}
        for i, j in enumerate(jobs):  # mỗi file đúng prompt của job đó
            assert j["status"] == "succeeded" and prompt_of(j["result"]["filePath"]) == f"p{i}"
        bad = await client.post("/image/jobs/batch", json={"jobs": [{"prompt": "x"}, {}]})
        assert bad.status_code == 400 and bad.json()["error"]["details"]["index"] == 1
        assert len((await client.get("/image/jobs")).json()["jobs"]) == 6


async def test_priority_and_pinned_account(settings: Settings) -> None:
    settings.accounts = [AccountConfig("acc1", "a"), AccountConfig("acc2", "b")]
    async with running(settings, Factory()) as (client, _):
        assert (await wait_status(client, await post(client, "x", accountId="acc2")))["accountLabel"] == "acc2"
        # tên lạ → bỏ ghim, tự xoay
        assert (await wait_status(client, await post(client, "x", accountId="la")))["status"] == "succeeded"


async def test_api_key(settings: Settings) -> None:
    settings.api_key = "secret"
    async with running(settings, Factory()) as (client, _):
        assert (await client.get("/health")).status_code == 200
        for path in ("/image/accounts", "/v1/balance"):
            assert (await client.get(path)).status_code == 401
            assert (await client.get(path, headers={"Authorization": "Bearer secret"})).status_code == 200


async def test_unreadable_ref_fails_without_retry(settings: Settings, image: Path, monkeypatch) -> None:  # noqa: ANN001
    from gpttele.images import InvalidImage

    async def boom(self, paths):  # noqa: ANN001, ANN202
        raise InvalidImage("Không đọc được ảnh: x")

    monkeypatch.setattr(FakeChat, "send_photos", boom)
    async with running(settings, Factory()) as (client, _):
        job = await wait_status(client, await post(client, "p", imagePath=str(image)))
        assert (job["status"], job["attempts"], job["error"]["kind"]) == ("failed", 1, "invalid_input")


async def test_telethon_message_conversion_and_webp(tmp_path: Path) -> None:
    """Đối tượng Telethon thật: ảnh, file PNG, tin chữ có link xem trước; và đổi webp trước khi gửi."""
    from datetime import datetime, timezone

    from telethon.tl import types as T

    from gpttele.chat import _to_bot_message
    from gpttele.images import telegram_ready

    now = datetime.now(timezone.utc)
    photo = T.Photo(id=1, access_hash=1, file_reference=b"", date=now, sizes=[], dc_id=1)
    doc = T.Document(id=1, access_hash=1, file_reference=b"", date=now, mime_type="image/png", size=1, dc_id=1,
                     attributes=[])
    page = T.WebPage(id=1, url="https://t.me", display_url="t.me", hash=0, photo=photo)

    def conv(media):  # noqa: ANN001, ANN202
        m = _to_bot_message(T.Message(id=5, peer_id=T.PeerUser(1), date=now, message="hi", media=media))
        return m.has_image, m.is_document, m.text

    assert conv(T.MessageMediaPhoto(photo=photo)) == (True, False, "hi")
    assert conv(T.MessageMediaDocument(document=doc)) == (True, True, "hi")
    assert conv(T.MessageMediaWebPage(webpage=page)) == (False, False, "hi")
    assert conv(None) == (False, False, "hi")

    webp = tmp_path / "a.webp"
    Image.new("RGB", (50, 80), "red").save(webp)
    wrong = tmp_path / "b.png"  # đuôi png nhưng thật ra là webp
    wrong.write_bytes(webp.read_bytes())
    for p in (webp, wrong):
        buf = telegram_ready(str(p))
        assert buf.name == "ref.jpg" and Image.open(buf).format == "JPEG"
    png = tmp_path / "c.png"
    Image.new("RGB", (5, 5)).save(png)
    assert telegram_ready(str(png)) == str(png)


# ---------------------------------------------------------------- job bị bỏ, huỷ toàn bộ
async def test_abandoned_job_is_cancelled(settings: Settings, tmp_path: Path) -> None:
    settings.abandon_after = 1.5
    f = Factory({"acc1": [Scenario(render="silent")]})
    async with running(settings, f) as (client, db):
        jid = await post(client, "OLD", tmp_path / "old.png")
        await wait_rendering(lambda: f.chats.get("acc1"))
        await asyncio.sleep(2.0)  # không ai hỏi trạng thái
        job = db.get_job(jid)
        assert (job["status"], job["error_kind"]) == ("cancelled", "abandoned")
        await asyncio.sleep(0.3)
        assert f.chats["acc1"].texts.count("/huy") >= 2  # 1 lần dọn lúc khởi động, 1 lần dừng render


async def test_polled_job_is_kept(settings: Settings) -> None:
    settings.abandon_after = 0.5
    async with running(settings, Factory({"acc1": [Scenario(work=1.5)]})) as (client, _):
        assert (await wait_status(client, await post(client, "p")))["status"] == "succeeded"


async def test_cancel_all(settings: Settings, capsys) -> None:  # noqa: ANN001
    from gpttele.cli import _cancel_all

    f = Factory({"acc1": [Scenario(render="silent")]})
    async with running(settings, f) as (client, db):
        ids = [await post(client, f"p{i}") for i in range(3)]
        await wait_rendering(lambda: f.chats.get("acc1"))
        assert (await client.post("/image/jobs/cancel-all")).json() == {"cancelled": 3}
        assert all(db.get_job(i)["status"] == "cancelled" for i in ids)
        assert (await client.delete(f"/image/jobs/{ids[0]}")).status_code == 409
    settings.port = 1  # server tắt: CLI đánh dấu thẳng trong database
    db.create_job(prompt="x", aspect="1:1", output_path="C:/x.png")
    _cancel_all(settings)
    assert "1 job" in capsys.readouterr().out


# ---------------------------------------------------------------- lỗi liên tiếp
async def test_ui_failures_back_off(settings: Settings) -> None:
    settings.ui_timeout = 0.2
    settings.ui_fail_cooldown = 0.6
    settings.maintenance_cooldown = 10.0
    f = Factory({"acc1": [Scenario(menu="silent") for _ in range(40)]})
    async with running(settings, f) as (client, db):
        for i in range(5):
            await post(client, f"j{i}")
        assert "Lỗi giao diện bot 1 lần" in (await wait_account(client, "acc1", "cooldown"))["reason"]
        await asyncio.sleep(1.8)
        assert f.chats["acc1"].texts.count("🖼️ Tạo Ảnh") <= 6  # mỗi lượt nhắn tối đa 2 lần
        assert "2 lần liên tiếp" in db.get_account("acc1")["reason"]


async def test_one_refused_prompt_does_not_stop_the_queue_but_an_outage_does(settings: Settings) -> None:
    settings.ui_fail_cooldown = 0.5
    settings.maintenance_cooldown = 20.0
    f = Factory({"acc1": [Scenario(render="error")] * 40})
    async with running(settings, f) as (client, db):
        first = await post(client, "bị từ chối")
        rest = [await post(client, f"p{i}") for i in range(5)]
        assert (await wait_status(client, first))["attempts"] == 3  # 2 lượt đầu thử lại ngay
        assert "bot báo khi vẽ 3 lần" in (await wait_account(client, "acc1", "cooldown"))["reason"]
        await asyncio.sleep(1.5)
        # Bot hỏng kéo dài: nghỉ 0,5s → 1s → 2s..., hàng đợi không bị đốt hết.
        assert len(f.chats["acc1"].prompts) <= 6
        assert sum(db.get_job(i)["status"] == "failed" for i in rest) <= 1


async def test_success_resets_error_counters(settings: Settings) -> None:
    settings.ui_fail_cooldown = 30.0  # nếu bị áp nhầm, job sau không kịp chạy
    f = Factory({"acc1": [Scenario(render="error"), Scenario(render="error"), Scenario()] * 2})
    async with running(settings, f) as (client, _):
        for p in ("a", "b"):
            assert (await wait_status(client, await post(client, p)))["attempts"] == 3


async def test_slow_prompt_is_shortened_from_the_second_attempt(settings: Settings) -> None:
    """Bot kẹt đúng 120 giây với một số prompt; gửi lại y nguyên thì thường kẹt tiếp."""
    settings.ui_fail_cooldown = 30.0  # lỗi này là do prompt, tài khoản không phải nghỉ
    prompt = "A tense dinner, a woman in red. " + "Candles glow softly. " * 100
    # Lỗi khác xen giữa không được làm tool quay lại bản dài.
    f = Factory({"acc1": [Scenario(render="slow"), Scenario(size=(1536, 1024)), Scenario()]})
    async with running(settings, f) as (client, _):
        job = await wait_status(client, await post(client, prompt))
        assert job["status"] == "succeeded" and job["attempts"] == 3
        sent = [p for p, _ in f.chats["acc1"].prompts]
        assert len(sent[0]) > 2000 and len(sent[1]) < 900 and sent[1] == sent[2]
        assert all("A tense dinner" in p and "Output image must be exactly" in p for p in sent)


async def test_other_errors_resend_the_same_prompt(settings: Settings) -> None:
    f = Factory({"acc1": [Scenario(render="error"), Scenario()]})
    async with running(settings, f) as (client, _):
        await wait_status(client, await post(client, "A cat sits. " * 200))
        sent = [p for p, _ in f.chats["acc1"].prompts]
        assert len(sent) == 2 and sent[0] == sent[1]
