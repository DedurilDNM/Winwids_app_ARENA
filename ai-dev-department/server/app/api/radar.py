"""The radar: AI news and the catalogue of API services (app/radar).

GET  /api/radar                 -> {refreshed_at, next_at, refreshing, sources, news, services}; ETag, 304
GET  /api/radar/badge?since=ISO -> {news, services}: what appeared after `since` (the sidebar's counter)
POST /api/radar/refresh         -> read every source now (at most once per RADAR_MANUAL_MIN_SECONDS)
"""

from __future__ import annotations

import asyncio
import time
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response

from app.config import get_settings
from app.deps import get_current_user
from app.models import User
from app.radar.service import get_radar

router = APIRouter(prefix="/api/radar", tags=["radar"])


@router.get("")
async def radar(request: Request, user: Annotated[User, Depends(get_current_user)]) -> Response:
    body, etag = get_radar().payload()
    headers = {"ETag": etag, "Cache-Control": "private, no-cache"}
    if etag in (request.headers.get("if-none-match") or ""):
        return Response(status_code=304, headers=headers)
    return Response(body, media_type="application/json", headers=headers)


@router.get("/badge")
async def badge(user: Annotated[User, Depends(get_current_user)], since: str | None = Query(default=None, max_length=40)) -> dict:
    return get_radar().counts_since(since)


@router.post("/refresh")
async def refresh(user: Annotated[User, Depends(get_current_user)]) -> dict:
    r = get_radar()
    wait = r.may_refresh_manually(get_settings().RADAR_MANUAL_MIN_SECONDS)
    if wait > 0:
        raise HTTPException(status_code=429, detail=f"Обновление уже было только что, следующее через {int(wait) + 1} с",
                            headers={"Retry-After": str(int(wait) + 1)})
    r.last_manual = time.monotonic()
    if r.refreshing:  # the hourly run is reading right now: its result is the answer
        return {"started": False, "refreshing": True}
    task = asyncio.create_task(r.refresh(force=True))
    try:  # quick sources answer within seconds; a slow one finishes in the background
        added = await asyncio.wait_for(asyncio.shield(task), timeout=20)
        return {"started": True, "refreshing": False, "added": added}
    except asyncio.TimeoutError:
        return {"started": True, "refreshing": True}
