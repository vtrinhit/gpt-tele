"""Đọc, kiểm tra và chuyển định dạng ảnh (Pillow)."""
from __future__ import annotations

import io
import math
import os
from pathlib import Path
from typing import Optional

from PIL import Image, ImageOps

ASPECT_TOLERANCE = 0.05  # lệch tối đa 5% (ảnh 9:16 của bot là 941x1672 = lệch 0,05%)

# Đuôi file → định dạng Pillow.
FORMATS = {".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG", ".webp": "WEBP"}
MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}


class InvalidImage(Exception):
    """File ref không phải ảnh đọc được: thử lại cũng vô ích."""


class BrokenImage(Exception):
    """Ảnh bot trả về bị hỏng / thiếu dữ liệu: tạo lại."""


def probe(source: Path | str | bytes) -> tuple[str, int, int]:
    """(định dạng, rộng, cao), chỉ đọc phần đầu file. Raise InvalidImage nếu không phải ảnh."""
    try:
        with Image.open(io.BytesIO(source) if isinstance(source, bytes) else source) as im:
            return str(im.format), im.width, im.height
    except OSError as exc:
        if isinstance(exc, (FileNotFoundError, PermissionError)):
            raise
        raise InvalidImage(f"Không đọc được ảnh: {exc}") from exc
    except (ValueError, Image.DecompressionBombError) as exc:
        raise InvalidImage(f"Không đọc được ảnh: {exc}") from exc


def parse_aspect(value: str) -> Optional[float]:
    """'9:16' → 0.5625; None nếu sai dạng."""
    try:
        w, h = (float(x) for x in value.split(":"))
    except ValueError:
        return None
    return w / h if w > 0 and h > 0 else None


def aspect_ok(width: int, height: int, aspect: str, tolerance: float = ASPECT_TOLERANCE) -> bool:
    want = parse_aspect(aspect)
    if not want or not width or not height:
        return False
    return abs(math.log((width / height) / want)) <= math.log(1 + tolerance)


def telegram_ready(path: str) -> str | io.BytesIO:
    """Telethon chỉ gửi .png/.jpg dạng ảnh; webp (hoặc file sai đuôi) sẽ thành tài liệu → đổi sang JPEG/PNG."""
    fmt, _, _ = probe(path)
    if FORMATS.get(Path(path).suffix.lower()) == fmt and fmt in ("PNG", "JPEG"):
        return path
    with Image.open(path) as im:
        im = ImageOps.exif_transpose(im)
        alpha = im.mode in ("RGBA", "LA", "P")
        buf = io.BytesIO()
        im.convert("RGBA" if alpha else "RGB").save(buf, "PNG" if alpha else "JPEG", quality=95)
    buf.seek(0)
    buf.name = "ref.png" if alpha else "ref.jpg"
    return buf


def finalize(src: Path, dst: Path) -> tuple[int, int, int]:
    """Kiểm tra ảnh `src` nguyên vẹn rồi ghi thành `dst` đúng định dạng theo đuôi. Trả về (bytes, rộng, cao)."""
    want = FORMATS[dst.suffix.lower()]
    tmp = dst.with_name(dst.name + ".tmp")
    try:
        try:
            with Image.open(src) as im:
                fmt = str(im.format)
                im.load()  # đọc hết: file thiếu dữ liệu sẽ lỗi ở đây
                size = im.size
                out = None if fmt == want else im.convert("RGB" if want == "JPEG" else im.mode)
        except (ValueError, SyntaxError, Image.DecompressionBombError) as exc:
            raise BrokenImage(f"Ảnh bot trả về bị hỏng: {exc}") from exc
        except OSError as exc:
            if exc.errno is not None:  # lỗi ổ đĩa thật (đầy, không đọc được), không phải ảnh hỏng
                raise
            raise BrokenImage(f"Ảnh bot trả về bị hỏng: {exc}") from exc
        dst.parent.mkdir(parents=True, exist_ok=True)
        if out is None:
            os.replace(src, dst)
        else:
            out.save(tmp, want, **({"quality": 95} if want != "PNG" else {}))
            os.replace(tmp, dst)
    finally:
        for f in (src, tmp):
            try:
                f.unlink(missing_ok=True)
            except OSError:
                pass
    return dst.stat().st_size, size[0], size[1]
