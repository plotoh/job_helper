from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.allocation_metrics import compute_allocation_metrics
from app.web.deps import get_session

router = APIRouter()


@router.get("/api/metrics/allocation")
async def get_allocation_metrics(
    days: int = Query(14, ge=1, le=30),
    session: AsyncSession = Depends(get_session),
):
    now = datetime.now(timezone.utc)
    return await compute_allocation_metrics(session, now=now, days=days)
