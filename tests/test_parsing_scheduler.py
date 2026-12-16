# tests/test_parsing_scheduler.py
"""Smoke-тесты парсинга: ранний выход и отсутствие побочных эффектов."""
from unittest.mock import AsyncMock

import pytest

from app.config import settings
from app.scheduler.parsing_scheduler import ParsingScheduler
from app.utils.time_utils import MSK_TZ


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

    assert len(result) == 1
    assert result[0]["salary"] == "100 000"
    assert result[0]["score"] == 42
    assert result[0]["level"] == "regular"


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
