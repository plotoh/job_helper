from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.allocation_settings import (
    get_account_allocation_settings_map,
    get_effective_global_allocation,
    upsert_account_allocation_setting,
    upsert_global_allocation_settings,
    validate_daily_limit,
    validate_global_percents,
    validate_reserve_ttl_days,
)
from app.db.models import Account, VacancyLease
from app.db.repositories.account_state_repo import AccountStateRepository
from app.utils.time_utils import msk_now
from app.vacancy_claim import (
    BUCKET_PRIMARY,
    BUCKET_RESERVE,
    BUCKET_SECONDARY,
    BUCKET_TERTIARY,
    BUCKET_UNASSIGNED,
)
from app.web.deps import get_session
from app.web.schemas import AllocationSettingsSaveRequest

router = APIRouter()


def _msk_day(now: datetime | None = None):
    return (now or msk_now()).date()


@router.get("/api/allocation-settings")
async def get_allocation_settings(session: AsyncSession = Depends(get_session)):
    today = _msk_day()
    global_eff = await get_effective_global_allocation(session)
    accounts = list((await session.execute(select(Account).order_by(Account.id))).scalars().all())
    account_ids = [int(a.id) for a in accounts]
    settings_map = await get_account_allocation_settings_map(session, account_ids)

    # bucket counts for today (actual assigned rows)
    bucket_rows = (await session.execute(
        select(VacancyLease.allocation_bucket, func.count(VacancyLease.hh_id))
        .where(VacancyLease.bucket_date_msk == today)
        .group_by(VacancyLease.allocation_bucket)
    )).all()
    bucket_counts = {str(k): int(v) for k, v in bucket_rows}
    reserve_count = (await session.execute(
        select(func.count(VacancyLease.hh_id))
        .where(VacancyLease.allocation_bucket == BUCKET_RESERVE)
        .where(VacancyLease.reserved_until.is_not(None))
    )).scalar_one()
    unassigned_count = (await session.execute(
        select(func.count(VacancyLease.hh_id))
        .where(VacancyLease.allocation_bucket == BUCKET_UNASSIGNED)
    )).scalar_one()

    items = []
    for acc in accounts:
        st = await AccountStateRepository(session).get_for_today(int(acc.id), today)
        cfg = settings_map.get(int(acc.id))
        configured_limit = cfg.daily_limit if cfg is not None else None
        effective_limit = st.daily_limit if st is not None and st.daily_limit is not None else configured_limit
        done_count = int(st.done_count or 0) if st is not None else 0
        remaining = max(0, int(effective_limit) - done_count) if effective_limit is not None else None
        items.append({
            "account_id": int(acc.id),
            "tg_username": acc.tg_username,
            "is_enabled": bool(acc.is_enabled),
            "configured_daily_limit": configured_limit,
            "effective_daily_limit": effective_limit,
            "done_count": done_count,
            "remaining": remaining,
            "has_today_state": st is not None,
            "today_status": st.status if st is not None else None,
        })

    return {
        "today_msk": str(today),
        "global": {
            "secondary_allocation_percent": global_eff.secondary_allocation_percent,
            "tertiary_allocation_percent": global_eff.tertiary_allocation_percent,
            "reserve_percent": global_eff.reserve_percent,
            "reserve_ttl_days": global_eff.reserve_ttl_days,
            "source": global_eff.source,
        },
        "accounts": items,
        "bucket_counts_today": {
            "primary": bucket_counts.get(BUCKET_PRIMARY, 0),
            "secondary": bucket_counts.get(BUCKET_SECONDARY, 0),
            "tertiary": bucket_counts.get(BUCKET_TERTIARY, 0),
            "reserve": bucket_counts.get(BUCKET_RESERVE, 0),
            "unassigned_today_row": bucket_counts.get(BUCKET_UNASSIGNED, 0),
            "reserve_active_total": int(reserve_count or 0),
            "unassigned_total": int(unassigned_count or 0),
        },
    }


@router.post("/api/allocation-settings/preview")
async def preview_allocation_settings(payload: AllocationSettingsSaveRequest, session: AsyncSession = Depends(get_session)):
    # Read-only: validate and compute preview without commit.
    try:
        sec, ter, reserve = validate_global_percents(
            secondary=payload.secondary_allocation_percent,
            tertiary=payload.tertiary_allocation_percent,
        )
        ttl = validate_reserve_ttl_days(payload.reserve_ttl_days)
        for a in payload.accounts:
            validate_daily_limit(a.daily_limit)
    except ValueError as e:
        raise HTTPException(400, str(e))

    today = _msk_day()
    accounts = list((await session.execute(select(Account).order_by(Account.id))).scalars().all())
    by_id = {int(a.account_id): a.daily_limit for a in payload.accounts}

    items: list[dict[str, Any]] = []
    enabled_limits_sum = 0
    for acc in accounts:
        st = await AccountStateRepository(session).get_for_today(int(acc.id), today)
        configured_limit = by_id.get(int(acc.id), None)
        # preview uses provided configured limit as next-day default; effective today uses today's state if exists
        effective_today = st.daily_limit if st is not None and st.daily_limit is not None else configured_limit
        done_count = int(st.done_count or 0) if st is not None else 0
        remaining = max(0, int(effective_today) - done_count) if effective_today is not None else None
        if acc.is_enabled and effective_today is not None:
            enabled_limits_sum += int(effective_today)
        items.append({
            "account_id": int(acc.id),
            "tg_username": acc.tg_username,
            "is_enabled": bool(acc.is_enabled),
            "configured_daily_limit": configured_limit,
            "effective_daily_limit_today": effective_today,
            "done_count": done_count,
            "remaining_today": remaining,
        })

    for item in items:
        lim = item["effective_daily_limit_today"]
        if enabled_limits_sum > 0 and lim is not None and item["is_enabled"]:
            item["share_of_sum_percent"] = round((int(lim) / enabled_limits_sum * 100), 2)
        else:
            item["share_of_sum_percent"] = 0.0

    await session.rollback()  # explicit no-write guarantee
    return {
        "today_msk": str(today),
        "global": {
            "secondary_allocation_percent": sec,
            "tertiary_allocation_percent": ter,
            "reserve_percent": reserve,
            "reserve_ttl_days": ttl,
        },
        "accounts": items,
        "sum_effective_limits_enabled": enabled_limits_sum,
    }


@router.post("/api/allocation-settings")
async def save_allocation_settings(payload: AllocationSettingsSaveRequest, session: AsyncSession = Depends(get_session)):
    try:
        sec, ter, _reserve = validate_global_percents(
            secondary=payload.secondary_allocation_percent,
            tertiary=payload.tertiary_allocation_percent,
        )
        ttl = validate_reserve_ttl_days(payload.reserve_ttl_days)
        for a in payload.accounts:
            validate_daily_limit(a.daily_limit)
    except ValueError as e:
        raise HTTPException(400, str(e))

    actor = payload.actor or "web-ui"
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    await upsert_global_allocation_settings(
        session,
        secondary_allocation_percent=sec,
        tertiary_allocation_percent=ter,
        reserve_ttl_days=ttl,
        actor=actor,
        comment=payload.comment,
        now=now,
    )

    # only save provided accounts
    for a in payload.accounts:
        # ensure account exists
        acc = await session.get(Account, int(a.account_id))
        if acc is None:
            raise HTTPException(404, f"Account {a.account_id} not found")
        await upsert_account_allocation_setting(
            session,
            account_id=int(a.account_id),
            daily_limit=a.daily_limit,
            actor=actor,
            comment=payload.comment,
            now=now,
        )

    await session.commit()
    return {"status": "ok"}
