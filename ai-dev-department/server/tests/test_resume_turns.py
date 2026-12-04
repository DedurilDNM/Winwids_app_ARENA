"""A chat turn cut off by a server restart continues by itself after the start."""

from __future__ import annotations

import asyncio
import time

import pytest
from fastapi.testclient import TestClient

from app.agents import department, llm, skills as skills_mod
from tests.test_chats import Fake, _idle


@pytest.fixture()
def server(monkeypatch, tmp_path):
    from app.config import get_settings
    from app.main import app

    monkeypatch.setattr(get_settings(), "AGENT_BASH_SANDBOX", "off")
    monkeypatch.setattr(get_settings(), "AUTO_RESUME_DELAY_SECONDS", 0.1)
    monkeypatch.setattr(department, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(skills_mod, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(llm, "CLIENT_FACTORY", Fake)
    Fake.seen, Fake.hold = [], None

    def start() -> TestClient:
        client = TestClient(app)
        client.__enter__()
        token = client.post("/api/auth/login", json={"email": "admin@local", "password": "admin-test-pass"}).json()[
            "access_token"]
        client.headers["Authorization"] = f"Bearer {token}"
        return client

    first = start()
    for key in first.get("/api/keys").json()["keys"]:
        first.delete(f"/api/keys/{key['id']}")
    for role in first.get("/api/agent-roles").json():
        first.delete(f"/api/agent-roles/{role['role']}")
    for chat in first.get("/api/chats").json():
        first.delete(f"/api/chats/{chat['id']}")
    assert first.post("/api/keys", json={"provider": "groq", "key": "sk-groq-1111"}).status_code == 201
    for role in ("Orchestrator", "Coder"):
        first.put(f"/api/agent-roles/{role}", json={"provider": "groq", "model": "m-1"})
    # on from the restart on (the shared test database may hold other tests' runs at the first start)
    monkeypatch.setattr(get_settings(), "AUTO_RESUME_INTERRUPTED", True)
    yield first, start


def _restart(client, start):
    client.__exit__(None, None, None)  # the server stops (like systemctl restart / the watchdog)
    Fake.hold = None
    return start()


def test_a_turn_cut_off_by_a_restart_continues_by_itself(server):
    api, start = server
    Fake.hold = asyncio.Event()  # never set: the turn is still working when the server stops
    chat_id = api.post("/api/chats", json={"prompt": "WAIT and build the page"}).json()["id"]
    time.sleep(0.5)
    assert api.get(f"/api/chats/{chat_id}").json()["status"] == "running"

    api = _restart(api, start)
    try:
        chat = _idle(api, chat_id)
        turn = chat["turns"][0]
        assert turn["status"] == "done", turn
        assert turn["prompt"] == "WAIT and build the page"  # the user's message is unchanged
        assert any(e["type"] == "resumed" for e in api.get(f"/api/chats/{chat_id}/events").json())
        lead = [s for s in Fake.seen if s["role"] == "Orchestrator"]
        assert lead[-1]["prompt"].startswith("The server restarted while you were working")
        assert lead[-1]["prompt"].endswith("WAIT and build the page")
    finally:
        api.__exit__(None, None, None)


def test_a_turn_that_keeps_bringing_the_server_down_is_not_continued_forever(server, monkeypatch):
    from app.config import get_settings

    api, start = server
    monkeypatch.setattr(get_settings(), "AUTO_RESUME_MAX_PER_RUN", 1)
    Fake.hold = asyncio.Event()
    chat_id = api.post("/api/chats", json={"prompt": "WAIT twice"}).json()["id"]
    time.sleep(0.5)
    api.__exit__(None, None, None)
    Fake.hold = asyncio.Event()  # it hangs again after the first continue
    api = start()
    time.sleep(1.0)
    api = _restart(api, start)
    try:
        chat = _idle(api, chat_id)
        assert chat["turns"][0]["status"] == "failed"
        assert "restarted during the run 2 times" in chat["turns"][0]["error"]
    finally:
        api.__exit__(None, None, None)


def test_a_turn_stopped_by_the_user_stays_stopped(server):
    api, start = server
    Fake.hold = asyncio.Event()
    chat_id = api.post("/api/chats", json={"prompt": "WAIT for stop"}).json()["id"]
    time.sleep(0.5)
    assert api.post(f"/api/chats/{chat_id}/stop").json()["stopping"] is True
    assert _idle(api, chat_id, seconds=5)["turns"][0]["status"] == "stopped"
    api = _restart(api, start)
    try:
        time.sleep(0.5)
        assert api.get(f"/api/chats/{chat_id}").json()["turns"][0]["status"] == "stopped"
    finally:
        api.__exit__(None, None, None)
