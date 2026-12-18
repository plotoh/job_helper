# tests/test_parsing_scheduler.py
"""Smoke-тесты парсинга: ранний выход и отсутствие побочных эффектов."""
import logging
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.db.models import Base, ParsingLog, ParsingProgress, Vacancy
from app.hh_client.layout_drift import LAYOUT_DRIFT_ERROR_TYPE, LayoutDriftError
from app.hh_client.list_parser import CARD_SELECTOR
from app.hh_client.selectors.detail import PRIMARY_TITLE_SELECTOR
from app.scheduler.parsing_scheduler import ParsingScheduler
from app.utils.time_utils import MSK_TZ, utc_now_naive


class _FakeSession:
    def __init__(self, mock):
        self.mock = mock

    async def __aenter__(self):
        return self.mock

    async def __aexit__(self, *exc_info):
        return False


@pytest.fixture
def scheduler(mock_browser_context):
    return ParsingScheduler(mock_browser_context)


class _DBContext:
    def __init__(self, factory):
        self.factory = factory
        self.session = None

    async def __aenter__(self):
        self.session = self.factory()
        return self.session

    async def __aexit__(self, *exc_info):
        await self.session.close()
        return False


@pytest.fixture
async def scheduler_db(mocker, tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'scheduler.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    mocker.patch(
        "app.scheduler.parsing_scheduler.AsyncSessionLocal",
        side_effect=lambda: _DBContext(factory),
    )
    yield factory
    await engine.dispose()


async def test_daily_limit_stops_before_fetch(scheduler, mocker):
    result = mocker.Mock()
    result.scalar.return_value = 10 ** 6
    session = mocker.AsyncMock()
    session.execute.return_value = result
    mocker.patch(
        "app.scheduler.parsing_scheduler.AsyncSessionLocal",
        side_effect=lambda: _FakeSession(session),
    )
    fetch = mocker.patch.object(scheduler.list_parser, "fetch_ids", AsyncMock())

    await scheduler._run_parsing(0)

    fetch.assert_not_awaited()
    # лог parsing_log не создаётся — второй commit не должен произойти
    session.commit.assert_not_awaited()


def test_categorize_marks_categories(scheduler):
    vacancies = [
        {"id": "1", "title": "Python Developer", "url": "https://hh.ru/vacancy/1"},
        {"id": "2", "title": "Java Developer", "url": "https://hh.ru/vacancy/2"},
    ]

    result = scheduler._categorize(vacancies)

    assert result[0]["category"] == "regular"
    assert result[1]["category"] == "reject"


async def test_parse_details_merges_and_filters_failures(scheduler, mocker):
    scheduler.detail_parser.parse = AsyncMock(
        side_effect=[{"salary": "100 000"}, RuntimeError("detail page down")]
    )
    scheduler.scorer.compute = mocker.Mock(return_value=42)
    to_parse = [
        {"id": "1", "title": "Python Developer", "url": "u1", "category": "regular"},
        {"id": "2", "title": "Python Backend", "url": "u2", "category": "regular"},
    ]

    result = await scheduler._parse_details(to_parse)

    assert len(result.successful) == 1
    assert result.successful[0]["salary"] == "100 000"
    assert result.successful[0]["score"] == 42
    assert result.successful[0]["level"] == "regular"
    assert result.drift_errors == []
    assert len(result.errors) == 1
    assert isinstance(result.errors[0], RuntimeError)


async def test_save_vacancies_counts_inserted(scheduler, mocker, tmp_path):
    session = mocker.AsyncMock()
    mocker.patch(
        "app.scheduler.parsing_scheduler.AsyncSessionLocal",
        side_effect=lambda: _FakeSession(session),
    )
    repo = mocker.AsyncMock()
    repo.save_if_not_exists = AsyncMock(side_effect=[True, False])
    mocker.patch(
        "app.scheduler.parsing_scheduler.VacancyRepository", return_value=repo
    )

    saved = await scheduler._save_vacancies([{"id": "1"}, {"id": "2"}])

    assert saved == 1
    session.commit.assert_awaited_once()


async def test_save_rejected_writes_file(scheduler, mocker, monkeypatch, tmp_path):
    session = mocker.AsyncMock()
    mocker.patch(
        "app.scheduler.parsing_scheduler.AsyncSessionLocal",
        side_effect=lambda: _FakeSession(session),
    )
    monkeypatch.setattr(settings, "REJECTED_LOGS_DIR", str(tmp_path), raising=False)

    await scheduler._save_rejected(
        [{"id": "9", "title": "Java Developer", "url": "https://hh.ru/vacancy/9"}]
    )

    files = list(tmp_path.glob("rejected_*.txt"))
    assert len(files) == 1
    assert "Java Developer" in files[0].read_text(encoding="utf-8")
    session.commit.assert_awaited_once()


def test_seconds_until_next_check():
    from datetime import datetime

    now = datetime(2026, 1, 1, 10, 0, tzinfo=MSK_TZ)
    # До завтра 00:05 МСК — 14 часов 5 минут.
    assert ParsingScheduler._seconds_until_next_check(now) == 14 * 3600 + 5 * 60


def test_block_cooldown_grows_exponentially_and_caps(scheduler, mocker):
    mocker.patch.object(settings, "PARSING_BLOCK_BASE_COOLDOWN_SECONDS", 60)
    mocker.patch.object(settings, "PARSING_BLOCK_MAX_COOLDOWN_SECONDS", 150)

    assert scheduler._enter_block_cooldown("captcha") == 60
    assert scheduler._enter_block_cooldown("captcha") == 120
    assert scheduler._enter_block_cooldown("rate_limit") == 150
    assert scheduler._cooldown_active() is True

    scheduler._reset_block_cooldown()
    assert scheduler._cooldown_active() is False
    assert scheduler._enter_block_cooldown("captcha") == 60


async def test_run_parsing_skips_during_cooldown(scheduler, mocker):
    from datetime import timedelta

    from app.utils.time_utils import utc_now_naive

    scheduler._block_cooldown_until = utc_now_naive() + timedelta(hours=1)
    mocker.patch(
        "app.scheduler.parsing_scheduler.AsyncSessionLocal",
        side_effect=AssertionError("DB не должен трогаться во время cooldown"),
    )
    fetch = mocker.patch.object(scheduler.list_parser, "fetch_ids", AsyncMock())

    await scheduler._run_parsing(0)

    fetch.assert_not_awaited()


async def test_force_parse_skips_during_cooldown(scheduler, mocker):
    from datetime import timedelta

    from app.utils.time_utils import utc_now_naive

    scheduler._block_cooldown_until = utc_now_naive() + timedelta(hours=1)
    fetch = mocker.patch.object(scheduler.list_parser, "fetch_ids", AsyncMock())
    mocker.patch(
        "app.scheduler.parsing_scheduler.AsyncSessionLocal",
        side_effect=AssertionError("DB не должен трогаться во время cooldown"),
    )

    await scheduler.force_parse(pages=1)

    fetch.assert_not_awaited()


async def test_parse_details_raises_when_all_failed_with_layout_drift(
    scheduler, mocker
):
    drift = LayoutDriftError(PRIMARY_TITLE_SELECTOR, "нет заголовка/архива")
    scheduler.detail_parser.parse = AsyncMock(side_effect=drift)
    to_parse = [
        {
            "id": "1",
            "title": "Python Developer",
            "url": "https://hh.ru/vacancy/1",
            "category": "regular",
        }
    ]

    with pytest.raises(LayoutDriftError) as exc_info:
        await scheduler._parse_details(to_parse)

    assert exc_info.value is drift


async def test_parse_details_raises_when_all_failed_with_exception(
    scheduler, mocker
):
    scheduler.detail_parser.parse = AsyncMock(side_effect=RuntimeError("boom"))
    to_parse = [
        {
            "id": "1",
            "title": "Python Developer",
            "url": "https://hh.ru/vacancy/1",
            "category": "regular",
        }
    ]

    with pytest.raises(RuntimeError, match="boom"):
        await scheduler._parse_details(to_parse)


async def test_run_parsing_list_layout_drift_marks_failed_and_keeps_state(
    scheduler, scheduler_db, mocker, caplog
):
    caplog.set_level(logging.ERROR, logger="app.scheduler.parsing_scheduler")
    mocker.patch.object(settings, "PAGES_PER_WINDOW", 1)
    search_url = settings.HH_SEARCH_URL
    async with scheduler_db() as session:
        session.add(ParsingProgress(search_url=search_url, last_page=3))
        await session.commit()

    mocker.patch.object(
        scheduler.list_parser,
        "fetch_ids",
        AsyncMock(
            side_effect=LayoutDriftError(CARD_SELECTOR, "неизвестное состояние списка")
        ),
    )
    past = utc_now_naive() - timedelta(minutes=5)
    scheduler._block_streak = 2
    scheduler._block_cooldown_until = past

    await scheduler._run_parsing(0)

    async with scheduler_db() as session:
        log = (await session.execute(select(ParsingLog))).scalar_one()
        assert log.status == "failed"
        assert log.error_type == LAYOUT_DRIFT_ERROR_TYPE
        assert log.selector == CARD_SELECTOR
        assert "дрейф вёрстки" in (log.error or "")
        assert LAYOUT_DRIFT_ERROR_TYPE in (log.error or "")
        assert log.finished_at is not None
        progress = (
            await session.execute(select(ParsingProgress))
        ).scalar_one()
        assert progress.last_page == 3

    assert scheduler._block_streak == 2
    assert scheduler._block_cooldown_until == past
    assert scheduler._cooldown_active() is False
    assert any("ALERT дрейф вёрстки" in r.getMessage() for r in caplog.records)


async def test_run_parsing_all_detail_layout_drift_keeps_progress(
    scheduler, scheduler_db, mocker
):
    mocker.patch.object(settings, "PAGES_PER_WINDOW", 1)
    mocker.patch.object(
        scheduler.list_parser,
        "fetch_ids",
        AsyncMock(
            return_value=[
                {
                    "id": "1",
                    "title": "Python Developer",
                    "url": "https://hh.ru/vacancy/1",
                }
            ]
        ),
    )
    mocker.patch.object(
        scheduler.detail_parser,
        "parse",
        AsyncMock(
            side_effect=LayoutDriftError(
                PRIMARY_TITLE_SELECTOR, "нет заголовка/архива"
            )
        ),
    )

    await scheduler._run_parsing(0)

    async with scheduler_db() as session:
        log = (await session.execute(select(ParsingLog))).scalar_one()
        assert log.status == "failed"
        assert log.error_type == LAYOUT_DRIFT_ERROR_TYPE
        assert log.selector == PRIMARY_TITLE_SELECTOR
        progress = (await session.execute(select(ParsingProgress))).scalar_one()
        assert progress.last_page == 0
        vacancies_count = (
            await session.execute(select(func.count(Vacancy.hh_id)))
        ).scalar()
        assert vacancies_count == 0


async def test_run_parsing_all_detail_exceptions_keeps_progress(
    scheduler, scheduler_db, mocker
):
    mocker.patch.object(settings, "PAGES_PER_WINDOW", 1)
    mocker.patch.object(
        scheduler.list_parser,
        "fetch_ids",
        AsyncMock(
            return_value=[
                {
                    "id": "1",
                    "title": "Python Developer",
                    "url": "https://hh.ru/vacancy/1",
                }
            ]
        ),
    )
    mocker.patch.object(
        scheduler.detail_parser, "parse", AsyncMock(side_effect=RuntimeError("boom"))
    )

    await scheduler._run_parsing(0)

    async with scheduler_db() as session:
        log = (await session.execute(select(ParsingLog))).scalar_one()
        assert log.status == "failed"
        assert log.error_type == "exception"
        assert log.selector is None
        progress = (await session.execute(select(ParsingProgress))).scalar_one()
        assert progress.last_page == 0


async def test_run_parsing_partial_detail_drift_moves_progress_and_saves_valid(
    scheduler, scheduler_db, mocker
):
    mocker.patch.object(settings, "PAGES_PER_WINDOW", 1)
    mocker.patch.object(
        scheduler.list_parser,
        "fetch_ids",
        AsyncMock(
            return_value=[
                {
                    "id": "1",
                    "title": "Python Developer",
                    "url": "https://hh.ru/vacancy/1",
                },
                {
                    "id": "2",
                    "title": "Python Backend",
                    "url": "https://hh.ru/vacancy/2",
                },
            ]
        ),
    )
    mocker.patch.object(
        scheduler.detail_parser,
        "parse",
        AsyncMock(
            side_effect=[
                {
                    "salary": "100 000 ₽",
                    "experience": (1, 3),
                    "work_format": "Удалённо",
                    "skills": ["Python"],
                    "description": "Описание",
                },
                LayoutDriftError(PRIMARY_TITLE_SELECTOR, "нет заголовка/архива"),
            ]
        ),
    )
    mocker.patch.object(scheduler.scorer, "compute", return_value=42)

    await scheduler._run_parsing(0)

    async with scheduler_db() as session:
        logs = (
            await session.execute(select(ParsingLog).order_by(ParsingLog.id))
        ).scalars().all()
        success_logs = [log for log in logs if log.status == "success"]
        failed_logs = [log for log in logs if log.status == "failed"]
        assert len(success_logs) == 1
        assert success_logs[0].vacancies_found == 1
        assert len(failed_logs) == 1
        assert failed_logs[0].window_index == 0
        assert failed_logs[0].error_type == LAYOUT_DRIFT_ERROR_TYPE
        assert failed_logs[0].selector == PRIMARY_TITLE_SELECTOR
        progress = (await session.execute(select(ParsingProgress))).scalar_one()
        assert progress.last_page == 1
        vacancy = (await session.execute(select(Vacancy))).scalar_one()
        assert vacancy.hh_id == "1"
        assert vacancy.salary_text == "100 000 ₽"


async def test_force_parse_layout_drift_keeps_progress_and_cooldown_streak(
    scheduler, scheduler_db, mocker, caplog
):
    caplog.set_level(logging.ERROR, logger="app.scheduler.parsing_scheduler")
    search_url = settings.HH_SEARCH_URL
    async with scheduler_db() as session:
        session.add(ParsingProgress(search_url=search_url, last_page=5))
        await session.commit()

    mocker.patch.object(
        scheduler.list_parser,
        "fetch_ids",
        AsyncMock(side_effect=LayoutDriftError(CARD_SELECTOR, "unknown")),
    )
    past = utc_now_naive() - timedelta(minutes=5)
    scheduler._block_streak = 1
    scheduler._block_cooldown_until = past

    await scheduler.force_parse(pages=1)

    async with scheduler_db() as session:
        logs = (await session.execute(select(ParsingLog))).scalars().all()
        assert len(logs) == 1
        log = logs[0]
        assert log.window_index is None
        assert log.status == "failed"
        assert log.error_type == LAYOUT_DRIFT_ERROR_TYPE
        assert log.selector == CARD_SELECTOR
        assert log.vacancies_found == 0
        progress = (await session.execute(select(ParsingProgress))).scalar_one()
        assert progress.last_page == 5
    assert scheduler._block_streak == 1
    assert scheduler._block_cooldown_until == past
    assert any("ALERT дрейф вёрстки" in r.getMessage() for r in caplog.records)


async def test_force_parse_partial_detail_drift_records_failed_event(
    scheduler, scheduler_db, mocker
):
    mocker.patch.object(
        scheduler.list_parser,
        "fetch_ids",
        AsyncMock(
            return_value=[
                {
                    "id": "1",
                    "title": "Python Developer",
                    "url": "https://hh.ru/vacancy/1",
                },
                {
                    "id": "2",
                    "title": "Python Backend",
                    "url": "https://hh.ru/vacancy/2",
                },
            ]
        ),
    )
    mocker.patch.object(
        scheduler.detail_parser,
        "parse",
        AsyncMock(
            side_effect=[
                {
                    "salary": "100 000 ₽",
                    "experience": (1, 3),
                    "work_format": "Удалённо",
                    "skills": ["Python"],
                    "description": "Описание",
                },
                LayoutDriftError(PRIMARY_TITLE_SELECTOR, "нет заголовка/архива"),
            ]
        ),
    )
    mocker.patch.object(scheduler.scorer, "compute", return_value=42)

    await scheduler.force_parse(pages=1)

    async with scheduler_db() as session:
        logs = (await session.execute(select(ParsingLog))).scalars().all()
        assert len(logs) == 1
        log = logs[0]
        assert log.window_index is None
        assert log.status == "failed"
        assert log.error_type == LAYOUT_DRIFT_ERROR_TYPE
        assert log.selector == PRIMARY_TITLE_SELECTOR
        progress = (await session.execute(select(ParsingProgress))).scalar_one()
        assert progress.last_page == 1
        vacancy = (await session.execute(select(Vacancy))).scalar_one()
        assert vacancy.hh_id == "1"


async def test_run_parsing_failure_after_saved_page_keeps_vacancies_found(
    scheduler, scheduler_db, mocker
):
    mocker.patch.object(settings, "PAGES_PER_WINDOW", 2)
    mocker.patch.object(
        scheduler.list_parser,
        "fetch_ids",
        AsyncMock(
            side_effect=[
                [
                    {
                        "id": "1",
                        "title": "Python Developer",
                        "url": "https://hh.ru/vacancy/1",
                    }
                ],
                LayoutDriftError(CARD_SELECTOR, "неизвестное состояние списка"),
            ]
        ),
    )
    mocker.patch.object(
        scheduler.detail_parser,
        "parse",
        AsyncMock(
            return_value={
                "salary": "100 000 ₽",
                "experience": (1, 3),
                "work_format": "Удалённо",
                "skills": ["Python"],
                "description": "Описание",
            }
        ),
    )
    mocker.patch.object(scheduler.scorer, "compute", return_value=42)

    await scheduler._run_parsing(0)

    async with scheduler_db() as session:
        log = (await session.execute(select(ParsingLog))).scalar_one()
        assert log.status == "failed"
        assert log.error_type == LAYOUT_DRIFT_ERROR_TYPE
        assert log.selector == CARD_SELECTOR
        assert log.vacancies_found == 1
        progress = (await session.execute(select(ParsingProgress))).scalar_one()
        assert progress.last_page == 1
        vacancies_count = (
            await session.execute(select(func.count(Vacancy.hh_id)))
        ).scalar()
        assert vacancies_count == 1


def test_missing_optional_fields_summary_logged(scheduler, mocker, caplog):
    caplog.set_level(logging.WARNING, logger="app.scheduler.parsing_scheduler")
    mocker.patch.object(
        type(scheduler.detail_parser),
        "missing_field_counts",
        new_callable=mocker.PropertyMock,
        return_value={"salary": 2, "skills": 1},
    )

    scheduler._log_missing_optional_fields_summary("Window 0")

    assert any(
        "Window 0" in r.getMessage() and "salary" in r.getMessage()
        for r in caplog.records
    )
