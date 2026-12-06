"""The model proxy for the Claude Code engine.

Claude Code talks the Anthropic Messages API to ANTHROPIC_BASE_URL. That URL is this
server, with a per-run token in the path: /api/llm-proxy/<token>. For every request the
proxy finds the provider of the requested model, takes the freest key of the common pool
(«котёл»), and streams the provider's answer back unchanged. A key that hits a limit,
runs out of credits or is rejected leaves the pool and the request goes on with another
key - before a byte of the answer has been sent, so Claude Code never notices. When every
key of the provider is limited, the request goes to the role's fallback model, else to the
strongest model of a provider with a free key: same conversation, the turn goes on.

The token is random, lives only while its run does, and is the only way in: no user
session, no key is ever given to Claude Code.

The callbacks of the engine's MCP tools live under the same token:
POST /aidd/sendfile, /aidd/screenshot and /aidd/websearch (see app/engine/mcp_server.py).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import httpx
from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import JSONResponse, Response, StreamingResponse

from app.agents import llm
from app.agents.keypool import key_outcome, key_pool
from app.agents.llm import KEY_PROBLEMS, OK, RATE_LIMITED, REQUEST, TRANSIENT
from app.config import get_settings
from app.engine import translate

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/llm-proxy", tags=["engine"], include_in_schema=False)

HTTP_TRANSPORT = None  # tests: an httpx transport standing in for the providers
# providers that speak the Anthropic Messages API (base URL without /v1/messages)
ANTHROPIC_BASES = {"anthropic": "https://api.anthropic.com", "deepseek": "https://api.deepseek.com/anthropic",
                   "arena": "https://api.arena.ai"}
# request headers passed on to the provider (the key is put in by the proxy)
PASS_HEADERS = ("anthropic-version", "anthropic-beta", "content-type", "accept", "x-stainless-helper-method",
                "user-agent")  # Claude Code's own: some aggregators turn away unknown clients


# routers that pick a different model per request: thinking blocks in the history are signed by
# whichever model wrote them and another one rejects them (Arena: «The model request failed»)
STRIP_THINKING = ("arena",)

# OpenAI-protocol services with no Anthropic API (a «custom» key on one of them goes straight to translation)
OPENAI_ONLY_HOSTS = ("integrate.api.nvidia.com", "api.groq.com", "api.cerebras.ai", "generativelanguage.googleapis.com")


_LEARNED_CAPS: dict[str, int] = {}  # provider -> tokens a request was too big at (from a 413)


def estimate_tokens(raw: bytes) -> int:
    return max(1, len(raw) // 4)


def token_cap(provider: str) -> int | None:
    """How many tokens one request to this provider may hold, if known (free-tier TPM caps)."""
    caps = {}
    for part in str(getattr(get_settings(), "ENGINE_PROVIDER_TOKEN_CAPS", "") or "").split(","):
        name, _, num = part.strip().partition(":")
        if name and num.strip().isdigit():
            caps[name.strip()] = int(num)
    known = [c for c in (caps.get(provider), _LEARNED_CAPS.get(provider)) if c]
    return min(known) if known else None


def fits(provider: str, tokens: int) -> bool:
    cap = token_cap(provider)
    return cap is None or tokens <= cap


_OUT_LIMITS: dict[tuple[str, str], int] = {}  # (provider, model) -> tokens a minute it takes (input + max_tokens)
_CTX_TOO_BIG: dict[tuple[str, str], int] = {}  # (provider, model) -> a request this big did not fit its context

# what services answer when the conversation is longer than the model's context window
CONTEXT_WORDS = re.compile(r"context length|context_length|maximum context|context window|context size|"
                           r"prompt is too long|input is too long|too many (?:input )?tokens|reduce the length|"
                           r"exceeds the (?:available |maximum )?context|max_model_len|maximum input length", re.I)


def context_error(status: int, message: str) -> bool:
    return status in (400, 413, 422) and bool(CONTEXT_WORDS.search(message or ""))


def learn_context(provider: str, model: str, tokens: int) -> None:
    _CTX_TOO_BIG[(provider, model)] = min(tokens, _CTX_TOO_BIG.get((provider, model), tokens))


def fits_context(provider: str, model: str, tokens: int) -> bool:
    too_big = _CTX_TOO_BIG.get((provider, model))
    return too_big is None or tokens < too_big * 0.9


def limit_and_requested(detail: str) -> tuple[int, int] | None:
    """Groq: «... (TPM|ITPM): Limit 7000, Requested 20001 ...»."""
    found = re.search(r"limit\D{0,3}(\d{3,9})\D{1,5}requested\D{0,3}(\d{3,9})", detail, re.I)
    return (int(found.group(1)), int(found.group(2))) if found else None


def fitted_max_tokens(provider: str, model: str, payload: dict, input_tokens: int | None = None) -> int | None:
    """max_tokens that keeps input + max_tokens within the model's per-minute limit (Groq counts the
    asked-for output too: 3.6k of input + Claude Code's 16k max_tokens = «Requested 20001» > 7000)."""
    limit = _OUT_LIMITS.get((provider, model))
    if not limit:
        return None
    if input_tokens is None:  # our estimate: a bit generous, the exact count comes with a 413
        input_tokens = int(estimate_tokens(json.dumps(payload.get("messages") or [], ensure_ascii=False).encode()) * 1.3)
    room = limit - input_tokens - 64
    return room if room >= 1024 else None


def learn_cap(provider: str, tokens: int, detail: str) -> None:
    """A 413 «too large»: remember the provider's limit (Groq says «Limit 8000»), else just under this size."""
    if provider == "custom":  # «custom» is many aggregators (NVIDIA, a local model): one's limit is not another's
        return
    found = re.search(r"limit\D{0,3}(\d{3,8})", detail, re.I)
    cap = min(int(found.group(1)), tokens - 1) if found else tokens - 1  # below this request, whatever we estimate
    cap = max(1, cap)
    _LEARNED_CAPS[provider] = min(cap, _LEARNED_CAPS.get(provider, cap))


def too_large_message(provider: str, model: str, detail: str) -> str:
    """What the chat shows when a request does not fit the model's limit and no other model is left."""
    text = (f"Запрос не помещается в лимит модели {provider}:{model} (HTTP 413). "
            "Движок Claude Code шлёт ~15-25 тыс. токенов даже на «привет»")
    if provider == "groq" or "tokens per minute" in detail.lower() or "tpm" in detail.lower():
        text += ", а бесплатный Groq пропускает 6-12 тыс. токенов в минуту"
    return (text + ". Выберите для роли модель другого провайдера (или добавьте запасную), "
            f"либо встроенный движок. Ответ сервиса: {detail[:300]}")


def _host(url: str) -> str:
    return httpx.URL(url).host or url


def switch_reason(status: int, page: str | None, cdn: str = "", outcome: str = "") -> str:
    """Why the turn moves to another model, for the chat (short, no provider text)."""
    if page == "edge":
        return f"защита сайта{f' ({cdn})' if cdn else ''} не пустила запрос, HTTP {status}"
    if page in ("site", "denied"):
        return f"адрес ключа отвечает веб-страницей, а не API (HTTP {status})"
    if outcome == TRANSIENT:
        return f"сервис не отвечает (HTTP {status})" if status else "сервис не отвечает"
    return f"провайдер отклонил запрос (HTTP {status})"


def page_message(provider: str, model: str, target: str, status: int, page: str, title: str, cdn: str,
                 own_address: bool = True) -> str:
    """What the chat shows when a web page came instead of the API and no other model was left."""
    host, shown = _host(target), f" «{title}»" if title else ""
    if page == "edge":
        return (f"{host} не пустил запрос ({provider}:{model}): {cdn or 'защита сайта'} ответил веб-страницей{shown} "
                f"(HTTP {status}) вместо API. Ключ и адрес в порядке: защита сайта заблокировала IP этого сервера или "
                "сам запрос, либо требует проверку «не робот». Другой модели со свободным ключом не нашлось. "
                "Добавьте роли запасную модель другого провайдера; блок обычно снимается сам через несколько минут.")
    if page == "error":
        return f"{host} ({provider}:{model}) ответил страницей ошибки{shown} (HTTP {status}): сервис сейчас недоступен."
    if page == "denied":
        return (f"{host} ({provider}:{model}) не пускает этот сервер: веб-страница{shown} (HTTP {status}) вместо API. "
                "Проверьте адрес ключа в Настройках (нужен адрес API, обычно …/v1) и доступ к нему с сервера.")
    if not own_address:  # the address is ours (a provider of the catalogue), not the user's
        return (f"{host} ({provider}:{model}) ответил веб-страницей{shown} (HTTP {status}) вместо API: сервис, похоже, "
                "сменил адрес API или закрыт на обслуживание. Выберите для роли модель другого провайдера.")
    return (f"{host} ({provider}:{model}) ответил веб-страницей{shown} (HTTP {status}), а не API: у ключа указан адрес "
            "сайта. Укажите в Настройках адрес API из документации сервиса (обычно заканчивается на /v1).")


def anthropic_base(provider: str, base_url: str | None) -> str | None:
    """Where a key's Anthropic-format API lives, or None if the provider has none we know."""
    if provider in ANTHROPIC_BASES:
        return ANTHROPIC_BASES[provider]
    if provider == "freellmapi":  # it serves /v1/messages at its origin
        from app.agents.providers import PROVIDERS

        base_url = base_url or PROVIDERS["freellmapi"].base_url
    if base_url:  # «custom» and other OpenAI-compatible aggregators: many serve /v1/messages too
        base = base_url.rstrip("/")
        if any(h in base for h in OPENAI_ONLY_HOSTS):  # known to have no /v1/messages: translate right away
            return None
        return base[:-3] if base.endswith("/v1") else base
    return None


@dataclass
class RunAccess:
    user_id: int
    run_id: int
    models: dict[str, str]  # model name -> provider
    default_provider: str
    workspace: Any = None
    emit: Callable[[str, dict], Awaitable[None]] | None = None  # (agent_id, event)
    should_continue: Callable[[], Awaitable[bool]] | None = None
    tokens: list[int] = field(default_factory=lambda: [0, 0])
    requests: int = 0
    # model name -> [{"provider", "model"}]: where its requests go when every key of its provider is limited
    fallbacks: dict[str, list[dict]] = field(default_factory=dict)
    # model name -> the routes left after a switch: the rest of the run stays on the model that works
    reroute: dict[str, list[dict]] = field(default_factory=dict)
    created: float = field(default_factory=time.monotonic)
    # a router (Arena) failed a request with 400: 1 = thinking blocks dropped from the history,
    # 2 = also the older images; kept for the rest of the run once it was needed
    sanitize: int = 0
    agent_id: str = "lead"  # whose files and previews these are (the chat's events)
    # a «Super agent» executor works in its own copy of the project: the files it shows are collected
    # here and shown once its work is merged into the chat's folder (None = show them right away)
    defer_files: list | None = None
    chat_id: int | None = None  # the chat whose folder this is (its preview gets a link in the chat)
    # (provider, model) -> (until, strikes, why): the turn moved away from it and does not take it back
    # before then (ENGINE_ROUTE_COOLDOWN_SECONDS, doubled per strike): no ping-pong between limited models
    cool: dict = field(default_factory=dict)


def cooling(access: RunAccess, route: dict) -> str | None:
    """Why the run does not use this model right now, or None."""
    got = access.cool.get((route.get("provider"), route.get("model")))
    if got is None or got[0] <= time.monotonic():
        return None
    return got[2]


def cool_down(access: RunAccess, route: dict, why: str, seconds: float | None = None) -> None:
    key = (route.get("provider"), route.get("model"))
    _, strikes, _ = access.cool.get(key, (0.0, 0, ""))
    base = float(getattr(get_settings(), "ENGINE_ROUTE_COOLDOWN_SECONDS", 600) or 0)
    wait = seconds if seconds is not None else base * (2 ** min(strikes, 5))
    access.cool[key] = (time.monotonic() + wait, strikes + 1, why)


_RUNS: dict[str, RunAccess] = {}
_OPENAI_ONLY: set[int] = set()  # keys of «custom» aggregators found to have no /v1/messages


def open_access(access: RunAccess) -> str:
    token = secrets.token_urlsafe(32)
    _RUNS[token] = access
    return token


def close_access(token: str) -> None:
    _RUNS.pop(token, None)


def _access(token: str) -> RunAccess:
    access = _RUNS.get(token)
    if access is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "unknown or finished run")
    return access


def _anthropic_error(code: int, kind: str, message: str) -> JSONResponse:
    return JSONResponse({"type": "error", "error": {"type": kind, "message": message}}, status_code=code)


def _usage_from_sse(chunk: bytes, tokens: list[int], tail: bytearray) -> None:
    """Count tokens from message_start / message_delta events as they stream past."""
    tail.extend(chunk)
    while b"\n" in tail:
        line, _, rest = bytes(tail).partition(b"\n")
        tail[:] = rest
        if not line.startswith(b"data:"):
            continue
        try:
            data = json.loads(line[5:].strip() or b"{}")
        except ValueError:
            continue
        if data.get("type") == "message_start":
            usage = (data.get("message") or {}).get("usage") or {}
            tokens[0] += int(usage.get("input_tokens") or 0) + int(usage.get("cache_read_input_tokens") or 0) \
                + int(usage.get("cache_creation_input_tokens") or 0)
            if len(tokens) > 2:  # how much of the input came from the provider's cache
                tokens[2] += int(usage.get("cache_read_input_tokens") or 0)
        elif data.get("type") == "message_delta":
            usage = data.get("usage") or {}
            tokens[1] = int(usage.get("output_tokens") or 0)  # running total of the message
            if not tokens[0] and usage.get("input_tokens"):  # some aggregators report the input only here
                tokens[0] = int(usage.get("input_tokens") or 0) + int(usage.get("cache_read_input_tokens") or 0) \
                    + int(usage.get("cache_creation_input_tokens") or 0)
                if len(tokens) > 2:
                    tokens[2] = int(usage.get("cache_read_input_tokens") or 0)


# ------------------------------------------------------------------ switching models mid-turn

_RANKED: dict[int, tuple[float, list[dict]]] = {}  # user -> (when, the picker's candidates, best first)


async def _candidates(user_id: int) -> list[dict]:
    """Every model of the user's providers, strongest first (model lists only, no tokens; 10 min cache)."""
    cached = _RANKED.get(user_id)
    if cached and time.monotonic() - cached[0] < 600:
        return cached[1]
    from app.agents import model_picker

    async with key_pool.sessions() as db:
        found = await model_picker.collect(db, user_id)
    _RANKED[user_id] = (time.monotonic(), found)
    return found


_PROBED: dict[tuple[int, str, str], tuple[float, bool, str]] = {}  # (user, provider, model) -> (when, works, why)


async def checked(user_id: int, provider: str, model: str) -> tuple[bool, str]:
    """Does the model answer and call a tool right now (a tiny request; 30 min cache, 5 min for a failure)?"""
    if not bool(getattr(get_settings(), "ENGINE_PROBE_FALLBACKS", True)):
        return True, "not checked"
    got = _PROBED.get((user_id, provider, model))
    if got is not None and time.monotonic() - got[0] < (1800 if got[1] else 300):
        return got[1], got[2]
    from app.agents import model_picker

    try:
        works, why = await model_picker.probe(user_id, provider, model, timeout=45)
    except Exception as exc:  # a check that breaks says nothing about the model
        logger.debug("fallback check failed", exc_info=True)
        return True, type(exc).__name__
    _PROBED[(user_id, provider, model)] = (time.monotonic(), works, why)
    logger.info("Engine proxy: checked %s:%s for the fallback: %s", provider, model, why)
    return works, why


async def strongest_available(user_id: int, skip: set[tuple[str, str]], tokens: int = 0,
                              access: RunAccess | None = None) -> dict | None:
    """The strongest free model of a provider that has a free key right now, room for a request this
    big (Groq's free tier takes 6-12k tokens a minute, a Claude Code request is ~15-25k; a model whose
    context was too small for this conversation), that the run did not just leave, and that answers a
    tiny tool call (ENGINE_PROBE_FALLBACKS). None if there is none."""
    try:
        found = await _candidates(user_id)
    except Exception:
        logger.warning("Engine proxy: could not list the models for a fallback", exc_info=True)
        return None
    from app.agents import paid

    free: dict[tuple[str, str], bool] = {}
    probes = 0
    for c in found:
        route = {"provider": c["provider"], "model": c["model"]}
        if ((c["provider"], c["model"]) in skip or not fits(c["provider"], tokens)
                or not fits_context(c["provider"], c["model"], tokens)
                or (access is not None and cooling(access, route))
                or (paid.free_only() and paid.is_paid(c["provider"], c["model"]))):
            continue
        if (c["provider"], c["model"]) not in free:
            free[(c["provider"], c["model"])] = await key_pool.has_available(user_id, c["provider"], c["model"])
        if not free[(c["provider"], c["model"])]:
            continue
        if probes >= 4:  # enough tiny requests for one switch: take the next one unchecked
            return route
        probes += 1
        works, why = await checked(user_id, c["provider"], c["model"])
        if works:
            return route
        if access is not None:
            cool_down(access, route, f"не прошёл проверку ({why})")
    return None


async def _keys_state(user_id: int, provider: str) -> str:
    """«: …a1b2 limited (429 · лимит запросов)» - why the provider's keys are out, for the chat."""
    try:
        from sqlalchemy import select

        from app.models import ApiKey

        async with key_pool.sessions() as db:
            keys = list((await db.execute(select(ApiKey).where(
                ApiKey.user_id == user_id, ApiKey.provider == provider))).scalars())
    except Exception:
        return ""
    parts = [f"…{k.key_tail} {k.status}" + (f" ({k.status_reason})" if k.status_reason else "") for k in keys[:4]]
    return (": " + "; ".join(parts)) if parts else ": ключей нет"


def for_model(body: dict, model: str) -> dict:
    """The same request for another model. The whole conversation goes along (nothing is lost); only
    thinking blocks are dropped: their signatures belong to the model that wrote them, and another
    model (or provider) rejects them. Without them, extended thinking is switched off for the request."""
    out = dict(body, model=model)
    messages, stripped = [], False
    for m in body.get("messages") or []:
        content = m.get("content")
        if m.get("role") == "assistant" and isinstance(content, list):
            kept = [b for b in content if not (isinstance(b, dict) and b.get("type") in ("thinking", "redacted_thinking"))]
            if len(kept) != len(content):
                stripped = True
                if not kept:
                    continue
                m = dict(m, content=kept)
        messages.append(m)
    out["messages"] = messages
    if stripped:
        out.pop("thinking", None)
    return out


def without_old_images(body: dict) -> dict:
    """Images of earlier messages (screenshots looked at before) become a line of text; the last
    message keeps its images. A router may hand a long history to a model without vision."""
    messages = body.get("messages") or []

    def strip(blocks):
        out = []
        for b in blocks:
            if isinstance(b, dict) and b.get("type") == "image":
                out.append({"type": "text", "text": "[an image seen earlier, left out of the history]"})
            elif isinstance(b, dict) and b.get("type") == "tool_result" and isinstance(b.get("content"), list):
                out.append(dict(b, content=strip(b["content"])))
            else:
                out.append(b)
        return out

    return dict(body, messages=[dict(m, content=strip(m["content"])) if i < len(messages) - 1
                                and isinstance(m.get("content"), list) else m for i, m in enumerate(messages)])


def request_shape(body: dict) -> str:
    """«thinking=3 images=2 tools=31»: what a failed request carried (no content)."""
    thinking = images = 0

    def walk(blocks):
        nonlocal thinking, images
        for b in blocks or []:
            if not isinstance(b, dict):
                continue
            if b.get("type") in ("thinking", "redacted_thinking"):
                thinking += 1
            elif b.get("type") == "image":
                images += 1
            elif b.get("type") == "tool_result" and isinstance(b.get("content"), list):
                walk(b["content"])

    for m in body.get("messages") or []:
        if isinstance(m.get("content"), list):
            walk(m["content"])
    return (f"messages={len(body.get('messages') or [])} thinking={thinking} images={images} "
            f"tools={len(body.get('tools') or [])} thinking_on={bool(body.get('thinking'))}")


class _Routes:
    """Where one request may go: the model asked for (or where an earlier request of the run moved
    it), the role's fallbacks, then - once - the strongest model of another provider with a free key."""

    def __init__(self, access: RunAccess, requested: str, body: dict, raw: bytes):
        self.access, self.requested, self._body, self._raw = access, requested, body, raw
        first = {"provider": access.models.get(requested) or access.default_provider, "model": requested}
        rerouted = access.reroute.get(requested)
        if rerouted:
            # the model asked for (the user's choice, e.g. a local model) comes back first once its
            # cool-down is over; a repeat failure sends the turn on again, with a longer cool-down
            back = not cooling(access, first) and all((o["provider"], o["model"]) != (first["provider"], first["model"])
                                                      for o in rerouted)
            self.options = ([first] if back else []) + list(rerouted)
        else:
            self.options = [first] + [
                f for f in access.fallbacks.get(requested, []) if f.get("model") and f.get("provider")
                and (f["provider"], f["model"]) != (first["provider"], first["model"])]
        self.index = 0
        self.trouble = 0  # keys of the current model that failed this request (a flapping key loops otherwise)
        self.auto_tried = not bool(getattr(get_settings(), "ENGINE_AUTO_FALLBACK", True))
        self.max_out: dict[tuple[str, str], int] = {}  # max_tokens a 413 showed the model can take
        self.sanitize = access.sanitize

    @property
    def provider(self) -> str:
        return self.options[self.index]["provider"]

    @property
    def model(self) -> str:
        return self.options[self.index]["model"]

    def more(self) -> bool:
        return self.index < len(self.options) - 1 or not self.auto_tried

    def fits_here(self) -> bool:
        """Can the current model take a request this big (its known per-request cap and context)?"""
        tokens = estimate_tokens(self._raw)
        return fits(self.provider, tokens) and fits_context(self.provider, self.model, tokens)

    def body(self) -> dict:
        out = self._body if self.model == self.requested else for_model(self._body, self.model)
        if self.sanitize >= 1 or self.provider in STRIP_THINKING:
            out = for_model(out, self.model)
        if self.sanitize >= 2:
            out = without_old_images(out)
        return out

    def raw(self) -> bytes:
        if self.model == self.requested and not self.sanitize and self.provider not in STRIP_THINKING:
            return self._raw
        return json.dumps(self.body(), ensure_ascii=False).encode()

    async def advance(self, reason: str, cool: float | None = None) -> bool:
        """Move on to the next model; False if there is none. The model left behind cools down for the
        run (cool: seconds; default ENGINE_ROUTE_COOLDOWN_SECONDS, doubled per repeat)."""
        old = self.options[self.index]
        nxt = self.index + 1
        while nxt < len(self.options) and cooling(self.access, self.options[nxt]):
            nxt += 1  # a fallback the run just left: not again so soon
        if nxt >= len(self.options):
            if self.auto_tried:
                return False
            self.auto_tried = True
            best = await strongest_available(self.access.user_id,
                                             {(o["provider"], o["model"]) for o in self.options},
                                             estimate_tokens(self._raw), access=self.access)
            if best is None:
                return False
            self.options.append(best)
            nxt = len(self.options) - 1
        cool_down(self.access, old, reason, cool)
        self.index = nxt
        self.trouble = 0
        new = self.options[self.index]
        self.access.reroute[self.requested] = self.options[self.index:]
        logger.info("Engine proxy: run=%s %s:%s -> %s:%s (%s)", self.access.run_id, old["provider"], old["model"],
                    new["provider"], new["model"], reason)
        if self.access.emit is not None:
            try:
                await self.access.emit("lead", {"type": "model_switch", "from": f"{old['provider']}:{old['model']}",
                                                "to": f"{new['provider']}:{new['model']}", "reason": reason})
            except Exception:
                logger.debug("model switch event failed", exc_info=True)
        return True


@router.get("/{token}/v1/models")
async def models(token: str) -> dict:
    access = _access(token)
    return {"data": [{"id": m, "type": "model", "display_name": m} for m in access.models], "has_more": False}


@router.post("/{token}/v1/messages/count_tokens")
async def count_tokens(token: str, request: Request) -> Response:
    return await _forward(token, request, "/v1/messages/count_tokens")


@router.post("/{token}/v1/messages")
async def messages(token: str, request: Request) -> Response:
    return await _forward(token, request, "/v1/messages")


async def _forward(token: str, request: Request, path: str) -> Response:
    access = _access(token)
    raw = await request.body()
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        return _anthropic_error(400, "invalid_request_error", "the body is not JSON")
    routes = _Routes(access, str(body.get("model") or ""), body, raw)
    headers = {k: v for k, v in request.headers.items() if k.lower() in PASS_HEADERS}
    query = request.url.query
    url_tail = path + (f"?{query}" if query else "")
    transient = 0
    started = time.monotonic()
    switch_after = float(getattr(get_settings(), "AGENT_FALLBACK_AFTER_SECONDS", 60))
    failed_keys: set[int] = set()  # keys that failed this request with a key problem (a flapping key loops)

    async def wanted() -> bool:
        """The run goes on and Claude Code still waits for this answer (a request left behind by a
        finished turn or a killed Claude Code must not loop on the pool for hours)."""
        if token not in _RUNS:
            return False
        try:
            if await request.is_disconnected():
                return False
        except Exception:
            pass
        return access.should_continue is None or bool(await access.should_continue())

    while True:
        if not await wanted():
            logger.info("Engine proxy: run=%s is over or Claude Code went away; the request is dropped", access.run_id)
            return _anthropic_error(499, "api_error", "the run is over")
        tokens_now = estimate_tokens(raw)
        if routes.more() and not routes.fits_here():
            # a request bigger than the model takes (its per-minute cap, or a context it overflowed before)
            # (no cool-down: the next, smaller request may well fit - Claude Code's small model on Groq)
            if await routes.advance("запрос больше лимита модели" if not fits(routes.provider, tokens_now)
                                    else "разговор длиннее контекста модели", cool=0):
                transient = 0
                continue
        # every key of this provider is limited: another model takes over at once (the turn goes on,
        # the whole conversation is in the request); busy keys (calls in flight) are waited for
        if routes.more() and not await key_pool.has_available(access.user_id, routes.provider, routes.model):
            if await routes.advance("все ключи в лимите" + await _keys_state(access.user_id, routes.provider)):
                transient = 0
                continue
        provider, model = routes.provider, routes.model
        try:
            lease = await key_pool.lease(access.user_id, provider, model, should_continue=wanted,
                                         max_wait=switch_after if routes.more() else None)
        except llm.LLMError as exc:
            # keys that are only busy (a slow local model answering other calls) are not a limit
            reason = ("все ключи заняты другими запросами" if exc.busy
                      else llm.short_reason(exc.outcome, exc.status))
            if routes.more() and await routes.advance(reason, cool=300 if exc.busy else None):
                transient = 0
                continue
            if exc.busy:  # Claude Code waits and asks again
                return _anthropic_error(529, "overloaded_error", f"Все ключи {provider} заняты другими запросами "
                                                                 f"({model}); повторите чуть позже.")
            if exc.outcome == RATE_LIMITED:
                return _anthropic_error(429, "rate_limit_error", str(exc))
            # never 401/403: Claude Code reads them as its own sign-in failing («Failed to authenticate»)
            return _anthropic_error(400, "invalid_request_error",
                                    f"Нет рабочего ключа {provider} для {model}"
                                    f"{await _keys_state(access.user_id, provider)}. Проверьте ключи в Настройках "
                                    "или выберите для роли модель другого провайдера.")
        except asyncio.CancelledError:
            return _anthropic_error(499, "api_error", "the run was stopped")
        body = routes.body()
        base = anthropic_base(lease.provider.id, lease.base_url)
        openai_mode = base is None or lease.key_id in _OPENAI_ONLY
        if openai_mode:  # an OpenAI-protocol aggregator: translate the request and, below, the answer
            if path.endswith("count_tokens"):
                await key_pool.release(lease, OK)
                return JSONResponse({"input_tokens": max(1, len(raw) // 4)})
            from app.agents.providers import base_url_for

            target = base_url_for(lease.provider, lease.base_url) + "/chat/completions"
            payload = translate.to_openai(body)
            fitted = routes.max_out.get((provider, model)) or fitted_max_tokens(provider, model, payload)
            if fitted and int(payload.get("max_tokens") or 0) > fitted:
                payload["max_tokens"] = fitted
            send_body = json.dumps(payload, ensure_ascii=False).encode()
            out_headers = {"authorization": f"Bearer {lease.secret}", "content-type": "application/json",
                           "user-agent": headers.get("user-agent", "aidd")}
            if lease.provider.id == "openrouter":
                out_headers["x-title"] = "AIDD"
        else:
            target, send_body = base + url_tail, routes.raw()
            out_headers = {**headers, "x-api-key": lease.secret, "authorization": f"Bearer {lease.secret}"}
        client = httpx.AsyncClient(timeout=httpx.Timeout(connect=30, read=600, write=60, pool=30),
                                   transport=HTTP_TRANSPORT)
        sent_at = time.monotonic()
        logger.info("Engine proxy: run=%s -> %s model=%s key …%s (%s bytes)", access.run_id, target.split("?")[0],
                    model, lease.tail, len(send_body))
        try:
            upstream = await client.send(client.build_request("POST", target, content=send_body,
                                                              headers=out_headers), stream=True)
        except asyncio.CancelledError:
            await client.aclose()
            await key_pool.release(lease, TRANSIENT)
            raise
        except httpx.HTTPError as exc:
            await client.aclose()
            await key_pool.release(lease, TRANSIENT)
            transient += 1
            if transient <= 3:
                await asyncio.sleep(min(10.0, 2.0 * transient))
                continue
            if routes.more() and await routes.advance(f"сервис не отвечает ({type(exc).__name__})"):
                transient = 0
                continue
            return _anthropic_error(529, "overloaded_error", f"the provider did not answer ({type(exc).__name__})")
        # a web page with 200 where the API answer should be (a site, a login page) is an error too
        page_200 = upstream.status_code < 400 and "html" in upstream.headers.get("content-type", "").lower()
        if upstream.status_code >= 400 or page_200:
            data = await upstream.aread()
            await upstream.aclose()
            await client.aclose()
            status_code = upstream.status_code
            err = llm.http_error(upstream, lease.provider.id)
            message, page = str(err), err.page
            if path.endswith("count_tokens") and (status_code in (404, 405) or page in ("site", "denied")):
                # no token counting there: an estimate does (and it tells nothing about the messages route)
                await key_pool.release(lease, OK)
                return JSONResponse({"input_tokens": max(1, len(raw) // 4)})
            if (not openai_mode and lease.provider.kind == "openai" and path == "/v1/messages"
                    and ((status_code in (404, 405) and "model" not in message.lower())
                         or (page == "site" and lease.provider.needs_base_url))):
                # no such route (not: no such model), or a site page there: this aggregator has no
                # /v1/messages after all - speak OpenAI to it from now on
                _OPENAI_ONLY.add(lease.key_id)
                await key_pool.release(lease, OK)
                logger.info("Engine proxy: %s key …%s has no Anthropic API; translating to OpenAI", provider, lease.tail)
                continue
            outcome, retry = key_outcome(err, lease), err.retry_after
            trace = next((upstream.headers[h] for h in ("x-arena-trace-id", "request-id", "x-request-id", "cf-ray")
                          if h in upstream.headers), "")
            title = cdn = ""
            if page:
                text = upstream.text[:40000]
                title, cdn = llm.page_title(text), llm.edge_name(upstream, text)
            logger.warning("Engine proxy: run=%s %s %s model=%s key …%s -> HTTP %s (%s%s) ~%s tokens%s: %s",
                           access.run_id, provider, "OpenAI protocol" if openai_mode else "Anthropic API", model,
                           lease.tail, status_code, outcome, f", web page: {page}" if page else "",
                           estimate_tokens(send_body), f" trace={trace}" if trace else "", message[:300])
            if page:  # what stood in front of the API: the server and the CDN's verdict, never the page
                logger.warning("Engine proxy: the web page from %s: title=%r server=%r cf-mitigated=%r",
                               target.split("?")[0], title, upstream.headers.get("server", ""),
                               upstream.headers.get("cf-mitigated", ""))
            from app.agents import paid

            paid_model = paid.paid_answer(status_code, message)  # key_outcome() blocked the model on the key
            await key_pool.release(lease, outcome, status=status_code, retry_after=retry,
                                   reason=llm.page_reason(page, status_code) if outcome in KEY_PROBLEMS else None)
            if outcome in KEY_PROBLEMS:
                logger.info("Engine proxy: %s key …%s -> %s; trying another key", provider, lease.tail, outcome)
                if lease.key_id in failed_keys:
                    # the same key failed this request twice (it came back after a check and failed again):
                    # another model takes the turn instead of looping on it
                    if routes.more() and await routes.advance(llm.short_reason(outcome, status_code)):
                        transient = 0
                        continue
                    if outcome == RATE_LIMITED:
                        return _anthropic_error(429, "rate_limit_error", f"{provider}:{model}: {message[:300]}")
                    return _anthropic_error(400, "invalid_request_error",
                                            f"Нет рабочего ключа {provider} для {model}"
                                            f"{await _keys_state(access.user_id, provider)}. Проверьте ключи в "
                                            "Настройках или выберите для роли модель другого провайдера.")
                failed_keys.add(lease.key_id)
                continue  # another key of the pool (or wait for one)
            if paid_model:
                # the model costs money the key does not have (OpenRouter «can only afford», Gemini «limit: 0»):
                # the key is fine for the free models; this one is left out from now on
                if routes.more() and await routes.advance("платная модель", cool=24 * 3600):
                    transient = 0
                    continue
                return _anthropic_error(400, "invalid_request_error",
                                        f"Модель {provider}:{model} платная, а ключ бесплатный (кредитов нет). "
                                        f"Выберите бесплатную модель. Ответ сервиса: {message[:300]}")
            if context_error(status_code, message) and not limit_and_requested(message):
                learn_context(provider, model, estimate_tokens(send_body))
                if routes.more() and await routes.advance("разговор длиннее контекста модели", cool=6 * 3600):
                    transient = 0
                    continue
                return _anthropic_error(400, "invalid_request_error",
                                        f"prompt is too long: разговор не помещается в контекст {provider}:{model}. "
                                        f"Ответ сервиса: {message[:300]}")
            if outcome == TRANSIENT:
                transient += 1
                # a firewall's block seldom lifts in seconds: one more try, then another model takes the turn
                if transient <= (1 if page == "edge" and routes.more() else 3):
                    await asyncio.sleep(min(10.0, retry or 2.0 * transient))
                    continue
                if routes.more() and await routes.advance(switch_reason(status_code, page, cdn, outcome)):
                    transient = 0
                    continue
            if (upstream.status_code == 404 and "model" in message.lower() and routes.more()
                    and await routes.advance("модель не найдена")):
                continue  # e.g. a fallback model the aggregator no longer has
            if (not openai_mode and upstream.status_code == 400 and routes.sanitize < 2
                    and "model request failed" in message.lower()):
                # Arena's router answers a bare «The model request failed» when the model it chose cannot
                # take the request. Likely causes: a long history with thinking blocks signed by another model
                # (the router switches models) and screenshots for a model without vision. Same request
                # without them; the run keeps that from now on.
                step = 2 if (routes.sanitize >= 1 or provider in STRIP_THINKING) else 1  # thinking is already out
                logger.info("Engine proxy: run=%s %s:%s rejected the request (%s); retrying without %s",
                            access.run_id, provider, model, request_shape(routes.body()),
                            "thinking blocks" if step == 1 else "older images")
                routes.sanitize = step
                access.sanitize = max(access.sanitize, routes.sanitize)
                continue
            if upstream.status_code == 413:
                # «request too large»: on Groq's free tier it is the per-minute token limit (TPM, 6-12k)
                # smaller than one Claude Code request (system prompt + tools ≈ 15-25k tokens). Waiting
                # will not help: another model takes the turn. Never pass 413 on as is: Claude Code
                # shows it as «Request too large (max 32MB) ... images and attachments».
                numbers, sent_max = limit_and_requested(message), 0
                if openai_mode:
                    try:
                        sent_max = int(json.loads(send_body).get("max_tokens") or 0)
                    except ValueError:
                        pass
                if numbers and sent_max and numbers[1] - sent_max < numbers[0]:
                    # the input fits, the asked-for output does not: ask for less output, same model
                    limit, requested = numbers
                    _OUT_LIMITS[(provider, model)] = limit
                    room = fitted_max_tokens(provider, model, {}, input_tokens=requested - sent_max)
                    if room and room < sent_max and (provider, model) not in routes.max_out:
                        routes.max_out[(provider, model)] = room
                        logger.info("Engine proxy: %s model=%s takes %s tokens a minute; max_tokens %s -> %s",
                                    provider, model, limit, sent_max, room)
                        continue
                if numbers and sent_max:  # the input alone is too big: scale the limit to our estimate
                    limit, requested = numbers
                    est = estimate_tokens(send_body)
                    learn_cap(provider, est, f"limit {max(1, est * limit // max(1, requested - sent_max))}")
                else:
                    learn_cap(provider, estimate_tokens(send_body), message)
                routes.auto_tried = routes.auto_tried and routes.index < len(routes.options) - 1
                if routes.more() and await routes.advance("запрос больше лимита модели (413)"):
                    continue
                return _anthropic_error(400, "invalid_request_error", too_large_message(provider, model, message))
            # the provider turned this request down (Arena's 403 organization_* / 402 «paid models only» / 422
            # «model not allowed»), or a web page came: another model may well take it
            if (outcome == REQUEST and (status_code in (401, 402, 403, 422) or page)
                    and routes.more() and await routes.advance(switch_reason(status_code, page, cdn, outcome))):
                transient = 0
                continue
            if page == "edge":  # Claude Code waits and asks again (a block often lifts in minutes)
                return _anthropic_error(503, "api_error",
                                        page_message(provider, model, target, status_code, page, title, cdn))
            if page:
                return _anthropic_error(status_code if status_code >= 500 or status_code == 429 else 400,
                                        "api_error" if status_code >= 500 else "invalid_request_error",
                                        page_message(provider, model, target, status_code, page, title, cdn,
                                                     own_address=lease.provider.needs_base_url))
            if status_code in (401, 403):
                # never 401/403: Claude Code reads them as its own sign-in failing («Failed to authenticate»)
                return _anthropic_error(400, "invalid_request_error",
                                        f"{provider}:{model} отклонил запрос (HTTP {status_code}): {message}")
            kind = upstream.headers.get("content-type", "")
            if "json" in kind and not openai_mode:
                return Response(data, status_code=upstream.status_code, media_type="application/json")
            return _anthropic_error(upstream.status_code, "api_error", message)
        access.requests += 1
        logger.info("Engine proxy: run=%s %s %s model=%s key …%s -> HTTP %s in %.1fs", access.run_id, provider,
                    "OpenAI protocol" if openai_mode else "Anthropic API", model, lease.tail, upstream.status_code,
                    time.monotonic() - sent_at)
        if openai_mode:
            if "event-stream" in upstream.headers.get("content-type", ""):
                # nothing is sent to Claude Code before the model shows it is answering: an empty stream or
                # an error inside it (NVIDIA: HTTP 200, then nothing) would end the turn as an empty answer
                tr = translate.StreamTranslator(model)
                head: list[bytes] = []
                chunks = upstream.aiter_bytes()
                why = None
                try:
                    async for chunk in chunks:
                        head += tr.feed(chunk)
                        if tr.working or tr.done:
                            break
                except httpx.HTTPError as exc:
                    why = f"поток оборвался ({type(exc).__name__})"
                except asyncio.CancelledError:
                    await upstream.aclose()
                    await client.aclose()
                    await key_pool.release(lease, TRANSIENT)
                    raise
                if why is None and not tr.working:
                    why = f"ошибка в ответе: {tr.error[:200]}" if tr.error else "пустой ответ"
                if why is not None:
                    await upstream.aclose()
                    await client.aclose()
                    await key_pool.release(lease, TRANSIENT)
                    logger.warning("Engine proxy: run=%s %s model=%s key …%s -> HTTP 200 without an answer (%s) "
                                   "~%s tokens", access.run_id, provider, model, lease.tail, why,
                                   estimate_tokens(send_body))
                    if tr.error and context_error(400, tr.error):
                        learn_context(provider, model, estimate_tokens(send_body))
                        if routes.more() and await routes.advance("разговор длиннее контекста модели", cool=6 * 3600):
                            transient = 0
                            continue
                    transient += 1
                    if transient <= 1:  # once more on the same model: it may have been a hiccup
                        await asyncio.sleep(2.0)
                        continue
                    if routes.more() and await routes.advance(f"модель не ответила ({why})"):
                        transient = 0
                        continue
                    return _anthropic_error(529, "overloaded_error", f"{provider}:{model} не ответил: {why}")
                return _Stream(_relay_openai(upstream, client, lease, access, model, started, tr=tr, head=head,
                                             chunks=chunks),
                               cleanup=_closer(upstream, client, lease),
                               media_type="text/event-stream", headers={"cache-control": "no-cache"})
            data = await upstream.aread()
            await upstream.aclose()
            await client.aclose()
            try:
                parsed = json.loads(data)
                if isinstance(parsed, dict) and parsed.get("error") and not parsed.get("choices"):
                    # an error inside a 200 answer (e.g. «all hosts are at capacity»): busy, try again
                    err = parsed["error"] if isinstance(parsed["error"], dict) else {"message": str(parsed["error"])}
                    logger.warning("Engine proxy: %s model=%s -> error in the answer: %s", provider, model,
                                   str(err.get("message"))[:300])
                    await key_pool.release(lease, TRANSIENT)
                    transient += 1
                    if transient <= 3:
                        await asyncio.sleep(min(15.0, 3.0 * transient))
                        continue
                    if routes.more() and await routes.advance("сервис занят (ошибка в ответе)"):
                        transient = 0
                        continue
                    return _anthropic_error(529, "overloaded_error", str(err.get("message") or "the provider is busy"))
                msg = translate.from_openai(parsed, model)
            except ValueError:
                await key_pool.release(lease, TRANSIENT)
                transient += 1
                if transient <= 2:
                    await asyncio.sleep(2.0 * transient)
                    continue
                if routes.more() and await routes.advance("сервис ответил не JSON"):
                    transient = 0
                    continue
                return _anthropic_error(502, "api_error", "the provider did not answer with JSON")
            usage = msg["usage"]
            access.tokens[0] += usage["input_tokens"]
            access.tokens[1] += usage["output_tokens"]
            await key_pool.release(lease, OK, tokens=(usage["input_tokens"], usage["output_tokens"]))
            if body.get("stream"):  # asked for a stream, got a whole answer: replay it as events
                tr = translate.StreamTranslator(model)
                events = tr.chunk({"choices": [{"delta": {"content": b.get("text")} if b["type"] == "text" else
                                   {"tool_calls": [{"index": i, "id": b["id"], "function": {
                                       "name": b["name"], "arguments": json.dumps(b["input"], ensure_ascii=False)}}]}}
                                   for i, b in enumerate(msg["content"])], "usage": {
                    "prompt_tokens": usage["input_tokens"], "completion_tokens": usage["output_tokens"]}})
                tr.stop = msg["stop_reason"]
                return Response(b"".join(events + tr.finish()), media_type="text/event-stream")
            return JSONResponse(msg)
        if path.endswith("count_tokens") or "event-stream" not in upstream.headers.get("content-type", ""):
            data = await upstream.aread()
            await upstream.aclose()
            await client.aclose()
            try:
                usage = json.loads(data).get("usage") or {}
                access.tokens[0] += int(usage.get("input_tokens") or 0)
                access.tokens[1] += int(usage.get("output_tokens") or 0)
            except Exception:
                usage = {}
            await key_pool.release(lease, OK, tokens=(int(usage.get("input_tokens") or 0),
                                                      int(usage.get("output_tokens") or 0)))
            return Response(data, status_code=upstream.status_code,
                            media_type=upstream.headers.get("content-type", "application/json"))
        return _Stream(_relay(upstream, client, lease, access, model, started), cleanup=_closer(upstream, client, lease),
                       status_code=upstream.status_code, media_type="text/event-stream",
                       headers={"cache-control": "no-cache"})


class _Stream(StreamingResponse):
    """A streamed answer that always gives its key back: when Claude Code goes away before the stream
    starts, the generator never runs and its own cleanup never would (the key stayed «busy» for good)."""

    def __init__(self, content, *, cleanup, **kwargs):
        super().__init__(content, **kwargs)
        self._cleanup = cleanup

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self._cleanup()


def _closer(upstream: httpx.Response, client: httpx.AsyncClient, lease):
    async def close() -> None:
        try:
            await upstream.aclose()
            await client.aclose()
        except Exception:
            logger.debug("closing a provider stream failed", exc_info=True)
        await key_pool.release(lease, TRANSIENT)  # a no-op when the stream already gave the key back
    return close


async def _relay(upstream: httpx.Response, client: httpx.AsyncClient, lease, access: RunAccess,
                 model: str = "", started: float | None = None):
    tokens = [0, 0, 0]  # input (all), output, input read from the cache
    tail = bytearray()
    outcome = OK
    first = None
    try:
        async for chunk in upstream.aiter_bytes():  # decoded: the client gets no content-encoding
            if first is None:
                first = time.monotonic()
            _usage_from_sse(chunk, tokens, tail)
            yield chunk
    except (httpx.HTTPError, asyncio.CancelledError):
        outcome = TRANSIENT  # the stream broke off: Claude Code retries the request itself
        raise
    finally:
        await upstream.aclose()
        await client.aclose()
        access.tokens[0] += tokens[0]
        access.tokens[1] += tokens[1]
        await key_pool.release(lease, outcome, tokens=(tokens[0], tokens[1]))
        if started is not None:  # where the time goes: waiting for the first byte vs. writing the answer
            end = time.monotonic()
            wait = (first or end) - started
            write = end - (first or end)
            logger.info("Engine call: run=%s model=%s in=%d cache_read=%d out=%d first_byte=%.1fs answer=%.1fs "
                        "speed=%.0f tok/s %s", access.run_id, model, tokens[0], tokens[2], tokens[1], wait, write,
                        tokens[1] / write if write > 0.5 else 0, "" if outcome == OK else "(broken off)")


async def _relay_openai(upstream: httpx.Response, client: httpx.AsyncClient, lease, access: RunAccess,
                        model: str, started: float, tr: translate.StreamTranslator | None = None,
                        head: list[bytes] | None = None, chunks=None):
    """An OpenAI stream, translated into Anthropic events on the fly (head: the events of the part
    already read, chunks: the rest of the stream)."""
    tr = tr or translate.StreamTranslator(model)
    outcome = OK
    first = time.monotonic() if head else None
    try:
        for event in head or []:
            yield event
        async for chunk in (chunks if chunks is not None else upstream.aiter_bytes()):
            if first is None:
                first = time.monotonic()
            for event in tr.feed(chunk):
                yield event
        for event in tr.finish():  # streams that end without [DONE]
            yield event
    except (httpx.HTTPError, asyncio.CancelledError):
        outcome = TRANSIENT
        raise
    finally:
        await upstream.aclose()
        await client.aclose()
        inp, out = tr.usage["input_tokens"], tr.usage["output_tokens"]
        access.tokens[0] += inp
        access.tokens[1] += out
        await key_pool.release(lease, outcome, tokens=(inp, out))
        end = time.monotonic()
        wait, write = (first or end) - started, end - (first or end)
        logger.info("Engine call: run=%s model=%s (OpenAI protocol) in=%d out=%d first_byte=%.1fs answer=%.1fs "
                    "speed=%.0f tok/s %s", access.run_id, model, inp, out, wait, write,
                    out / write if write > 0.5 else 0, "" if outcome == OK else "(broken off)")


# ------------------------------------------------------------------ MCP tool callbacks

@router.post("/{token}/aidd/sendfile")
async def sendfile(token: str, request: Request) -> dict:
    access = _access(token)
    args = await request.json()
    from app.agents.tools import ToolContext, run_tool

    events: list[dict] = []

    async def emit(e):
        events.append(e)

    ctx = ToolContext(workspace=access.workspace, role="Engine", emit=emit, sandbox="off")
    text, is_error = await run_tool(ctx, "SendFile", {"path": args.get("path"), "caption": args.get("caption")})
    if access.defer_files is not None and not is_error:
        for e in events:
            if e.get("path") not in [f.get("path") for f in access.defer_files]:
                access.defer_files.append(e)
        return {"text": f"Noted: {events[0]['path'] if events else args.get('path')} will be shown to the user once "
                        "your part is merged into the project.", "is_error": False}
    if access.emit is not None:
        for e in events:
            await access.emit(access.agent_id, e)
    return {"text": str(text), "is_error": is_error}


@router.post("/{token}/aidd/screenshot")
async def screenshot(token: str, request: Request) -> dict:
    access = _access(token)
    args = await request.json()
    from app.agents.tools import ToolContext, run_tool

    ctx = ToolContext(workspace=access.workspace, role="Engine", sandbox="off")
    text, is_error = await run_tool(ctx, "Screenshot", {k: args[k] for k in ("path", "url", "viewport", "full_page")
                                                        if k in args})
    images = [{"mime": kind, "data": data} for kind, data in getattr(text, "images", [])]
    return {"text": str(text), "is_error": is_error, "images": images}


@router.post("/{token}/aidd/websearch")
async def websearch(token: str, request: Request) -> dict:
    """The run's user's search keys with failover, DuckDuckGo last (app/websearch)."""
    access = _access(token)
    args = await request.json()
    from app.websearch.search import web_search

    try:
        n = int(args.get("max_results") or 8)
    except (TypeError, ValueError):
        n = 8
    out = await web_search(access.user_id, str(args.get("query") or ""), max_results=n, recency=args.get("recency"))
    return {"text": out.text(), "is_error": not out.ok}


@router.post("/{token}/aidd/bash")
async def bash(token: str, request: Request) -> dict:
    """A command in the workspace's sandbox (a container on a sandbox VM; app/sandbox_vm/remote.py)."""
    access = _access(token)
    args = await request.json()
    from app.agents.tools import ToolContext, ToolError, _bash
    from app.config import get_settings

    ctx = ToolContext(workspace=access.workspace, sandbox=str(get_settings().AGENT_BASH_SANDBOX))
    try:
        text = await _bash(ctx, {"command": args.get("command"), "timeout": args.get("timeout") or 120})
    except ToolError as exc:
        return {"text": str(exc), "is_error": True}
    failed = text.rstrip().endswith("]") and ("[exit code " in text[-40:] or "[timed out after" in text[-80:])
    return {"text": text, "is_error": failed}


@router.post("/{token}/aidd/preview")
async def preview(token: str, request: Request) -> dict:
    """Start (or restart, or stop) the live preview of a service the agent built: a command that listens
    on $PORT in the project folder. In the chat's own folder the user gets a link to click."""
    access = _access(token)
    args = await request.json()
    from app.agents import preview as pv

    try:
        if args.get("stop"):
            await pv.stop(pv.key_for(access.workspace, access.chat_id))
            return {"text": "The preview is stopped.", "is_error": False}
        p = await pv.start(access.workspace, str(args.get("command") or ""), cwd=str(args.get("cwd") or "."),
                           path=str(args.get("path") or "/"), chat_id=access.chat_id, user_id=access.user_id,
                           title=str(args.get("title") or "")[:120])
    except pv.PreviewError as exc:
        return {"text": f"Preview failed: {exc}", "is_error": True}
    text = (f"Running: {p.local_url}{p.path.lstrip('/')} (pid {p.pid}). Check it with Screenshot "
            f"(url {p.local_url}{p.path.lstrip('/')}) or curl. Last output:\n{p.tail(15)}")
    if access.chat_id and access.defer_files is None and access.emit is not None:
        await access.emit(access.agent_id, {"type": "preview", "title": p.title, "path": p.path,
                                            "command": p.command[:300]})
        text += "\nThe user has a link to open it."
    return {"text": text, "is_error": False}
