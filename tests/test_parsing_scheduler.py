# tests/test_parsing_scheduler.py
"""Smoke-тесты парсинга: ранний выход и отсутствие побочных эффектов."""
from unittest.mock import AsyncMock

import pytest

from app.scheduler.parsing_scheduler import ParsingScheduler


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
