from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings as app_settings
from app.db.models import (
    Account,
    AccountAllocationAudit,
    AccountDailyState,
    AccountVacancy,
    AllocationEvent,
    GlobalAllocationSettings,
    SelectorBreaker,
    Vacancy,
)
from app.hh_client.response_status import TERMINAL_STATUSES, ResponseStatus
from app.utils.time_utils import MSK_TZ

WINDOW_DAYS = 14
APPROX_NOTE = "approximation (see ADR-0003)"


def _utc_naive(now: datetime | None = None) -> datetime:
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now
    return now.astimezone(timezone.utc).replace(tzinfo=None)


def msk_day(now: datetime | None = None):
    now_utc = now or datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    return now_utc.astimezone(MSK_TZ).date()


def msk_day_bounds_utc_naive(day) -> tuple[datetime, datetime]:
    start_msk = datetime(day.year, day.month, day.day, tzinfo=MSK_TZ)
    end_msk = start_msk + timedelta(days=1)
    return (
        start_msk.astimezone(timezone.utc).replace(tzinfo=None),
        end_msk.astimezone(timezone.utc).replace(tzinfo=None),
    )


def window_days(today_msk, days: int = WINDOW_DAYS) -> list:
    return [today_msk - timedelta(days=offset) for offset in range(days - 1, -1, -1)]


async def _global_percents_for_day(session: AsyncSession, day) -> dict[str, Any]:
    """Snapshot from audit/global settings at end of MSK day (approx, best-effort)."""
    _start, end_utc = msk_day_bounds_utc_naive(day)
    row = (
        await session.execute(
            select(AccountAllocationAudit)
            .where(AccountAllocationAudit.entity == "global_allocation_settings")
            .where(AccountAllocationAudit.created_at < end_utc)
            .order_by(AccountAllocationAudit.created_at.desc(), AccountAllocationAudit.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if row and isinstance(row.new_value, dict):
        sec = row.new_value.get("secondary_allocation_percent")
        ter = row.new_value.get("tertiary_allocation_percent")
        if isinstance(sec, int) and isinstance(ter, int):
            reserve = 100 - sec - ter
            return {"secondary": sec, "tertiary": ter, "reserve": reserve, "source": "audit"}
    # fallback: current DB settings or config
    gs = (await session.execute(select(GlobalAllocationSettings).where(GlobalAllocationSettings.id == 1))).scalar_one_or_none()
    if gs is not None:
        sec = int(gs.secondary_allocation_percent)
        ter = int(gs.tertiary_allocation_percent)
        return {"secondary": sec, "tertiary": ter, "reserve": 100 - sec - ter, "source": "db_current"}
    sec = int(getattr(app_settings, "SECONDARY_ALLOCATION_PERCENT", 35))
    ter = int(getattr(app_settings, "TERTIARY_ALLOCATION_PERCENT", 35))
    return {"secondary": sec, "tertiary": ter, "reserve": 100 - sec - ter, "source": "config"}


def _target_split(remainder: int, sec_pct: int, ter_pct: int) -> dict[str, int]:
    # mirrors runtime intent: floor shares, reserve gets rest
    sec = int((remainder * sec_pct) // 100) if remainder > 0 else 0
    ter = int((remainder * ter_pct) // 100) if remainder > 0 else 0
    reserve = max(0, remainder - sec - ter)
    return {"secondary": sec, "tertiary": ter, "reserve": reserve}


async def compute_allocation_metrics(session: AsyncSession, *, now: datetime | None = None, days: int = WINDOW_DAYS) -> dict[str, Any]:
    now_utc = _utc_naive(now)
    today = msk_day(now_utc.replace(tzinfo=timezone.utc))
    days_list = window_days(today, days)
    start_day = days_list[0]
    start_utc, _ = msk_day_bounds_utc_naive(start_day)
    _, end_utc = msk_day_bounds_utc_naive(today)

    # assigned by bucket/day from events
    assign_rows = (await session.execute(
        select(
            AllocationEvent.bucket_date_msk,
            AllocationEvent.bucket,
            func.count(AllocationEvent.id),
        )
        .where(AllocationEvent.event_type == "bucket_assign")
        .where(AllocationEvent.bucket_date_msk >= start_day)
        .where(AllocationEvent.bucket_date_msk <= today)
        .group_by(AllocationEvent.bucket_date_msk, AllocationEvent.bucket)
    )).all()
    assigned: dict[str, dict[str, int]] = {}
    for day, bucket, cnt in assign_rows:
        day_key = str(day)
        assigned.setdefault(day_key, {})
        assigned[day_key][str(bucket)] = int(cnt or 0)

    # reserve created/expired/released
    reserve_created_rows = (await session.execute(
        select(AllocationEvent.bucket_date_msk, func.count(AllocationEvent.id))
        .where(AllocationEvent.event_type == "bucket_assign")
        .where(AllocationEvent.bucket == "reserve")
        .where(AllocationEvent.bucket_date_msk >= start_day)
        .where(AllocationEvent.bucket_date_msk <= today)
        .group_by(AllocationEvent.bucket_date_msk)
    )).all()
    reserve_created = {str(day): int(cnt or 0) for day, cnt in reserve_created_rows}

    reserve_expired_rows = (await session.execute(
        select(AllocationEvent.bucket_date_msk, func.count(AllocationEvent.id))
        .where(AllocationEvent.event_type == "reserve_expire")
        .where(AllocationEvent.bucket_date_msk >= start_day)
        .where(AllocationEvent.bucket_date_msk <= today)
        .group_by(AllocationEvent.bucket_date_msk)
    )).all()
    reserve_expired = {str(day): int(cnt or 0) for day, cnt in reserve_expired_rows}

    reserve_released_rows = (await session.execute(
        select(AllocationEvent.bucket_date_msk, func.count(AllocationEvent.id))
        .where(AllocationEvent.event_type == "bucket_release")
        .where(AllocationEvent.bucket == "reserve")
        .where(AllocationEvent.bucket_date_msk >= start_day)
        .where(AllocationEvent.bucket_date_msk <= today)
        .group_by(AllocationEvent.bucket_date_msk)
    )).all()
    reserve_released = {str(day): int(cnt or 0) for day, cnt in reserve_released_rows}

    # reserve_taken approximation:
    # distinct hh_id with reserve bucket_assign on day and a terminal AccountVacancy response after assign
    # and no reserve_expire/bucket_release for same hh_id between assign and response.
    reserve_assigns = (await session.execute(
        select(AllocationEvent.hh_id, AllocationEvent.bucket_date_msk, AllocationEvent.created_at)
        .where(AllocationEvent.event_type == "bucket_assign")
        .where(AllocationEvent.bucket == "reserve")
        .where(AllocationEvent.bucket_date_msk >= start_day)
        .where(AllocationEvent.bucket_date_msk <= today)
    )).all()
    reserve_taken: dict[str, int] = {str(d): 0 for d in days_list}
    for hh_id, day, assigned_at in reserve_assigns:
        # terminal response after assign
        resp = (await session.execute(
            select(AccountVacancy.response_date)
            .where(AccountVacancy.hh_id == hh_id)
            .where(AccountVacancy.response_status.in_(list(TERMINAL_STATUSES)))
            .where(AccountVacancy.response_date.is_not(None))
            .where(AccountVacancy.response_date >= assigned_at)
            .order_by(AccountVacancy.response_date.asc())
            .limit(1)
        )).scalar_one_or_none()
        if resp is None:
            continue
        # exclude if released/expired between assign and response
        # only reserve-related events (issue #38): reserve_expire or explicit reserve bucket_release
        released = (await session.execute(
            select(AllocationEvent.id)
            .where(AllocationEvent.hh_id == hh_id)
            .where(
                or_(
                    AllocationEvent.event_type == "reserve_expire",
                    and_(
                        AllocationEvent.event_type == "bucket_release",
                        AllocationEvent.bucket == "reserve",
                    ),
                )
            )
            .where(AllocationEvent.created_at >= assigned_at)
            .where(AllocationEvent.created_at <= resp)
            .limit(1)
        )).scalar_one_or_none()
        if released is not None:
            continue
        reserve_taken[str(day)] = reserve_taken.get(str(day), 0) + 1

    # usage/remaining by account/day from AccountDailyState
    states = (await session.execute(
        select(AccountDailyState, Account.tg_username)
        .join(Account, Account.id == AccountDailyState.account_id)
        .where(AccountDailyState.date >= start_day)
        .where(AccountDailyState.date <= today)
        .order_by(AccountDailyState.date.asc(), AccountDailyState.account_id.asc())
    )).all()
    usage_rows = []
    for st, username in states:
        limit = st.daily_limit
        done = int(st.done_count or 0)
        remaining = max(0, int(limit) - done) if limit is not None else None
        usage_rows.append({
            "day_msk": str(st.date),
            "account_id": int(st.account_id),
            "tg_username": username,
            "daily_limit": limit,
            "done_count": done,
            "remaining": remaining,
            "status": st.status,
        })

    # success/failed/unconfirmed by account/day from AccountVacancy
    outcome_rows = (await session.execute(
        select(
            AccountVacancy.account_id,
            Account.tg_username,
            AccountVacancy.response_status,
            AccountVacancy.response_date,
        )
        .join(Account, Account.id == AccountVacancy.account_id)
        .where(AccountVacancy.response_date.is_not(None))
        .where(AccountVacancy.response_date >= start_utc)
        .where(AccountVacancy.response_date < end_utc)
        .where(AccountVacancy.response_status.in_([
            ResponseStatus.SUCCESS.value,
            ResponseStatus.WO_SOPROVOD.value,
            "manual_confirmed",
            ResponseStatus.FAILED.value,
            ResponseStatus.UNCONFIRMED.value,
        ]))
    )).all()
    outcomes: dict[tuple[str, int], dict[str, Any]] = {}
    for account_id, username, status, response_date in outcome_rows:
        if response_date is None:
            continue
        aware = response_date.replace(tzinfo=timezone.utc)
        day_msk = str(aware.astimezone(MSK_TZ).date())
        key = (day_msk, int(account_id))
        if key not in outcomes:
            outcomes[key] = {
                "day_msk": day_msk,
                "account_id": int(account_id),
                "tg_username": username,
                "success": 0,
                "failed": 0,
                "unconfirmed": 0,
            }
        row = outcomes[key]
        if status in {ResponseStatus.SUCCESS.value, ResponseStatus.WO_SOPROVOD.value, "manual_confirmed"}:
            row["success"] += 1
        elif status == ResponseStatus.FAILED.value:
            row["failed"] += 1
        elif status == ResponseStatus.UNCONFIRMED.value:
            row["unconfirmed"] += 1

    # per-day metrics with underfill
    per_day = []
    for day in days_list:
        day_key = str(day)
        a = assigned.get(day_key, {})
        sec_assigned = int(a.get("secondary", 0))
        ter_assigned = int(a.get("tertiary", 0))
        res_assigned = int(a.get("reserve", 0))
        pri_assigned = int(a.get("primary", 0))
        r_total = sec_assigned + ter_assigned + res_assigned
        percents = await _global_percents_for_day(session, day)
        targets = _target_split(r_total, int(percents["secondary"]), int(percents["tertiary"]))
        per_day.append({
            "day_msk": day_key,
            "assigned": {
                "primary": pri_assigned,
                "secondary": sec_assigned,
                "tertiary": ter_assigned,
                "reserve": res_assigned,
                "unassigned": int(a.get("unassigned", 0)),
            },
            "targets_secondary_tertiary_reserve": targets,
            "target_percents_source": percents["source"],
            "target_percents": {"secondary": percents["secondary"], "tertiary": percents["tertiary"], "reserve": percents["reserve"]},
            "underfill": {
                "secondary": max(0, targets["secondary"] - sec_assigned),
                "tertiary": max(0, targets["tertiary"] - ter_assigned),
                "reserve": max(0, targets["reserve"] - res_assigned),
            },
            "reserve_created": int(reserve_created.get(day_key, 0)),
            "reserve_expired": int(reserve_expired.get(day_key, 0)),
            "reserve_released": int(reserve_released.get(day_key, 0)),
            "reserve_taken_approx": int(reserve_taken.get(day_key, 0)),
        })

    # coverage: actual vacancies with any terminal response or bucket_assign in window
    actual_total = (await session.execute(
        select(func.count(Vacancy.hh_id)).where(Vacancy.is_actual.is_(True))
    )).scalar_one()
    responded_actual = (await session.execute(
        select(func.count(func.distinct(AccountVacancy.hh_id)))
        .select_from(AccountVacancy)
        .join(Vacancy, Vacancy.hh_id == AccountVacancy.hh_id)
        .where(Vacancy.is_actual.is_(True))
        .where(AccountVacancy.response_date.is_not(None))
        .where(AccountVacancy.response_date >= start_utc)
        .where(AccountVacancy.response_date < end_utc)
        .where(AccountVacancy.response_status.in_(list(TERMINAL_STATUSES)))
    )).scalar_one()
    assigned_actual = (await session.execute(
        select(func.count(func.distinct(AllocationEvent.hh_id)))
        .select_from(AllocationEvent)
        .join(Vacancy, Vacancy.hh_id == AllocationEvent.hh_id)
        .where(Vacancy.is_actual.is_(True))
        .where(AllocationEvent.event_type == "bucket_assign")
        .where(AllocationEvent.bucket_date_msk >= start_day)
        .where(AllocationEvent.bucket_date_msk <= today)
    )).scalar_one()
    covered_actual = (await session.execute(
        select(func.count(func.distinct(Vacancy.hh_id)))
        .select_from(Vacancy)
        .where(Vacancy.is_actual.is_(True))
        .where(
            (Vacancy.hh_id.in_(
                select(AccountVacancy.hh_id)
                .where(AccountVacancy.response_date.is_not(None))
                .where(AccountVacancy.response_date >= start_utc)
                .where(AccountVacancy.response_date < end_utc)
                .where(AccountVacancy.response_status.in_(list(TERMINAL_STATUSES)))
            )) | (Vacancy.hh_id.in_(
                select(AllocationEvent.hh_id)
                .where(AllocationEvent.event_type == "bucket_assign")
                .where(AllocationEvent.bucket_date_msk >= start_day)
                .where(AllocationEvent.bucket_date_msk <= today)
            ))
        )
    )).scalar_one()

    actual_total_n = int(actual_total or 0)
    covered_n = int(covered_actual or 0)

    # breaker status
    breaker_rows = (await session.execute(
        select(SelectorBreaker).order_by(SelectorBreaker.triggered_at.desc(), SelectorBreaker.id.desc()).limit(50)
    )).scalars().all()
    breakers = [
        {
            "id": b.id,
            "subsystem": b.subsystem,
            "selector": b.selector,
            "status": b.status,
            "reason": b.reason,
            "triggered_at": b.triggered_at.isoformat() if b.triggered_at else None,
            "reset_at": b.reset_at.isoformat() if b.reset_at else None,
        }
        for b in breaker_rows
    ]
    open_response_breaker = any(b.subsystem == "response" and b.status == "open" for b in breaker_rows)

    # unconfirmed share (overall window)
    unconfirmed_total = sum(r["unconfirmed"] for r in outcomes.values())
    terminal_total = sum(r["success"] + r["failed"] + r["unconfirmed"] for r in outcomes.values())

    # first event date for "history since" note
    first_event = (await session.execute(
        select(func.min(AllocationEvent.created_at))
    )).scalar_one()

    return {
        "window_days": days,
        "today_msk": str(today),
        "from_msk": str(start_day),
        "to_msk": str(today),
        "history_note": "История allocation_events доступна с момента внедрения #13; backfill не делался.",
        "history_first_event_utc": first_event.isoformat() if first_event else None,
        "per_day": per_day,
        "usage_by_account_day": usage_rows,
        "outcomes_by_account_day": sorted(outcomes.values(), key=lambda x: (x["day_msk"], x["account_id"])),
        "totals": {
            "reserve_created": sum(int(reserve_created.get(str(d), 0)) for d in days_list),
            "reserve_expired": sum(int(reserve_expired.get(str(d), 0)) for d in days_list),
            "reserve_released": sum(int(reserve_released.get(str(d), 0)) for d in days_list),
            "reserve_taken_approx": sum(int(reserve_taken.get(str(d), 0)) for d in days_list),
            "unconfirmed": unconfirmed_total,
            "terminal_total": terminal_total,
            "unconfirmed_share": (unconfirmed_total / terminal_total) if terminal_total else None,
        },
        "coverage": {
            "actual_total": actual_total_n,
            "covered_actual": covered_n,
            "coverage_share": (covered_n / actual_total_n) if actual_total_n else None,
            "responded_actual_window": int(responded_actual or 0),
            "assigned_actual_window": int(assigned_actual or 0),
            "formula": "covered_actual / actual_total (actual vacancies with terminal response in window OR bucket_assign in window)",
            "approximation": True,
        },
        "breaker": {
            "open_response_breaker": open_response_breaker,
            "recent": breakers,
        },
        "formulas": {
            "assigned": "count(allocation_events event_type=bucket_assign, bucket_date_msk=day, bucket=bucket)",
            "reserve_taken": "approx: distinct hh_id with reserve bucket_assign and later terminal AccountVacancy.response_date before release/expire",
            "underfill": "max(0, target-assigned) for sec/ter/reserve using R=sec+ter+reserve assigned that day and percent snapshot (audit/db/config); estimate",
            "coverage": "actual vacancies with terminal response in window OR bucket_assign in window / actual_total",
        },
    }
