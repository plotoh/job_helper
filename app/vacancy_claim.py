from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import and_, case, not_, or_, select, update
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
        .exists()
    )

    lease_exists = (
        sa_select(VacancyLease.hh_id)
        .where(VacancyLease.hh_id == Vacancy.hh_id)
        .exists()
    )

    lease_success_limit_reached = (
        sa_select(VacancyLease.hh_id)
        .where(VacancyLease.hh_id == Vacancy.hh_id)
        .where(VacancyLease.confirmed_success_count >= settings.MAX_USES_PER_VACANCY)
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
        .where(not_(lease_success_limit_reached))
        .order_by(Vacancy.score.desc(), freshness_expr.desc(), Vacancy.created_at.desc(), Vacancy.hh_id.asc())
    )
    return stmt


async def select_and_claim(
    session: AsyncSession,
    account_id: int,
    now: datetime,
    *,
    lease_minutes: int | None = None,
    commit: bool = True,
) -> Optional[Vacancy]:
    """Select and atomically claim next vacancy for account (issue #9/#10)."""
    now_utc = _as_utc_naive(now)
    lease_minutes = claim_lease_minutes() if lease_minutes is None else min(60, max(30, int(lease_minutes)))

    # Истёкшие аренды без фактической попытки возвращаются в пул (issue #10).
    await release_expired_claims(session, now=now_utc, commit=False)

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
                # Короткое claim-окно; heartbeat продлевает его (issue #10).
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
            return None
        if commit:
            await session.commit()
            await session.refresh(vacancy)
        return vacancy

    await session.commit()
    return None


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
    if not isinstance(new_count, int):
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
