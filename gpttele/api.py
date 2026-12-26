"""HTTP API.

- `/image/jobs...`: hàng đợi, cùng hình dạng với `/grok/jobs` của GrokTele / MultiKit.
- `/v1/images/...`: kiểu OpenAI, giữ kết nối tới khi có ảnh. ReelFB Studio dùng provider GPT2Store, chỉ đổi URL.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import logging
import math
import re
import time
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException

from gpttele import __version__
from gpttele.config import ASPECTS, MAX_IMAGES, Settings
from gpttele import disk
from gpttele.bot_driver import hours_left
from gpttele.images import FORMATS, MIME, InvalidImage, aspect_ok, parse_aspect, probe
from gpttele.db import DB, TERMINAL, USABLE_STATUSES, job_images, new_id
from gpttele.worker import Manager

log = logging.getLogger("gpttele.api")

MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_PROMPT = 32_000  # bot_driver tự cắt còn 4000 ký tự khi gửi qua Telegram


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, details: Optional[dict] = None):
        super().__init__(message)
        self.status, self.code, self.message, self.details = status, code, message, details or {}


def _err(status: int, code: str, message: str, details: Optional[dict] = None) -> JSONResponse:
    body: dict[str, Any] = {"code": code, "message": message}
    if details:
        body["details"] = details
    return JSONResponse({"error": body}, status_code=status)


_HTTP_CODES = {400: "invalid_input", 401: "unauthorized", 403: "forbidden_origin", 404: "not_found",
               405: "invalid_input", 409: "conflict", 413: "payload_too_large", 503: "unavailable",
               507: "insufficient_storage"}


def disk_report(settings: Settings, db: DB) -> list[dict]:
    """Dung lượng trống của ổ chứa data/ và các ổ chứa file kết quả gần đây."""
    paths = [settings.data_dir] + [Path(j["output_path"]).parent for j in db.list_jobs(limit=50)]
    seen: dict[str, dict] = {}
    for p in paths:
        drive = disk.drive_of(p)
        if drive in seen:
            continue
        free = disk.free_mb(p)
        seen[drive] = {"drive": drive, "freeMb": round(free) if free is not None else None,
                       "low": free is not None and free < settings.min_free_mb * 2}
    return list(seen.values())


# ------------------------------------------------------------- serialization
def job_to_api(job: dict) -> dict:
    result = None
    if job["status"] == "succeeded":
        result = {
            "filePath": job["output_path"],
            "bytes": job["result_bytes"],
            "mimeType": MIME.get(Path(job["output_path"]).suffix.lower(), "image/png"),
            "width": job["result_width"],
            "height": job["result_height"],
            "original": bool(job["result_original"]),  # False = bản Telegram nén (không lấy được file gốc)
        }
    error = None
    if job["status"] in ("failed", "cancelled") and job["error_kind"]:
        error = {"kind": job["error_kind"], "message": job["error_message"] or ""}
    elif job["status"] in ("queued", "running") and job["error_kind"]:
        # Lỗi của lượt trước, job đang được thử lại.
        error = None
    return {
        "jobId": job["id"],
        "status": job["status"],
        "stage": job["stage"],
        "progress": round(float(job["progress"] or 0), 3),
        "attempts": job["attempts"],
        "accountId": job["account"],
        "accountLabel": job["account"],
        "clientRef": job["client_ref"],
        "batchId": job["batch_id"],
        "priority": job["priority"],
        "input": {
            "imagePaths": job_images(job),
            "prompt": job["prompt"],
            "aspectRatio": job["aspect"],
            "outputPath": job["output_path"],
        },
        "lastError": ({"kind": job["error_kind"], "message": job["error_message"]}
                      if job["status"] in ("queued", "running") and job["error_kind"] else None),
        "createdAt": job["created_at"],
        "startedAt": job["started_at"],
        "finishedAt": job["finished_at"],
        "result": result,
        "error": error,
    }


# ---------------------------------------------------------------- validation
def aspect_from_size(width: int, height: int) -> str:
    """'1440x2560' → '9:16'. Kích thước lẻ được đưa về tỷ lệ quen thuộc nếu lệch dưới 3%."""
    for name in ASPECTS:
        if aspect_ok(width, height, name, 0.03):
            return name
    g = math.gcd(width, height)
    return f"{width // g}:{height // g}"


def resolve_aspect(value: str) -> Optional[str]:
    """Nhận 'R:C' hoặc 'WxH', trả về tỷ lệ chuẩn; None nếu sai dạng hoặc quá dẹt (hơn 3:1)."""
    m = re.fullmatch(r"\s*(\d{1,5})\s*([:xX])\s*(\d{1,5})\s*", value)
    if not m or not int(m.group(1)) or not int(m.group(3)):
        return None
    w, h = int(m.group(1)), int(m.group(3))
    aspect = f"{w}:{h}" if m.group(2) == ":" else aspect_from_size(w, h)
    return aspect if 1 / 3 <= (parse_aspect(aspect) or 0) <= 3 else None


def _field_error(field: str, message: str, index: Optional[int] = None) -> ApiError:
    details: dict[str, Any] = {"field": field}
    if index is not None:
        details["index"] = index
    return ApiError(400, "invalid_input", f"{field}: {message}", details)


def _safe_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name)[:80] or "image.png"


def _check_image_path(value: Any, field: str, index: Optional[int], label: str = "") -> str:
    p = Path(str(value))
    if not p.is_absolute():
        raise _field_error(field, f"{label}phải là đường dẫn tuyệt đối", index)
    if not p.is_file():
        raise _field_error(field, f"{label}không tồn tại: {p}", index)
    if p.stat().st_size > MAX_IMAGE_BYTES:
        raise _field_error(field, f"{label}ảnh tối đa 10 MB", index)
    _probe_ref(str(p), field, index, label)
    return str(p)


def _probe_ref(source: str | bytes, field: str, index: Optional[int], label: str = "") -> str:
    """Kiểm tra ảnh ref, trả về đuôi file đúng với định dạng thật."""
    try:
        fmt, w, h = probe(source)
    except InvalidImage as exc:
        raise _field_error(field, f"{label}{exc}", index)
    if fmt not in FORMATS.values():
        raise _field_error(field, f"{label}chỉ nhận jpg, png, webp (đây là {fmt})", index)
    if max(w, h) > 20 * min(w, h):
        raise _field_error(field, f"{label}ảnh {w}x{h} quá dẹt, Telegram không nhận", index)
    return {"PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp"}[fmt]


def _decode_image_b64(value: Any, field: str, index: Optional[int], label: str = "") -> bytes:
    if not isinstance(value, str):
        raise _field_error(field, f"{label}phải là chuỗi base64", index)
    raw = value.split(",", 1)[1] if value.startswith("data:") else value
    try:
        data = base64.b64decode(raw, validate=False)
    except (binascii.Error, ValueError):
        raise _field_error(field, f"{label}base64 không hợp lệ", index)
    if not data:
        raise _field_error(field, f"{label}rỗng", index)
    if len(data) > MAX_IMAGE_BYTES:
        raise _field_error(field, f"{label}ảnh tối đa 10 MB", index)
    return data


def _upload(data: bytes, field: str, index: Optional[int], i: int, label: str = "") -> dict:
    return {"path": None, "bytes": data, "name": f"ref_{i}{_probe_ref(data, field, index, label)}"}


def _validate_images(body: dict, index: Optional[int]) -> list[dict]:
    """Ảnh ref → [{"path", "bytes", "name"}] theo đúng thứ tự gửi; [] khi chỉ có prompt."""
    fields = ("imagePaths", "imagesBase64", "imagePath", "imageBase64")
    used = [f for f in fields if body.get(f)]
    if not used:
        return []
    field = used[0]
    if len(used) > 1:
        raise _field_error(field, f"chỉ dùng một trong {', '.join(fields)}", index)
    items = body[field] if field in ("imagePaths", "imagesBase64") else [body[field]]
    if not isinstance(items, list):
        raise _field_error(field, f"phải là danh sách tối đa {MAX_IMAGES} ảnh", index)
    if len(items) > MAX_IMAGES:
        raise _field_error(field, f"tối đa {MAX_IMAGES} ảnh (bot bỏ ảnh thừa)", index)
    out = []
    for i, item in enumerate(items, 1):
        label = f"ảnh {i}: " if len(items) > 1 else ""
        if field in ("imagePaths", "imagePath"):
            out.append({"path": _check_image_path(item, field, index, label), "bytes": None, "name": None})
        else:
            out.append(_upload(_decode_image_b64(item, field, index, label), field, index, i, label))
    return out


def _validate_prompt(prompt: Any, index: Optional[int] = None) -> str:
    if not isinstance(prompt, str) or not prompt.strip(" \t\r\n/"):
        raise _field_error("prompt", "bắt buộc", index)
    if len(prompt) > MAX_PROMPT:
        raise _field_error("prompt", f"tối đa {MAX_PROMPT} ký tự", index)
    return prompt.strip()


def validate_job(body: Any, settings: Settings, index: Optional[int] = None) -> dict:
    """Body JSON → tham số job (chưa lưu ảnh base64)."""
    if not isinstance(body, dict):
        raise ApiError(400, "invalid_input", "Body phải là JSON object", {"index": index} if index is not None else None)

    prompt = _validate_prompt(body.get("prompt"), index)
    images = _validate_images(body, index)

    aspect_in = str(body.get("aspectRatio") or settings.default_aspect).strip()
    aspect = resolve_aspect(aspect_in)
    if aspect is None:
        raise _field_error("aspectRatio", f"không hỗ trợ {aspect_in} (vd {', '.join(ASPECTS)})", index)

    output_path = body.get("outputPath")
    output_dir = body.get("outputDir")
    if output_path:
        op = Path(str(output_path))
        if not op.is_absolute():
            raise _field_error("outputPath", "phải là đường dẫn tuyệt đối", index)
        if op.suffix.lower() not in FORMATS:
            raise _field_error("outputPath", f"phải kết thúc bằng {', '.join(FORMATS)}", index)
    if output_dir and not Path(str(output_dir)).is_absolute():
        raise _field_error("outputDir", "phải là đường dẫn tuyệt đối", index)

    try:
        priority = int(body.get("priority") or 0)
    except (TypeError, ValueError):
        raise _field_error("priority", "phải là số nguyên", index)

    client_ref = body.get("clientRef")
    account = body.get("accountId")
    return {
        "prompt": prompt,
        "images": images,
        "aspect": aspect,
        "output_path": str(output_path) if output_path else None,
        "output_dir": str(output_dir) if output_dir else None,
        "priority": priority,
        "client_ref": str(client_ref) if client_ref else None,
        "account": str(account) if account else None,
    }


# ----------------------------------------------------------------------- app
def create_api(settings: Settings, db: DB, manager: Manager, lifespan: Any = None) -> FastAPI:
    app = FastAPI(title="GPTTele", version=__version__, lifespan=lifespan,
                  docs_url="/docs", redoc_url=None)

    @app.exception_handler(ApiError)
    async def _api_error(_: Request, exc: ApiError) -> JSONResponse:
        return _err(exc.status, exc.code, exc.message, exc.details)

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        return _err(exc.status_code, _HTTP_CODES.get(exc.status_code, "internal"), str(exc.detail))

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        return _err(400, "invalid_input", "Body JSON không hợp lệ", {"errors": exc.errors()[:5]})

    @app.exception_handler(Exception)
    async def _internal(_: Request, exc: Exception) -> JSONResponse:
        if disk.is_disk_full(exc):
            log.error("Lỗi API vì ổ đĩa đầy: %s", exc)
            return _err(507, "insufficient_storage", f"Ổ đĩa đầy, không ghi được dữ liệu: {exc}",
                        {"reason": "disk_full"})
        log.exception("Lỗi API: %s", exc)
        return _err(500, "internal", str(exc) or type(exc).__name__)

    def auth(request: Request) -> None:
        if not settings.api_key:
            return
        header = request.headers.get("authorization", "")
        key = header[7:].strip() if header.lower().startswith("bearer ") else request.headers.get("x-api-key", "")
        if key != settings.api_key:
            raise ApiError(401, "unauthorized", "Sai hoặc thiếu API key")

    @app.get("/health")
    async def health() -> dict:
        return {"ok": True, "app": "GPTTele", "version": __version__, "features": ["image"]}

    r = APIRouter(prefix="/image", dependencies=[Depends(auth)])

    def _no_account_error(pinned: Optional[str], index: Optional[int] = None) -> ApiError:
        rows = db.list_accounts()
        if not manager.workers:
            why = "no_account"
        elif pinned and pinned not in manager.workers:
            why = "no_account"
        else:
            why = "needs_human"
        details: dict[str, Any] = {"reason": "no_account_available", "why": why,
                                   "accounts": {r_["name"]: r_["status"] for r_ in rows}}
        if index is not None:
            details["index"] = index
        msg = ("no_account_available: chưa có tài khoản nào (chạy python -m gpttele login <tên>)"
               if why == "no_account" else
               "no_account_available: mọi tài khoản đều hết hạn / tạm dừng / cần login lại")
        return ApiError(409, "conflict", msg, details)

    def _materialize(v: dict) -> dict:
        """Lưu ảnh gửi kèm, quyết định output path."""
        job_id = new_id("job")
        paths: list[str] = []
        for img in v["images"]:
            if img["path"]:
                paths.append(img["path"])
            else:
                settings.uploads_dir.mkdir(parents=True, exist_ok=True)
                dest = settings.uploads_dir / f"{job_id}_{img['name']}"
                dest.write_bytes(img["bytes"])
                paths.append(str(dest))
        if v["output_path"]:
            output = v["output_path"]
        else:
            folder = Path(v["output_dir"]) if v["output_dir"] else settings.outputs_dir
            stem = _safe_name(v["client_ref"]) if v["client_ref"] else job_id
            output = str(folder / f"{stem}.png")
        return {"job_id": job_id, "image_paths": paths, "output_path": output}

    def _normalize_account(v: dict) -> dict:
        # accountId lạ → bỏ ghim thay vì từ chối job.
        if v["account"] and v["account"] not in manager.workers:
            log.warning("accountId '%s' không có trong GPTTele, bỏ qua (tự xoay tài khoản)", v["account"])
            v["account"] = None
        return v

    def _create(v: dict, batch_id: Optional[str] = None, sync: bool = False) -> tuple[dict, bool]:
        if v["client_ref"]:
            existing = db.find_active_by_client_ref(v["client_ref"])
            if existing:
                return existing, True
        m = _materialize(v)
        job = db.create_job(
            job_id=m["job_id"], image_paths=m["image_paths"], prompt=v["prompt"], aspect=v["aspect"],
            output_path=m["output_path"], priority=v["priority"], client_ref=v["client_ref"],
            pinned_account=v["account"], batch_id=batch_id, sync=sync,
        )
        log.info("Nhận %s (%s, %d ảnh ref): %s", job["id"], v["aspect"], len(m["image_paths"]), v["prompt"][:60])
        return job, False

    def _output_dir(v: dict) -> Path:
        if v["output_path"]:
            return Path(v["output_path"]).parent
        return Path(v["output_dir"]) if v["output_dir"] else settings.outputs_dir

    def _check_disk(v: dict, index: Optional[int] = None) -> None:
        try:
            disk.check_free(_output_dir(v), settings.min_free_mb)
        except disk.DiskFullError as exc:
            details: dict[str, Any] = {"reason": "disk_full", "path": str(_output_dir(v)),
                                       "freeMb": round(disk.free_mb(_output_dir(v)) or 0)}
            if index is not None:
                details["index"] = index
            raise ApiError(507, "insufficient_storage", str(exc), details) from None

    @r.post("/jobs", status_code=202)
    async def create_job(request: Request) -> JSONResponse:
        body = await _json(request)
        v = _normalize_account(validate_job(body, settings))
        if not manager.usable_accounts(v["account"]):
            raise _no_account_error(v["account"])
        existing = db.find_active_by_client_ref(v["client_ref"]) if v["client_ref"] else None
        if existing is None:
            _check_disk(v)  # job trùng clientRef (vd đã xong) vẫn trả bình thường dù ổ đầy
        job, dedup = _create(v)
        db.touch_job(job["id"])
        return JSONResponse({"jobId": job["id"], "status": job["status"], "deduplicated": dedup}, status_code=202)

    @r.post("/jobs/batch", status_code=202)
    async def create_batch(request: Request) -> JSONResponse:
        body = await _json(request)
        if not isinstance(body, dict) or not isinstance(body.get("jobs"), list) or not body["jobs"]:
            raise ApiError(400, "invalid_input", "jobs: cần mảng jobs không rỗng", {"field": "jobs"})
        defaults = body.get("defaults") or {}
        if not isinstance(defaults, dict):
            raise ApiError(400, "invalid_input", "defaults: phải là object", {"field": "defaults"})
        validated = [_normalize_account(validate_job({**defaults, **(item if isinstance(item, dict) else {})},
                                                     settings, i))
                     for i, item in enumerate(body["jobs"])]
        for i, v in enumerate(validated):
            if not manager.usable_accounts(v["account"]):
                raise _no_account_error(v["account"], i)
            if not (v["client_ref"] and db.find_active_by_client_ref(v["client_ref"])):
                _check_disk(v, i)
        batch_id = new_id("bat")
        ids = [_create(v, batch_id)[0]["id"] for v in validated]
        return JSONResponse({"batchId": batch_id, "jobIds": ids}, status_code=202)

    @r.get("/jobs")
    async def list_jobs(status: Optional[str] = None, batchId: Optional[str] = None,
                        clientRef: Optional[str] = None, limit: int = 50, cursor: Optional[str] = None) -> dict:
        jobs = db.list_jobs(status=status, batch_id=batchId, client_ref=clientRef, limit=limit, cursor=cursor)
        return {"jobs": [job_to_api(j) for j in jobs],
                "nextCursor": jobs[-1]["id"] if len(jobs) >= max(1, min(limit, 500)) else None}

    @r.get("/jobs/{job_id}")
    async def get_job(job_id: str) -> dict:
        job = db.get_job(job_id)
        if not job:
            raise ApiError(404, "not_found", f"Không có job {job_id}")
        db.touch_job(job_id)  # còn client chờ job này → không tự huỷ
        return job_to_api(job)

    @r.post("/jobs/cancel-all")
    async def cancel_all() -> dict:
        return {"cancelled": manager.cancel_all()}

    @r.delete("/jobs/{job_id}")
    async def cancel_job(job_id: str) -> dict:
        job = db.get_job(job_id)
        if not job:
            raise ApiError(404, "not_found", f"Không có job {job_id}")
        if job["status"] in TERMINAL or not manager.cancel(job_id):
            raise ApiError(409, "conflict", f"Job đã kết thúc ({job['status']})")
        return {"status": "cancelled"}

    @r.post("/jobs/{job_id}/retry")
    async def retry_job(job_id: str) -> dict:
        job = db.get_job(job_id)
        if not job:
            raise ApiError(404, "not_found", f"Không có job {job_id}")
        if not db.retry(job_id):
            raise ApiError(409, "conflict", f"Chỉ retry được job failed/cancelled (đang {job['status']})")
        return {"status": "queued"}

    @r.get("/accounts")
    async def accounts(refresh: int = 0) -> dict:
        if refresh:
            for w in manager.workers.values():
                w._next_health = 0.0
        rows = {a["name"]: a for a in db.list_accounts()}
        out = []
        for name, w in manager.workers.items():
            a = rows.get(name) or {}
            status = a.get("status") or "connecting"
            usable = w.account.enabled and status in USABLE_STATUSES
            out.append({
                "id": name,
                "label": name,
                "enabled": w.account.enabled,
                "status": status,
                "reason": a.get("reason"),
                "cooldownUntil": a.get("cooldown_until"),
                "runningJobs": 1 if w.current_job else 0,
                "currentJob": w.current_job,
                "jobsDone": a.get("jobs_done", 0),
                "expiresAt": a.get("expires_at"),
                "expiresInHours": hours_left(a.get("expires_at")),
                "waitingLateImageOf": a.get("orphan_job"),
                "lastCheck": a.get("last_check"),
                "telegramUser": a.get("telegram_user"),
                "usable": usable,
            })
        counts = db.counts()
        return {
            "accounts": out,
            "summary": {
                "total": len(out),
                "usable": sum(1 for a in out if a["usable"]),
                "active": sum(1 for a in out if a["status"] == "active"),
                "queuedJobs": counts["queued"],
                "runningJobs": counts["running"],
            },
            "disk": disk_report(settings, db),
        }

    @r.post("/accounts/{name}/pause")
    async def pause(name: str) -> dict:
        if not manager.pause(name):
            raise ApiError(404, "not_found", f"Không có tài khoản {name}")
        return {"name": name, "status": "paused"}

    @r.post("/accounts/{name}/resume")
    async def resume(name: str) -> dict:
        if not manager.resume(name):
            raise ApiError(404, "not_found", f"Không có tài khoản {name} (hoặc enabled: false)")
        return {"name": name, "status": "connecting"}

    @r.get("/stats")
    async def stats() -> dict:
        return db.stats()

    app.include_router(r)

    # ------------------------------------------------------- kiểu OpenAI
    v1 = APIRouter(prefix="/v1", dependencies=[Depends(auth)])

    def _size_to_aspect(size: Any) -> str:
        text = str(size or "auto").strip()
        aspect = settings.default_aspect if text.lower() == "auto" else resolve_aspect(text)
        if aspect is None:
            raise ApiError(400, "invalid_size", f"size không hợp lệ: {text} (dạng 1080x1920 hoặc 9:16)")
        return aspect

    async def _generate(request: Request, fields: dict, images: list[dict]) -> Response:
        """Xếp job vào hàng đợi chung rồi chờ. Client bỏ đi hoặc quá hạn thì huỷ job, không vẽ cho không ai."""
        if str(fields.get("n") or 1).strip() != "1":
            raise _field_error("n", "chỉ hỗ trợ 1 ảnh mỗi yêu cầu")
        ext = {"png": ".png", "jpeg": ".jpg", "jpg": ".jpg", "webp": ".webp"}.get(
            str(fields.get("output_format") or "png").lower())
        if ext is None:
            raise _field_error("output_format", "phải là png, jpeg hoặc webp")
        v = {"prompt": _validate_prompt(fields.get("prompt")), "images": images,
             "aspect": _size_to_aspect(fields.get("size")), "output_path": None, "output_dir": None, "priority": 0,
             "client_ref": None, "account": None}
        if not manager.usable_accounts():
            exc = _no_account_error(None)
            raise ApiError(503, "no_account_available", exc.message, exc.details)
        _check_disk(v)
        v["output_path"] = str(settings.outputs_dir / "v1" / f"{new_id('img')}{ext}")
        job, _ = _create(v, sync=True)
        job_id, output = job["id"], Path(job["output_path"])
        deadline = time.monotonic() + settings.sync_timeout
        next_touch = 0.0
        try:
            while job["status"] not in TERMINAL:
                if await request.is_disconnected():
                    manager.cancel(job_id, kind="abandoned", message="Client ngắt kết nối")
                    log.info("%s: client ngắt kết nối, huỷ job", job_id)
                    return Response(status_code=499)
                if time.monotonic() >= deadline:
                    before = job["status"]
                    manager.cancel(job_id, kind="timeout", message=f"Quá {settings.sync_timeout:g}s chưa có ảnh")
                    raise ApiError(504, "timeout", f"Quá {settings.sync_timeout:g}s chưa có ảnh (job đang {before}; "
                                                   "hàng đợi quá dài so với số tài khoản?)", {"jobId": job_id})
                if time.monotonic() >= next_touch:
                    db.touch_job(job_id)
                    next_touch = time.monotonic() + 10
                await asyncio.sleep(0.2)
                job = db.get_job(job_id) or {**job, "status": "cancelled"}
            if job["status"] != "succeeded":
                kind = job["error_kind"] or job["status"]
                status = {"content_policy": 400, "invalid_input": 400, "no_account_available": 503,
                          "disk_full": 507}.get(kind, 502)
                raise ApiError(status, kind, job["error_message"] or "Không tạo được ảnh", {"jobId": job_id})
            data = await asyncio.to_thread(output.read_bytes)
        finally:
            # Ảnh đã trả qua HTTP, không giữ bản nào trên đĩa (mỗi ảnh ~2–3 MB).
            for f in (output, *(Path(p) for p in job_images(job))):
                try:
                    f.unlink(missing_ok=True)
                except OSError:
                    pass
        return JSONResponse({"created": int(time.time()), "jobId": job_id, "output_format": ext[1:],
                             "size": f"{job['result_width']}x{job['result_height']}",
                             "original": bool(job["result_original"]),
                             "data": [{"b64_json": base64.b64encode(data).decode("ascii")}]})

    @v1.post("/images/generations")
    async def generations(request: Request) -> Response:
        body = await _json(request)
        if not isinstance(body, dict):
            raise ApiError(400, "invalid_input", "Body phải là JSON object")
        return await _generate(request, body, [])

    @v1.post("/images/edits")
    async def edits(request: Request) -> Response:
        try:
            form = await request.form()
        except Exception as exc:
            raise ApiError(400, "invalid_input", f"Body phải là multipart/form-data: {exc}")
        try:
            if form.get("mask"):
                raise _field_error("mask", "bot không hỗ trợ mask")
            files = [f for key in ("image[]", "image") for f in form.getlist(key)]
            if not files or any(isinstance(f, str) for f in files):
                raise _field_error("image", "cần 1 file ảnh trở lên")
            if len(files) > MAX_IMAGES:
                raise _field_error("image", f"tối đa {MAX_IMAGES} ảnh (bot bỏ ảnh thừa)")
            images = []
            for i, f in enumerate(files, 1):
                data = await f.read()  # type: ignore[union-attr]
                if len(data) > MAX_IMAGE_BYTES:
                    raise _field_error("image", f"ảnh {i}: tối đa 10 MB")
                images.append(_upload(data, "image", None, i, f"ảnh {i}: "))
            fields = {k: val for k, val in form.items() if isinstance(val, str)}
        finally:
            await form.close()
        return await _generate(request, fields, images)

    @v1.get("/balance")
    async def balance() -> dict:
        """ReelFB gọi khi bấm kiểm tra số dư: bot tính theo ngày nên không có số dư tiền."""
        usable = manager.usable_accounts()
        if not usable:
            exc = _no_account_error(None)
            raise ApiError(503, "no_account_available", exc.message, exc.details)
        return {"balance_vnd": 0, "unlimited": True, "usableAccounts": len(usable)}

    @v1.get("/models")
    async def models() -> dict:
        return {"object": "list", "data": [{"id": "gpt-image-2", "object": "model", "owned_by": "gpttele"}]}

    app.include_router(v1)
    return app


async def _json(request: Request) -> Any:
    try:
        return await request.json()
    except Exception:
        raise ApiError(400, "invalid_input", "Body phải là JSON hợp lệ")
