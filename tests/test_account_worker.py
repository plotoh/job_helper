# tests/test_account_worker.py
import pytest
from datetime import date, time
from unittest.mock import AsyncMock

from app.hh_client.response_status import ResponseStatus
from app.scheduler.account_worker import AccountWorker


class _FakeSession:
    """Минимальный async-context-manager вместо реальной сессии БД."""

    def __init__(self, mock):
        self.mock = mock

    async def __aenter__(self):
        return self.mock

    async def __aexit__(self, *exc_info):
        return False


@pytest.fixture
def worker(mocker, mock_browser_context):
    mocker.patch.object(AccountWorker, "_apply_settings")
    mocker.patch(
        "app.scheduler.account_worker.setup_account_logger",
        return_value=mocker.Mock(),
    )
    account = mocker.Mock()
    account.id = 1
    account.resume_id = "res123"
    account.tg_username = "user"
    account.is_enabled = True
    w = AccountWorker(
        account=account,
        browser_context=mock_browser_context,
        template="Hello {vacancy_name}",
    )
    w.cfg = {"include_junior": True, "include_senior": True}
    w.work_start = time(9, 0)
    w.work_end = time(18, 0)
    return w


@pytest.fixture
def fake_session(mocker):
    session = mocker.AsyncMock()
    mocker.patch(
        "app.scheduler.account_worker.AsyncSessionLocal",
        side_effect=lambda: _FakeSession(session),
    )
    return session


def test_check_pause(worker):
    pauses = [{"start": "12:00", "end": "13:00"}]
    in_pause, end = worker._check_pause(time(12, 30), pauses)
    assert in_pause is True
    assert end == time(13, 0)

    in_pause, end = worker._check_pause(time(14, 0), pauses)
    assert in_pause is False
    assert end is None


def test_next_pause_start(worker):
    pauses = [{"start": "12:00", "end": "13:00"}, {"start": "15:00", "end": "16:00"}]
    assert worker._next_pause_start(time(13, 30), pauses) == time(15, 0)
    assert worker._next_pause_start(time(16, 30), pauses) is None


@pytest.mark.parametrize("status", [s.value for s in ResponseStatus])
async def test_do_response_writes_single_final_status(
    worker, mocker, fake_session, status
):
    vacancy = mocker.Mock(
        hh_id="123", url="https://hh.ru/vacancy/123", title="Python Developer"
    )
    vac_repo = mocker.AsyncMock()
    vac_repo.get_random_unresponded.return_value = vacancy
    err_repo = mocker.AsyncMock()
    state_repo = mocker.AsyncMock()
    state_repo.increment_done.return_value = 5

    mocker.patch(
        "app.scheduler.account_worker.VacancyRepository", return_value=vac_repo
    )
    mocker.patch(
        "app.scheduler.account_worker.ResponseErrorRepository", return_value=err_repo
    )
    mocker.patch(
        "app.scheduler.account_worker.AccountStateRepository", return_value=state_repo
    )
    mocker.patch.object(worker, "_log_response", AsyncMock())
    mocker.patch.object(worker, "_interruptible_sleep", AsyncMock())
    worker.response_service.respond_to_vacancy = AsyncMock(
        return_value=ResponseStatus(status)
    )

    await worker._do_response(10, date.today())

    counted = status in (ResponseStatus.SUCCESS.value, ResponseStatus.WO_SOPROVOD.value)
    if counted:
        state_repo.increment_done.assert_awaited_once()
        vac_repo.increment_used_count.assert_awaited_once()
    else:
        state_repo.increment_done.assert_not_called()
        vac_repo.increment_used_count.assert_not_called()

    final_calls = [
        call for call in vac_repo.mark_responded.await_args_list
        if call.kwargs.get("status") != "pending"
    ]
    assert len(final_calls) == 1
    assert final_calls[0].kwargs["status"] == status
    # Результат пишется без собственного commit — коммит один, в _do_response.
    assert final_calls[0].kwargs["commit"] is False
