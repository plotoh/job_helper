# tests/test_repositories.py
from datetime import date, datetime

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.models import Account, ParsingProgress, Vacancy
from app.db.repositories.account_state_repo import AccountStateRepository
from app.db.repositories.parsing_progress_repo import ParsingProgressRepository
from app.db.repositories.response_error_repo import ResponseErrorRepository
from app.db.repositories.vacancy_repo import VacancyRepository


@pytest.fixture
async def test_account(session: AsyncSession):
    acc = Account(id=1, tg_username="test", resume_id="res123")
    session.add(acc)
    await session.commit()
    return acc


@pytest.fixture
async def test_vacancy(session: AsyncSession):
    vac = Vacancy(hh_id="123", title="Python Developer", url="https://hh.ru/vacancy/123")
    session.add(vac)
    await session.commit()
    return vac


async def test_account_state_repo_create(session: AsyncSession, test_account):
    repo = AccountStateRepository(session)
    today = date.today()
    data = {"daily_limit": 100, "pauses": [{"start": "12:00", "end": "13:00"}], "status": "pending"}
    state = await repo.create_or_update(test_account.id, today, data)
    assert state.account_id == test_account.id
    assert state.daily_limit == 100
    assert state.pauses == [{"start": "12:00", "end": "13:00"}]


async def test_increment_done(session: AsyncSession, test_account):
    repo = AccountStateRepository(session)
    today = date.today()
    data = {"daily_limit": 10, "pauses": [], "done_count": 5}
    await repo.create_or_update(test_account.id, today, data)
    new_done = await repo.increment_done(test_account.id, today)
    assert new_done == 6


async def test_increment_done_without_state_returns_none(
    session: AsyncSession, test_account
):
    """Отклик завершился до создания дневного стейта — не роняем транзакцию."""
    repo = AccountStateRepository(session)
    assert await repo.increment_done(test_account.id, date.today()) is None


async def test_update_last_page_upserts_missing_row(session: AsyncSession):
    """Прогресс появляется даже без предварительного get_or_create."""
    repo = ParsingProgressRepository(session)
    url = "https://hh.ru/search/vacancy?text=Python"
    await repo.update_last_page(url, 3)

    progress = await repo.get_or_create(url)
    assert progress.last_page == 3

    await repo.update_last_page(url, 5)
    session.expire_all()
    rows = (
        await session.execute(
            ParsingProgress.__table__.select().where(
                ParsingProgress.search_url == url
            )
        )
    ).all()
    assert len(rows) == 1
    assert rows[0].last_page == 5


async def test_mark_as_reported_empty_list_is_noop(
    session: AsyncSession, test_account, test_vacancy
):
    repo = ResponseErrorRepository(session)
    error = await repo.add(
        test_account.id, test_vacancy.hh_id, "e", "auth_unknown"
    )

    await repo.mark_as_reported([])
    await session.refresh(error)
    assert error.reported is False

    await repo.mark_as_reported([error.id])
    await session.refresh(error)
    assert error.reported is True


async def test_errors_since_counts_null_error_type(
    session: AsyncSession, test_account, test_vacancy
):
    """NULL error_type — тоже ошибка (не только явные типы)."""
    from app.db.stats import errors_since

    repo = ResponseErrorRepository(session)
    await repo.add(test_account.id, test_vacancy.hh_id, "no type", None)
    await repo.add(
        test_account.id, test_vacancy.hh_id, "unknown", "outcome_unknown"
    )
    await repo.add(
        test_account.id, test_vacancy.hh_id, "auth_required", "auth_required"
    )
    await repo.add(
        test_account.id, test_vacancy.hh_id, "auth_unknown", "auth_unknown"
    )
    await repo.add(
        test_account.id, test_vacancy.hh_id, "unconfirmed", "unconfirmed"
    )
    await repo.add(
        test_account.id, test_vacancy.hh_id, "drift", "layout_drift"
    )

    since = datetime(2020, 1, 1)
    # unconfirmed и layout_drift не входят в ошибки доли ошибок
    # (отдельные метрики/счётчики/алерты).
    assert await errors_since(session, since) == 3
    assert await errors_since(session, since, error_type="outcome_unknown") == 1
    assert await errors_since(session, since, error_type="auth_required") == 1
    assert await errors_since(session, since, error_type="auth_unknown") == 1
    assert await errors_since(session, since, error_type="unconfirmed") == 1
    assert await errors_since(session, since, error_type="layout_drift") == 1

    from app.db.stats import unconfirmed_count_since

    assert await unconfirmed_count_since(session, since) == 1


async def test_stats_helpers_for_wo_soprovod_and_response_layout_drift(
    session: AsyncSession, test_account, test_vacancy
):
    from datetime import timedelta

    from app.db.models import AccountVacancy, Vacancy
    from app.db.stats import (
        response_layout_drift_since,
        responses_for_account,
        responses_today,
    )
    from app.utils.time_utils import utc_now_naive

    now = utc_now_naive()
    repo = ResponseErrorRepository(session)
    await repo.add(
        test_account.id, test_vacancy.hh_id, "drift", "layout_drift"
    )
    vacancy_with_letter = Vacancy(
        hh_id="with-letter",
        title="With letter",
        url="https://hh.ru/vacancy/with-letter",
    )
    session.add(vacancy_with_letter)
    await session.flush()
    session.add_all([
        AccountVacancy(
            account_id=test_account.id,
            hh_id=test_vacancy.hh_id,
            responded=True,
            response_status="wo_soprovod",
            response_date=now,
        ),
        AccountVacancy(
            account_id=test_account.id,
            hh_id=vacancy_with_letter.hh_id,
            responded=True,
            response_status="success",
            response_date=now,
        ),
    ])
    await session.commit()

    since = now - timedelta(hours=1)
    today_counts = await responses_today(session, since)
    assert today_counts.success == 2
    assert today_counts.success_with_letter == 1
    assert today_counts.wo_soprovod == 1
    assert await response_layout_drift_since(session, since) == 1
    counts = responses_for_account(
        {
            (int(test_account.id), "wo_soprovod"): 1,
            (int(test_account.id), "success"): 1,
        },
        int(test_account.id),
    )
    assert counts.success == 2
    assert counts.success_with_letter == 1
    assert counts.wo_soprovod == 1


async def test_mark_responded_non_attempt_does_not_mark_responded(
    session: AsyncSession, test_account, test_vacancy
):
    """layout_drift/auth_required — не отклик: responded=False в account_vacancy."""
    from app.db.models import AccountVacancy

    repo = VacancyRepository(session)
    await repo.mark_responded(
        test_account.id, test_vacancy.hh_id, status="layout_drift"
    )
    row = (await session.execute(
        AccountVacancy.__table__.select().where(
            AccountVacancy.account_id == test_account.id,
            AccountVacancy.hh_id == test_vacancy.hh_id,
        )
    )).one()
    assert row.response_status == "layout_drift"
    assert row.responded is False

    await repo.mark_responded(
        test_account.id, test_vacancy.hh_id, status="success"
    )
    row = (await session.execute(
        AccountVacancy.__table__.select().where(
            AccountVacancy.account_id == test_account.id,
            AccountVacancy.hh_id == test_vacancy.hh_id,
        )
    )).one()
    assert row.response_status == "success"
    assert row.responded is True


async def test_mark_completed(session: AsyncSession, test_account):
    repo = AccountStateRepository(session)
    today = date.today()
    data = {"daily_limit": 10, "pauses": [], "status": "active"}
    await repo.create_or_update(test_account.id, today, data)
    await repo.mark_completed(test_account.id, today)
    state = await repo.get_for_today(test_account.id, today)
    assert state.status == "completed"
    assert state.completed_at is not None


async def test_response_error_add(session: AsyncSession, test_account, test_vacancy):
    repo = ResponseErrorRepository(session)
    error = await repo.add(test_account.id, test_vacancy.hh_id, "Test error", "test_type")
    assert error.id is not None
    assert error.error_text == "Test error"


async def test_save_if_not_exists_duplicate_returns_false(session: AsyncSession):
    repo = VacancyRepository(session)
    vac = {"id": "dup1", "title": "Python Developer", "url": "https://hh.ru/vacancy/dup1"}

    assert await repo.save_if_not_exists(vac, commit=False) is True
    # Гонка оконного и force-парсинга: вторая вставка той же вакансии
    # внутри той же транзакции не должна ронять вызывающего.
    assert await repo.save_if_not_exists(vac, commit=False) is False
    await session.commit()


@pytest.mark.pg
async def test_vacancy_repo_get_random_unresponded(session: AsyncSession, test_account, monkeypatch):
    # Устанавливаем настройки, чтобы вакансия гарантированно подходила
    monkeypatch.setattr(settings, 'VACANCY_TTL_DAYS', 100)
    monkeypatch.setattr(settings, 'MAX_USES_PER_VACANCY', 2)

    # Создаём свежую вакансию с правильными полями
    vac = Vacancy(
        hh_id="test123",
        title="Python Developer",
        url="https://hh.ru/vacancy/test123",
        used_count=0,
        is_actual=True,
        created_at=datetime.now()  # свежая дата
    )
    session.add(vac)
    await session.commit()

    repo = VacancyRepository(session)
    result = await repo.get_random_unresponded(
        test_account.id, include_junior=True, include_senior=True
    )
    assert result is not None
    assert result.hh_id == "test123"

async def test_selector_breaker_threshold_and_reset(session: AsyncSession):
    from app.db.repositories.selector_breaker_repo import (
        _CONSECUTIVE_DRIFTS,
        SelectorBreakerRepository,
    )

    _CONSECUTIVE_DRIFTS.clear()
    repo = SelectorBreakerRepository(session)
    assert await repo.is_open("parsing") is False

    opened = await repo.record_drift(
        "parsing", "list.cards", "drift-1", threshold=3
    )
    assert opened is None
    opened = await repo.record_drift(
        "parsing", "list.cards", "drift-2", threshold=3
    )
    assert opened is None
    opened = await repo.record_drift(
        "parsing", "list.cards", "drift-3", threshold=3
    )
    assert opened is not None
    assert opened.status == "open"
    assert opened.subsystem == "parsing"
    assert opened.selector == "list.cards"

    # Повторное срабатывание не создаёт вторую open-строку.
    opened2 = await repo.record_drift(
        "parsing", "list.cards", "drift-4", threshold=3, immediate=True
    )
    assert opened2 is None
    assert await repo.is_open("parsing") is True

    reset_rows = await repo.reset_open(
        subsystem="parsing",
        selector="list.cards",
        reset_by="test",
        reset_note="fixed",
    )
    assert len(reset_rows) == 1
    assert reset_rows[0].status == "closed"
    assert reset_rows[0].reset_by == "test"
    assert reset_rows[0].reset_note == "fixed"
    assert await repo.is_open("parsing") is False


async def test_selector_breaker_immediate_and_separate_subsystems(session: AsyncSession):
    from app.db.repositories.selector_breaker_repo import (
        _CONSECUTIVE_DRIFTS,
        SelectorBreakerRepository,
    )

    _CONSECUTIVE_DRIFTS.clear()
    repo = SelectorBreakerRepository(session)
    opened = await repo.record_drift(
        "response", "respond_button", "all failed", immediate=True, threshold=3
    )
    assert opened is not None
    assert opened.status == "open"
    assert await repo.is_open("response") is True
    assert await repo.is_open("parsing") is False


async def test_selector_breaker_threshold_accumulates_across_repo_instances(session: AsyncSession):
    from app.db.repositories.selector_breaker_repo import (
        _CONSECUTIVE_DRIFTS,
        SelectorBreakerRepository,
    )

    _CONSECUTIVE_DRIFTS.clear()
    for i in range(2):
        opened = await SelectorBreakerRepository(session).record_drift(
            "parsing", "list.cards", f"drift-{i}", threshold=3
        )
        assert opened is None

    opened = await SelectorBreakerRepository(session).record_drift(
        "parsing", "list.cards", "drift-2", threshold=3
    )
    assert opened is not None
    assert opened.status == "open"
