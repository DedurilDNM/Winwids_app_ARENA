"""One web search for a user: their search keys in the catalogue's order, DuckDuckGo last.

- a key that is out of quota (402/429/432 …) rests for SEARCH_LIMIT_HOURS (a short rate limit:
  Retry-After or SEARCH_RATE_LIMIT_SECONDS) and the next key answers; after the pause it is
  simply tried again, so a monthly quota that renews brings it back without a checker;
- a refused key (401/403) is marked «invalid» and skipped until the user checks it again;
- a service that does not answer is skipped for this search only;
- several keys of one service take turns (the least recently used first);
- an empty answer asks the next service (at most EMPTY_TRIES services).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import timedelta

import httpx
from sqlalchemy import select

from app.config import get_settings
from app.models import SearchKey, utcnow
from app.security import decrypt_str
from app.websearch import services as sv
from app.websearch.services import INVALID, LIMITED, ORDER, SERVICES, SearchError

logger = logging.getLogger(__name__)

EMPTY_TRIES = 2
MAX_RESULTS = 15
_TRANSPORT: httpx.AsyncBaseTransport | None = None  # tests put a fake network here


def _session():
    from app.db import SessionLocal

    return SessionLocal()


def client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=float(get_settings().SEARCH_TIMEOUT_SECONDS), follow_redirects=True,
                             transport=_TRANSPORT, headers={"User-Agent": "AIDD-search/1.0"})


@dataclass
class Outcome:
    query: str
    service: str | None = None  # the one that answered: a catalogue id or "duckduckgo"
    results: list[dict] = field(default_factory=list)
    tried: list[dict] = field(default_factory=list)  # [{"service", "name", "label", "kind", "error"}]

    @property
    def ok(self) -> bool:
        return self.service is not None

    @property
    def service_name(self) -> str:
        return "DuckDuckGo" if self.service == "duckduckgo" else SERVICES[self.service].name if self.service else ""

    def text(self) -> str:
        """The tool result the model reads."""
        skipped = "; ".join(f"{t['name']}: {t['error']}" for t in self.tried if t["kind"] != "empty")
        if not self.ok:
            return (f"Web search failed for «{self.query}». {skipped or 'No search service answered.'}\n"
                    "Try again in a while, or open pages you know with WebFetch.")
        if not self.results:
            return f"No results for «{self.query}» ({self.service_name}). Try other words or a wider query."
        lines = [f"Web search «{self.query}»: {len(self.results)} results from {self.service_name}."]
        if skipped:
            lines.append(f"(skipped: {skipped})")
        for i, r in enumerate(self.results, 1):
            lines.append(f"\n{i}. {r['title'] or r['url']}\n   {r['url']}")
            meta = " · ".join(x for x in (r.get("date"), r.get("snippet")) if x)
            if meta:
                lines.append(f"   {meta}")
        lines.append("\nRead a page in full with WebFetch; cite the URLs you use.")
        return "\n".join(lines)

    def public(self) -> dict:
        return {"query": self.query, "service": self.service, "service_name": self.service_name,
                "results": self.results, "tried": self.tried, "ok": self.ok}


def usable(key: SearchKey, now) -> bool:
    if key.service not in SERVICES or key.status in ("disabled", "invalid"):
        return False
    return key.status != "limited" or key.limited_until is None or key.limited_until <= now


def order_keys(keys: list[SearchKey]) -> list[SearchKey]:
    rank = {s: i for i, s in enumerate(ORDER)}
    return sorted(keys, key=lambda k: (rank.get(k.service, 99), k.last_used_at or k.created_at or utcnow(), k.id))


def pause(err: SearchError) -> timedelta:
    s = get_settings()
    if err.long:
        return timedelta(hours=float(s.SEARCH_LIMIT_HOURS))
    if err.retry_after:
        return timedelta(seconds=min(max(err.retry_after, 5), 24 * 3600))
    return timedelta(seconds=float(s.SEARCH_RATE_LIMIT_SECONDS))


def reason(err: SearchError) -> str:
    """A short reason for the UI and the model (no secrets: messages are cleaned by the adapters)."""
    head = {INVALID: "ключ не принят", LIMITED: "лимит", sv.TRANSIENT: "не ответил", sv.REQUEST: "ошибка запроса"}[err.kind]
    code = f" ({err.status})" if err.status else ""
    return f"{head}{code}: {err}"[:200]


async def _record(key_id: int, err: SearchError | None) -> None:
    """The key's state after one call."""
    async with _session() as db:
        key = await db.get(SearchKey, key_id)
        if key is None:
            return
        now = utcnow()
        key.requests = (key.requests or 0) + 1
        key.last_used_at = now
        if err is None:
            if key.status != "disabled":
                key.status, key.status_reason, key.limited_until = "available", None, None
        else:
            key.errors = (key.errors or 0) + 1
            if err.kind == INVALID and key.status != "disabled":
                key.status, key.status_reason, key.limited_until = "invalid", reason(err), None
            elif err.kind == LIMITED and key.status != "disabled":
                key.status, key.status_reason, key.limited_until = "limited", reason(err), now + pause(err)
        await db.commit()


async def _run(service: str, secret: str, base_url: str | None, query: str, n: int, recency: str | None,
               http: httpx.AsyncClient) -> list[dict]:
    try:
        return await sv.ADAPTERS[service](http, secret, base_url, query, n, recency)
    except SearchError:
        raise
    except httpx.TimeoutException:
        raise SearchError(sv.TRANSIENT, "timeout") from None
    except httpx.HTTPError as exc:
        raise SearchError(sv.TRANSIENT, type(exc).__name__) from None
    except (ValueError, KeyError, TypeError, AttributeError) as exc:  # an answer of an unexpected shape
        raise SearchError(sv.REQUEST, f"unexpected answer ({type(exc).__name__})") from None


async def call(key: SearchKey, query: str, n: int, recency: str | None, http: httpx.AsyncClient) -> list[dict]:
    secret = decrypt_str(key.key_encrypted) if key.key_encrypted else ""
    return await _run(key.service, secret, key.base_url, query, n, recency, http)


async def web_search(user_id: int | None, query: str, *, max_results: int = 8, recency: str | None = None) -> Outcome:
    query = " ".join(str(query or "").split())[:400]
    out = Outcome(query=query)
    if not query:
        out.tried.append({"service": "", "name": "", "label": "", "kind": "request", "error": "empty query"})
        return out
    n = max(1, min(int(max_results or 8), MAX_RESULTS))
    recency = recency if recency in sv.RECENCY else None
    keys: list[SearchKey] = []
    if user_id is not None:
        async with _session() as db:
            keys = list((await db.execute(select(SearchKey).where(SearchKey.user_id == user_id))).scalars())
    now = utcnow()
    candidates = [k for k in order_keys(keys) if usable(k, now)]
    empty_answers = 0
    done_services: set[str] = set()  # a service that answered (even empty) is not asked again with another key
    async with client() as http:
        for key in candidates:
            if key.service in done_services:
                continue
            name = SERVICES[key.service].name
            try:
                results = await call(key, query, n, recency, http)
            except SearchError as err:
                await _record(key.id, err)
                out.tried.append({"service": key.service, "name": name, "label": key.label, "kind": err.kind,
                                  "error": reason(err)})
                logger.info("Web search: %s key …%s failed (%s %s)", key.service, key.key_tail, err.kind, err.status or "")
                continue
            await _record(key.id, None)
            done_services.add(key.service)
            if results:
                out.service, out.results = key.service, results[:n]
                logger.info("Web search: %s answered (%d results, %d skipped)", key.service, len(results), len(out.tried))
                return out
            empty_answers += 1
            out.tried.append({"service": key.service, "name": name, "label": key.label, "kind": "empty",
                              "error": "нет результатов"})
            if empty_answers >= EMPTY_TRIES:
                out.service = key.service
                return out
        if get_settings().SEARCH_DUCKDUCKGO:
            try:
                results = await sv.duckduckgo(http, query, n, recency)
                out.service, out.results = "duckduckgo", results[:n]
                return out
            except SearchError as err:
                out.tried.append({"service": "duckduckgo", "name": "DuckDuckGo", "label": "", "kind": err.kind,
                                  "error": reason(err)})
            except httpx.HTTPError as exc:
                out.tried.append({"service": "duckduckgo", "name": "DuckDuckGo", "label": "", "kind": sv.TRANSIENT,
                                  "error": f"не ответил: {type(exc).__name__}"})
    if empty_answers:  # someone answered, only with nothing
        out.service = next(t["service"] for t in out.tried if t["kind"] == "empty")
    return out


PROBE_QUERY = "weather today"


async def probe(service: str, secret: str, base_url: str | None) -> SearchError | None:
    """A one-result search with a key that is not stored yet. None = it works."""
    async with client() as http:
        try:
            await _run(service, secret, base_url, PROBE_QUERY, 1, None, http)
        except SearchError as err:
            return err
    return None


async def check(key: SearchKey) -> SearchError | None:
    """Try a stored key with a one-result search and update its state. None = it works."""
    async with client() as http:
        try:
            await call(key, PROBE_QUERY, 1, None, http)
        except SearchError as err:
            if err.kind in (INVALID, LIMITED):
                await _record(key.id, err)
            return err
    await _record(key.id, None)
    return None
