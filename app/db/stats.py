# app/db/stats.py
"""Общие статистические запросы: web (/api/stats, /metrics), ops_report, check_alerts.

Раньше эти запросы были скопированы в трёх местах и расходились
(например, фильтр outcome_unknown). Теперь единый источник.
"""
from datetime import date, datetime
from typing import Dict, List, NamedTuple, Optional, Tuple

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    Account,
    AccountDailyState,
    AccountVacancy,
    ParsingLog,
    ResponseError,
    Vacancy,
)
from app.hh_client.error_types import ResponseErrorType
from app.hh_client.layout_drift import LAYOUT_DRIFT_ERROR_TYPE
from app.hh_client.response_status import SUCCESS_STATUSES, ResponseStatus

_UNKNOWN_STATUS = ResponseStatus.OUTCOME_UNKNOWN.value
_UNCONFIRMED_STATUS = ResponseStatus.UNCONFIRMED.value

# outcome_unknown — не ошибка, а отдельная категория (у неё свой счётчик).
# unconfirmed и layout_drift отклика — тоже отдельные метрики/алерты, не
# входят в общую долю ошибок. NULL-типы тоже ошибки, поэтому нужен is_(None).
NOT_UNKNOWN_ERROR = or_(
    ResponseError.error_type.is_(None),
    and_(
        ResponseError.error_type != ResponseErrorType.OUTCOME_UNKNOWN.value,
        ResponseError.error_type != ResponseErrorType.UNCONFIRMED.value,
        ResponseError.error_type != LAYOUT_DRIFT_ERROR_TYPE,
    ),
)


def unknown_rate(success_count: int, unknown_count: int) -> float:
    """Доля outcome_unknown среди попыток отклика за период (0.0, если попыток нет)."""
    total = success_count + unknown_count
    if total <= 0:
        return 0.0
    return unknown_count / total


async def count_total_vacancies(session: AsyncSession) -> int:
    return (
        await session.execute(select(func.count(Vacancy.hh_id)))
    ).scalar() or 0


async def count_accounts(session: AsyncSession) -> int:
    return (await session.execute(select(func.count(Account.id)))).scalar() or 0


async def count_actual_vacancies(session: AsyncSession) -> int:
    return (
        await session.execute(
            select(func.count(Vacancy.hh_id)).where(Vacancy.is_actual == True)  # noqa: E712
        )
    ).scalar() or 0


class ResponsesToday(NamedTuple):
    """Счётчики откликов за МСК-день одним запросом."""

    success: int           # все подтверждённые успехи (с письмом + без письма)
    success_with_letter: int
    wo_soprovod: int
    unknown: int


async def responses_today(
    session: AsyncSession, start_of_day: datetime
) -> ResponsesToday:
    """Подтверждённые успехи (всего и по видам) и outcome_unknown за день."""
    statuses = set(SUCCESS_STATUSES) | {_UNKNOWN_STATUS}
    rows = (
        await session.execute(
            select(AccountVacancy.response_status, func.count())
            .where(
                AccountVacancy.response_date >= start_of_day,
                AccountVacancy.response_status.in_(statuses),
            )
            .group_by(AccountVacancy.response_status)
        )
    ).all()
    counts = {status: int(count) for status, count in rows}
    success_with_letter = counts.get(ResponseStatus.SUCCESS.value, 0)
    wo_soprovod = counts.get(ResponseStatus.WO_SOPROVOD.value, 0)
    return ResponsesToday(
        success=success_with_letter + wo_soprovod,
        success_with_letter=success_with_letter,
        wo_soprovod=wo_soprovod,
        unknown=counts.get(_UNKNOWN_STATUS, 0),
    )


async def errors_since(
    session: AsyncSession, since: datetime, *, error_type: Optional[str] = None
) -> int:
    """Ошибки с since; без error_type — все, кроме
    outcome_unknown/unconfirmed/layout_drift отклика."""
    conditions = [ResponseError.created_at >= since]
    if error_type is None:
        conditions.append(NOT_UNKNOWN_ERROR)
    else:
        conditions.append(ResponseError.error_type == error_type)
    return (
        await session.execute(
            select(func.count(ResponseError.id)).where(*conditions)
        )
    ).scalar() or 0


async def parsing_failures_since(
    session: AsyncSession, since: datetime
) -> List[Tuple[Optional[str], Optional[str], int]]:
    """Сбои парсинга с since, сгруппированные по (error_type, selector)."""
    rows = (
        await session.execute(
            select(
                ParsingLog.error_type,
                ParsingLog.selector,
                func.count(ParsingLog.id),
            )
            .where(
                ParsingLog.started_at >= since,
                ParsingLog.status == "failed",
            )
            .group_by(ParsingLog.error_type, ParsingLog.selector)
        )
    ).all()
    return [
        (error_type, selector, int(count))
        for error_type, selector, count in rows
    ]


def count_layout_drift(failures: List[Tuple[Optional[str], Optional[str], int]]) -> int:
    """Количество failed-записей с error_type=layout_drift в разбивке сбоев."""
    return sum(
        count
        for error_type, _selector, count in failures
        if error_type == LAYOUT_DRIFT_ERROR_TYPE
    )


async def last_parsing_at(session: AsyncSession) -> Optional[datetime]:
    last = (
        await session.execute(select(func.max(ParsingLog.finished_at)))
    ).scalar()
    if last is None:
        last = (
            await session.execute(select(func.max(ParsingLog.started_at)))
        ).scalar()
    return last


async def accounts_daily_breakdown(
    session: AsyncSession, today: date, start_of_day: datetime
) -> Tuple[Dict[int, AccountDailyState], Dict[Tuple[int, str], int], Dict[int, int]]:
    """Разбивка по аккаунтам за день тремя запросами (без N+1 на аккаунт).

    Возвращает (стейты на сегодня по account_id, счётчики откликов по
    (account_id, статус), счётчики ошибок по account_id без
    outcome_unknown/unconfirmed/layout_drift отклика).
    """
    states = {
        int(state.account_id): state
        for state in (
            await session.execute(
                select(AccountDailyState).where(AccountDailyState.date == today)
            )
        )
        .scalars()
        .all()
    }

    counted_statuses = set(SUCCESS_STATUSES) | {
        _UNKNOWN_STATUS,
        _UNCONFIRMED_STATUS,
        ResponseStatus.TEST_REQUIRED.value,
    }
    response_counts: Dict[Tuple[int, str], int] = {}
    for account_id, status, count in (
        await session.execute(
            select(
                AccountVacancy.account_id,
                AccountVacancy.response_status,
                func.count(),
            )
            .where(
                AccountVacancy.response_date >= start_of_day,
                AccountVacancy.response_status.in_(counted_statuses),
            )
            .group_by(AccountVacancy.account_id, AccountVacancy.response_status)
        )
    ).all():
        response_counts[(account_id, status)] = int(count)

    error_counts: Dict[int, int] = {}
    for account_id, count in (
        await session.execute(
            select(ResponseError.account_id, func.count())
            .where(
                ResponseError.created_at >= start_of_day,
                NOT_UNKNOWN_ERROR,
            )
            .group_by(ResponseError.account_id)
        )
    ).all():
        error_counts[account_id] = int(count)

    return states, response_counts, error_counts


class AccountResponses(NamedTuple):
    """Счётчики откликов аккаунта за день из accounts_daily_breakdown."""

    success: int           # все подтверждённые успехи (с письмом + без письма)
    success_with_letter: int
    unknown: int
    unconfirmed: int
    tests: int
    wo_soprovod: int


def responses_for_account(
    response_counts: Dict[Tuple[int, str], int], account_id: int
) -> AccountResponses:
    """Счётчики откликов аккаунта: успехи по видам, unknown/unconfirmed/test."""
    success_with_letter = response_counts.get(
        (account_id, ResponseStatus.SUCCESS.value), 0
    )
    wo_soprovod = response_counts.get(
        (account_id, ResponseStatus.WO_SOPROVOD.value), 0
    )
    unknown = response_counts.get((account_id, _UNKNOWN_STATUS), 0)
    unconfirmed = response_counts.get((account_id, _UNCONFIRMED_STATUS), 0)
    tests = response_counts.get((account_id, ResponseStatus.TEST_REQUIRED.value), 0)
    return AccountResponses(
        success=success_with_letter + wo_soprovod,
        success_with_letter=success_with_letter,
        unknown=unknown,
        unconfirmed=unconfirmed,
        tests=tests,
        wo_soprovod=wo_soprovod,
    )


async def unconfirmed_count_since(
    session: AsyncSession, since: datetime
) -> int:
    """Глобальный счётчик unconfirmed откликов с since (ResponseError).

    Отдельная метрика, не входит в алерт доли ошибок. Не путать с per-account
    unconfirmed_today: он считается по AccountVacancy.response_status в
    accounts_daily_breakdown/responses_for_account.
    """
    return await errors_since(
        session, since, error_type=ResponseErrorType.UNCONFIRMED.value
    )


async def response_layout_drift_since(
    session: AsyncSession, since: datetime
) -> int:
    """Счётчик дрейфа вёрстки в пайплайне отклика с since (ResponseError)."""
    return await errors_since(
        session, since, error_type=LAYOUT_DRIFT_ERROR_TYPE
    )


async def open_selector_breakers(session: AsyncSession) -> list[dict[str, object]]:
    """Открытые предохранители дрейфа (для UI/метрик/алерта)."""
    from app.db.models import SelectorBreaker

    rows = (
        await session.execute(
            select(
                SelectorBreaker.id,
                SelectorBreaker.subsystem,
                SelectorBreaker.selector,
                SelectorBreaker.reason,
                SelectorBreaker.triggered_at,
                SelectorBreaker.drift_count,
            )
            .where(SelectorBreaker.status == "open")
            .order_by(SelectorBreaker.triggered_at.desc(), SelectorBreaker.id.desc())
        )
    ).all()
    return [
        {
            "id": int(row.id),
            "subsystem": row.subsystem,
            "selector": row.selector,
            "reason": row.reason,
            "triggered_at": row.triggered_at,
            "drift_count": int(row.drift_count or 0),
        }
        for row in rows
    ]
