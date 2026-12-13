# tests/test_vacancy_selection.py
"""Выбор вакансии: терминальные статусы и reclaim зависшего pending.

Требует PostgreSQL (в запросе используется `AT TIME ZONE`).
"""
from datetime import timedelta

import pytest

from app.db.models import Account, AccountVacancy, Vacancy
from app.db.repositories.vacancy_repo import VacancyRepository
from app.utils.time_utils import utc_now_naive

pytestmark = pytest.mark.pg


async def _seed(session):
    account = Account(id=1, tg_username="tester", resume_id="res")
    vacancy = Vacancy(
        hh_id="v1",
        title="Python Developer",
        url="https://hh.ru/vacancy/v1",
        used_count=0,
        is_actual=True,
        created_at=utc_now_naive(),
    )
    session.add_all([account, vacancy])
    await session.commit()
    return account, vacancy


async def _add_response(session, account, vacancy, status, minutes_ago=0):
    session.add(AccountVacancy(
        account_id=account.id,
        hh_id=vacancy.hh_id,
        responded=True,
        response_status=status,
        response_date=utc_now_naive() - timedelta(minutes=minutes_ago),
    ))
    await session.commit()


async def test_fresh_pending_is_not_selected(session):
    account, vacancy = await _seed(session)
    await _add_response(session, account, vacancy, "pending", minutes_ago=5)

    result = await VacancyRepository(session).get_random_unresponded(
        account.id, include_junior=True, include_senior=True
    )

    assert result is None


async def test_stale_pending_is_reclaimed(session):
    account, vacancy = await _seed(session)
    await _add_response(session, account, vacancy, "pending", minutes_ago=20)

    result = await VacancyRepository(session).get_random_unresponded(
        account.id, include_junior=True, include_senior=True
    )

    assert result is not None
    assert result.hh_id == vacancy.hh_id


async def test_terminal_status_blocks_forever(session):
    account, vacancy = await _seed(session)
    await _add_response(session, account, vacancy, "success", minutes_ago=60 * 24 * 30)

    result = await VacancyRepository(session).get_random_unresponded(
        account.id, include_junior=True, include_senior=True
    )

    assert result is None
