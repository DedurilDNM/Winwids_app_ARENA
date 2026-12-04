"""The web search services and one adapter per service.

Free tiers (checked 2026-12-04 on the services' own pricing pages; they change, the app shows
them only as a hint):
- Tavily:     1,000 credits a month (a basic search = 1), no card.            docs.tavily.com
- Exa:        $10 of credit every month (~1,400 «auto» / 2,500 «lite» searches), no card. exa.ai/docs
- Brave:      $5 of credit a month (~1,000 searches); a card and attribution are required.
- LangSearch: free, no monthly quota (5 requests/s, a daily token cap).       docs.langsearch.com
- Firecrawl:  1,000 credits a month (a search of 10 results = 2), no card.     firecrawl.dev/pricing
- Serper:     2,500 queries once, at sign-up (Google results).                serper.dev
- SearXNG:    your own instance (no key, no quota); its JSON format must be on.
DuckDuckGo needs no key: it is the last resort when no service answers.

An adapter returns [{"title", "url", "snippet", "date"}] or raises SearchError with a kind:
invalid (the key is refused), limited (quota or rate limit), transient (no answer), request.
"""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable
from urllib.parse import parse_qs, urlsplit

import httpx

from app.config import get_settings

INVALID, LIMITED, TRANSIENT, REQUEST = "invalid", "limited", "transient", "request"
RECENCY = ("day", "week", "month", "year")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"

# a refused request that means «no credits left» (the key comes back after a while), not a bad key
_EXHAUSTED = re.compile(r"credit|quota|balance|exhaust|insufficient|payment|billing|plan\b|usage limit|monthly|"
                        r"upgrade|run out|ran out", re.I)


class SearchError(Exception):
    def __init__(self, kind: str, message: str, status: int | None = None, retry_after: float | None = None,
                 long: bool = False):
        super().__init__(message)
        self.kind, self.status, self.retry_after, self.long = kind, status, retry_after, long


@dataclass(frozen=True)
class Service:
    id: str
    name: str
    free: str  # the free tier, in Russian (the UI translates it)
    keys_url: str
    key_hint: str = ""
    needs_key: bool = True
    needs_base_url: bool = False


# the failover order: monthly free quotas first, the one-time and self-hosted ones last
SERVICES: dict[str, Service] = {s.id: s for s in (
    Service("tavily", "Tavily", "1000 запросов в месяц, без карты", "https://app.tavily.com/home", "tvly-…"),
    Service("exa", "Exa", "$10 в месяц (≈1400 поисков), без карты", "https://dashboard.exa.ai/api-keys"),
    Service("brave", "Brave Search", "$5 в месяц (≈1000 запросов), нужна карта", "https://api-dashboard.search.brave.com/app/keys"),
    Service("langsearch", "LangSearch", "бесплатно, без месячного лимита (5 запросов/с)", "https://langsearch.com/dashboard"),
    Service("firecrawl", "Firecrawl", "1000 кредитов в месяц (≈500 поисков), без карты", "https://www.firecrawl.dev/app/api-keys", "fc-…"),
    Service("serper", "Serper (Google)", "2500 запросов один раз при регистрации", "https://serper.dev/api-key"),
    Service("searxng", "SearXNG (свой сервер)", "свой сервер, без лимитов; нужен формат JSON", "https://docs.searxng.org/admin/installation.html",
            needs_key=False, needs_base_url=True),
)}
ORDER = list(SERVICES)


def public_list() -> list[dict]:
    return [{"id": s.id, "name": s.name, "free": s.free, "keys_url": s.keys_url, "key_hint": s.key_hint,
             "needs_key": s.needs_key, "needs_base_url": s.needs_base_url} for s in SERVICES.values()]


# ------------------------------------------------------------------ helpers

def clean(text) -> str:
    """Plain text: no tags, entities or runs of spaces."""
    text = re.sub(r"(?s)<[^>]+>", "", str(text or ""))
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _message(resp: httpx.Response, secret: str) -> str:
    text = resp.text[:2000]
    try:
        data = resp.json()
    except ValueError:
        data = None
    if isinstance(data, dict):
        for k in ("detail", "error", "message", "msg", "errors"):
            v = data.get(k)
            if isinstance(v, dict):
                v = v.get("message") or v.get("detail") or v.get("error") or json.dumps(v)
            if v:
                text = str(v)
                break
    text = clean(text)
    if secret and len(secret) >= 6:
        text = text.replace(secret, "…")
    return text[:180]


def _retry_after(resp: httpx.Response) -> float | None:
    try:
        return float(resp.headers.get("retry-after") or "")
    except ValueError:
        return None


def raise_for(resp: httpx.Response, secret: str = "") -> None:
    """An HTTP error of a service -> SearchError of the right kind."""
    code = resp.status_code
    if code < 400:
        return
    msg = _message(resp, secret) or f"HTTP {code}"
    exhausted = bool(_EXHAUSTED.search(msg))
    if code in (402, 432, 433):  # 432/433: Tavily's plan / pay-as-you-go limits
        raise SearchError(LIMITED, msg, code, long=True)
    if code == 429:
        raise SearchError(LIMITED, msg, code, _retry_after(resp), long=exhausted)
    if code == 401 or (code == 403 and not exhausted):
        raise SearchError(INVALID, msg, code)
    if code in (400, 403) and exhausted:  # Serper: 400 «Not enough credits»
        raise SearchError(LIMITED, msg, code, long=True)
    if code >= 500 or code in (408, 425):
        raise SearchError(TRANSIENT, msg, code)
    raise SearchError(REQUEST, msg, code)


def _date(value) -> str:
    value = str(value or "").strip()
    return value[:10] if re.match(r"\d{4}-\d\d-\d\d", value) else value[:40]


def _result(title, url, snippet, date="") -> dict:
    return {"title": clean(title)[:300], "url": str(url or "").strip(), "snippet": clean(snippet)[:700],
            "date": _date(date)}


Adapter = Callable[[httpx.AsyncClient, str, str | None, str, int, str | None], Awaitable[list[dict]]]


# ------------------------------------------------------------------ adapters

async def _tavily(client, key, base, query, n, recency):
    body = {"query": query, "max_results": min(n, 20), "search_depth": "basic", "topic": "general"}
    if recency:
        body["time_range"] = recency
    resp = await client.post("https://api.tavily.com/search", json=body, headers={"Authorization": f"Bearer {key}"})
    raise_for(resp, key)
    return [_result(r.get("title"), r.get("url"), r.get("content"), r.get("published_date"))
            for r in resp.json().get("results") or []]


async def _exa(client, key, base, query, n, recency):
    body = {"query": query, "numResults": min(n, 25), "type": str(get_settings().SEARCH_EXA_TYPE or "auto"),
            "contents": {"highlights": True}}
    if recency:
        days = {"day": 1, "week": 7, "month": 31, "year": 366}[recency]
        body["startPublishedDate"] = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    resp = await client.post("https://api.exa.ai/search", json=body, headers={"x-api-key": key})
    raise_for(resp, key)
    out = []
    for r in resp.json().get("results") or []:
        hl = r.get("highlights")
        snippet = " … ".join(str(h) for h in hl) if isinstance(hl, list) else (r.get("text") or r.get("summary") or "")
        out.append(_result(r.get("title"), r.get("url"), snippet, r.get("publishedDate")))
    return out


async def _brave(client, key, base, query, n, recency):
    params = {"q": query, "count": min(n, 20)}
    if recency:
        params["freshness"] = {"day": "pd", "week": "pw", "month": "pm", "year": "py"}[recency]
    resp = await client.get("https://api.search.brave.com/res/v1/web/search", params=params,
                            headers={"Accept": "application/json", "X-Subscription-Token": key})
    raise_for(resp, key)
    out = []
    for r in ((resp.json().get("web") or {}).get("results")) or []:
        extra = r.get("extra_snippets") or []
        snippet = " … ".join([r.get("description") or ""] + [str(x) for x in extra[:2]])
        out.append(_result(r.get("title"), r.get("url"), snippet, r.get("page_age") or r.get("age")))
    return out


async def _langsearch(client, key, base, query, n, recency):
    body = {"query": query, "count": min(n, 50),
            "freshness": {"day": "oneDay", "week": "oneWeek", "month": "oneMonth", "year": "oneYear"}.get(recency, "noLimit")}
    resp = await client.post("https://api.langsearch.com/v1/web-search", json=body,
                             headers={"Authorization": f"Bearer {key}"})
    raise_for(resp, key)
    data = resp.json()
    code = data.get("code")
    if code is not None and str(code) != "200":  # an error inside a 200 answer
        fake = httpx.Response(int(code) if str(code).isdigit() else 400, json={"msg": data.get("msg") or str(code)})
        raise_for(fake, key)
        raise SearchError(REQUEST, str(data.get("msg") or code)[:180])
    pages = (((data.get("data") or {}).get("webPages") or {}).get("value")) or []
    return [_result(r.get("name"), r.get("url"), r.get("snippet") or r.get("summary"), r.get("datePublished"))
            for r in pages]


async def _firecrawl(client, key, base, query, n, recency):
    body = {"query": query, "limit": min(n, 20), "sources": ["web"]}
    if recency:
        body["tbs"] = {"day": "qdr:d", "week": "qdr:w", "month": "qdr:m", "year": "qdr:y"}[recency]
    resp = await client.post("https://api.firecrawl.dev/v2/search", json=body, headers={"Authorization": f"Bearer {key}"})
    raise_for(resp, key)
    data = resp.json().get("data") or {}
    items = data.get("web") if isinstance(data, dict) else data  # v2: {"web": [...]}, v1: [...]
    return [_result(r.get("title"), r.get("url"), r.get("description") or r.get("snippet"), r.get("date"))
            for r in items or [] if isinstance(r, dict)]


async def _serper(client, key, base, query, n, recency):
    body = {"q": query, "num": min(n, 20)}
    if recency:
        body["tbs"] = {"day": "qdr:d", "week": "qdr:w", "month": "qdr:m", "year": "qdr:y"}[recency]
    resp = await client.post("https://google.serper.dev/search", json=body, headers={"X-API-KEY": key})
    raise_for(resp, key)
    data = resp.json()
    out = []
    box = data.get("answerBox") or {}
    if box.get("answer") or box.get("snippet"):
        out.append(_result(box.get("title") or "Ответ Google", box.get("link") or "", box.get("answer") or box.get("snippet")))
    out += [_result(r.get("title"), r.get("link"), r.get("snippet"), r.get("date")) for r in data.get("organic") or []]
    return out


async def _searxng(client, key, base, query, n, recency):
    if not base:
        raise SearchError(REQUEST, "SearXNG: no address")
    params = {"q": query, "format": "json"}
    if recency:
        params["time_range"] = recency
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    resp = await client.get(f"{base.rstrip('/')}/search", params=params, headers=headers)
    if resp.status_code == 403:  # the JSON format is off in settings.yml
        raise SearchError(INVALID, "SearXNG refused format=json: add «json» to search.formats in settings.yml", 403)
    raise_for(resp, key)
    try:
        data = resp.json()
    except ValueError:
        raise SearchError(REQUEST, "SearXNG did not answer with JSON (is this the instance address?)") from None
    return [_result(r.get("title"), r.get("url"), r.get("content"), r.get("publishedDate"))
            for r in data.get("results") or []][:n]


ADAPTERS: dict[str, Adapter] = {"tavily": _tavily, "exa": _exa, "brave": _brave, "langsearch": _langsearch,
                                "firecrawl": _firecrawl, "serper": _serper, "searxng": _searxng}


# ------------------------------------------------------------------ DuckDuckGo (no key)

_DDG_LINK = re.compile(r'<a[^>]*class="[^"]*\bresult__a\b[^"]*"[^>]*>(.*?)</a>', re.S | re.I)
_DDG_SNIPPET = re.compile(r'class="[^"]*\bresult__snippet\b[^"]*"[^>]*>(.*?)</(?:a|div|td)>', re.S | re.I)
_HREF = re.compile(r'href="([^"]+)"', re.I)


def _ddg_url(href: str) -> str:
    href = html.unescape(href)
    if href.startswith("//"):
        href = "https:" + href
    parts = urlsplit(href)
    if parts.netloc.endswith("duckduckgo.com") and parts.path.startswith("/l/"):
        target = parse_qs(parts.query).get("uddg")
        if target:
            return target[0]
    return href


def parse_duckduckgo(page: str, n: int) -> list[dict]:
    links = list(_DDG_LINK.finditer(page))
    out = []
    for i, m in enumerate(links):
        href = _HREF.search(m.group(0))
        if not href:
            continue
        url = _ddg_url(href.group(1))
        if "duckduckgo.com/y.js" in url or not url.startswith("http"):  # ads
            continue
        end = links[i + 1].start() if i + 1 < len(links) else len(page)
        snip = _DDG_SNIPPET.search(page, m.end(), end)
        out.append(_result(m.group(1), url, snip.group(1) if snip else ""))
        if len(out) >= n:
            break
    return out


async def duckduckgo(client: httpx.AsyncClient, query: str, n: int, recency: str | None) -> list[dict]:
    params = {"q": query}
    if recency:
        params["df"] = recency[0]
    resp = await client.get("https://html.duckduckgo.com/html/", params=params, headers={"User-Agent": UA})
    raise_for(resp)
    results = parse_duckduckgo(resp.text, n)
    if not results and re.search(r"anomaly|captcha|challenge", resp.text, re.I):
        raise SearchError(LIMITED, "DuckDuckGo asked for a captcha (too many searches from this server)", resp.status_code)
    return results
