"""Kaggle GPU accounts of the local Qwen gateway (local_qwen).

The gateway starts the Kaggle GPU itself and moves to another account on its own when one cannot serve (weekly GPU
quota used up, two sessions already running, token refused, run failed); an answer cut by such a switch goes on on
another backend. This API lets the user add and manage those accounts from the settings.

The gateway is found among the user's own «custom» keys: the one whose address answers /admin/kaggle/accounts with
that key (it is remembered). Tokens go straight through to the gateway, which checks them with Kaggle, stores them
(mode 600) and copies them to its peer gateways. AIDD never stores or logs them; the gateway never returns them
(only the last 4 characters).

GET    /api/kaggle                    -> {connected, key: {id, label, host}, status, serving, accounts, ...}
POST   /api/kaggle/accounts           {token, user?, replace?} -> {account}
PATCH  /api/kaggle/accounts/{name}    {enabled?, recheck?}     -> {account}
DELETE /api/kaggle/accounts/{name}
POST   /api/kaggle/start | /api/kaggle/stop
"""

from __future__ import annotations

import re
import time
from typing import Annotated

import httpx
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.deps import get_current_user, get_db
from app.models import ApiKey, User
from app.security import decrypt_str

router = APIRouter(prefix="/api/kaggle", tags=["kaggle"])

TRANSPORT: httpx.AsyncBaseTransport | None = None  # tests put a fake gateway here
ADMIN = "/admin/kaggle/accounts"
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,49}$")
_FOUND: dict[int, int] = {}  # user id -> id of the key that reaches the gateway
_NOT_GW: dict[int, float] = {}  # key id -> until: this key's service is not a Qwen gateway (asked recently)
NOT_GW_S = 3600


class AccountIn(BaseModel):
    token: str = Field(min_length=16, max_length=4000)  # an API token (KGAT_…) or the text of kaggle.json
    user: str = Field(default="", max_length=50)
    replace: bool = False


class AccountPatch(BaseModel):
    enabled: bool | None = None
    recheck: bool = False


def _root(base_url: str) -> str:
    """https://host:18443/v1 -> https://host:18443 (the admin API is next to /v1)."""
    b = (base_url or "").strip().rstrip("/")
    return b[:-3] if b.endswith("/v1") else b


async def _call(key: ApiKey, method: str, path: str, body: dict | None = None, timeout: float = 30) -> httpx.Response:
    headers = {"Authorization": f"Bearer {decrypt_str(key.key_encrypted)}", "User-Agent": "aidd-kaggle"}
    async with httpx.AsyncClient(base_url=_root(key.base_url), headers=headers, timeout=timeout,
                                 transport=TRANSPORT) as client:
        return await client.request(method, path, json=body)


def _json(resp: httpx.Response) -> dict:
    try:
        data = resp.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


async def _find(db: AsyncSession, user: User) -> tuple[ApiKey | None, dict | None, str]:
    """(key, the gateway's accounts view, why not found)."""
    keys = list((await db.execute(select(ApiKey).where(ApiKey.user_id == user.id, ApiKey.provider == "custom",
                                                       ApiKey.base_url.is_not(None)).order_by(ApiKey.id))).scalars())
    if not keys:
        return None, None, "no_custom_key"
    remembered = _FOUND.get(user.id)
    keys.sort(key=lambda k: k.id != remembered)
    now, why = time.monotonic(), "no_gateway"
    for key in keys:
        if key.id != remembered and _NOT_GW.get(key.id, 0) > now:
            continue
        try:
            resp = await _call(key, "GET", ADMIN, timeout=25)
        except httpx.HTTPError:
            why = "unreachable" if key.id == remembered else why
            continue
        data = _json(resp)
        if resp.status_code == 200 and isinstance(data.get("accounts"), list):
            _FOUND[user.id] = key.id
            _NOT_GW.pop(key.id, None)
            return key, data, ""
        if key.id == remembered and resp.status_code in (502, 503, 504, 530):
            why = "unreachable"
            continue
        _NOT_GW[key.id] = now + NOT_GW_S  # another service (or a gateway without the accounts API yet)
    if why != "unreachable":
        _FOUND.pop(user.id, None)
    return None, None, why


async def _gateway(db: AsyncSession, user: User) -> ApiKey:
    key, _, why = await _find(db, user)
    if key is None:
        raise HTTPException(status.HTTP_409_CONFLICT if why != "unreachable" else status.HTTP_502_BAD_GATEWAY,
                            "The Qwen gateway is not reachable now; try again in a minute" if why == "unreachable"
                            else "No Qwen gateway with Kaggle accounts among your custom keys")
    return key


def _relay(resp: httpx.Response) -> dict:
    """The gateway's answer, or its error as an HTTP error of this API (never a token: the gateway sends none)."""
    data = _json(resp)
    if resp.status_code < 300:
        return data
    msg = str(data.get("error") or (data.get("detail") if isinstance(data.get("detail"), str) else "") or "")
    if isinstance(data.get("error"), dict):
        msg = str(data["error"].get("message") or "")
    if resp.status_code == 401:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "The gateway did not accept the key of this custom provider")
    code = resp.status_code if resp.status_code in (400, 404, 409) else status.HTTP_502_BAD_GATEWAY
    raise HTTPException(code, (msg or f"The gateway answered {resp.status_code}")[:300])


async def _send(db: AsyncSession, user: User, method: str, path: str, body: dict | None = None,
                timeout: float = 150) -> dict:
    key = await _gateway(db, user)
    try:
        resp = await _call(key, method, path, body, timeout=timeout)
    except httpx.TimeoutException:
        raise HTTPException(status.HTTP_504_GATEWAY_TIMEOUT, "The gateway did not answer in time; look again in a "
                            "minute (the change may have gone through)") from None
    except httpx.HTTPError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"The gateway is not reachable now ({type(exc).__name__})") \
            from None
    return _relay(resp)


def _name(name: str) -> str:
    name = name.strip().lower()
    if not NAME_RE.match(name):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Bad account name")
    return name


@router.get("")
async def overview(user: Annotated[User, Depends(get_current_user)],
                   db: Annotated[AsyncSession, Depends(get_db)]) -> dict:
    key, data, why = await _find(db, user)
    if key is None:
        return {"connected": False, "reason": why}
    return {**data, "connected": True,
            "key": {"id": key.id, "label": key.label, "host": _root(key.base_url).split("//")[-1]}}


@router.post("/accounts")
async def add_account(body: AccountIn, user: Annotated[User, Depends(get_current_user)],
                      db: Annotated[AsyncSession, Depends(get_db)]) -> dict:
    raw = body.token.strip()
    payload: dict = {"replace": body.replace}
    if raw.startswith("{"):  # kaggle.json pasted as is
        payload["kaggle_json"] = raw
    else:
        payload["token"] = raw
    if body.user.strip():
        payload["user"] = _name(body.user)
    return await _send(db, user, "POST", ADMIN, payload)


@router.patch("/accounts/{name}")
async def patch_account(name: str, body: AccountPatch, user: Annotated[User, Depends(get_current_user)],
                        db: Annotated[AsyncSession, Depends(get_db)]) -> dict:
    payload = {k: v for k, v in (("enabled", body.enabled), ("recheck", body.recheck or None)) if v is not None}
    return await _send(db, user, "PATCH", f"{ADMIN}/{_name(name)}", payload)


@router.delete("/accounts/{name}")
async def delete_account(name: str, user: Annotated[User, Depends(get_current_user)],
                         db: Annotated[AsyncSession, Depends(get_db)]) -> dict:
    return await _send(db, user, "DELETE", f"{ADMIN}/{_name(name)}", {})


@router.post("/start")
async def start(user: Annotated[User, Depends(get_current_user)], db: Annotated[AsyncSession, Depends(get_db)]) -> dict:
    return await _send(db, user, "POST", "/admin/kaggle/start", {}, timeout=30)


@router.post("/stop")
async def stop(user: Annotated[User, Depends(get_current_user)], db: Annotated[AsyncSession, Depends(get_db)]) -> dict:
    return await _send(db, user, "POST", "/admin/kaggle/stop", {}, timeout=30)
