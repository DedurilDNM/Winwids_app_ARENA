"""Application configuration.

Reads settings from `.env` (next to this package's parent directory, i.e.
`server/.env`) or from real environment variables. On first run the
`FERNET_KEY` and `JWT_SECRET` values are auto-generated and persisted into
the `.env` file (chmod 600). No concrete external AI service is referenced
anywhere in the codebase - everything goes through `SERVICE_URL` /
`SERVICE_DISPLAY_NAME` / `ADAPTER_MODULE`.
"""

from __future__ import annotations

import os
import secrets
from functools import lru_cache
from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

SERVER_ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = SERVER_ROOT / ".env"
DATA_DIR = SERVER_ROOT / "data"


def _ensure_env_secrets() -> None:
    """Generate FERNET_KEY / JWT_SECRET on first run and persist them into .env.

    Existing values (in .env or real environment) are never overwritten.
    Empty placeholder lines like `FERNET_KEY=` are replaced in place, so the
    file never ends up with duplicate keys.
    """
    from cryptography.fernet import Fernet

    lines: list[str] = []
    if ENV_FILE.exists():
        lines = ENV_FILE.read_text(encoding="utf-8").splitlines()

    def _entry_value(line: str) -> tuple[str, str] | None:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            return None
        key, _, value = stripped.partition("=")
        return key.strip(), value.strip().strip('"').strip("'")

    existing: dict[str, str] = {}
    for line in lines:
        entry = _entry_value(line)
        if entry:
            existing[entry[0]] = entry[1]  # last wins, mirrors dotenv parsing

    missing = {
        "FERNET_KEY": Fernet.generate_key().decode(),
        "JWT_SECRET": secrets.token_urlsafe(48),
    }
    to_set = {
        key: value
        for key, value in missing.items()
        if not existing.get(key) and not os.environ.get(key)
    }
    if not to_set:
        try:
            if ENV_FILE.exists():
                ENV_FILE.chmod(0o600)
        except OSError:
            pass
        return

    new_lines: list[str] = []
    written: set[str] = set()
    for line in lines:
        entry = _entry_value(line)
        if entry and entry[0] in to_set and not entry[1]:
            # Replace the empty placeholder in place.
            new_lines.append(f"{entry[0]}={to_set[entry[0]]}")
            written.add(entry[0])
        else:
            new_lines.append(line)
    for key, value in to_set.items():
        if key not in written:
            new_lines.append(f"{key}={value}")

    ENV_FILE.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    try:
        ENV_FILE.chmod(0o600)
    except OSError:
        # Best effort on filesystems that do not support chmod (e.g. some dev mounts)
        pass


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(ENV_FILE),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- External AI service (never name a concrete service here) ---
    SERVICE_URL: str = "https://example.com"
    SERVICE_DISPLAY_NAME: str = "External AI Service"
    ADAPTER_MODULE: str = "app.adapters.generic.adapter"
    PROXY_URL: str = ""  # e.g. http://user:pass@host:port ; all service traffic goes through it

    # --- Secrets (auto-generated on first run) ---
    FERNET_KEY: str = ""
    JWT_SECRET: str = ""
    ADMIN_PASSWORD: str = ""  # used only when the very first admin is created

    # --- Infrastructure ---
    DATABASE_URL: str = f"sqlite+aiosqlite:///{DATA_DIR / 'app.db'}"
    REDIS_URL: str = "redis://localhost:6379/0"
    # Where projects run. "api" (default): inside the API process, which owns
    # the account browsers - live WebSocket events and the user can watch the
    # agents work over VNC. "arq": a separate worker process (no live events,
    # separate headless browsers) - only for multi-server setups.
    PROJECT_RUNNER: str = "api"
    # Projects that were running when the server stopped continue by themselves
    # after a restart (finished tasks are kept). false = mark them failed.
    AUTO_RESUME_INTERRUPTED: bool = True
    AUTO_RESUME_DELAY_SECONDS: float = 20
    # Chat turns (API department runs) cut off by a restart continue too, at most this many
    # times per turn: one that keeps bringing the server down is then failed instead of looping.
    AUTO_RESUME_MAX_PER_RUN: int = 3
    # Before a project starts / continues: check every account (browser, login,
    # chat setup, input) and calibrate the ones without a fresh calibration.
    PREFLIGHT_ENABLED: bool = True
    PREFLIGHT_CALIBRATION_MAX_AGE_HOURS: float = 72
    PREFLIGHT_PARALLEL: int = 2  # accounts checked at the same time (all share one IP)

    # CI (GitHub Actions) after every round: wait for the run of the latest commit
    CI_TIMEOUT_SECONDS: float = 1200
    CI_POLL_SECONDS: float = 15
    CI_START_TIMEOUT_SECONDS: float = 180
    GITHUB_API_URL: str = "https://api.github.com"

    # --- GitHub watcher / orchestration (Phase 3) ---
    # Optional server-side token for polling /status/*.md (public repos work
    # without one, rate-limited). A per-user ConnectorCredential overrides it.
    GITHUB_TOKEN: str = ""
    # where repositories are cloned from / pushed to (tests: a local folder of bare repositories)
    GITHUB_GIT_URL: str = "https://github.com"
    # GitHub API is not service traffic; proxy only if your network needs it.
    GITHUB_PROXY_URL: str = ""
    GITHUB_POLL_INTERVAL_SECONDS: int = 15
    TASK_TIMEOUT_SECONDS: int = 3600          # max wait for one agent task
    ORCHESTRATOR_TIMEOUT_SECONDS: int = 600   # wait_response timeout for orchestrator
    # Agents: give up when the service shows NO activity for this long (while it
    # works or the reply grows, the wait goes on, up to ADAPTER_MAX_REPLY_SECONDS).
    AGENT_TIMEOUT_SECONDS: int = 600
    # Session health cron runs every 5 minutes (arq cron in workers/settings.py).

    # --- VNC / noVNC (Phase 2) ---
    # Base URL the client should open for a VNC session. In production the path
    # /novnc is mapped by cloudflared/nginx to the local websockify instance.
    NOVNC_PUBLIC_BASE_URL: str = "http://127.0.0.1:6080"
    # Static files for the noVNC web client (Debian package `novnc`).
    NOVNC_WEB_ROOT: str = "/usr/share/novnc"
    WEBSOCKIFY_HOST: str = "127.0.0.1"
    WEBSOCKIFY_PORT: int = 6080
    XVFB_BASE_DISPLAY: int = 97          # per-account displays start here
    VNC_SHARED_DISPLAY: int = 99         # shared display used for background account restore
    VNC_BASE_RFB_PORT: int = 5901        # x11vnc ports start here
    VNC_WIDTH: int = 1600
    VNC_HEIGHT: int = 900
    # Test/CI only: skip Xvfb/x11vnc/noVNC, launch Camoufox headless.
    VNC_HEADLESS: bool = False

    # --- External AI service adapter (Phase 4) ---
    # CSS / Playwright selectors for interacting with the chat UI of the
    # external AI service. Adjust these to match your service's DOM. The
    # adapter never hard-codes a service name - everything is driven by
    # SERVICE_URL + these selectors.
    ADAPTER_INPUT_SELECTOR: str = "textarea, [contenteditable='true'], input[type='text']"
    ADAPTER_SEND_SELECTOR: str = "button[type='submit'], [aria-label*='send' i]"
    ADAPTER_MESSAGE_SELECTOR: str = "[role='article'], .message, .chat-message"
    ADAPTER_STATE_SELECTOR: str = "[aria-busy='true'], .generating, .loading, .error"
    ADAPTER_LOGIN_SELECTOR: str = "input[type='password'], [aria-label*='login' i]"
    # Also «logged out» when one of these is visible (a service shows them after a logout).
    ADAPTER_LOGGED_OUT_BUTTONS: str = ('button:text-is("Log in") || a:text-is("Log in") || '
                                       'button:text-is("Sign in") || a:text-is("Sign in")')
    # Auto-login (accounts with a login e-mail + password): the button that opens
    # the login form, the e-mail and password fields, the buttons that submit a
    # step (tried in order, "||"-separated; Enter is pressed first anyway).
    ADAPTER_LOGIN_OPEN_SELECTOR: str = ('button:text-is("Log in") || a:text-is("Log in") || '
                                        'button:has-text("Log in") || a:has-text("Log in")')
    ADAPTER_LOGIN_EMAIL_SELECTOR: str = ('input[type="email"], input[name="email"], input[autocomplete="email"], '
                                         'input[autocomplete="username"]')
    ADAPTER_LOGIN_PASSWORD_SELECTOR: str = 'input[type="password"]'
    ADAPTER_LOGIN_SUBMIT_SELECTOR: str = ('[role="dialog"] button[type="submit"] || button[type="submit"] || '
                                          'button:text-is("Continue") || [role="dialog"] button:text-is("Log in") || '
                                          'button:text-is("Log in")')
    # At most this many auto-login attempts per account per hour (then: ask a human).
    ADAPTER_AUTO_LOGIN_PER_HOUR: int = 2
    # Model check (accounts with a model set): before each task the model button
    # must show the model's name. ADAPTER_MODEL_CLICKS ("||"-separated, {model}
    # = the name) picks it; empty = the user picks it once in the account's browser.
    ADAPTER_MODEL_CHECK: bool = True
    # Pick the account's model automatically in the model picker (the button
    # showing a model name; a search box is used if present).
    ADAPTER_MODEL_AUTO: bool = True
    # Multi-select model lists: the option that clears the selection first.
    ADAPTER_MODEL_CLEAR_LABEL: str = "Deselect all"
    # Empty model list on a fresh page: try this many recent chats (each switched to our
    # mode/modality first), then a new chat, until the model can be picked.
    ADAPTER_MODEL_HISTORY_TRIES: int = 4
    # If the model still cannot be chosen: pause and ask a human («нужна помощь») to pick
    # it in the account's browser (once per browser session: the tab is reused).
    ADAPTER_MODEL_ASK_HUMAN: bool = True
    # Chat toolbar setup by visible labels, before every new chat:
    # ADAPTER_CHAT_MODE - the mode to select (e.g. Chat); ADAPTER_CHAT_MODES - all
    # labels the mode button can show; ADAPTER_MODALITY - the option of the menu
    # next to it (e.g. Code). Empty = do not touch.
    ADAPTER_CHAT_MODE: str = ""
    ADAPTER_CHAT_MODES: str = "Chat,Agent"
    ADAPTER_MODALITY: str = ""
    # If the model list is empty on a fresh page: open the latest chat and a new
    # one inside the app. Found automatically; these override the search.
    ADAPTER_SIDEBAR_SELECTOR: str = ""
    ADAPTER_HISTORY_LINK_SELECTOR: str = ""
    ADAPTER_NEW_CHAT_SELECTOR: str = ""
    ADAPTER_SIDEBAR_CLOSE_SELECTOR: str = ""
    ADAPTER_MODEL_CLICKS: str = ""
    # Extra selector that must appear before the chat is considered ready
    # (empty = skip this check).
    ADAPTER_READY_SELECTOR: str = ""
    # Optional: a button in a pop-up the service shows on send (e.g. a one-time
    # agreement). If it is visible after sending, the adapter clicks it and
    # sends again. Find it with `python -m app.tools.adapter_probe`.
    ADAPTER_DIALOG_ACCEPT_SELECTOR: str = ""
    # Optional clicks done in every new chat before the first message, in order,
    # separated by "||" - e.g. open a mode menu, then pick an option:
    # button[aria-label="Mode"] || [role="option"]:has-text("Agent")
    ADAPTER_SETUP_CLICKS: str = ""
    # URL that opens a NEW chat. Empty = SERVICE_URL. Placeholders: {base}, {chat_ref}.
    ADAPTER_NEW_CHAT_URL: str = ""
    # Captcha / pop-up / logout during a task: the task PAUSES and the user is
    # notified («нужна помощь»). 0 = wait for the human without a time limit
    # (until the project is stopped); > 0 = give up after that many seconds.
    ADAPTER_CAPTCHA_WAIT_SECONDS: float = 0
    # Longest total wait for one reply while the service keeps working (pauses
    # for a human do not count).
    ADAPTER_MAX_REPLY_SECONDS: float = 3600
    # A reply that stopped changing but does not look finished (an agent between
    # steps: no STATUS line yet) is taken only after this many seconds unchanged.
    ADAPTER_INCOMPLETE_SETTLE_SECONDS: float = 120
    # A reply that shows no new text for this long («thinking» forever): reload
    # the chat in place and read it again (the answer is often already there). 0 = off.
    ADAPTER_STUCK_REFRESH_SECONDS: float = 300
    # No message matches ADAPTER_MESSAGE_SELECTOR (e.g. another chat mode): read
    # the blocks right after our own sent message as the reply.
    ADAPTER_REPLY_FALLBACK: bool = True
    # Read a finished reply with its «copy» button (the whole answer, as markdown); the
    # page reader is the fallback. ADAPTER_COPY_SELECTOR: that button, if the guess fails.
    # --- API department: the common key pool -------------------------------------------
    # limited keys are re-checked this often (sooner if the provider gave Retry-After)
    KEYPOOL_CHECK_SECONDS: float = 300
    KEYPOOL_INVALID_CHECK_SECONDS: float = 3600
    KEYPOOL_TICK_SECONDS: float = 15
    KEYPOOL_MAX_PARALLEL_PER_KEY: int = 4  # 0 = unlimited
    KEYPOOL_MAX_WAIT_SECONDS: float = 1800  # every key limited: wait this long for one to come back
    KEYPOOL_CHECKER_ENABLED: bool = True
    # keys that are only busy (MAX_PARALLEL calls in flight, e.g. a slow local model): wait this long
    # before the call gives up - busy is not a limit and does not move the turn to another model sooner
    KEYPOOL_BUSY_WAIT_SECONDS: float = 900
    # a lease not released after this long stops counting as «in flight» (a release lost on a dropped
    # connection must not leave the key «busy» for good)
    KEYPOOL_LEASE_STALE_SECONDS: float = 1200
    # free models only: models that cost money (a price in the service's list, a 402 «requires credits»,
    # Gemini's «limit: 0» free tier) are left out of the model lists, the picker and the auto fallback
    MODELS_FREE_ONLY: bool = True
    PAID_MODELS_FILE: Path = DATA_DIR / "paid_models.json"  # what calls taught: these models cost money
    # --- Radar: AI news and the catalogue of API services (app/radar) ---
    # One background task reads the sources (RSS, OpenRouter's model list, the limit pages of
    # providers) with conditional GETs; nothing new costs a 304. RADAR_FILE keeps the state.
    RADAR_ENABLED: bool = True
    RADAR_REFRESH_MINUTES: int = 60
    RADAR_FIRST_DELAY_SECONDS: float = 45  # after startup, so a restart never slows the app down
    RADAR_MANUAL_MIN_SECONDS: float = 120  # «refresh now» at most this often
    RADAR_KEEP_DAYS: int = 45
    RADAR_MAX_ITEMS: int = 400
    RADAR_FILE: Path = DATA_DIR / "radar.json"
    # --- Web search for the agents (app/websearch): the user's search keys (Settings → «Поиск»)
    # in the catalogue's order, the next one when a key is out of quota; DuckDuckGo last ---
    SEARCH_TIMEOUT_SECONDS: float = 20  # one service's answer
    SEARCH_LIMIT_HOURS: float = 6  # a key out of quota is tried again after this
    SEARCH_RATE_LIMIT_SECONDS: float = 90  # ... and after a short rate limit (without Retry-After)
    SEARCH_DUCKDUCKGO: bool = True  # no key needed; may ask a busy server for a captcha
    SEARCH_EXA_TYPE: str = "auto"  # auto | fast | lite (lite: ~2,500 free searches a month instead of ~1,400)
    # --- API department: agents ---
    AGENT_MAX_TURNS: int = 60  # model calls per agent
    AGENT_MAX_DEPTH: int = 1  # 1 = only the lead starts sub-agents
    AGENT_MAX_PARALLEL: int = 4  # sub-agents working at the same time in one run
    AGENT_BASH_TIMEOUT_SECONDS: float = 120
    # every key of a role's provider limited this long -> the role's next fallback model takes over
    AGENT_FALLBACK_AFTER_SECONDS: float = 60
    # Claude Code engine: when every key of the model's provider is limited and the role has no
    # fallback left, the strongest model of another provider with a free key takes over the turn
    ENGINE_AUTO_FALLBACK: bool = True
    # a model the turn moved away from (limit, a paid model, an empty answer) is not taken back for this
    # long, doubled on every repeat: no ping-pong between two limited models
    ENGINE_ROUTE_COOLDOWN_SECONDS: float = 600
    # the auto fallback checks a candidate with a tiny tool call before handing it the turn (30 min cache)
    ENGINE_PROBE_FALLBACKS: bool = True
    # Claude Code's small/fast model (titles, summaries of fetched pages, quick checks): «auto» = the
    # strongest Groq model when there is a Groq key (its free tier is fast, and the main model's limits
    # are kept for the work), «off» = the role's model as before, or «provider:model»
    ENGINE_SMALL_MODEL: str = "auto"
    # tokens one request may hold per provider (free-tier tokens-per-minute caps): a Claude Code
    # request (~15-25k tokens) is not sent where it cannot fit. «provider:tokens,...»; a 413 teaches more
    ENGINE_PROVIDER_TOKEN_CAPS: str = "groq:12000"
    # Arena API: offer its direct models too (they need the «All models» balance); off = the router only
    ARENA_DIRECT_MODELS: bool = False
    AGENT_BASH_SANDBOX: str = "auto"  # auto (bwrap when installed) | bwrap (required) | off
    AGENT_SCREENSHOT_CHROMIUM: str = ""  # a Chromium binary for agent screenshots; empty = Playwright's, else Camoufox
    # Claude Code as the engine of the chats (app/engine): auto = when installed and the lead's
    # aggregator speaks the Anthropic API; claude_code = always; native = the built-in agents
    ENGINE: str = "auto"
    ENGINE_CLAUDE_BIN: str = ""  # empty: `claude` on PATH or ~/.local/bin/claude
    ENGINE_CALLBACK_URL: str = "http://127.0.0.1:8000"  # how Claude Code reaches this server (the model proxy)
    ENGINE_MAX_MINUTES: int = 120  # one turn at most
    ENGINE_DISABLE_BETAS: bool = False  # for aggregators that reject Anthropic beta headers
    # Claude Code compacts the conversation past this many tokens. A model name it does not know
    # (an aggregator's) makes it assume a 1M window and resend up to ~900k tokens with every step.
    ENGINE_AUTOCOMPACT_TOKENS: int = 160000
    # --- «Super agent» chat mode (app/agents/super_agent.py): the lead plans with acceptance criteria,
    # the user approves, then executors build the parts in parallel in their own copies of the project,
    # each part is tested and reviewed (sent back for rework), hard parts are built twice on different
    # models and a judge picks, the lead merges and reports with a live preview ---
    SUPER_PARALLEL: int = 3  # executors at the same time (2-4)
    SUPER_MAX_PARTS: int = 4  # parts in one plan
    SUPER_REVIEW_ROUNDS: int = 2  # a part sent back for rework at most this often
    SUPER_CANDIDATES: bool = True  # a «hard» part: two executors on different models + a judge
    SUPER_MAX_HOURS: float = 10  # the whole execution at most
    SUPER_STEP_MINUTES: int = 180  # one agent's step (an executor's build) at most
    SUPER_STEP_RETRIES: int = 2  # a step the model API cut off (blocked, down, limited) runs again this often
    SUPER_STEP_RETRY_SECONDS: float = 120  # ... after this pause (x2 the second time)
    SUPER_KEEP_COPIES: bool = False  # keep the executors' copies after the run (debugging)
    DISK_MIN_FREE_GB: float = 1.5  # an agent turn/step does not start with less free space on the data disk (0 = off)
    # one download cache for every chat (DATA_DIR/cache: Playwright browsers, pip, npm, uv) instead of a copy
    # in each chat's .home - a chat that ran Playwright kept ~0.7-1 GB of browsers of its own
    AGENT_SHARED_CACHE: bool = True
    DISK_HOUSEKEEPING_MINUTES: int = 30  # how often the server frees what it can (0 = off), first pass at startup
    DISK_IDLE_CHAT_DAYS: int = 14  # a chat untouched this long loses its rebuildable folders (node_modules, .venv...)
    DISK_SUPER_COPIES_HOURS: int = 24  # copies left by a finished/failed «Super agent» run are removed after this
    # --- Sandbox VMs (app/sandbox_vm): «Super agent» sandboxes run their commands and services in a Docker
    # container on a dedicated Instabox VM (sbxNN), removed after the task; the VMs are kept awake.
    # auto = a VM when one is free, else locally in bwrap; vm = the same, warns when none is free; local = never
    SANDBOX_BACKEND: str = "auto"
    SANDBOX_VM_KEYS: str = "/etc/aidd/sandbox-keys.json"  # {"sbx01": {"key": "<Instabox API key>"}, ...}
    SANDBOX_VM_SLOTS: int = 2  # sandboxes on one VM at once
    SANDBOX_VM_MEMORY: str = "3g"  # one container's memory cap
    SANDBOX_VM_BASE_IMAGE: str = "mcr.microsoft.com/playwright:v1.49.1-noble"  # Node + Chromium; Python added
    # --- Live previews of services the agents build (app/agents/preview.py) ---
    PREVIEW_ENABLED: bool = True
    PREVIEW_IDLE_MINUTES: int = 180  # a preview nobody opened this long is stopped (it starts again on open)
    PREVIEW_MAX_RUNNING: int = 4  # services at once: the least recently used one stops first
    PREVIEW_START_SECONDS: int = 120  # how long a service may take to answer after the start
    PREVIEW_LINK_HOURS: int = 12  # a preview link works this long
    ADAPTER_COPY_READER: bool = True
    ADAPTER_COPY_SELECTOR: str = ""
    # How often the «pulse» of a waiting agent is sent to the app (seconds).
    ADAPTER_PROGRESS_SECONDS: float = 10
    # One server IP for all accounts: at least this long between page loads (all accounts
    # together); a «rate limited» page (Cloudflare 1015) pauses everyone, then reloads.
    ADAPTER_MIN_NAV_INTERVAL_SECONDS: float = 2.0
    ADAPTER_RATE_LIMIT_WAIT_SECONDS: float = 120
    ADAPTER_RATE_LIMIT_MAX_WAIT_SECONDS: float = 1800
    # Reuse the account's chat tab: a new chat via the site's «new chat» button (no page load).
    ADAPTER_REUSE_TAB: bool = True
    # Save IndexedDB with the login session (experimental in Playwright; some sites'
    # data cannot be restored later and blocks the browser start). Cookies + localStorage
    # are enough to stay logged in.
    # The browser part (accounts in Camoufox, browser projects). Off by default: chats run on the
    # API department / Claude Code; some hosts forbid multi-account browser software.
    BROWSER_ENABLED: bool = False
    BROWSER_SAVE_INDEXEDDB: bool = False
    # After each reply: press Escape (closes rating/feedback panels) and click
    # ADAPTER_DISMISS_SELECTOR if it is visible.
    ADAPTER_AFTER_REPLY_ESCAPE: bool = True
    ADAPTER_DISMISS_SELECTOR: str = ""
    # Timing / resilience
    ADAPTER_POLL_INTERVAL_SECONDS: float = 2.0
    ADAPTER_NAVIGATE_TIMEOUT_SECONDS: float = 30.0
    ADAPTER_MAX_RETRIES: int = 3
    ADAPTER_RETRY_BACKOFF_SECONDS: float = 2.0

    # --- Tokens ---
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 15
    REFRESH_TOKEN_EXPIRE_DAYS: int = 30

    # --- HTTP / CORS ---
    # Comma-separated list. Dev default: localhost only. Prod: set to the client domain.
    CORS_ORIGINS: str = "http://localhost:5173,http://localhost:3000,http://127.0.0.1:5173"

    ENVIRONMENT: str = "development"

    # --- Web client (served by this API at /app/) ---
    WEB_ROOT: Path = SERVER_ROOT.parent / "web"  # the classic client, at /classic/
    UI_ROOT: Path = SERVER_ROOT.parent / "ui"  # the main client (desktop design, phone layout), at /app/
    DOWNLOADS_ROOT: Path = SERVER_ROOT / "data" / "downloads"  # the desktop app builds (deploy/build-desktop.sh)

    @field_validator("DATABASE_URL", mode="before")
    @classmethod
    def _default_database_url(cls, value: object) -> object:
        # Allow an empty DATABASE_URL in .env to mean "use the default".
        if value is None or (isinstance(value, str) and not value.strip()):
            return f"sqlite+aiosqlite:///{DATA_DIR / 'app.db'}"
        return value

    @field_validator("GITHUB_API_URL", mode="before")
    @classmethod
    def _default_github_api_url(cls, value: object) -> object:
        if value is None or (isinstance(value, str) and not value.strip()):
            return "https://api.github.com"
        return value

    @property
    def cors_origin_list(self) -> list[str]:
        return [origin.strip() for origin in self.CORS_ORIGINS.split(",") if origin.strip()]


@lru_cache
def get_settings() -> Settings:
    _ensure_env_secrets()
    return Settings()
