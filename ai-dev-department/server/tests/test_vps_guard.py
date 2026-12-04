"""deploy/vps-guard: the outside guard wakes the AIDD VM, keeps it awake and restarts it when the site is down."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

PATH = Path(__file__).resolve().parents[2] / "deploy" / "vps-guard" / "aidd_vps_guard.py"
NOW = 1_800_000_000.0


@pytest.fixture()
def guard(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("aidd_vps_guard", PATH)
    g = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(g)
    monkeypatch.setattr(g, "STATE_PATH", str(tmp_path / "state.json"))
    for k, v in {"IB_KEY": "k", "IB_MACHINE": "m1", "AIDD_URL": "https://aidd.test", "KEEP_AWAKE": "1",
                 "FAILS_BEFORE_FIX": "3", "FAILS_BEFORE_REBOOT": "6", "REBOOT_COOLDOWN_MIN": "20"}.items():
        monkeypatch.setenv(k, v)
    g.calls, g.machine, g.site, g.exec_status = [], {"state": "running"}, 200, 200

    def api(method, path, body=None, timeout=60):
        g.calls.append((method, path.rsplit("/", 1)[-1] if method == "POST" else "get", (body or {}).get("cmd")))
        if method == "GET":
            return 200, dict(g.machine)
        if path.endswith("/exec"):
            return g.exec_status, {"stdout": "app_was_ok=0"}
        if path.endswith("/stop"):
            g.machine["state"] = "stopped"
        if path.endswith("/suspend"):
            g.machine["state"] = "suspended"
        return 200, {}

    monkeypatch.setattr(g, "api", api)
    monkeypatch.setattr(g, "http_code", lambda url, timeout=25: g.site if "aidd.test" in url else 200)
    monkeypatch.setattr(g.time, "sleep", lambda s: None)
    return g


def posts(g):
    return [c[1] for c in g.calls if c[0] == "POST"]


def test_a_healthy_vm_is_only_kept_awake(guard):
    guard.run_once(NOW)
    assert posts(guard) == ["exec"] and guard.calls[-1][2] == "true"


@pytest.mark.parametrize("state,auto,action", [("paused", "2026-01-01T00:00:00Z", "wake"),
                                               ("suspended", None, "resume"), ("stopped", None, "start")])
def test_a_sleeping_or_stopped_vm_is_brought_back(guard, state, auto, action):
    guard.machine = {"state": state, "autoSuspendedAt": auto}
    guard.run_once(NOW)
    assert posts(guard) == [action]


def test_no_wake_during_cooldown(guard):
    guard.machine = {"state": "paused", "cooldownUntil": "2030-01-01T00:00:00Z"}
    guard.run_once(NOW)
    assert posts(guard) == []


def test_the_vm_is_rotated_before_its_run_limit(guard):
    from datetime import datetime, timezone

    started = datetime.fromtimestamp(NOW - 118 * 60, timezone.utc).isoformat()
    guard.machine = {"state": "running", "runStartedAt": started, "maxRunMinutes": 120}
    guard.run_once(NOW)
    assert posts(guard) == ["exec", "suspend", "resume"]


def test_a_down_site_gets_the_app_restarted_then_a_dead_vm_is_rebooted(guard):
    guard.site = 530  # Cloudflare 1033
    for i in range(2):
        guard.run_once(NOW + 60 * i)
    assert all(c[2] in (None, "true") for c in guard.calls)  # the on-VM watchdog gets the first minutes
    guard.run_once(NOW + 120)
    assert any(c[2] and "systemctl restart aidd" in c[2] for c in guard.calls)
    guard.exec_status = 502  # the VM stops running commands
    guard.calls.clear()
    for i in range(3, 6):
        guard.run_once(NOW + 60 * i)
    assert posts(guard)[-2:] == ["stop", "start"]
    guard.machine["state"] = "running"
    guard.calls.clear()
    guard.run_once(NOW + 60 * 6)  # just started: no judging for 3 minutes, and no second reboot
    assert "stop" not in posts(guard)


def test_the_site_back_resets_the_count(guard):
    guard.site = 502
    guard.run_once(NOW)
    guard.run_once(NOW + 60)
    guard.site = 200
    assert guard.run_once(NOW + 120)["fails"] == 0


def test_a_tailscale_address_is_checked_from_the_vm(guard, monkeypatch):
    monkeypatch.setenv("AIDD_URL", "https://instabox-x.tail1.ts.net/app/")
    seen = []

    def api(method, path, body=None, timeout=60):
        if method == "GET":
            return 200, {"state": "running"}
        seen.append((body or {}).get("cmd"))
        return 200, {"stdout": "502" if "health" in (body or {}).get("cmd", "") else ""}

    monkeypatch.setattr(guard, "api", api)
    monkeypatch.setattr(guard, "http_code", lambda url, timeout=25: 200)  # the VPS itself is online
    for i in range(3):
        state = guard.run_once(NOW + 60 * i)
    assert any(c and "curl" in c and "https://instabox-x.tail1.ts.net/health" in c for c in seen)
    assert state["fails"] == 3 and any(c and "systemctl restart aidd" in c and "tailscaled" in c for c in seen)


def test_a_dead_vm_behind_tailscale_is_rebooted(guard, monkeypatch):
    monkeypatch.setenv("AIDD_URL", "https://instabox-x.tail1.ts.net/app/")
    monkeypatch.setenv("KEEP_AWAKE", "0")
    guard.exec_status = 502
    for i in range(6):
        guard.run_once(NOW + 60 * i)
    assert posts(guard)[-2:] == ["stop", "start"]
