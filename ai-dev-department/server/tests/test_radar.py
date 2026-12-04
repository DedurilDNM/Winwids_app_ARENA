"""The radar (AI news + API catalogue): parsers, the refresh against a fake network, «new»
detection, conditional GETs, back-off, and the REST API with its ETag."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.radar import parse
from app.radar.service import Radar, load_catalog

RSS = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>Lab</title>
<item><title>Introducing Model X &amp; a free tier</title><link>https://lab.example/x</link>
<description>&lt;p&gt;Now on the &lt;b&gt;Groq&lt;/b&gt; API, rate limits doubled.&lt;/p&gt;</description>
<pubDate>Wed, 02 Dec 2026 10:00:00 GMT</pubDate><guid>x-1</guid></item>
<item><title>Bad link</title><link>javascript:alert(1)</link></item>
<item><title>Cooking with friends</title><link>https://lab.example/food</link></item>
</channel></rss>"""

ATOM = b"""<?xml version="1.0" encoding="utf-8"?><feed xmlns="http://www.w3.org/2005/Atom"><title>Blog</title>
<entry><title>New Gemini pricing</title><link rel="alternate" href="https://blog.example/g"/><id>tag:g</id>
<updated>2026-12-03T08:00:00Z</updated><summary type="html">Cheaper &lt;i&gt;tokens&lt;/i&gt;</summary></entry></feed>"""

GROQ_MD = """# Rate limits
| MODEL ID | RPM | RPD | TPM | TPD |
|---|---|---|---|---|
| openai/gpt-oss-120b | 30 | 1K | 8K | 200K |
| whisper-large-v3 | 20 | 2K | - | - |
"""


def test_feeds_become_plain_text_with_safe_links():
    items = parse.parse_feed(RSS)
    assert [i["title"] for i in items] == ["Introducing Model X & a free tier", "Cooking with friends"]  # javascript: dropped
    x = items[0]
    assert x["url"] == "https://lab.example/x"
    assert x["summary"] == "Now on the Groq API, rate limits doubled."  # no markup survives
    assert x["published"] == "2026-12-02T10:00:00+00:00"
    a = parse.parse_feed(ATOM)[0]
    assert (a["title"], a["url"], a["summary"]) == ("New Gemini pricing", "https://blog.example/g", "Cheaper tokens")
    with pytest.raises(ValueError):
        parse.parse_feed(b"<html><body>not a feed</body></html>")
    with pytest.raises(ValueError):
        parse.parse_feed(b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "aaaa">]><rss/>')
    assert parse.safe_url("data:text/html,x") is None and parse.safe_url("https://a.b/c") == "https://a.b/c"
    assert len(parse.plain("word " * 200, 50)) <= 50


def test_markdown_limit_tables():
    rows = parse.parse_md_tables(GROQ_MD)
    assert rows[0] == {"model": "openai/gpt-oss-120b", "rpm": 30, "rpd": 1000, "tpm": 8000, "tpd": 200000}
    assert rows[1]["tpm"] is None and rows[1]["rpd"] == 2000
    assert parse.number("14.4K") == 14400 and parse.number("1,000") == 1000 and parse.number("1M") == 1_000_000


def test_the_catalogue_is_complete_and_links_to_the_pool():
    from app.agents.providers import PROVIDERS

    services = load_catalog()
    assert len(services) >= 15 and len({s["id"] for s in services}) == len(services)
    for s in services:
        assert s["access"] in ("free", "trial", "paid") and s["card"] in ("no", "yes", "paid", None), s["id"]
        assert s["confidence"] in ("official", "sources", "conflict", "estimate"), s["id"]
        assert set(s["limits"]) == {"rpm", "rpd", "tpm", "tpd", "tokens_month"}, s["id"]
        if s["pool"]:
            assert s["pool"]["provider"] in PROVIDERS, s["id"]
            if s["pool"]["provider"] == "custom":
                assert s["pool"]["base_url"].startswith("https://"), s["id"]
        for src in s["sources"]:
            assert src["url"].startswith("https://") and src["date"], s["id"]


class FakeNet:
    """Answers per URL; honours If-None-Match like a real server; counts requests."""

    def __init__(self, routes: dict[str, object]):
        self.routes = routes
        self.calls: list[tuple[str, str | None]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.calls.append((url, request.headers.get("if-none-match")))
        r = self.routes.get(url)
        if r is None:
            return httpx.Response(404)
        if isinstance(r, int):
            return httpx.Response(r)
        body = r if isinstance(r, bytes) else json.dumps(r).encode() if isinstance(r, (dict, list)) else str(r).encode()
        etag = '"' + str(abs(hash(body))) + '"'
        if request.headers.get("if-none-match") == etag:
            return httpx.Response(304)
        return httpx.Response(200, content=body, headers={"ETag": etag})


SOURCES = [
    {"id": "lab", "name": "Lab", "kind": "feed", "url": "https://lab.example/rss", "match": r"\b(model|API|tier)\b"},
    {"id": "orm", "name": "OpenRouter: модели", "kind": "openrouter_models", "url": "https://or.example/models", "service": "openrouter"},
    {"id": "groq-limits", "name": "Groq: лимиты", "kind": "limits_page", "parse": "md_table", "url": "https://groq.example/limits.md", "service": "groq"},
]


class Clock:
    def __init__(self):
        self.t = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.t


def make(tmp_path, net: FakeNet, clock: Clock) -> Radar:
    return Radar(tmp_path / "radar.json", sources=SOURCES, catalog=load_catalog(), interval_minutes=60,
                 client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(net.handler)), clock=clock)


def test_refresh_detects_new_things_and_costs_nothing_when_nothing_changed(tmp_path):
    models = {"data": [{"id": "a/one", "name": "One", "pricing": {"prompt": "0.1", "completion": "0.2"}},
                       {"id": "b/two:free", "name": "Two", "pricing": {"prompt": "0", "completion": "0"}}]}
    net = FakeNet({"https://lab.example/rss": RSS, "https://or.example/models": models, "https://groq.example/limits.md": GROQ_MD})
    clock = Clock()
    r = make(tmp_path, net, clock)

    # first read = a baseline: feed items keep their own date, model lists and pages are only remembered
    asyncio.run(r.refresh())
    items = r.state["items"]
    assert [i["title"] for i in items] == ["Introducing Model X & a free tier"]  # «Cooking» filtered out by `match`
    x = items[0]
    assert x["first_seen"] == "2026-12-02T10:00:00+00:00"
    assert set(x["tags"]) >= {"models", "free", "limits", "api"} and "groq" in x["services"]
    groq = next(s for s in r.services() if s["id"] == "groq")
    assert groq["live"]["model"] == "openai/gpt-oss-120b" and groq["limits"]["rpd"] == 1000 and groq["changed_at"] is None
    orr = next(s for s in r.services() if s["id"] == "openrouter")
    assert orr["live"]["free_models"] == 1 and orr["live"]["models"] == 2
    assert r.counts_since("2026-12-03T00:00:00Z") == {"news": 0, "services": 0}

    # an hour later nothing changed: conditional GETs, all 304, nothing new
    net.calls.clear()
    clock.t += timedelta(minutes=70)
    assert asyncio.run(r.refresh()) == 0
    assert len(net.calls) == 3 and all(etag for _, etag in net.calls)

    # then: a new free model, a limit change, a new post
    models["data"].append({"id": "c/three:free", "name": "Three", "context_length": 131072, "pricing": {"prompt": "0", "completion": "0"}})
    net.routes["https://groq.example/limits.md"] = GROQ_MD.replace("| 30 | 1K |", "| 60 | 2K |")
    net.routes["https://lab.example/rss"] = RSS.replace(b"<item><title>Bad", b"<item><title>New API tier</title><link>https://lab.example/n</link></item><item><title>Bad")
    seen = r.clock().isoformat()
    clock.t += timedelta(minutes=70)
    added = asyncio.run(r.refresh())
    titles = [i["title"] for i in r.state["items"]]
    assert added == 3, titles
    assert "OpenRouter: новая модель Three (бесплатная)" in titles
    assert "Groq: изменились лимиты" in titles and "New API tier" in titles
    assert not any(t.startswith("OpenRouter: Бесплатных моделей") for t in titles)  # Three is new, not «became free»
    lim = next(i for i in r.state["items"] if i["title"] == "Groq: изменились лимиты")
    assert "RPM 30 → 60" in lim["summary"] and "RPD 1000 → 2000" in lim["summary"]
    groq = next(s for s in r.services() if s["id"] == "groq")
    assert groq["limits"]["rpm"] == 60 and groq["changed_at"] and "RPM 30 → 60" in groq["change"]
    assert r.counts_since(seen) == {"news": 3, "services": 1}

    # the state survives a restart, and nothing is due yet
    r2 = make(tmp_path, net, clock)
    assert len(r2.state["items"]) == len(r.state["items"]) and r2.due() == []


def test_a_failing_source_backs_off_and_is_shown(tmp_path):
    net = FakeNet({"https://lab.example/rss": 503, "https://or.example/models": {"data": []}, "https://groq.example/limits.md": GROQ_MD})
    clock = Clock()
    r = make(tmp_path, net, clock)
    asyncio.run(r.refresh())
    st = r.state["sources"]["lab"]
    assert st["error"] == "HTTP 503" and st["fails"] == 1
    first = datetime.fromisoformat(st["next_at"]) - clock.t
    clock.t += first + timedelta(seconds=1)
    asyncio.run(r.refresh())
    second = datetime.fromisoformat(st["next_at"]) - clock.t
    assert st["fails"] == 2 and second > first * 1.5  # 1 h, then 2 h
    body, _ = r.payload()
    src = {s["id"]: s for s in json.loads(body)["sources"]}
    assert src["lab"]["ok"] is False and src["lab"]["error"] == "HTTP 503" and src["groq-limits"]["ok"] is True


def test_rest_api_with_etag_and_badge(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app
    from app.radar import service

    net = FakeNet({"https://lab.example/rss": RSS, "https://or.example/models": {"data": []}, "https://groq.example/limits.md": GROQ_MD})
    r = make(tmp_path, net, Clock())
    monkeypatch.setattr(service, "_radar", r)
    with TestClient(app) as client:
        assert client.get("/api/radar").status_code in (401, 403)  # sign-in needed
        token = client.post("/api/auth/login", json={"email": "admin@local", "password": "admin-test-pass"}).json()["access_token"]
        client.headers["Authorization"] = f"Bearer {token}"

        res = client.post("/api/radar/refresh")
        assert res.status_code == 200 and res.json()["started"] is True
        assert client.post("/api/radar/refresh").status_code == 429  # not twice in a row

        res = client.get("/api/radar")
        assert res.status_code == 200
        data = res.json()
        assert data["news"][0]["title"].startswith("Introducing Model X") and data["news"][0]["source_name"] == "Lab"
        assert any(s["id"] == "groq" and s["live"] for s in data["services"])
        again = client.get("/api/radar", headers={"If-None-Match": res.headers["etag"]})
        assert again.status_code == 304 and not again.content

        assert client.get("/api/radar/badge", params={"since": "2026-01-01T00:00:00Z"}).json()["news"] == 1
        assert client.get("/api/radar/badge").json() == {"news": 0, "services": 0}
