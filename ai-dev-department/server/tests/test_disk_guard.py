"""Disk guard before agent turns and the download cache shared by every chat (app/services/disk.py,
app/agents/shared_cache.py)."""

from __future__ import annotations

import asyncio
import shutil as _shutil
from collections import namedtuple

import pytest

from app.agents import shared_cache
from app.services import disk

Usage = namedtuple("Usage", "total used free")


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setattr(disk, "DATA_DIR", tmp_path)
    monkeypatch.setattr(shared_cache, "ROOT", tmp_path / "cache")
    return tmp_path


def _file(p, size=1000):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"x" * size)


def _free(monkeypatch, gb: float):
    monkeypatch.setattr(_shutil, "disk_usage", lambda p: Usage(16 << 30, 0, int(gb * (1 << 30))))


def test_home_caches_removed_rest_kept(data):
    ws = data / "workspaces"
    _file(ws / "chat-48/.home/.cache/ms-playwright/chromium-1255/chrome", 5000)
    _file(ws / "chat-50/.home/.cache/pip/http-v2/a.body", 3000)
    _file(ws / "chat-50/.home/.npm/_cacache/x", 100)
    _file(ws / "chat-50/.home/.claude/projects/s.jsonl")  # Claude Code conversations stay
    _file(ws / "chat-50/app/main.py")
    assert disk.cleanup_home_caches() == 8100
    assert not (ws / "chat-48/.home/.cache/ms-playwright").exists()
    assert not (ws / "chat-50/.home/.cache/pip").exists()
    assert (ws / "chat-50/.home/.claude/projects/s.jsonl").exists()
    assert (ws / "chat-50/app/main.py").exists()


def test_guard_passes_with_room(data, monkeypatch):
    _free(monkeypatch, 5)
    _file(data / "workspaces/chat-1/.home/.cache/pip/a")
    disk.guard(set())
    assert (data / "workspaces/chat-1/.home/.cache/pip/a").exists()  # nothing removed while there is room


def test_guard_cleans_finished_runs_keeps_running(data, monkeypatch):
    _free(monkeypatch, 0.2)
    _file(data / "workspaces/chat-116.super/run-277/main/a")
    _file(data / "workspaces/chat-9.super/run-300/main/a")
    with pytest.raises(disk.DiskFullError, match="мало места"):
        disk.guard({300})
    assert not (data / "workspaces/chat-116.super/run-277").exists()
    assert (data / "workspaces/chat-9.super/run-300/main/a").exists()


def test_guard_unknown_runs_keeps_copies(data, monkeypatch):
    _free(monkeypatch, 0.2)
    _file(data / "workspaces/chat-116.super/run-277/main/a")
    with pytest.raises(disk.DiskFullError):
        disk.guard(None)
    assert (data / "workspaces/chat-116.super/run-277/main/a").exists()


def test_guard_ok_after_cleanup(data, monkeypatch):
    calls = []

    def usage(p):
        calls.append(p)
        return Usage(16 << 30, 0, (200 << 20) if len(calls) == 1 else (3 << 30))

    monkeypatch.setattr(_shutil, "disk_usage", usage)
    disk.guard(set())  # the cleanup freed enough: no error


def test_guard_async_keeps_queued_and_running(data, monkeypatch):
    seen = {}
    _free(monkeypatch, 0.2)
    monkeypatch.setattr(disk, "guard", lambda keep: seen.setdefault("keep", keep))
    from app.db import SessionLocal, init_db
    from app.models import AgentRun, User

    async def go():
        await init_db()
        async with SessionLocal() as db:
            user = User(email="disk-guard@test", hashed_password="x")
            db.add(user)
            await db.flush()
            db.add_all([AgentRun(id=901, user_id=user.id, prompt="p", status="running"),
                        AgentRun(id=902, user_id=user.id, prompt="p", status="done")])
            await db.commit()
        await disk.guard_async(277)

    asyncio.run(go())
    assert seen["keep"] >= {277, 901} and 902 not in seen["keep"]


def test_shared_cache_env_and_bind(data, monkeypatch):
    env = shared_cache.env()
    assert env["PLAYWRIGHT_BROWSERS_PATH"] == str(data / "cache" / "ms-playwright")
    assert (data / "cache" / "pip").is_dir()
    args = shared_cache.bwrap_args()
    assert args[0] == "--bind" and args[1] == str((data / "cache").resolve())


def test_shared_cache_off(data, monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "AGENT_SHARED_CACHE", False)
    assert shared_cache.env() == {} and shared_cache.bwrap_args() == []
    _file(data / "workspaces/chat-1/.home/.cache/pip/a")
    assert disk.cleanup_home_caches() == 0


def test_idle_chats_lose_only_rebuildable_folders(data, monkeypatch):
    import os
    import time

    ws = data / "workspaces"
    old, fresh = ws / "chat-92", ws / "chat-93"
    for chat in (old, fresh):
        _file(chat / "steam_farm/.venv/lib/x.so", 2000)
        _file(chat / "web/node_modules/a/index.js", 500)
        _file(chat / "steam_farm/main.py")
        _file(chat / ".home/.claude/projects/s.jsonl")
    past = time.time() - 30 * 86400
    for d, dirs, files in os.walk(old):
        for n in dirs + files:
            os.utime(os.path.join(d, n), (past, past))
    os.utime(old, (past, past))
    assert disk.prune_idle_chats(14) == 2500
    assert not (old / "steam_farm/.venv").exists() and not (old / "web/node_modules").exists()
    assert (old / "steam_farm/main.py").exists() and (old / ".home/.claude/projects/s.jsonl").exists()
    assert (fresh / "steam_farm/.venv/lib/x.so").exists()


def test_housekeeping_removes_old_super_copies_only(data, monkeypatch):
    import os
    import time

    _free(monkeypatch, 10)
    old_run = data / "workspaces/chat-116.super/run-277"
    new_run = data / "workspaces/chat-117.super/run-280"
    _file(old_run / "main/a")
    _file(new_run / "main/a")
    past = time.time() - 48 * 3600
    for p in (old_run, old_run / "main"):
        os.utime(p, (past, past))

    async def no_active():
        return set()

    monkeypatch.setattr(disk, "_active_runs", no_active)
    asyncio.run(disk.housekeeping())
    assert not old_run.exists() and new_run.exists()
