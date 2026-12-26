from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_bot import png_bytes  # noqa: E402
from gpttele.config import AccountConfig, Settings  # noqa: E402


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    s = Settings(root=tmp_path, api_id=1, api_hash="x")
    s.ui_timeout = 2.0
    s.image_timeout = 4.0
    s.original_timeout = 1.0
    s.vanish_grace = 0.3
    s.poll_interval = 0.1
    s.maintenance_cooldown = 0.3
    s.network_cooldown = 0.2
    s.health_interval = 1000.0
    s.idle_poll = 0.02
    s.action_delay = (0.0, 0.0)
    s.orphan_poll = 0.05
    s.orphan_grace = 8.0
    s.no_account_fail_check = 0.1
    s.cancel_quiet = 0.3
    s.abandon_after = 600.0
    s.ui_fail_cooldown = 0.05
    s.sync_timeout = 10.0
    s.accounts = [AccountConfig(name="acc1", session="fake")]
    return s


@pytest.fixture
def images(tmp_path: Path) -> list[Path]:
    """6 ảnh khác nhau (bot nhận tối đa 5)."""
    out = []
    for i in range(6):
        p = tmp_path / "in" / f"ref_{i + 1}.png"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(png_bytes((60 + i, 80), f"ref{i}"))
        out.append(p)
    return out


@pytest.fixture
def image(images: list[Path]) -> Path:
    return images[0]
