"""Download caches shared by every chat's agents (DATA_DIR/cache), instead of one copy per chat.

Agents run with HOME = <chat folder>/.home, so `playwright install`, pip, npm and uv each filled the
chat's own .home/.cache: ~0.7-1 GB of browsers per chat that ever ran Playwright, until the disk was
full. Commands get env vars that point these tools at DATA_DIR/cache, and the sandbox (bwrap) makes
that folder writable next to the chat's own folder.

Trade-off: the cache is shared between the server's users and their chats (a package one chat put
there is reused by another). AGENT_SHARED_CACHE=false gives every chat its own cache again.
"""

from __future__ import annotations

from pathlib import Path

from app.config import DATA_DIR, get_settings

ROOT = DATA_DIR / "cache"
DIRS = {
    "PLAYWRIGHT_BROWSERS_PATH": "ms-playwright",
    "PIP_CACHE_DIR": "pip",
    "npm_config_cache": "npm",
    "UV_CACHE_DIR": "uv",
}
# what the shared cache replaces in a chat's .home (removed by app.services.disk.cleanup_home_caches)
HOME_LEFTOVERS = [".cache/ms-playwright", ".cache/pip", ".cache/uv", ".npm/_cacache", ".npm/_npx"]


def enabled() -> bool:
    return bool(get_settings().AGENT_SHARED_CACHE)


def env() -> dict[str, str]:
    if not enabled():
        return {}
    out = {}
    for var, sub in DIRS.items():
        d = ROOT / sub
        d.mkdir(parents=True, exist_ok=True)
        out[var] = str(d)
    return out


def bwrap_args() -> list[str]:
    """bwrap options that make the cache writable (after the --tmpfs that hides DATA_DIR)."""
    if not enabled():
        return []
    ROOT.mkdir(parents=True, exist_ok=True)
    root = str(Path(ROOT).resolve())
    return ["--bind", root, root]
