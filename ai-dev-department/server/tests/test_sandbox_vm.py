"""Sandbox VMs (app/sandbox_vm): the pool, the leases, the MCP Bash switch, and - where Docker runs here
(root) - the real agent with a container: commands, two-way file sync, a service seen through the forwarder."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from app.config import get_settings
from app.sandbox_vm import pool, remote

SERVER = Path(__file__).resolve().parent.parent


@pytest.fixture
def keys(tmp_path, monkeypatch):
    f = Path(os.environ["SANDBOX_VM_KEYS"])
    f.write_text(json.dumps({"sbx01": {"key": "k1"}, "sbx02": {"key": "k2"}, "bad": {"key": ""}}))
    pool._VMS.clear()
    yield f
    f.unlink(missing_ok=True)
    pool._VMS.clear()


def test_keys_file_and_leases(keys):
    names = [v.name for v in pool.sync_config()]
    assert names == ["sbx01", "sbx02"]  # an empty key is ignored
    assert pool.status()["vms"][0]["ready"] is False

    async def go():
        assert await pool.lease("a") is None  # nothing ready yet
        for v in pool.vms():
            v.state, v.agent_ok, v.image, v.url = "running", True, True, "https://x"
        slots = get_settings().SANDBOX_VM_SLOTS
        got = [await pool.lease(f"w{i}") for i in range(2 * slots)]
        assert all(got) and await pool.lease("extra") is None
        assert {len(v.leases) for v in pool.vms()} == {slots}  # spread over the VMs
        pool.release("w0")
        assert (await pool.lease("again")) is not None

    asyncio.run(go())
    keys.write_text(json.dumps({"sbx02": {"key": "other"}}))
    vms = pool.sync_config()
    assert [v.name for v in vms] == ["sbx02"] and vms[0].url == ""  # a new account starts over


def test_attach_without_keys_stays_local(tmp_path):
    pool._VMS.clear()
    assert asyncio.run(remote.attach(tmp_path)) is None
    assert remote.for_workspace(tmp_path) is None


def test_mcp_bash_only_for_remote_workspaces():
    out = {}
    for flag in ("", "1"):
        env = {**os.environ, "AIDD_URL": "http://127.0.0.1:9", "AIDD_REMOTE_BASH": flag}
        p = subprocess.run([sys.executable, "-I", str(SERVER / "app" / "engine" / "mcp_server.py")], env=env,
                           input=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n",
                           capture_output=True, text=True, timeout=30)
        out[flag] = [t["name"] for t in json.loads(p.stdout)["result"]["tools"]]
    assert "Bash" not in out[""] and "Bash" in out["1"]


def _docker_ok() -> bool:
    if os.geteuid() != 0 or not shutil.which("docker"):
        return False
    try:
        return subprocess.run(["docker", "image", "inspect", "aidd-sandbox:latest"], capture_output=True,
                              timeout=20).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


@pytest.mark.skipif(not _docker_ok(), reason="needs root, Docker and an aidd-sandbox:latest image")
def test_real_agent_container_sync_and_preview(tmp_path):
    from app.agents import preview, tools

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    (tmp_path / "secret").write_text("sec")
    agent = subprocess.Popen([sys.executable, str(SERVER / "app" / "sandbox_vm" / "agent.py")],
                             env={**os.environ, "AIDD_SECRET_FILE": str(tmp_path / "secret"),
                                  "AIDD_ROOT": str(tmp_path / "srv"), "AIDD_AGENT_PORT": str(port)})
    vm = pool.Vm(name="sbx09", key="k", state="running", url=f"http://127.0.0.1:{port}", token="t", secret="sec",
                 agent_ok=True, image=True)
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.txt").write_text("one")
    (ws / "gone.txt").write_text("x")
    (ws / "srv.py").write_text("import http.server,os\nhttp.server.ThreadingHTTPServer(('127.0.0.1', "
                               "int(os.environ['PORT'])), http.server.SimpleHTTPRequestHandler).serve_forever()\n")
    (ws / "index.html").write_text("<h1>from the sandbox</h1>")

    async def go():
        for _ in range(50):
            try:
                await pool.agent_call(vm, "GET", "/health", timeout=2)
                break
            except httpx.HTTPError:
                await asyncio.sleep(0.2)
        rb = remote.RemoteBox(ws, vm, remote.box_id(ws))
        await rb.create()
        remote._BOXES[remote._key(ws)] = rb
        try:
            ctx = tools.ToolContext(workspace=ws, sandbox="auto")
            out = await tools._bash(ctx, {"command": "cat a.txt; hostname; mkdir -p out; echo \"$HOME `echo q`\" > "
                                                     "out/n.txt; rm gone.txt; mkdir -p node_modules; touch node_modules/x; exit 3"})
            assert "one" in out and "sandbox" in out and out.rstrip().endswith("[exit code 3]")
            assert (ws / "out" / "n.txt").read_text().strip() == "/root q"
            assert not (ws / "gone.txt").exists() and not (ws / "node_modules").exists()
            (ws / "a.txt").write_text("two")
            assert "two" in await tools._bash(ctx, {"command": "cat a.txt"})
            assert "timed out" in await tools._bash(ctx, {"command": "sleep 5", "timeout": 1})
            p = await preview.start(ws, "python3 srv.py", wait=40)
            async with httpx.AsyncClient(trust_env=False) as c:
                r = await c.get(p.local_url + "index.html")
            assert r.status_code == 200 and "from the sandbox" in r.text
            assert preview.serves(ws, p.local_url)
            await preview.stop(p.key)
            assert not p.alive
        finally:
            await remote.detach(ws)
        assert (await pool.agent_call(vm, "GET", "/health")).json()["boxes"] == []

    try:
        asyncio.run(go())
    finally:
        agent.terminate()
