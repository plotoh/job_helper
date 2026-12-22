# tests/test_vacancy_selection.py
"""Выбор вакансии: терминальные статусы и reclaim зависшего pending.

Требует PostgreSQL (в запросе используется `AT TIME ZONE`).
"""
from datetime import timedelta

import pytest
from sqlalchemy import text

from app.db.models import Account, AccountVacancy, Vacancy
from app.db.repositories.vacancy_repo import _FRESHNESS_SQL, VacancyRepository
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


async def test_auth_required_does_not_block_vacancy_in_pool(session):
    """auth_required — пауза аккаунта, а не терминальный статус вакансии."""
    account, vacancy = await _seed(session)
    other = Account(id=2, tg_username="other", resume_id="res2")
    session.add(other)
    await session.commit()
    await _add_response(session, account, vacancy, "auth_required", minutes_ago=5)

    # Запись факта отклика сохранена в БД.
    stored = (await session.execute(
        text(
            "SELECT response_status FROM account_vacancy "
            "WHERE account_id = :aid AND hh_id = :vid"
        ),
        {"aid": account.id, "vid": vacancy.hh_id},
    )).scalar_one()
    assert stored == "auth_required"

    # Вакансия остаётся в пуле и для этого аккаунта, и для других.
    for account_id in (account.id, other.id):
        result = await VacancyRepository(session).get_random_unresponded(
            account_id, include_junior=True, include_senior=True
        )
        assert result is not None
        assert result.hh_id == vacancy.hh_id


async def test_layout_drift_does_not_block_vacancy_in_pool(session):
    """layout_drift — не попытка: вакансия остаётся доступной в пуле."""
    account, vacancy = await _seed(session)
    other = Account(id=2, tg_username="other", resume_id="res2")
    session.add(other)
    await session.commit()
    await _add_response(session, account, vacancy, "layout_drift", minutes_ago=5)

    for account_id in (account.id, other.id):
        result = await VacancyRepository(session).get_random_unresponded(
            account_id, include_junior=True, include_senior=True
        )
        assert result is not None
        assert result.hh_id == vacancy.hh_id


async def test_wo_soprovod_blocks_vacancy_as_confirmed_success(session):
    account, vacancy = await _seed(session)
    await _add_response(session, account, vacancy, "wo_soprovod", minutes_ago=5)

    result = await VacancyRepository(session).get_random_unresponded(
        account.id, include_junior=True, include_senior=True
    )

    assert result is None


async def test_unconfirmed_blocks_vacancy_for_all_accounts(session):
    """unconfirmed блокирует вакансию для всех аккаунтов до ручного разбора."""
    account, vacancy = await _seed(session)
    other = Account(id=2, tg_username="other", resume_id="res2")
    session.add(other)
    await session.commit()
    await _add_response(session, account, vacancy, "unconfirmed", minutes_ago=5)

    for account_id in (account.id, other.id):
        result = await VacancyRepository(session).get_random_unresponded(
            account_id, include_junior=True, include_senior=True
        )
        assert result is None


async def test_freshness_boundaries(session):
    """Возраст вакансии → шкала свежести (границы с запасом в минуту)."""
    now = utc_now_naive()
    cases = [
        ("future", now + timedelta(hours=1), 100),
        ("within-day", now - timedelta(hours=24) + timedelta(minutes=1), 100),
        ("within-week", now - timedelta(days=7) + timedelta(minutes=1), 19),
        ("older-than-week", now - timedelta(days=7, hours=1), 0),
    ]
    for hh_id, created_at, _ in cases:
        session.add(Vacancy(
            hh_id=hh_id, title="t", url="u", created_at=created_at
        ))
    await session.commit()

    for hh_id, _, expected in cases:
        value = (
            await session.execute(
                text(f"SELECT {_FRESHNESS_SQL} FROM vacancies WHERE hh_id = :id"),
                {"id": hh_id},
            )
        ).scalar_one()
        assert value == expected, f"{hh_id}: freshness={value}, ожидали {expected}"
