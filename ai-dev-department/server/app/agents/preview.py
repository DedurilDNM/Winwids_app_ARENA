"""Live previews: services the agents built, running on the server so the user can click through them.

- start() runs the agent's command in the project folder inside the same sandbox as the agents' Bash
  (bwrap: only that folder is writable, the server's data, .env and home are hidden), with
  PORT = a free local port and HOST = 127.0.0.1, waits until it answers HTTP and keeps it running
  after the turn. One preview per chat (and one per executor copy of «Super agent»); starting it
  again replaces it.
- The chat's preview (command, folder, first page) is kept in DATA_DIR/previews/chat-<id>.json: after a
  server restart, or after it stopped for idling, opening the link starts it again.
- The user opens it through this server (app/api/previews.py): a signed link, the page in its own
  sandbox (an opaque origin: no access to the app or its session), paths rewritten for the prefix.
- At most PREVIEW_MAX_RUNNING run at once (the least recently used stops first); a preview nobody
  opened for PREVIEW_IDLE_MINUTES stops; all stop with the server.
"""

from __future__ import annotations

import asyncio
import collections
import json
import logging
import os
import shlex
import signal
import socket
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from app.config import DATA_DIR, get_settings

logger = logging.getLogger(__name__)


class PreviewError(Exception):
    pass


@dataclass
class Preview:
    key: str
    workspace: Path
    command: str
    cwd: str
    path: str
    port: int
    proc: asyncio.subprocess.Process | None
    chat_id: int | None = None
    user_id: int | None = None
    title: str = ""
    started: float = field(default_factory=time.monotonic)
    used: float = field(default_factory=time.monotonic)
    log: collections.deque = field(default_factory=lambda: collections.deque(maxlen=200))
    reader: asyncio.Task | None = None
    remote: object | None = None  # a RemoteBox (app/sandbox_vm): the service runs in its container
    forwarder: object | None = None  # 127.0.0.1:<port> -> the container's service
    remote_alive: bool = False

    @property
    def local_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"

    @property
    def pid(self) -> int | None:
        return self.proc.pid if self.proc else None

    @property
    def alive(self) -> bool:
        if self.remote is not None:
            return self.remote_alive
        return self.proc is not None and self.proc.returncode is None

    def tail(self, n: int = 20) -> str:
        return "\n".join(list(self.log)[-n:]) or "(no output yet)"

    def public(self) -> dict:
        return {"running": self.alive, "title": self.title, "path": self.path, "command": self.command[:300],
                "cwd": self.cwd, "uptime": int(time.monotonic() - self.started)}


_RUNNING: dict[str, Preview] = {}
_LOCKS: dict[str, asyncio.Lock] = {}


def key_for(workspace, chat_id: int | None) -> str:
    return f"chat-{int(chat_id)}" if chat_id else "ws:" + str(Path(workspace).resolve())


def _spec_file(chat_id: int) -> Path:
    return DATA_DIR / "previews" / f"chat-{int(chat_id)}.json"


def saved(chat_id: int) -> dict | None:
    try:
        return json.loads(_spec_file(chat_id).read_text())
    except (OSError, ValueError):
        return None


def _save(chat_id: int, spec: dict) -> None:
    f = _spec_file(chat_id)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(spec, ensure_ascii=False))


def forget(chat_id: int) -> None:
    try:
        _spec_file(chat_id).unlink()
    except OSError:
        pass


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _argv(workspace: Path, cwd: str, command: str) -> list[str]:
    from app.agents.tools import ToolContext, _bash_argv

    script = command if cwd in ("", ".") else f"cd {shlex.quote(cwd)} && {command}"
    return _bash_argv(ToolContext(workspace=workspace, sandbox=str(get_settings().AGENT_BASH_SANDBOX)), script)


def _env(workspace: Path, port: int) -> dict:
    env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "TZ") if k in os.environ}
    env["PATH"] = f"{Path(sys.executable).parent}:{env.get('PATH', '/usr/local/bin:/usr/bin:/bin')}"
    home = workspace / ".home"
    home.mkdir(parents=True, exist_ok=True)
    env.update({"HOME": str(home), "PORT": str(port), "HOST": "127.0.0.1", "BIND": f"127.0.0.1:{port}",
                "NO_COLOR": "1", "PYTHONUNBUFFERED": "1", "BROWSER": "none", "NODE_ENV": "production"})
    from app.agents import shared_cache

    env.update(shared_cache.env())
    return env


async def _read(p: Preview) -> None:
    try:
        async for line in p.proc.stdout:
            p.log.append(line.decode("utf-8", "replace").rstrip()[:400])
    except Exception:  # the process went away
        pass


async def _answers(port: int) -> bool:
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), 2)
    except (OSError, asyncio.TimeoutError):
        return False
    try:
        writer.write(b"GET / HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n")
        await writer.drain()
        head = await asyncio.wait_for(reader.read(12), 5)
        return head.startswith(b"HTTP/")
    except (OSError, asyncio.TimeoutError):
        return False
    finally:
        writer.close()


async def _kill(p: Preview) -> None:
    if p.remote is not None:
        p.remote_alive = False
        if p.forwarder is not None:
            await p.forwarder.close()
        await p.remote.service_stop(_svc_name(p.key))
        return
    if p.proc is not None and p.proc.returncode is None:
        for sig, wait in ((signal.SIGTERM, 5), (signal.SIGKILL, 5)):
            try:
                os.killpg(p.proc.pid, sig)
            except (ProcessLookupError, PermissionError):
                break
            try:
                await asyncio.wait_for(p.proc.wait(), wait)
                break
            except asyncio.TimeoutError:
                continue
    if p.reader is not None:
        p.reader.cancel()


async def stop(key: str) -> bool:
    p = _RUNNING.pop(key, None)
    if p is None:
        return False
    await _kill(p)
    logger.info("Preview %s stopped", key)
    return True


async def stop_under(folder: Path) -> None:
    """Every preview running from this folder or below it (an executor's copy that goes away)."""
    root = str(Path(folder).resolve())
    for key, p in list(_RUNNING.items()):
        ws = str(p.workspace.resolve())
        if ws == root or ws.startswith(root + "/"):
            await stop(key)


async def _make_room(keep: str) -> None:
    limit = max(1, int(get_settings().PREVIEW_MAX_RUNNING))
    others = sorted((p for k, p in _RUNNING.items() if k != keep), key=lambda p: p.used)
    while len(others) >= limit:
        await stop(others.pop(0).key)


def _clean_path(path: str) -> str:
    path = "/" + str(path or "/").strip().lstrip("/")
    return path if not path.startswith("//") else "/"


def _clean_cwd(workspace: Path, cwd: str) -> str:
    cwd = (cwd or ".").strip() or "."
    root = workspace.resolve()
    target = (root / cwd).resolve()
    if target != root and root not in target.parents:
        raise PreviewError("cwd must be a folder of the project")
    if not target.is_dir():
        raise PreviewError(f"no folder {cwd!r} in the project")
    return "." if target == root else str(target.relative_to(root))


def _svc_name(key: str) -> str:
    import hashlib

    return "s" + hashlib.sha1(key.encode()).hexdigest()[:12]


async def _start_remote(box, key: str, workspace: Path, command: str, cwd: str, path: str, chat_id, user_id,
                        title: str, wait: float) -> Preview:
    """The service in the workspace's container on a sandbox VM, seen here through a local forwarder."""
    from app.sandbox_vm import remote

    port = remote.free_port()
    fwd = remote.Forwarder(box, port)
    try:
        await box.service_start(_svc_name(key), command, cwd, port)
        await fwd.start()
    except (remote.RemoteError, OSError) as exc:
        await fwd.close()
        raise PreviewError(f"could not start in the sandbox VM: {exc}") from None
    p = Preview(key=key, workspace=workspace, command=command, cwd=cwd, path=path, port=port, proc=None,
                chat_id=chat_id, user_id=user_id, title=title or command.split()[0][:60], remote=box,
                forwarder=fwd, remote_alive=True)
    _RUNNING[key] = p
    logger.info("Preview %s: starting «%s» in sandbox %s on port %s", key, command[:120], box.box, port)
    deadline = time.monotonic() + wait
    st: dict = {}
    while time.monotonic() < deadline:
        try:
            st = await box.service_status(_svc_name(key), port)
        except remote.RemoteError:
            st = {}
        p.log.clear()
        p.log.extend((st.get("tail") or "").splitlines()[-200:])
        if st and not st.get("alive"):
            tail = p.tail()
            await stop(key)
            raise PreviewError(f"the service exited. Its output:\n{tail}")
        if st.get("ready"):
            return p
        await asyncio.sleep(1.5)
    tail = p.tail()
    await stop(key)
    raise PreviewError(f"it did not answer on 127.0.0.1:$PORT within {int(wait)} s (does it listen on $PORT?). "
                       f"Its output:\n{tail}")


async def start(workspace, command: str, *, cwd: str = ".", path: str = "/", chat_id: int | None = None,
                user_id: int | None = None, title: str = "", wait: float | None = None) -> Preview:
    """Run the service and wait until it answers on its port. Raises PreviewError with its output."""
    s = get_settings()
    if not s.PREVIEW_ENABLED:
        raise PreviewError("previews are off on this server (PREVIEW_ENABLED=false)")
    command = (command or "").strip()
    if not command:
        raise PreviewError("command is required: the shell command that starts the service on $PORT")
    if len(command) > 2000:
        raise PreviewError("command is too long")
    workspace = Path(workspace)
    cwd = _clean_cwd(workspace, cwd)
    path = _clean_path(path)
    key = key_for(workspace, chat_id)
    wait = float(wait if wait is not None else s.PREVIEW_START_SECONDS)
    async with _LOCKS.setdefault(key, asyncio.Lock()):
        await stop(key)
        await _make_room(key)
        from app.sandbox_vm import remote

        box = remote.for_workspace(workspace)
        if box is not None:
            p = await _start_remote(box, key, workspace, command, cwd, path, chat_id, user_id, title, wait)
            if chat_id:
                _save(chat_id, {"command": command, "cwd": cwd, "path": path, "title": p.title,
                                "workspace": str(workspace), "user_id": user_id})
            return p
        port = _free_port()
        try:
            proc = await asyncio.create_subprocess_exec(
                *_argv(workspace, cwd, command), cwd=str(workspace), env=_env(workspace, port),
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                start_new_session=True)
        except OSError as exc:
            raise PreviewError(f"could not start: {exc}") from None
        p = Preview(key=key, workspace=workspace, command=command, cwd=cwd, path=path, port=port, proc=proc,
                    chat_id=chat_id, user_id=user_id, title=title or command.split()[0][:60])
        p.reader = asyncio.create_task(_read(p))
        _RUNNING[key] = p
        logger.info("Preview %s: starting «%s» on port %s (pid %s)", key, command[:120], port, proc.pid)
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if proc.returncode is not None:
                await asyncio.sleep(0.2)  # the last lines of its output
                tail = p.tail()
                await stop(key)
                raise PreviewError(f"the service exited with code {proc.returncode}. Its output:\n{tail}")
            if await _answers(port):
                break
            await asyncio.sleep(0.5)
        else:
            tail = p.tail()
            await stop(key)
            raise PreviewError(f"it did not answer on 127.0.0.1:$PORT within {int(wait)} s (does it listen on "
                               f"$PORT and 127.0.0.1?). Its output:\n{tail}")
        if chat_id:
            _save(chat_id, {"command": command, "cwd": cwd, "path": path, "title": p.title,
                            "workspace": str(workspace), "user_id": user_id})
        return p


def get(key: str) -> Preview | None:
    p = _RUNNING.get(key)
    return p if p is not None and p.alive else None


def touch(p: Preview) -> None:
    p.used = time.monotonic()


async def ensure_chat(chat) -> Preview | None:
    """The chat's preview, started again from its saved command when it is not running."""
    key = key_for(chat.workspace, chat.id)
    p = get(key)
    if p is not None:
        touch(p)
        return p
    spec = saved(chat.id)
    if not spec or not chat.workspace or not Path(chat.workspace).is_dir():
        return None
    try:
        return await start(chat.workspace, spec["command"], cwd=spec.get("cwd") or ".", path=spec.get("path") or "/",
                           chat_id=chat.id, user_id=chat.user_id, title=spec.get("title") or "")
    except PreviewError as exc:
        logger.warning("Preview of chat %s could not start again: %s", chat.id, str(exc)[:300])
        raise


def status(chat) -> dict:
    p = get(key_for(chat.workspace, chat.id))
    if p is not None:
        return p.public()
    spec = saved(chat.id)
    if spec:
        return {"running": False, "title": spec.get("title") or "", "path": spec.get("path") or "/",
                "command": (spec.get("command") or "")[:300], "cwd": spec.get("cwd") or "."}
    return {"running": False, "none": True}


def serves(workspace, url: str) -> bool:
    """Is this URL a page of a preview running from this workspace (and nothing else on the machine)?"""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    if parts.scheme != "http" or parts.hostname not in ("127.0.0.1", "localhost") or not port:
        return False
    root = str(Path(workspace).resolve())
    return any(p.alive and p.port == port and str(p.workspace.resolve()) == root for p in _RUNNING.values())


async def reap_forever(every: float = 60) -> None:
    """Stop previews nobody opened for PREVIEW_IDLE_MINUTES, and forget the ones that exited."""
    while True:
        await asyncio.sleep(every)
        try:
            await reap()
        except Exception:
            logger.warning("Preview reaper failed", exc_info=True)


async def reap() -> None:
    idle = 60 * float(get_settings().PREVIEW_IDLE_MINUTES)
    now = time.monotonic()
    for key, p in list(_RUNNING.items()):
        if not p.alive or now - p.used > idle:
            await stop(key)


async def shutdown() -> None:
    for key in list(_RUNNING):
        await stop(key)
