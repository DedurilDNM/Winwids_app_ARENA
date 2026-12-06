"""«Super agent»: a big task done by a team of agents on its own, after the user approved the plan.

Turn 1, phase «plan»: the lead (the strongest model) studies the request and the project and answers with
a plan: 1-4 parts with acceptance criteria that can be checked, the skills each part needs (picked from
the user's library by name; nothing is installed), which parts are hard, how the whole is tested and how
the user will try it. The chat shows the plan with «Утвердить»; any other message revises it.

Turn 2, phase «execute» (after «Утвердить»), with no questions to the user:
1. parts go in waves (a part that depends on another starts after it is merged); up to SUPER_PARALLEL
   agents work at once, each executor in its own sandbox - a copy of the project (app/agents/sandbox.py);
2. every part ships tests that pass; a reviewer checks it against its criteria and sends it back with
   concrete issues, at most SUPER_REVIEW_ROUNDS times;
3. a hard part is built twice, on two different strong models; a judge compares both and picks one;
4. the parts are merged (a conflict goes to the integrator); a final review checks the whole against
   every criterion and the plan's integration criteria, fixes go back to an executor;
5. the result goes into the chat's folder; the lead starts the preview (a live service or a page) and
   writes a short report.
The state is kept in DATA_DIR/super/run-<id>.json: after a server restart the turn goes on where it
stopped (merged parts are not built again, an executor continues its own conversation).

Phase «continue» («продолжай» / «Продолжить» after a turn that failed, was stopped or left parts unbuilt):
a new turn takes over that turn's state and copies and goes on from where it stopped - merged parts stay,
failed or unfinished parts are built again (in their own copy when it is still there), nothing is replanned.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from app.agents import sandbox as sbx
from app.agents.providers import PROVIDERS
from app.agents.runtime import AgentSpec
from app.agents.skills import all_skills
from app.config import DATA_DIR, get_settings

logger = logging.getLogger(__name__)

READ_ONLY = ["Write", "Edit", "MultiEdit", "NotebookEdit"]
NATIVE_READ = ["Read", "Glob", "Grep", "Bash", "WebSearch", "WebFetch", "TodoWrite", "Skill"]
NATIVE_BUILD = ["Read", "Write", "Edit", "Glob", "Grep", "Bash", "WebSearch", "WebFetch", "TodoWrite", "Skill",
                "SendFile", "Screenshot", "Preview"]
APPROVE_WORDS = re.compile(r"^\s*(ок|окей|ok|okay|да|го|go|поехали|запускай|запускаем|утверждаю|утвердить|"
                           r"approve|approved|согласен|делай|старт|start|lgtm)[\s.!👍✅]*$", re.I)
CONTINUE_WORDS = re.compile(r"^\s*(продолж\w*|дальше|давай дальше|давай|ещё раз|еще раз|повтори\w*|попробуй ещё|"
                            r"попробуй еще|доделай|доделывай|continue|resume|go on|carry on|retry|keep going)\b", re.I)
PREVIEW_KINDS = ("service", "static", "none")


class PlanError(RuntimeError):
    pass


def _s(name: str, default):
    return getattr(get_settings(), name, default)


# ------------------------------------------------------------------ the plan

PLAN_SHAPE = """{
  "title": "short name of the result",
  "goal": "what the user gets, 1-2 sentences",
  "deliverable": "service | prototype | library | document | other",
  "stack": "languages, frameworks, versions",
  "contracts": "shared interfaces the parts must agree on: API routes, data formats, file layout",
  "parts": [
    {"id": "A", "title": "...", "task": "what to build, precisely",
     "owns": ["folders/files this part creates or changes"],
     "criteria": ["checkable acceptance criterion (a test, a command, visible behaviour)", "..."],
     "tests": "the command that runs this part's tests",
     "skills": ["exact skill names from the list, only the needed ones"],
     "hard": false, "depends_on": []}
  ],
  "integration_criteria": ["how the whole is checked once the parts are merged"],
  "tests": "the command that runs all tests",
  "preview": {"kind": "service | static | none", "how": "e.g. «uvicorn app.main:app --port $PORT» or «web/index.html»"},
  "new_skills": [{"name": "...", "why": "...", "source": "where it could come from"}],
  "assumptions": ["decisions you made instead of asking"],
  "questions": ["only if a decision would change the result; at most 3"],
  "risks": ["..."]
}"""

PLAN_PROMPT = """SUPER AGENT - PLANNING. You lead a team of AI agents that will build this task on their own once the
user approves your plan. After the approval nobody asks the user anything, so settle open points now: make
sensible decisions (list them in assumptions) or ask at most 3 short questions (questions) only when an
answer would change the result.

Study the request and the project folder first (read the code that is there; search the web with
mcp__aidd__WebSearch / WebSearch for current versions and APIs when it matters). Do not change files now.

Plan for top quality:
- Split the work into 1-{max_parts} parts that separate agents can build at the same time, each in its own
  copy of the project. Parts own different files/folders (owns); write the shared contracts (API routes,
  data formats, file layout) into the plan so the parts fit together. A part that needs another part's
  result lists it in depends_on and starts after that part is merged. A small task is one part.
- Every part gets concrete acceptance criteria that can be checked (a test, a command, visible behaviour),
  no vague words, and ships automated tests (tests: the command).
- "hard": true only for a risky or decisive part (core algorithm, tricky integration): it is built twice
  on different models and a judge picks the better one. It costs double.
- skills: for each part only the skills it really needs, by exact name from the list below, or none. Never
  name a skill that is not in the list; if a missing skill would clearly help, put it in new_skills (the
  user decides; nothing is installed automatically).
- preview: how the user will try the result: "service" (a command that runs it on $PORT; pages use
  relative URLs), "static" (an HTML page) or "none" (a library, a document).

Skills in the user's library:
{skills}

Answer in the user's language: first a short summary of the plan for the user (5-10 lines, no JSON there),
then ONE ```json block exactly in this shape:
{shape}"""

REVISE_PROMPT = """SUPER AGENT - PLANNING. The user answered your plan:

{text}

Revise the plan accordingly (or answer their questions inside it). Answer again with the short summary and
the complete ```json plan block in the same shape."""

RETRY_PLAN = ("Your answer has no valid ```json plan block. Answer again: the short summary, then the complete "
              "plan as ONE ```json block in the shape given before.")


def extract_json(text: str) -> dict | None:
    """The last JSON object of an answer: a ```json block, else the last {...} that parses."""
    for block in reversed(re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text or "", re.S)):
        try:
            data = json.loads(block)
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    text = text or ""
    end = text.rfind("}")
    start = text.find("{")
    while start != -1 and end > start:
        try:
            data = json.loads(text[start:end + 1])
            if isinstance(data, dict):
                return data
        except ValueError:
            pass
        start = text.find("{", start + 1)
    return None


def strip_json(text: str) -> str:
    """The answer without its JSON block (what the user reads)."""
    out = re.sub(r"```(?:json)?\s*\{.*?\}\s*```", "", text or "", flags=re.S).strip()
    return out or (text or "").strip()


def _strs(value, limit: int = 20, size: int = 600) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    return [" ".join(str(x).split())[:size] for x in value if str(x).strip()][:limit]


def _str(value, size: int = 2000) -> str:
    return str(value or "").strip()[:size]


def normalize_plan(raw: dict, skill_names: set[str], max_parts: int | None = None) -> dict:
    """A plan the pipeline can trust: known fields only, ids unique, skills from the library only,
    dependencies on known parts without cycles."""
    max_parts = int(max_parts or _s("SUPER_MAX_PARTS", 4))
    parts_in = raw.get("parts") if isinstance(raw.get("parts"), list) else []
    parts: list[dict] = []
    seen: set[str] = set()
    for i, p in enumerate(x for x in parts_in if isinstance(x, dict)):
        if len(parts) >= max_parts:
            break
        pid = re.sub(r"[^A-Za-z0-9]", "", str(p.get("id") or ""))[:4].upper() or chr(65 + i)
        while pid in seen:
            pid = chr(65 + len(seen) + i % 26)
        seen.add(pid)
        criteria = _strs(p.get("criteria"), 12)
        task = _str(p.get("task"), 6000)
        if not task and not criteria:
            continue
        parts.append({"id": pid, "title": _str(p.get("title"), 120) or f"Part {pid}", "task": task,
                      "owns": _strs(p.get("owns"), 20, 200), "criteria": criteria or ["The part works as described and its tests pass"],
                      "tests": _str(p.get("tests"), 400),
                      "skills": [s for s in _strs(p.get("skills"), 10, 80) if s in skill_names],
                      "hard": bool(p.get("hard")), "depends_on": _strs(p.get("depends_on"), 4, 8)})
    if not parts:
        raise PlanError("the plan has no parts")
    ids = {p["id"] for p in parts}
    for p in parts:
        p["depends_on"] = [d.upper() for d in p["depends_on"] if d.upper() in ids and d.upper() != p["id"]]
    preview = raw.get("preview") if isinstance(raw.get("preview"), dict) else {}
    kind = str(preview.get("kind") or "none").lower()
    plan = {"title": _str(raw.get("title"), 120) or "Задача", "goal": _str(raw.get("goal"), 1000),
            "deliverable": _str(raw.get("deliverable"), 40), "stack": _str(raw.get("stack"), 400),
            "contracts": _str(raw.get("contracts"), 6000), "parts": parts,
            "integration_criteria": _strs(raw.get("integration_criteria"), 12),
            "tests": _str(raw.get("tests"), 400),
            "preview": {"kind": kind if kind in PREVIEW_KINDS else "none", "how": _str(preview.get("how"), 400)},
            "new_skills": [{"name": _str(x.get("name"), 80), "why": _str(x.get("why"), 300),
                            "source": _str(x.get("source"), 300)}
                           for x in (raw.get("new_skills") or []) if isinstance(x, dict) and x.get("name")][:5],
            "assumptions": _strs(raw.get("assumptions"), 12), "questions": _strs(raw.get("questions"), 3),
            "risks": _strs(raw.get("risks"), 8)}
    plan["waves"] = waves(parts)
    return plan


def waves(parts: list[dict]) -> list[list[str]]:
    """Parts in the order they can be built: each wave depends only on earlier waves (a cycle is cut)."""
    left = {p["id"]: set(p["depends_on"]) for p in parts}
    order = [p["id"] for p in parts]
    out: list[list[str]] = []
    done: set[str] = set()
    while left:
        ready = [i for i in order if i in left and left[i] <= done]
        if not ready:  # a cycle: the rest goes together
            ready = [i for i in order if i in left]
        out.append(ready)
        for i in ready:
            left.pop(i)
            done.add(i)
    return out


def skills_listing(user_id: int) -> tuple[str, set[str]]:
    items = all_skills(user_id)
    if not items:
        return "(none)", set()
    return "\n".join(f"- {s.name}: {s.description[:240]}" for s in items), {s.name for s in items}


def is_approval(text: str) -> bool:
    return bool(APPROVE_WORDS.match((text or "").strip()[:40]))


def is_continue(text: str) -> bool:
    """«продолжай», «давай дальше», «continue» (a short message), or a plain «ок» / «go»."""
    text = (text or "").strip()
    return is_approval(text) or (len(text) <= 80 and bool(CONTINUE_WORDS.match(text)))


def plan_text(plan: dict) -> str:
    """The plan as text for the prompts of the team."""
    lines = [f"Goal: {plan['goal']}" if plan.get("goal") else "", f"Stack: {plan['stack']}" if plan.get("stack") else ""]
    if plan.get("contracts"):
        lines.append(f"Shared contracts:\n{plan['contracts']}")
    for p in plan["parts"]:
        lines.append(f"Part {p['id']} - {p['title']}" + (f" (owns: {', '.join(p['owns'])})" if p["owns"] else "")
                     + (f" [after {', '.join(p['depends_on'])}]" if p["depends_on"] else ""))
    if plan.get("integration_criteria"):
        lines.append("Integration criteria:\n" + "\n".join(f"- {c}" for c in plan["integration_criteria"]))
    if plan.get("assumptions"):
        lines.append("Decisions made:\n" + "\n".join(f"- {c}" for c in plan["assumptions"]))
    return "\n".join(x for x in lines if x)


# ------------------------------------------------------------------ the team

@dataclass
class Team:
    lead: AgentSpec  # plans, reviews, judges, merges, reports
    builder: AgentSpec  # executors
    alt: AgentSpec | None = None  # the second candidate of a hard part (another strong model)

    def public(self) -> dict:
        def name(sp):
            return f"{sp.provider}:{sp.model}" if sp else None

        return {"lead": name(self.lead), "builder": name(self.builder), "alt": name(self.alt)}


MIN_REQUEST_CAP = 32_000  # a team step is a big request: providers capped below it (Groq free tier) are not picked


def small_cap(provider: str) -> bool:
    from app.engine import proxy

    cap = proxy.token_cap(provider)
    return cap is not None and cap < MIN_REQUEST_CAP


def pick_team(specs: dict[str, AgentSpec], lead: AgentSpec, usable=None) -> Team:
    """The strongest model leads and builds (quality first); the second candidate of a hard part runs on
    the strongest other model the user set up for a role (its own vendor's view of the task) - one whose
    provider takes a team-sized request (not Groq's free tier) and, when `usable(provider, model)` says so,
    has a key that is not in limit."""
    from app.agents import model_picker

    builder = dataclasses.replace(lead, role="Coder", fallbacks=list(lead.fallbacks))
    coder = specs.get("Coder")
    if coder is not None:
        builder.tools, builder.instructions = list(coder.tools), coder.instructions
    seen = {(lead.provider, lead.model)}
    options = []
    for sp in specs.values():
        for opt in [{"provider": sp.provider, "model": sp.model}] + list(sp.fallbacks or []):
            key = (opt.get("provider"), opt.get("model"))
            if key in seen or not key[1] or key[0] not in PROVIDERS:
                continue
            seen.add(key)
            if small_cap(key[0]) or (usable is not None and not usable(*key)):
                continue
            options.append((model_picker.score(key[1]) or 0, key, sp))
    alt = None
    if options:
        _, (provider, model), base = max(options, key=lambda x: x[0])
        alt = dataclasses.replace(builder, provider=provider, model=model, fallbacks=[])
    return Team(lead=lead, builder=builder, alt=alt)


async def make_team(st, lead: AgentSpec) -> Team:
    """pick_team with the keys as they are now: a model whose provider has every key in limit (or
    rejected) is not taken for the second candidate."""
    from app.agents.keypool import key_pool

    free: dict[tuple, bool] = {}
    for sp in st.specs.values():
        for opt in [{"provider": sp.provider, "model": sp.model}] + list(sp.fallbacks or []):
            key = (opt.get("provider"), opt.get("model"))
            if key[0] in PROVIDERS and key[1] and key not in free:
                try:
                    free[key] = await key_pool.has_available(st.user_id, key[0], key[1])
                except Exception:  # noqa: BLE001 - unknown: let the proxy decide later
                    free[key] = True
    return pick_team(st.specs, lead, usable=lambda provider, model: free.get((provider, model), True))


# ------------------------------------------------------------------ state kept across restarts

def state_file(run_id: int) -> Path:
    return DATA_DIR / "super" / f"run-{int(run_id)}.json"


def load_state(run_id: int) -> dict:
    try:
        return json.loads(state_file(run_id).read_text())
    except (OSError, ValueError):
        return {}


def save_state(run_id: int, state: dict) -> None:
    f = state_file(run_id)
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False))
    tmp.replace(f)


def unfinished_parts(state: dict) -> list[str]:
    plan = state.get("plan") or {}
    parts = state.get("parts") or {}
    return [p["id"] for p in plan.get("parts") or [] if (parts.get(p["id"]) or {}).get("status") != "merged"]


def can_continue(status: str, state: dict) -> bool:
    """A team turn the user can tell to go on: it failed or was stopped, or it ended with parts not built."""
    if status in ("failed", "stopped"):
        return True
    return status == "done" and bool(state.get("plan")) and bool(unfinished_parts(state))


async def continuable(db, chat_id: int | None, before: int | None = None):
    """The chat's last team turn (phase execute / continue), when it can go on; plans in between do not
    matter («продолжай» after a new plan still means the stopped work). None otherwise."""
    from sqlalchemy import select

    from app.models import AgentRun

    if not chat_id:
        return None
    q = select(AgentRun).where(AgentRun.chat_id == chat_id, AgentRun.mode == "super",
                               AgentRun.phase.in_(("execute", "continue")))
    if before is not None:
        q = q.where(AgentRun.id < before)
    run = (await db.execute(q.order_by(AgentRun.id.desc()).limit(1))).scalar()
    if run is None or run.status not in ("failed", "stopped", "done"):
        return None
    return run if can_continue(run.status, load_state(run.id)) else None


def continue_state(prev_id: int, chat_id: int | None) -> dict:
    """The state of a stopped team turn, made ready for the turn that goes on with it: merged parts stay,
    the others are built again (an executor whose copy is still there continues in it), the final
    review, sync and report run again when anything is rebuilt. The copies stay where they are."""
    state = load_state(prev_id)
    if not state.get("plan"):
        return {}
    root_run = int(state.get("root_run") or prev_id)
    root = sbx.runs_root(chat_id, root_run)
    main_alive = (root / "main" / ".git" / "HEAD").exists()
    parts = state.setdefault("parts", {})
    ids = [p["id"] for p in state["plan"]["parts"]]
    redo = [pid for pid in ids if (parts.get(pid) or {}).get("status") != "merged"]
    if not main_alive:  # the main copy is gone (the turn had finished, or the copies were cleaned up)
        for k in [k for k in state if k == "base" or re.fullmatch(r"wave\d+", k)]:
            state.pop(k)
        if not state.get("synced"):  # merged work lived only in that copy: build it again
            redo = ids
    cands = state.setdefault("cands", {})
    sessions = state.setdefault("sessions", {})
    judged = state.setdefault("judged", {})
    for pid in redo:
        parts.pop(pid, None)
        if pid in judged and not (root / f"part-{pid}{judged[pid]}" / ".git" / "HEAD").exists():
            judged.pop(pid)
        for n in (1, 2):
            key = f"{pid}{n}"
            # a new conversation: the old one may have been cut mid-write (a full disk); the copy keeps the work
            sessions.pop(f"x{key}", None)
            if key in cands and not (root / f"part-{key}" / ".git" / "HEAD").exists():
                cands.pop(key)  # its copy is gone: a fresh start, not «continue where you stopped»
    sessions.pop("fix", None)
    if redo:
        for k in ("final", "reported"):
            state.pop(k, None)
        if state.pop("synced", None) is not None or state.get("shown"):
            state.pop("shown", None)
            state["merged_files"] = []  # shown in the chat already
            state.pop("files", None)
    for k in ("carried", "over_time"):
        state.pop(k, None)
    state.update(root_run=root_run, continued_from=int(prev_id), started=time.time())  # a fresh time limit
    return state


# ------------------------------------------------------------------ running one agent

@dataclass
class Ctx:
    st: object  # department.RunState
    chat: object | None
    team: Team
    use_cc: bool
    state: dict
    run_id: int
    sem: asyncio.Semaphore
    deadline: float
    files: list = field(default_factory=list)  # files the executors showed: shown after the merge

    def over_time(self) -> bool:
        return time.monotonic() > self.deadline

    def save(self) -> None:
        save_state(self.run_id, self.state)

    async def event(self, data: dict) -> None:
        await self.st.event("lead", data)


TEAM_NOTE = """You are part of AIDD's «Super agent» team working on a task the user approved; the user is away and
is not asked anything until the end: decide yourself and note the decision in your report. Search the web
(mcp__aidd__WebSearch) for current docs and versions when unsure. Answer in the user's language."""


# a step that died on the model API (a firewall turned the requests away, the service is down, every key is
# limited) runs again after a pause: the user is away for hours and one bad stretch must not fail a part.
# Not retried: a request the provider rejects as such, a missing key, a full disk, a stop.
_API_HICCUP = re.compile(r"API Error: (?:408|409|429|5\d\d)\b|overloaded|Connection error|ECONNRESET|socket hang up|"
                         r"Request timed out|не пустил запрос|сервис не отвечает|did not answer", re.I)
RETRY_NOTE = ("Your previous attempt at this step was cut off by a failure of the model API, not by your work. "
              "The folder keeps what you did: check its state first (files, git status/diff) and continue from "
              "where you stopped; do not start over.\n\n")


def api_hiccup(exc: BaseException) -> bool:
    """Did the step fail because the model API was out for a while (worth a retry later)?"""
    from app.agents.llm import RATE_LIMITED, TRANSIENT, LLMError

    if isinstance(exc, LLMError):
        return exc.outcome in (TRANSIENT, RATE_LIMITED)
    return isinstance(exc, RuntimeError) and not isinstance(exc, PlanError) and bool(_API_HICCUP.search(str(exc)))


async def step(ctx: Ctx, *, agent_id: str, role: str, spec: AgentSpec, prompt: str, ws: Path, description: str,
               session_key: str | None = None, skills: list[str] | None = None, read_only: bool = False,
               defer: list | None = None, chat=None, history: list[dict] | None = None) -> str:
    """One agent's turn in a folder: Claude Code (its own conversation, continued under session_key) or
    the built-in agents. At most SUPER_PARALLEL run at once. A step the model API cut off runs again after
    a pause (SUPER_STEP_RETRIES times, SUPER_STEP_RETRY_SECONDS, longer each time)."""
    tries = max(0, int(_s("SUPER_STEP_RETRIES", 2)))
    pause = float(_s("SUPER_STEP_RETRY_SECONDS", 120))
    for attempt in range(tries + 1):
        try:
            return await _step_once(ctx, agent_id=agent_id, role=role, spec=spec,
                                    prompt=(RETRY_NOTE + prompt) if attempt and session_key else prompt, ws=ws,
                                    description=description, session_key=session_key, skills=skills,
                                    read_only=read_only, defer=defer, chat=chat, history=history)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if attempt >= tries or not api_hiccup(exc) or ctx.over_time():
                raise
            wait = pause * (attempt + 1)
            logger.warning("Super run %s: step %s (%s) failed on the model API, again in %.0fs: %s",
                           ctx.run_id, agent_id, description, wait, str(exc)[:300])
            await ctx.event({"type": "super_retry", "agent": agent_id, "description": description,
                             "attempt": attempt + 1, "in": int(wait), "error": str(exc)[:300]})
            until = time.monotonic() + wait
            while time.monotonic() < until:
                if not await ctx.st.alive():
                    raise asyncio.CancelledError("stopped") from exc
                await asyncio.sleep(min(5.0, max(0.0, until - time.monotonic())))
    raise RuntimeError("unreachable")  # pragma: no cover


async def _step_once(ctx: Ctx, *, agent_id: str, role: str, spec: AgentSpec, prompt: str, ws: Path, description: str,
                     session_key: str | None = None, skills: list[str] | None = None, read_only: bool = False,
                     defer: list | None = None, chat=None, history: list[dict] | None = None) -> str:
    from app.agents import department

    note = TEAM_NOTE if agent_id != "lead" else ""
    async with ctx.sem:
        from app.services import disk

        await disk.guard_async(ctx.run_id)
        if ctx.use_cc:
            from app.engine import claude_code

            session = None
            if session_key:  # known before the start: a restart mid-step continues the same conversation
                sessions = ctx.state.setdefault("sessions", {})
                session = sessions.setdefault(session_key, str(uuid.uuid4()))
                ctx.save()
            return await claude_code.run_turn(
                ctx.st, role, spec, prompt, mode="single", chat=chat, history=history, workspace=ws, agent_id=agent_id,
                parent=None if agent_id == "lead" else "lead", description=description, session=session,
                skills=skills or [], disallowed=READ_ONLY if read_only else None, extra_prompt=note,
                defer_files=defer, max_minutes=float(_s("SUPER_STEP_MINUTES", 180)))
        agent = dataclasses.replace(spec, role=role, tools=list(NATIVE_READ if read_only else NATIVE_BUILD),
                                    skills=list(skills or []), max_turns=max(spec.max_turns, 120),
                                    instructions=(spec.instructions + "\n\n" + note).strip())
        own = Path(ws).resolve() == Path(ctx.st.workspace).resolve()
        sub = department.RunState(ctx.st.run_id, ctx.st.user_id, Path(ws), ctx.st.specs, asyncio.Semaphore(1),
                                  counters=ctx.st.counters, children=ctx.st.children,
                                  chat_id=getattr(ctx.st, "chat_id", None) if own else None)
        if defer is not None:
            sub = _Deferring(sub, defer)
        return await department._run_node(sub, role, prompt, agent_id, None if agent_id == "lead" else "lead", 99,
                                          description, spec=agent, history=history)


class _Deferring:
    """A RunState whose «file shown» events wait until the executor's work is merged."""

    def __init__(self, st, defer: list):
        self._st, self._defer = st, defer

    def __getattr__(self, name):
        return getattr(self._st, name)

    async def event(self, agent_id: str, data: dict) -> None:
        if data.get("type") == "attachment":
            if data.get("path") not in [f.get("path") for f in self._defer]:
                self._defer.append({k: v for k, v in data.items() if k != "type"} | {"type": "attachment"})
            return
        await self._st.event(agent_id, data)


# ------------------------------------------------------------------ phase 1: the plan

async def plan_turn(st, role: str, lead: AgentSpec, prompt: str, *, chat, use_cc: bool,
                    history: list[dict] | None, previous: dict | None) -> str:
    """The lead's plan: shown as a card with «Утвердить» (event super_plan); returns the text for the user.
    previous: the plan the user answered (the lead revises it)."""
    listing, names = skills_listing(st.user_id)
    revising = previous is not None
    ask = (REVISE_PROMPT.format(text=prompt) if revising else
           f"{prompt}\n\n---\n\n" + PLAN_PROMPT.format(max_parts=int(_s("SUPER_MAX_PARTS", 4)), skills=listing,
                                                     shape=PLAN_SHAPE))
    ctx = Ctx(st=st, chat=chat, team=Team(lead=lead, builder=lead), use_cc=use_cc, state={}, run_id=st.run_id,
              sem=asyncio.Semaphore(1), deadline=time.monotonic() + 3600)
    ws = Path(st.workspace)
    text = await step(ctx, agent_id="lead", role=role, spec=lead, prompt=ask, ws=ws, description="Super agent · план",
                      read_only=True, chat=chat, history=history)
    raw = extract_json(text)
    if raw is None:
        retry_history = None if use_cc else (history or []) + [
            {"role": "user", "content": ask}, {"role": "assistant", "content": [{"type": "text", "text": text}]}]
        text = await step(ctx, agent_id="lead", role=role, spec=lead, prompt=RETRY_PLAN, ws=ws,
                          description="Super agent · план", read_only=True, chat=chat, history=retry_history)
        raw = extract_json(text)
    if raw is None:
        raise PlanError("the lead answered without a plan; send the task again or switch the model")
    plan = normalize_plan(raw, names)
    # what the team will work from: the user's own words (a revision adds to them)
    plan["request"] = (f"{previous.get('request', '')}\n\nThe user then added: {prompt}" if revising
                       else prompt)[-12000:]
    await st.event("lead", {"type": "super_plan", "plan": plan})
    return strip_json(text)


# ------------------------------------------------------------------ phase 2: building

def _rel_part(plan: dict, pid: str) -> dict:
    return next(p for p in plan["parts"] if p["id"] == pid)


def executor_prompt(plan: dict, part: dict, request: str, candidate: int, alt_approach: bool) -> str:
    crit = "\n".join(f"{i}. {c}" for i, c in enumerate(part["criteria"], 1))
    approach = ("\nAnother agent builds the same part in parallel; the better result is taken. Take your own, "
                "careful approach; quality wins, not speed.\n") if candidate > 1 or alt_approach else ""
    return f"""SUPER AGENT - EXECUTOR of part {part['id']}: {part['title']}

The user's request:
{request[:6000]}

The approved plan (other parts are built by other agents at the same time, each in its own copy):
{plan_text(plan)}

YOUR PART {part['id']} - {part['title']}:
{part['task']}
{('Files/folders you own: ' + ', '.join(part['owns'])) if part['owns'] else ''}
Do not build other parts. When you need something of another part, follow the shared contracts of the
plan; stub only inside your own files.
{approach}
Acceptance criteria - your part is done only when each one is met and you have shown it:
{crit}

Rules:
- This folder is your own copy of the project and a git repository: your work is taken as the diff
  against its first commit. Commits are fine; do not rewrite history (no reset/rebase/amend).
- Write automated tests for your part{(' (' + part['tests'] + ')') if part['tests'] else ''} and run them until they pass.
- For pages: look at them with Screenshot. For a service: you can run it with mcp__aidd__Preview and look
  at it (Screenshot with its url) - it is only for your own checks here.
- Finish with this report (in the user's language):
## Report {part['id']}
- Done: what you built (files)
- Tests: the command -> the result
- Criteria: 1 ✓/✗ ... (one line each, with the evidence)
- Decisions and limits: ..."""


def review_prompt(plan: dict, part: dict, base: str, report: str) -> str:
    crit = "\n".join(f"{i}. {c}" for i, c in enumerate(part["criteria"], 1))
    return f"""SUPER AGENT - REVIEWER of part {part['id']}: {part['title']}

The plan for context:
{plan_text(plan)}

The part's task:
{part['task']}

Acceptance criteria:
{crit}

The executor's report:
{report[-5000:]}

Check the work yourself, do not trust the report: read the changes (git diff {base[:12]}), run the tests
({part['tests'] or 'find and run them'}) and whatever else proves a criterion (run the code, call the API,
Screenshot a page). Be strict: a criterion is met only with evidence; missing or failing tests, a stub where
real code is needed, a security hole or a broken contract with other parts are issues. Do not change files.

Answer with ONE ```json block:
{{"verdict": "pass" | "rework",
  "criteria": [{{"n": 1, "ok": true, "evidence": "what you ran or saw"}}],
  "tests": "command -> result",
  "issues": [{{"severity": "high | medium | low", "where": "file:line", "problem": "...", "fix": "what to do"}}]}}
"pass" only when every criterion is met and no issue is high."""


def rework_prompt(part: dict, review: dict, extra: str = "") -> str:
    issues = "\n".join(f"- [{i.get('severity', '?')}] {i.get('where', '')} {i.get('problem', '')} -> {i.get('fix', '')}"
                       for i in review.get("issues") or [])
    failed = "\n".join(f"- criterion {c.get('n')}: {c.get('evidence', '')}" for c in review.get("criteria") or []
                       if not c.get("ok"))
    return f"""SUPER AGENT - REWORK of part {part['id']}. The reviewer sent your part back.

Criteria not met:
{failed or '(see issues)'}

Issues:
{issues or '(none listed)'}
{('Also take this from the other candidate: ' + extra) if extra else ''}
Fix all of it (high first), run the tests again and finish with the same report format."""


def judge_prompt(part: dict, a_model: str, b_model: str) -> str:
    crit = "\n".join(f"{i}. {c}" for i, c in enumerate(part["criteria"], 1))
    return f"""SUPER AGENT - JUDGE of part {part['id']}: {part['title']}

Two executors built the same part independently: candidate 1 ({a_model}) and candidate 2 ({b_model}).
In this folder: c1.diff, c2.diff (their changes), c1-report.md, c2-report.md (their reports),
c1-review.json, c2-review.json (an independent review of each).

The part's task:
{part['task']}

Acceptance criteria:
{crit}

Compare them: correctness against the criteria, tests, code quality, robustness, fit with the plan. Pick the
better one to continue with. If the other has something clearly better, name it so it can be brought over.

Answer with ONE ```json block:
{{"winner": 1 | 2, "why": "two or three sentences", "take_from_other": "concrete things to port, or empty"}}"""


FINAL_PROMPT = """SUPER AGENT - FINAL REVIEW of the merged result.

The plan:
{plan}

Acceptance criteria to check now (every part's and the whole's):
{criteria}

All parts are merged in this folder (git log shows them; git diff {base} shows everything). Run all tests
({tests}), start the result the way the user will (a service: run it and call it; a page: Screenshot it),
and check every criterion with evidence. Do not change files.

Answer with ONE ```json block:
{{"verdict": "pass" | "rework",
  "criteria": [{{"n": 1, "ok": true, "evidence": "..."}}],
  "tests": "command -> result",
  "issues": [{{"severity": "high | medium | low", "where": "file:line", "problem": "...", "fix": "..."}}]}}"""

FIX_PROMPT = """SUPER AGENT - FIXES after the final review. All parts are merged in this folder; the final review
found problems:

{issues}

Fix them in the merged code (keep the parts' contracts), run all tests ({tests}) until they pass and finish
with a short report: what you changed, the test result."""

MERGE_PROMPT = """SUPER AGENT - MERGE. Part {pid} ({title}) did not merge cleanly into the project that already
holds the other parts. Files with conflicts:
{files}

They hold git conflict markers (<<<<<<< ... >>>>>>>) or *.rej files with the hunks that did not apply.
Resolve every conflict keeping the intent of both sides (part {pid}: {task}), remove all markers and *.rej
files, run the tests ({tests}) and answer with a short note of what you did."""

FINISH_PROMPT = """SUPER AGENT - FINISH. The team has built the approved plan «{title}»; the result is merged into
this project folder.

Parts:
{parts}

Final check: {verdict}
{criteria}

Now:
1. {preview}
2. Answer the user with a SHORT report in their language (at most ~12 lines): what is ready, how to try
   it (the preview is in the chat), each acceptance criterion ✓/✗ in one line, what is left or limited.
   No logs, no long code."""


def _criteria_all(plan: dict) -> list[str]:
    out = []
    for p in plan["parts"]:
        out += [f"[{p['id']}] {c}" for c in p["criteria"]]
    out += [f"[целое] {c}" for c in plan.get("integration_criteria") or []]
    return out


def _verdict(text: str) -> dict:
    data = extract_json(text) or {}
    verdict = str(data.get("verdict") or "").lower()
    issues = [i for i in (data.get("issues") or []) if isinstance(i, dict)][:20]
    criteria = [c for c in (data.get("criteria") or []) if isinstance(c, dict)][:40]
    if verdict not in ("pass", "rework"):
        verdict = "rework" if any(str(i.get("severity")).lower() == "high" for i in issues) or any(
            not c.get("ok") for c in criteria) else ("pass" if data else "unknown")
    if verdict == "pass" and any(str(i.get("severity")).lower() == "high" for i in issues):
        verdict = "rework"
    return {"verdict": verdict, "issues": issues, "criteria": criteria, "tests": _str(data.get("tests"), 600),
            "raw": "" if data else (text or "")[-1500:]}


def _issue_list(review: dict, n: int = 5) -> list[dict]:
    return [{"severity": str(i.get("severity") or "")[:10], "where": _str(i.get("where"), 120),
             "problem": _str(i.get("problem"), 300)} for i in review.get("issues") or []][:n]


async def _part_event(ctx: Ctx, pid: str, status: str, **extra) -> None:
    ctx.state.setdefault("parts", {}).setdefault(pid, {})["status"] = status
    ctx.save()
    await ctx.event({"type": "super_part", "part": pid, "status": status, **extra})


async def build_candidate(ctx: Ctx, plan: dict, part: dict, cand: int, spec: AgentSpec, src: Path, base_dir: Path,
                          request: str, rounds: int, alt_approach: bool = False) -> dict:
    """One executor builds the part in its own sandbox; reviewed and sent back up to `rounds` times."""
    pid = part["id"]
    key = f"{pid}{cand}"
    box = await sbx.lease(key, base_dir / f"part-{key}", src)
    info = ctx.state.setdefault("cands", {}).setdefault(key, {})
    files: list = info.setdefault("files", [])
    label = f"{pid}: {part['title']}" + (f" · вариант {cand}" if cand > 1 or alt_approach else "")
    start_round = int(info.get("round") or 0)
    report = info.get("report") or ""
    review = info.get("review") or {}
    if info.get("built") and review.get("verdict") == "pass" and not info.get("take"):
        start_round = rounds + 1  # accepted before a restart or a stop: nothing to build or review again
    for rnd in range(start_round, rounds + 1):
        if rnd == 0 and not info.get("built"):
            prompt = executor_prompt(plan, part, request, cand, alt_approach)
            if info.get("started"):  # the server restarted while it was building: it goes on in its own copy
                from app.agents.department import RESUME_NOTE

                prompt = RESUME_NOTE + prompt
            info["started"] = True
            ctx.save()
            await _part_event(ctx, pid, "building", candidate=cand, model=spec.model)
            report = await step(ctx, agent_id=f"x{key}", role="Coder", spec=spec, prompt=prompt, ws=box.workspace,
                                description=label, session_key=f"x{key}", skills=part["skills"], defer=files)
            info.update(built=True, report=report[-6000:])
            ctx.save()
        elif rnd > 0 and info.get("reworked", 0) < rnd:
            await _part_event(ctx, pid, "rework", candidate=cand, round=rnd, issues=_issue_list(review))
            report = await step(ctx, agent_id=f"x{key}-{rnd}", role="Coder", spec=spec,
                                prompt=rework_prompt(part, review, info.pop("take", "")), ws=box.workspace,
                                description=f"{label} · доработка {rnd}", session_key=f"x{key}",
                                skills=part["skills"], defer=files)
            info.update(reworked=rnd, report=report[-6000:])
            ctx.save()
        await _part_event(ctx, pid, "review", candidate=cand, round=rnd)
        text = await step(ctx, agent_id=f"r{key}-{rnd}", role="Reviewer", spec=ctx.team.lead,
                          prompt=review_prompt(plan, part, box.base, report), ws=box.workspace,
                          description=f"Ревью {pid}" + (f" · вариант {cand}" if cand > 1 or alt_approach else "")
                          + (f" · раунд {rnd + 1}" if rnd else ""), read_only=True)
        review = _verdict(text)
        info.update(round=rnd + 1, review=review)
        ctx.save()
        await _part_event(ctx, pid, "reviewed", candidate=cand, round=rnd, verdict=review["verdict"],
                          issues=_issue_list(review))
        if review["verdict"] == "pass" or ctx.over_time():
            break
    return {"cand": cand, "box": box, "report": report, "review": review, "spec": spec, "files": files,
            "rounds": int(info.get("round") or 0)}


async def judge(ctx: Ctx, part: dict, a: dict, b: dict, base_dir: Path) -> tuple[dict, str]:
    pid = part["id"]
    folder = base_dir / f"judge-{pid}"
    folder.mkdir(parents=True, exist_ok=True)
    for c in (a, b):
        n = c["cand"]
        (folder / f"c{n}.diff").write_bytes((await asyncio.to_thread(c["box"].diff))[:600_000])
        (folder / f"c{n}-report.md").write_text(c["report"] or "(no report)")
        (folder / f"c{n}-review.json").write_text(json.dumps({k: v for k, v in c["review"].items() if k != "raw"},
                                                             ensure_ascii=False, indent=1))
    await _part_event(ctx, pid, "judging")
    text = await step(ctx, agent_id=f"j{pid}", role="Reviewer", spec=ctx.team.lead,
                      prompt=judge_prompt(part, a["spec"].model, b["spec"].model), ws=folder,
                      description=f"Судья {pid}: два варианта", read_only=True)
    data = extract_json(text) or {}
    try:
        winner = int(str(data.get("winner") or "").strip()[:1])
    except ValueError:
        winner = 0
    if winner not in (1, 2):  # no clear answer: the one the reviewers liked more
        score = lambda c: (c["review"]["verdict"] == "pass", sum(1 for x in c["review"]["criteria"] if x.get("ok")))  # noqa: E731
        winner = 1 if score(a) >= score(b) else 2
    chosen = a if winner == a["cand"] else b
    why = _str(data.get("why"), 600)
    await ctx.event({"type": "super_judge", "part": pid, "winner": winner, "model": chosen["spec"].model, "why": why})
    return chosen, _str(data.get("take_from_other"), 1500)


async def build_part(ctx: Ctx, plan: dict, pid: str, src: Path, base_dir: Path, request: str) -> dict | None:
    """The part's accepted work: {patch, report, review, files} (None when nobody could build it)."""
    part = _rel_part(plan, pid)
    rounds = int(_s("SUPER_REVIEW_ROUNDS", 2))
    team = ctx.team
    try:
        won = (ctx.state.get("judged") or {}).get(pid)
        if part["hard"] and _s("SUPER_CANDIDATES", True) and won in (1, 2) and \
                (ctx.state.get("cands", {}).get(f"{pid}{won}") or {}).get("built"):
            # judged before a restart or a stop: the winner goes on, the other variant is not built again
            spec = team.builder if won == 1 else (team.alt or team.builder)
            chosen = await build_candidate(ctx, plan, part, won, spec, src, base_dir, request, rounds, alt_approach=True)
        elif part["hard"] and _s("SUPER_CANDIDATES", True):
            alt = team.alt or team.builder
            a, b = await asyncio.gather(
                build_candidate(ctx, plan, part, 1, team.builder, src, base_dir, request, 0),
                build_candidate(ctx, plan, part, 2, alt, src, base_dir, request, 0, alt_approach=True),
                return_exceptions=True)
            good = [c for c in (a, b) if isinstance(c, dict)]
            for c in (a, b):
                if isinstance(c, asyncio.CancelledError):
                    raise c
            if not good:
                raise a if isinstance(a, BaseException) else b
            if len(good) == 2:
                chosen, take = await judge(ctx, part, good[0], good[1], base_dir)
            else:
                chosen, take = good[0], ""
            pid_key = f"{pid}{chosen['cand']}"
            ctx.state.setdefault("judged", {})[pid] = chosen["cand"]
            ctx.save()
            if take:
                ctx.state["cands"][pid_key]["take"] = take
            if chosen["review"]["verdict"] != "pass" or take:
                chosen = await build_candidate(ctx, plan, part, chosen["cand"], chosen["spec"], src, base_dir, request,
                                               rounds, alt_approach=True)
            for c in good:
                if c is not chosen and c["box"].workspace != chosen["box"].workspace:
                    await c["box"].release()
        else:
            chosen = await build_candidate(ctx, plan, part, 1, team.builder, src, base_dir, request, rounds)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("Super run %s: part %s failed: %s", ctx.run_id, pid, exc, exc_info=True)
        await _part_event(ctx, pid, "failed", error=str(exc)[:300])
        return None
    patch = await asyncio.to_thread(chosen["box"].diff)
    stat = await asyncio.to_thread(chosen["box"].stat)
    return {"patch": patch, "stat": stat, "report": chosen["report"], "review": chosen["review"],
            "files": chosen["files"], "box": chosen["box"], "model": chosen["spec"].model, "rounds": chosen["rounds"]}


async def merge_part(ctx: Ctx, plan: dict, pid: str, built: dict, main: sbx.LocalSandbox) -> bool:
    part = _rel_part(plan, pid)
    res = await asyncio.to_thread(main.apply, built["patch"])
    if res.status in ("conflict", "rejected"):
        await _part_event(ctx, pid, "merging", conflicts=res.files[:10])
        await step(ctx, agent_id=f"m{pid}", role="Integrator", spec=ctx.team.lead,
                   prompt=MERGE_PROMPT.format(pid=pid, title=part["title"], files="\n".join(f"- {f}" for f in res.files),
                                              task=part["task"][:1500], tests=plan.get("tests") or part["tests"] or "the tests"),
                   ws=main.workspace, description=f"Слияние {pid}")
        left = await asyncio.to_thread(main.markers)
        if left:
            await _part_event(ctx, pid, "failed", error="conflicts left: " + ", ".join(left[:5]))
            return False
        await asyncio.to_thread(main.resolved)
    elif res.status == "failed":
        await _part_event(ctx, pid, "failed", error=f"the patch did not apply: {res.detail[-300:]}")
        return False
    await asyncio.to_thread(main.commit, f"part {pid}: {part['title']}")
    return True


async def execute(st, role: str, lead: AgentSpec, request: str, *, chat, use_cc: bool, plan: dict,
                  history: list[dict] | None, resume: bool, continue_from: int | None = None) -> str:
    """Build the approved plan to the end; returns the short report. continue_from: the stopped team turn
    this one goes on with (its state and copies)."""
    s = get_settings()
    state = load_state(st.run_id) if resume else {}
    if not state and continue_from:
        state = continue_state(continue_from, getattr(chat, "id", None))
    state.setdefault("plan", plan)
    state.setdefault("root_run", st.run_id)
    plan = state["plan"]
    team = await make_team(st, lead)
    parallel = max(1, min(4, int(s.SUPER_PARALLEL)))
    started = state.setdefault("started", time.time())  # the time limit counts from the first start
    ctx = Ctx(st=st, chat=chat, team=team, use_cc=use_cc, state=state, run_id=st.run_id,
              sem=asyncio.Semaphore(parallel),
              deadline=time.monotonic() + 3600 * float(s.SUPER_MAX_HOURS) - (time.time() - started),
              files=state.setdefault("merged_files", []))
    ctx.save()
    chat_ws = Path(st.workspace)
    root = sbx.runs_root(getattr(chat, "id", None), int(state["root_run"]))
    continued = state.get("continued_from")
    await ctx.event({"type": "super_team", **team.public(), "parallel": parallel, "waves": plan["waves"],
                     "parts": [{"id": p["id"], "title": p["title"], "hard": p["hard"]} for p in plan["parts"]],
                     "title": plan["title"], "resumed": bool((resume or continued) and state.get("parts"))})
    if continued and not state.get("carried"):  # what the stopped turn finished, on this turn's board
        done = [p["id"] for p in plan["parts"] if (state.get("parts", {}).get(p["id"]) or {}).get("status") == "merged"]
        await ctx.event({"type": "super_phase", "phase": "continue", "done": done, "redo": unfinished_parts(state)})
        for pid in done:
            p = state["parts"][pid]
            await ctx.event({"type": "super_part", "part": pid, "status": "merged", "verdict": p.get("review"),
                             "model": p.get("model"), "carried": True})
        state["carried"] = True
        ctx.save()
    main = await sbx.lease("main", root / "main", chat_ws)
    state.setdefault("base", main.base)
    ctx.save()
    results: dict[str, dict] = {}
    for i, wave in enumerate(plan["waves"]):
        todo = [pid for pid in wave if state.get("parts", {}).get(pid, {}).get("status") not in ("merged", "failed")]
        if not todo:
            continue
        if ctx.over_time():
            for pid in todo:
                await _part_event(ctx, pid, "failed", error="time is up (SUPER_MAX_HOURS)")
            continue
        wave_key = f"wave{i}"
        if not state.get(wave_key):
            state[wave_key] = await asyncio.to_thread(main.commit, f"wave {i + 1}")
            ctx.save()
        await ctx.event({"type": "super_phase", "phase": "wave", "wave": i + 1, "of": len(plan["waves"]), "parts": todo})
        src = root / f"wave-{i + 1}"
        if not (src / ".git").exists():  # the parts of this wave start from the same snapshot
            await asyncio.to_thread(sbx.LocalSandbox.create, f"wave{i + 1}", src, main.workspace)
        built = await asyncio.gather(*[build_part(ctx, plan, pid, src, root, request) for pid in todo],
                                     return_exceptions=True)
        for pid, b in zip(todo, built):
            if isinstance(b, asyncio.CancelledError):
                raise b
            if b is None:  # build_part told the chat why
                continue
            if isinstance(b, BaseException):
                await _part_event(ctx, pid, "failed", error=str(b)[:300])
                continue
            results[pid] = b
            if await merge_part(ctx, plan, pid, b, main):
                ctx.files += b["files"]
                state.setdefault("parts", {}).setdefault(pid, {}).update(review=b["review"]["verdict"], rounds=b["rounds"], model=b["model"],
                                           report=b["report"][-3000:], stat=b["stat"][-800:])
                await _part_event(ctx, pid, "merged", verdict=b["review"]["verdict"], model=b["model"])
            await b["box"].release()
        if not s.SUPER_KEEP_COPIES:
            import shutil

            await asyncio.to_thread(shutil.rmtree, src, True)
    merged = [pid for pid, p in state.get("parts", {}).items() if p.get("status") == "merged"]
    if not merged:
        raise RuntimeError("no part could be built: see the parts above")

    final = state.get("final") or {}
    criteria = _criteria_all(plan)
    rounds = int(s.SUPER_REVIEW_ROUNDS)
    for rnd in range(int(final.get("round") or 0), rounds + 1):
        if final.get("verdict") == "pass" or ctx.over_time():
            break
        if rnd > 0 and final.get("fixed", 0) < rnd:
            await ctx.event({"type": "super_phase", "phase": "fix", "round": rnd, "issues": _issue_list(final, 8)})
            issues = "\n".join(f"- [{i.get('severity')}] {i.get('where', '')} {i.get('problem', '')} -> {i.get('fix', '')}"
                               for i in final.get("issues") or []) or final.get("raw", "")
            failed = "\n".join(f"- criterion {c.get('n')}: {c.get('evidence', '')}" for c in final.get("criteria") or []
                               if not c.get("ok"))
            await step(ctx, agent_id=f"fx{rnd}", role="Coder", spec=team.builder,
                       prompt=FIX_PROMPT.format(issues=(failed + "\n" + issues).strip(), tests=plan.get("tests") or "the tests"),
                       ws=main.workspace, description=f"Исправления после проверки · {rnd}", session_key="fix",
                       skills=sorted({x for p in plan["parts"] for x in p["skills"]}), defer=ctx.files)
            await asyncio.to_thread(main.commit, f"fixes {rnd}")
            final["fixed"] = rnd
        await ctx.event({"type": "super_phase", "phase": "final_review", "round": rnd + 1})
        text = await step(ctx, agent_id=f"fr{rnd}", role="Reviewer", spec=team.lead,
                          prompt=FINAL_PROMPT.format(plan=plan_text(plan), base=state["base"][:12],
                                                     criteria="\n".join(f"{n}. {c}" for n, c in enumerate(criteria, 1)),
                                                     tests=plan.get("tests") or "find and run them"),
                          ws=main.workspace, description="Финальная проверка" + (f" · {rnd + 1}" if rnd else ""),
                          read_only=True)
        final.update(_verdict(text), round=rnd + 1)
        state["final"] = final
        ctx.save()

    if not state.get("synced"):
        await ctx.event({"type": "super_phase", "phase": "sync"})
        moved = await asyncio.to_thread(main.sync_to, chat_ws, state["base"])
        state["synced"] = len(moved)
        state["files"] = ctx.files
        ctx.save()
    if not state.get("shown"):  # what the executors showed, now that it is in the chat's folder
        for f in state.get("files") or ctx.files:
            if f.get("path") and (chat_ws / f["path"]).is_file():
                await st.event("lead", {k: v for k, v in f.items()} | {"type": "attachment"})
        state["shown"] = True
        ctx.save()
    marks = {c.get("n"): c for c in final.get("criteria") or [] if isinstance(c.get("n"), int)}
    report_rows = [{"text": c, "ok": bool(marks.get(n, {}).get("ok")) if n in marks else None,
                    "evidence": _str(marks.get(n, {}).get("evidence"), 300)} for n, c in enumerate(criteria, 1)]
    parts_info = [{"id": p["id"], "title": p["title"], "status": state["parts"].get(p["id"], {}).get("status", "failed"),
                   "review": state["parts"].get(p["id"], {}).get("review"), "model": state["parts"].get(p["id"], {}).get("model")}
                  for p in plan["parts"]]
    if not state.get("reported"):
        await ctx.event({"type": "super_report", "verdict": final.get("verdict") or "unknown", "criteria": report_rows,
                         "parts": parts_info, "tests": final.get("tests") or "", "issues": _issue_list(final, 8),
                         "over_time": ctx.over_time()})
        state["reported"] = True
        ctx.save()

    await ctx.event({"type": "super_phase", "phase": "finish"})
    kind = plan["preview"]["kind"]
    preview = {"service": f"Start the service with mcp__aidd__Preview ({plan['preview']['how'] or 'its start command on $PORT'}), "
                          "look at it with Screenshot (the url Preview returns) and fix only what blocks it from starting.",
               "static": f"SendFile the page ({plan['preview']['how'] or 'its index.html'}) and look at it with Screenshot.",
               "none": "SendFile the main deliverable (a document, a README with how to use it)."}[kind]
    if not use_cc:
        preview = preview.replace("mcp__aidd__Preview", "Preview")
    parts_text = "\n".join(f"- {r['id']} {r['title']}: {r['status']}" + (f", review {r['review']}" if r.get("review") else "")
                           for r in parts_info)
    crit_text = "\n".join(f"{'✓' if r['ok'] else '✗' if r['ok'] is False else '?'} {r['text']}" for r in report_rows)
    text = await step(ctx, agent_id="lead", role=role, spec=team.lead,
                      prompt=FINISH_PROMPT.format(title=plan["title"], parts=parts_text, verdict=final.get("verdict", "unknown"),
                                                  criteria=crit_text, preview=preview),
                      ws=chat_ws, description="Super agent · отчёт", chat=chat, history=history)
    if not s.SUPER_KEEP_COPIES:
        import shutil

        await main.release()
        await asyncio.to_thread(shutil.rmtree, root, True)  # judges' folders and anything left
    return text


# ------------------------------------------------------------------ entry from the department

async def run(st, role: str, lead: AgentSpec, prompt: str, *, phase: str, chat, use_cc: bool,
              history: list[dict] | None, resume: bool, plan: dict | None, continue_from: int | None = None) -> str:
    """phase «plan»: plan (or revise the last plan when there is one); «execute»: carry out the plan;
    «continue»: go on with the stopped team turn continue_from (its plan, its finished parts)."""
    if phase == "continue":
        if not continue_from:
            raise PlanError("there is no stopped «Super agent» work to continue in this chat: describe the task first")
        plan = load_state(continue_from).get("plan") or plan
        if not plan:
            raise PlanError("the stopped turn left no plan to go on with: describe the task again")
        return await execute(st, role, lead, plan.get("request") or prompt, chat=chat, use_cc=use_cc, plan=plan,
                             history=history, resume=resume, continue_from=continue_from)
    if phase == "execute":
        if not plan:
            raise PlanError("there is no plan to carry out: describe the task in «Super agent» mode first")
        return await execute(st, role, lead, plan.get("request") or prompt, chat=chat, use_cc=use_cc, plan=plan,
                             history=history, resume=resume)
    return await plan_turn(st, role, lead, prompt, chat=chat, use_cc=use_cc, history=history, previous=plan)


# ------------------------------------------------------------------ another mode after the team

HANDOVER_PLAN = ("Note from AIDD: earlier in this chat the «Super agent» mode only made a plan (its answer above); "
                 "nothing of it was built. You are not that planner and nobody waits for an approval: do what the "
                 "user asks now yourself, in this project folder (if they ask to build the plan, build it).")


async def handover(db, chat_id: int | None, before: int, chat_ws: Path) -> tuple[str, bool]:
    """A turn in another mode (single, department, plan) right after «Super agent»: (a note for the agent,
    whether the last turn was a «Super agent» one). The agent must not continue the planner's conversation
    (it would keep waiting for «ок»), and a team turn that stopped half way leaves its merged parts only in
    its own copy - they are put into the chat's folder first, so the agent sees the work."""
    from sqlalchemy import select

    from app.models import AgentRun

    if not chat_id:
        return "", False
    last = (await db.execute(select(AgentRun).where(AgentRun.chat_id == chat_id, AgentRun.id < before)
                             .order_by(AgentRun.id.desc()).limit(1))).scalar()
    if last is None or last.mode != "super":
        return "", False
    team = await continuable(db, chat_id, before=before)
    if team is None:
        return (HANDOVER_PLAN if last.phase in (None, "plan") else ""), True
    state = load_state(team.id)
    plan = state.get("plan") or {}
    merged = [p["id"] for p in plan.get("parts") or [] if (state.get("parts", {}).get(p["id"]) or {}).get("status") == "merged"]
    todo = unfinished_parts(state)
    moved = 0
    if merged and not state.get("synced") and state.get("base"):
        root = sbx.runs_root(chat_id, int(state.get("root_run") or team.id))
        box = await asyncio.to_thread(sbx.LocalSandbox.open, "main", root / "main")
        if box is not None:
            try:
                moved = len(await asyncio.to_thread(box.sync_to, Path(chat_ws), state["base"]))
                state["synced"] = moved
                state["files"] = state.get("merged_files") or []
                save_state(team.id, state)
                import shutil

                # a later «продолжай» starts from the chat's folder (with this work in it), not the old copy
                await asyncio.to_thread(shutil.rmtree, root / "main", True)
                logger.info("Super run %s: %s files of the merged parts handed over to the chat's folder", team.id, moved)
            except Exception:
                logger.warning("Super run %s: the merged parts could not be handed over", team.id, exc_info=True)
    lines = [f"Note from AIDD: the «Super agent» team turn before this one ended ({team.status}) "
             f"before finishing the plan «{plan.get('title', '')}»."]
    if merged:
        lines.append(f"Parts done and merged: {', '.join(merged)}" + (" - their code is in this project folder now."
                                                                    if moved or state.get("synced") else "."))
    if todo:
        lines.append(f"Parts not built: {', '.join(todo)}.")
    lines.append("You are not the team and nobody waits for a plan approval: do what the user asks now yourself, "
                 "in this project folder. The plan:\n" + (plan_text(plan) if plan.get("parts") else "(none)"))
    return "\n".join(lines), True
