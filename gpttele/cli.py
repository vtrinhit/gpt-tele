"""Dòng lệnh: python -m gpttele <lệnh>."""
from __future__ import annotations

import argparse
import asyncio
import sys
import time
from pathlib import Path

from gpttele import __version__
from gpttele.config import (
    MAX_IMAGES,
    AccountConfig,
    Settings,
    load_settings,
    parse_proxy,
    save_account,
)


def _need_api(settings: Settings) -> None:
    if not settings.api_id or not settings.api_hash:
        print("Thiếu TG_API_ID / TG_API_HASH trong file .env (lấy tại https://my.telegram.org).")
        print(f"Copy {settings.root / '.env.example'} thành .env rồi điền vào.")
        raise SystemExit(2)


async def _login(settings: Settings, name: str, proxy: str | None, phone: str | None) -> None:
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    _need_api(settings)
    client = TelegramClient(StringSession(), settings.api_id, settings.api_hash, proxy=parse_proxy(proxy),
                            device_model="GPTTele", system_version="Windows", app_version="1.0")
    print(f"Đăng nhập tài khoản '{name}'. Telegram sẽ gửi mã vào app Telegram của bạn.")
    await client.start(
        phone=(lambda: phone) if phone else (lambda: input("Số điện thoại (dạng +84...): ").strip()),
        code_callback=lambda: input("Mã xác nhận Telegram: ").strip(),
        password=lambda: input("Mật khẩu 2FA (nếu có): "),
    )
    me = await client.get_me()
    session = client.session.save()
    try:
        await client.send_message(settings.bot, "/status")
    except Exception as exc:
        print(f"Cảnh báo: không nhắn được cho @{settings.bot}: {exc}")
    await client.disconnect()
    save_account(settings.accounts_file, AccountConfig(name=name, session=session, proxy=proxy, enabled=True))
    print(f"Đã lưu '{name}' = {me.first_name or ''} (id {me.id}) vào {settings.accounts_file}")
    print("QUAN TRỌNG: Telegram sẽ hỏi trên điện thoại / máy khác: có người vừa đăng nhập từ 'GPTTele', phải bạn không?")
    print("Bấm 'Yes, it's me' (Đúng, là tôi). Bấm 'No' là tài khoản bị đăng xuất khỏi GPTTele ngay.")
    print("Nếu server đang chạy, khởi động lại để nạp tài khoản mới.")


def _import_session(settings: Settings, name: str, session: str, proxy: str | None) -> None:
    save_account(settings.accounts_file, AccountConfig(name=name, session=session.strip(), proxy=proxy))
    print(f"Đã lưu '{name}' vào {settings.accounts_file}. Khởi động lại server để nạp.")


def _status(settings: Settings) -> None:
    from gpttele.db import DB

    if not settings.db_path.exists():
        print("Chưa có dữ liệu (server chưa chạy lần nào).")
        return
    db = DB(settings.db_path)
    print(f"GPTTele {__version__} — {settings.db_path}")
    print("\nTài khoản:")
    accounts = db.list_accounts()
    if not accounts:
        print("  (chưa có)")
    for a in accounts:
        cd = ""
        if a["status"] == "cooldown" and a["cooldown_until"]:
            cd = f" còn {max(0, int(a['cooldown_until'] - time.time()))}s"
        from gpttele.bot_driver import hours_left

        left = hours_left(a["expires_at"])
        left_txt = f" (còn {left:.0f}h)" if left is not None else ""
        warn = "  ⚠ SẮP HẾT HẠN" if left is not None and left < 24 else ""
        print(f"  {a['name']:<12} {a['status']:<10}{cd}  xong {a['jobs_done']:>5}  hạn {a['expires_at'] or '?'}"
              f"{left_txt}{warn}  {a['telegram_user'] or ''}")
        if a.get("orphan_job"):
            print(f"               đang chờ ảnh về muộn của {a['orphan_job']}")
        if a["reason"] and a["status"] != "active":
            print(f"               lý do: {a['reason']}")
    s = db.stats()
    print("\nJob:", ", ".join(f"{k}={v}" for k, v in s["jobs"].items()))
    l24 = s["last24h"]
    rate = f"{l24['successRate'] * 100:.1f}%" if l24["successRate"] is not None else "-"
    avg = f"{l24['avgJobMs'] / 1000:.0f}s" if l24["avgJobMs"] else "-"
    print(f"24h: xong {l24['succeeded']}, lỗi {l24['failed']}, tỉ lệ {rate}, trung bình {avg}/job")
    from gpttele.api import disk_report

    print("\nỔ đĩa:")
    for d in disk_report(settings, db):
        free = f"{d['freeMb'] / 1024:.1f} GB trống" if d["freeMb"] is not None else "không đọc được"
        warn = "  ⚠ SẮP ĐẦY" if d["low"] else ""
        print(f"  {d['drive']:<6} {free}{warn}")


def _cancel_all(settings: Settings) -> None:
    """Huỷ mọi job đang chờ / đang chạy. Server đang chạy → gọi API (job đang vẽ được /huy đúng cách)."""
    import json
    import urllib.error
    import urllib.request

    req = urllib.request.Request(f"http://{settings.host}:{settings.port}/image/jobs/cancel-all", method="POST",
                                 data=b"{}", headers={"Content-Type": "application/json"})
    if settings.api_key:
        req.add_header("Authorization", f"Bearer {settings.api_key}")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            n = json.loads(resp.read().decode("utf-8")).get("cancelled", 0)
        print(f"Đã huỷ {n} job (qua server đang chạy).")
        return
    except (urllib.error.URLError, OSError):
        pass
    from gpttele.db import DB

    if not settings.db_path.exists():
        print("Chưa có dữ liệu, không có job nào.")
        return
    db = DB(settings.db_path)
    n = sum(1 for j in db.active_jobs() if db.cancel(j["id"], message="Huỷ toàn bộ hàng đợi (cancel-all)"))
    print(f"Server đang tắt: đã đánh dấu huỷ {n} job trong database.")


def _set_account(settings: Settings, name: str, status: str) -> None:
    from gpttele.db import DB

    db = DB(settings.db_path)
    if not db.get_account(name):
        print(f"Không có tài khoản '{name}' (server đã chạy với tài khoản này chưa?)")
        raise SystemExit(1)
    db.set_account(name, status=status, reason="CLI", cooldown_until=None)
    print(f"{name} -> {status}")


async def _try(settings: Settings, name: str, prompt: str, images: list[str], aspect: str, out: str | None) -> None:
    from gpttele.app import _port_free, setup_logging
    from gpttele.bot_driver import JobParams, Timing, check_status, human_delay, run_job, send_cancel
    from gpttele.chat import TelethonChat

    _need_api(settings)
    acc = next((a for a in settings.accounts if a.name == name), None)
    if not acc:
        print(f"Không có '{name}' trong accounts.yaml")
        raise SystemExit(1)
    if not _port_free(settings.host, settings.port):
        print(f"Server GPTTele đang chạy (cổng {settings.port}). Chạy 06.stop.bat trước: "
              "1 session Telegram không được dùng ở 2 nơi cùng lúc.")
        raise SystemExit(3)
    setup_logging(settings)
    out_path = (Path(out) if out else settings.outputs_dir / f"try_{int(time.time())}.png").resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    chat = await TelethonChat.connect(session=acc.session, api_id=settings.api_id, api_hash=settings.api_hash,
                                      bot=settings.bot, proxy=parse_proxy(acc.proxy))
    try:
        print("Tài khoản:", await chat.me())
        info = await check_status(chat)
        print(f"/status: active={info.active} hết hạn={info.expires_at}")
        await send_cancel(chat)  # bỏ ảnh ref còn sót
        t0 = time.time()
        last = [""]

        def on_stage(stage: str, p: float) -> None:
            key = f"{stage} {int(p * 10)}"
            if key != last[0]:
                last[0] = key
                print(f"  {time.time() - t0:6.1f}s  {stage:<9} {p * 100:5.1f}%")

        result = await run_job(
            chat,
            JobParams(prompt=prompt, aspect=aspect, output_path=str(out_path),
                      images=[str(Path(x).resolve()) for x in images]),
            timing=Timing(ui=settings.ui_timeout, image=settings.image_timeout, original=settings.original_timeout,
                          vanish=settings.vanish_grace, poll=settings.poll_interval),
            on_stage=on_stage, delay=lambda: human_delay(*settings.action_delay),
        )
        print(f"XONG sau {time.time() - t0:.0f}s: {result.path} ({result.width}x{result.height}, "
              f"{result.bytes // 1024} KB, {'file gốc' if result.original else 'BẢN NÉN'})")
    finally:
        await chat.close()


def main(argv: list[str] | None = None) -> None:
    # Console Windows mặc định cp1252 → in tiếng Việt bị lỗi.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass
    parser = argparse.ArgumentParser(prog="python -m gpttele",
                                     description="GPTTele — tạo ảnh hàng loạt qua @GPTKian_bot")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("login", help="Đăng nhập 1 tài khoản Telegram (1 lần), lưu session vào accounts.yaml")
    p.add_argument("name")
    p.add_argument("--proxy", help="socks5://user:pass@host:port")
    p.add_argument("--phone")

    p = sub.add_parser("import-session", help="Thêm tài khoản từ session string Telethon có sẵn")
    p.add_argument("name")
    p.add_argument("session")
    p.add_argument("--proxy")

    p = sub.add_parser("serve", help="Chạy API + worker")
    p.add_argument("--port", type=int)

    sub.add_parser("status", help="Xem tài khoản và thống kê job")

    sub.add_parser("cancel-all", help="Huỷ mọi job đang chờ / đang chạy")

    for cmd, desc in (("pause", "Tạm dừng 1 tài khoản"), ("resume", "Chạy lại tài khoản (sau khi gia hạn)")):
        p = sub.add_parser(cmd, help=desc)
        p.add_argument("name")

    p = sub.add_parser("try", help="Tạo thử 1 ảnh trực tiếp (không qua server)")
    p.add_argument("name")
    p.add_argument("prompt")
    p.add_argument("--image", nargs="+", default=[], help=f"1–{MAX_IMAGES} ảnh tham chiếu")
    p.add_argument("--aspect", default=None, help="vd 9:16, 16:9, 1:1, 4:5 (mặc định theo .env)")
    p.add_argument("--out", help="file .png / .jpg / .webp")

    args = parser.parse_args(argv)
    settings = load_settings()

    if args.cmd == "login":
        asyncio.run(_login(settings, args.name, args.proxy, args.phone))
    elif args.cmd == "import-session":
        _import_session(settings, args.name, args.session, args.proxy)
    elif args.cmd == "serve":
        from gpttele.app import serve

        if args.port:
            settings.port = args.port
        serve(settings)
    elif args.cmd == "status":
        _status(settings)
    elif args.cmd == "pause":
        _set_account(settings, args.name, "paused")
    elif args.cmd == "resume":
        _set_account(settings, args.name, "connecting")
    elif args.cmd == "cancel-all":
        _cancel_all(settings)
    elif args.cmd == "try":
        from gpttele.api import resolve_aspect
        from gpttele.images import FORMATS

        aspect = resolve_aspect(args.aspect or settings.default_aspect)
        if len(args.image) > MAX_IMAGES:
            parser.error(f"tối đa {MAX_IMAGES} ảnh")
        if aspect is None:
            parser.error(f"tỷ lệ không hợp lệ: {args.aspect}")
        if args.out and Path(args.out).suffix.lower() not in FORMATS:
            parser.error(f"--out phải kết thúc bằng {', '.join(FORMATS)}")
        asyncio.run(_try(settings, args.name, args.prompt, args.image, aspect, args.out))
