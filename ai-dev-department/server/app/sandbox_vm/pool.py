"""The pool of sandbox VMs (Instabox machines sbxNN) and their upkeep.

Keys: SANDBOX_VM_KEYS (default /etc/aidd/sandbox-keys.json) = {"sbx01": {"key": "<Instabox API key>"}, ...},
one Instabox account per VM, written by the admin on the AIDD VM (never through the chat).

Every minute (keep_awake_forever), for every VM, like node/guard.py of local_qwen does for the Qwen VMs:
  * a paused / suspended / stopped VM is woken, resumed or started;
  * a no-op command runs on a running VM: Instabox counts it as use, so the idle pause never comes and the
    free plan grows the run limit (120 -> 480 min);
  * before the run limit forces a pause + cooldown, the VM is suspended and resumed at once (a pause we ask
    for owes no cooldown; memory, containers and processes survive it) - while no task holds it if possible;
  * the sandbox agent (agent.py) is installed or updated when it does not answer or is outdated, its port
    published (private: URL + token kept in DATA_DIR/sandbox-vms/state.json, 0600), and the base image built.

lease() hands a free slot (SANDBOX_VM_SLOTS per VM) of a ready VM to a sandbox; release() gives it back.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import httpx

from app.config import DATA_DIR, get_settings

logger = logging.getLogger(__name__)

API = "https://api.instabox.sh"
AGENT_PORT = 7070
AGENT_FILE = Path(__file__).with_name("agent.py")
STATE_FILE = DATA_DIR / "sandbox-vms" / "state.json"


def agent_version() -> str:
    for line in AGENT_FILE.read_text().splitlines():
        if line.startswith("VERSION = "):
            return line.split("=", 1)[1].strip().strip('"')
    return "?"


DOCKERFILE = """FROM {base}
ENV DEBIAN_FRONTEND=noninteractive PIP_BREAK_SYSTEM_PACKAGES=1 PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
RUN apt-get update && apt-get install -y --no-install-recommends python3 python3-pip python3-venv python-is-python3 \\
      git curl wget ca-certificates build-essential jq unzip zip sqlite3 less procps \\
    && rm -rf /var/lib/apt/lists/*
RUN (command -v node && command -v npm) || (curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \\
      && apt-get install -y nodejs && rm -rf /var/lib/apt/lists/*)
WORKDIR /work
"""

BOOT = r"""set -e
if [ "$(id -u)" != 0 ]; then echo "need root (sudo -n)"; exit 3; fi
mkdir -p /opt/aidd-agent /etc/aidd-agent /srv/aidd
umask 077
echo "$AIDD_SECRET_B64" | base64 -d > /etc/aidd-agent/secret
umask 022
echo "$AIDD_AGENT_B64" | base64 -d > /opt/aidd-agent/agent.py
echo "$AIDD_DOCKERFILE_B64" | base64 -d > /opt/aidd-agent/Dockerfile
if ! command -v docker >/dev/null 2>&1; then
  curl -fsSL https://get.docker.com | sh >/tmp/aidd-docker-install.log 2>&1
fi
systemctl enable --now docker >/dev/null 2>&1 || (dockerd >/var/log/dockerd.log 2>&1 &)
cat > /etc/systemd/system/aidd-agent.service <<'UNIT'
[Unit]
Description=AIDD sandbox agent
After=docker.service network-online.target
[Service]
ExecStart=/usr/bin/python3 /opt/aidd-agent/agent.py
Restart=always
RestartSec=3
[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable aidd-agent >/dev/null 2>&1
systemctl restart aidd-agent
# the base image: built in the background (several minutes on 1 vCPU), /health says when it is there
if ! docker image inspect aidd-sandbox:latest >/dev/null 2>&1 || [ "$AIDD_REBUILD" = 1 ]; then
  if ! pgrep -f "docker build -t aidd-sandbox" >/dev/null; then
    nohup docker build -t aidd-sandbox:latest /opt/aidd-agent >/var/log/aidd-image.log 2>&1 &
  fi
fi
echo BOOT-OK
"""


@dataclass
class Vm:
    name: str
    key: str
    machine: str = ""
    state: str = "?"
    url: str = ""  # the agent's published port
    token: str = ""  # its private port token
    secret: str = ""  # the agent's own secret
    agent_ok: bool = False
    image: bool = False
    version: str = ""
    boxes: list = field(default_factory=list)
    mem_free_mb: int = 0
    leases: set = field(default_factory=set)
    note: str = ""
    booting: float = 0.0

    @property
    def ready(self) -> bool:
        return self.state == "running" and self.agent_ok and self.image and bool(self.url)

    def public(self) -> dict:
        return {"name": self.name, "state": self.state, "ready": self.ready, "agent": self.agent_ok,
                "image": self.image, "leases": len(self.leases), "boxes": len(self.boxes),
                "mem_free_mb": self.mem_free_mb, "note": self.note}


_VMS: dict[str, Vm] = {}
_LOCK = asyncio.Lock()
_CLIENT: httpx.AsyncClient | None = None


def _client() -> httpx.AsyncClient:
    global _CLIENT
    if _CLIENT is None:
        _CLIENT = httpx.AsyncClient(timeout=httpx.Timeout(60, connect=15))
    return _CLIENT


def keys_path() -> Path:
    return Path(str(get_settings().SANDBOX_VM_KEYS or "/etc/aidd/sandbox-keys.json"))


_KEYS_SEEN: list = [None]


def _load_keys() -> dict[str, str]:
    path = keys_path()
    try:
        raw = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:  # unreadable for the service user, or not JSON: say so once
        if _KEYS_SEEN[0] != f"err:{exc}":
            _KEYS_SEEN[0] = f"err:{exc}"
            logger.warning("Sandbox VMs: cannot read %s: %s", path, exc)
        return {}
    out = {}
    for name, v in (raw or {}).items():
        key = v.get("key") if isinstance(v, dict) else v
        if isinstance(key, str) and key.strip():
            out[str(name)] = key.strip()
    if _KEYS_SEEN[0] != sorted(out):
        _KEYS_SEEN[0] = sorted(out)
        logger.warning("Sandbox VMs: %d key(s) in %s: %s", len(out), path, ", ".join(sorted(out)) or "-")
    return out


def _load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return {}


def _save_state() -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    old = _load_state()
    old["vms"] = {v.name: {"machine": v.machine, "url": v.url, "token": v.token, "secret": v.secret}
                  for v in _VMS.values()}
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(old, indent=1))
    os.chmod(tmp, 0o600)
    os.replace(tmp, STATE_FILE)


def save_boxes(boxes: dict) -> None:
    """Which box lives on which VM (for a server restart): {workspace: {"vm", "box"}}."""
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    st = _load_state()
    st["boxes"] = boxes
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=1))
    os.chmod(tmp, 0o600)
    os.replace(tmp, STATE_FILE)


def saved_boxes() -> dict:
    return _load_state().get("boxes") or {}


def sync_config() -> list[Vm]:
    """The VMs of the keys file (new keys appear, removed ones go), with what state.json remembers."""
    keys = _load_keys()
    st = (_load_state().get("vms") or {})
    for name in list(_VMS):
        if name not in keys:
            _VMS.pop(name)
    for name, key in sorted(keys.items()):
        vm = _VMS.get(name)
        if vm is None:  # first look: what the last start remembered
            s = st.get(name) or {}
            _VMS[name] = Vm(name=name, key=key, machine=s.get("machine", ""), url=s.get("url", ""),
                            token=s.get("token", ""), secret=s.get("secret", ""))
        elif vm.key != key:  # another account: its machine, port and agent are new
            _VMS[name] = Vm(name=name, key=key)
    return list(_VMS.values())


def vms() -> list[Vm]:
    return [_VMS[n] for n in sorted(_VMS)]


def enabled() -> bool:
    return bool(_VMS) or bool(_load_keys())


# ------------------------------------------------------------------ Instabox API

async def api(vm: Vm, method: str, path: str, body: dict | None = None, timeout: float = 60) -> tuple[int, dict]:
    headers = {"X-API-Key": vm.key, "Accept": "application/json"}
    if method in ("POST", "PUT", "PATCH", "DELETE"):
        headers["Idempotency-Key"] = secrets.token_hex(12)
    try:
        r = await _client().request(method, API + path.replace("{id}", vm.machine), json=body, headers=headers,
                                    timeout=timeout)
    except httpx.HTTPError as exc:
        return 0, {"error": {"code": "network", "message": str(exc)[:200]}}
    try:
        data = r.json() if r.content else {}
    except ValueError:
        data = {"raw": r.text[:300]}
    return r.status_code, data if isinstance(data, dict) else {"items": data}


async def _machine_id(vm: Vm) -> bool:
    if vm.machine:
        return True
    st, b = await api(vm, "GET", "/v1/machines")
    items = b.get("machines") or b.get("data") or b.get("items") or []
    if st != 200 or not items:
        vm.note = f"no machine in the account ({st})"
        return False
    vm.machine = items[0]["id"]
    _save_state()
    return True


async def exec_on(vm: Vm, cmd: str, *, stdin: str | None = None, timeout: int = 60,
                  env: dict | None = None) -> tuple[int, str]:
    body = {"cmd": cmd, "timeoutSeconds": timeout, "noHistory": True}
    if stdin is not None:
        body["stdin"] = stdin
    if env:
        body["env"] = env
    st, b = await api(vm, "POST", "/v1/machines/{id}/exec", body, timeout=timeout + 30)
    if st != 200:
        return -1, f"exec {st}: {str(b.get('error') or b)[:300]}"
    out = (b.get("stdout") or "") + (b.get("stderr") or "")
    return int(b.get("exitCode") if b.get("exitCode") is not None else -1), out


def _ts(s) -> float | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


# ------------------------------------------------------------------ the agent on the VM

def agent_headers(vm: Vm) -> dict:
    return {"Authorization": f"Bearer {vm.token}", "X-Aidd-Secret": vm.secret}


async def agent_call(vm: Vm, method: str, path: str, *, timeout: float = 60, **kw) -> httpx.Response:
    headers = {**agent_headers(vm), **kw.pop("headers", {})}
    return await _client().request(method, vm.url.rstrip("/") + path, headers=headers, timeout=timeout, **kw)


async def _health(vm: Vm) -> None:
    if not vm.url or not vm.token or not vm.secret:
        vm.agent_ok = False
        return
    try:
        r = await agent_call(vm, "GET", "/health", timeout=20)
        h = r.json() if r.status_code == 200 else {}
    except (httpx.HTTPError, ValueError):
        h = {}
    vm.agent_ok = bool(h.get("ok"))
    vm.image = bool(h.get("image"))
    vm.version = str(h.get("version") or "")
    vm.boxes = list(h.get("boxes") or [])
    vm.mem_free_mb = int(h.get("mem_free_mb") or 0)


async def _publish(vm: Vm) -> bool:
    st, b = await api(vm, "POST", "/v1/machines/{id}/ports",
                      {"port": AGENT_PORT, "access": "private", "name": "aidd-agent", "rotateToken": True})
    if st >= 300 or not b.get("url"):
        vm.note = f"publish port: {st} {str(b.get('error') or b)[:200]}"
        return False
    vm.url = b["url"]
    vm.token = b.get("token") or vm.token
    _save_state()
    return True


async def bootstrap(vm: Vm, rebuild: bool = False) -> bool:
    """Install / update the agent (+ Docker and the base image) through the Instabox exec API."""
    if time.time() - vm.booting < 600 and not rebuild:
        return False  # one setup at a time; the image build takes minutes
    vm.booting = time.time()
    if not vm.secret:
        vm.secret = secrets.token_urlsafe(32)
        _save_state()
    base = str(get_settings().SANDBOX_VM_BASE_IMAGE)
    env = {"AIDD_SECRET_B64": base64.b64encode(vm.secret.encode()).decode(),
           "AIDD_AGENT_B64": base64.b64encode(AGENT_FILE.read_bytes()).decode(),
           "AIDD_DOCKERFILE_B64": base64.b64encode(DOCKERFILE.format(base=base).encode()).decode(),
           "AIDD_REBUILD": "1" if rebuild else "0"}
    script = "\n".join(f"export {k}='{v}'" for k, v in env.items()) + "\n" + BOOT
    code, out = await exec_on(vm, 'cat > /tmp/aidd-boot.sh && if [ "$(id -u)" = 0 ]; then bash /tmp/aidd-boot.sh; '
                                  'else sudo -n bash /tmp/aidd-boot.sh; fi; rc=$?; rm -f /tmp/aidd-boot.sh; exit $rc',
                              stdin=script, timeout=600)
    if code != 0 or "BOOT-OK" not in out:
        vm.note = f"setup failed: {out[-300:]}"
        logger.warning("Sandbox VM %s: setup failed (%s): %s", vm.name, code, out[-800:])
        return False
    if not await _publish(vm):
        return False
    vm.note = "setup done, building the image" if not vm.image else ""
    logger.info("Sandbox VM %s: agent installed", vm.name)
    return True


# ------------------------------------------------------------------ keep awake (+ setup)

async def _rotate(vm: Vm) -> None:
    logger.info("Sandbox VM %s: suspend + resume before the run limit", vm.name)
    await api(vm, "POST", "/v1/machines/{id}/suspend", {}, timeout=120)
    for _ in range(30):
        st, b = await api(vm, "GET", "/v1/machines/{id}")
        if b.get("state") in ("suspended", "paused"):
            break
        await asyncio.sleep(3)
    await api(vm, "POST", "/v1/machines/{id}/resume", {}, timeout=120)


async def tend(vm: Vm) -> None:
    if not await _machine_id(vm):
        return
    st, m = await api(vm, "GET", "/v1/machines/{id}")
    if st != 200:
        vm.state, vm.note = f"api {st}", str(m.get("error") or "")[:200]
        if st in (401, 403, 404):
            vm.machine = ""
        return
    vm.state = str(m.get("state") or "?")
    now = time.time()
    cool = _ts(m.get("cooldownUntil"))
    if vm.state in ("suspended", "paused"):
        if cool and cool > now:
            vm.note = "cooldown"
            return
        path = "/v1/machines/{id}/wake" if m.get("autoSuspendedAt") else "/v1/machines/{id}/resume"
        s2, _ = await api(vm, "POST", path, {}, timeout=90)
        logger.info("Sandbox VM %s: %s -> %s", vm.name, vm.state, s2)
        return
    if vm.state == "stopped":
        if not (cool and cool > now):
            s2, _ = await api(vm, "POST", "/v1/machines/{id}/start", {}, timeout=90)
            logger.info("Sandbox VM %s: start -> %s", vm.name, s2)
        return
    if vm.state != "running":
        return
    await exec_on(vm, "true", timeout=10)  # counts as use
    start, mx = _ts(m.get("runStartedAt")), m.get("maxRunMinutes")
    if start is not None and mx is not None and mx >= 0:
        left = (start + mx * 60 - now) / 60
        soft = left < 15 and mx >= 480 and not vm.leases
        if left < 4 or soft:
            await _rotate(vm)
            return
    await _health(vm)
    if not vm.agent_ok or vm.version != agent_version():
        await bootstrap(vm)
        await _health(vm)
    elif not vm.image and time.time() - vm.booting > 1800:
        await bootstrap(vm, rebuild=False)  # the build died (no space? network?): try again
    if vm.ready:
        vm.note = ""


async def tend_all() -> None:
    sync_config()
    before = {vm.name: (vm.state, vm.ready, vm.note) for vm in vms()}
    results = await asyncio.gather(*(tend(vm) for vm in vms()), return_exceptions=True)
    for vm, res in zip(vms(), results):
        if isinstance(res, Exception):
            vm.note = f"{type(res).__name__}: {res}"[:300]
        now = (vm.state, vm.ready, vm.note)
        if before.get(vm.name) != now:  # only changes go to the log
            logger.warning("Sandbox VM %s: state=%s ready=%s agent=%s image=%s %s", vm.name, vm.state, vm.ready,
                           vm.agent_ok, vm.image, vm.note)


async def keep_awake_forever(every: float = 60) -> None:
    """Runs with the server while a keys file exists (checked every minute, so keys can be added live)."""
    from app.sandbox_vm import remote

    cleaned = False
    while True:
        try:
            if _load_keys():
                await tend_all()
                if not cleaned and any(v.agent_ok for v in vms()):
                    await remote.clean_orphans()
                    cleaned = True
        except Exception:
            logger.warning("Sandbox VMs: upkeep failed", exc_info=True)
        await asyncio.sleep(every)


# ------------------------------------------------------------------ leasing

async def lease(owner: str, prefer: str | None = None) -> Vm | None:
    slots = max(1, int(get_settings().SANDBOX_VM_SLOTS))
    async with _LOCK:
        if prefer and prefer in _VMS and _VMS[prefer].ready:
            _VMS[prefer].leases.add(owner)
            return _VMS[prefer]
        free = [v for v in vms() if v.ready and len(v.leases) < slots]
        if not free:
            return None
        vm = min(free, key=lambda v: (len(v.leases), -v.mem_free_mb))
        vm.leases.add(owner)
        return vm


def release(owner: str) -> None:
    for vm in _VMS.values():
        vm.leases.discard(owner)


def get(name: str) -> Vm | None:
    return _VMS.get(name)


def status() -> dict:
    sync_config()
    return {"keys_file": str(keys_path()), "vms": [v.public() for v in vms()],
            "slots": int(get_settings().SANDBOX_VM_SLOTS), "backend": str(get_settings().SANDBOX_BACKEND)}
