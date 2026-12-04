#!/usr/bin/env python3
"""AIDD outside guard: runs every minute on a separate VPS (systemd timer), standard library only.

The on-VM watchdog (deploy/fix-1033.sh) restarts a stuck app or tunnel, but it cannot help when the
Instabox VM itself is paused, stopped or frozen. This guard looks from outside:

  1. Instabox API: a paused/suspended VM is woken or resumed, a stopped one is started (unless in cooldown).
  2. Keep-awake (KEEP_AWAKE=1): a no-op command through the API every run counts as «use», so the VM is not
     paused for idleness; before the run limit it is suspended and resumed at once (a requested pause owes no
     cooldown, memory and processes survive it).
  3. The public address (AIDD_URL/health): after FAILS_BEFORE_FIX failed checks in a row (502, Cloudflare
     1033/530, timeout) the app and tunnels are restarted on the VM through the API; if the VM does not even run
     a command, after FAILS_BEFORE_REBOOT checks it is stopped and started again (at most once per
     REBOOT_COOLDOWN_MIN). Chat turns cut off by the restart continue by themselves (AUTO_RESUME_INTERRUPTED).

It opens no ports and changes no firewall or network settings: only outgoing HTTPS (safe next to a VPN).
A Tailscale address (*.ts.net, tailnet only) cannot be opened from the VPS: then the same check runs on the
VM itself through the API (CHECK_FROM=vm; auto for *.ts.net), so the VPS does not have to join the tailnet.
Config: /etc/aidd-vps-guard.env (IB_KEY, IB_MACHINE optional, AIDD_URL). Log: journalctl -t aidd-vps-guard
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

API = os.environ.get("IB_API", "https://api.instabox.sh")
STATE_PATH = os.environ.get("STATE_PATH", "/var/lib/aidd-vps-guard/state.json")


def cfg(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def log(msg: str) -> None:
    print(msg, flush=True)


def load_state() -> dict:
    try:
        with open(STATE_PATH) as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state: dict) -> None:
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_PATH)


def ts(s) -> float | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def api(method: str, path: str, body: dict | None = None, timeout: float = 60) -> tuple[int, dict]:
    h = {"X-API-Key": cfg("IB_KEY"), "Accept": "application/json"}
    if method != "GET":
        h["Idempotency-Key"] = os.urandom(12).hex()
    data = None
    if body is not None:
        h["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    req = urllib.request.Request(API + path, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            t = r.read()
            return r.status, (json.loads(t) if t else {})
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {}
    except Exception as e:  # network
        return 0, {"error": {"code": "network", "message": str(e)[:200]}}


def machine_id(state: dict) -> str | None:
    if cfg("IB_MACHINE"):
        return cfg("IB_MACHINE")
    if state.get("machine"):
        return state["machine"]
    st, b = api("GET", "/v1/machines")
    items = b.get("machines") or b.get("data") or b.get("items") or (b if isinstance(b, list) else [])
    if st != 200 or not items:
        log(f"no machine found through the API ({st})")
        return None
    state["machine"] = items[0]["id"]
    return state["machine"]


def http_code(url: str, timeout: float = 25) -> int:
    req = urllib.request.Request(url, headers={"User-Agent": "aidd-vps-guard", "Cache-Control": "no-cache"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:
        return 0


def internet_ok() -> bool:
    """The VPS itself is online (else a failed check says nothing about AIDD)."""
    return any(0 < http_code(u, 10) < 500 for u in
               ("https://www.cloudflare.com/cdn-cgi/trace", "https://api.instabox.sh/"))


# what runs on the VM when its public address is down: the app if its own /health fails, and both tunnel copies
# what runs on the VM when its public address is down: the app if its own /health fails, then whatever carries
# the address: the Cloudflare tunnel copies, or Caddy + Tailscale
FIX_CMD = ("ok=0; curl -fsS -m 15 http://127.0.0.1:8000/health >/dev/null 2>&1 && ok=1; "
           "[ $ok = 1 ] || sudo systemctl restart aidd; "
           "for u in cloudflared-aidd-2 cloudflared-aidd cloudflared caddy tailscaled; do "
           "systemctl cat $u >/dev/null 2>&1 && sudo systemctl restart $u && sleep 3; done; "
           "echo app_was_ok=$ok")


def site_root(url: str) -> str:
    """https://host/app/ (the address of the UI) -> https://host: /health is at the root."""
    parts = urllib.parse.urlsplit(url.strip())
    return f"{parts.scheme}://{parts.netloc}" if parts.scheme and parts.netloc else url.strip().rstrip("/")


def check_from_vm(url: str) -> bool:
    how = cfg("CHECK_FROM", "auto")
    host = urllib.parse.urlsplit(url).hostname or ""
    return how == "vm" or (how == "auto" and host.endswith(".ts.net"))


def site_code(url: str, mid: str | None) -> tuple[int, bool | None]:
    """HTTP code of url/health and whether the VM ran a command (None: not asked)."""
    if not check_from_vm(url):
        return http_code(f"{url}/health"), None
    if not mid:
        return 0, None
    cmd = f"curl -s -o /dev/null -w '%{{http_code}}' -m 20 '{url}/health'"
    st, b = api("POST", f"/v1/machines/{mid}/exec", {"cmd": cmd, "timeoutSeconds": 40, "noHistory": True},
                timeout=70)
    if st != 200:
        return 0, False
    out = (b.get("stdout") or "").strip()
    return (int(out) if out.isdigit() else 0), True


def run_once(now: float | None = None) -> dict:
    now = time.time() if now is None else now
    state = load_state()
    fails_fix = int(cfg("FAILS_BEFORE_FIX", "3"))
    fails_reboot = int(cfg("FAILS_BEFORE_REBOOT", "6"))
    reboot_cool = 60 * float(cfg("REBOOT_COOLDOWN_MIN", "20"))
    url = site_root(cfg("AIDD_URL"))
    mid = machine_id(state) if cfg("IB_KEY") else None
    m: dict = {}
    if mid:
        st, m = api("GET", f"/v1/machines/{mid}")
        if st != 200:
            log(f"Instabox API: {st} {(m.get('error') or {}).get('code', '')}")
            m = {}

    # 1) not running: wake / resume / start
    vm_state = m.get("state")
    cool = ts(m.get("cooldownUntil"))
    if vm_state and vm_state != "running":
        if cool and cool > now:
            log(f"VM is {vm_state}, in cooldown for {int((cool - now) / 60)} more min: cannot wake it yet")
        elif vm_state in ("suspended", "paused"):
            how = "wake" if m.get("autoSuspendedAt") else "resume"
            st, b = api("POST", f"/v1/machines/{mid}/{how}", {}, timeout=90)
            log(f"VM was {vm_state}: {how} -> {st} {(b.get('error') or {}).get('code', '')}")
        elif vm_state == "stopped":
            st, b = api("POST", f"/v1/machines/{mid}/start", {}, timeout=90)
            log(f"VM was stopped: start -> {st} {(b.get('error') or {}).get('code', '')}")
        state["fails"] = 0  # it is coming up: give it time before judging the address
        state["woken_at"] = now
        save_state(state)
        return state

    # 2) running: keep awake, and rotate before the run limit (pause + cooldown otherwise)
    exec_ok = None
    if vm_state == "running" and cfg("KEEP_AWAKE", "1") == "1":
        st, _ = api("POST", f"/v1/machines/{mid}/exec", {"cmd": "true", "timeoutSeconds": 10, "noHistory": True},
                    timeout=40)
        exec_ok = st == 200
        start, mx = ts(m.get("runStartedAt")), m.get("maxRunMinutes")
        if start and mx and mx > 0:
            left = (start + mx * 60 - now) / 60
            # the free plan grows the limit (up to 480) when the VM was in use: wait for that unless it is maxed
            if left < 4 or (left < 15 and mx >= 480):
                log(f"run limit in {left:.0f} min: suspend and resume (no cooldown, memory kept)")
                api("POST", f"/v1/machines/{mid}/suspend", {}, timeout=120)
                for _ in range(30):
                    if api("GET", f"/v1/machines/{mid}")[1].get("state") in ("suspended", "paused"):
                        break
                    time.sleep(3)
                st, _ = api("POST", f"/v1/machines/{mid}/resume", {}, timeout=120)
                log(f"resumed -> {st}")
                state["fails"] = 0
                state["woken_at"] = now
                save_state(state)
                return state

    # 3) the public address
    if not url:
        save_state(state)
        return state
    if now - float(state.get("woken_at", 0)) < 180:  # the VM is just back: AIDD needs a moment
        save_state(state)
        return state
    code, ran = site_code(url, mid)
    if ran is not None:
        exec_ok = ran
    if code == 200:
        if state.get("fails"):
            log(f"{url} is back (after {state['fails']} failed checks)")
        state["fails"] = 0
        save_state(state)
        return state
    if not internet_ok():
        log("the VPS itself is offline: not judging AIDD")
        save_state(state)
        return state
    state["fails"] = int(state.get("fails", 0)) + 1
    n = state["fails"]
    log(f"{url}/health -> HTTP {code or 'no answer'} (check {n})")
    if not mid:
        save_state(state)
        return state
    if n == fails_fix or (n > fails_fix and (n - fails_fix) % fails_fix == 0 and n < fails_reboot):
        st, b = api("POST", f"/v1/machines/{mid}/exec", {"cmd": FIX_CMD, "timeoutSeconds": 120, "noHistory": True},
                    timeout=180)
        out = (b.get("stdout") or "").strip()[-200:]
        log(f"restart app/tunnels on the VM -> {st} {out}")
        exec_ok = st == 200
        state["fixed_at"] = now
    if n >= fails_reboot and exec_ok is None:
        exec_ok = api("POST", f"/v1/machines/{mid}/exec", {"cmd": "true", "timeoutSeconds": 10, "noHistory": True},
                      timeout=40)[0] == 200
    if n >= fails_reboot and not exec_ok and now - float(state.get("rebooted_at", 0)) > reboot_cool:
        log("the VM does not run commands and the site stays down: stop + start")
        api("POST", f"/v1/machines/{mid}/stop", {}, timeout=120)
        for _ in range(40):
            if api("GET", f"/v1/machines/{mid}")[1].get("state") == "stopped":
                break
            time.sleep(3)
        st, b = api("POST", f"/v1/machines/{mid}/start", {}, timeout=120)
        log(f"start -> {st} {(b.get('error') or {}).get('code', '')}")
        state["rebooted_at"] = state["woken_at"] = now
        state["fails"] = 0
    save_state(state)
    return state


if __name__ == "__main__":
    if not cfg("AIDD_URL") and not cfg("IB_KEY"):
        sys.exit("set AIDD_URL and IB_KEY in /etc/aidd-vps-guard.env")
    run_once()
