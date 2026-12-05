"""Web search for the agents: adapters, failover between the user's search keys, DuckDuckGo last,
the settings API and the WebSearch tool of both engines. The network is a fake (httpx.MockTransport)."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from app.engine import mcp_server, proxy
from app.websearch import search as ws
from app.websearch import services as sv
from tests.test_keypool import api  # noqa: F401  (the logged-in client fixture)

DDG_PAGE = """<html><body>
<div class="result results_links result--ad"><a rel="nofollow" class="result__a" href="https://duckduckgo.com/y.js?ad_domain=x">Ad</a>
<a class="result__snippet" href="#">buy now</a></div>
<div class="result results_links"><h2 class="result__title"><a rel="nofollow" class="result__a"
 href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fnews%3Fa%3D1&amp;rut=abc">Example <b>News</b></a></h2>
<a class="result__snippet" href="#">The <b>latest</b> news &amp; more</a></div>
<div class="result results_links"><h2 class="result__title"><a rel="nofollow" class="result__a" href="https://second.org/">Second</a></h2></div>
</body></html>"""


class Net:
    """A fake Internet: host -> handler(request) -> Response; every request is recorded."""

    def __init__(self, routes: dict):
        self.routes, self.seen = routes, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        handler = self.routes.get(request.url.host)
        if handler is None:
            return httpx.Response(599, text="no route")
        return handler(request) if callable(handler) else handler

    def hosts(self) -> list[str]:
        return [r.url.host for r in self.seen]


def _install(monkeypatch, routes: dict) -> Net:
    net = Net(routes)
    monkeypatch.setattr(ws, "_TRANSPORT", httpx.MockTransport(net))
    return net


TAVILY_OK = httpx.Response(200, json={"results": [
    {"title": "Tavily hit", "url": "https://t.example/1", "content": "<b>fresh</b> text", "published_date": "2026-12-01T10:00:00Z"}]})
EXA_OK = httpx.Response(200, json={"results": [
    {"title": "Exa hit", "url": "https://e.example/1", "publishedDate": "2026-11-30T00:00:00.000Z", "highlights": ["one", "two"]}]})


def _clear(api):
    for k in api.get("/api/search/keys").json()["keys"]:
        api.delete(f"/api/search/keys/{k['id']}")


def _add(api, service, key="", base_url=None, expect=201):
    r = api.post("/api/search/keys", json={"service": service, "key": key, "base_url": base_url})
    assert r.status_code == expect, r.text
    return r.json()


# ------------------------------------------------------------------ adapters

@pytest.mark.parametrize("service,host,answer,check", [
    ("tavily", "api.tavily.com", TAVILY_OK, lambda r: r[0]["snippet"] == "fresh text" and r[0]["date"] == "2026-12-01"),
    ("exa", "api.exa.ai", EXA_OK, lambda r: r[0]["snippet"] == "one … two" and r[0]["date"] == "2026-11-30"),
    ("brave", "api.search.brave.com", httpx.Response(200, json={"web": {"results": [
        {"title": "Brave <strong>hit</strong>", "url": "https://b.example/", "description": "desc", "extra_snippets": ["more"],
         "page_age": "2026-11-29T00:00:00"}]}}), lambda r: r[0]["title"] == "Brave hit" and r[0]["snippet"] == "desc … more"),
    ("langsearch", "api.langsearch.com", httpx.Response(200, json={"code": 200, "data": {"webPages": {"value": [
        {"name": "Lang hit", "url": "https://l.example/", "snippet": "snip", "datePublished": "2026-11-28T08:00:00Z"}]}}}),
     lambda r: r[0]["title"] == "Lang hit" and r[0]["date"] == "2026-11-28"),
    ("firecrawl", "api.firecrawl.dev", httpx.Response(200, json={"success": True, "data": {"web": [
        {"url": "https://f.example/", "title": "Fire hit", "description": "d"}]}}), lambda r: r[0]["url"] == "https://f.example/"),
    ("serper", "google.serper.dev", httpx.Response(200, json={"answerBox": {"answer": "42"}, "organic": [
        {"title": "Serper hit", "link": "https://s.example/", "snippet": "s", "date": "Nov 30, 2026"}]}),
     lambda r: r[0]["snippet"] == "42" and r[1]["url"] == "https://s.example/"),
    ("searxng", "searx.example", httpx.Response(200, json={"results": [
        {"title": "Searx hit", "url": "https://x.example/", "content": "c"}]}), lambda r: r[0]["title"] == "Searx hit"),
])
def test_each_adapter_speaks_its_service(service, host, answer, check):
    seen = []

    def handler(request):
        seen.append(request)
        return answer

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            return await sv.ADAPTERS[service](http, "secret-key-1234", "https://searx.example" if service == "searxng" else None,
                                              "ai news", 5, "week")

    results = asyncio.run(go())
    assert seen[0].url.host == host
    assert check(results), results
    raw = seen[0].content.decode() + str(seen[0].url) + json.dumps(dict(seen[0].headers))
    if service != "searxng":
        assert "secret-key-1234" in raw  # the key goes in the service's own header
    assert "ai" in raw and ("week" in raw or "pw" in raw or "qdr" in raw or "oneWeek" in raw or "startPublishedDate" in raw)


@pytest.mark.parametrize("code,body,kind,long", [
    (401, {"detail": {"error": "Unauthorized: missing or invalid API key."}}, sv.INVALID, False),
    (429, {"error": "Too many requests"}, sv.LIMITED, False),
    (432, {"detail": {"error": "This request exceeds your plan's set usage limit."}}, sv.LIMITED, True),
    (402, {"error": "Insufficient credits"}, sv.LIMITED, True),
    (400, {"message": "Not enough credits", "statusCode": 400}, sv.LIMITED, True),
    (403, {"message": "Forbidden"}, sv.INVALID, False),
    (503, "busy", sv.TRANSIENT, False),
    (422, {"error": "bad parameter"}, sv.REQUEST, False),
])
def test_http_errors_become_the_right_kind(code, body, kind, long):
    resp = httpx.Response(code, json=body) if isinstance(body, dict) else httpx.Response(code, text=body)
    with pytest.raises(sv.SearchError) as err:
        sv.raise_for(resp, "secret")
    assert err.value.kind == kind and err.value.long == long


def test_the_key_never_shows_in_an_error():
    resp = httpx.Response(401, json={"error": "invalid key tvly-abcdef123456"})
    with pytest.raises(sv.SearchError) as err:
        sv.raise_for(resp, "tvly-abcdef123456")
    assert "abcdef" not in str(err.value)


def test_duckduckgo_page_is_parsed_without_ads():
    results = sv.parse_duckduckgo(DDG_PAGE, 5)
    assert [r["url"] for r in results] == ["https://example.com/news?a=1", "https://second.org/"]
    assert results[0]["title"] == "Example News" and results[0]["snippet"] == "The latest news & more"


# ------------------------------------------------------------------ the settings API and failover

def test_keys_api_and_failover_between_services(api, monkeypatch):
    _clear(api)
    me = api.get("/api/auth/me").json()
    assert [s["id"] for s in api.get("/api/search/services").json()][:3] == ["tavily", "exa", "brave"]

    calls = {"tavily": 0}

    def tavily(request):
        key = request.headers["authorization"].split()[-1]
        if key == "tvly-bad-0000":
            return httpx.Response(401, json={"detail": {"error": "Unauthorized"}})
        calls["tavily"] += 1
        if calls["tavily"] > 1:  # the first call is the check when the key is added
            return httpx.Response(432, json={"detail": {"error": "This request exceeds your plan's set usage limit."}})
        return TAVILY_OK

    net = _install(monkeypatch, {"api.tavily.com": tavily, "api.exa.ai": EXA_OK})
    r = api.post("/api/search/keys", json={"service": "tavily", "key": "tvly-bad-0000"})
    assert r.status_code == 400 and "did not accept" in r.json()["detail"]
    tav = _add(api, "tavily", "tvly-good-1111")
    assert tav["tail"] == "1111" and tav["status"] == "available" and "good" not in json.dumps(tav)
    _add(api, "tavily", "tvly-good-1111", expect=409)
    _add(api, "exa", "exa-key-2222")

    # Tavily is out of quota now: Exa answers, the Tavily key rests
    out = asyncio.run(ws.web_search(me["id"], "ai news", max_results=3))
    assert out.service == "exa" and out.results[0]["title"] == "Exa hit"
    assert out.tried[0]["service"] == "tavily" and out.tried[0]["kind"] == sv.LIMITED
    text = out.text()
    assert "Exa" in text and "https://e.example/1" in text and "Tavily" in text and "WebFetch" in text
    keys = {k["service"]: k for k in api.get("/api/search/keys").json()["keys"]}
    assert keys["tavily"]["status"] == "limited" and keys["tavily"]["retry_in"] > 3 * 3600
    assert keys["exa"]["requests"] == 2

    # the resting key is not asked again
    before = calls["tavily"]
    out = asyncio.run(ws.web_search(me["id"], "more news"))
    assert out.service == "exa" and calls["tavily"] == before

    # turned off: skipped; the test endpoint shows who answered
    api.patch(f"/api/search/keys/{keys['exa']['id']}", json={"disabled": True})
    _install(monkeypatch, {"html.duckduckgo.com": httpx.Response(200, text=DDG_PAGE)})
    r = api.post("/api/search/test", json={"query": "news"}).json()
    assert r["ok"] and r["service"] == "duckduckgo" and r["results"][0]["url"] == "https://example.com/news?a=1"
    assert any(t["service"] == "tavily" for t in r["tried"]) is False  # still resting: not tried at all

    # «Проверить» brings a key back when the service answers again
    _install(monkeypatch, {"api.tavily.com": TAVILY_OK})
    r = api.post(f"/api/search/keys/{keys['tavily']['id']}/check").json()
    assert r["ok"] and r["key"]["status"] == "available"
    assert len(net.seen) >= 3


def test_refused_key_is_skipped_and_everything_down_is_an_error(api, monkeypatch):
    _clear(api)
    me = api.get("/api/auth/me").json()
    _install(monkeypatch, {"api.search.brave.com": httpx.Response(200, json={"web": {"results": []}})})
    brave = _add(api, "brave", "BSA-key-3333")

    _install(monkeypatch, {"api.search.brave.com": httpx.Response(401, json={"error": {"detail": "invalid token"}}),
                           "html.duckduckgo.com": httpx.Response(200, text="<html>anomaly-modal captcha</html>")})
    out = asyncio.run(ws.web_search(me["id"], "anything"))
    assert not out.ok and "failed" in out.text() and "captcha" in out.text()
    key = api.get("/api/search/keys").json()["keys"][0]
    assert key["id"] == brave["id"] and key["status"] == "invalid"

    net = _install(monkeypatch, {"html.duckduckgo.com": httpx.Response(200, text=DDG_PAGE)})
    out = asyncio.run(ws.web_search(me["id"], "anything"))
    assert out.service == "duckduckgo" and net.hosts() == ["html.duckduckgo.com"]  # the refused key is not retried


def test_searxng_needs_an_address_and_no_key(api, monkeypatch):
    _clear(api)
    _install(monkeypatch, {"searx.example": httpx.Response(200, json={"results": []})})
    r = api.post("/api/search/keys", json={"service": "searxng"})
    assert r.status_code == 400
    k = _add(api, "searxng", base_url="https://searx.example/search")
    assert k["base_url"] == "https://searx.example" and k["tail"] == "" and k["label"] == "searx.example"
    _install(monkeypatch, {"searx.example": httpx.Response(403, text="Forbidden")})
    r = api.post(f"/api/search/keys/{k['id']}/check").json()
    assert not r["ok"] and "json" in r["reason"]


def test_several_keys_of_one_service_take_turns(api, monkeypatch):
    _clear(api)
    me = api.get("/api/auth/me").json()
    used = []

    def tavily(request):
        used.append(request.headers["authorization"][-4:])
        return TAVILY_OK

    _install(monkeypatch, {"api.tavily.com": tavily})
    _add(api, "tavily", "tvly-one-aaaa")
    _add(api, "tavily", "tvly-two-bbbb")
    used.clear()
    for _ in range(4):
        assert asyncio.run(ws.web_search(me["id"], "q")).service == "tavily"
    assert used == ["aaaa", "bbbb", "aaaa", "bbbb"]


# ------------------------------------------------------------------ the tool in both engines

def test_the_engine_gets_a_websearch_tool(api, monkeypatch):
    _clear(api)
    names = [t["name"] for t in mcp_server.TOOLS]
    assert "WebSearch" in names
    me = api.get("/api/auth/me").json()
    _install(monkeypatch, {"api.exa.ai": EXA_OK})
    _add(api, "exa", "exa-key-5555")
    token = proxy.open_access(proxy.RunAccess(user_id=me["id"], run_id=31, models={}, default_provider="custom"))
    try:
        r = api.post(f"/api/llm-proxy/{token}/aidd/websearch", json={"query": "ai", "recency": "week"}).json()
        assert not r["is_error"] and "Exa hit" in r["text"]
    finally:
        proxy.close_access(token)
    assert api.post(f"/api/llm-proxy/{token}/aidd/websearch", json={"query": "ai"}).status_code in (401, 403, 404)

    from app.engine import claude_code

    assert "mcp__aidd__WebSearch" in claude_code.APPEND_PROMPT and "duckduckgo" not in claude_code.APPEND_PROMPT


def test_the_builtin_agents_get_websearch_too(api, monkeypatch, tmp_path):
    from app.agents.department import ROLE_TOOLS
    from app.agents.tools import TOOLS, ToolContext, describe_call, run_tool

    assert "WebSearch" in TOOLS and all("WebSearch" in ROLE_TOOLS[r] for r in ("Orchestrator", "Architect", "Coder"))
    assert describe_call("WebSearch", {"query": "новости ИИ"}) == "новости ИИ"
    _clear(api)
    me = api.get("/api/auth/me").json()
    _install(monkeypatch, {"api.exa.ai": EXA_OK})
    _add(api, "exa", "exa-key-6666")
    ctx = ToolContext(workspace=tmp_path, user_id=me["id"])
    text, is_error = asyncio.run(run_tool(ctx, "WebSearch", {"query": "ai", "max_results": 3}))
    assert not is_error and "Exa hit" in text
    _install(monkeypatch, {})
    monkeypatch.setattr(ws.get_settings(), "SEARCH_DUCKDUCKGO", False)
    api.patch(f"/api/search/keys/{api.get('/api/search/keys').json()['keys'][0]['id']}", json={"disabled": True})
    text, is_error = asyncio.run(run_tool(ctx, "WebSearch", {"query": "ai"}))
    assert is_error and "failed" in text


def test_shell_check_prints_who_answered_without_secrets(api, monkeypatch, capsys):
    """`python -m app.websearch "query"` on the server: the same search agents run, per user with keys."""
    import asyncio

    from app.websearch import __main__ as check

    _clear(api)
    monkeypatch.setattr(ws.get_settings(), "SEARCH_DUCKDUCKGO", False)
    _install(monkeypatch, {"api.tavily.com": TAVILY_OK})
    _add(api, "tavily", "tvly-shell-2222")
    assert asyncio.run(check.main("fastapi latest version")) == 0
    out = capsys.readouterr().out
    assert "OK: Tavily answered" in out and "https://t.example/1" in out and "tvly-shell" not in out

    _install(monkeypatch, {"api.tavily.com": httpx.Response(401, json={"detail": {"error": "Unauthorized"}})})
    assert asyncio.run(check.main("fastapi latest version")) == 1
    out = capsys.readouterr().out
    assert "skipped Tavily" in out and "FAILED" in out and "tvly-shell" not in out
    _clear(api)
