"""Sandbox VMs (app/sandbox_vm): their state, for the admin.

GET  /api/sandbox-vms            -> {keys_file, backend, slots, vms: [{name, state, ready, agent, image, leases, ...}]}
POST /api/sandbox-vms/check      -> the same after one upkeep round now (wake, install the agent, health)
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends

from app.deps import get_current_admin
from app.models import User
from app.sandbox_vm import pool

router = APIRouter(prefix="/api/sandbox-vms", tags=["sandbox-vms"])


@router.get("")
async def sandbox_vms(admin: Annotated[User, Depends(get_current_admin)]) -> dict:
    return pool.status()


@router.post("/check")
async def check(admin: Annotated[User, Depends(get_current_admin)]) -> dict:
    await pool.tend_all()
    return pool.status()
