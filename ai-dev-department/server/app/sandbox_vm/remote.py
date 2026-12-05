"""A workspace whose commands run in a Docker container on a sandbox VM (app/sandbox_vm/pool.py).

The workspace stays a local folder: the agents' file tools (Read, Edit, Grep, ...), git and the merge of
«Super agent» work on it as before. Only commands go to the VM: before each command the files changed here
are sent to the container's /work, after it the files changed there come back (folders that are rebuilt
anyway - node_modules, .venv, caches - stay on the VM). Services (Preview) run in the container too; a
small local forwarder on 127.0.0.1:<port> makes them look local to the previews proxy and Screenshot.

attach(workspace) after a sandbox is made, for_workspace(path) in the Bash tool / Preview / Claude Code,
detach(workspace) when the sandbox is released.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import os
import random
import shutil
import tarfile
import time
from pathlib import Path

import httpx

from app.config import get_settings
from app.sandbox_vm import pool

logger = logging.getLogger(__name__)

SKIP = {".git", ".aidd-snapshots", ".home", "node_modules", ".venv", "venv", "__pycache__", ".cache",
        ".pytest_cache", ".next", ".mypy_cache", ".ruff_cache", ".gradle", ".turbo"}
INDEX = "__aidd_index__.json"


class RemoteError(RuntimeError):
    pass


def box_id(workspace: Path) -> str:
    return "w" + hashlib.sha1(str(Path(workspace).resolve()).encode()).hexdigest()[:16]


def _scan(root: Path) -> dict[str, tuple[int, int]]:
    out = {}
    for d, dirs, names in os.walk(root):
        dirs[:] = [x for x in dirs if x not in SKIP and not os.path.islink(os.path.join(d, x))]
        for n in names:
            p = os.path.join(d, n)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if os.path.isfile(p) or os.path.islink(p):
                out[os.path.relpath(p, root)] = (st.st_size, st.st_mtime_ns)
    return out


def _safe(root: Path, rel: str) -> Path | None:
    p = (root / rel).resolve() if not os.path.islink(root / rel) else (root / rel).parent.resolve() / Path(rel).name
    r = root.resolve()
    if p == r or r not in p.parents:
        return None
    parts = Path(rel).parts
    if any(x in SKIP for x in parts[:-1]) or ".." in parts:
        return None
    return p


class RemoteBox:
    def __init__(self, workspace: Path, vm: pool.Vm, box: str):
        self.workspace = Path(workspace)
        self.vm = vm
        self.box = box
        self.sent: dict[str, tuple[int, int]] = {}  # what the VM has, as the local stat of each file
        self.lock = asyncio.Lock()
        self.synced = False

    # ---- transport

    async def _call(self, method: str, path: str, *, timeout: float = 60, **kw) -> httpx.Response:
        try:
            r = await pool.agent_call(self.vm, method, f"/box/{self.box}{path}", timeout=timeout, **kw)
        except httpx.HTTPError as exc:
            raise RemoteError(f"sandbox VM {self.vm.name} does not answer: {type(exc).__name__}") from None
        if r.status_code >= 400:
            try:
                msg = r.json().get("error")
            except ValueError:
                msg = r.text[:300]
            raise RemoteError(f"sandbox VM {self.vm.name}: {r.status_code} {msg}")
        return r

    async def create(self) -> None:
        await self._call("POST", "", json={"memory": str(get_settings().SANDBOX_VM_MEMORY)}, timeout=300)

    async def destroy(self) -> None:
        try:
            await self._call("DELETE", "", timeout=120)
        except RemoteError as exc:
            logger.warning("Sandbox %s: remove failed: %s", self.box, exc)

    # ---- files

    async def push(self) -> None:
        now = await asyncio.to_thread(_scan, self.workspace)
        changed = [rel for rel, st in now.items() if self.sent.get(rel) != st]
        gone = [rel for rel in self.sent if rel not in now]
        if not changed and not gone:
            return

        def pack() -> bytes:
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=3) as tf:
                for rel in changed:
                    try:
                        tf.add(self.workspace / rel, arcname=rel, recursive=False)
                    except OSError:
                        pass
            return buf.getvalue()

        body = await asyncio.to_thread(pack) if changed else b""
        await self._call("PUT", "/files", content=body, headers={"X-Delete": json.dumps(gone)}, timeout=600)
        for rel in gone:
            self.sent.pop(rel, None)
        self.sent.update({rel: now[rel] for rel in changed})

    async def pull(self, since: float) -> None:
        r = await self._call("GET", f"/changes?since={since}", timeout=600)

        def unpack(data: bytes) -> None:
            root = self.workspace
            files: list[str] | None = None
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
                for m in tf.getmembers():
                    if m.name == INDEX:
                        files = json.loads(tf.extractfile(m).read()).get("files") or []
                        continue
                    dst = _safe(root, m.name)
                    if dst is None or not (m.isfile() or m.issym()):
                        continue
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    if dst.is_symlink() or dst.is_file():
                        dst.unlink()
                    elif dst.is_dir():
                        shutil.rmtree(dst)
                    if m.issym():
                        dst.symlink_to(m.linkname)
                    else:
                        with tf.extractfile(m) as src, open(dst, "wb") as out:
                            shutil.copyfileobj(src, out)
                        os.chmod(dst, (m.mode & 0o777) or 0o644)
                    st = os.lstat(dst)
                    self.sent[m.name] = (st.st_size, st.st_mtime_ns)
            if files is not None:  # deleted there -> deleted here (only files the VM had from us or made)
                there = set(files)
                for rel in [r for r in self.sent if r not in there]:
                    p = _safe(root, rel)
                    if p is not None and (p.is_file() or p.is_symlink()):
                        p.unlink()
                    self.sent.pop(rel, None)

        await asyncio.to_thread(unpack, r.content)

    async def _first_sync(self) -> None:
        if self.synced:
            return
        self.sent = {}
        await self.pull(0)  # a box kept over a server restart may hold work not yet brought back
        await self.push()
        self.synced = True

    # ---- commands

    async def exec(self, command: str, timeout: float = 600, env: dict | None = None) -> tuple[int | None, str]:
        """(exit code, output); code None = timed out."""
        async with self.lock:
            await self._first_sync()
            await self.push()
            r = await self._call("POST", "/jobs", json={"cmd": command, "timeout": timeout, "env": env or {}})
            job, started = r.json()["job"], float(r.json()["started"])
            deadline = time.monotonic() + timeout + 60
            res = {}
            while time.monotonic() < deadline:
                res = (await self._call("GET", f"/jobs/{job}?wait=12", timeout=40)).json()
                if res.get("done"):
                    break
            try:
                await self.pull(started)  # what we sent is older: it does not come back
            except RemoteError as exc:
                logger.warning("Sandbox %s: bringing files back failed: %s", self.box, exc)
            if not res.get("done"):
                return None, "(the sandbox VM did not report the end of the command)"
            return (None if res.get("timed_out") else int(res.get("code") or 0)), str(res.get("out") or "")

    # ---- services

    async def service_start(self, name: str, command: str, cwd: str, port: int) -> None:
        async with self.lock:
            await self._first_sync()
            await self.push()
        await self._call("POST", f"/services/{name}", json={"cmd": command, "cwd": cwd, "port": port}, timeout=90)

    async def service_status(self, name: str, port: int) -> dict:
        return (await self._call("GET", f"/services/{name}?port={port}", timeout=40)).json()

    async def service_stop(self, name: str) -> None:
        try:
            await self._call("DELETE", f"/services/{name}", timeout=40)
        except RemoteError:
            pass

    def upstream(self, port: int) -> str:
        return f"{self.vm.url.rstrip('/')}/box/{self.box}/port/{int(port)}"


# ------------------------------------------------------------------ registry

_BOXES: dict[str, RemoteBox] = {}


def _key(workspace) -> str:
    return str(Path(workspace).resolve())


def for_workspace(workspace) -> RemoteBox | None:
    if workspace is None:
        return None
    return _BOXES.get(_key(workspace))


def _persist() -> None:
    pool.save_boxes({k: {"vm": b.vm.name, "box": b.box} for k, b in _BOXES.items()})


def wanted() -> bool:
    backend = str(get_settings().SANDBOX_BACKEND).lower()
    return backend in ("vm", "auto") and pool.enabled()


async def attach(workspace: Path) -> RemoteBox | None:
    """Give this workspace a container on a sandbox VM (or the one it had before a restart). None: no free
    VM (the workspace then runs locally, in bwrap)."""
    if not wanted():
        return None
    key = _key(workspace)
    if key in _BOXES:
        return _BOXES[key]
    before = (pool.saved_boxes() or {}).get(key) or {}
    pool.sync_config()
    vm = await pool.lease(key, prefer=before.get("vm"))
    if vm is None:
        if str(get_settings().SANDBOX_BACKEND).lower() == "vm":
            logger.warning("Sandbox VMs: no free VM for %s, running it locally", key)
        return None
    rb = RemoteBox(workspace, vm, before.get("box") or box_id(workspace))
    try:
        await rb.create()
        async with rb.lock:
            await rb._first_sync()
    except RemoteError as exc:
        logger.warning("Sandbox VMs: %s could not start on %s: %s", key, vm.name, exc)
        pool.release(key)
        return None
    _BOXES[key] = rb
    _persist()
    logger.info("Sandbox %s for %s on %s", rb.box, key, vm.name)
    return rb


async def detach(workspace: Path, keep: bool = False) -> None:
    key = _key(workspace)
    rb = _BOXES.pop(key, None)
    if rb is None:
        return
    _persist()
    if not keep:
        await rb.destroy()
    pool.release(key)


async def clean_orphans() -> None:
    """Containers on the VMs that no sandbox here owns (a crash, a removed run) are removed."""
    known = {(v["vm"], v["box"]) for v in (pool.saved_boxes() or {}).values()}
    known |= {(b.vm.name, b.box) for b in _BOXES.values()}
    for vm in pool.vms():
        for box in vm.boxes:
            if (vm.name, box) not in known:
                try:
                    await pool.agent_call(vm, "DELETE", f"/box/{box}", timeout=120)
                    logger.info("Sandbox VMs: removed orphan box %s on %s", box, vm.name)
                except httpx.HTTPError:
                    pass


def free_port() -> int:
    """A port for a service in a container: free here too (the local forwarder takes the same number)."""
    import socket

    for _ in range(50):
        port = random.randint(20000, 44999)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise RemoteError("no free port")


# ------------------------------------------------------------------ local forwarder (127.0.0.1:port -> container)

HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers",
       "transfer-encoding", "upgrade", "content-length", "host"}


class Forwarder:
    """HTTP/1.1 on 127.0.0.1:<port>, one request per connection, sent to the agent's /port/<port>/ proxy."""

    def __init__(self, rb: RemoteBox, port: int):
        self.rb, self.port = rb, port
        self.server: asyncio.base_events.Server | None = None

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", self.port)

    async def close(self) -> None:
        if self.server is not None:
            self.server.close()
            self.server = None

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 30)
            lines = head.decode("latin-1").split("\r\n")
            method, target, _ = (lines[0].split(" ", 2) + ["", ""])[:3]
            headers = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip()] = v.strip()
            n = int(next((v for k, v in headers.items() if k.lower() == "content-length"), "0") or 0)
            body = await reader.readexactly(n) if n else b""
            send = {k: v for k, v in headers.items() if k.lower() not in HOP}
            send.update(pool.agent_headers(self.rb.vm))
            client = pool._client()
            req = client.build_request(method, self.rb.upstream(self.port) + (target if target.startswith("/") else "/"),
                                       headers=send, content=body, timeout=httpx.Timeout(120, connect=15))
            try:
                resp = await client.send(req, stream=True)
            except httpx.HTTPError as exc:
                msg = f"sandbox VM does not answer: {type(exc).__name__}".encode()
                writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Type: text/plain\r\nConnection: close\r\n"
                             b"Content-Length: %d\r\n\r\n%s" % (len(msg), msg))
                await writer.drain()
                return
            try:
                out = [f"HTTP/1.1 {resp.status_code} {resp.reason_phrase}"]
                for k, v in resp.headers.multi_items():
                    if k.lower() not in HOP:
                        out.append(f"{k}: {v}")
                out.append("Connection: close")
                writer.write(("\r\n".join(out) + "\r\n\r\n").encode("latin-1", "replace"))
                if method != "HEAD":
                    async for chunk in resp.aiter_raw():
                        writer.write(chunk)
                        await writer.drain()
            finally:
                await resp.aclose()
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError, ConnectionError,
                ValueError):
            pass
        finally:
            try:
                writer.close()
            except Exception:
                pass
