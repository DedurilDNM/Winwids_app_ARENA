"""Web search keys of the agents (Settings → «Поиск в интернете»).

GET    /api/search/services        -> the catalogue in failover order, with the free tiers
GET    /api/search/keys            -> the user's search keys (masked) + a summary
POST   /api/search/keys            {service, key?, label?, base_url?} -> checked with one search, stored encrypted
PATCH  /api/search/keys/{id}       {label?, disabled?}
DELETE /api/search/keys/{id}
POST   /api/search/keys/{id}/check -> one search now; the state is updated
POST   /api/search/test            {query, recency?} -> a real search the way the agents do it

A key is never returned or logged: only its last 4 characters.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.deps import get_current_user, get_db
from app.models import SearchKey, User, utcnow
from app.security import decrypt_str, encrypt_str
from app.websearch import search as ws
from app.websearch.services import INVALID, LIMITED, SERVICES, public_list

router = APIRouter(prefix="/api/search", tags=["search"])


class KeyIn(BaseModel):
    service: str
    key: str = Field(default="", max_length=500)
    label: str = Field(default="", max_length=120)
    base_url: str | None = Field(default=None, max_length=300)


class KeyPatch(BaseModel):
    label: str | None = Field(default=None, max_length=120)
    disabled: bool | None = None


class TestIn(BaseModel):
    query: str = Field(min_length=1, max_length=400)
    recency: str | None = None


def _out(k: SearchKey) -> dict:
    now = utcnow()
    wait = (k.limited_until - now).total_seconds() if k.status == "limited" and k.limited_until else None
    return {"id": k.id, "service": k.service, "service_name": SERVICES[k.service].name if k.service in SERVICES else k.service,
            "label": k.label, "tail": k.key_tail, "base_url": k.base_url, "status": k.status, "reason": k.status_reason,
            "retry_in": max(0.0, wait) if wait is not None else None, "requests": k.requests or 0,
            "errors": k.errors or 0, "last_used_at": _iso(k.last_used_at), "created_at": _iso(k.created_at)}


def _iso(d: datetime | None) -> str | None:
    return d.isoformat() if d else None


async def _own(db: AsyncSession, user: User, key_id: int) -> SearchKey:
    key = await db.get(SearchKey, key_id)
    if key is None or key.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Key not found")
    return key


@router.get("/services")
async def services() -> list[dict]:
    return public_list()


@router.get("/keys")
async def list_keys(user: Annotated[User, Depends(get_current_user)],
                    db: Annotated[AsyncSession, Depends(get_db)]) -> dict:
    keys = ws.order_keys(list((await db.execute(select(SearchKey).where(SearchKey.user_id == user.id))).scalars()))
    now = utcnow()
    summary = {s: sum(1 for k in keys if k.status == s) for s in ("available", "limited", "invalid", "disabled")}
    summary["ready"] = sum(1 for k in keys if ws.usable(k, now))
    return {"keys": [_out(k) for k in keys], "summary": summary}


@router.post("/keys", status_code=status.HTTP_201_CREATED)
async def add_key(body: KeyIn, user: Annotated[User, Depends(get_current_user)],
                  db: Annotated[AsyncSession, Depends(get_db)]) -> dict:
    service = SERVICES.get(body.service)
    if service is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Unknown search service")
    secret = body.key.strip()
    base_url = (body.base_url or "").strip().rstrip("/") or None
    if service.needs_key and len(secret) < 8:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "The key is too short")
    if service.needs_base_url:
        if not (base_url and base_url.startswith(("https://", "http://"))):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "SearXNG needs its address (https://…)")
        if base_url.endswith("/search"):
            base_url = base_url[: -len("/search")]
    else:
        base_url = None
    for other in (await db.execute(select(SearchKey).where(SearchKey.user_id == user.id,
                                                           SearchKey.service == service.id))).scalars():
        same_key = decrypt_str(other.key_encrypted) == secret if other.key_tail == secret[-4:] else False
        if same_key and (other.base_url or None) == base_url:
            raise HTTPException(status.HTTP_409_CONFLICT, "This key is already added")
    err = await ws.probe(service.id, secret, base_url)
    if err is not None and err.kind == INVALID:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"{service.name} did not accept this key: {err}")
    if err is not None and err.kind != LIMITED:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"Could not check it now ({ws.reason(err)}); try again")
    tail = secret[-4:] if secret else ""
    label = body.label.strip() or (f"{service.name} …{tail}" if tail else (base_url or service.name).split("//")[-1])
    key = SearchKey(user_id=user.id, service=service.id, label=label[:120], key_encrypted=encrypt_str(secret),
                    key_tail=tail, base_url=base_url, status="available", requests=1, last_used_at=utcnow())
    if err is not None:  # out of quota now: kept, it comes back by itself
        key.status, key.status_reason = "limited", ws.reason(err)
        key.limited_until = utcnow() + ws.pause(err)
    db.add(key)
    await db.commit()
    await db.refresh(key)
    return _out(key)


@router.patch("/keys/{key_id}")
async def patch_key(key_id: int, body: KeyPatch, user: Annotated[User, Depends(get_current_user)],
                    db: Annotated[AsyncSession, Depends(get_db)]) -> dict:
    key = await _own(db, user, key_id)
    if body.label is not None:
        key.label = body.label.strip()[:120]
    if body.disabled is True:
        key.status, key.status_reason, key.limited_until = "disabled", None, None
    elif body.disabled is False and key.status == "disabled":
        key.status, key.limited_until = "available", None
    await db.commit()
    await db.refresh(key)
    return _out(key)


@router.delete("/keys/{key_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_key(key_id: int, user: Annotated[User, Depends(get_current_user)],
                     db: Annotated[AsyncSession, Depends(get_db)]) -> None:
    key = await _own(db, user, key_id)
    await db.delete(key)
    await db.commit()


@router.post("/keys/{key_id}/check")
async def check_key(key_id: int, user: Annotated[User, Depends(get_current_user)],
                    db: Annotated[AsyncSession, Depends(get_db)]) -> dict:
    key = await _own(db, user, key_id)
    if key.status == "disabled":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "The key is turned off")
    err = await ws.check(key)
    await db.refresh(key)
    return {"ok": err is None, "outcome": "ok" if err is None else err.kind,
            "reason": None if err is None else ws.reason(err), "key": _out(key)}


@router.post("/test")
async def test_search(body: TestIn, user: Annotated[User, Depends(get_current_user)]) -> dict:
    out = await ws.web_search(user.id, body.query, max_results=6, recency=body.recency)
    return out.public()

