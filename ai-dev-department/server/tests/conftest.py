"""Pytest fixtures.

Isolated environment, set BEFORE any app module is imported:
- temp SQLite database
- VNC_HEADLESS=true (no Xvfb/x11vnc needed)
- deterministic ADMIN_PASSWORD
- example.com as SERVICE_URL (never contacted: Camoufox is faked)
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

SERVER_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SERVER_ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="aidd-test-"))

os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_TMP / 'test.db'}"
os.environ["VNC_HEADLESS"] = "true"
os.environ["ADMIN_PASSWORD"] = "admin-test-pass"
os.environ["SERVICE_URL"] = "https://example.com"
os.environ["PROXY_URL"] = "http://user:pass@1.2.3.4:8080"  # parsed, never dialed (fake browser)
os.environ["NOVNC_PUBLIC_BASE_URL"] = "http://127.0.0.1:6080"
os.environ["GITHUB_TOKEN"] = ""  # never use a real token from the developer environment
os.environ["AUTO_RESUME_INTERRUPTED"] = "false"  # tests decide themselves (see test_projects)
os.environ["ADAPTER_MIN_NAV_INTERVAL_SECONDS"] = "0"  # no pacing between page loads in tests (own tests below)
os.environ["ENGINE"] = "native"  # the built-in agents unless a test picks Claude Code (test_engine)
os.environ["BROWSER_ENABLED"] = "true"  # the browser tests use a fake Camoufox
os.environ["RADAR_ENABLED"] = "false"  # no network: test_radar drives the radar with a fake transport
os.environ["RADAR_FILE"] = str(_TMP / "radar.json")
os.environ["SANDBOX_VM_KEYS"] = str(_TMP / "sandbox-keys.json")  # none: sandboxes stay local (test_sandbox_vm)

os.environ["PAID_MODELS_FILE"] = str(_TMP / "paid_models.json")
os.environ["ENGINE_PROBE_FALLBACKS"] = "false"  # no tiny check calls before a switch (test_engine turns it on)
os.environ["ENGINE_SMALL_MODEL"] = "off"  # Claude Code's small model stays the role's (test_engine checks auto)
os.environ["MODELS_FREE_ONLY"] = "false"  # the catalogues of the tests carry prices; test_free_models turns it on
os.environ["DISK_HOUSEKEEPING_MINUTES"] = "0"  # never clean the real data/ folder from tests
os.environ["TEST_DB_PATH"] = str(_TMP / "test.db")


# Reset the in-memory rate limiter before every test so login/register rate
# limits don't accumulate across test files in one pytest session.
import pytest as _pytest  # noqa: E402


@_pytest.fixture(autouse=True)
def _reset_rate_limiter():
    from app.deps import limiter

    limiter._storage.reset()


@_pytest.fixture(autouse=True)
def _reset_learned_model_limits():
    """What one test taught the proxy and the key pool (a context too small, a paid model, a model
    blocked on a key, a checked fallback) must not leak into the next one."""
    from app.agents import paid
    from app.agents.keypool import key_pool
    from app.engine import proxy

    for d in (proxy._CTX_TOO_BIG, proxy._PROBED, proxy._LEARNED_CAPS, key_pool._model_blocks):
        d.clear()
    paid.forget_all()
    yield
