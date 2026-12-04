"""Settings → Kaggle: the gateway is found among the custom keys, tokens go through to it and never come back."""

from __future__ import annotations

import json

import httpx
import pytest

from app.agents import llm

GW_KEY = "sk-qwen-gateway-key-77aa"
OTHER_KEY = "sk-other-aggregator-0b0b"
TOKEN = "KGAT_0123456789abcdef0123456789ab"


class FakeGateway:
    """qwen.example: the local_qwen gateway (its /v1 and its /admin/kaggle API); other.example: an aggregator."""

    def __init__(self):
        self.calls: list[tuple[str, str, str, dict]] = []  # (host, method, path, body)
        self.down = False
        self.accounts = {"artemdementev": {"name": "artemdementev", "state": "limited", "source": "deploy",
                                           "enabled": True, "token_tail": "a1b2", "msg": "weekly GPU quota: 0.0 h left",
                                           "quota": {"used_h": 30, "total_h": 30, "left_h": 0, "refresh_at": 1.8e9}}}

    def view(self):
        return {"status": "idle", "serving": None, "gpu_wanted": False, "accounts": list(self.accounts.values()),
                "min_quota_h": 0.5, "peers": []}

    def handler(self, request: httpx.Request) -> httpx.Response:
        host, path, method = request.url.host, request.url.path, request.method
        body = json.loads(request.content) if request.content else {}
        self.calls.append((host, method, path, body))
        secret = request.headers.get("authorization", "").split(" ", 1)[-1]
        if path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "qwen"}]})
        if host != "qwen.example":
            return httpx.Response(404, json={"error": {"message": "not found"}})
        if self.down:
            raise httpx.ConnectError("down")
        if secret != GW_KEY:
            return httpx.Response(401, json={"type": "error", "error": {"type": "authentication_error", "message": "bad key"}})
        if path == "/admin/kaggle/accounts" and method == "GET":
            return httpx.Response(200, json=self.view())
        if path == "/admin/kaggle/accounts" and method == "POST":
            if body.get("token", "").startswith("KGAT_bad"):
                return httpx.Response(400, json={"ok": False, "error": "Kaggle did not accept this token"})
            name = body.get("user") or "littlesede"
            self.accounts[name] = {"name": name, "state": "ready", "enabled": True, "source": "added",
                                   "token_tail": (body.get("token") or "json")[-4:]}
            return httpx.Response(200, json={"ok": True, "account": self.accounts[name], "copies": 2})
        if path.startswith("/admin/kaggle/accounts/"):
            name = path.rsplit("/", 1)[1]
            if name not in self.accounts:
                return httpx.Response(404, json={"ok": False, "error": f"no account {name}"})
            if method == "DELETE":
                del self.accounts[name]
                return httpx.Response(200, json={"ok": True, "deleted": name})
            if "enabled" in body:
                self.accounts[name]["enabled"] = body["enabled"]
            return httpx.Response(200, json={"ok": True, "account": self.accounts[name]})
        if path in ("/admin/kaggle/start", "/admin/kaggle/stop"):
            return httpx.Response(202, json={"ok": True})
        return httpx.Response(404, json={"error": "?"})


@pytest.fixture()
def gw(monkeypatch):
    from fastapi.testclient import TestClient

    from app.api import kaggle
    from app.main import app

    fake = FakeGateway()
    transport = httpx.MockTransport(fake.handler)
    monkeypatch.setattr(kaggle, "TRANSPORT", transport)
    monkeypatch.setattr(llm, "CLIENT_FACTORY", lambda provider, secret, base_url: llm.OpenAICompatible(
        provider, secret, base_url, transport=transport))
    kaggle._FOUND.clear()
    kaggle._NOT_GW.clear()
    with TestClient(app) as client:
        token = client.post("/api/auth/login", json={"email": "admin@local", "password": "admin-test-pass"}).json()[
            "access_token"]
        client.headers["Authorization"] = f"Bearer {token}"
        for key in client.get("/api/keys").json()["keys"]:
            client.delete(f"/api/keys/{key['id']}")
        yield client, fake


def test_without_a_gateway_key_the_page_says_so(gw):
    client, fake = gw
    assert client.get("/api/kaggle").json() == {"connected": False, "reason": "no_custom_key"}
    assert client.post("/api/kaggle/accounts", json={"token": TOKEN}).status_code == 409
    assert client.post("/api/keys", json={"provider": "custom", "key": OTHER_KEY, "base_url": "https://other.example/v1"}
                       ).status_code == 201
    assert client.get("/api/kaggle").json() == {"connected": False, "reason": "no_gateway"}


def test_accounts_through_the_gateway(gw, caplog):
    client, fake = gw
    caplog.set_level("DEBUG")
    for key, base in ((OTHER_KEY, "https://other.example/v1"), (GW_KEY, "https://qwen.example/v1")):
        assert client.post("/api/keys", json={"provider": "custom", "key": key, "base_url": base}).status_code == 201

    data = client.get("/api/kaggle").json()
    assert data["connected"] is True and data["key"]["host"] == "qwen.example"
    assert [a["name"] for a in data["accounts"]] == ["artemdementev"] and data["accounts"][0]["state"] == "limited"
    asked_other = sum(1 for c in fake.calls if c[0] == "other.example" and "admin" in c[2])
    client.get("/api/kaggle")
    assert sum(1 for c in fake.calls if c[0] == "other.example" and "admin" in c[2]) == asked_other  # remembered

    res = client.post("/api/kaggle/accounts", json={"token": f"  {TOKEN}\n"})
    assert res.status_code == 200, res.text
    assert res.json()["account"]["name"] == "littlesede" and TOKEN not in res.text
    assert fake.calls[-1][1:] == ("POST", "/admin/kaggle/accounts", {"token": TOKEN, "replace": False})
    assert TOKEN not in caplog.text  # nor in AIDD's log

    kj = json.dumps({"username": "Third_Acc", "key": "0123456789abcdef0123456789abcdef"})
    assert client.post("/api/kaggle/accounts", json={"token": kj, "user": "Third_Acc"}).status_code == 200
    assert fake.calls[-1][3] == {"kaggle_json": kj, "user": "third_acc", "replace": False}

    bad = client.post("/api/kaggle/accounts", json={"token": "KGAT_bad_0123456789abcdef"})
    assert bad.status_code == 400 and bad.json()["detail"] == "Kaggle did not accept this token"
    assert client.post("/api/kaggle/accounts", json={"token": "short"}).status_code == 422

    res = client.patch("/api/kaggle/accounts/littlesede", json={"enabled": False})
    assert res.status_code == 200 and res.json()["account"]["enabled"] is False
    assert fake.calls[-1][3] == {"enabled": False}
    client.patch("/api/kaggle/accounts/littlesede", json={"recheck": True})
    assert fake.calls[-1][3] == {"recheck": True}
    assert client.patch("/api/kaggle/accounts/Bad%20Name!", json={"recheck": True}).status_code == 400
    assert client.delete("/api/kaggle/accounts/nobody").status_code == 404
    assert client.delete("/api/kaggle/accounts/littlesede").json() == {"ok": True, "deleted": "littlesede"}
    assert client.post("/api/kaggle/start").json() == {"ok": True}
    assert fake.calls[-1][1:3] == ("POST", "/admin/kaggle/start")
    assert client.post("/api/kaggle/stop").status_code == 200

    fake.down = True  # the gateway does not answer: no false «not found», a clear error
    assert client.get("/api/kaggle").json() == {"connected": False, "reason": "unreachable"}
    res = client.post("/api/kaggle/start")
    assert res.status_code == 502 and "not reachable" in res.json()["detail"]
    fake.down = False
    assert client.get("/api/kaggle").json()["connected"] is True


def test_other_users_do_not_reach_the_gateway(gw):
    client, fake = gw
    assert client.post("/api/keys", json={"provider": "custom", "key": GW_KEY, "base_url": "https://qwen.example/v1"}
                       ).status_code == 201
    assert client.get("/api/kaggle").json()["connected"] is True
    from tests.test_projects import _register_user

    other = _register_user(client, "kaggle-other@example.com", "invite-kaggle-other")
    res = client.get("/api/kaggle", headers={"Authorization": f"Bearer {other}"})
    assert res.json() == {"connected": False, "reason": "no_custom_key"}
    assert client.post("/api/kaggle/start", headers={"Authorization": f"Bearer {other}"}).status_code == 409
    assert client.get("/api/kaggle", headers={"Authorization": ""}).status_code in (401, 403)
