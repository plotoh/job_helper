from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings as app_settings
from app.db.models import (
    AccountAllocationAudit,
    AccountAllocationSettings,
    AllocationEvent,
    GlobalAllocationSettings,
)

MAX_DAILY_LIMIT = 100000


def _utc_naive_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def validate_daily_limit(value: int | None) -> int | None:
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError("daily_limit must be an integer")
    if value < 0 or value > MAX_DAILY_LIMIT:
        raise ValueError(f"daily_limit must be in 0..{MAX_DAILY_LIMIT}")
    return value


def validate_global_percents(*, secondary: int, tertiary: int) -> tuple[int, int, int]:
    for name, val in (("secondary", secondary), ("tertiary", tertiary)):
        if not isinstance(val, int) or isinstance(val, bool):
            raise ValueError(f"{name} percent must be an integer")
    if not (30 <= secondary <= 40):
        raise ValueError("SECONDARY_ALLOCATION_PERCENT must be in 30..40")
    if not (30 <= tertiary <= 40):
        raise ValueError("TERTIARY_ALLOCATION_PERCENT must be in 30..40")
    reserve = 100 - secondary - tertiary
    if not (20 <= reserve <= 40):
        raise ValueError("reserve percent must be in 20..40 (100-secondary-tertiary)")
    return secondary, tertiary, reserve


def validate_reserve_ttl_days(value: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError("RESERVE_TTL_DAYS must be an integer")
    if not (7 <= value <= 14):
        raise ValueError("RESERVE_TTL_DAYS must be in 7..14")
    return value


@dataclass(frozen=True)
class EffectiveGlobalAllocation:
    secondary_allocation_percent: int
    tertiary_allocation_percent: int
    reserve_percent: int
    reserve_ttl_days: int
    source: str  # db|config


async def get_global_allocation_settings(session: AsyncSession) -> GlobalAllocationSettings | None:
    return (await session.execute(select(GlobalAllocationSettings).where(GlobalAllocationSettings.id == 1))).scalar_one_or_none()


async def get_effective_global_allocation(session: AsyncSession) -> EffectiveGlobalAllocation:
    row = await get_global_allocation_settings(session)
    if row is not None:
        sec, ter, reserve = validate_global_percents(
            secondary=int(row.secondary_allocation_percent),
            tertiary=int(row.tertiary_allocation_percent),
        )
        ttl = validate_reserve_ttl_days(int(row.reserve_ttl_days))
        return EffectiveGlobalAllocation(sec, ter, reserve, ttl, "db")

    sec = int(getattr(app_settings, "SECONDARY_ALLOCATION_PERCENT", 35))
    ter = int(getattr(app_settings, "TERTIARY_ALLOCATION_PERCENT", 35))
    sec, ter, reserve = validate_global_percents(secondary=sec, tertiary=ter)
    ttl = validate_reserve_ttl_days(int(getattr(app_settings, "RESERVE_TTL_DAYS", 10)))
    return EffectiveGlobalAllocation(sec, ter, reserve, ttl, "config")


async def upsert_global_allocation_settings(
    session: AsyncSession,
    *,
    secondary_allocation_percent: int,
    tertiary_allocation_percent: int,
    reserve_ttl_days: int,
    actor: str | None,
    comment: str | None = None,
    now: datetime | None = None,
) -> GlobalAllocationSettings:
    sec, ter, _reserve = validate_global_percents(secondary=secondary_allocation_percent, tertiary=tertiary_allocation_percent)
    ttl = validate_reserve_ttl_days(reserve_ttl_days)
    now_utc = _utc_naive_now() if now is None else now
    row = await get_global_allocation_settings(session)
    old_value = None
    if row is None:
        row = GlobalAllocationSettings(
            id=1,
            secondary_allocation_percent=sec,
            tertiary_allocation_percent=ter,
            reserve_ttl_days=ttl,
            created_at=now_utc,
            updated_at=now_utc,
            updated_by=actor,
        )
        session.add(row)
    else:
        old_value = {
            "secondary_allocation_percent": row.secondary_allocation_percent,
            "tertiary_allocation_percent": row.tertiary_allocation_percent,
            "reserve_ttl_days": row.reserve_ttl_days,
        }
        row.secondary_allocation_percent = sec
        row.tertiary_allocation_percent = ter
        row.reserve_ttl_days = ttl
        row.updated_at = now_utc
        row.updated_by = actor

    new_value = {
        "secondary_allocation_percent": sec,
        "tertiary_allocation_percent": ter,
        "reserve_ttl_days": ttl,
    }
    session.add(AccountAllocationAudit(
        created_at=now_utc,
        actor=actor,
        account_id=None,
        entity="global_allocation_settings",
        old_value=old_value,
        new_value=new_value,
        comment=comment,
    ))
    await session.flush()
    return row


async def get_account_allocation_settings_map(session: AsyncSession, account_ids: list[int]) -> dict[int, AccountAllocationSettings]:
    if not account_ids:
        return {}
    rows = (await session.execute(
        select(AccountAllocationSettings).where(AccountAllocationSettings.account_id.in_(account_ids))
    )).scalars().all()
    return {int(r.account_id): r for r in rows}


async def upsert_account_allocation_setting(
    session: AsyncSession,
    *,
    account_id: int,
    daily_limit: int | None,
    actor: str | None,
    comment: str | None = None,
    now: datetime | None = None,
) -> AccountAllocationSettings:
    daily_limit = validate_daily_limit(daily_limit)
    now_utc = _utc_naive_now() if now is None else now
    row = (await session.execute(
        select(AccountAllocationSettings).where(AccountAllocationSettings.account_id == account_id)
    )).scalar_one_or_none()
    old_value = None
    if row is None:
        row = AccountAllocationSettings(
            account_id=account_id,
            daily_limit=daily_limit,
            created_at=now_utc,
            updated_at=now_utc,
            updated_by=actor,
        )
        session.add(row)
    else:
        old_value = {"daily_limit": row.daily_limit}
        row.daily_limit = daily_limit
        row.updated_at = now_utc
        row.updated_by = actor

    session.add(AccountAllocationAudit(
        created_at=now_utc,
        actor=actor,
        account_id=account_id,
        entity="account_allocation_settings",
        old_value=old_value,
        new_value={"daily_limit": daily_limit},
        comment=comment,
    ))
    await session.flush()
    return row


async def record_allocation_event(
    session: AsyncSession,
    *,
    hh_id: str,
    account_id: int | None,
    event_type: str,
    bucket: str | None,
    bucket_date_msk,
    payload: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> None:
    session.add(AllocationEvent(
        hh_id=hh_id,
        account_id=account_id,
        event_type=event_type,
        bucket=bucket,
        bucket_date_msk=bucket_date_msk,
        created_at=_utc_naive_now() if now is None else now,
        payload=payload,
    ))
