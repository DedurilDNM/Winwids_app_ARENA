"""The common key pool («котёл»): every model call takes the freest key.

- lease():   available keys of the provider -> fewest calls in flight -> least recently
             used. All keys limited -> wait for the next one to come back (no error). Keys that
             are only busy (KEYPOOL_MAX_PARALLEL_PER_KEY calls in flight) are not «limited»: the
             wait for them is longer and, when it runs out, says «busy», not «limit».
- in flight: every lease is counted until it is released; a lease never released (a client that
             went away before the answer started) stops counting after KEYPOOL_LEASE_STALE_SECONDS,
             so a key can never stay «busy» for good.
- model blocks: a limit or a price that belongs to one model (Groq/Gemini/Cerebras count limits per
             model; a paid model on a free key) blocks that model on the key, not the whole key.
- release(): a rate limit / empty credits -> the key is «limited» and leaves the pool;
             a rejected key -> «invalid»; the call goes on with another key.
- checker:   limited keys are re-checked in the background every 5 minutes (sooner if
             the provider said when: Retry-After), invalid ones every hour; a key that
             passes is «available» again.
- complete(): one model call with rotation and retries of temporary failures.

Secrets live only in memory while a call runs; they are never logged.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import select

from app.agents import llm
from app.agents.llm import (INVALID, KEY_PROBLEMS, NO_CREDITS, OK, RATE_LIMITED, REQUEST, TRANSIENT, LLMError,
                            LLMResponse, Request, short_reason)
from app.agents.providers import Provider, get_provider
from app.config import get_settings
from app.models import ApiKey, utcnow

logger = logging.getLogger(__name__)


@dataclass
class Lease:
    key_id: int
    user_id: int
    provider: Provider
    secret: str
    base_url: str | None
    model: str
    tail: str
    label: str
    serial: int = 0
    released: bool = False


# limits that belong to one model of the key, not the key (their free tiers count per model)
PER_MODEL_LIMITS = ("groq", "gemini", "cerebras")


def _setting(name: str, default):
    return getattr(get_settings(), name, default)


class KeyPool:
    def __init__(self, session_factory=None):
        self._session_factory = session_factory
        self._inflight: dict[int, dict[int, float]] = defaultdict(dict)  # key -> {lease serial: when leased}
        self._serial = 0
        self._last_lease: dict[int, float] = {}
        self._model_blocks: dict[tuple[int, str], tuple[float, str]] = {}  # (key, model) -> (until, why)
        self._loop = None  # asyncio primitives belong to one event loop: made for the current one
        self._lock_obj: asyncio.Lock | None = None
        self._changed_obj: asyncio.Event | None = None
        # async (user_id, event: dict) -> None: «limited», «recovered», «rotation», «waiting»
        self.on_event = None

    def _primitives(self) -> tuple[asyncio.Lock, asyncio.Event]:
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            self._loop, self._lock_obj, self._changed_obj = loop, asyncio.Lock(), asyncio.Event()
        return self._lock_obj, self._changed_obj

    @property
    def _lock(self) -> asyncio.Lock:
        return self._primitives()[0]

    @property
    def _changed(self) -> asyncio.Event:
        return self._primitives()[1]

    @property
    def sessions(self):
        if self._session_factory is None:
            from app.db import SessionLocal

            self._session_factory = SessionLocal
        return self._session_factory

    async def _emit(self, user_id: int, event: dict) -> None:
        if self.on_event is None:
            return
        try:
            await self.on_event(user_id, event)
        except Exception:
            logger.debug("key pool event callback failed", exc_info=True)

    def busy(self, key_id: int) -> int:
        """Calls in flight on the key; a lease older than KEYPOOL_LEASE_STALE_SECONDS no longer counts
        (its release was lost: the key must not stay «busy» for ever)."""
        leases = self._inflight.get(key_id)
        if not leases:
            return 0
        stale = float(_setting("KEYPOOL_LEASE_STALE_SECONDS", 1200) or 0)
        if stale > 0:
            now = time.monotonic()
            for serial in [n for n, at in leases.items() if now - at > stale]:
                leases.pop(serial, None)
                logger.warning("Key pool: key %s had a call in flight for over %.0fs; no longer counted as busy",
                               key_id, stale)
        return len(leases)

    def block_model(self, key_id: int, model: str, seconds: float, why: str) -> None:
        """This model only, on this key, for a while (its own limit, or it is paid)."""
        self._model_blocks[(key_id, model)] = (time.monotonic() + max(1.0, seconds), why)
        self._changed_event_set()

    def model_blocked(self, key_id: int, model: str) -> str | None:
        got = self._model_blocks.get((key_id, model))
        if got is None:
            return None
        if got[0] <= time.monotonic():
            self._model_blocks.pop((key_id, model), None)
            return None
        return got[1]

    def _changed_event_set(self) -> None:
        try:
            self._changed.set()
        except RuntimeError:  # no running loop (sync tests)
            pass

    # ------------------------------------------------------------ lease / release

    # «custom» keys may point at different aggregators (one base URL each): a model goes only to the
    # aggregators that list it. {(user, base url): (when, {model ids})}
    _custom_models: dict = {}

    async def custom_index(self, user_id: int, *, force: bool = False) -> dict[str, list[str]]:
        """{base url: model ids} of the user's «custom» aggregators (10 minutes cached)."""
        from app.security import decrypt_str

        async with self.sessions() as db:
            keys = list((await db.execute(select(ApiKey).where(
                ApiKey.user_id == user_id, ApiKey.provider == "custom",
                ApiKey.status.in_(("available", "limited"))))).scalars())
        out: dict[str, list[str]] = {}
        for key in sorted(keys, key=lambda k: k.status != "available"):
            base = (key.base_url or "").rstrip("/")
            if not base or base in out:
                continue
            cached = self._custom_models.get((user_id, base))
            if cached and not force and time.monotonic() - cached[0] < (600 if cached[1] else 60):
                out[base] = sorted(cached[1])
                continue
            client = llm.make_client(get_provider("custom"), decrypt_str(key.key_encrypted), key.base_url)
            try:
                from app.agents import paid

                metas = await client.models_meta()
                paid.keep("custom", metas, key.base_url)  # notes the priced ones; routing needs every name
                names = [m["id"] for m in metas]
            except Exception:
                names = []
            finally:
                try:
                    await client.close()
                except Exception:
                    pass
            self._custom_models[(user_id, base)] = (time.monotonic(), set(names))
            out[base] = sorted(names)
        return out

    async def _try_lease(self, user_id: int, provider_id: str, model: str) -> Lease | str:
        """A lease, or why there is none: "none" (no usable key at all) | "limited" (every usable key is
        limited) | "busy" (keys are available, but each has its calls in flight)."""
        from app.security import decrypt_str

        limit = int(_setting("KEYPOOL_MAX_PARALLEL_PER_KEY", 4) or 0)
        async with self._lock:
            async with self.sessions() as db:
                keys = list((await db.execute(select(ApiKey).where(
                    ApiKey.user_id == user_id, ApiKey.provider == provider_id))).scalars())
            if provider_id == "custom" and model and len({(k.base_url or "").rstrip("/") for k in keys}) > 1:
                serving = {base for (uid, base), (_, names) in self._custom_models.items()
                           if uid == user_id and model in names}
                if serving:  # only the aggregators that have this model
                    keys = [k for k in keys if (k.base_url or "").rstrip("/") in serving]
            blocked = [k for k in keys if model and self.model_blocked(k.id, model)]
            usable = [k for k in keys if k.status == "available" and k not in blocked]
            free = [k for k in usable if not limit or self.busy(k.id) < limit]
            if not free:
                if usable:
                    return "busy"
                return "limited" if (blocked or any(k.status == "limited" for k in keys)) else "none"
            key = min(free, key=lambda k: (self.busy(k.id), self._last_lease.get(k.id, 0.0), k.id))
            self._serial += 1
            self._inflight[key.id][self._serial] = time.monotonic()
            self._last_lease[key.id] = time.monotonic()
            return Lease(key.id, user_id, get_provider(key.provider), decrypt_str(key.key_encrypted), key.base_url,
                         model, key.key_tail, key.label, serial=self._serial)

    async def has_available(self, user_id: int, provider_id: str, model: str = "") -> bool:
        """Is any key of the provider «available» (maybe busy)? False: every key is limited, rejected
        or there is none - waiting for one makes no sense when another model can take over."""
        async with self.sessions() as db:
            keys = list((await db.execute(select(ApiKey).where(
                ApiKey.user_id == user_id, ApiKey.provider == provider_id))).scalars())
        if provider_id == "custom" and model and len({(k.base_url or "").rstrip("/") for k in keys}) > 1:
            serving = {base for (uid, base), (_, names) in self._custom_models.items()
                       if uid == user_id and model in names}
            if serving:
                keys = [k for k in keys if (k.base_url or "").rstrip("/") in serving]
        return any(k.status == "available" and not (model and self.model_blocked(k.id, model)) for k in keys)

    async def lease(self, user_id: int, provider_id: str, model: str, *, max_wait: float | None = None,
                    should_continue=None, on_wait=None, busy_wait: float | None = None) -> Lease:
        """max_wait: how long to wait while every key is limited; busy_wait: while keys are only busy
        (default KEYPOOL_BUSY_WAIT_SECONDS: a slow local model with long answers is busy, not limited)."""
        get_provider(provider_id)  # unknown provider -> ValueError
        if provider_id == "custom" and model:
            try:
                await self.custom_index(user_id)  # which «custom» aggregator has the model
            except Exception:
                logger.debug("custom model index failed", exc_info=True)
        max_wait = float(max_wait if max_wait is not None else _setting("KEYPOOL_MAX_WAIT_SECONDS", 1800))
        busy_wait = float(busy_wait if busy_wait is not None else max(max_wait, float(
            _setting("KEYPOOL_BUSY_WAIT_SECONDS", 900))))
        started, told = time.monotonic(), False
        limited_since = None
        while True:
            got = await self._try_lease(user_id, provider_id, model)
            if isinstance(got, Lease):
                return got
            if got == "none":
                raise LLMError(REQUEST, f"No usable {provider_id} key in the pool: add a key or re-check the keys")
            now = time.monotonic()
            if got == "limited":
                limited_since = limited_since or now
                if now - limited_since > max_wait:
                    raise LLMError(RATE_LIMITED, f"Every {provider_id} key is limited; waited {now - started:.0f}s")
            else:
                limited_since = None
                if now - started > busy_wait:
                    err = LLMError(TRANSIENT, f"Every {provider_id} key is busy (calls in flight); waited "
                                              f"{now - started:.0f}s")
                    err.busy = True
                    raise err
            if should_continue is not None and not await should_continue():
                raise asyncio.CancelledError("stopped while waiting for a free key")
            if not told:
                told = True
                logger.info("Key pool: every %s key is %s; waiting for a free one", provider_id,
                            "limited" if got == "limited" else "busy (calls in flight)")
                await self._emit(user_id, {"type": "keys_waiting", "provider": provider_id, "why": got})
                if on_wait is not None:
                    try:
                        await on_wait(provider_id)
                    except Exception:
                        pass
            self._changed.clear()
            try:
                await asyncio.wait_for(self._changed.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                pass

    async def release(self, lease: Lease, outcome: str, *, status: int | None = None,
                      retry_after: float | None = None, tokens: tuple[int, int] = (0, 0),
                      reason: str | None = None) -> None:
        """`reason`: the key's status line when it leaves the pool (default: from outcome + status).
        Releasing a lease twice counts it once."""
        if lease.released:
            return
        lease.released = True
        async with self._lock:
            self._inflight[lease.key_id].pop(lease.serial, None)
        now = utcnow()
        event = None
        async with self.sessions() as db:
            key = await db.get(ApiKey, lease.key_id)
            if key is None:
                return
            key.last_used_at = now
            key.last_model = lease.model or key.last_model
            if outcome == OK:
                key.requests = (key.requests or 0) + 1
                key.tokens_in = (key.tokens_in or 0) + int(tokens[0] or 0)
                key.tokens_out = (key.tokens_out or 0) + int(tokens[1] or 0)
            else:
                key.errors = (key.errors or 0) + 1
            per_model = outcome == RATE_LIMITED and lease.provider.id in PER_MODEL_LIMITS and lease.model
            if per_model:
                # Groq/Gemini/Cerebras count limits per model: this model waits, the key serves the others
                wait = retry_after if retry_after and retry_after > 0 else float(_setting("KEYPOOL_CHECK_SECONDS", 300)) / 5
                self.block_model(lease.key_id, lease.model, min(wait, 6 * 3600.0), reason or short_reason(outcome, status))
                logger.info("Key pool: %s key …%s: model %s limited for %.0fs (the key serves other models)",
                            key.provider, key.key_tail, lease.model, wait)
            elif outcome in (RATE_LIMITED, NO_CREDITS) and key.status != "disabled":
                check = float(_setting("KEYPOOL_CHECK_SECONDS", 300))
                wait = retry_after if (outcome == RATE_LIMITED and retry_after and 0 < retry_after < check) else check
                key.status, key.limited_at = "limited", now
                key.next_check_at = now + timedelta(seconds=wait)
                key.status_reason = reason or short_reason(outcome, status)
                event = {"type": "key_limited", "key_id": key.id, "provider": key.provider, "tail": key.key_tail,
                         "label": key.label, "reason": key.status_reason}
            elif outcome == INVALID and key.status != "disabled":
                key.status = "invalid"
                key.next_check_at = now + timedelta(seconds=float(_setting("KEYPOOL_INVALID_CHECK_SECONDS", 3600)))
                key.status_reason = reason or short_reason(outcome, status)
                event = {"type": "key_invalid", "key_id": key.id, "provider": key.provider, "tail": key.key_tail,
                         "label": key.label, "reason": key.status_reason}
            await db.commit()
        self._changed.set()
        if event:
            logger.info("Key pool: %s key …%s -> %s (%s)", event["provider"], event["tail"],
                        event["type"], event["reason"])
            await self._emit(lease.user_id, event)

    # ------------------------------------------------------------ one call with rotation

    async def complete(self, user_id: int, provider_id: str, req: Request, *, should_continue=None,
                       on_wait=None, on_rotate=None, wait_limit: float | None = None,
                       busy_wait: float | None = None) -> LLMResponse:
        """`wait_limit`: how long to wait when every key is limited (default KEYPOOL_MAX_WAIT_SECONDS);
        `busy_wait`: when the keys are only busy (default KEYPOOL_BUSY_WAIT_SECONDS)."""
        transient = 0
        previous: Lease | None = None
        failed: set[int] = set()
        while True:
            lease = await self.lease(user_id, provider_id, req.model, should_continue=should_continue,
                                     on_wait=on_wait, max_wait=wait_limit, busy_wait=busy_wait)
            if previous is not None and previous.key_id != lease.key_id:
                event = {"type": "key_rotation", "provider": provider_id, "from_tail": previous.tail,
                         "to_tail": lease.tail, "from_label": previous.label, "to_label": lease.label}
                await self._emit(user_id, event)
                if on_rotate is not None:
                    try:
                        await on_rotate(event)
                    except Exception:
                        pass
            client = llm.make_client(lease.provider, lease.secret, lease.base_url)
            try:
                resp = await client.create(req)
            except LLMError as exc:
                outcome = key_outcome(exc, lease, self)
                await self.release(lease, outcome, status=exc.status, retry_after=exc.retry_after,
                                   reason=llm.page_reason(exc.page, exc.status))
                if outcome in KEY_PROBLEMS:
                    if lease.key_id in failed:
                        # the same key failed this call again (it came back after a short wait or a check):
                        # the caller moves on to another model instead of looping on it
                        raise
                    failed.add(lease.key_id)
                    previous = lease
                    continue  # straight to another key
                if exc.outcome == TRANSIENT and transient < 3:
                    transient += 1
                    previous = lease
                    await asyncio.sleep(min(30.0, exc.retry_after or 2.0 * transient))
                    continue
                raise
            except BaseException:
                await self.release(lease, TRANSIENT)
                raise
            finally:
                try:
                    await client.close()
                except Exception:
                    pass
            await self.release(lease, OK, tokens=(resp.tokens_in, resp.tokens_out))
            return resp

    # ------------------------------------------------------------ checks

    async def check_key(self, key_id: int, *, model: str | None = None) -> str:
        """Probe one key now; update its status. Returns the outcome."""
        from app.security import decrypt_str

        async with self.sessions() as db:
            key = await db.get(ApiKey, key_id)
            if key is None or key.status == "disabled":
                return "disabled"
            provider = get_provider(key.provider)
            secret, base_url, user_id = decrypt_str(key.key_encrypted), key.base_url, key.user_id
            probe_model = model or (key.last_model if key.status == "limited" else None)
            was = key.status
        client = llm.make_client(provider, secret, base_url)
        status = page = None
        try:
            await client.probe(probe_model)
            outcome = OK
        except LLMError as exc:
            outcome, status, page = exc.outcome, exc.status, exc.page
            if page == "site" and provider.needs_base_url:  # the key's address is a site: unusable as it is
                outcome = INVALID
            elif outcome == REQUEST and probe_model and not page:  # e.g. the model was removed: the key is fine
                outcome = OK
        except Exception:
            outcome = TRANSIENT
        finally:
            try:
                await client.close()
            except Exception:
                pass
        now = utcnow()
        event = None
        async with self.sessions() as db:
            key = await db.get(ApiKey, key_id)
            if key is None or key.status == "disabled":
                return "disabled"
            key.last_checked_at = now
            if outcome == OK:
                key.status, key.status_reason, key.next_check_at = "available", None, None
                if was != "available":
                    event = {"type": "key_recovered", "key_id": key.id, "provider": key.provider,
                             "tail": key.key_tail, "label": key.label}
            elif outcome in (RATE_LIMITED, NO_CREDITS):
                key.status = "limited"
                key.limited_at = key.limited_at or now
                key.status_reason = short_reason(outcome, status)
                key.next_check_at = now + timedelta(seconds=float(_setting("KEYPOOL_CHECK_SECONDS", 300)))
            elif outcome == INVALID:
                key.status, key.status_reason = "invalid", llm.page_reason(page, status) or short_reason(outcome, status)
                key.next_check_at = now + timedelta(seconds=float(_setting("KEYPOOL_INVALID_CHECK_SECONDS", 3600)))
            else:  # temporary trouble: look again at the next regular check
                key.next_check_at = now + timedelta(seconds=float(_setting("KEYPOOL_CHECK_SECONDS", 300)))
            await db.commit()
        if event:
            self._changed.set()
            logger.info("Key pool: %s key …%s is available again", event["provider"], event["tail"])
            await self._emit(user_id, event)
        return outcome

    async def check_due(self) -> int:
        """Check every limited / invalid key whose check time has come. Returns how many."""
        now = utcnow()
        async with self.sessions() as db:
            ids = list((await db.execute(select(ApiKey.id).where(
                ApiKey.status.in_(("limited", "invalid")),
                (ApiKey.next_check_at.is_(None)) | (ApiKey.next_check_at <= now)))).scalars())
        for key_id in ids:
            try:
                await self.check_key(key_id)
            except Exception:
                logger.warning("Key check failed for key %s", key_id, exc_info=True)
        return len(ids)

    async def run_checker(self) -> None:
        """Background loop (started with the app)."""
        tick = float(_setting("KEYPOOL_TICK_SECONDS", 15))
        while True:
            # sleep first: nothing to check in the first seconds after a start, and a short-lived
            # app (tests) never touches the database from this background task
            await asyncio.sleep(tick)
            try:
                await self.check_due()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("Key pool checker tick failed", exc_info=True)


key_pool = KeyPool()


def key_outcome(exc: LLMError, lease: Lease, pool: "KeyPool | None" = None) -> str:
    """What a failed call says about the key: a web page from the key's own address (a «custom»
    aggregator whose base URL is a site) makes the key unusable - it leaves the pool, the call goes on
    with another key; the same page from a provider we know the address of is not the key's fault.
    A model that costs money («can only afford», Gemini's free-tier «limit: 0») is not the key's fault
    either: the model is blocked on the key and remembered as paid (app/agents/paid.py), the key stays."""
    if exc.page == "site" and lease.provider.needs_base_url:
        return INVALID
    from app.agents import paid

    if lease.model and paid.paid_answer(exc.status, str(exc)):
        paid.learn(lease.provider.id, lease.model, str(exc), lease.base_url)
        (pool or key_pool).block_model(lease.key_id, lease.model, 24 * 3600.0, "платная модель")
        return REQUEST
    return exc.outcome


def next_check_in(key: ApiKey) -> float | None:
    if key.status not in ("limited", "invalid") or key.next_check_at is None:
        return None
    return max(0.0, (key.next_check_at - utcnow()).total_seconds())
