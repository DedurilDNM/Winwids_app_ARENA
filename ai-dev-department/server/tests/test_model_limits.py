"""Model switching without ping-pong, busy keys that are not «limits», empty answers, paid models left out,
Groq for Claude Code's small requests, and a turn after «Super agent» (chat 2026-12-06: runs 287-292)."""

from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest

from app.agents import llm, paid
from app.agents.keypool import key_outcome
from app.agents.llm import Request
from app.engine import claude_code, proxy

from tests.test_engine import HISTORY, _add_key, _openai_sse
from tests.test_keypool import FakeAggregator, _pool_with_keys, _statuses
from tests.test_keypool import api  # noqa: F401  (the logged-in client fixture)

REQ = Request(model="m-a", messages=[{"role": "user", "content": "hello"}])


# ------------------------------------------------------------------ the key pool


def test_a_lost_release_does_not_leave_the_key_busy_for_good(monkeypatch):
    from app.config import get_settings

    async def go():
        pool, sessions, events, engine = await _pool_with_keys(["sk-one-1111"])
        lease = await pool.lease(1, "openrouter", "m-a")
        assert pool.busy(lease.key_id) == 1
        monkeypatch.setattr(get_settings(), "KEYPOOL_LEASE_STALE_SECONDS", 0.05)
        await asyncio.sleep(0.1)
        busy_after = pool.busy(lease.key_id)  # its release never came (a dropped connection)
        await pool.release(lease, llm.OK)
        await pool.release(lease, llm.OK)  # twice: counted once
        await engine.dispose()
        return busy_after, pool.busy(lease.key_id)

    assert asyncio.run(go()) == (0, 0)


def test_busy_keys_are_waited_for_and_never_called_a_limit(monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "KEYPOOL_MAX_PARALLEL_PER_KEY", 1)

    async def go():
        pool, sessions, events, engine = await _pool_with_keys(["sk-one-1111"])
        first = await pool.lease(1, "openrouter", "m-a")
        try:
            await pool.lease(1, "openrouter", "m-a", max_wait=0.05, busy_wait=0.3)
        except llm.LLMError as exc:
            err = exc
        st = await _statuses(sessions)
        await pool.release(first, llm.OK)
        again = await pool.lease(1, "openrouter", "m-a", max_wait=0.05, busy_wait=0.3)
        await engine.dispose()
        return err, st, events, again

    err, st, events, again = asyncio.run(go())
    # max_wait (60 s in the proxy) did not cut the wait short: busy is not a limit
    assert err.busy and err.outcome == llm.TRANSIENT and "busy" in str(err)
    assert st == {"k1": "available"} and again.tail == "1111"
    assert events[0] == {"type": "keys_waiting", "provider": "openrouter", "why": "busy"}


def test_a_paid_model_on_a_free_key_blocks_the_model_not_the_key(monkeypatch):
    fake = FakeAggregator({"sk-free-1111": "ok"})
    afford = ("This request requires more credits, or fewer max_tokens. You requested up to 16384 tokens, "
              "but can only afford 446.")

    def handler(request):
        body = json.loads(request.content or b"{}") if request.method == "POST" else {}
        if body.get("model") == "anthropic/claude-opus-4.1":
            return httpx.Response(402, json={"error": {"message": afford}})
        return fake.handler(request)

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(llm, "CLIENT_FACTORY", lambda provider, secret, base_url: llm.OpenAICompatible(
        provider, secret, base_url, transport=transport))

    async def go():
        pool, sessions, events, engine = await _pool_with_keys(["sk-free-1111"])
        try:
            await pool.complete(1, "openrouter", Request(model="anthropic/claude-opus-4.1", messages=REQ.messages),
                                wait_limit=0.1, busy_wait=0.1)
        except llm.LLMError as exc:
            err = exc
        st = await _statuses(sessions)
        ok = await pool.complete(1, "openrouter", Request(model="free/model:free", messages=REQ.messages))
        await engine.dispose()
        return err, st, ok, pool

    err, st, ok, pool = asyncio.run(go())
    assert err.status == 402 and st == {"k1": "available"} and ok.text == "hi"  # free models go on
    assert paid.is_paid("openrouter", "anthropic/claude-opus-4.1")
    assert pool.model_blocked(1, "anthropic/claude-opus-4.1") == "платная модель"


def test_groq_limits_belong_to_one_model(monkeypatch):
    fake = FakeAggregator({"sk-groq-1111": "429"})
    fake.install(monkeypatch)

    async def go():
        pool, sessions, events, engine = await _pool_with_keys(["sk-groq-1111"], provider="groq")
        try:
            await pool.complete(1, "groq", REQ, wait_limit=0.1, busy_wait=0.1)
        except llm.LLMError as exc:
            err = exc
        st = await _statuses(sessions)
        other = await pool.has_available(1, "groq", "m-b")
        same = await pool.has_available(1, "groq", "m-a")
        await engine.dispose()
        return err, st, other, same

    err, st, other, same = asyncio.run(go())
    assert err.outcome == llm.RATE_LIMITED and st == {"k1": "available"}
    assert other and not same


def test_what_says_a_model_is_paid():
    assert paid.paid_answer(402, "This request requires more credits, or fewer max_tokens")
    assert paid.paid_answer(429, "Quota exceeded for metric: generate_content_free_tier_requests, limit: 0, model: x")
    assert not paid.paid_answer(429, "Quota exceeded for metric: free_tier_requests, limit: 50")
    assert not paid.paid_answer(429, "Rate limit reached: Limit 7000, Requested 20001")
    assert not paid.paid_answer(500, "can only afford")
    lease = type("L", (), {"model": "x/m", "key_id": 5, "base_url": None,
                           "provider": llm.__dict__.get("Provider", None)})()
    from app.agents.providers import get_provider

    lease.provider = get_provider("openrouter")
    assert key_outcome(llm.LLMError(llm.NO_CREDITS, "can only afford 10", status=402), lease) == llm.REQUEST
    assert key_outcome(llm.LLMError(llm.NO_CREDITS, "Insufficient credits", status=402), lease) == llm.NO_CREDITS


def test_free_models_only_leaves_the_priced_ones_out(monkeypatch):
    from app.config import get_settings

    metas = [{"id": "a/free:free", "price_out": 0.0}, {"id": "a/paid", "price_out": 15.0},
             {"id": "openrouter/auto", "price_out": -1000000.0}, {"id": "groq-model", "price_out": None}]
    monkeypatch.setattr(get_settings(), "MODELS_FREE_ONLY", True)
    kept, hidden = paid.keep("openrouter", metas)
    assert [m["id"] for m in kept] == ["a/free:free", "groq-model"] and hidden == 2
    assert paid.is_paid("openrouter", "a/paid")  # remembered from the list
    paid.learn("custom", "big-model", "can only afford", base_url="https://agg.one/v1")
    assert paid.is_paid("custom", "big-model", base_url="https://agg.one/v1")
    assert not paid.is_paid("custom", "big-model", base_url="https://other.two/v1")  # another aggregator
    monkeypatch.setattr(get_settings(), "MODELS_FREE_ONLY", False)
    assert paid.keep("openrouter", metas)[1] == 0


def test_an_alias_is_ranked_by_the_name_it_is_shown_under(monkeypatch):
    from app.agents import model_picker

    found = []

    class Client:
        def __init__(self, *a):
            pass

        async def models_meta(self):
            return [{"id": "claude-opus-5-5", "label": "Qwen3.6 35B local (claude-opus-5-5)", "price_out": None},
                    {"id": "big/strong-pro-405b", "label": "", "price_out": None}]

        async def close(self):
            pass

    monkeypatch.setattr(llm, "CLIENT_FACTORY", lambda *a: Client())

    class Key:
        provider, base_url, status, key_encrypted = "custom", "https://front/v1", "available", b""

    class Result:
        def scalars(self):
            return [Key()]

    class Db:
        async def execute(self, q):
            return Result()

    monkeypatch.setattr("app.security.decrypt_str", lambda b: "k")
    found = asyncio.run(model_picker.collect(Db(), 1))
    assert [c["model"] for c in found] == ["big/strong-pro-405b", "claude-opus-5-5"]


# ------------------------------------------------------------------ the engine proxy


def _two_models(api, monkeypatch, lead_answer):
    """The lead on a «custom» aggregator (key 1111) answers with lead_answer(request); OpenRouter (9999)
    answers. Returns (seen, events, token, access)."""
    _add_key(api, "sk-lead-1111")
    _add_key(api, "sk-or-free-9999", provider="openrouter")
    seen, events = [], []

    def upstream(request):
        key = (request.headers.get("x-api-key") or request.headers["authorization"].split()[-1])
        seen.append((str(request.url), key[-4:], json.loads(request.content)))
        if key.endswith("1111"):
            return lead_answer(request)
        return httpx.Response(200, content=_openai_sse("продолжаю"), headers={"content-type": "text/event-stream"})

    async def emit(agent, event):
        events.append(event)

    monkeypatch.setattr(proxy, "HTTP_TRANSPORT", httpx.MockTransport(upstream))
    monkeypatch.setattr(proxy, "_OPENAI_ONLY", set())
    me = api.get("/api/auth/me").json()
    access = proxy.RunAccess(user_id=me["id"], run_id=11, models={"lead-model": "custom"}, default_provider="custom",
                             emit=emit, fallbacks={"lead-model": [{"provider": "openrouter", "model": "free/kimi:free"}]})
    return seen, events, proxy.open_access(access), access


def test_an_empty_stream_is_not_an_answer(api, monkeypatch):
    """NVIDIA: HTTP 200, then nothing - the turn used to end with an empty answer."""
    empty = b'data: {"error": {"message": "upstream model failed"}}\n\ndata: [DONE]\n\n'

    def lead(request):
        if request.url.path.endswith("/v1/messages"):
            return httpx.Response(404, json={"error": {"message": "no route"}})
        return httpx.Response(200, content=empty, headers={"content-type": "text/event-stream"})

    seen, events, token, access = _two_models(api, monkeypatch, lead)
    try:
        r = api.post(f"/api/llm-proxy/{token}/v1/messages",
                     json={"model": "lead-model", "stream": True, "messages": HISTORY})
        assert r.status_code == 200 and "продолжаю" in r.text
        tried = [u for u, k, _ in seen if k == "1111" and u.endswith("/chat/completions")]
        assert len(tried) == 2  # once more on the same model, then the fallback
        assert events[-1]["to"] == "openrouter:free/kimi:free" and "upstream model failed" in events[-1]["reason"]
    finally:
        proxy.close_access(token)


def test_a_conversation_too_long_for_the_model_moves_to_another(api, monkeypatch):
    def lead(request):
        return httpx.Response(400, json={"type": "error", "error": {
            "type": "invalid_request_error", "message": "This model's maximum context length is 131072 tokens"}})

    seen, events, token, access = _two_models(api, monkeypatch, lead)
    try:
        r = api.post(f"/api/llm-proxy/{token}/v1/messages",
                     json={"model": "lead-model", "stream": True, "messages": HISTORY})
        assert r.status_code == 200 and "продолжаю" in r.text
        assert events[0]["reason"] == "разговор длиннее контекста модели"
        before = len([1 for _, k, _ in seen if k == "1111"])
        r = api.post(f"/api/llm-proxy/{token}/v1/messages",
                     json={"model": "lead-model", "stream": True, "messages": HISTORY})
        assert r.status_code == 200 and len([1 for _, k, _ in seen if k == "1111"]) == before  # not asked again
    finally:
        proxy.close_access(token)


def test_a_paid_model_hands_the_turn_on_and_the_key_stays(api, monkeypatch):
    def lead(request):
        return httpx.Response(402, json={"error": {"message": "This request requires more credits, or fewer "
                                                              "max_tokens. You can only afford 446."}})

    seen, events, token, access = _two_models(api, monkeypatch, lead)
    try:
        r = api.post(f"/api/llm-proxy/{token}/v1/messages",
                     json={"model": "lead-model", "stream": True, "messages": HISTORY})
        assert r.status_code == 200 and "продолжаю" in r.text
        assert events[0]["reason"] == "платная модель"
        key = next(k for k in api.get("/api/keys").json()["keys"] if k["tail"] == "1111")
        assert key["status"] == "available"  # its free models go on
    finally:
        proxy.close_access(token)


def test_no_ping_pong_back_to_a_model_the_run_just_left(api, monkeypatch):
    """qwen (limited) -> fallback; the fallback limited too: the auto pick must not be qwen again."""
    def lead(request):
        return httpx.Response(429, json={"error": {"message": "slow down"}})

    seen, events, token, access = _two_models(api, monkeypatch, lead)

    async def candidates(user_id):
        return [{"provider": "custom", "model": "lead-model", "score": 99},
                {"provider": "openrouter", "model": "free/kimi:free", "score": 90},
                {"provider": "openrouter", "model": "free/other:free", "score": 50}]

    monkeypatch.setattr(proxy, "_candidates", candidates)

    async def limited_now(*a, **k):  # the lead's key «came back» (a 1-token check passed): it must still wait
        return True

    try:
        r = api.post(f"/api/llm-proxy/{token}/v1/messages",
                     json={"model": "lead-model", "stream": True, "messages": HISTORY})
        assert r.status_code == 200 and events[-1]["to"] == "openrouter:free/kimi:free"
        assert proxy.cooling(access, {"provider": "custom", "model": "lead-model"})
        monkeypatch.setattr(proxy.key_pool, "has_available", limited_now)
        best = asyncio.run(proxy.strongest_available(access.user_id, {("openrouter", "free/kimi:free")}, 100,
                                                     access=access))
        assert best == {"provider": "openrouter", "model": "free/other:free"}
    finally:
        proxy.close_access(token)


def test_the_model_asked_for_comes_back_after_its_cool_down(api, monkeypatch):
    answers = iter([httpx.Response(429, json={"error": {"message": "slow down"}})])

    def lead(request):
        try:
            return next(answers)
        except StopIteration:
            return httpx.Response(200, content=b"event: message_stop\ndata: {}\n\n",
                                  headers={"content-type": "text/event-stream"})

    seen, events, token, access = _two_models(api, monkeypatch, lead)
    body = {"model": "lead-model", "stream": True, "messages": HISTORY}
    try:
        assert api.post(f"/api/llm-proxy/{token}/v1/messages", json=body).status_code == 200
        assert access.reroute["lead-model"][0]["model"] == "free/kimi:free"
        until, strikes, why = access.cool[("custom", "lead-model")]
        access.cool[("custom", "lead-model")] = (time.monotonic() - 1, strikes, why)  # the cool-down is over
        from sqlalchemy import update

        from app.models import ApiKey

        async def back():  # the key passed its check
            async with proxy.key_pool.sessions() as db:
                await db.execute(update(ApiKey).where(ApiKey.key_tail == "1111").values(status="available"))
                await db.commit()

        asyncio.run(back())
        before = len(seen)
        assert api.post(f"/api/llm-proxy/{token}/v1/messages", json=body).status_code == 200
        assert [k for _, k, _ in seen[before:]] == ["1111"]  # the user's own choice again
    finally:
        proxy.close_access(token)


def test_a_request_of_a_finished_run_is_dropped(api, monkeypatch):
    seen, events, token, access = _two_models(api, monkeypatch, lambda r: httpx.Response(200))
    access.should_continue = None
    proxy.close_access(token)
    r = api.post(f"/api/llm-proxy/{token}/v1/messages", json={"model": "lead-model", "messages": HISTORY})
    assert r.status_code == 401 and not seen


# ------------------------------------------------------------------ Claude Code: small model, after Super agent


def test_claude_codes_small_requests_go_to_groq(api, monkeypatch):
    from app.config import get_settings

    _add_key(api, "gsk-groq-7777", provider="groq")
    me = api.get("/api/auth/me").json()

    async def candidates(user_id):
        return [{"provider": "openrouter", "model": "big/pro", "score": 90},
                {"provider": "groq", "model": "moonshotai/kimi-k2", "score": 70, "tools": True},
                {"provider": "groq", "model": "llama-8b-instant", "score": 40, "tools": True}]

    monkeypatch.setattr(proxy, "_candidates", candidates)
    monkeypatch.setattr(get_settings(), "ENGINE_SMALL_MODEL", "auto")
    assert asyncio.run(claude_code.small_model(me["id"])) == {"provider": "groq", "model": "moonshotai/kimi-k2"}
    monkeypatch.setattr(get_settings(), "ENGINE_SMALL_MODEL", "off")
    assert asyncio.run(claude_code.small_model(me["id"])) is None
    monkeypatch.setattr(get_settings(), "ENGINE_SMALL_MODEL", "groq:llama-8b-instant")
    assert asyncio.run(claude_code.small_model(me["id"])) == {"provider": "groq", "model": "llama-8b-instant"}


def test_a_turn_after_a_super_agent_plan_is_not_the_planners(api, tmp_path):
    from app.agents import super_agent
    from app.db import SessionLocal
    from app.models import AgentRun, Chat

    me = api.get("/api/auth/me").json()

    async def go():
        async with SessionLocal() as db:
            chat = Chat(user_id=me["id"], title="t", workspace=str(tmp_path))
            db.add(chat)
            await db.commit()
            plan = AgentRun(user_id=me["id"], prompt="сделай сервис", chat_id=chat.id, mode="super", phase="plan",
                            status="done", result="План: A, B")
            db.add(plan)
            await db.commit()
            single = AgentRun(user_id=me["id"], prompt="сделай", chat_id=chat.id, mode="single", status="queued")
            db.add(single)
            await db.commit()
            first = await super_agent.handover(db, chat.id, single.id, tmp_path)
            other = AgentRun(user_id=me["id"], prompt="ещё", chat_id=chat.id, mode="single", status="queued")
            db.add(other)
            await db.commit()
            second = await super_agent.handover(db, chat.id, other.id, tmp_path)
            return first, second

    (note, after), (note2, after2) = asyncio.run(go())
    assert after and note == super_agent.HANDOVER_PLAN
    assert (note2, after2) == ("", False)  # a single turn after a single turn: as before


def test_a_stopped_team_turn_hands_its_merged_parts_to_the_chat_folder(api, tmp_path, monkeypatch):
    from app.agents import sandbox as sbx
    from app.agents import super_agent
    from app.db import SessionLocal
    from app.models import AgentRun, Chat

    me = api.get("/api/auth/me").json()
    chat_ws = tmp_path / "chat"
    chat_ws.mkdir()
    (chat_ws / "README.md").write_text("hi")
    monkeypatch.setattr(sbx, "runs_root", lambda chat_id, run_id: tmp_path / "super" / f"run-{run_id}")
    monkeypatch.setattr(super_agent, "DATA_DIR", tmp_path / "data")

    async def go():
        async with SessionLocal() as db:
            chat = Chat(user_id=me["id"], title="t", workspace=str(chat_ws))
            db.add(chat)
            await db.commit()
            team = AgentRun(user_id=me["id"], prompt="ок", chat_id=chat.id, mode="super", phase="execute",
                            status="failed", error="disk full")
            db.add(team)
            await db.commit()
            main = sbx.LocalSandbox.create("main", tmp_path / "super" / f"run-{team.id}" / "main", chat_ws)
            (main.workspace / "core.py").write_text("print('A')")
            main.commit("part A")
            plan = {"title": "Почта", "parts": [{"id": "A", "title": "Ядро", "owns": [], "depends_on": []},
                                                {"id": "B", "title": "Кабинет", "owns": [], "depends_on": []}]}
            super_agent.save_state(team.id, {"plan": plan, "base": main.base, "root_run": team.id,
                                             "parts": {"A": {"status": "merged"}}})
            nxt = AgentRun(user_id=me["id"], prompt="доделай сам", chat_id=chat.id, mode="single", status="queued")
            db.add(nxt)
            await db.commit()
            note, after = await super_agent.handover(db, chat.id, nxt.id, chat_ws)
            main_left = (tmp_path / "super" / f"run-{team.id}" / "main").exists()
            return note, after, super_agent.load_state(team.id), main_left, super_agent.continue_state(team.id, chat.id)

    note, after, state, main_left, cont = asyncio.run(go())
    assert after and (chat_ws / "core.py").read_text() == "print('A')"
    assert "Parts done and merged: A" in note and "Parts not built: B" in note and "Ядро" in note
    assert state["synced"] == 1 and not main_left
    # «продолжай» later: A stays merged (its code is in the chat's folder), only B is built again
    assert cont["parts"] == {"A": {"status": "merged"}} and "base" not in cont
