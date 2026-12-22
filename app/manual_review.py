from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AccountVacancy, Vacancy
from app.db.repositories.response_error_repo import ResponseErrorRepository
from app.db.repositories.vacancy_repo import VacancyRepository
from app.utils.time_utils import MSK_TZ, utc_now_naive
from app.vacancy_claim import (
    apply_confirmed_success,
    apply_failure_cooldown,
    failure_cooldown_until,
    success_followup_cooldown_until,
)

UNCONFIRMED_ARTIFACT_RETENTION_DAYS = 7


MANUAL_SENT = "manual_sent"
MANUAL_RETURNED = "manual_returned"
MANUAL_CLOSED = "manual_closed"


@dataclass(frozen=True)
class ManualReviewResult:
    ok: bool
    message: str
    error_id: int
    resolution: Optional[str] = None


def _msk_day_end_utc_naive(moment_utc_naive: datetime) -> datetime:
    """Конец календарного дня МСК (в UTC naive) для момента решения."""
    aware = moment_utc_naive.replace(tzinfo=timezone.utc)
    msk = aware.astimezone(MSK_TZ)
    end_msk = msk.replace(hour=23, minute=59, second=59, microsecond=999999)
    return end_msk.astimezone(timezone.utc).replace(tzinfo=None)


def _cooldown_for_return(now_utc: datetime) -> datetime:
    # 24h + same MSK calendar-day ban from decision moment (issue #11).
    return failure_cooldown_until(now_utc)


def _cooldown_for_sent(now_utc: datetime) -> datetime:
    # Confirmed manual success: 72h global follow-up cooldown (issue #11).
    return success_followup_cooldown_until(now_utc)


async def _get_av(session: AsyncSession, account_id: int, hh_id: str) -> Optional[AccountVacancy]:
    stmt = select(AccountVacancy).where(
        AccountVacancy.account_id == account_id,
        AccountVacancy.hh_id == hh_id,
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def apply_manual_sent(
    session: AsyncSession,
    *,
    error_id: int,
    now_utc: Optional[datetime] = None,
) -> ManualReviewResult:
    now_utc = now_utc or utc_now_naive()
    err_repo = ResponseErrorRepository(session)
    err = await err_repo.get_unconfirmed_for_review(error_id)
    if err is None:
        return ManualReviewResult(False, "unconfirmed record not found or already resolved", error_id)

    av = await _get_av(session, err.account_id, err.vacancy_id)
    if av is None:
        return ManualReviewResult(False, "account_vacancy record not found", error_id)

    # Manual confirmation: count as confirmed success (source-of-truth in vacancy_lease)
    # and sync Vacancy.used_count legacy mirror in the same transaction (issue #11).
    applied = await apply_confirmed_success(session, hh_id=err.vacancy_id, now=now_utc, commit=False)
    if not applied:
        await VacancyRepository(session).increment_used_count(err.vacancy_id, commit=False)
    av.responded = True
    av.response_status = "success"
    av.response_date = now_utc
    av.manual_confirmed = True
    av.cooldown_until = _cooldown_for_sent(now_utc)

    resolved = await err_repo.resolve(error_id, resolution=MANUAL_SENT, resolved_at=now_utc, commit=False)
    if resolved is None:
        await session.rollback()
        return ManualReviewResult(False, "unconfirmed record already resolved", error_id)
    await session.commit()
    return ManualReviewResult(True, "marked as manually confirmed success", error_id, MANUAL_SENT)


async def apply_manual_returned(
    session: AsyncSession,
    *,
    error_id: int,
    now_utc: Optional[datetime] = None,
) -> ManualReviewResult:
    now_utc = now_utc or utc_now_naive()
    err_repo = ResponseErrorRepository(session)
    err = await err_repo.get_unconfirmed_for_review(error_id)
    if err is None:
        return ManualReviewResult(False, "unconfirmed record not found or already resolved", error_id)

    av = await _get_av(session, err.account_id, err.vacancy_id)
    if av is None:
        return ManualReviewResult(False, "account_vacancy record not found", error_id)

    # Не отправлено: вернуть в очередь, used_count не меняем, дневной лимит не возвращаем.
    av.responded = False
    av.response_status = "manual_returned"
    av.response_date = now_utc
    av.manual_confirmed = False
    av.cooldown_until = _cooldown_for_return(now_utc)
    await apply_failure_cooldown(session, hh_id=err.vacancy_id, now=now_utc, commit=False)

    resolved = await err_repo.resolve(error_id, resolution=MANUAL_RETURNED, resolved_at=now_utc, commit=False)
    if resolved is None:
        await session.rollback()
        return ManualReviewResult(False, "unconfirmed record already resolved", error_id)
    await session.commit()
    return ManualReviewResult(True, "returned to queue with cooldown", error_id, MANUAL_RETURNED)


async def apply_manual_closed(
    session: AsyncSession,
    *,
    error_id: int,
    now_utc: Optional[datetime] = None,
) -> ManualReviewResult:
    now_utc = now_utc or utc_now_naive()
    err_repo = ResponseErrorRepository(session)
    err = await err_repo.get_unconfirmed_for_review(error_id)
    if err is None:
        return ManualReviewResult(False, "unconfirmed record not found or already resolved", error_id)

    await session.execute(
        update(Vacancy).where(Vacancy.hh_id == err.vacancy_id).values(is_actual=False)
    )

    av = await _get_av(session, err.account_id, err.vacancy_id)
    if av is not None:
        av.responded = False
        av.response_status = "manual_closed"
        av.response_date = now_utc
        av.manual_confirmed = False
        av.cooldown_until = None

    resolved = await err_repo.resolve(error_id, resolution=MANUAL_CLOSED, resolved_at=now_utc, commit=False)
    if resolved is None:
        await session.rollback()
        return ManualReviewResult(False, "unconfirmed record already resolved", error_id)
    await session.commit()
    return ManualReviewResult(True, "vacancy deactivated", error_id, MANUAL_CLOSED)


async def get_protected_unconfirmed_artifact_paths(
    session: AsyncSession,
    *,
    now_utc: Optional[datetime] = None,
) -> set[str]:
    """Пути артефактов unconfirmed, которые нельзя удалять ретеншеном.

    Правило: до разбора всегда, после разбора — ещё 7 дней.
    """
    now_utc = now_utc or utc_now_naive()
    repo = ResponseErrorRepository(session)
    rows = await repo.list_unconfirmed_artifacts_for_retention()
    protected: set[str] = set()
    for row in rows:
        resolved_at = row.get("resolved_at")
        if resolved_at is not None:
            if resolved_at + timedelta(days=UNCONFIRMED_ARTIFACT_RETENTION_DAYS) <= now_utc:
                continue
        # Не разрешённые: защищаем всегда. Разрешённые — ещё 7 дней после разбора.
        for raw in row.get("artifacts_json") or []:
            if isinstance(raw, str) and raw:
                protected.add(raw)
    return protected
