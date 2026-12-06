"""Free models only: which models cost money, so they are never offered or used (MODELS_FREE_ONLY).

A model is paid when
- the service's own list gives it a price above zero (OpenRouter, Together and other aggregators that
  publish pricing; OpenRouter's variable-price routers say -1);
- a call showed it: a 402 «requires more credits / can only afford» on a key that serves other models
  (OpenRouter's paid models on a free account), Gemini's 429 with a free-tier «limit: 0» (the model has
  no free tier), «upgrade to a paid plan / requires a paid account».

What calls taught is kept in DATA_DIR/paid_models.json (it outlives a restart). A «custom» aggregator's
models are told apart by its host: the same name may be free on one and paid on another.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from pathlib import Path

import httpx

from app.config import DATA_DIR, get_settings

logger = logging.getLogger(__name__)



def _file():
    return Path(getattr(get_settings(), "PAID_MODELS_FILE", None) or DATA_DIR / "paid_models.json")


_LOCK = threading.Lock()
_LEARNED: dict[str, dict] | None = None
_PRICED: set[str] = set()  # models a service's list gave a price (memory only: the lists are read again)

# what a provider says when the model needs money the key does not have (the key itself is fine)
_PAID_WORDS = re.compile(r"can only afford|requires more credits|requires a paid|paid (?:plan|account|tier)|"
                         r"upgrade to a paid|not available (?:on|for) (?:the )?free|free tier.{0,40}limit:\s*0|"
                         r"limit:\s*0\b|only available to paid|no free tier", re.I)


def free_only() -> bool:
    return bool(getattr(get_settings(), "MODELS_FREE_ONLY", True))


def _name(provider: str, model: str, base_url: str | None = None) -> str:
    if provider == "custom" and base_url:
        return f"custom@{httpx.URL(base_url).host or base_url}:{model}"
    return f"{provider}:{model}"


def _load() -> dict[str, dict]:
    global _LEARNED
    if _LEARNED is None:
        try:
            _LEARNED = json.loads(_file().read_text(encoding="utf-8"))
            if not isinstance(_LEARNED, dict):
                _LEARNED = {}
        except (OSError, ValueError):
            _LEARNED = {}
    return _LEARNED


def priced(meta: dict | None) -> bool:
    """The service's list gives this model a price above zero (or a variable one)."""
    price = (meta or {}).get("price_out")
    try:
        return price is not None and (float(price) > 0 or float(price) < 0)
    except (TypeError, ValueError):
        return False


def is_paid(provider: str, model: str, meta: dict | None = None, base_url: str | None = None) -> bool:
    if priced(meta):
        return True
    name = _name(provider, model, base_url)
    if name in _PRICED:
        return True
    with _LOCK:
        return name in _load()


def paid_answer(status: int | None, message: str) -> bool:
    """Does this error say the model costs money (rather than: the key is out of quota)?"""
    if status not in (400, 402, 403, 429):
        return False
    return bool(_PAID_WORDS.search(message or ""))


def learn(provider: str, model: str, why: str, base_url: str | None = None) -> None:
    """Remember that this model is paid (it never comes back in the lists while MODELS_FREE_ONLY)."""
    name = _name(provider, model, base_url)
    with _LOCK:
        known = _load()
        if name in known:
            return
        known[name] = {"at": int(time.time()), "why": (why or "")[:200]}
        try:
            path = _file()
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(known, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(path)
        except OSError:
            logger.warning("Paid models: could not save %s", _file(), exc_info=True)
    logger.info("Paid models: %s is paid (%s); left out from now on", name, (why or "")[:120])


def forget_all() -> None:
    """Tests: start with nothing learned."""
    global _LEARNED
    _PRICED.clear()
    with _LOCK:
        _LEARNED = {}
        try:
            _file().unlink()
        except OSError:
            pass


def keep(provider: str, metas: list[dict], base_url: str | None = None) -> tuple[list[dict], int]:
    """(the free models of a list, how many paid ones were left out). Everything when MODELS_FREE_ONLY is off."""
    for m in metas:
        if priced(m):
            _PRICED.add(_name(provider, m.get("id", ""), base_url))
    if not free_only():
        return metas, 0
    out = [m for m in metas if not is_paid(provider, m.get("id", ""), m, base_url)]
    return out, len(metas) - len(out)
