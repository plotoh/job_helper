from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import and_, case, not_, or_, select, text, update
from sqlalchemy import select as sa_select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.models import (
    Account,
    AccountDailyState,
    AccountVacancy,
    AllocationEvent,
    GlobalAllocationSettings,
    SelectorBreaker,
    Vacancy,
    VacancyLease,
)
from app.db.repositories.account_state_repo import is_auth_pause_state
from app.hh_client.response_status import PENDING_STATUS, TERMINAL_STATUSES, ResponseStatus
from app.utils.time_utils import MSK_TZ


def claim_lease_minutes() -> int:
    """Короткая аренда на время попытки (issue #10): 30–60 минут, дефолт 45."""
    raw = getattr(settings, "CLAIM_LEASE_MINUTES", 45)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = 45
    return min(60, max(30, value))


def _as_utc_naive(now: datetime) -> datetime:
    if now.tzinfo is None:
        return now
    return now.astimezone(timezone.utc).replace(tzinfo=None)


def _msk_day_end_utc_naive(moment_utc_naive: datetime) -> datetime:
    aware = moment_utc_naive.replace(tzinfo=timezone.utc)
    msk = aware.astimezone(MSK_TZ)
    end_msk = msk.replace(hour=23, minute=59, second=59, microsecond=999999)
    return end_msk.astimezone(timezone.utc).replace(tzinfo=None)


def success_followup_cooldown_until(now: datetime) -> datetime:
    now_utc = _as_utc_naive(now)
    hours = int(getattr(settings, "SUCCESS_FOLLOWUP_COOLDOWN_HOURS", 72))
    return now_utc + timedelta(hours=max(0, hours))


def failure_cooldown_until(now: datetime) -> datetime:
    """24h + запрет того же календарного дня МСК (issue #11)."""
    now_utc = _as_utc_naive(now)
    hours = int(getattr(settings, "ACCOUNT_VACANCY_COOLDOWN_HOURS", 24))
    return max(now_utc + timedelta(hours=max(0, hours)), _msk_day_end_utc_naive(now_utc))


def _freshness_expr(now_utc: datetime):
    # Freshness relative to injected now (not DB CURRENT_TIMESTAMP).
    return case(
        (Vacancy.created_at >= (now_utc - timedelta(days=1)), 100),
        (Vacancy.created_at >= (now_utc - timedelta(days=2)), 90),
        (Vacancy.created_at >= (now_utc - timedelta(days=3)), 85),
        (Vacancy.created_at >= (now_utc - timedelta(days=4)), 75),
        (Vacancy.created_at >= (now_utc - timedelta(days=5)), 56),
        (Vacancy.created_at >= (now_utc - timedelta(days=6)), 38),
        (Vacancy.created_at >= (now_utc - timedelta(days=7)), 19),
        else_=0,
    )


def _today_msk(now_utc: datetime):
    aware = now_utc.replace(tzinfo=timezone.utc) if now_utc.tzinfo is None else now_utc.astimezone(timezone.utc)
    return aware.astimezone(MSK_TZ).date()


BUCKET_UNASSIGNED = "unassigned"
BUCKET_PRIMARY = "primary"
BUCKET_SECONDARY = "secondary"
BUCKET_TERTIARY = "tertiary"
BUCKET_RESERVE = "reserve"
ACTIVE_BUCKETS = {BUCKET_PRIMARY, BUCKET_SECONDARY, BUCKET_TERTIARY, BUCKET_RESERVE}


def allocation_percents() -> tuple[int, int, int]:
    """Return (secondary, tertiary, reserve) after validation (issue #12)."""
    sec = int(getattr(settings, "SECONDARY_ALLOCATION_PERCENT", 35))
    ter = int(getattr(settings, "TERTIARY_ALLOCATION_PERCENT", 35))
    if not (30 <= sec <= 40):
        raise ValueError("SECONDARY_ALLOCATION_PERCENT must be in 30..40")
    if not (30 <= ter <= 40):
        raise ValueError("TERTIARY_ALLOCATION_PERCENT must be in 30..40")
    reserve = 100 - sec - ter
    if not (20 <= reserve <= 40):
        raise ValueError("reserve percent must be in 20..40 (100-secondary-tertiary)")
    return sec, ter, reserve


def reserve_ttl_days() -> int:
    raw = int(getattr(settings, "RESERVE_TTL_DAYS", 10))
    if not (7 <= raw <= 14):
        raise ValueError("RESERVE_TTL_DAYS must be in 7..14")
    return raw


async def _effective_allocation_percents(session: AsyncSession) -> tuple[int, int, int]:
    row = (await session.execute(select(GlobalAllocationSettings).where(GlobalAllocationSettings.id == 1))).scalar_one_or_none()
    if row is None:
        return allocation_percents()
    sec = int(row.secondary_allocation_percent)
    ter = int(row.tertiary_allocation_percent)
    if not (30 <= sec <= 40) or not (30 <= ter <= 40):
        return allocation_percents()
    reserve = 100 - sec - ter
    if not (20 <= reserve <= 40):
        return allocation_percents()
    return sec, ter, reserve


async def _effective_reserve_ttl_days(session: AsyncSession) -> int:
    row = (await session.execute(select(GlobalAllocationSettings).where(GlobalAllocationSettings.id == 1))).scalar_one_or_none()
    if row is None:
        return reserve_ttl_days()
    raw = int(row.reserve_ttl_days)
    if not (7 <= raw <= 14):
        return reserve_ttl_days()
    return raw


def _reserve_release_utc(now_utc: datetime, ttl_days: int | None = None) -> datetime:
    # TTL is counted in calendar days from assignment moment (UTC-naive storage).
    days = reserve_ttl_days() if ttl_days is None else int(ttl_days)
    return _as_utc_naive(now_utc) + timedelta(days=days)


async def _remaining_limit(session: AsyncSession, account_id: int, today_msk) -> tuple[bool, int]:
    state = (
        await session.execute(
            select(AccountDailyState).where(
                AccountDailyState.account_id == account_id,
                AccountDailyState.date == today_msk,
            )
        )
    ).scalar_one_or_none()
    if state is None or state.daily_limit is None:
        return False, 0
    if state.status == "completed" or is_auth_pause_state(state):
        return False, 0
    remaining = max(0, int(state.daily_limit) - int(state.done_count or 0))
    return remaining > 0, remaining


async def _resolve_primary(session: AsyncSession) -> Optional[Account]:
    accounts = list(
        (
            await session.execute(
                select(Account).where(Account.is_enabled.is_(True)).order_by(Account.id)
            )
        ).scalars().all()
    )
    if not accounts:
        return None
    primary_username = (settings.PRIMARY_ACCOUNT_USERNAME or settings.TG_USERNAME or "").lstrip("@").strip()
    if primary_username:
        for acc in accounts:
            if (acc.tg_username or "").lstrip("@") == primary_username:
                return acc
    return accounts[0]


async def release_expired_reserve(
    session: AsyncSession,
    *,
    now: datetime,
    commit: bool = False,
) -> list[str]:
    """Return expired reserve vacancies to the pool (issue #12).

    Marks them as unassigned for today (bucket_date_msk=today) so the same pass
    does not immediately re-assign them back into reserve.
    """
    now_utc = _as_utc_naive(now)
    today_msk = _today_msk(now_utc)
    stmt = (
        update(VacancyLease)
        .where(VacancyLease.allocation_bucket == BUCKET_RESERVE)
        .where(VacancyLease.reserved_until.is_not(None))
        .where(VacancyLease.reserved_until <= now_utc)
        .values(
            allocation_bucket=BUCKET_UNASSIGNED,
            bucket_date_msk=today_msk,
            reserved_until=None,
        )
        .returning(VacancyLease.hh_id)
    )
    released = list((await session.execute(stmt)).scalars().all())
    for hh_id in released:
        session.add(AllocationEvent(
            hh_id=str(hh_id),
            account_id=None,
            event_type="reserve_expire",
            bucket=BUCKET_UNASSIGNED,
            bucket_date_msk=today_msk,
            created_at=now_utc,
            payload={"from_bucket": BUCKET_RESERVE, "reason": "ttl_expired"},
        ))
    if commit:
        await session.commit()
    return released


async def _enabled_accounts_ordered(session: AsyncSession) -> list[Account]:
    return list(
        (
            await session.execute(
                select(Account).where(Account.is_enabled.is_(True)).order_by(Account.id)
            )
        ).scalars().all()
    )


def _global_pool_stmt(*, now_utc: datetime):
    freshness_expr: Any = _freshness_expr(now_utc)
    unconfirmed_anywhere = (
        sa_select(AccountVacancy.hh_id)
        .where(AccountVacancy.hh_id == Vacancy.hh_id)
        .where(AccountVacancy.response_status == ResponseStatus.UNCONFIRMED.value)
        .exists()
    )
    lease_manual_review = (
        sa_select(VacancyLease.hh_id)
        .where(VacancyLease.hh_id == Vacancy.hh_id)
        .where(VacancyLease.manual_review.is_(True))
        .correlate(Vacancy)
        .exists()
    )
    lease_next_attempt_block = (
        sa_select(VacancyLease.hh_id)
        .where(VacancyLease.hh_id == Vacancy.hh_id)
        .where(VacancyLease.next_attempt_at.is_not(None))
        .where(VacancyLease.next_attempt_at > now_utc)
        .correlate(Vacancy)
        .exists()
    )
    lease_exists = (
        sa_select(VacancyLease.hh_id)
        .where(VacancyLease.hh_id == Vacancy.hh_id)
        .correlate(Vacancy)
        .exists()
    )
    lease_success_limit_reached = (
        sa_select(VacancyLease.hh_id)
        .where(VacancyLease.hh_id == Vacancy.hh_id)
        .where(VacancyLease.confirmed_success_count >= settings.MAX_USES_PER_VACANCY)
        .correlate(Vacancy)
        .exists()
    )
    return (
        sa_select(Vacancy.hh_id)
        .where(Vacancy.is_actual.is_(True))
        .where(Vacancy.used_count < settings.MAX_USES_PER_VACANCY)
        .where(lease_exists)
        .where(not_(unconfirmed_anywhere))
        .where(not_(lease_manual_review))
        .where(not_(lease_next_attempt_block))
        .where(not_(lease_success_limit_reached))
        .order_by(Vacancy.score.desc(), freshness_expr.desc(), Vacancy.created_at.desc(), Vacancy.hh_id.asc())
    )


async def _lock_bucket_assignment(session: AsyncSession, *, today_msk) -> None:
    """Serialize bucket assignment per MSK day (issue #31).

    PostgreSQL: transaction-level advisory lock keyed by day.
    SQLite: no-op (single-writer in practice; concurrent in-process writers are not supported).
    """
    bind = session.get_bind()
    dialect_name = bind.dialect.name if bind is not None else ""
    if dialect_name != "postgresql":
        return
    key = int(today_msk.strftime("%Y%m%d"))
    await session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": key})


async def ensure_daily_buckets(
    session: AsyncSession,
    *,
    now: datetime,
    commit: bool = False,
) -> dict[str, int]:
    """Assign daily allocation buckets for unassigned/releasable vacancies (issue #12)."""
    now_utc = _as_utc_naive(now)
    today_msk = _today_msk(now_utc)
    await _lock_bucket_assignment(session, today_msk=today_msk)
    sec_pct, ter_pct, reserve_pct = await _effective_allocation_percents(session)
    ttl_days = await _effective_reserve_ttl_days(session)
    _ = reserve_pct  # validated; reserve is the remainder bucket

    await release_expired_reserve(session, now=now_utc, commit=False)

    # Release stale non-reserve buckets from previous days (keep today's buckets stable).
    stale_rows = list((await session.execute(
        sa_select(VacancyLease.hh_id, VacancyLease.allocation_bucket, VacancyLease.bucket_date_msk)
        .where(VacancyLease.allocation_bucket.in_([BUCKET_PRIMARY, BUCKET_SECONDARY, BUCKET_TERTIARY]))
        .where(VacancyLease.bucket_date_msk.is_not(None))
        .where(VacancyLease.bucket_date_msk != today_msk)
    )).all())
    if stale_rows:
        await session.execute(
            update(VacancyLease)
            .where(VacancyLease.hh_id.in_([r.hh_id for r in stale_rows]))
            .values(allocation_bucket=BUCKET_UNASSIGNED, bucket_date_msk=None, reserved_until=None)
        )
        for r in stale_rows:
            session.add(AllocationEvent(
                hh_id=str(r.hh_id),
                account_id=None,
                event_type="bucket_release",
                bucket=BUCKET_UNASSIGNED,
                bucket_date_msk=today_msk,
                created_at=now_utc,
                payload={"from_bucket": str(r.allocation_bucket), "from_bucket_date_msk": str(r.bucket_date_msk) if r.bucket_date_msk else None, "reason": "new_msk_day"},
            ))
    # Reserve from previous days remains reserve (claimable after formation day) until TTL expiry.
    # Expired reserve was already returned to unassigned by release_expired_reserve().

    pool_ids = list((await session.execute(_global_pool_stmt(now_utc=now_utc))).scalars().all())
    if not pool_ids:
        if commit:
            await session.commit()
        return {"primary": 0, "secondary": 0, "tertiary": 0, "reserve": 0}

    # Active reserve stays in reserve bucket until TTL expiry; don't reshuffle it into today's slices.
    active_reserve_ids = set(
        (await session.execute(
            select(VacancyLease.hh_id)
            .where(VacancyLease.hh_id.in_(pool_ids))
            .where(VacancyLease.allocation_bucket == BUCKET_RESERVE)
            .where(VacancyLease.reserved_until.is_not(None))
            .where(VacancyLease.reserved_until > now_utc)
        )).scalars().all()
    )
    distributable_ids = [hh_id for hh_id in pool_ids if hh_id not in active_reserve_ids]

    primary = await _resolve_primary(session)
    primary_ok = False
    primary_remaining = 0
    primary_limit_for_slice = 0
    if primary is not None:
        primary_ok, primary_remaining = await _remaining_limit(session, primary.id, today_msk)
        st = (await session.execute(
            select(AccountDailyState).where(AccountDailyState.account_id == primary.id, AccountDailyState.date == today_msk)
        )).scalar_one_or_none()
        if st is not None:
            if st.daily_limit is None:
                primary_limit_for_slice = 10**9
            else:
                primary_limit_for_slice = max(0, int(st.daily_limit) - int(st.done_count or 0))
        else:
            primary_limit_for_slice = 10**9
        primary_remaining = primary_remaining if primary_ok else 0
    # Do not override buckets already assigned for today, and do not rewrite active reserve.
    assigned_rows = (await session.execute(
        select(VacancyLease.hh_id, VacancyLease.allocation_bucket, VacancyLease.bucket_date_msk)
        .where(VacancyLease.hh_id.in_(pool_ids))
        .where(
            or_(
                and_(
                    VacancyLease.bucket_date_msk == today_msk,
                    VacancyLease.allocation_bucket.in_([BUCKET_PRIMARY, BUCKET_SECONDARY, BUCKET_TERTIARY, BUCKET_RESERVE, BUCKET_UNASSIGNED]),
                ),
                and_(
                    VacancyLease.allocation_bucket == BUCKET_RESERVE,
                    VacancyLease.reserved_until.is_not(None),
                ),
            )
        )
    )).all()
    existing_assigned = {row.hh_id: row.allocation_bucket for row in assigned_rows}

    accounts = await _enabled_accounts_ordered(session)
    non_primary = [a for a in accounts if primary is None or a.id != primary.id]
    secondary = non_primary[0] if len(non_primary) >= 1 else None
    tertiary = non_primary[1] if len(non_primary) >= 2 else None

    # P1/#28: subtract already-assigned-today vacancies from capacity to prevent over-assignment.
    # Avoid double-counting with done_count: exclude vacancies already terminal-responded by the
    # bucket owner (their attempt is already reflected in AccountDailyState.done_count).
    bucket_owner = {
        BUCKET_PRIMARY: primary.id if primary is not None else None,
        BUCKET_SECONDARY: secondary.id if secondary is not None else None,
        BUCKET_TERTIARY: tertiary.id if tertiary is not None else None,
    }
    assigned_today_counts = {BUCKET_PRIMARY: 0, BUCKET_SECONDARY: 0, BUCKET_TERTIARY: 0}
    today_rows = [
        row for row in assigned_rows
        if row.bucket_date_msk == today_msk and row.allocation_bucket in assigned_today_counts
    ]
    terminal_hh_ids_by_account: dict[int, set[str]] = {}
    owner_ids = {aid for aid in bucket_owner.values() if aid is not None}
    if today_rows and owner_ids:
        hh_ids = [row.hh_id for row in today_rows]
        term_rows = (await session.execute(
            select(AccountVacancy.account_id, AccountVacancy.hh_id)
            .where(AccountVacancy.account_id.in_(owner_ids))
            .where(AccountVacancy.hh_id.in_(hh_ids))
            .where(AccountVacancy.response_status.in_(TERMINAL_STATUSES))
        )).all()
        for aid, hh_id in term_rows:
            terminal_hh_ids_by_account.setdefault(int(aid), set()).add(str(hh_id))
    for row in today_rows:
        owner_id = bucket_owner.get(str(row.allocation_bucket))
        if owner_id is not None and row.hh_id in terminal_hh_ids_by_account.get(int(owner_id), set()):
            continue
        bucket = str(row.allocation_bucket)
        if bucket in assigned_today_counts:
            assigned_today_counts[bucket] += 1

    # Keep primary bucket identity even when primary is temporarily unavailable (issue #12).
    # P1 fix: do not over-assign when new vacancies appear during the day.
    unassigned_today_ids = [hh_id for hh_id in distributable_ids if hh_id not in existing_assigned]
    primary_capacity = max(0, primary_limit_for_slice - assigned_today_counts.get(BUCKET_PRIMARY, 0))
    primary_slice_n = min(len(unassigned_today_ids), primary_capacity)
    primary_slice = unassigned_today_ids[:primary_slice_n]
    remainder = unassigned_today_ids[primary_slice_n:]

    secondary_remaining = 0
    tertiary_remaining = 0
    if secondary is not None:
        ok, rem = await _remaining_limit(session, secondary.id, today_msk)
        secondary_remaining = rem if ok else 0
    if tertiary is not None:
        ok, rem = await _remaining_limit(session, tertiary.id, today_msk)
        tertiary_remaining = rem if ok else 0
    secondary_capacity = max(0, secondary_remaining - assigned_today_counts.get(BUCKET_SECONDARY, 0))
    tertiary_capacity = max(0, tertiary_remaining - assigned_today_counts.get(BUCKET_TERTIARY, 0))

    secondary_target = int((len(remainder) * sec_pct) // 100) if remainder else 0
    tertiary_target = int((len(remainder) * ter_pct) // 100) if remainder else 0
    secondary_n = min(secondary_target, secondary_capacity, len(remainder))
    tertiary_n = min(tertiary_target, tertiary_capacity, max(0, len(remainder) - secondary_n))

    secondary_slice = remainder[:secondary_n]
    tertiary_slice = remainder[secondary_n:secondary_n + tertiary_n]
    reserve_slice = remainder[secondary_n + tertiary_n:]

    async def _assign(hh_ids: list[str], bucket: str) -> int:
        n = 0
        for hh_id in hh_ids:
            if hh_id in existing_assigned:
                continue
            values = {
                "allocation_bucket": bucket,
                "bucket_date_msk": today_msk,
                "reserved_until": _reserve_release_utc(now_utc, ttl_days) if bucket == BUCKET_RESERVE else None,
            }
            stmt = (
                update(VacancyLease)
                .where(VacancyLease.hh_id == hh_id)
                .where(
                    or_(
                        VacancyLease.bucket_date_msk.is_(None),
                        VacancyLease.bucket_date_msk != today_msk,
                        VacancyLease.allocation_bucket == BUCKET_UNASSIGNED,
                    )
                )
                .values(**values)
            )
            res = await session.execute(stmt)
            rowcount = int(getattr(res, "rowcount", 0) or 0)
            if rowcount:
                n += rowcount
                existing_assigned[hh_id] = bucket
                session.add(AllocationEvent(
                    hh_id=str(hh_id),
                    account_id=None,
                    event_type="bucket_assign",
                    bucket=bucket,
                    bucket_date_msk=today_msk,
                    created_at=now_utc,
                    payload={"source": "ensure_daily_buckets"},
                ))
        return n

    assigned_primary = await _assign(primary_slice, BUCKET_PRIMARY)
    assigned_secondary = await _assign(secondary_slice, BUCKET_SECONDARY) if secondary is not None else 0
    assigned_tertiary = await _assign(tertiary_slice, BUCKET_TERTIARY) if tertiary is not None else 0
    # If there is no secondary/tertiary account, spill remainder to reserve (not lost).
    assigned_reserve = await _assign(reserve_slice, BUCKET_RESERVE)

    if commit:
        await session.commit()
    return {
        "primary": assigned_primary,
        "secondary": assigned_secondary,
        "tertiary": assigned_tertiary,
        "reserve": assigned_reserve,
    }


def _bucket_for_account(*, account_id: int, primary: Optional[Account], non_primary: list[Account]) -> Optional[str]:
    if primary is not None and account_id == primary.id:
        return BUCKET_PRIMARY
    if len(non_primary) >= 1 and account_id == non_primary[0].id:
        return BUCKET_SECONDARY
    if len(non_primary) >= 2 and account_id == non_primary[1].id:
        return BUCKET_TERTIARY
    return None


def _eligible_vacancy_ids_stmt(*, account_id: int, now_utc: datetime, allowed_buckets: set[str] | None = None, today_msk=None):
    freshness_expr: Any = _freshness_expr(now_utc)
    pending_cutoff = now_utc - timedelta(minutes=settings.PENDING_TTL_MINUTES)

    responded = (
        sa_select(AccountVacancy.hh_id)
        .where(AccountVacancy.hh_id == Vacancy.hh_id)
        .where(AccountVacancy.account_id == account_id)
        .where(
            or_(
                AccountVacancy.response_status.in_(TERMINAL_STATUSES),
                AccountVacancy.response_status.is_(None),
                and_(
                    AccountVacancy.response_status == PENDING_STATUS,
                    AccountVacancy.response_date >= pending_cutoff,
                ),
            )
        )
        .exists()
    )
    cooldown = (
        sa_select(AccountVacancy.hh_id)
        .where(AccountVacancy.account_id == account_id)
        .where(AccountVacancy.hh_id == Vacancy.hh_id)
        .where(AccountVacancy.cooldown_until.is_not(None))
        .where(AccountVacancy.cooldown_until > now_utc)
        .exists()
    )
    unconfirmed_anywhere = (
        sa_select(AccountVacancy.hh_id)
        .where(AccountVacancy.hh_id == Vacancy.hh_id)
        .where(AccountVacancy.response_status == ResponseStatus.UNCONFIRMED.value)
        .exists()
    )
    lease_manual_review = (
        sa_select(VacancyLease.hh_id)
        .where(VacancyLease.hh_id == Vacancy.hh_id)
        .where(VacancyLease.manual_review.is_(True))
        .correlate(Vacancy)
        .exists()
    )
    lease_next_attempt_block = (
        sa_select(VacancyLease.hh_id)
        .where(VacancyLease.hh_id == Vacancy.hh_id)
        .where(VacancyLease.next_attempt_at.is_not(None))
        .where(VacancyLease.next_attempt_at > now_utc)
        .correlate(Vacancy)
        .exists()
    )
    lease_claim_active = (
        sa_select(VacancyLease.hh_id)
        .where(VacancyLease.hh_id == Vacancy.hh_id)
        .where(VacancyLease.claim_lease_until.is_not(None))
        .where(VacancyLease.claim_lease_until > now_utc)
        .correlate(Vacancy)
        .exists()
    )

    lease_success_limit_reached = (
        sa_select(VacancyLease.hh_id)
        .where(VacancyLease.hh_id == Vacancy.hh_id)
        .where(VacancyLease.confirmed_success_count >= settings.MAX_USES_PER_VACANCY)
        .correlate(Vacancy)
        .exists()
    )

    stmt = (
        sa_select(Vacancy.hh_id)
        .join(VacancyLease, VacancyLease.hh_id == Vacancy.hh_id)
        .where(Vacancy.is_actual.is_(True))
        .where(Vacancy.used_count < settings.MAX_USES_PER_VACANCY)
        .where(not_(responded))
        .where(not_(cooldown))
        .where(not_(unconfirmed_anywhere))
        .where(not_(lease_manual_review))
        .where(not_(lease_next_attempt_block))
        .where(not_(lease_claim_active))
        .where(not_(lease_success_limit_reached))
    )
    if allowed_buckets is not None:
        stmt = stmt.where(VacancyLease.allocation_bucket.in_(allowed_buckets))
    # Reserve is never processed on formation day (issue #12).
    if today_msk is not None:
        stmt = stmt.where(
            or_(
                VacancyLease.allocation_bucket != BUCKET_RESERVE,
                VacancyLease.bucket_date_msk.is_(None),
                VacancyLease.bucket_date_msk < today_msk,
            )
        )
    stmt = stmt.order_by(Vacancy.score.desc(), freshness_expr.desc(), Vacancy.created_at.desc(), Vacancy.hh_id.asc())
    return stmt


async def select_and_claim(
    session: AsyncSession,
    account_id: int,
    now: datetime,
    *,
    lease_minutes: int | None = None,
    commit: bool = True,
) -> Optional[Vacancy]:
    """Select and atomically claim next vacancy for account (issue #9/#10/#12)."""
    now_utc = _as_utc_naive(now)
    lease_minutes = claim_lease_minutes() if lease_minutes is None else min(60, max(30, int(lease_minutes)))

    async def _finish(result: Optional[Vacancy]) -> Optional[Vacancy]:
        if commit:
            await session.commit()
            if result is not None:
                await session.refresh(result)
        return result

    # Release expired claims before selection (issue #10).
    await release_expired_claims(session, now=now_utc, commit=False)
    # Assign/release daily buckets (issue #12).
    await ensure_daily_buckets(session, now=now_utc, commit=False)

    breaker_open = await session.execute(
        select(SelectorBreaker.id)
        .where(SelectorBreaker.subsystem == "response", SelectorBreaker.status == "open")
        .limit(1)
    )
    if breaker_open.scalar_one_or_none() is not None:
        return await _finish(None)

    account = await session.get(Account, account_id)
    if account is None or not account.is_enabled:
        return await _finish(None)

    today_msk = _today_msk(now_utc)
    ok, _remaining = await _remaining_limit(session, account_id, today_msk)
    if not ok:
        return await _finish(None)

    primary = await _resolve_primary(session)
    is_primary = primary is not None and primary.id == account_id
    primary_ok, _primary_remaining = (False, 0)
    if primary is not None:
        primary_ok, _primary_remaining = await _remaining_limit(session, primary.id, today_msk)

    allowed_buckets: set[str] = {BUCKET_UNASSIGNED, BUCKET_PRIMARY, BUCKET_SECONDARY, BUCKET_TERTIARY, BUCKET_RESERVE}

    excluded: set[str] = set()
    # Dynamic primary-priority exclusion: while primary is available, other accounts
    # must not take primary's current eligible remainder (issue #9/#12).
    # Policy: exclude only PRIMARY/UNASSIGNED eligible-for-primary candidates within
    # primary remaining limit; reserve is handled by reserve rules/formation-day guard.
    if not is_primary and primary is not None and primary_ok and _primary_remaining > 0:
        primary_slice_stmt = _eligible_vacancy_ids_stmt(
            account_id=primary.id,
            now_utc=now_utc,
            allowed_buckets={BUCKET_PRIMARY, BUCKET_UNASSIGNED},
            today_msk=today_msk,
        ).limit(_primary_remaining)
        excluded = set((await session.execute(primary_slice_stmt)).scalars().all())

    candidate_stmt = _eligible_vacancy_ids_stmt(
        account_id=account_id,
        now_utc=now_utc,
        allowed_buckets=allowed_buckets,
        today_msk=today_msk,
    ).limit(100)
    candidate_ids = list((await session.execute(candidate_stmt)).scalars().all())
    if excluded and not primary_ok:
        excluded = set()
    if excluded:
        candidate_ids = [hh_id for hh_id in candidate_ids if hh_id not in excluded]

    for hh_id in candidate_ids:
        claim_stmt = (
            update(VacancyLease)
            .where(VacancyLease.hh_id == hh_id)
            .where(VacancyLease.manual_review.is_(False))
            .where(
                or_(
                    VacancyLease.next_attempt_at.is_(None),
                    VacancyLease.next_attempt_at <= now_utc,
                )
            )
            .where(
                or_(
                    VacancyLease.claim_lease_until.is_(None),
                    VacancyLease.claim_lease_until <= now_utc,
                )
            )
            .values(
                claimed_by_account_id=account_id,
                claimed_at=now_utc,
                # 45-min claim lease; heartbeat extends it (issue #10).
                claim_lease_until=now_utc + timedelta(minutes=lease_minutes),
            )
            .returning(VacancyLease.hh_id)
        )
        claimed = (await session.execute(claim_stmt)).scalar_one_or_none()
        if claimed is None:
            continue

        vacancy = (
            await session.execute(select(Vacancy).where(Vacancy.hh_id == claimed))
        ).scalar_one_or_none()
        if vacancy is None:
            return await _finish(None)
        return await _finish(vacancy)

    return await _finish(None)


async def heartbeat_claim(
    session: AsyncSession,
    *,
    hh_id: str,
    account_id: int,
    now: datetime,
    lease_minutes: int | None = None,
    commit: bool = False,
) -> bool:
    """Продлевает активную claim-аренду во время работы браузера (issue #10)."""
    now_utc = _as_utc_naive(now)
    lease_minutes = claim_lease_minutes() if lease_minutes is None else min(60, max(30, int(lease_minutes)))
    stmt = (
        update(VacancyLease)
        .where(VacancyLease.hh_id == hh_id)
        .where(VacancyLease.claimed_by_account_id == account_id)
        .where(VacancyLease.claim_lease_until.is_not(None))
        .where(VacancyLease.claim_lease_until > now_utc)
        .values(claim_lease_until=now_utc + timedelta(minutes=lease_minutes))
        .returning(VacancyLease.hh_id)
    )
    renewed = (await session.execute(stmt)).scalar_one_or_none()
    if commit:
        await session.commit()
    return renewed is not None


async def release_expired_claims(
    session: AsyncSession,
    *,
    now: datetime,
    commit: bool = False,
) -> list[str]:
    """Возвращает истёкшие claim-аренды без фактической попытки в пул (issue #10)."""
    now_utc = _as_utc_naive(now)
    stmt = (
        update(VacancyLease)
        .where(VacancyLease.claim_lease_until.is_not(None))
        .where(VacancyLease.claim_lease_until <= now_utc)
        .values(claimed_by_account_id=None, claimed_at=None, claim_lease_until=None)
        .returning(VacancyLease.hh_id)
    )
    released = list((await session.execute(stmt)).scalars().all())
    if commit:
        await session.commit()
    return released


ATTEMPT_FACT_STATUSES = frozenset({
    ResponseStatus.SUCCESS.value,
    ResponseStatus.WO_SOPROVOD.value,
    "manual_confirmed",
    ResponseStatus.FAILED.value,
    ResponseStatus.UNCONFIRMED.value,
})


def is_attempt_fact_status(status: str | None) -> bool:
    """Статус считается фактической попыткой по доменной модели (GLOSSARY/ADR-0001)."""
    return status in ATTEMPT_FACT_STATUSES


async def ensure_account_vacancy_cooldown(
    session: AsyncSession,
    *,
    account_id: int,
    hh_id: str,
    now: datetime,
    cooldown_until: datetime,
    commit: bool = False,
) -> None:
    """Create or update AccountVacancy.cooldown_until when AV row may be absent (#38 debt #11).

    mark_responded() may run later in the same transaction and will update status/date fields.
    """
    av = (
        await session.execute(
            select(AccountVacancy).where(
                AccountVacancy.account_id == account_id,
                AccountVacancy.hh_id == hh_id,
            )
        )
    ).scalar_one_or_none()
    if isinstance(av, AccountVacancy):
        av.cooldown_until = cooldown_until
    else:
        # Minimal row; mark_responded() fills responded/status/response_date later.
        session.add(AccountVacancy(
            account_id=account_id,
            hh_id=hh_id,
            cooldown_until=cooldown_until,
        ))
        await session.flush()
    if commit:
        await session.commit()


async def release_claim(
    session: AsyncSession,
    *,
    hh_id: str,
    account_id: int | None = None,
    now: datetime | None = None,
    commit: bool = False,
) -> bool:
    """Снимает claim-аренду без фиксации факта попытки (issue #10)."""
    stmt = update(VacancyLease).where(VacancyLease.hh_id == hh_id)
    if account_id is not None:
        stmt = stmt.where(VacancyLease.claimed_by_account_id == account_id)
    if now is not None:
        now_utc = _as_utc_naive(now)
        stmt = stmt.where(
            or_(
                VacancyLease.claim_lease_until.is_(None),
                VacancyLease.claim_lease_until > now_utc,
                VacancyLease.claimed_by_account_id == account_id,
            )
        )
    stmt = stmt.values(
        claimed_by_account_id=None,
        claimed_at=None,
        claim_lease_until=None,
    ).returning(VacancyLease.hh_id)
    updated = (await session.execute(stmt)).scalar_one_or_none()
    if commit:
        await session.commit()
    return updated is not None


async def record_attempt(
    session: AsyncSession,
    *,
    hh_id: str,
    account_id: int,
    now: datetime,
    commit: bool = False,
) -> bool:
    """Фиксирует фактическую попытку и снимает claim-аренду (issue #10)."""
    now_utc = _as_utc_naive(now)
    stmt = (
        update(VacancyLease)
        .where(VacancyLease.hh_id == hh_id)
        .values(
            attempt_count=VacancyLease.attempt_count + 1,
            last_attempt_at=now_utc,
            last_attempt_account_id=account_id,
            claimed_by_account_id=None,
            claimed_at=None,
            claim_lease_until=None,
        )
        .returning(VacancyLease.hh_id)
    )
    updated = (await session.execute(stmt)).scalar_one_or_none()
    if commit:
        await session.commit()
    return updated is not None


async def apply_confirmed_success(
    session: AsyncSession,
    *,
    hh_id: str,
    now: datetime,
    commit: bool = False,
) -> bool:
    """Подтверждённый успех: source-of-truth в vacancy_lease + legacy mirror used_count (issue #11)."""
    now_utc = _as_utc_naive(now)
    next_attempt = success_followup_cooldown_until(now_utc)
    stmt = (
        update(VacancyLease)
        .where(VacancyLease.hh_id == hh_id)
        .values(
            confirmed_success_count=VacancyLease.confirmed_success_count + 1,
            next_attempt_at=next_attempt,
            claimed_by_account_id=None,
            claimed_at=None,
            claim_lease_until=None,
        )
        .returning(VacancyLease.confirmed_success_count)
    )
    result = await session.execute(stmt)
    new_count = result.scalar_one_or_none()
    if new_count is None:
        # Broken/legacy data: lease-row missing. Recover by creating it so
        # confirmed_success_count remains the source of truth (#38 debt #11).
        # Keep monotonicity with legacy used_count if a prior fallback incremented it.
        vac_row = await session.execute(select(Vacancy.used_count).where(Vacancy.hh_id == hh_id))
        vac_used = vac_row.scalar_one_or_none()
        if vac_used is None:
            if commit:
                await session.commit()
            return False
        recovered_count = max(0, int(vac_used or 0)) + 1
        inserted = False
        try:
            async with session.begin_nested():
                session.add(VacancyLease(
                    hh_id=hh_id,
                    allocation_bucket=BUCKET_UNASSIGNED,
                    confirmed_success_count=recovered_count,
                    next_attempt_at=next_attempt,
                ))
                await session.flush()
                inserted = True
        except IntegrityError:
            inserted = False
        if not inserted:
            # Race: row appeared between UPDATE and INSERT; retry UPDATE.
            result = await session.execute(stmt)
            new_count = result.scalar_one_or_none()
            if not isinstance(new_count, int):
                if commit:
                    await session.commit()
                return False
        else:
            new_count = recovered_count
    elif not isinstance(new_count, int):
        # Unexpected mock/driver shape: preserve legacy safe behavior (no crash).
        if commit:
            await session.commit()
        return False

    # Vacancy.used_count — legacy mirror, not source of truth (issue #11).
    await session.execute(
        update(Vacancy)
        .where(Vacancy.hh_id == hh_id)
        .values(used_count=int(new_count))
        .execution_options(synchronize_session=False)
    )
    if int(new_count) >= int(settings.MAX_USES_PER_VACANCY):
        await session.execute(
            update(Vacancy)
            .where(Vacancy.hh_id == hh_id)
            .values(is_actual=False)
            .execution_options(synchronize_session=False)
        )
    if commit:
        await session.commit()
    return True


async def apply_failure_cooldown(
    session: AsyncSession,
    *,
    hh_id: str,
    now: datetime,
    commit: bool = False,
) -> bool:
    """24ч + запрет того же дня МСК после failed/already_responded/ручного возврата (issue #11)."""
    now_utc = _as_utc_naive(now)
    next_attempt = failure_cooldown_until(now_utc)
    stmt = (
        update(VacancyLease)
        .where(VacancyLease.hh_id == hh_id)
        .values(next_attempt_at=next_attempt)
        .returning(VacancyLease.hh_id)
    )
    updated = (await session.execute(stmt)).scalar_one_or_none()
    if commit:
        await session.commit()
    return updated is not None


async def claim_specific_vacancy(
    session: AsyncSession,
    *,
    hh_id: str,
    account_id: int,
    now: datetime,
    lease_minutes: int | None = None,
    commit: bool = False,
) -> bool:
    """Ставит claim-аренду на уже выбранную вакансию (bridge для worker, issue #10)."""
    now_utc = _as_utc_naive(now)
    lease_minutes = claim_lease_minutes() if lease_minutes is None else min(60, max(30, int(lease_minutes)))
    await release_expired_claims(session, now=now_utc, commit=False)
    stmt = (
        update(VacancyLease)
        .where(VacancyLease.hh_id == hh_id)
        .where(VacancyLease.manual_review.is_(False))
        .where(
            or_(
                VacancyLease.claim_lease_until.is_(None),
                VacancyLease.claim_lease_until <= now_utc,
                VacancyLease.claimed_by_account_id == account_id,
            )
        )
        .values(
            claimed_by_account_id=account_id,
            claimed_at=now_utc,
            claim_lease_until=now_utc + timedelta(minutes=lease_minutes),
        )
        .returning(VacancyLease.hh_id)
    )
    claimed = (await session.execute(stmt)).scalar_one_or_none()
    if commit:
        await session.commit()
    return claimed is not None
