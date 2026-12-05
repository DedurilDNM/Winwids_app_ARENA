"""Claude Code as the engine: the model proxy over the key pool, the stream-json -> chat events
translation, the sandbox, skills and agents, and the engine choice. (The real CLI end to end:
web/tests/e2e-engine.mjs.)"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app.agents.runtime import AgentSpec
from app.engine import claude_code, proxy

from tests.test_keypool import api  # noqa: F401  (the logged-in client fixture)


def _sse(text="hi", inp=200, out=40) -> bytes:
    events = [
        ("message_start", {"type": "message_start", "message": {"id": "m", "usage": {"input_tokens": inp, "output_tokens": 1}}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}}),
        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": out}}),
        ("message_stop", {"type": "message_stop"})]
    return "".join(f"event: {k}\ndata: {json.dumps(v, ensure_ascii=False)}\n\n" for k, v in events).encode()


def _add_key(api, secret, base="https://agg.example/v1", provider="custom"):
    from app.agents import llm

    def ok(request):
        if request.url.path.endswith("/key"):  # OpenRouter's key info
            return httpx.Response(200, json={"data": {"limit_remaining": None}})
        return httpx.Response(200, json={"data": [{"id": "cc/claude-opus-5-5"}]})

    transport = httpx.MockTransport(ok)
    orig = llm.CLIENT_FACTORY
    llm.CLIENT_FACTORY = lambda provider, s, b: llm.OpenAICompatible(provider, s, b, transport=transport)
    try:
        r = api.post("/api/keys", json={"provider": provider, "key": secret,
                                        **({"base_url": base} if provider == "custom" else {})})
    finally:
        llm.CLIENT_FACTORY = orig
    assert r.status_code == 201, r.text
    return r.json()


def test_the_proxy_streams_through_the_pool_and_rotates_limited_keys(api, monkeypatch):
    _add_key(api, "sk-first-1111")
    _add_key(api, "sk-second-2222")
    seen = []

    def upstream(request):
        key = request.headers["x-api-key"]
        seen.append((str(request.url), key[-4:], request.headers.get("anthropic-beta"), json.loads(request.content)["model"]))
        if key.endswith("1111"):
            return httpx.Response(429, json={"type": "error", "error": {"type": "rate_limit_error", "message": "slow down"}},
                                  headers={"retry-after": "60"})
        return httpx.Response(200, content=_sse("привет"), headers={"content-type": "text/event-stream"})

    monkeypatch.setattr(proxy, "HTTP_TRANSPORT", httpx.MockTransport(upstream))
    me = api.get("/api/auth/me").json()
    access = proxy.RunAccess(user_id=me["id"], run_id=1, models={"cc/claude-opus-5-5": "custom"}, default_provider="custom")
    token = proxy.open_access(access)
    try:
        for _ in range(2):  # whichever key comes first, the answer arrives
            r = api.post(f"/api/llm-proxy/{token}/v1/messages?beta=true",
                         json={"model": "cc/claude-opus-5-5", "stream": True, "messages": []},
                         headers={"anthropic-beta": "claude-code-20250219", "anthropic-version": "2023-06-01",
                                  "Authorization": "Bearer ignored"})
            assert r.status_code == 200 and "привет" in r.text and "message_stop" in r.text
        assert seen[0][0] == "https://agg.example/v1/messages?beta=true" and seen[-1][2] == "claude-code-20250219"
        assert {k for _, k, _, _ in seen} >= {"2222"}
        keys = {k["tail"]: k for k in api.get("/api/keys").json()["keys"]}
        assert keys["1111"]["status"] == "limited"  # left the pool; re-checked in the background
        assert keys["2222"]["requests"] == 2 and keys["2222"]["tokens_in"] == 400 and keys["2222"]["tokens_out"] == 80
        assert access.tokens == [400, 80]
        assert api.get(f"/api/llm-proxy/{token}/v1/models").json()["data"][0]["id"] == "cc/claude-opus-5-5"
    finally:
        proxy.close_access(token)
    assert api.post(f"/api/llm-proxy/{token}/v1/messages", json={}).status_code == 401  # gone with its run
    assert api.post("/api/llm-proxy/made-up/v1/messages", json={}).status_code == 401


def test_proxy_errors_are_anthropic_shaped(api, monkeypatch):
    _add_key(api, "sk-third-3333")
    monkeypatch.setattr(proxy, "HTTP_TRANSPORT", httpx.MockTransport(
        lambda r: httpx.Response(400, json={"type": "error", "error": {"type": "invalid_request_error", "message": "bad tool"}})))
    me = api.get("/api/auth/me").json()
    token = proxy.open_access(proxy.RunAccess(user_id=me["id"], run_id=2, models={}, default_provider="custom"))
    try:
        r = api.post(f"/api/llm-proxy/{token}/v1/messages", json={"model": "x", "messages": []})
        assert r.status_code == 400 and r.json()["error"]["message"] == "bad tool"
        keys = api.get("/api/keys").json()["keys"]
        assert keys[0]["status"] == "available"  # a bad request is not the key's fault
    finally:
        proxy.close_access(token)


def test_anthropic_base_addresses():
    assert proxy.anthropic_base("custom", "https://anymodel.org/v1") == "https://anymodel.org"
    assert proxy.anthropic_base("custom", "https://x.example/api/") == "https://x.example/api"
    assert proxy.anthropic_base("anthropic", None) == "https://api.anthropic.com"
    assert proxy.anthropic_base("groq", None) is None


# ------------------------------------------------------------------ another model takes over mid-turn

def _openai_sse(text="ok") -> bytes:
    chunks = [{"choices": [{"delta": {"content": text}}]},
              {"choices": [{"delta": {}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 50, "completion_tokens": 5}}]
    return b"".join(b"data: " + json.dumps(c).encode() + b"\n\n" for c in chunks) + b"data: [DONE]\n\n"


HISTORY = [  # a turn in the middle: the model thought, called a tool, got its result
    {"role": "user", "content": "почини тесты"},
    {"role": "assistant", "content": [{"type": "thinking", "thinking": "смотрю", "signature": "sig-of-model-a"},
                                      {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "pytest"}}]},
    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "1 failed"}]},
]


def _limited_lead(api, monkeypatch, fallbacks):
    """The lead's only key is always at its limit; OpenRouter answers. Returns (seen, events, token)."""
    _add_key(api, "sk-lead-1111")
    _add_key(api, "sk-or-free-9999", provider="openrouter")
    seen, events = [], []

    def upstream(request):
        key = (request.headers.get("x-api-key") or request.headers["authorization"].split()[-1])
        seen.append((str(request.url), key[-4:], json.loads(request.content)))
        if key.endswith("1111"):
            return httpx.Response(429, json={"type": "error", "error": {"type": "rate_limit_error", "message": "limit"}})
        return httpx.Response(200, content=_openai_sse("продолжаю"), headers={"content-type": "text/event-stream"})

    async def emit(agent, event):
        events.append(event)

    monkeypatch.setattr(proxy, "HTTP_TRANSPORT", httpx.MockTransport(upstream))
    me = api.get("/api/auth/me").json()
    access = proxy.RunAccess(user_id=me["id"], run_id=7, models={"cc/claude-opus-5-5": "custom"},
                             default_provider="custom", emit=emit, fallbacks={"cc/claude-opus-5-5": fallbacks})
    return seen, events, proxy.open_access(access)


def test_a_limited_provider_hands_the_turn_to_the_fallback_model(api, monkeypatch):
    seen, events, token = _limited_lead(api, monkeypatch, [{"provider": "openrouter", "model": "moonshotai/kimi-k3"}])
    try:
        body = {"model": "cc/claude-opus-5-5", "stream": True, "messages": HISTORY,
                "thinking": {"type": "enabled", "budget_tokens": 4000}}
        r = api.post(f"/api/llm-proxy/{token}/v1/messages", json=body)
        assert r.status_code == 200 and "продолжаю" in r.text and "message_stop" in r.text  # the turn goes on
        url, key, sent = seen[-1]
        assert url == "https://openrouter.ai/api/v1/chat/completions" and key == "9999"
        assert sent["model"] == "moonshotai/kimi-k3"
        # the whole conversation went along: the tool call and its result
        assert [m["role"] for m in sent["messages"]] == ["user", "assistant", "tool"]
        assert sent["messages"][1]["tool_calls"][0]["id"] == "toolu_1" and sent["messages"][2]["content"] == "1 failed"
        assert [(e["type"], e["from"], e["to"]) for e in events] == [
            ("model_switch", "custom:cc/claude-opus-5-5", "openrouter:moonshotai/kimi-k3")]
        assert events[0]["reason"].startswith("все ключи в лимите: …1111 limited")
        before = len(seen)
        r = api.post(f"/api/llm-proxy/{token}/v1/messages", json=body)  # the next step of the turn
        assert r.status_code == 200 and [k for _, k, _ in seen[before:]] == ["9999"]  # straight to the model that works
        assert len(events) == 1
    finally:
        proxy.close_access(token)


def test_without_fallbacks_the_strongest_model_with_a_free_key_takes_over(api, monkeypatch):
    seen, events, token = _limited_lead(api, monkeypatch, [])

    async def candidates(user_id):
        return [{"provider": "custom", "model": "cc/claude-opus-5-5", "score": 90},
                {"provider": "openrouter", "model": "big/strong-pro", "score": 80},
                {"provider": "openrouter", "model": "small/mini", "score": 40}]

    monkeypatch.setattr(proxy, "_candidates", candidates)
    try:
        r = api.post(f"/api/llm-proxy/{token}/v1/messages",
                     json={"model": "cc/claude-opus-5-5", "stream": True, "messages": HISTORY})
        assert r.status_code == 200 and "продолжаю" in r.text
        assert seen[-1][2]["model"] == "big/strong-pro"
        assert events[0]["to"] == "openrouter:big/strong-pro"
    finally:
        proxy.close_access(token)


def test_no_model_left_keeps_the_old_answer(api, monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "KEYPOOL_MAX_WAIT_SECONDS", 0)
    seen, events, token = _limited_lead(api, monkeypatch, [])

    async def candidates(user_id):
        return []

    monkeypatch.setattr(proxy, "_candidates", candidates)
    try:
        r = api.post(f"/api/llm-proxy/{token}/v1/messages", json={"model": "cc/claude-opus-5-5", "messages": []})
        assert r.status_code == 429 and r.json()["error"]["type"] == "rate_limit_error" and events == []
    finally:
        proxy.close_access(token)


def test_a_request_for_another_model_drops_only_the_thinking():
    body = {"model": "a", "messages": HISTORY + [{"role": "assistant", "content": [
        {"type": "redacted_thinking", "data": "x"}]}], "thinking": {"type": "enabled"}, "max_tokens": 9}
    out = proxy.for_model(body, "b")
    assert out["model"] == "b" and "thinking" not in out and out["max_tokens"] == 9
    assert [b["type"] for b in out["messages"][1]["content"]] == ["tool_use"]
    assert len(out["messages"]) == 3  # a message of thinking only is gone
    assert body["messages"][1]["content"][0]["type"] == "thinking"  # the original is untouched
    plain = {"model": "a", "messages": [{"role": "user", "content": "hi"}], "thinking": {"type": "enabled"}}
    assert proxy.for_model(plain, "b")["thinking"] == {"type": "enabled"}


# ------------------------------------------------------------------ stream-json -> chat events

def test_claude_code_events_become_chat_events():
    out = []

    async def emit(agent, e):
        out.append((agent, e))

    p = claude_code._Parse(emit, "Orchestrator", "cc/claude-opus-5-5")
    events = [
        {"type": "system", "subtype": "init", "session_id": "s-1"},
        {"type": "system", "subtype": "status", "status": "requesting"},
        {"type": "assistant", "parent_tool_use_id": None, "message": {"content": [
            {"type": "thinking", "thinking": "…"},
            {"type": "text", "text": "План готов"},
            {"type": "tool_use", "id": "t1", "name": "TodoWrite", "input": {"todos": [
                {"content": "Сверстать", "status": "in_progress", "activeForm": "Верстаю"}]}},
            {"type": "tool_use", "id": "a1", "name": "Agent", "input": {"subagent_type": "coder", "prompt": "…"}}]}},
        {"type": "system", "subtype": "task_started", "tool_use_id": "a1", "subagent_type": "coder", "description": "вёрстка"},
        {"type": "assistant", "parent_tool_use_id": "a1", "message": {"content": [
            {"type": "tool_use", "id": "w1", "name": "Write", "input": {"file_path": "p/index.html", "content": "<p>\n</p>\n"}}]}},
        {"type": "user", "parent_tool_use_id": "a1", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "w1", "content": "File created"}]}},
        {"type": "system", "subtype": "task_notification", "tool_use_id": "a1", "status": "completed", "summary": "готово"},
        {"type": "assistant", "parent_tool_use_id": None, "message": {"content": [
            {"type": "tool_use", "id": "s1", "name": "mcp__aidd__Screenshot", "input": {"path": "p/index.html"}}]}},
        {"type": "user", "parent_tool_use_id": None, "message": {"content": [
            {"type": "tool_result", "tool_use_id": "s1", "is_error": True, "content": [{"type": "text", "text": "no browser"}]}]}},
        {"type": "result", "subtype": "success", "is_error": False, "result": "Готово", "session_id": "s-1",
         "modelUsage": {"cc/claude-opus-5-5": {"inputTokens": 100, "outputTokens": 20, "cacheReadInputTokens": 50},
                        "mini": {"inputTokens": 10, "outputTokens": 5}}},
    ]

    async def go():
        for ev in events:
            await p.feed(ev)

    asyncio.run(go())
    kinds = [(a, e["type"]) for a, e in out]
    assert kinds == [("lead", "waiting"), ("lead", "text"), ("lead", "todos"), ("lead.1", "agent_start"),
                     ("lead.1", "tool"), ("lead.1", "tool_done"), ("lead.1", "agent_done"), ("lead", "tool"),
                     ("lead", "tool_done")]
    by = {(a, e["type"]): e for a, e in out}
    assert by[("lead.1", "agent_start")]["role"] == "Coder" and by[("lead.1", "agent_start")]["description"] == "вёрстка"
    assert by[("lead.1", "tool")]["arg"] == "p/index.html" and by[("lead.1", "tool_done")]["ok"]
    assert by[("lead", "todos")]["todos"] == [{"content": "Сверстать", "status": "in_progress"}]
    assert by[("lead", "tool")]["tool"] == "Screenshot" and by[("lead", "tool_done")]["note"] == "no browser"
    assert p.result == "Готово" and p.session_id == "s-1" and p.error is None and p.tokens == [160, 25]


def test_a_failed_result_is_an_error():
    async def emit(*a):
        pass

    p = claude_code._Parse(emit, "Orchestrator", "m")
    asyncio.run(p.feed({"type": "result", "is_error": True, "result": "API Error: 401 invalid key"}))
    assert p.error == "API Error: 401 invalid key"


# ------------------------------------------------------------------ sandbox, skills, agents, choice

def test_the_sandbox_hides_the_server_and_runs_the_real_binary(tmp_path, monkeypatch):
    from app.config import DATA_DIR, get_settings

    monkeypatch.setattr(get_settings(), "AGENT_BASH_SANDBOX", "auto")
    monkeypatch.setattr(claude_code.shutil, "which", lambda name: "/usr/bin/bwrap")
    ws = DATA_DIR / "workspaces" / "chat-test"
    argv = claude_code._sandbox(["/usr/local/bin/claude", "-p", "x"], ws, "/usr/local/bin/claude", [])
    assert argv[0] == "bwrap" and ["--tmpfs", str(DATA_DIR)] == argv[argv.index("--tmpfs", 9):argv.index("--tmpfs", 9) + 2] \
        or ("--tmpfs" in argv and str(DATA_DIR) in argv)
    i = argv.index("--bind")
    assert argv[i + 1] == str(ws.resolve())
    assert argv[-3:] == [str(Path("/usr/local/bin/claude").resolve()), "-p", "x"]
    monkeypatch.setattr(get_settings(), "AGENT_BASH_SANDBOX", "off")
    assert claude_code._sandbox(["claude", "-p"], ws, "claude", []) == ["claude", "-p"]


def test_skills_are_linked_where_claude_code_looks(tmp_path, monkeypatch):
    from app.agents import skills as skills_mod

    monkeypatch.setattr(skills_mod, "DATA_DIR", tmp_path / "data")
    skills_mod.install_text(7, "---\nname: brand\ndescription: Our voice.\n---\nBe brief.")
    home = tmp_path / "ws" / ".home"
    roots = claude_code._link_skills(home, 7, None)
    linked = {p.name for p in (home / ".claude" / "skills").iterdir()}
    assert {"brand", "html-prototype", "docx"} <= linked and (home / ".claude/skills/brand/SKILL.md").read_text().endswith("brief.")
    claude_code._link_skills(home, 7, ["brand"])  # a role limited to some skills
    assert {p.name for p in (home / ".claude" / "skills").iterdir()} == {"brand"}
    assert any(str(r).endswith("brand") for r in roots)


def test_roles_become_claude_code_agents_on_their_models():
    specs = {"Orchestrator": AgentSpec(role="Orchestrator", provider="custom", model="opus"),
             "Coder": AgentSpec(role="Coder", provider="custom", model="coder-model", instructions="Use TypeScript."),
             "Tester": AgentSpec(role="Tester", provider="custom", model="mini")}
    agents = claude_code._agents(specs, "Orchestrator")
    assert set(agents) == {"coder", "tester"}
    assert agents["coder"]["model"] == "coder-model" and "Use TypeScript." in agents["coder"]["prompt"]


def test_which_engine_runs(monkeypatch):
    from app.config import get_settings

    async def installed(refresh=False):
        return {"installed": True, "version": "2.1"}

    monkeypatch.setattr(claude_code, "status", installed)
    custom = AgentSpec(role="Orchestrator", provider="custom", model="m")
    groq = AgentSpec(role="Orchestrator", provider="groq", model="m")
    monkeypatch.setattr(get_settings(), "ENGINE", "auto")
    run = lambda *a: asyncio.run(claude_code.should_use(*a))  # noqa: E731
    assert run(None, custom) and run(None, groq)  # any aggregator: the proxy translates for OpenAI-protocol ones
    assert run("claude_code", groq) and not run("native", custom) and not run("native", groq)

    async def missing(refresh=False):
        return {"installed": False}

    monkeypatch.setattr(claude_code, "status", missing)
    assert not run("claude_code", custom)


def test_engine_setting_api(api, monkeypatch):
    async def installed(refresh=False):
        return {"installed": True, "version": "2.1.332"}

    monkeypatch.setattr(claude_code, "status", installed)
    got = api.get("/api/engine").json()
    assert got["installed"] and got["version"] == "2.1.332" and got["engine"] == "auto"
    assert api.put("/api/engine", json={"engine": "claude_code"}).json()["engine"] == "claude_code"
    assert api.put("/api/engine", json={"engine": "bogus"}).status_code == 422
    assert api.put("/api/engine", json={"engine": "auto"}).json()["engine"] == "auto"


# ------------------------------------------------------------------ the command line of a turn

class _FakeProc:
    def __init__(self, lines):
        self.pid = 999999
        self.returncode = None
        self._lines = [json.dumps(x).encode() + b"\n" for x in lines]

        async def gen(items):
            for i in items:
                yield i

        self.stdout = gen(self._lines)
        self.stderr = gen([])

    async def wait(self):
        self.returncode = 0
        return 0


def test_a_turn_passes_effort_and_turns_off_web_search_for_aggregators(tmp_path, monkeypatch):
    from app.agents.department import RunState

    seen = {}

    async def fake_exec(*argv, **kw):
        seen["argv"], seen["env"] = list(argv), kw["env"]
        return _FakeProc([{"type": "system", "subtype": "init", "session_id": "s-9"},
                          {"type": "result", "is_error": False, "result": "ok", "modelUsage": {}}])

    monkeypatch.setattr(claude_code, "find_binary", lambda: "/usr/bin/true")
    monkeypatch.setattr(claude_code.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(claude_code, "_sandbox", lambda argv, *a: argv)
    events = []

    class St(RunState):
        async def event(self, agent_id, data):
            events.append((agent_id, data["type"]))

        async def alive(self):
            return True

    ws = tmp_path / "ws"
    ws.mkdir()
    lead = AgentSpec(role="Orchestrator", provider="custom", model="cc/claude-opus-5-5", effort="max",
                     fallbacks=[{"provider": "custom", "model": "cc/claude-sonnet"}])
    st = St(1, 1, ws, {"Orchestrator": lead, "Coder": AgentSpec(role="Coder", provider="custom", model="coder-m")},
            asyncio.Semaphore(1))
    text = asyncio.run(claude_code.run_turn(st, "Orchestrator", lead, "Сделай", mode="department"))
    argv, env = seen["argv"], seen["env"]
    assert text == "ok"
    assert argv[argv.index("--effort") + 1] == "max"
    assert argv[argv.index("--autocompact") + 1] == "160000"  # not ~900k for a model name it does not know
    assert argv[argv.index("--disallowedTools") + 1] == "WebSearch"
    assert argv[argv.index("--fallback-model") + 1] == "cc/claude-sonnet"
    assert json.loads(argv[argv.index("--agents") + 1])["coder"]["model"] == "coder-m"
    assert argv[argv.index("--model") + 1] == "cc/claude-opus-5-5" and argv[-2:] == ["--", "Сделай"]
    assert env["ANTHROPIC_BASE_URL"].startswith("http://127.0.0.1:8000/api/llm-proxy/")
    assert "sk-" not in json.dumps(env)  # no pool key reaches Claude Code
    assert env["HOME"] == str(ws / ".home") and env["ENABLE_TOOL_SEARCH"] == "false"
    assert ("lead", "agent_done") in events
    direct = AgentSpec(role="Orchestrator", provider="anthropic", model="claude-opus-5-5")
    asyncio.run(claude_code.run_turn(st, "Orchestrator", direct, "x", mode="single"))
    assert "--disallowedTools" not in seen["argv"] and "--effort" not in seen["argv"]  # Anthropic runs web search


def test_effort_per_message(api, monkeypatch):
    from app.agents import department as dept

    monkeypatch.setattr(dept, "start", lambda run_id: None)  # no real turn
    _add_key(api, "sk-effort-4444")
    r = api.post("/api/chats", json={"prompt": "hi", "mode": "single", "effort": "xhigh"})
    assert r.status_code in (200, 201), r.text
    chat = r.json()
    assert api.post("/api/chats", json={"prompt": "x", "effort": "huge"}).status_code == 400
    from app.agents.department import _lead_spec

    spec = AgentSpec(role="Orchestrator", provider="custom", model="m", effort="low")
    assert _lead_spec({"Orchestrator": spec}, "Orchestrator", "department", None, "max")[1].effort == "max"
    assert _lead_spec({"Orchestrator": spec}, "Orchestrator", "department", None, None)[1].effort == "low"

    async def stored():
        from sqlalchemy import select

        from app.db import SessionLocal
        from app.models import AgentRun

        async with SessionLocal() as db:
            return [r.effort for r in (await db.execute(select(AgentRun).where(AgentRun.chat_id == chat["id"]))).scalars()]

    assert asyncio.run(stored()) == ["xhigh"]


def test_freellmapi_is_a_provider_claude_code_reaches_directly():
    from app.agents.providers import PROVIDERS

    p = PROVIDERS["freellmapi"]
    assert p.base_url == "http://127.0.0.1:3001/v1" and p.default_model == "auto" and not p.needs_base_url
    assert proxy.anthropic_base("freellmapi", None) == "http://127.0.0.1:3001"  # its /v1/messages, no translation
    assert claude_code.anthropic_capable(AgentSpec(role="Orchestrator", provider="freellmapi", model="auto"))


def test_two_custom_aggregators_are_not_mixed(api, monkeypatch):
    """AnyModel-like and dahl-like «custom» keys: a model goes to the aggregator that lists it,
    and the model menu shows each aggregator on its own."""
    from app.agents import llm
    from app.agents.keypool import key_pool

    lists = {"agg-a.example": ["cc/claude-opus-5-5"], "agg-b.example": ["deepseek-ai/DeepSeek-V4-Flash-0731"]}

    def handler(request):
        return httpx.Response(200, json={"data": [{"id": m} for m in lists[request.url.host]]})

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(llm, "CLIENT_FACTORY", lambda p, s, b: llm.OpenAICompatible(p, s, b, transport=transport))
    key_pool._custom_models.clear()
    for secret, host in (("sk-agga-1111", "agg-a.example"), ("sk-aggb-2222", "agg-b.example")):
        assert api.post("/api/keys", json={"provider": "custom", "key": secret,
                                           "base_url": f"https://{host}/v1"}).status_code == 201
    me = api.get("/api/auth/me").json()

    async def tails(model):
        out = set()
        for _ in range(4):
            lease = await key_pool.lease(me["id"], "custom", model)
            out.add(lease.tail)
            await key_pool.release(lease, "ok")
        return out

    assert asyncio.run(tails("deepseek-ai/DeepSeek-V4-Flash-0731")) == {"2222"}
    assert asyncio.run(tails("cc/claude-opus-5-5")) == {"1111"}
    groups = [p for p in api.get("/api/keys/models/all").json()["providers"] if p["provider"] == "custom"]
    assert {g["name"].split(" · ")[-1]: g["models"] for g in groups} == {
        "agg-a.example": ["cc/claude-opus-5-5"], "agg-b.example": ["deepseek-ai/DeepSeek-V4-Flash-0731"]}


GROQ_413 = {"error": {"message": "Request too large for model `openai/gpt-oss-120b` in organization `org_x` service tier "
                                 "`on_demand` on tokens per minute (TPM): Limit 8000, Requested 21342",
                      "type": "tokens", "code": "rate_limit_exceeded"}}


def test_a_request_over_the_models_tpm_goes_to_another_model(api, monkeypatch):
    """Groq answers 413 when one request is bigger than the free tier's tokens per minute."""
    seen, events, token = _limited_lead(api, monkeypatch, [{"provider": "openrouter", "model": "moonshotai/kimi-k3"}])
    transport = proxy.HTTP_TRANSPORT

    def upstream(request):
        key = (request.headers.get("x-api-key") or request.headers["authorization"].split()[-1])
        if key.endswith("1111"):
            seen.append((str(request.url), key[-4:], None))
            return httpx.Response(413, json=GROQ_413)
        return transport.handler(request)

    monkeypatch.setattr(proxy, "HTTP_TRANSPORT", httpx.MockTransport(upstream))
    monkeypatch.setattr(proxy.key_pool, "has_available", _always_available)
    try:
        r = api.post(f"/api/llm-proxy/{token}/v1/messages",
                     json={"model": "cc/claude-opus-5-5", "stream": True, "messages": HISTORY})
        assert r.status_code == 200 and "продолжаю" in r.text
        assert [k for _, k, _ in seen] == ["1111", "9999"]
        assert events[0]["reason"] == "запрос больше лимита модели (413)"
        keys = {k["tail"]: k for k in api.get("/api/keys").json()["keys"]}
        assert keys["1111"]["status"] == "available"  # the key is fine, the request is too big for it
    finally:
        proxy.close_access(token)


async def _always_available(*a, **kw):
    return True


def test_a_413_with_no_model_left_is_explained_not_passed_on(api, monkeypatch):
    _add_key(api, "sk-groq-4444")
    monkeypatch.setattr(proxy, "HTTP_TRANSPORT", httpx.MockTransport(lambda r: httpx.Response(413, json=GROQ_413)))

    async def candidates(user_id):
        return []

    monkeypatch.setattr(proxy, "_candidates", candidates)
    me = api.get("/api/auth/me").json()
    token = proxy.open_access(proxy.RunAccess(user_id=me["id"], run_id=9, models={}, default_provider="custom"))
    try:
        r = api.post(f"/api/llm-proxy/{token}/v1/messages", json={"model": "x", "stream": True, "messages": []})
        # not 413: Claude Code turns a 413 into «Request too large (max 32MB) ... images and attachments»
        assert r.status_code == 400
        msg = r.json()["error"]["message"]
        assert "лимит" in msg and "6-12" in msg and "TPM" in msg
    finally:
        proxy.close_access(token)


def test_the_auto_fallback_skips_a_provider_too_small_for_the_request(api, monkeypatch):
    """«все ключи в лимите» on the lead, and Groq free (≤12k tokens a request) must not take a Claude Code turn."""
    monkeypatch.setattr(proxy, "_LEARNED_CAPS", {})
    seen, events, token = _limited_lead(api, monkeypatch, [])

    async def candidates(user_id):
        return [{"provider": "groq", "model": "qwen/qwen3.8-27b", "score": 85},
                {"provider": "openrouter", "model": "big/strong-pro", "score": 80}]

    async def available(user_id, provider, model=None):
        return provider != "custom"

    monkeypatch.setattr(proxy, "_candidates", candidates)
    monkeypatch.setattr(proxy.key_pool, "has_available", available)
    big = [{"role": "user", "content": "x" * 80_000}]  # ~20k tokens, like Claude Code's «привет»
    try:
        r = api.post(f"/api/llm-proxy/{token}/v1/messages", json={"model": "cc/claude-opus-5-5", "stream": True, "messages": big})
        assert r.status_code == 200 and "продолжаю" in r.text
        assert events[0]["to"] == "openrouter:big/strong-pro"
    finally:
        proxy.close_access(token)


def test_a_413_on_the_auto_picked_model_teaches_its_limit_and_picks_another(api, monkeypatch):
    monkeypatch.setattr(proxy, "_LEARNED_CAPS", {})
    monkeypatch.setattr(proxy.get_settings(), "ENGINE_PROVIDER_TOKEN_CAPS", "")
    seen, events, token = _limited_lead(api, monkeypatch, [])
    _add_key(api, "gsk_groq-5555", provider="groq")
    transport = proxy.HTTP_TRANSPORT

    def upstream(request):
        if "groq" in str(request.url):
            seen.append((str(request.url), "5555", None))
            return httpx.Response(413, json=GROQ_413)
        return transport.handler(request)

    async def candidates(user_id):
        return [{"provider": "groq", "model": "qwen/qwen3.8-27b", "score": 85},
                {"provider": "openrouter", "model": "big/strong-pro", "score": 80}]

    async def available(user_id, provider, model=None):
        return provider != "custom"

    monkeypatch.setattr(proxy, "HTTP_TRANSPORT", httpx.MockTransport(upstream))
    monkeypatch.setattr(proxy, "_candidates", candidates)
    monkeypatch.setattr(proxy.key_pool, "has_available", available)
    try:
        r = api.post(f"/api/llm-proxy/{token}/v1/messages",
                     json={"model": "cc/claude-opus-5-5", "stream": True, "messages": [{"role": "user", "content": "x" * 80_000}]})
        assert r.status_code == 200 and "продолжаю" in r.text
        assert [e["to"] for e in events] == ["groq:qwen/qwen3.8-27b", "openrouter:big/strong-pro"]
        assert proxy.token_cap("groq") < 20_000  # learned: this request does not fit Groq
    finally:
        proxy.close_access(token)


def test_arena_is_a_provider_claude_code_reaches_directly():
    from app.agents.providers import PROVIDERS

    assert PROVIDERS["arena"].default_model == "coding-router-preview"
    assert proxy.anthropic_base("arena", None) == "https://api.arena.ai"


def test_a_413_after_the_fallback_never_reaches_claude_code_as_413(api, monkeypatch):
    """The case from the chat: custom keys limited -> groq picked -> 413. Claude Code turns any 413
    into «Request too large (max 32MB)», so the proxy must answer something else."""
    monkeypatch.setattr(proxy, "_LEARNED_CAPS", {})
    monkeypatch.setattr(proxy.get_settings(), "ENGINE_PROVIDER_TOKEN_CAPS", "")
    seen, events, token = _limited_lead(api, monkeypatch, [])
    _add_key(api, "gsk_groq-6666", provider="groq")
    monkeypatch.setattr(proxy, "HTTP_TRANSPORT", httpx.MockTransport(lambda r: httpx.Response(413, json=GROQ_413)))

    async def candidates(user_id):
        return [{"provider": "groq", "model": "qwen/qwen3.8-27b", "score": 85}]

    async def available(user_id, provider, model=None):
        return provider == "groq"

    monkeypatch.setattr(proxy, "_candidates", candidates)
    monkeypatch.setattr(proxy.key_pool, "has_available", available)
    try:
        r = api.post(f"/api/llm-proxy/{token}/v1/messages",
                     json={"model": "cc/claude-opus-5-5", "stream": True, "messages": [{"role": "user", "content": "привет"}]})
        assert r.status_code == 400 and "лимит" in r.json()["error"]["message"]
        assert [e["to"] for e in events] == ["groq:qwen/qwen3.8-27b"]
    finally:
        proxy.close_access(token)


def test_groq_counts_max_tokens_so_the_proxy_asks_for_less_output(api, monkeypatch):
    """Groq: «ITPM: Limit 7000, Requested 20001» = 3.6k of input + Claude Code's 16k max_tokens.
    The same model answers once max_tokens fits the limit."""
    monkeypatch.setattr(proxy, "_LEARNED_CAPS", {})
    monkeypatch.setattr(proxy, "_OUT_LIMITS", {})
    _add_key(api, "gsk_groq-7777", provider="groq")
    sent = []

    def upstream(request):
        body = json.loads(request.content)
        sent.append(body["max_tokens"])
        if body["max_tokens"] + 3617 > 7000:
            return httpx.Response(413, json={"error": {"message": "Request too large for model `qwen/qwen3.8-27b` in organization "
                                  f"`org_x` service tier `on_demand` on input tokens per minute (ITPM): Limit 7000, Requested "
                                  f"{3617 + body['max_tokens']}, please reduce your message size", "type": "tokens"}})
        return httpx.Response(200, content=_openai_sse("ok"), headers={"content-type": "text/event-stream"})

    monkeypatch.setattr(proxy, "HTTP_TRANSPORT", httpx.MockTransport(upstream))
    me = api.get("/api/auth/me").json()
    access = proxy.RunAccess(user_id=me["id"], run_id=11, models={"qwen/qwen3.8-27b": "groq"}, default_provider="groq")
    token = proxy.open_access(access)
    try:
        body = {"model": "qwen/qwen3.8-27b", "stream": True, "max_tokens": 32000,
                "messages": [{"role": "user", "content": "x" * 12000}]}
        r = api.post(f"/api/llm-proxy/{token}/v1/messages", json=body)
        assert r.status_code == 200 and "ok" in r.text
        assert sent[0] == 16384 and sent[1] == 7000 - 3617 - 64
        r = api.post(f"/api/llm-proxy/{token}/v1/messages", json=body)  # the next request fits at once
        assert r.status_code == 200 and len(sent) == 3 and sent[2] + 3617 <= 7000
    finally:
        proxy.close_access(token)


def test_arenas_router_model_is_offered_even_when_its_model_list_omits_it(api, monkeypatch):
    from app.agents import llm

    _add_key(api, "arena-key-1234", provider="arena")
    transport = httpx.MockTransport(lambda r: httpx.Response(200, json={"data": [{"id": "some/direct-model"}]}))
    monkeypatch.setattr(llm, "CLIENT_FACTORY", lambda provider, s, b: llm.OpenAICompatible(provider, s, b, transport=transport))
    arena = [p for p in api.get("/api/keys/models/all").json()["providers"] if p["provider"] == "arena"]
    assert arena and arena[0]["models"][0] == "coding-router-preview"


def test_a_custom_pick_of_arenas_router_runs_on_the_arena_key(api):
    from app.agents import department

    _add_key(api, "arena-key-5678", provider="arena")
    me = api.get("/api/auth/me").json()
    spec = AgentSpec(role="Coder", provider="custom", model="coding-router-preview")
    got = asyncio.run(department._own_provider(me["id"], spec))
    assert (got.provider, got.model) == ("arena", "coding-router-preview")
    other = asyncio.run(department._own_provider(me["id"], AgentSpec(role="Coder", provider="custom", model="qwen")))
    assert other.provider == "custom"


def test_a_limited_arena_key_still_takes_the_arena_model(api):
    """A limited Arena key: the turn goes to Arena (waits or switches visibly), not quietly to «Свой»."""
    from app.agents import department

    k = _add_key(api, "arena-key-9012", provider="arena")

    async def limit():
        from app.db import SessionLocal
        from app.models import ApiKey

        async with SessionLocal() as db:
            key = await db.get(ApiKey, k["id"])
            key.status, key.status_reason = "limited", "429 · лимит запросов"
            await db.commit()

    asyncio.run(limit())
    me = api.get("/api/auth/me").json()
    got = asyncio.run(department._own_provider(me["id"], AgentSpec(role="Coder", provider="custom", model="coding-router-preview")))
    assert got.provider == "arena"


ARENA_400 = {"type": "error", "error": {"type": "invalid_request_error",
                                        "message": "The model request failed. Contact support with the request ID for details."}}


def _arena_run(api, monkeypatch, fails):
    _add_key(api, "arena-key-4321", provider="arena")
    sent = []

    def upstream(request):
        body = json.loads(request.content)
        sent.append(body)
        if fails(body):
            return httpx.Response(400, json=ARENA_400, headers={"x-arena-trace-id": "t-1"})
        return httpx.Response(200, content=_sse("ok"), headers={"content-type": "text/event-stream"})

    monkeypatch.setattr(proxy, "HTTP_TRANSPORT", httpx.MockTransport(upstream))
    me = api.get("/api/auth/me").json()
    access = proxy.RunAccess(user_id=me["id"], run_id=21, models={"coding-router-preview": "arena"}, default_provider="arena")
    return sent, access, proxy.open_access(access)


SCREENSHOT_HISTORY = [
    {"role": "user", "content": "сделай страницу"},
    {"role": "assistant", "content": [{"type": "thinking", "thinking": "…", "signature": "sig-of-another-model"},
                                      {"type": "tool_use", "id": "toolu_9", "name": "mcp__aidd__Screenshot", "input": {"path": "index.html"}}]},
    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_9", "content": [
        {"type": "text", "text": "desktop"}, {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}}]}]},
    {"role": "assistant", "content": [{"type": "text", "text": "готово"}]},
    {"role": "user", "content": "продолжай"},
]


def _has(body, kind):
    return kind in json.dumps(body["messages"])


def test_arena_gets_no_thinking_blocks_at_all(api, monkeypatch):
    """Confirmed on the VM (run 262: thinking=30 -> 400, without them -> 200): Arena's router hands a
    request to another model than the one that signed the thinking blocks. They are left out up front."""
    sent, access, token = _arena_run(api, monkeypatch, lambda b: _has(b, '"thinking"'))
    try:
        body = {"model": "coding-router-preview", "stream": True, "messages": SCREENSHOT_HISTORY,
                "thinking": {"type": "enabled", "budget_tokens": 2000}}
        r = api.post(f"/api/llm-proxy/{token}/v1/messages", json=body)
        assert r.status_code == 200 and "ok" in r.text
        assert len(sent) == 1 and "thinking" not in sent[0] and _has(sent[0], '"image"')  # images stay
    finally:
        proxy.close_access(token)


def test_then_without_older_images(api, monkeypatch):
    sent, access, token = _arena_run(api, monkeypatch, lambda b: _has(b, '"image"'))
    try:
        r = api.post(f"/api/llm-proxy/{token}/v1/messages",
                     json={"model": "coding-router-preview", "stream": True, "messages": SCREENSHOT_HISTORY})
        assert r.status_code == 200 and len(sent) == 2
        assert "left out of the history" in json.dumps(sent[1]["messages"])
    finally:
        proxy.close_access(token)


def test_a_failure_that_stays_is_passed_on(api, monkeypatch):
    sent, access, token = _arena_run(api, monkeypatch, lambda b: True)
    try:
        r = api.post(f"/api/llm-proxy/{token}/v1/messages",
                     json={"model": "coding-router-preview", "stream": True, "messages": SCREENSHOT_HISTORY})
        assert r.status_code == 400 and len(sent) == 2
    finally:
        proxy.close_access(token)


# ------------------------------------------------------------------ a web page instead of the API (2026-12-05)
# chat 116: «Failed to authenticate. API Error: 403 the address answered with a web page, not an API» - Arena's
# 403 (a request error for Arena) came as a Cloudflare page; the proxy passed the 403 on and the turn ended.

CF_PAGE = ("<!DOCTYPE html><html><head><title>Attention Required! | Cloudflare</title></head><body>"
           "<h1>Sorry, you have been blocked</h1><div id='cf-error-details'>Ray ID: 8f00</div></body></html>")
CF_HEADERS = {"content-type": "text/html; charset=UTF-8", "server": "cloudflare", "cf-ray": "8f00-AMS",
              "retry-after": "0.01"}


def _arena_and_fallback(api, monkeypatch, arena_answer, fallbacks=None, candidates=None):
    """An Arena key (whose answers come from arena_answer) and an OpenRouter key that works."""
    _add_key(api, "arena-key-5555", provider="arena")
    _add_key(api, "sk-or-free-7777", provider="openrouter")
    seen, events = [], []

    def upstream(request):
        key = (request.headers.get("x-api-key") or request.headers["authorization"].split()[-1])
        seen.append((str(request.url), key[-4:]))
        if key.endswith("5555"):
            return arena_answer(request)
        return httpx.Response(200, content=_openai_sse("продолжаю"), headers={"content-type": "text/event-stream"})

    async def emit(agent, event):
        events.append(event)

    async def no_candidates(user_id):
        return candidates or []

    monkeypatch.setattr(proxy, "HTTP_TRANSPORT", httpx.MockTransport(upstream))
    monkeypatch.setattr(proxy, "_candidates", no_candidates)
    me = api.get("/api/auth/me").json()
    access = proxy.RunAccess(user_id=me["id"], run_id=116, models={"coding-router-preview": "arena"},
                             default_provider="arena", emit=emit,
                             fallbacks={"coding-router-preview": fallbacks or []})
    return seen, events, proxy.open_access(access)


def _arena_key(api):
    return next(k for k in api.get("/api/keys").json()["keys"] if k["tail"] == "5555")


def test_a_firewall_page_moves_the_turn_to_another_model_and_spares_the_key(api, monkeypatch):
    seen, events, token = _arena_and_fallback(
        api, monkeypatch, lambda r: httpx.Response(403, text=CF_PAGE, headers=CF_HEADERS),
        fallbacks=[{"provider": "openrouter", "model": "moonshotai/kimi-k3"}])
    try:
        r = api.post(f"/api/llm-proxy/{token}/v1/messages",
                     json={"model": "coding-router-preview", "stream": True, "messages": HISTORY})
        assert r.status_code == 200 and "продолжаю" in r.text  # the turn goes on
        arena = [u for u, k in seen if k == "5555"]
        assert arena == ["https://api.arena.ai/v1/messages"] * 2  # one more try, then another model
        assert seen[-1] == ("https://openrouter.ai/api/v1/chat/completions", "7777")
        assert events[0]["type"] == "model_switch" and "защита сайта (Cloudflare)" in events[0]["reason"]
        assert _arena_key(api)["status"] == "available"  # the key is fine
    finally:
        proxy.close_access(token)


def test_a_firewall_page_with_no_model_left_is_explained_and_never_an_auth_error(api, monkeypatch):
    seen, events, token = _arena_and_fallback(
        api, monkeypatch, lambda r: httpx.Response(403, text=CF_PAGE, headers=CF_HEADERS))
    monkeypatch.setattr(proxy, "_candidates", lambda user_id: _none())
    try:
        r = api.post(f"/api/llm-proxy/{token}/v1/messages",
                     json={"model": "coding-router-preview", "stream": True, "messages": HISTORY})
        # 503: Claude Code waits and asks again; a 401/403 would read as «Failed to authenticate»
        assert r.status_code == 503, r.text
        text = r.json()["error"]["message"]
        assert "api.arena.ai не пустил запрос" in text and "Cloudflare" in text and "Attention Required" in text
        assert "<html" not in text.lower() and "/v1" not in text
        # one more try; no other model with a free key: Claude Code's own retries (with pauses) take it from here
        assert len(seen) == 2 and _arena_key(api)["status"] == "available"
    finally:
        proxy.close_access(token)


async def _none():
    return []


def test_a_challenge_page_is_a_block_whatever_its_status(api, monkeypatch):
    page = "<html><head><title>Just a moment...</title></head><body>challenge-platform</body></html>"
    seen, events, token = _arena_and_fallback(
        api, monkeypatch, lambda r: httpx.Response(403, text=page, headers={
            "content-type": "text/html", "cf-mitigated": "challenge", "retry-after": "0.01"}),
        fallbacks=[{"provider": "openrouter", "model": "moonshotai/kimi-k3"}])
    try:
        r = api.post(f"/api/llm-proxy/{token}/v1/messages", json={"model": "coding-router-preview", "messages": []})
        assert r.status_code == 200 and events[0]["to"] == "openrouter:moonshotai/kimi-k3"
    finally:
        proxy.close_access(token)


ARENA_403 = {"type": "error", "error": {"type": "invalid_request_error", "code": "organization_client_restricted",
                                        "message": "This workspace only accepts requests from approved apps"}}


def test_arenas_own_403_moves_to_the_fallback_else_is_a_plain_request_error(api, monkeypatch):
    seen, events, token = _arena_and_fallback(
        api, monkeypatch, lambda r: httpx.Response(403, json=ARENA_403),
        fallbacks=[{"provider": "openrouter", "model": "moonshotai/kimi-k3"}])
    try:
        r = api.post(f"/api/llm-proxy/{token}/v1/messages", json={"model": "coding-router-preview", "messages": []})
        assert r.status_code == 200 and events[0]["reason"] == "провайдер отклонил запрос (HTTP 403)"
        assert len([k for _, k in seen if k == "5555"]) == 1  # no retries of a refusal
    finally:
        proxy.close_access(token)


def test_arenas_own_403_without_a_fallback_is_not_an_auth_error(api, monkeypatch):
    seen, events, token = _arena_and_fallback(api, monkeypatch, lambda r: httpx.Response(403, json=ARENA_403))
    try:
        r = api.post(f"/api/llm-proxy/{token}/v1/messages", json={"model": "coding-router-preview", "messages": []})
        assert r.status_code == 400 and "approved apps" in r.json()["error"]["message"]
        assert r.json()["error"]["message"].startswith("arena:coding-router-preview отклонил запрос (HTTP 403)")
    finally:
        proxy.close_access(token)


def test_a_service_down_behind_its_proxy_hands_the_turn_on(api, monkeypatch):
    page = "<html><head><title>502 Bad Gateway</title></head><body><center>nginx</center></body></html>"
    seen, events, token = _arena_and_fallback(
        api, monkeypatch, lambda r: httpx.Response(502, text=page, headers={"content-type": "text/html",
                                                                           "server": "nginx", "retry-after": "0.01"}),
        fallbacks=[{"provider": "openrouter", "model": "moonshotai/kimi-k3"}])
    try:
        r = api.post(f"/api/llm-proxy/{token}/v1/messages", json={"model": "coding-router-preview", "messages": []})
        assert r.status_code == 200 and events[0]["reason"] == "сервис не отвечает (HTTP 502)"
        assert len([k for _, k in seen if k == "5555"]) == 4  # 3 retries first: a 502 often passes
    finally:
        proxy.close_access(token)


def test_count_tokens_without_a_route_does_not_change_how_the_key_is_spoken_to(api, monkeypatch):
    def arena(request):
        if request.url.path.endswith("count_tokens"):
            return httpx.Response(404, json={"error": {"code": "api_path_not_found", "message": "Not found"}})
        return httpx.Response(200, content=_sse("ok"), headers={"content-type": "text/event-stream"})

    seen, events, token = _arena_and_fallback(api, monkeypatch, arena)
    try:
        r = api.post(f"/api/llm-proxy/{token}/v1/messages/count_tokens",
                     json={"model": "coding-router-preview", "messages": [{"role": "user", "content": "hi"}]})
        assert r.status_code == 200 and r.json()["input_tokens"] > 0
        r = api.post(f"/api/llm-proxy/{token}/v1/messages",
                     json={"model": "coding-router-preview", "stream": True, "messages": []})
        assert r.status_code == 200 and seen[-1][0] == "https://api.arena.ai/v1/messages"  # still Anthropic
    finally:
        proxy.close_access(token)


def test_a_custom_key_whose_address_is_a_site_leaves_the_pool_and_the_turn_goes_on(api, monkeypatch):
    seen, events, token = _limited_lead(api, monkeypatch, [{"provider": "openrouter", "model": "moonshotai/kimi-k3"}])
    site = "<!doctype html><html><head><title>Agg — the best AI site</title></head><body>hi</body></html>"
    fallback = proxy.HTTP_TRANSPORT

    def upstream(request):
        key = (request.headers.get("x-api-key") or request.headers["authorization"].split()[-1])
        if key.endswith("1111"):
            seen.append((str(request.url), "1111", {}))
            return httpx.Response(200, text=site, headers={"content-type": "text/html"})
        return fallback.handle_request(request)

    monkeypatch.setattr(proxy, "HTTP_TRANSPORT", httpx.MockTransport(upstream))
    try:
        r = api.post(f"/api/llm-proxy/{token}/v1/messages", json={"model": "cc/claude-opus-5-5", "messages": []})
        assert r.status_code == 200, r.text
        # Anthropic route first (a site page there: maybe no /v1/messages), then the OpenAI route: a site too
        assert [u for u, k, _ in seen if k == "1111"] == ["https://agg.example/v1/messages",
                                                          "https://agg.example/v1/chat/completions"]
        key = next(k for k in api.get("/api/keys").json()["keys"] if k["tail"] == "1111")
        assert key["status"] == "invalid" and key["reason"].startswith("адрес не API")
        assert events[0]["to"] == "openrouter:moonshotai/kimi-k3"
    finally:
        proxy.close_access(token)


def test_no_usable_key_is_a_clear_request_error_not_an_auth_error(api, monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "ENGINE_AUTO_FALLBACK", False)
    me = api.get("/api/auth/me").json()
    token = proxy.open_access(proxy.RunAccess(user_id=me["id"], run_id=9, models={"m": "groq"}, default_provider="groq"))
    try:
        r = api.post(f"/api/llm-proxy/{token}/v1/messages", json={"model": "m", "messages": []})
        assert r.status_code == 400 and r.json()["error"]["message"].startswith("Нет рабочего ключа groq для m: ключей нет")
    finally:
        proxy.close_access(token)
