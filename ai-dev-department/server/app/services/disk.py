"""Free disk space: a full disk breaks Xvfb («Failed to activate virtual core
keyboard»), the browser profile («Unable to restore IndexedDB ... unrelated to the
database») and logs - with errors that do not say «disk full». Say it plainly.

Agents: when the data disk fills up, SQLite fails every write («database or disk is full») and a long
«Super agent» run dies mid-way. guard_async() runs before each agent turn / «Super agent» step: below
DISK_MIN_FREE_GB it first frees what the server left behind (per-chat download caches, copies of
finished «Super agent» runs), and if that is not enough it stops with a clear message."""

from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path

from app.config import DATA_DIR, get_settings

logger = logging.getLogger(__name__)

MIN_FREE_MB = 300


def _paths() -> list[Path]:
    import tempfile

    return [Path("/tmp"), Path(tempfile.gettempdir()), Path(DATA_DIR), Path(os.environ.get("HOME") or "/tmp")]


# Temporary browser profiles / Playwright artifacts. Every browser start makes one; a
# killed browser (service restart) leaves it behind - on a small /tmp that fills it.
_BROWSER_TEMP = ("playwright*", "rust_mozprofile*", "*camoufox*", "tmp*_profile*", "mozprofile*")


def cleanup_browser_temp() -> int:
    """At startup (no browser runs yet): remove OUR leftover browser temp dirs from the
    temp dirs. Only entries owned by this user. Returns the number removed."""
    import tempfile

    uid = os.getuid()
    removed = 0
    for base in {Path(tempfile.gettempdir()), Path("/tmp")}:
        for pattern in _BROWSER_TEMP:
            for path in base.glob(pattern):
                try:
                    if path.lstat().st_uid != uid:
                        continue
                    if path.is_dir() and not path.is_symlink():
                        shutil.rmtree(path, ignore_errors=True)
                    else:
                        path.unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    continue
    if removed:
        logger.warning("Removed %d leftover browser temp dir(s)", removed)
    return removed


def low_disk() -> str | None:
    """A user-facing sentence if a place the app writes to has < MIN_FREE_MB free, else None."""
    seen: set[int] = set()
    for path in _paths():
        try:
            if not path.exists():
                continue
            dev = path.stat().st_dev
            if dev in seen:
                continue
            seen.add(dev)
            free_mb = shutil.disk_usage(path).free // (1024 * 1024)
        except OSError:
            continue
        if free_mb < MIN_FREE_MB:
            return (f"The server disk is (almost) full: {free_mb} MB free on {path}. Free some space "
                    "(old logs, browser caches) and try again.")
    return None


def explain(error: str) -> str:
    """Add «disk full» to an error message when that is the real cause."""
    hint = low_disk()
    return f"{hint} ({error})" if hint else error


# ------------------------------------------------------------------ agents: guard + cleanup

GB = 1024 ** 3


class DiskFullError(RuntimeError):
    pass


def free_bytes(path: Path | None = None) -> int:
    try:
        return shutil.disk_usage(path or DATA_DIR).free
    except OSError:
        return 1 << 62  # unknown: do not block


def min_free() -> int:
    return int(float(get_settings().DISK_MIN_FREE_GB) * GB)


def _dir_size(p: Path) -> int:
    total = 0
    for f in p.rglob("*"):
        try:
            if f.is_file() and not f.is_symlink():
                total += f.stat().st_size
        except OSError:
            pass
    return total


def stale_super_runs(keep: set[int], older_than: float = 0) -> list[Path]:
    """run-N folders of «Super agent» copies whose run is not in `keep` (the runs going on now) and that
    nothing touched for `older_than` seconds."""
    root = DATA_DIR / "workspaces"
    out = []
    for chat in root.glob("*.super"):
        for run in chat.glob("run-*"):
            try:
                rid = int(run.name.split("-", 1)[1])
            except ValueError:
                continue
            if rid not in keep and run.is_dir() and (not older_than or _age(run) > older_than):
                out.append(run)
    return out


def _age(p: Path) -> float:
    """Seconds since anything at the top of `p` (or its snapshot store) changed."""
    import time

    newest = 0.0
    for q in [p, *p.iterdir(), p / ".aidd-git" / "index", p / ".home" / ".claude"] if p.is_dir() else [p]:
        try:
            newest = max(newest, q.stat().st_mtime)
        except OSError:
            pass
    return time.time() - newest


REBUILDABLE = {"node_modules", ".venv", "venv", "__pycache__", ".next", ".turbo", ".pytest_cache", ".mypy_cache",
               ".ruff_cache", ".gradle", ".parcel-cache"}


def prune_idle_chats(days: float) -> int:
    """Chats untouched for `days`: remove folders that are rebuilt anyway (node_modules, .venv, ...) and
    .home/.cache. The project's files, git and Claude Code conversations stay. Returns the bytes freed."""
    if days <= 0:
        return 0
    freed = 0
    for ws in (DATA_DIR / "workspaces").glob("chat-*"):
        if ws.name.endswith(".super") or not ws.is_dir() or _age(ws) < days * 86400:
            continue
        targets = [ws / ".home" / ".cache"]
        for d, dirs, _ in os.walk(ws):
            if ".aidd-git" in dirs:
                dirs.remove(".aidd-git")
            if ".git" in dirs:
                dirs.remove(".git")
            hit = [x for x in dirs if x in REBUILDABLE]
            targets += [Path(d) / x for x in hit]
            dirs[:] = [x for x in dirs if x not in REBUILDABLE and x != ".home"]
        for t in targets:
            if t.is_dir() and not t.is_symlink():
                size = _dir_size(t)
                shutil.rmtree(t, ignore_errors=True)
                freed += size
    if freed:
        logger.warning("Disk: idle chats (%s+ days) lost rebuildable folders (%.1f MB)", days, freed / 2**20)
    return freed


def cleanup_home_caches() -> int:
    """Remove the per-chat download caches the shared cache replaced (Playwright browsers, pip, npm, uv)
    from every chat's .home; returns the bytes freed. Tools download what they need again, once, into
    DATA_DIR/cache. Off together with AGENT_SHARED_CACHE."""
    from app.agents import shared_cache

    if not shared_cache.enabled():
        return 0
    freed = 0
    for home in (DATA_DIR / "workspaces").glob("*/.home"):
        for rel in shared_cache.HOME_LEFTOVERS:
            d = home / rel
            if d.is_dir() and not d.is_symlink():
                size = _dir_size(d)
                shutil.rmtree(d, ignore_errors=True)
                freed += size
    if freed:
        logger.warning("Disk: removed per-chat download caches (%.1f MB)", freed / 2**20)
    return freed


def cleanup(keep: set[int] | None) -> int:
    """Free what the server can: per-chat download caches, copies of finished «Super agent» runs (keep:
    the runs going on; None = unknown, the copies are kept); returns the bytes freed."""
    freed = cleanup_home_caches()
    for run in stale_super_runs(keep) if keep is not None else []:
        size = _dir_size(run)
        shutil.rmtree(run, ignore_errors=True)
        freed += size
        logger.warning("Disk: removed %s (%.1f MB)", run, size / 2**20)
    return freed


def guard(keep: set[int] | None) -> None:
    """Raise DiskFullError when free space stays below DISK_MIN_FREE_GB after a cleanup."""
    need = min_free()
    if need <= 0 or free_bytes() >= need:
        return
    cleanup(keep)
    free = free_bytes()
    if free < need:
        raise DiskFullError(
            f"мало места на диске сервера: свободно {free / GB:.1f} GB, нужно не меньше {need / GB:.1f} GB "
            f"(DISK_MIN_FREE_GB). Освободите место (data/workspaces, docker, логи) и продолжите задачу.")


async def guard_async(run_id: int | None = None) -> None:
    """guard() with the runs still queued or running (and run_id) kept; a no-op while there is room."""
    import asyncio

    need = min_free()
    if need <= 0 or free_bytes() >= need:
        return
    active = await _active_runs()
    keep = None if active is None else active | ({int(run_id)} if run_id else set())
    await asyncio.to_thread(guard, keep)


async def _active_runs() -> set[int] | None:
    from sqlalchemy import select

    from app.db import SessionLocal
    from app.models import AgentRun

    try:
        async with SessionLocal() as db:
            rows = await db.execute(select(AgentRun.id).where(AgentRun.status.in_(("queued", "running"))))
            return set(rows.scalars())
    except Exception:  # noqa: BLE001
        logger.warning("Disk: could not read the running runs", exc_info=True)
        return None


async def housekeeping() -> int:
    """One pass: per-chat download caches, old copies of «Super agent» runs, idle chats' rebuildable
    folders; on a low disk also the fresher copies. Returns the bytes freed."""
    import asyncio

    s = get_settings()
    freed = await asyncio.to_thread(cleanup_home_caches)
    active = await _active_runs()
    if active is not None:
        age = 0 if free_bytes() < min_free() else float(s.DISK_SUPER_COPIES_HOURS) * 3600
        for run in await asyncio.to_thread(stale_super_runs, active, age):
            size = await asyncio.to_thread(_dir_size, run)
            await asyncio.to_thread(shutil.rmtree, run, True)
            freed += size
            logger.warning("Disk: removed %s (%.1f MB)", run, size / 2**20)
    freed += await asyncio.to_thread(prune_idle_chats, float(s.DISK_IDLE_CHAT_DAYS))
    if (hint := low_disk()) or free_bytes() < min_free():
        logger.error("Disk: %s", hint or f"{free_bytes() / GB:.1f} GB free on the data disk")
    return freed


async def housekeeping_forever() -> None:
    import asyncio

    while True:
        try:
            await housekeeping()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.warning("Disk housekeeping failed", exc_info=True)
        await asyncio.sleep(max(1.0, float(get_settings().DISK_HOUSEKEEPING_MINUTES)) * 60)
