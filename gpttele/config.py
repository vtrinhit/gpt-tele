"""Cấu hình: `.env` (api_id/hash, cổng, mặc định) và `accounts.yaml` (session string từng tài khoản)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional
from urllib.parse import unquote, urlparse

import yaml

def _detect_root() -> Path:
    """Thư mục chứa .env / accounts.yaml / data. Ưu tiên GPTTELE_HOME, rồi thư mục source, rồi thư mục hiện tại."""
    env = os.environ.get("GPTTELE_HOME", "").strip()
    if env:
        return Path(env).resolve()
    source = Path(__file__).resolve().parent.parent
    if (source / "pyproject.toml").exists():
        return source
    return Path.cwd().resolve()


ROOT = _detect_root()


def _read_text(path: Path) -> str:
    # utf-8-sig: bỏ BOM mà Notepad (Windows Server) hay thêm; replace: file ANSI có dấu cũng không làm crash.
    return path.read_text(encoding="utf-8-sig", errors="replace")

# Bot chỉ có 3 nút tỷ lệ và gần như không tuân theo; tỷ lệ thật do câu thêm vào prompt quyết định (xem bot_driver).
ASPECTS = ("9:16", "16:9", "1:1", "4:5", "5:4", "3:4", "4:3", "2:3", "3:2", "21:9")
MAX_IMAGES = 5  # bot nhận tối đa 5 ảnh tham chiếu, ảnh thừa bị bỏ


def load_dotenv(path: Path) -> None:
    """KEY=VALUE mỗi dòng; không ghi đè biến môi trường đã có."""
    if not path.exists():
        return
    for line in _read_text(path).splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.split(" #", 1)[0].strip().strip('"').strip("'")
        os.environ.setdefault(key.strip(), value)


@dataclass
class AccountConfig:
    name: str
    session: str
    proxy: Optional[str] = None
    enabled: bool = True


@dataclass
class Settings:
    api_id: int = 0
    api_hash: str = ""
    bot: str = "GPTKian_bot"
    host: str = "127.0.0.1"
    port: int = 8889
    api_key: str = ""
    root: Path = ROOT
    default_aspect: str = "9:16"
    max_attempts: int = 3
    # Bot báo rõ "vi phạm chính sách": tạo lại ngay tối đa ngần này lượt, rồi fail content_policy. (Bot thường chỉ
    # báo "Không thể xử lý yêu cầu lúc này": không biết là từ chối hay lỗi máy chủ → tính như lỗi thường.)
    policy_attempts: int = 2
    ui_timeout: float = 60.0
    image_timeout: float = 240.0  # ảnh thật 9–57 giây; quá 4 phút thì /huy và thử lại
    original_timeout: float = 60.0  # chờ bot gửi file gốc PNG; quá thì dùng bản nén
    # Sau /huy, tin "Đang tạo ảnh" đã mất và im lặng ngần này giây → coi như render đã huỷ.
    cancel_quiet: float = 10.0
    # Tin "Đang tạo ảnh" biến mất mà ngần này giây sau vẫn không có ảnh → coi như render hỏng.
    vanish_grace: float = 15.0
    poll_interval: float = 4.0  # chu kỳ đọc lại lịch sử chat khi chờ ảnh (phòng khi lỡ sự kiện)
    job_overhead: float = 600.0  # thêm vào hạn chót tổng mỗi job (upload, download, bấm nút)
    maintenance_cooldown: float = 300.0
    network_cooldown: float = 30.0
    health_interval: float = 1800.0
    idle_poll: float = 1.0
    orphan_grace: float = 300.0  # chờ tối đa ảnh về muộn của job bị huỷ / timeout trước khi nhận job mới
    orphan_poll: float = 5.0     # chu kỳ kiểm tra lịch sử chat khi đang chờ ảnh về muộn
    no_account_fail_check: float = 10.0  # chu kỳ fail job đang chờ khi không còn tài khoản dùng được
    action_delay: tuple[float, float] = (0.6, 1.5)
    upload_ttl_days: int = 7
    # Job không được client hỏi trạng thái trong ngần này giây → coi như bị bỏ (vd ReelFB đã bỏ cuộc khi GPTTele
    # chết) → tự huỷ, không render cho không ai. ReelFB hỏi mỗi ~4s. 0 = tắt.
    abandon_after: float = 300.0
    min_free_mb: float = 1024.0      # ổ chứa outputPath còn ít hơn → job fail ngay (disk_full), không gửi bot
    min_free_data_mb: float = 100.0  # ổ chứa data/ (database, log) còn ít hơn → worker tạm dừng nhận job
    # Lỗi trước khi bot render (không thấy bảng Tạo Ảnh, thường do bot đổi giao diện): tài khoản nghỉ ngần này giây
    # trước job tiếp theo, nhân đôi mỗi lần lỗi liên tiếp, tối đa maintenance_cooldown. Bot báo lỗi render liên tiếp
    # đủ max_attempts lần cũng nghỉ như vậy, để bot hỏng thì không làm fail cả hàng đợi trong vài phút.
    ui_fail_cooldown: float = 30.0
    # /v1/images/* giữ kết nối tới khi có ảnh. ReelFB chờ tối đa 420 giây → trả lời trước mốc đó.
    sync_timeout: float = 390.0
    accounts: list[AccountConfig] = field(default_factory=list)

    @property
    def data_dir(self) -> Path:
        return self.root / "data"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "gpttele.db"

    @property
    def uploads_dir(self) -> Path:
        return self.data_dir / "uploads"

    @property
    def outputs_dir(self) -> Path:
        return self.data_dir / "outputs"

    @property
    def log_path(self) -> Path:
        return self.data_dir / "gpttele.log"

    @property
    def accounts_file(self) -> Path:
        return self.root / "accounts.yaml"


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def load_settings(root: Optional[Path] = None) -> Settings:
    root = Path(root or ROOT)
    load_dotenv(root / ".env")
    s = Settings(root=root)
    s.api_id = int(_env("TG_API_ID", "0") or 0)
    s.api_hash = _env("TG_API_HASH")
    s.bot = _env("GPTTELE_BOT", s.bot).lstrip("@") or s.bot
    s.host = _env("GPTTELE_HOST", s.host) or s.host
    s.port = int(_env("GPTTELE_PORT", str(s.port)) or s.port)
    s.api_key = _env("GPTTELE_API_KEY")
    s.default_aspect = _env("GPTTELE_DEFAULT_ASPECT", s.default_aspect)
    s.max_attempts = int(_env("GPTTELE_MAX_ATTEMPTS", str(s.max_attempts)))
    s.policy_attempts = int(_env("GPTTELE_POLICY_ATTEMPTS", str(s.policy_attempts)))
    s.image_timeout = float(_env("GPTTELE_IMAGE_TIMEOUT", str(s.image_timeout)))
    s.sync_timeout = float(_env("GPTTELE_SYNC_TIMEOUT", str(s.sync_timeout)))
    s.cancel_quiet = float(_env("GPTTELE_CANCEL_QUIET", str(s.cancel_quiet)))
    s.min_free_mb = float(_env("GPTTELE_MIN_FREE_MB", str(s.min_free_mb)))
    s.abandon_after = float(_env("GPTTELE_ABANDON_AFTER", str(s.abandon_after)))
    s.orphan_grace = float(_env("GPTTELE_ORPHAN_GRACE", str(s.orphan_grace)))
    s.ui_fail_cooldown = float(_env("GPTTELE_UI_FAIL_COOLDOWN", str(s.ui_fail_cooldown)))
    s.accounts = load_accounts(s.accounts_file)
    return s


def load_accounts(path: Path) -> list[AccountConfig]:
    if not path.exists():
        return []
    raw = yaml.safe_load(_read_text(path)) or []
    if isinstance(raw, dict):
        raw = raw.get("accounts") or []
    out: list[AccountConfig] = []
    for item in raw:
        if not isinstance(item, dict) or not item.get("name") or not item.get("session"):
            continue
        out.append(
            AccountConfig(
                name=str(item["name"]).strip(),
                session=str(item["session"]).strip(),
                proxy=(str(item["proxy"]).strip() or None) if item.get("proxy") else None,
                enabled=bool(item.get("enabled", True)),
            )
        )
    return out


def save_account(path: Path, account: AccountConfig) -> None:
    """Thêm hoặc cập nhật tài khoản theo `name`, giữ nguyên các tài khoản khác."""
    accounts = load_accounts(path)
    accounts = [a for a in accounts if a.name != account.name] + [account]
    data = [
        {"name": a.name, "session": a.session, "proxy": a.proxy, "enabled": a.enabled}
        for a in accounts
    ]
    path.write_text(
        "# Session string = toàn quyền tài khoản Telegram. Không chia sẻ file này.\n"
        + yaml.safe_dump(data, allow_unicode=True, sort_keys=False, width=10_000),
        encoding="utf-8",
    )


def parse_proxy(url: Optional[str]) -> Optional[dict[str, Any]]:
    """`socks5://user:pass@host:port` | `socks4://…` | `http://…` → dict proxy của Telethon."""
    if not url:
        return None
    u = urlparse(url if "://" in url else f"socks5://{url}")
    scheme = (u.scheme or "socks5").lower()
    if scheme not in ("socks5", "socks4", "http"):
        raise ValueError(f"Proxy không hỗ trợ: {scheme} (dùng socks5, socks4 hoặc http)")
    if not u.hostname or not u.port:
        raise ValueError(f"Proxy thiếu host hoặc port: {url}")
    proxy: dict[str, Any] = {"proxy_type": scheme, "addr": u.hostname, "port": u.port, "rdns": True}
    if u.username:
        proxy["username"] = unquote(u.username)
    if u.password:
        proxy["password"] = unquote(u.password)
    return proxy
