"""Worker: 1 tài khoản Telegram = 1 vòng lặp asyncio = 1 job tại một thời điểm."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Awaitable, Callable, Optional

from pathlib import Path

from gpttele.bot_driver import (
    AccountExpired,
    BotMaintenance,
    DriverError,
    JobParams,
    JobResult,
    JobState,
    PolicyViolation,
    RetryableError,
    Timing,
    check_status,
    fetch_result,
    find_orphan_outcome,
    hours_left,
    human_delay,
    run_job,
    send_cancel,
    shorten_prompt,
    wait_idle,
)
from gpttele import disk
from gpttele.chat import AuthRequired, BotChat
from gpttele.config import AccountConfig, Settings
from gpttele.disk import is_disk_full
from gpttele.images import InvalidImage
from gpttele.db import DB, USABLE_STATUSES, job_images, now_iso, parse_iso

log = logging.getLogger("gpttele.worker")

ChatFactory = Callable[[AccountConfig], Awaitable[BotChat]]

# Trạng thái tài khoản người dùng phải tự xử lý (resume / login lại).
STOPPED_STATUSES = ("expired", "dead", "paused", "disabled")


def _telethon_errors() -> tuple[tuple[type, ...], tuple[type, ...]]:
    """(lỗi session chết, lỗi FloodWait). Import lười để test không cần Telethon."""
    try:
        from telethon import errors as e

        dead = tuple(
            getattr(e, n) for n in (
                "AuthKeyUnregisteredError", "AuthKeyDuplicatedError", "SessionRevokedError",
                "SessionExpiredError", "UserDeactivatedError", "UserDeactivatedBanError",
                "AuthKeyInvalidError", "PhoneNumberBannedError",
            ) if hasattr(e, n)
        )
        flood = tuple(getattr(e, n) for n in ("FloodWaitError", "FloodPremiumWaitError", "SlowModeWaitError")
                      if hasattr(e, n))
        return dead, flood
    except ImportError:  # pragma: no cover
        return (), ()


DEAD_ERRORS, FLOOD_ERRORS = _telethon_errors()


def _input_errors() -> tuple[type, ...]:
    """Lỗi do chính ảnh / prompt: thử lại cũng vô ích → fail ngay."""
    try:
        from telethon import errors as e

        names = ("MediaCaptionTooLongError", "MessageTooLongError", "PhotoInvalidDimensionsError",
                 "PhotoExtInvalidError", "PhotoSaveFileInvalidError", "ImageProcessFailedError",
                 "MediaInvalidError", "PhotoInvalidError", "MediaEmptyError", "FilePartsInvalidError")
        return tuple(getattr(e, n) for n in names if hasattr(e, n))
    except ImportError:  # pragma: no cover
        return ()


INPUT_ERRORS = _input_errors()
NETWORK_ERRORS: tuple[type, ...] = (ConnectionError, OSError, asyncio.IncompleteReadError)


class AccountWorker:
    def __init__(self, account: AccountConfig, settings: Settings, db: DB, chat_factory: ChatFactory,
                 delay: Optional[Callable[[], Awaitable[None]]] = None):
        self.account = account
        self.name = account.name
        self.settings = settings
        self.db = db
        self.chat_factory = chat_factory
        self.delay = delay or (lambda: human_delay(*settings.action_delay))
        self.chat: Optional[BotChat] = None
        self.task: Optional[asyncio.Task] = None
        self.job_task: Optional[asyncio.Task] = None
        self.current_job: Optional[str] = None
        self._next_health = 0.0
        self._stopping = False
        self._disk_warned_at = 0.0
        self._ui_failures = 0  # lỗi liên tiếp trước khi bot render (xem _failure_cooldown)
        self._bot_errors = 0   # số lần liên tiếp bot báo lỗi khi vẽ
        # Bot có thể còn giữ ảnh ref của job dở (app vừa bật, hoặc job trước lỗi) → /huy trước job kế tiếp.
        self._dirty = True

    # --------------------------------------------------------------- state
    def _set(self, status: str, reason: Optional[str] = None, cooldown: float = 0.0, **extra) -> None:
        until = time.time() + cooldown if cooldown else None
        self.db.set_account(self.name, status=status, reason=reason, cooldown_until=until, **extra)
        if status not in ("active", "connecting"):
            log.warning("[%s] -> %s%s", self.name, status, f": {reason}" if reason else "")

    def _cooldown(self, seconds: float, reason: str) -> None:
        self._set("cooldown", reason, cooldown=max(1.0, seconds))

    async def _drop_chat(self) -> None:
        if self.chat is not None:
            try:
                await self.chat.close()
            except Exception:
                pass
            self.chat = None

    # ---------------------------------------------------------------- loop
    def start(self) -> None:
        self.db.ensure_account(self.name)
        if not self.account.enabled:
            self._set("disabled", "enabled: false trong accounts.yaml")
        else:
            acc = self.db.get_account(self.name) or {}
            if acc.get("status") != "paused":
                # Khởi động lại app: kiểm tra lại từ đầu (có thể vừa gia hạn hoặc login lại).
                self._set("connecting")
        self.task = asyncio.create_task(self.run(), name=f"worker-{self.name}")

    async def stop(self) -> None:
        self._stopping = True
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except (asyncio.CancelledError, Exception):
                pass
        await self._drop_chat()

    def cancel_job(self, job_id: str) -> bool:
        if self.current_job == job_id and self.job_task and not self.job_task.done():
            self.job_task.cancel()
            return True
        return False

    async def run(self) -> None:
        while not self._stopping:
            try:
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # không bao giờ để worker chết
                if is_disk_full(exc):
                    # Database/log không ghi được: không đụng DB nữa (sẽ lại lỗi), chờ người dọn ổ.
                    self._log_disk_full(f"Ổ đĩa đầy, không ghi được dữ liệu: {exc}")
                    await asyncio.sleep(30)
                    continue
                log.exception("[%s] lỗi không mong đợi trong vòng lặp: %s", self.name, exc)
                await self._drop_chat()
                try:
                    self._cooldown(self.settings.network_cooldown, f"Lỗi: {exc}")
                except Exception:
                    pass
                await asyncio.sleep(1)

    def _log_disk_full(self, message: str) -> None:
        # Tối đa 1 dòng / 5 phút để không làm đầy thêm ổ bằng log.
        now = time.time()
        if now - self._disk_warned_at >= 300:
            self._disk_warned_at = now
            log.error("[%s] %s", self.name, message)

    def _data_disk_ok(self) -> bool:
        free = disk.free_mb(self.settings.data_dir)
        if free is not None and free < self.settings.min_free_data_mb:
            self._log_disk_full(f"Ổ chứa {self.settings.data_dir} chỉ còn {free:.0f} MB — tạm dừng nhận job "
                                f"tới khi dọn ổ")
            return False
        return True

    async def _tick(self) -> None:
        acc = self.db.get_account(self.name) or {}
        status = acc.get("status")
        if status in STOPPED_STATUSES:
            if status in ("dead", "disabled"):
                await self._drop_chat()
            await asyncio.sleep(2)
            return
        until = acc.get("cooldown_until") or 0
        if status == "cooldown" and until > time.time():
            await asyncio.sleep(min(2.0, until - time.time()))
            return

        if self.chat is None:
            if not await self._connect():
                return
            self._next_health = 0.0  # vừa kết nối → kiểm tra /status ngay

        if status in ("cooldown", "connecting"):
            # Hết nghỉ (thường do bảo trì) hoặc vừa resume → hỏi /status trước khi nhận job.
            self._next_health = 0.0

        if time.time() >= self._next_health:
            if not await self._health_check():
                return

        if acc.get("orphan_job") and not await self._resolve_orphan(acc):
            # Bot còn đang render job trước: chưa gửi job mới, kẻo ảnh về muộn bị gán nhầm.
            await asyncio.sleep(self.settings.orphan_poll)
            return

        if not self._data_disk_ok():
            await asyncio.sleep(30)
            return

        job = self.db.claim_job(self.name)
        if not job:
            await asyncio.sleep(self.settings.idle_poll)
            return
        try:
            # Kiểm tra trước khi nhắn bot: ổ chứa outputPath đầy thì fail ngay, không tốn lượt render của bot.
            disk.check_free(Path(job["output_path"]).parent, self.settings.min_free_mb)
        except disk.DiskFullError as exc:
            self.db.finish_failed(job["id"], kind=exc.kind, message=str(exc))
            log.error("[%s] %s không chạy: %s", self.name, job["id"], exc)
            return
        await self._run_one(job)

    async def _resolve_orphan(self, acc: dict) -> bool:
        """True = render dở đã có kết quả (hoặc quá hạn chờ), tài khoản nhận job mới được."""
        assert self.chat is not None
        job_id, baseline = acc["orphan_job"], int(acc["orphan_baseline"] or 0)
        outcome, image = await find_orphan_outcome(
            self.chat, baseline, since=float(acc.get("orphan_since") or 0), cancel_at=acc.get("orphan_cancel_at"),
            cancel_quiet=self.settings.cancel_quiet, vanish=self.settings.vanish_grace)
        if outcome == "image" and image is not None:
            job = self.db.get_job(job_id)
            if job and self.db.claim_specific(job_id, self.name):
                # Job vẫn đang chờ thử lại → dùng luôn ảnh về muộn, không phải vẽ lại.
                try:
                    res = await fetch_result(self.chat, image, Path(job["output_path"]), job["aspect"], self._timing())
                    self._finish(job_id, res)
                    log.info("[%s] %s nhận ảnh về muộn: %s (%d KB)", self.name, job_id, res.path, res.bytes // 1024)
                except asyncio.CancelledError:
                    self.db.requeue(job_id, refund_attempt=True)  # app đang tắt: giữ dấu, lần sau tải lại
                    raise
                except Exception as exc:
                    if is_disk_full(exc):
                        self.db.finish_failed(job_id, kind="disk_full", message=f"Ổ đĩa đầy khi tải ảnh: {exc}")
                        log.error("[%s] %s ổ đĩa đầy khi tải ảnh về muộn: %s", self.name, job_id, exc)
                    elif isinstance(exc, RetryableError):
                        self.db.requeue(job_id, refund_attempt=False, kind=exc.kind, message=str(exc))
                        log.warning("[%s] %s ảnh về muộn không đạt, xếp lại: %s", self.name, job_id, exc)
                    else:
                        self.db.requeue(job_id, refund_attempt=True, kind="network",
                                        message=f"Tải ảnh muộn lỗi: {exc}")
                        log.warning("[%s] %s tải ảnh về muộn lỗi, xếp lại: %s", self.name, job_id, exc)
            else:
                log.info("[%s] bỏ ảnh về muộn của %s (job đã %s)", self.name, job_id,
                         job["status"] if job else "không còn")
            self.db.clear_orphan(self.name)
            return True
        if outcome == "ended":
            log.info("[%s] render dở của %s đã kết thúc%s", self.name, job_id,
                     " (đã /huy)" if acc.get("orphan_cancel_at") else " không có ảnh")
            self.db.clear_orphan(self.name)
            return True
        waited = time.time() - float(acc.get("orphan_since") or 0)
        if waited >= self.settings.orphan_grace:
            log.warning("[%s] chờ ảnh về muộn của %s quá %ds, bỏ qua", self.name, job_id, int(waited))
            self.db.clear_orphan(self.name)
            return True
        return False

    async def _connect(self) -> bool:
        self.db.set_account(self.name, status="connecting", reason="Đang kết nối Telegram")
        try:
            self.chat = await self.chat_factory(self.account)
        except AuthRequired as exc:
            self._set("dead", str(exc))
            return False
        except DEAD_ERRORS as exc:
            self._set("dead", f"Session chết: {type(exc).__name__}")
            return False
        except FLOOD_ERRORS as exc:
            self._cooldown(getattr(exc, "seconds", 60) + 5, f"FloodWait khi kết nối: {exc}")
            return False
        except Exception as exc:
            self._cooldown(self.settings.network_cooldown, f"Không kết nối được: {exc}")
            return False
        me = getattr(self.chat, "me", None)
        if me:
            try:
                self.db.set_account(self.name, telegram_user=await me())
            except Exception:
                pass
        log.info("[%s] đã kết nối", self.name)
        return True

    async def _health_check(self) -> bool:
        """Gửi /status. False = tài khoản không nhận job lúc này."""
        assert self.chat is not None
        try:
            info = await check_status(self.chat, timeout=30)
        except FLOOD_ERRORS as exc:
            self._cooldown(getattr(exc, "seconds", 60) + 5, f"FloodWait: {exc}")
            return False
        except DEAD_ERRORS as exc:
            self._set("dead", f"Session chết: {type(exc).__name__}")
            return False
        except NETWORK_ERRORS as exc:
            await self._drop_chat()
            self._cooldown(self.settings.network_cooldown, f"Mất kết nối: {exc}")
            return False
        self.db.set_account(self.name, last_check=now_iso(), expires_at=info.expires_at or None)
        if info.active is False:
            self._set("expired", f"Bot báo hết hạn: {info.text[:200]}")
            return False
        if info.active is None:
            # Bot không trả lời (bảo trì?) → nghỉ rồi hỏi lại.
            self._cooldown(self.settings.maintenance_cooldown / 2, f"/status không trả lời: {info.text[:120]}")
            return False
        self._set("active", None)
        left = hours_left(info.expires_at)
        if left is not None and left < 24:
            log.warning("[%s] gói của bot còn %.1f giờ (hết hạn %s) — nhớ gia hạn", self.name, left, info.expires_at)
        self._next_health = time.time() + self.settings.health_interval
        return True

    # ----------------------------------------------------------------- job
    def _timing(self) -> Timing:
        s = self.settings
        return Timing(ui=s.ui_timeout, image=s.image_timeout, original=s.original_timeout, vanish=s.vanish_grace,
                      poll=s.poll_interval)

    def _finish(self, job_id: str, res: JobResult) -> bool:
        return self.db.finish_success(job_id, result_bytes=res.bytes, width=res.width, height=res.height,
                                      original=res.original)

    async def _clear_leftovers(self) -> None:
        """/huy để bot bỏ ảnh ref / yêu cầu còn sót, kẻo chúng dính vào job sắp chạy."""
        assert self.chat is not None
        if not await send_cancel(self.chat, timeout=min(15.0, self.settings.ui_timeout)):
            log.warning("[%s] bot không xác nhận /huy, vẫn chạy job tiếp theo", self.name)
        self._dirty = False

    async def _run_one(self, job: dict) -> None:
        assert self.chat is not None
        job_id = job["id"]
        log.info("[%s] %s bắt đầu (lượt %d): %s", self.name, job_id, job["attempts"], job["prompt"][:60])
        prompt = job["prompt"]
        if job["slow"]:
            prompt = shorten_prompt(prompt)  # gửi lại y nguyên thì bot thường lại kẹt đủ 120 giây
            log.info("[%s] %s bot từng phản hồi chậm với prompt này, gửi bản rút gọn (%d → %d ký tự)", self.name, job_id,
                     len(job["prompt"]), len(prompt))
        params = JobParams(prompt=prompt, aspect=job["aspect"], output_path=job["output_path"],
                           images=job_images(job))

        def on_stage(stage: str, progress: float) -> None:
            self.db.set_progress(job_id, stage, progress)

        # Dấu render dở ghi vào DB trước khi nhắn prompt: app bị kill (06.stop.bat, đóng cửa sổ, mất điện)
        # thì lần chạy sau vẫn biết phải chờ ảnh về muộn của job này.
        state = JobState(on_render_start=lambda baseline: self.db.set_orphan(self.name, job_id, baseline))
        send_cancel_cmd = False  # job bị huỷ / timeout khi bot đang render → /huy cho đỡ mất thời gian
        self.current_job = job_id

        async def work() -> JobResult:
            assert self.chat is not None
            if self._dirty:
                await wait_idle(self.chat, self._timing())  # /huy sẽ giết ảnh người dùng đang tự vẽ
                await self._clear_leftovers()
            self._dirty = True  # tới khi job này xong trọn vẹn
            return await run_job(self.chat, params, timing=self._timing(), on_stage=on_stage, delay=self.delay,
                                 state=state)

        self.job_task = asyncio.create_task(work())
        try:
            try:
                # Hạn chót tổng: dù lệnh nào bị kẹt, job luôn kết thúc để ReelFB nhận được kết quả.
                # wait_for tự huỷ job_task khi quá hạn.
                result = await asyncio.wait_for(self.job_task, timeout=self._job_deadline())
            except asyncio.TimeoutError:
                raise RetryableError(f"Job vượt hạn chót {int(self._job_deadline())}s", kind="timeout") from None
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                # App đang tắt: trả job về hàng đợi; giữ render để lần sau nhận ảnh về muộn (không /huy).
                self.db.requeue(job_id, refund_attempt=True)
                if state.orphaned:
                    self.db.set_orphan(self.name, job_id, state.render_baseline)  # type: ignore[arg-type]
                raise
            log.info("[%s] %s đã huỷ", self.name, job_id)
            send_cancel_cmd = True
            return
        except Exception as exc:
            self._handle_failure(job, exc)
            if isinstance(exc, RetryableError):
                self._failure_cooldown(job_id, exc, before_render=state.render_baseline is None)
            if isinstance(exc, NETWORK_ERRORS) and not is_disk_full(exc):
                await self._drop_chat()
            elif isinstance(exc, RetryableError):
                # Timeout hoặc bot báo lỗi khi đã nhắn prompt: render có thể vẫn chạy → /huy rồi mới tạo lại.
                send_cancel_cmd = True
            return
        finally:
            self.current_job = None
            self.job_task = None
            task = asyncio.current_task()
            if state.render_baseline is not None and state.render_ended:
                self.db.clear_orphan(self.name)  # bot đã trả ảnh hoặc bỏ render: không còn gì về muộn
            if state.orphaned and not (task is not None and task.cancelling()):
                # Bot có thể vẫn đang render job này → không gửi job mới cho tới khi render đó kết thúc.
                self.db.set_orphan(self.name, job_id, state.render_baseline)  # type: ignore[arg-type]
                if send_cancel_cmd and self.chat is not None:
                    await self._cancel_render(job_id)
                else:
                    log.info("[%s] %s dừng khi bot đang render, chờ ảnh về muộn trước khi nhận job mới",
                             self.name, job_id)

        self._ui_failures = self._bot_errors = 0
        self._dirty = False
        if self._finish(job_id, result):
            log.info("[%s] %s xong: %s (%dx%d, %d KB%s)", self.name, job_id, result.path, result.width, result.height,
                     result.bytes // 1024, "" if result.original else ", bản nén")
        else:
            log.info("[%s] %s xong nhưng job đã bị huỷ, bỏ kết quả", self.name, job_id)

    def _failure_cooldown(self, job_id: str, exc: RetryableError, before_render: bool) -> None:
        """Lỗi liên tiếp → tài khoản nghỉ (tăng dần) thay vì nhắn bot dồn dập và làm fail cả hàng đợi.

        - Trước khi bot vẽ (không thấy bảng Tạo Ảnh, không nhận ảnh ref): thường do bot đổi giao diện → nghỉ ngay.
        - Bot báo "Không thể xử lý yêu cầu lúc này": chỉ nghỉ khi đủ max_attempts lần liên tiếp. Một prompt bị từ chối
          vẫn được thử lại nhanh, còn bot hỏng cả buổi thì hàng đợi không bị đốt hết.
        """
        if before_render:
            self._ui_failures += 1
            n, what = self._ui_failures, "giao diện bot"
        elif exc.kind == "bot_error":
            self._bot_errors += 1
            n, what = self._bot_errors - self.settings.max_attempts + 1, "bot báo khi vẽ"
        else:
            return
        acc = self.db.get_account(self.name) or {}
        if n < 1 or acc.get("status") != "active":
            return  # chưa đủ số lần, hoặc _handle_failure đã chuyển sang trạng thái khác (hết hạn, dead...)
        seconds = min(self.settings.ui_fail_cooldown * 2 ** min(n - 1, 20), self.settings.maintenance_cooldown)
        total = self._ui_failures if before_render else self._bot_errors
        log.warning("[%s] %s lỗi %s %d lần liên tiếp, nghỉ %ds trước job tiếp theo", self.name, job_id, what, total,
                    int(seconds))
        self._cooldown(seconds, f"Lỗi {what} {total} lần liên tiếp: {exc}")

    def _job_deadline(self) -> float:
        s = self.settings
        # các lần chờ UI + chờ ảnh + file gốc + upload/download/bấm nút (có hạn riêng trong chat.py) + biên an toàn.
        return s.ui_timeout * 4 + s.image_timeout + s.original_timeout + s.job_overhead

    async def _cancel_render(self, job_id: str) -> None:
        assert self.chat is not None
        try:
            confirmed = await send_cancel(self.chat, timeout=15)
        except Exception as exc:  # /huy là tối ưu, lỗi thì vẫn còn cơ chế chờ ảnh về muộn
            log.warning("[%s] gửi /huy lỗi: %s", self.name, exc)
            return
        if confirmed:
            self._dirty = False
            self.db.set_account(self.name, orphan_cancel_at=time.time())
            log.info("[%s] %s đã /huy", self.name, job_id)
        else:
            log.warning("[%s] %s gửi /huy nhưng bot không xác nhận, chờ ảnh về muộn", self.name, job_id)

    def _handle_failure(self, job: dict, exc: BaseException) -> None:
        job_id = job["id"]
        msg = str(exc) or type(exc).__name__
        if is_disk_full(exc):
            # Trước đây lỗi này rơi vào nhánh "mạng" → thử lại vô hạn, bot render mãi. Giờ fail ngay.
            self.db.finish_failed(job_id, kind="disk_full", message=f"Ổ đĩa đầy: {msg}")
            log.error("[%s] %s ổ đĩa đầy, không thử lại: %s", self.name, job_id, msg)
        elif isinstance(exc, AccountExpired):
            self.db.requeue(job_id, refund_attempt=True, kind=exc.kind, message=msg)
            self._set("expired", msg)
        elif isinstance(exc, PolicyViolation):
            # Render đã dừng hẳn: không /huy, không chờ ảnh về muộn → tạo lại ngay hoặc fail luôn.
            if int(job["attempts"]) >= min(self.settings.policy_attempts, self.settings.max_attempts):
                self.db.finish_failed(job_id, kind=exc.kind, message=msg)
                log.error("[%s] %s bot từ chối nội dung sau %d lượt: %s", self.name, job_id, job["attempts"], msg)
            else:
                self.db.requeue(job_id, refund_attempt=False, kind=exc.kind, message=msg)
                log.warning("[%s] %s bot từ chối nội dung lượt %d, tạo lại ngay", self.name, job_id, job["attempts"])
        elif isinstance(exc, BotMaintenance):
            self.db.requeue(job_id, refund_attempt=True, kind=exc.kind, message=msg)
            # BotRestarting: bot báo rõ số giây cần chờ (vd 30s), không phải nghỉ cả maintenance_cooldown.
            wait = getattr(exc, "retry_after", None)
            self._cooldown(min(wait, self.settings.maintenance_cooldown) if wait else self.settings.maintenance_cooldown,
                           msg)
        elif DEAD_ERRORS and isinstance(exc, DEAD_ERRORS) or isinstance(exc, AuthRequired):
            self.db.requeue(job_id, refund_attempt=True, kind="auth_required", message=msg)
            self._set("dead", f"Session chết: {type(exc).__name__}")
        elif FLOOD_ERRORS and isinstance(exc, FLOOD_ERRORS):
            seconds = int(getattr(exc, "seconds", 60) or 60)
            self.db.requeue(job_id, refund_attempt=True, kind="rate_limited", message=msg)
            self._cooldown(seconds + 5, f"FloodWait {seconds}s")
        elif INPUT_ERRORS and isinstance(exc, INPUT_ERRORS):
            self.db.finish_failed(job_id, kind="invalid_input", message=f"Telegram từ chối ảnh/prompt: {msg}")
            log.error("[%s] %s Telegram từ chối ảnh/prompt, không thử lại: %s", self.name, job_id, msg)
        elif isinstance(exc, InvalidImage):
            self.db.finish_failed(job_id, kind="invalid_input", message=msg)
            log.error("[%s] %s ảnh ref không dùng được, không thử lại: %s", self.name, job_id, msg)
        elif isinstance(exc, (FileNotFoundError, IsADirectoryError, PermissionError)):
            self.db.finish_failed(job_id, kind="invalid_input", message=f"Không đọc/ghi được file: {msg}")
        elif isinstance(exc, NETWORK_ERRORS):
            self.db.requeue(job_id, refund_attempt=True, kind="network", message=msg)
            self._cooldown(self.settings.network_cooldown, f"Mất kết nối: {msg}")
        else:
            kind = exc.kind if isinstance(exc, DriverError) else "unknown"
            if kind == "bot_slow":
                self.db.mark_slow(job_id)
            if not isinstance(exc, RetryableError):
                log.exception("[%s] %s lỗi không lường trước", self.name, job_id, exc_info=exc)
            if int(job["attempts"]) >= self.settings.max_attempts:
                self.db.finish_failed(job_id, kind=kind, message=msg)
                log.error("[%s] %s thất bại sau %d lượt: %s", self.name, job_id, job["attempts"], msg)
            else:
                self.db.requeue(job_id, refund_attempt=False, kind=kind, message=msg)
                log.warning("[%s] %s lỗi lượt %d, xếp lại: %s", self.name, job_id, job["attempts"], msg)


class Manager:
    """Giữ các worker, trả lời câu hỏi 'còn tài khoản nào chạy được không'."""

    def __init__(self, settings: Settings, db: DB, chat_factory: ChatFactory,
                 delay: Optional[Callable[[], Awaitable[None]]] = None):
        self.settings = settings
        self.db = db
        self.chat_factory = chat_factory
        self.delay = delay
        self.workers: dict[str, AccountWorker] = {}

    async def start(self) -> None:
        self.started_at = time.time()
        n = self.db.reset_running()
        if n:
            log.info("Đưa %d job chạy dở về hàng đợi (job nào ReelFB không còn hỏi tới sẽ tự huỷ sau %ds)",
                     n, int(self.settings.abandon_after))
        for job in self.db.active_jobs():
            if job["sync"]:  # /v1/images/*: kết nối HTTP đã mất cùng lần chạy trước, không còn ai nhận ảnh
                self.db.cancel(job["id"], kind="abandoned", message="GPTTele khởi động lại, client đã mất kết nối")
        names = {a.name for a in self.settings.accounts}
        for row in self.db.list_accounts():
            if row["name"] not in names:
                self.db.set_account(row["name"], status="disabled", reason="Không còn trong accounts.yaml")
        for acc in self.settings.accounts:
            w = AccountWorker(acc, self.settings, self.db, self.chat_factory, self.delay)
            self.workers[acc.name] = w
            w.start()
        log.info("Khởi động %d worker: %s", len(self.workers), ", ".join(self.workers) or "(chưa có tài khoản)")
        self._fail_task = asyncio.create_task(self._fail_unrunnable_loop(), name="fail-unrunnable")

    async def stop(self) -> None:
        task = getattr(self, "_fail_task", None)
        if task:
            task.cancel()
        await asyncio.gather(*(w.stop() for w in self.workers.values()), return_exceptions=True)

    def fail_unrunnable(self) -> int:
        """Job đang chờ mà không tài khoản nào chạy được (hết hạn / dead / tạm dừng / tắt) → fail ngay,
        giống MultiKit, để ReelFB không phải chờ tới hết timeout."""
        failed = 0
        for job in self.db.list_jobs(status="queued", limit=500):
            if self.usable_accounts(job["pinned_account"]):
                continue
            states = ", ".join(f"{r['name']}={r['status']}" for r in self.db.list_accounts()
                               if r["name"] in self.workers) or "chưa có tài khoản"
            if self.db.finish_failed(job["id"], kind="no_account_available",
                                     message=f"Không tài khoản nào chạy được ({states})"):
                failed += 1
        if failed:
            log.warning("Fail %d job đang chờ: không còn tài khoản dùng được", failed)
        return failed

    async def _fail_unrunnable_loop(self) -> None:
        while True:
            await asyncio.sleep(self.settings.no_account_fail_check)
            try:
                self.fail_unrunnable()
                self.cancel_abandoned()
            except Exception as exc:  # pragma: no cover
                if not is_disk_full(exc):  # ổ đầy: worker đã báo, đừng spam log mỗi 10s
                    log.exception("fail_unrunnable lỗi: %s", exc)

    def usable_accounts(self, pinned: Optional[str] = None) -> list[str]:
        out = []
        for row in self.db.list_accounts():
            if row["name"] not in self.workers:
                continue
            if pinned and row["name"] != pinned:
                continue
            if row["status"] in USABLE_STATUSES:
                out.append(row["name"])
        return out

    def cancel(self, job_id: str, kind: str = "cancelled", message: str = "Đã huỷ") -> bool:
        if not self.db.cancel(job_id, kind=kind, message=message):
            return False
        for w in self.workers.values():
            w.cancel_job(job_id)  # job đang chạy → huỷ task → worker gửi /huy cho bot
        return True

    def cancel_all(self) -> int:
        n = sum(1 for job in self.db.active_jobs()
                if self.cancel(job["id"], message="Huỷ toàn bộ hàng đợi (cancel-all)"))
        if n:
            log.warning("Huỷ toàn bộ: %d job", n)
        return n

    def cancel_abandoned(self, now: Optional[float] = None) -> int:
        """Huỷ job không còn client nào hỏi trạng thái (vd ReelFB đã bỏ cuộc lúc GPTTele chết).

        Mốc tính = lần hỏi gần nhất, hoặc lúc tạo job, hoặc lúc GPTTele khởi động (lấy mốc muộn nhất),
        để client kịp hỏi lại sau khi GPTTele vừa bật lại.
        """
        limit = self.settings.abandon_after
        if limit <= 0:
            return 0
        now = now if now is not None else time.time()
        started = getattr(self, "started_at", now)
        n = 0
        for job in self.db.active_jobs():
            created = parse_iso(job["created_at"]).timestamp()
            last_seen = max(job.get("last_polled_at") or 0, created, started)
            if now - last_seen < limit:
                continue
            idle = int(now - last_seen)
            if self.cancel(job["id"], kind="abandoned",
                           message=f"Không còn ai theo dõi job này ({idle}s không được hỏi trạng thái), tự huỷ"):
                n += 1
                log.warning("Huỷ %s: %ds không ai hỏi trạng thái (client đã bỏ job)", job["id"], idle)
        return n

    def resume(self, name: str) -> bool:
        if name not in self.workers or not self.workers[name].account.enabled:
            return False
        self.db.set_account(name, status="connecting", reason="Resume thủ công", cooldown_until=None)
        self.workers[name]._next_health = 0.0
        return True

    def pause(self, name: str) -> bool:
        if name not in self.workers:
            return False
        self.db.set_account(name, status="paused", reason="Tạm dừng thủ công", cooldown_until=None)
        return True
