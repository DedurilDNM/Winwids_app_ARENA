"""The radar: AI news and the catalogue of API services, refreshed in the background.

One asyncio task (started in app.main's lifespan) reads the sources in app/radar/sources.py
about once an hour. It is built to cost next to nothing on a small server:

- conditional GETs (ETag / Last-Modified): a source with nothing new answers 304, no body;
- each source has its own schedule (`next_at`), with a little jitter so they never fire at
  once, and backs off when it fails (1 h, 2 h, 4 h … a day); a restart does not refetch
  what is still fresh (the schedule is saved);
- bodies are capped (MAX_BYTES), at most PARALLEL requests at a time, a 15 s timeout;
- the state is one JSON file (atomic writes); the API answer is built once per change and
  served with an ETag, so the app's polling costs a 304.

What is «new»: every item keeps `first_seen`, the moment the radar first saw it. The app
highlights what appeared after the user's last visit. The first read of a source is a
baseline: its items keep their own dates and model lists / limit pages are only remembered,
so a fresh install does not flood the feed with «new».
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import random
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

import httpx

from app.radar import parse
from app.radar.sources import SOURCES, TAGS

logger = logging.getLogger("ai_dev_department.radar")

CATALOG_FILE = Path(__file__).with_name("catalog.json")
MAX_BYTES = 6 * 1024 * 1024
PARALLEL = 4
TIMEOUT = 15.0
MAX_NEW_MODELS_PER_RUN = 8
USER_AGENT = "AIDD-Radar/1.0 (+self-hosted; hourly, conditional GET)"


def now_dt() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def load_catalog(path: Path = CATALOG_FILE) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))["services"]


_TAG_RES = [(tag, re.compile(rx, re.I)) for tag, rx in TAGS]


class Radar:
    def __init__(self, path: Path, *, sources: list[dict] | None = None, catalog: list[dict] | None = None,
                 interval_minutes: int = 60, keep_days: int = 45, max_items: int = 400,
                 client_factory: Callable[[], httpx.AsyncClient] | None = None,
                 clock: Callable[[], datetime] = now_dt):
        self.path = Path(path)
        self.sources = sources if sources is not None else SOURCES
        self.catalog = catalog if catalog is not None else load_catalog()
        self.interval = max(5, int(interval_minutes)) * 60
        self.keep_days = keep_days
        self.max_items = max_items
        self.client_factory = client_factory or self._default_client
        self.clock = clock
        self.lock = asyncio.Lock()
        self.refreshing = False
        self.last_manual = 0.0
        self.version = 0
        self._payload: tuple[int, bytes, str] | None = None
        self._alias = [(s["id"], re.compile(r"(?<!\w)(" + "|".join(re.escape(a) for a in s.get("aliases") or [s["name"]]) + r")(?!\w)", re.I))
                       for s in self.catalog]
        self.state = self._load()

    # ------------------------------------------------------------------ state

    @staticmethod
    def _default_client() -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=True, headers={"User-Agent": USER_AGENT})

    def _empty(self) -> dict:
        return {"v": 1, "refreshed_at": None, "sources": {}, "items": [], "services": {}, "models": {}}

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("v") == 1:
                base = self._empty()
                base.update(data)
                return base
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            logger.warning("Radar: %s is unreadable, starting over", self.path)
        return self._empty()

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, self.path)

    def _changed(self) -> None:
        self.version += 1
        self._payload = None

    # ------------------------------------------------------------------ schedule

    def _src(self, sid: str) -> dict:
        return self.state["sources"].setdefault(sid, {})

    def due(self, force: bool = False) -> list[dict]:
        now = self.clock()
        out = []
        for s in self.sources:
            nxt = parse_iso(self._src(s["id"]).get("next_at"))
            if force or nxt is None or nxt <= now:
                out.append(s)
        return out

    def seconds_until_next(self) -> float:
        now = self.clock()
        waits = []
        for s in self.sources:
            nxt = parse_iso(self._src(s["id"]).get("next_at"))
            waits.append(0 if nxt is None else (nxt - now).total_seconds())
        return max(60.0, min(waits or [self.interval]))

    def _schedule(self, st: dict, ok: bool) -> None:
        now = self.clock()
        if ok:
            st["fails"] = 0
            delay = self.interval + random.uniform(-0.05, 0.08) * self.interval
        else:
            st["fails"] = int(st.get("fails") or 0) + 1
            delay = min(self.interval * 2 ** (st["fails"] - 1), 24 * 3600)
        st["next_at"] = iso(now + timedelta(seconds=delay))

    async def run_forever(self, first_delay: float = 45) -> None:
        await asyncio.sleep(first_delay)
        while True:
            try:
                await self.refresh()
            except asyncio.CancelledError:
                raise
            except Exception:  # pragma: no cover - a bug must not stop the loop
                logger.exception("Radar refresh failed")
            await asyncio.sleep(self.seconds_until_next())

    # ------------------------------------------------------------------ refresh

    async def refresh(self, force: bool = False) -> int:
        """Read the due sources (all with force). Returns how many new items appeared."""
        async with self.lock:
            todo = self.due(force)
            if not todo:
                return 0
            self.refreshing = True
            self._changed()
            before = len(self.state["items"])
            sem = asyncio.Semaphore(PARALLEL)
            try:
                async with self.client_factory() as client:
                    async def one(src: dict) -> None:
                        async with sem:
                            await self._refresh_source(client, src)
                    await asyncio.gather(*(one(s) for s in todo))
                self._prune()
                self.state["refreshed_at"] = iso(self.clock())
                self._save()
            finally:
                self.refreshing = False
                self._changed()
            added = max(0, len(self.state["items"]) - before)
            logger.info("Radar: %d source(s) read, %d new item(s)", len(todo), added)
            return added

    async def _fetch(self, client: httpx.AsyncClient, src: dict, st: dict) -> bytes | None:
        """The body, or None when the source says «not modified». Raises on errors."""
        headers = {}
        if st.get("etag"):
            headers["If-None-Match"] = st["etag"]
        if st.get("last_modified"):
            headers["If-Modified-Since"] = st["last_modified"]
        async with client.stream("GET", src["url"], headers=headers) as res:
            if res.status_code == 304:
                return None
            if res.status_code >= 400:
                raise RuntimeError(f"HTTP {res.status_code}")
            chunks, size = [], 0
            async for chunk in res.aiter_bytes():
                size += len(chunk)
                if size > MAX_BYTES:
                    raise RuntimeError("too large")
                chunks.append(chunk)
            st["etag"] = res.headers.get("etag")
            st["last_modified"] = res.headers.get("last-modified")
            return b"".join(chunks)

    async def _refresh_source(self, client: httpx.AsyncClient, src: dict) -> None:
        st = self._src(src["id"])
        st["checked_at"] = iso(self.clock())
        try:
            body = await self._fetch(client, src, st)
            if body is not None:
                handler = {"feed": self._on_feed, "openrouter_models": self._on_openrouter,
                           "limits_page": self._on_limits_page}[src["kind"]]
                handler(src, st, body)
            st["error"] = None
            st["ok_at"] = st["checked_at"]
            self._schedule(st, ok=True)
        except Exception as exc:  # noqa: BLE001 - a source's failure is shown, not raised
            st["error"] = str(exc)[:200] or exc.__class__.__name__
            self._schedule(st, ok=False)
            logger.info("Radar: %s failed (%s), next try %s", src["id"], st["error"], st["next_at"])

    # ------------------------------------------------------------------ handlers

    def _services_in(self, text: str, default: str | None) -> list[str]:
        found = [sid for sid, rx in self._alias if rx.search(text)]
        if default and default not in found:
            found.insert(0, default)
        return found[:4]

    @staticmethod
    def _tags(text: str) -> list[str]:
        return [tag for tag, rx in _TAG_RES if rx.search(text)]

    def _add(self, item: dict) -> bool:
        ids = {i["id"] for i in self.state["items"]}
        if item["id"] in ids:
            return False
        self.state["items"].append(item)
        return True

    def _on_feed(self, src: dict, st: dict, body: bytes) -> None:
        entries = parse.parse_feed(body)
        match = re.compile(src["match"], re.I) if src.get("match") else None
        baseline = not st.get("seen_once")
        now = iso(self.clock())
        for e in entries[:60]:
            text = f"{e['title']} {e['summary']}"
            if match and not match.search(text):
                continue
            first_seen = (e["published"] or now) if baseline else now
            if e["published"] and e["published"] > now:
                e["published"] = now
            self._add({"id": e["id"], "kind": "news", "source": src["id"], "title": e["title"], "url": e["url"],
                       "summary": e["summary"], "published": e["published"], "first_seen": min(first_seen, now),
                       "tags": self._tags(text), "services": self._services_in(text, src.get("service"))})
        st["seen_once"] = True

    def _on_openrouter(self, src: dict, st: dict, body: bytes) -> None:
        data = json.loads(body)
        models = data.get("data") if isinstance(data, dict) else None
        if not isinstance(models, list):
            raise ValueError("unexpected model list")

        def is_free(m: dict) -> bool:
            p = m.get("pricing") or {}
            try:
                return str(m.get("id", "")).endswith(":free") or (float(p.get("prompt") or 1) == 0 and float(p.get("completion") or 1) == 0)
            except (TypeError, ValueError):
                return False

        by_id = {str(m["id"]): m for m in models if isinstance(m, dict) and m.get("id")}
        free = sorted(i for i, m in by_id.items() if is_free(m))
        mem = self.state["models"].setdefault("openrouter", {})
        known = set(mem.get("ids") or [])
        old_free = set(mem.get("free_ids") or [])
        now = iso(self.clock())
        if known:
            new_ids = [i for i in by_id if i not in known]
            for i in new_ids[:MAX_NEW_MODELS_PER_RUN]:
                m = by_id[i]
                name = parse.plain(m.get("name") or i, 120)
                ctx = m.get("context_length")
                summary = parse.plain(m.get("description") or "", parse.SUMMARY_MAX)
                free_m = i in free
                self._add({"id": parse.item_id(f"openrouter:{i}", i), "kind": "model", "source": src["id"],
                           "title": f"OpenRouter: новая модель {name}" + (" (бесплатная)" if free_m else ""),
                           "url": parse.safe_url(f"https://openrouter.ai/{i}") or "https://openrouter.ai/models",
                           "summary": (f"Контекст {ctx:,} токенов. ".replace(",", " ") if isinstance(ctx, int) else "") + summary,
                           "published": now, "first_seen": now, "model": i,
                           "tags": ["models"] + (["free"] if free_m else []),
                           "services": self._services_in(f"{i} {name}", "openrouter")})
            if len(new_ids) > MAX_NEW_MODELS_PER_RUN:
                rest = len(new_ids) - MAX_NEW_MODELS_PER_RUN
                self._add({"id": parse.item_id(f"openrouter:more:{now}", now), "kind": "model", "source": src["id"],
                           "title": f"OpenRouter: ещё {rest} новых моделей", "url": "https://openrouter.ai/models?order=newest",
                           "summary": "", "published": now, "first_seen": now, "tags": ["models"], "services": ["openrouter"]})
            gone_free = sorted(old_free - set(free))
            came_free = sorted(set(free) - old_free - set(new_ids))
            if old_free and (gone_free or came_free):
                parts = []
                if came_free:
                    parts.append("стали бесплатными: " + ", ".join(came_free[:6]) + (" …" if len(came_free) > 6 else ""))
                if gone_free:
                    parts.append("больше не бесплатны: " + ", ".join(gone_free[:6]) + (" …" if len(gone_free) > 6 else ""))
                change = f"Бесплатных моделей: {len(old_free)} → {len(free)}"
                self._add({"id": parse.item_id(f"openrouter:free:{now}", now), "kind": "limits", "source": src["id"],
                           "title": f"OpenRouter: {change}", "url": "https://openrouter.ai/models?max_price=0",
                           "summary": "; ".join(parts).capitalize(), "published": now, "first_seen": now,
                           "tags": ["free", "models"], "services": ["openrouter"]})
                self._mark_service("openrouter", change)
        mem["ids"] = sorted(by_id)
        mem["free_ids"] = free
        mem["count"] = len(by_id)
        mem["at"] = now
        live = self.state["services"].setdefault("openrouter", {}).setdefault("live", {})
        live.update({"models": len(by_id), "free_models": len(free), "free_sample": free[:12], "at": now})

    def _on_limits_page(self, src: dict, st: dict, body: bytes) -> None:
        text = body.decode("utf-8", "replace")
        fp = parse.fingerprint(text)
        old_fp = st.get("fingerprint")
        sid = src.get("service")
        rows = parse.parse_md_tables(text) if src.get("parse") == "md_table" else []
        now = iso(self.clock())
        svc = self.state["services"].setdefault(sid, {}) if sid else {}
        old_rows = {r["model"]: r for r in (svc.get("live") or {}).get("rows") or []}
        if rows and sid:
            svc["live"] = {"rows": rows[:40], "at": now, "source": src["url"]}
        if old_fp and fp != old_fp:
            diffs = []
            for r in rows:
                o = old_rows.get(r["model"])
                if not o:
                    continue
                ch = [f"{k.upper()} {o.get(k) or '—'} → {r.get(k) or '—'}" for k in ("rpm", "rpd", "tpm", "tpd") if o.get(k) != r.get(k)]
                if ch:
                    diffs.append(f"{r['model']}: " + ", ".join(ch))
            added = [r["model"] for r in rows if r["model"] not in old_rows] if old_rows else []
            if added:
                diffs.append("новые строки: " + ", ".join(added[:5]))
            change = "; ".join(diffs[:6]) or "текст страницы изменился"
            name = src["name"].split(":")[0]
            self._add({"id": parse.item_id(f"{src['id']}:{fp}", fp), "kind": "limits", "source": src["id"],
                       "title": f"{name}: изменились лимиты" if diffs else f"{name}: обновлена страница лимитов",
                       "url": src["url"].removesuffix(".md.txt").removesuffix(".md"), "summary": change,
                       "published": now, "first_seen": now, "tags": ["limits"], "services": [sid] if sid else []})
            if sid:
                self._mark_service(sid, change)
        st["fingerprint"] = fp

    def _mark_service(self, sid: str, change: str) -> None:
        svc = self.state["services"].setdefault(sid, {})
        svc["changed_at"] = iso(self.clock())
        svc["change"] = change[:400]

    def _prune(self) -> None:
        cutoff = iso(self.clock() - timedelta(days=self.keep_days))
        items = [i for i in self.state["items"] if i["first_seen"] >= cutoff or (i.get("published") or "") >= cutoff]
        items.sort(key=lambda i: (i.get("published") or i["first_seen"], i["first_seen"]), reverse=True)
        self.state["items"] = items[: self.max_items]

    # ------------------------------------------------------------------ the API answer

    def services(self) -> list[dict]:
        out = []
        for s in self.catalog:
            svc = dict(s)
            st = self.state["services"].get(s["id"]) or {}
            live = st.get("live") or {}
            svc["changed_at"] = st.get("changed_at")
            svc["change"] = st.get("change")
            svc["live"] = None
            rows = {r["model"]: r for r in live.get("rows") or []}
            lead = next((rows[m] for m in s.get("models") or [] if m in rows), None)
            if lead:
                svc["limits"] = {**s["limits"], **{k: lead[k] for k in ("rpm", "rpd", "tpm", "tpd") if lead.get(k) is not None}}
                svc["live"] = {"at": live.get("at"), "model": lead["model"], "rows": list(rows.values())[:12]}
            if "free_models" in live:
                svc["live"] = {"at": live.get("at"), "models": live.get("models"), "free_models": live["free_models"],
                               "free_sample": live.get("free_sample") or []}
            out.append(svc)
        return out

    def payload(self) -> tuple[bytes, str]:
        """(JSON bytes, ETag), built once per change."""
        if self._payload and self._payload[0] == self.version:
            return self._payload[1], self._payload[2]
        names = {s["id"]: s["name"] for s in self.sources}
        src_rows = []
        nexts = []
        for s in self.sources:
            st = self.state["sources"].get(s["id"]) or {}
            if st.get("next_at"):
                nexts.append(st["next_at"])
            src_rows.append({"id": s["id"], "name": s["name"], "kind": s["kind"], "url": s["url"],
                             "ok": not st.get("error") and bool(st.get("ok_at")), "error": st.get("error"),
                             "checked_at": st.get("checked_at"), "ok_at": st.get("ok_at")})
        news = [{**i, "source_name": names.get(i["source"], i["source"])} for i in self.state["items"]]
        data = {
            "refreshed_at": self.state.get("refreshed_at"), "next_at": min(nexts) if nexts else None,
            "refreshing": self.refreshing, "interval_minutes": self.interval // 60,
            "sources": src_rows, "news": news, "services": self.services(),
        }
        body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        etag = 'W/"r' + hashlib.sha1(body).hexdigest()[:16] + '"'
        self._payload = (self.version, body, etag)
        return body, etag

    def counts_since(self, since: str | None) -> dict:
        """What appeared after `since` (ISO): the sidebar's badge."""
        since_dt = parse_iso(since)
        if since_dt is None:
            return {"news": 0, "services": 0}
        s = iso(since_dt)
        news = sum(1 for i in self.state["items"] if i["first_seen"] > s)
        svcs = sum(1 for v in self.state["services"].values() if (v.get("changed_at") or "") > s)
        return {"news": news, "services": svcs}

    def may_refresh_manually(self, min_seconds: float) -> float:
        """0 when a manual refresh may run now, else seconds to wait."""
        left = self.last_manual + min_seconds - time.monotonic()
        return max(0.0, left)


_radar: Radar | None = None


def get_radar() -> Radar:
    global _radar
    if _radar is None:
        from app.config import get_settings

        s = get_settings()
        _radar = Radar(s.RADAR_FILE, interval_minutes=s.RADAR_REFRESH_MINUTES, keep_days=s.RADAR_KEEP_DAYS,
                       max_items=s.RADAR_MAX_ITEMS)
    return _radar
