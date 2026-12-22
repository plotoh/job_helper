from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import and_, literal_column, not_, or_, select, update
from sqlalchemy import select as sa_select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.models import (
    Account,
    AccountDailyState,
    AccountVacancy,
    SelectorBreaker,
    Vacancy,
    VacancyLease,
)
from app.db.repositories.account_state_repo import is_auth_pause_state
from app.hh_client.response_status import PENDING_STATUS, TERMINAL_STATUSES, ResponseStatus
from app.utils.time_utils import MSK_TZ

_FRESHNESS_SQL = """
    CASE
        WHEN vacancies.created_at >= (CURRENT_TIMESTAMP AT TIME ZONE 'UTC') - INTERVAL '1 day'  THEN 100
        WHEN vacancies.created_at >= (CURRENT_TIMESTAMP AT TIME ZONE 'UTC') - INTERVAL '2 days' THEN 90
        WHEN vacancies.created_at >= (CURRENT_TIMESTAMP AT TIME ZONE 'UTC') - INTERVAL '3 days' THEN 85
        WHEN vacancies.created_at >= (CURRENT_TIMESTAMP AT TIME ZONE 'UTC') - INTERVAL '4 days' THEN 75
        WHEN vacancies.created_at >= (CURRENT_TIMESTAMP AT TIME ZONE 'UTC') - INTERVAL '5 days' THEN 56
        WHEN vacancies.created_at >= (CURRENT_TIMESTAMP AT TIME ZONE 'UTC') - INTERVAL '6 days' THEN 38
        WHEN vacancies.created_at >= (CURRENT_TIMESTAMP AT TIME ZONE 'UTC') - INTERVAL '7 days' THEN 19
        ELSE 0
    END
"""


def _today_msk(now_utc: datetime):
    aware = now_utc.replace(tzinfo=timezone.utc) if now_utc.tzinfo is None else now_utc.astimezone(timezone.utc)
    return aware.astimezone(MSK_TZ).date()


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


def _eligible_vacancy_ids_stmt(*, account_id: int, now_utc: datetime):
    freshness_expr: Any = literal_column(_FRESHNESS_SQL)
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
        .exists()
    )
    lease_next_attempt_block = (
        sa_select(VacancyLease.hh_id)
        .where(VacancyLease.hh_id == Vacancy.hh_id)
        .where(VacancyLease.next_attempt_at.is_not(None))
        .where(VacancyLease.next_attempt_at > now_utc)
        .exists()
    )
    lease_claim_active = (
        sa_select(VacancyLease.hh_id)
        .where(VacancyLease.hh_id == Vacancy.hh_id)
        .where(VacancyLease.claim_lease_until.is_not(None))
        .where(VacancyLease.claim_lease_until > now_utc)
        .where(VacancyLease.claimed_by_account_id != account_id)
        .exists()
    )

    lease_exists = (
        sa_select(VacancyLease.hh_id)
        .where(VacancyLease.hh_id == Vacancy.hh_id)
        .exists()
    )

    stmt = (
        sa_select(Vacancy.hh_id)
        .where(Vacancy.is_actual.is_(True))
        .where(Vacancy.used_count < settings.MAX_USES_PER_VACANCY)
        .where(lease_exists)
        .where(not_(responded))
        .where(not_(cooldown))
        .where(not_(unconfirmed_anywhere))
        .where(not_(lease_manual_review))
        .where(not_(lease_next_attempt_block))
        .where(not_(lease_claim_active))
        .order_by(freshness_expr.desc(), Vacancy.score.desc(), Vacancy.created_at.desc(), Vacancy.hh_id.asc())
    )
    return stmt


async def select_and_claim(session: AsyncSession, account_id: int, now: datetime) -> Optional[Vacancy]:
    """Select and atomically claim next vacancy for account (issue #9)."""
    now_utc = now.replace(tzinfo=None)

    breaker_open = await session.execute(
        select(SelectorBreaker.id)
        .where(SelectorBreaker.subsystem == "response", SelectorBreaker.status == "open")
        .limit(1)
    )
    if breaker_open.scalar_one_or_none() is not None:
        return None

    account = await session.get(Account, account_id)
    if account is None or not account.is_enabled:
        return None

    today_msk = _today_msk(now_utc)
    ok, _remaining = await _remaining_limit(session, account_id, today_msk)
    if not ok:
        return None

    primary = await _resolve_primary(session)
    is_primary = primary is not None and primary.id == account_id

    excluded: set[str] = set()
    if not is_primary and primary is not None:
        primary_ok, primary_remaining = await _remaining_limit(session, primary.id, today_msk)
        if primary_ok and primary_remaining > 0:
            primary_slice_stmt = _eligible_vacancy_ids_stmt(account_id=primary.id, now_utc=now_utc).limit(primary_remaining)
            excluded = set((await session.execute(primary_slice_stmt)).scalars().all())

    candidate_stmt = _eligible_vacancy_ids_stmt(account_id=account_id, now_utc=now_utc).limit(100)
    candidate_ids = list((await session.execute(candidate_stmt)).scalars().all())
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
                    VacancyLease.claimed_by_account_id == account_id,
                )
            )
            .where(
                VacancyLease.hh_id.in_(
                    sa_select(VacancyLease.hh_id)
                    .where(VacancyLease.hh_id == hh_id)
                    .with_for_update(skip_locked=True)
                )
            )
            .values(
                claimed_by_account_id=account_id,
                claimed_at=now_utc,
                # #9: no 24h lease/backfill lease_until; #10 will set real claim_lease_until.
                claim_lease_until=now_utc,
                last_attempt_account_id=account_id,
                last_attempt_at=now_utc,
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
            await session.rollback()
            return None
        await session.commit()
        await session.refresh(vacancy)
        return vacancy

    return None
