"""«Super agent»: the plan, the approval, parallel executors in their own copies, review with rework, two
candidates and a judge for a hard part, the merge, the final check, the report - through the REST API with
a fake provider (the built-in agents) - plus the sandbox copies and the plan's parsing."""

from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path

import pytest

from app.agents import department, llm, preview as pv, sandbox as sbx, skills as skills_mod, super_agent
from app.agents.llm import LLMResponse

PLAN = {
    "title": "Счётчики", "goal": "Два модуля", "stack": "python 3",
    "parts": [
        {"id": "A", "title": "Ядро", "task": "a.py with A", "owns": ["a.py"], "criteria": ["a.py defines A = 2"],
         "tests": "python3 -c 'import a'", "skills": ["html-prototype", "no-such-skill"], "hard": False},
        {"id": "b", "title": "Доп", "task": "b.py with B", "owns": ["b.py"], "criteria": ["b.py defines B"],
         "skills": [], "hard": True, "depends_on": ["A", "Z"]},
    ],
    "integration_criteria": ["both modules import"], "tests": "python3 -c 'import a, b'",
    "preview": {"kind": "none", "how": ""}, "new_skills": [{"name": "fancy", "why": "nice"}],
    "assumptions": ["python only"], "questions": [],
}


def _call(tool, **args):
    return {"type": "tool_use", "id": f"{tool}-{time.monotonic_ns()}", "name": tool, "input": args}


def _text(text):
    return LLMResponse([{"type": "text", "text": text}], "end", 10, 5)


def _tools(*calls):
    return LLMResponse(list(calls), "tool_use", 10, 5)


def _current(messages):
    i = max(i for i, m in enumerate(messages) if m["role"] == "user" and isinstance(m["content"], str))
    return sum(1 for m in messages[i:] if m["role"] == "assistant"), messages[i]["content"], messages[i:]


class Fake:
    calls: list[dict] = []
    reviews: dict[str, int] = {}
    seen_a_in_b: list[str] = []
    boom_b = 0  # executors of part B fail this many times (the disk is full)

    def __init__(self, provider, secret, base_url):
        pass

    async def close(self):
        pass

    async def probe(self, model):
        return None

    async def models_meta(self):
        return [{"id": "m-1", "price_out": 5.0, "context": 100000, "tools": True, "kind": ""}]

    async def create(self, req):
        turn, prompt, msgs = _current(req.messages)
        kind = re.search(r"SUPER AGENT - ([A-Z ]+)", prompt)
        kind = kind.group(1).strip() if kind else "OTHER"
        Fake.calls.append({"kind": kind, "turn": turn, "prompt": prompt, "system": req.system,
                           "tools": [t["name"] for t in req.tools]})
        if kind == "PLANNING":
            return _text("План: два модуля, B делают два варианта.\n```json\n" + json.dumps(PLAN) + "\n```")
        if kind.startswith("EXECUTOR"):
            if Fake.boom_b and not ("part A" in kind or "of part A" in prompt[:60]):
                Fake.boom_b -= 1
                raise OSError(28, "No space left on device")
            if "part A" in kind or "of part A" in prompt[:60]:
                if turn == 0:
                    return _tools(_call("Write", path="a.py", content="A = 1\n"))
                if turn == 1:
                    return _tools(_call("SendFile", path="a.py", caption="ядро"))
                return _text("## Report A\n- Done: a.py")
            second = "Another agent builds the same part" in prompt
            if turn == 0:
                return _tools(_call("Bash", command="cat a.py"))
            if turn == 1:
                Fake.seen_a_in_b.append(json.dumps(msgs[-1]["content"], ensure_ascii=False))
                return _tools(_call("Write", path="b.py", content=f"B = {'two' if second else 'one'!r}\n"))
            return _text("## Report B")
        if kind.startswith("REWORK"):
            if turn == 0:
                return _tools(_call("Write", path="a.py", content="A = 2\n"))
            return _text("## Report A\n- fixed")
        if kind.startswith("REVIEWER"):
            part = re.search(r"of part (\w+)", prompt).group(1)
            n = Fake.reviews[part] = Fake.reviews.get(part, 0) + 1
            if part == "A" and n == 1:
                return _text('```json\n{"verdict": "rework", "criteria": [{"n": 1, "ok": false, "evidence": "A = 1"}], '
                             '"issues": [{"severity": "high", "where": "a.py:1", "problem": "A must be 2", "fix": "set 2"}]}\n```')
            return _text('```json\n{"verdict": "pass", "criteria": [{"n": 1, "ok": true, "evidence": "ran it"}], "issues": []}\n```')
        if kind.startswith("JUDGE"):
            return _text('```json\n{"winner": 2, "why": "cleaner", "take_from_other": ""}\n```')
        if kind.startswith("FINAL REVIEW"):
            return _text('```json\n{"verdict": "pass", "criteria": [{"n": 1, "ok": true, "evidence": "a"}, '
                         '{"n": 2, "ok": true, "evidence": "b"}, {"n": 3, "ok": true, "evidence": "both"}], '
                         '"tests": "python3 -c import a, b -> ok", "issues": []}\n```')
        if kind.startswith("FINISH"):
            return _text("Готово: модули A и B, все критерии ✓.")
        raise AssertionError(prompt[:200])


@pytest.fixture()
def api(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from app.config import get_settings
    from app.main import app

    data = tmp_path / "data"
    s = get_settings()
    monkeypatch.setattr(s, "AGENT_BASH_SANDBOX", "off")
    monkeypatch.setattr(s, "SUPER_PARALLEL", 3)
    for mod in (department, skills_mod, sbx, super_agent, pv):
        monkeypatch.setattr(mod, "DATA_DIR", data)
    monkeypatch.setattr(llm, "CLIENT_FACTORY", Fake)
    Fake.calls, Fake.reviews, Fake.seen_a_in_b, Fake.boom_b = [], {}, [], 0
    with TestClient(app) as client:
        token = client.post("/api/auth/login", json={"email": "admin@local", "password": "admin-test-pass"}).json()[
            "access_token"]
        client.headers["Authorization"] = f"Bearer {token}"
        for key in client.get("/api/keys").json()["keys"]:
            client.delete(f"/api/keys/{key['id']}")
        for role in client.get("/api/agent-roles").json():
            client.delete(f"/api/agent-roles/{role['role']}")
        for chat in client.get("/api/chats").json():
            client.delete(f"/api/chats/{chat['id']}")
        assert client.post("/api/keys", json={"provider": "groq", "key": "sk-groq-1111"}).status_code == 201
        for role in ("Orchestrator", "Coder"):
            client.put(f"/api/agent-roles/{role}", json={"provider": "groq", "model": "m-1"})
        yield client


def _idle(api, chat_id, seconds=60):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        chat = api.get(f"/api/chats/{chat_id}").json()
        if chat["status"] != "running":
            return chat
        time.sleep(0.15)
    raise AssertionError(chat)


def _events(api, chat_id, run_id):
    return [e for e in api.get(f"/api/chats/{chat_id}/events").json() if e["run_id"] == run_id]


def test_plan_approve_build_review_judge_merge_report(api):
    r = api.post("/api/chats", json={"prompt": "Сделай два модуля", "mode": "super"})
    assert r.status_code == 201, r.text
    chat_id = r.json()["id"]
    chat = _idle(api, chat_id)
    t1 = chat["turns"][0]
    assert t1["status"] == "done", t1
    assert t1["mode"] == "super" and t1["phase"] == "plan"
    assert "```json" not in t1["result"] and t1["result"].startswith("План: два модуля")
    plan = next(e for e in _events(api, chat_id, t1["id"]) if e["type"] == "super_plan")["data"]["plan"]
    assert [p["id"] for p in plan["parts"]] == ["A", "B"]
    assert plan["parts"][0]["skills"] == ["html-prototype"]  # only skills of the library, as the lead chose them
    assert plan["parts"][1]["depends_on"] == ["A"] and plan["waves"] == [["A"], ["B"]]
    assert plan["request"] == "Сделай два модуля" and plan["new_skills"][0]["name"] == "fancy"
    planning = next(c for c in Fake.calls if c["kind"] == "PLANNING")
    assert "html-prototype:" in planning["prompt"]  # the skill library is listed to the lead ...
    assert "Write" not in planning["tools"] and "Edit" not in planning["tools"]  # ... who changes nothing
    assert not (Path(department.DATA_DIR) / "workspaces" / f"chat-{chat_id}" / "a.py").exists()

    r = api.post(f"/api/chats/{chat_id}/super/approve", json={"run_id": t1["id"]})
    assert r.status_code == 201, r.text
    chat = _idle(api, chat_id)
    t2 = chat["turns"][1]
    assert t2["status"] == "done", t2
    assert t2["phase"] == "execute" and t2["prompt"].startswith("Утверждаю план")
    assert t2["result"] == "Готово: модули A и B, все критерии ✓."

    ws = Path(department.DATA_DIR) / "workspaces" / f"chat-{chat_id}"
    assert (ws / "a.py").read_text() == "A = 2\n"  # the reviewer sent A back; the rework is what got merged
    assert (ws / "b.py").read_text() == "B = 'two'\n"  # the judge picked the second variant of the hard part
    assert any("A = 2" in s for s in Fake.seen_a_in_b)  # B (wave 2) started from the merged A
    copies = sbx.chat_root(chat_id) / f"run-{t2['id']}"
    assert not copies.exists()  # the executors' copies are gone

    events = _events(api, chat_id, t2["id"])
    kinds = [e["type"] for e in events]
    assert kinds.index("super_team") < kinds.index("super_report")
    a_status = [e["data"]["status"] for e in events if e["type"] == "super_part" and e["data"]["part"] == "A"]
    assert a_status[:2] == ["building", "review"] and "rework" in a_status and a_status[-1] == "merged"
    judge = next(e["data"] for e in events if e["type"] == "super_judge")
    assert judge["part"] == "B" and judge["winner"] == 2
    report = next(e["data"] for e in events if e["type"] == "super_report")
    assert report["verdict"] == "pass" and all(c["ok"] for c in report["criteria"]) and len(report["criteria"]) == 3
    shown = [e for e in events if e["type"] == "attachment"]
    assert [(e["agent_id"], e["data"]["path"]) for e in shown] == [("lead", "a.py")]  # shown once merged
    roles = {a["id"]: a["role"] for a in t2["agents"]}
    assert roles["xA1"] == "Coder" and roles["rA1-0"] == "Reviewer" and roles["jB"] == "Reviewer"
    assert {"xB1", "xB2"} <= set(roles)  # two candidates of the hard part

    execs = [c for c in Fake.calls if c["kind"].startswith(("EXECUTOR", "REWORK"))]
    reviews = [c for c in Fake.calls if c["kind"].startswith(("REVIEWER", "FINAL REVIEW", "JUDGE"))]
    assert all("Write" in c["tools"] and "Preview" in c["tools"] for c in execs)
    assert all("Write" not in c["tools"] and "Edit" not in c["tools"] for c in reviews)  # reviewers only look
    a_exec = next(c for c in execs if "part A" in c["prompt"][:60])
    assert "- html-prototype:" in a_exec["system"] and "- docx:" not in a_exec["system"]  # only the part's skills
    assert "a.py defines A = 2" in a_exec["prompt"] and "WebSearch" in a_exec["tools"]

    # nothing waits for approval any more
    assert api.post(f"/api/chats/{chat_id}/super/approve", json={}).status_code == 409

    # a new task in the same chat: a new plan; «ок» approves it in words
    r = api.post(f"/api/chats/{chat_id}/messages", json={"prompt": "Теперь ещё раз", "mode": "super"})
    assert r.status_code == 201
    chat = _idle(api, chat_id)
    assert chat["turns"][2]["phase"] == "plan" and chat["turns"][2]["status"] == "done"
    r = api.post(f"/api/chats/{chat_id}/messages", json={"prompt": "ок", "mode": "super"})
    chat = _idle(api, chat_id)
    assert chat["turns"][3]["phase"] == "execute" and chat["turns"][3]["status"] == "done", chat["turns"][3]


def _approved(api, prompt="Сделай два модуля"):
    chat_id = api.post("/api/chats", json={"prompt": prompt, "mode": "super"}).json()["id"]
    t1 = _idle(api, chat_id)["turns"][0]
    assert api.post(f"/api/chats/{chat_id}/super/approve", json={"run_id": t1["id"]}).status_code == 201
    return chat_id, _idle(api, chat_id)


def _kinds(calls):
    return [c["kind"].split()[0] for c in calls]


def test_a_failed_team_turn_goes_on_where_it_stopped(api, monkeypatch):
    """The disk filled up while part B was merged: the turn failed. «продолжай» goes on with that turn -
    no new plan, A is not built again, B's accepted variant (judged already) is merged, then the check."""
    real_commit = sbx.LocalSandbox.commit
    full = {"left": 1}

    def commit(self, message):
        if message.startswith("part B") and full["left"]:
            full["left"] -= 1
            raise OSError(28, "No space left on device")
        return real_commit(self, message)

    monkeypatch.setattr(sbx.LocalSandbox, "commit", commit)
    chat_id, chat = _approved(api)
    t2 = chat["turns"][1]
    assert t2["status"] == "failed" and "No space left" in t2["error"]
    assert chat["super_continue"] == t2["id"]  # the UI shows «Продолжить» on it
    assert (sbx.chat_root(chat_id) / f"run-{t2['id']}" / "main").is_dir()  # its copies wait for the next turn
    before = len(Fake.calls)

    r = api.post(f"/api/chats/{chat_id}/messages", json={"prompt": "продолжай", "mode": "super"})
    assert r.status_code == 201
    chat = _idle(api, chat_id)
    t3 = chat["turns"][2]
    assert t3["phase"] == "continue" and t3["status"] == "done", t3
    again = _kinds(Fake.calls[before:])
    assert "PLANNING" not in again and "EXECUTOR" not in again and "JUDGE" not in again, again
    assert again.count("FINAL") == 1 and again[-1] == "FINISH"
    ws = Path(department.DATA_DIR) / "workspaces" / f"chat-{chat_id}"
    assert (ws / "a.py").read_text() == "A = 2\n" and (ws / "b.py").read_text() == "B = 'two'\n"
    events = _events(api, chat_id, t3["id"])
    cont = next(e["data"] for e in events if e["type"] == "super_phase" and e["data"]["phase"] == "continue")
    assert cont["done"] == ["A"] and cont["redo"] == ["B"]
    parts = [(e["data"]["part"], e["data"]["status"], e["data"].get("carried")) for e in events if e["type"] == "super_part"]
    assert parts[0] == ("A", "merged", True) and ("B", "merged", None) in parts
    report = next(e["data"] for e in events if e["type"] == "super_report")
    assert [p["status"] for p in report["parts"]] == ["merged", "merged"]
    assert [(e["data"]["path"]) for e in events if e["type"] == "attachment"] == ["a.py"]  # A's file, once
    assert chat["super_continue"] is None
    assert not (sbx.chat_root(chat_id) / f"run-{t2['id']}").exists()  # finished: the copies are gone
    assert api.post(f"/api/chats/{chat_id}/super/continue").status_code == 409


def test_parts_left_unbuilt_are_built_by_continue_even_after_a_new_plan(api):
    """Both variants of B failed, the turn reported A only. A new plan in between does not matter:
    «Продолжить» (or «продолжай») goes on with the team's work - B is built, A stays."""
    Fake.boom_b = 2
    chat_id, chat = _approved(api)
    t2 = chat["turns"][1]
    assert t2["status"] == "done" and chat["super_continue"] == t2["id"]
    report = next(e["data"] for e in _events(api, chat_id, t2["id"]) if e["type"] == "super_report")
    assert [p["status"] for p in report["parts"]] == ["merged", "failed"]

    api.post(f"/api/chats/{chat_id}/messages", json={"prompt": "А может сделать иначе?", "mode": "super"})
    chat = _idle(api, chat_id)
    assert chat["turns"][2]["phase"] == "plan" and chat["super_continue"] == t2["id"]
    before = len(Fake.calls)
    r = api.post(f"/api/chats/{chat_id}/super/continue")
    assert r.status_code == 201, r.text
    chat = _idle(api, chat_id)
    t4 = chat["turns"][3]
    assert t4["phase"] == "continue" and t4["status"] == "done", t4
    assert t4["prompt"].startswith("Продолжай")
    again = Fake.calls[before:]
    builds = [c for c in again if c["kind"].startswith("EXECUTOR")]
    assert builds and all("of part A" not in c["prompt"][:60] and "part A" not in c["kind"] for c in builds)
    assert "PLANNING" not in _kinds(again)
    ws = Path(department.DATA_DIR) / "workspaces" / f"chat-{chat_id}"
    assert (ws / "a.py").read_text() == "A = 2\n" and (ws / "b.py").read_text() == "B = 'two'\n"
    report = next(e["data"] for e in _events(api, chat_id, t4["id"]) if e["type"] == "super_report")
    assert [p["status"] for p in report["parts"]] == ["merged", "merged"]
    assert chat["super_continue"] is None
    # nothing stopped any more: «продолжай» is a new message for the planner again
    api.post(f"/api/chats/{chat_id}/messages", json={"prompt": "продолжай", "mode": "super"})
    assert _idle(api, chat_id)["turns"][4]["phase"] == "plan"


def test_continue_words():
    yes = ["продолжай", "Продолжи, пожалуйста", "давай дальше", "continue", "ок", "ещё раз", "retry"]
    no = ["Сделай теперь отчёт в PDF", "продолжай, но сначала перепиши всё на Go и добавь авторизацию через OAuth для трёх провайдеров"]
    assert all(super_agent.is_continue(x) for x in yes)
    assert not any(super_agent.is_continue(x) for x in no)


def test_a_reply_to_the_plan_revises_it(api):
    chat_id = api.post("/api/chats", json={"prompt": "Сделай модуль", "mode": "super"}).json()["id"]
    _idle(api, chat_id)
    api.post(f"/api/chats/{chat_id}/messages", json={"prompt": "Только часть A, без B", "mode": "super"})
    chat = _idle(api, chat_id)
    assert chat["turns"][1]["phase"] == "plan"
    revise = [c for c in Fake.calls if c["kind"] == "PLANNING"][-1]
    assert "Только часть A, без B" in revise["prompt"] and "Revise the plan" in revise["prompt"]
    plan = next(e for e in _events(api, chat_id, chat["turns"][1]["id"]) if e["type"] == "super_plan")["data"]["plan"]
    assert plan["request"].startswith("Сделай модуль") and "Только часть A" in plan["request"]
    assert not any(c["kind"].startswith("EXECUTOR") for c in Fake.calls)  # nothing is built before the approval


# ------------------------------------------------------------------ the plan and the approval words

def test_plan_parsing_is_strict_about_what_it_trusts():
    text = "Сводка\n```json\n" + json.dumps(PLAN) + "\n```\nвсё"
    raw = super_agent.extract_json(text)
    plan = super_agent.normalize_plan(raw, {"html-prototype"}, max_parts=4)
    assert super_agent.strip_json(text) == "Сводка\n\nвсё"
    assert [p["id"] for p in plan["parts"]] == ["A", "B"] and plan["parts"][1]["hard"] is True
    assert plan["parts"][1]["depends_on"] == ["A"]  # the unknown part Z is dropped
    assert super_agent.extract_json('ok {"a": 1} and {"b": {"c": 2}}') == {"b": {"c": 2}}
    assert super_agent.extract_json("no json") is None
    cyc = [{"id": "A", "depends_on": ["B"]}, {"id": "B", "depends_on": ["A"]}, {"id": "C", "depends_on": []}]
    assert super_agent.waves(cyc) == [["C"], ["A", "B"]]
    many = {"parts": [{"id": str(i), "task": "x"} for i in range(9)]}
    assert len(super_agent.normalize_plan(many, set(), max_parts=4)["parts"]) == 4
    with pytest.raises(super_agent.PlanError):
        super_agent.normalize_plan({"parts": []}, set())
    for yes in ("ок", "Утверждаю", "go!", "поехали 👍", "LGTM"):
        assert super_agent.is_approval(yes), yes
    for no in ("ок, но без B", "не надо", "окно сделай синим"):
        assert not super_agent.is_approval(no), no


def test_the_team_takes_the_strongest_other_model_for_the_second_variant():
    from app.agents.runtime import AgentSpec

    lead = AgentSpec(role="Orchestrator", provider="arena", model="coding-router-preview")
    specs = {"Orchestrator": lead,
             "Coder": AgentSpec(role="Coder", provider="openrouter", model="qwen/qwen3-coder-480b"),
             "Tester": AgentSpec(role="Tester", provider="groq", model="llama-3.1-8b-instant",
                                 fallbacks=[{"provider": "openrouter", "model": "anthropic/claude-opus-5"}])}
    team = super_agent.pick_team(specs, lead)
    assert (team.builder.provider, team.builder.model) == ("arena", "coding-router-preview")  # strongest builds
    assert team.alt.model == "anthropic/claude-opus-5"  # the other vendor's strongest
    assert super_agent.pick_team({"Orchestrator": lead}, lead).alt is None

    # Groq's free tier (ENGINE_PROVIDER_TOKEN_CAPS groq:12000) cannot take a team-sized request; a model
    # whose keys are all in limit is not taken either
    specs["Reviewer"] = AgentSpec(role="Reviewer", provider="groq", model="openai/gpt-oss-120b-claude-opus-6")
    assert super_agent.pick_team(specs, lead).alt.model == "anthropic/claude-opus-5"
    busy = super_agent.pick_team(specs, lead, usable=lambda p, m: m != "anthropic/claude-opus-5")
    assert busy.alt.model == "qwen/qwen3-coder-480b"


# ------------------------------------------------------------------ sandboxes

def _git_ok():
    return subprocess.run(["git", "--version"], capture_output=True).returncode == 0


@pytest.mark.skipif(not _git_ok(), reason="git is needed")
def test_sandbox_copies_merge_back_and_conflicts_are_marked(tmp_path):
    src = tmp_path / "chat"
    (src / "node_modules" / "x").mkdir(parents=True)
    (src / "node_modules" / "x" / "big.js").write_text("x")
    (src / ".home").mkdir()
    (src / "README.md").write_text("one\ntwo\nthree\nfour\nfive\n")
    main = sbx.LocalSandbox.create("main", tmp_path / "s" / "main", src)
    assert not (main.workspace / "node_modules").exists() and not (main.workspace / ".home").exists()
    a = sbx.LocalSandbox.create("a", tmp_path / "s" / "a", main.workspace)
    b = sbx.LocalSandbox.create("b", tmp_path / "s" / "b", main.workspace)
    a.write("a.py", b"A = 1\n")
    a.write("README.md", b"ONE\ntwo\nthree\nfour\nfive\n")
    b.write("b.py", b"B = 1\n")
    b.write("README.md", b"one\ntwo\nthree\nfour\nFIVE\n")
    assert main.apply(a.diff()).status == "ok"
    assert main.apply(b.diff()).status == "ok"
    assert main.read("README.md") == b"ONE\ntwo\nthree\nfour\nFIVE\n"
    main.commit("both")
    moved = main.sync_to(src, main.base)
    assert sorted(moved) == [("A", "a.py"), ("A", "b.py"), ("M", "README.md")]
    assert (src / "a.py").read_text() == "A = 1\n" and (src / "node_modules" / "x" / "big.js").exists()

    c = sbx.LocalSandbox.create("c", tmp_path / "s" / "c", main.workspace)
    d = sbx.LocalSandbox.create("d", tmp_path / "s" / "d", main.workspace)
    c.write("a.py", b"A = 'c'\n")
    d.write("a.py", b"A = 'd'\n")
    assert main.apply(c.diff()).status == "ok"
    res = main.apply(d.diff())
    assert res.status == "conflict" and res.files == ["a.py"]
    assert main.markers() == ["a.py"]
    main.write("a.py", b"A = 'cd'\n")
    main.resolved()
    assert main.markers() == []
    assert sbx.LocalSandbox.open("main", main.workspace).base == main.base  # found again after a restart


# ------------------------------------------------------------------ live previews

PAGE = '<html><head><link href="/style.css" rel="stylesheet"></head><body><a href="/next">n</a>' \
       '<a href="//cdn.example/x">c</a><img src="img.png"></body></html>'


def test_a_service_runs_and_is_opened_through_a_signed_sandboxed_link(api):
    chat_id = api.post("/api/chats", json={"prompt": "Сделай модуль", "mode": "super"}).json()["id"]
    _idle(api, chat_id)
    ws = Path(department.DATA_DIR) / "workspaces" / f"chat-{chat_id}"
    (ws / "site").mkdir()
    (ws / "site" / "index.html").write_text(PAGE)
    (ws / "site" / "style.css").write_text("body{background:url(/bg.png)}")
    assert api.get(f"/api/chats/{chat_id}/app-status").json() == {"running": False, "none": True}
    assert api.post(f"/api/chats/{chat_id}/app-link").status_code == 404
    pv._save(chat_id, {"command": "python3 -m http.server $PORT --bind 127.0.0.1", "cwd": "site", "path": "/",
                       "title": "Сайт", "user_id": 1})
    r = api.post(f"/api/chats/{chat_id}/app-link")
    assert r.status_code == 200, r.text
    url = r.json()["url"]
    assert url.startswith(f"/api/chats/{chat_id}/app/") and r.json()["title"] == "Сайт"
    st = api.get(f"/api/chats/{chat_id}/app-status").json()
    assert st["running"] and st["cwd"] == "site"

    no_login = {"Authorization": "Bearer not-a-token"}  # the link works without the app's login (a new tab, a phone)
    page = api.get(url, headers=no_login)
    assert page.status_code == 200
    assert "sandbox allow-scripts" in page.headers["content-security-policy"]
    assert "allow-same-origin" not in page.headers["content-security-policy"]  # never the app's origin
    prefix = url.rsplit("/", 1)[0] + "/"
    assert f'href="{prefix}style.css"' in page.text and f'href="{prefix}next"' in page.text
    assert 'href="//cdn.example/x"' in page.text and 'src="img.png"' in page.text
    assert "localStorage" in page.text  # the shim runs first
    css = api.get(prefix + "style.css", headers=no_login)
    assert f"url({prefix}bg.png)" in css.text
    sig = url.split("/")[-2]
    assert api.get(url.replace(sig, "0" * 40), headers=no_login).status_code == 403
    assert api.options(prefix + "api/x").headers["access-control-allow-origin"] == "*"

    assert api.post(f"/api/chats/{chat_id}/app-stop").json() == {"stopped": True}
    assert api.get(url, headers=no_login).status_code == 200  # the link starts it again from the saved command
    api.post(f"/api/chats/{chat_id}/app-stop")


def test_preview_errors_say_why(tmp_path, monkeypatch):
    import asyncio

    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "AGENT_BASH_SANDBOX", "off")
    (tmp_path / "srv").mkdir()

    async def go():
        with pytest.raises(pv.PreviewError, match="exited with code 3"):
            await pv.start(tmp_path, "echo broken; exit 3", wait=10)
        with pytest.raises(pv.PreviewError, match="did not answer"):
            await pv.start(tmp_path, "sleep 30", wait=1.5)
        with pytest.raises(pv.PreviewError, match="folder of the project"):
            await pv.start(tmp_path, "true", cwd="../..")
        p = await pv.start(tmp_path / "srv", "python3 -m http.server $PORT --bind 127.0.0.1", wait=20)
        try:
            assert pv.serves(tmp_path / "srv", f"http://127.0.0.1:{p.port}/x")
            assert not pv.serves(tmp_path, f"http://127.0.0.1:{p.port}/x")  # another folder's service
            assert not pv.serves(tmp_path / "srv", "http://127.0.0.1:22/")
            assert not pv.serves(tmp_path / "srv", f"http://10.0.0.1:{p.port}/")
        finally:
            await pv.stop_under(tmp_path)
        assert pv.get(p.key) is None

    asyncio.run(go())


# ------------------------------------------------------------------ Claude Code as the team's engine

def test_a_step_on_claude_code_runs_in_its_copy_with_only_its_skills(tmp_path, monkeypatch):
    import asyncio
    import json as _json

    from app.agents.department import RunState
    from app.agents.runtime import AgentSpec
    from app.engine import claude_code
    from tests.test_engine import _FakeProc

    monkeypatch.setattr(super_agent, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(skills_mod, "DATA_DIR", tmp_path / "data")
    seen = []

    async def fake_exec(*argv, **kw):
        seen.append((list(argv), kw["env"], kw["cwd"]))
        return _FakeProc([{"type": "system", "subtype": "init", "session_id": "s-1"},
                          {"type": "assistant", "message": {"content": [{"type": "text", "text": "работаю"}]}},
                          {"type": "result", "is_error": False, "result": "## Report A", "modelUsage": {}}])

    monkeypatch.setattr(claude_code, "find_binary", lambda: "/usr/bin/true")
    monkeypatch.setattr(claude_code.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(claude_code, "_sandbox", lambda argv, *a: argv)
    events = []

    class St(RunState):
        async def event(self, agent_id, data):
            events.append((agent_id, data))

        async def alive(self):
            return True

    chat_ws, copy = tmp_path / "chat", tmp_path / "copy"
    chat_ws.mkdir()
    copy.mkdir()
    lead = AgentSpec(role="Orchestrator", provider="arena", model="coding-router-preview")
    st = St(7, 1, chat_ws, {"Orchestrator": lead}, asyncio.Semaphore(1))
    ctx = super_agent.Ctx(st=st, chat=None, team=super_agent.Team(lead=lead, builder=lead), use_cc=True, state={},
                          run_id=7, sem=asyncio.Semaphore(2), deadline=time.monotonic() + 60)

    async def go():
        files: list = []
        text = await super_agent.step(ctx, agent_id="xA1", role="Coder", spec=lead, prompt="build A", ws=copy,
                                      description="A: ядро", session_key="xA1", skills=["html-prototype"], defer=files)
        review = await super_agent.step(ctx, agent_id="rA1-0", role="Reviewer", spec=lead, prompt="review A",
                                        ws=copy, description="Ревью A", read_only=True)
        again = await super_agent.step(ctx, agent_id="xA1-1", role="Coder", spec=lead, prompt="rework A", ws=copy,
                                       description="A · доработка", session_key="xA1", skills=["html-prototype"])
        return text, review, again

    text, review, again = asyncio.run(go())
    assert text == "## Report A"
    argv, env, cwd = seen[0]
    assert cwd == str(copy) and env["HOME"] == str(copy / ".home")  # its own copy and its own Claude Code home
    linked = sorted(p.name for p in (copy / ".home" / ".claude" / "skills").iterdir())
    assert linked == ["html-prototype"]  # only the skill the lead chose for the part
    blocked = argv[argv.index("--disallowedTools") + 1: argv.index("--disallowedTools") + 2]
    assert blocked == ["WebSearch"]  # an aggregator: its own web search is off, mcp__aidd__WebSearch searches
    mcp = _json.loads(argv[argv.index("--mcp-config") + 1])
    assert "aidd" in mcp["mcpServers"]  # SendFile, Screenshot, WebSearch, Preview for every executor
    session = ctx.state["sessions"]["xA1"]
    assert argv[argv.index("--session-id") + 1] == session  # named before the start: a restart continues it
    assert "Super agent" in argv[argv.index("--append-system-prompt") + 1]
    r_argv = seen[1][0]
    i = r_argv.index("--disallowedTools")
    assert r_argv[i + 1:i + 6] == ["WebSearch", "Write", "Edit", "MultiEdit", "NotebookEdit"]  # a reviewer only looks
    assert "--session-id" in r_argv and r_argv[r_argv.index("--session-id") + 1] != session
    assert seen[2][0][seen[2][0].index("--session-id") + 1] == session  # the rework continues the executor's talk
    starts = [(a, d.get("parent"), d.get("description")) for a, d in events if d["type"] == "agent_start"]
    assert starts[0] == ("xA1", "lead", "A: ядро") and ("xA1", "работаю") in [(a, d.get("text")) for a, d in events
                                                                             if d["type"] == "text"]


def test_files_of_a_copy_wait_for_the_merge_and_previews_link_only_in_the_chat(api, tmp_path, monkeypatch):
    from app.engine import proxy

    monkeypatch.setattr(pv, "start", _fake_start)
    copy = tmp_path / "copy"
    copy.mkdir()
    (copy / "page.html").write_text("<h1>x</h1>")
    events: list = []

    async def emit(agent, e):
        events.append((agent, e))

    deferred: list = []
    token = proxy.open_access(proxy.RunAccess(user_id=1, run_id=1, models={}, default_provider="groq", workspace=copy,
                                              emit=emit, agent_id="xA1", defer_files=deferred))
    try:
        r = api.post(f"/api/llm-proxy/{token}/aidd/sendfile", json={"path": "page.html"}).json()
        assert not r["is_error"] and "once your part is merged" in r["text"]
        assert events == [] and [d["path"] for d in deferred] == ["page.html"]
        r = api.post(f"/api/llm-proxy/{token}/aidd/preview", json={"command": "python3 app.py"}).json()
        assert not r["is_error"] and "Running: http://127.0.0.1:" in r["text"] and events == []  # its own checks only
    finally:
        proxy.close_access(token)
    token = proxy.open_access(proxy.RunAccess(user_id=1, run_id=1, models={}, default_provider="groq", workspace=copy,
                                              emit=emit, chat_id=5))
    try:
        r = api.post(f"/api/llm-proxy/{token}/aidd/preview", json={"command": "python3 app.py", "title": "API"}).json()
        assert "The user has a link" in r["text"]
        assert events == [("lead", {"type": "preview", "title": "API", "path": "/", "command": "python3 app.py"})]
        r = api.post(f"/api/llm-proxy/{token}/aidd/sendfile", json={"path": "page.html"}).json()
        assert events[-1][1]["type"] == "attachment"
    finally:
        proxy.close_access(token)


async def _fake_start(workspace, command, *, cwd=".", path="/", chat_id=None, user_id=None, title="", wait=None):
    return pv.Preview(key=pv.key_for(workspace, chat_id), workspace=Path(workspace), command=command, cwd=cwd,
                      path=path, port=4567, proc=None, chat_id=chat_id, title=title or command)


def test_the_mcp_server_offers_preview_and_screenshots_of_a_running_service():
    from app.engine import mcp_server

    tools = {t["name"]: t for t in mcp_server.TOOLS}
    assert {"SendFile", "Screenshot", "WebSearch", "Preview"} <= set(tools)
    assert "url" in tools["Screenshot"]["inputSchema"]["properties"]
    assert "$PORT" in tools["Preview"]["description"]


def test_a_restarted_execution_does_not_build_merged_parts_again(api):
    chat_id = api.post("/api/chats", json={"prompt": "Сделай два модуля", "mode": "super"}).json()["id"]
    _idle(api, chat_id)
    api.post(f"/api/chats/{chat_id}/super/approve", json={})
    chat = _idle(api, chat_id)
    run_id = chat["turns"][1]["id"]
    state = super_agent.load_state(run_id)
    assert {p: v["status"] for p, v in state["parts"].items()} == {"A": "merged", "B": "merged"}
    assert state["final"]["verdict"] == "pass" and state["synced"]
    built = len([c for c in Fake.calls if c["kind"].startswith("EXECUTOR")])

    from app.agents import department as dept

    async def restart():
        dept.start(run_id, resume=True)

    import anyio  # noqa: F401  (the app's loop runs the turn)

    api.portal.call(restart)
    chat = _idle(api, chat_id)
    assert chat["turns"][1]["status"] == "done"
    assert len([c for c in Fake.calls if c["kind"].startswith("EXECUTOR")]) == built  # nothing was built again
    assert [c["kind"] for c in Fake.calls][-1] == "FINISH"  # only the report is written again


# ------------------------------------------------------------------ a step the model API cut off (2026-12-05)

class _St:
    def __init__(self):
        self.events, self.stopped = [], False

    async def alive(self):
        return not self.stopped

    async def event(self, agent_id, data):
        self.events.append(data)


def _ctx(tmp_path):
    import asyncio as aio

    return super_agent.Ctx(st=_St(), chat=None, team=None, use_cc=True, state={}, run_id=1, sem=aio.Semaphore(1),
                           deadline=time.monotonic() + 3600)


def test_a_step_cut_off_by_the_model_api_runs_again(tmp_path, monkeypatch):
    import asyncio as aio

    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "SUPER_STEP_RETRY_SECONDS", 0.01)
    prompts = []

    async def once(ctx, **kw):
        prompts.append(kw["prompt"])
        if len(prompts) == 1:
            raise RuntimeError("Claude Code: API Error: 503 api.arena.ai не пустил запрос (arena:coding-router-preview)")
        return "built"

    monkeypatch.setattr(super_agent, "_step_once", once)
    ctx = _ctx(tmp_path)
    out = aio.run(super_agent.step(ctx, agent_id="xA1", role="Coder", spec=None, prompt="build A", ws=tmp_path,
                                   description="A: Ядро", session_key="xA1"))
    assert out == "built" and prompts[0] == "build A"
    assert prompts[1].startswith(super_agent.RETRY_NOTE) and prompts[1].endswith("build A")  # goes on, not over
    assert [e["type"] for e in ctx.st.events] == ["super_retry"] and ctx.st.events[0]["description"] == "A: Ядро"


def test_a_request_error_or_a_stop_is_not_retried(tmp_path, monkeypatch):
    import asyncio as aio

    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "SUPER_STEP_RETRY_SECONDS", 0.01)
    calls = []

    async def bad(ctx, **kw):
        calls.append(1)
        raise RuntimeError("Claude Code: API Error: 400 Нет рабочего ключа groq для m: ключей нет")

    monkeypatch.setattr(super_agent, "_step_once", bad)
    with pytest.raises(RuntimeError):
        aio.run(super_agent.step(_ctx(tmp_path), agent_id="r", role="Reviewer", spec=None, prompt="p", ws=tmp_path,
                                 description="Ревью"))
    assert calls == [1]
    assert super_agent.api_hiccup(llm.LLMError(llm.TRANSIENT, "x"))
    assert not super_agent.api_hiccup(super_agent.PlanError("API Error: 503"))
    assert super_agent.api_hiccup(RuntimeError("Claude Code: API Error: 529 Overloaded"))

    async def down(ctx, **kw):
        ctx.st.stopped = True  # the user pressed «stop» while the step waits for its retry
        raise RuntimeError("Claude Code: API Error: 502 сервис не отвечает")

    monkeypatch.setattr(super_agent, "_step_once", down)
    monkeypatch.setattr(get_settings(), "SUPER_STEP_RETRY_SECONDS", 30)
    with pytest.raises(aio.CancelledError):
        aio.run(super_agent.step(_ctx(tmp_path), agent_id="r", role="Reviewer", spec=None, prompt="p", ws=tmp_path,
                                 description="Ревью"))


def test_a_plan_is_still_approved_after_turns_in_other_modes(api):
    """Plan in «Super agent», a few single turns («сделай» - they answered «I only see the plan»), then «ок» in
    «Super agent»: the plan goes to the team, it is not planned again (chat of 2026-12-06)."""
    chat_id = api.post("/api/chats", json={"prompt": "Сделай два модуля", "mode": "super"}).json()["id"]
    plan_turn = _idle(api, chat_id)["turns"][0]
    api.post(f"/api/chats/{chat_id}/messages", json={"prompt": "что в плане?", "mode": "single"})
    _idle(api, chat_id)
    planned = len([c for c in Fake.calls if c["kind"] == "PLANNING"])
    r = api.post(f"/api/chats/{chat_id}/messages", json={"prompt": "ок", "mode": "super"})
    assert r.status_code == 201, r.text
    chat = _idle(api, chat_id)
    t3 = chat["turns"][2]
    assert t3["phase"] == "execute" and t3["status"] == "done", t3
    assert len([c for c in Fake.calls if c["kind"] == "PLANNING"]) == planned  # not planned again
    r = api.post(f"/api/chats/{chat_id}/super/approve", json={"run_id": plan_turn["id"]})
    assert r.status_code == 409  # approved once: the team turn came after it
