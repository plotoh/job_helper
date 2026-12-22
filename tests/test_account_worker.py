# tests/test_account_worker.py
from datetime import date, datetime, time
from unittest.mock import AsyncMock

import pytest

from app.hh_client.response_result import ResponseResult
from app.hh_client.response_status import ResponseStatus
from app.scheduler.account_worker import AccountWorker
from app.utils.time_utils import MSK_TZ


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
        return_value=ResponseResult(status=ResponseStatus(status))
    )

    await worker._do_response(10, date.today())

    counted = status in (ResponseStatus.SUCCESS.value, ResponseStatus.WO_SOPROVOD.value)
    if counted:
        state_repo.increment_done.assert_awaited_once()
        vac_repo.increment_used_count.assert_awaited_once()
    elif status in (
        ResponseStatus.OUTCOME_UNKNOWN.value,
        ResponseStatus.UNCONFIRMED.value,
    ):
        # Исход неизвестен/не подтверждён: квоту расходуем, вакансию для других не закрываем.
        state_repo.increment_done.assert_awaited_once()
        vac_repo.increment_used_count.assert_not_called()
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


async def test_layout_drift_records_error_without_quota_or_used_count(
    worker, mocker, fake_session
):
    """layout_drift: response_errors с error_type, без done_count/used_count."""
    vacancy = mocker.Mock(
        hh_id="123", url="https://hh.ru/vacancy/123", title="Python Developer"
    )
    vac_repo = mocker.AsyncMock()
    vac_repo.get_random_unresponded.return_value = vacancy
    err_repo = mocker.AsyncMock()
    state_repo = mocker.AsyncMock()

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
    worker.response_service.respond_to_vacancy = AsyncMock(
        return_value=ResponseResult(
            status=ResponseStatus.LAYOUT_DRIFT,
            error_type="layout_drift",
            details="дрейф вёрстки: кнопка отклика не найдена",
        )
    )

    await worker._do_response(10, date.today())

    state_repo.increment_done.assert_not_called()
    vac_repo.increment_used_count.assert_not_called()
    err_repo.add.assert_awaited_once()
    assert err_repo.add.await_args.kwargs["error_type"] == "layout_drift"
    last = vac_repo.mark_responded.await_args
    assert last.kwargs["status"] == ResponseStatus.LAYOUT_DRIFT.value


async def test_wo_soprovod_is_marked_separately_from_success(
    worker, mocker, fake_session
):
    """wo_soprovod — подтверждённый успех, но статус отдельный от success."""
    vacancy = mocker.Mock(
        hh_id="123", url="https://hh.ru/vacancy/123", title="Python Developer"
    )
    vac_repo = mocker.AsyncMock()
    vac_repo.get_random_unresponded.return_value = vacancy
    err_repo = mocker.AsyncMock()
    state_repo = mocker.AsyncMock()
    state_repo.increment_done.return_value = 1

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
    worker.response_service.respond_to_vacancy = AsyncMock(
        return_value=ResponseResult(status=ResponseStatus.WO_SOPROVOD)
    )

    await worker._do_response(10, date.today())

    state_repo.increment_done.assert_awaited_once()
    vac_repo.increment_used_count.assert_awaited_once()
    err_repo.add.assert_not_called()
    last = vac_repo.mark_responded.await_args
    assert last.kwargs["status"] == ResponseStatus.WO_SOPROVOD.value
    assert last.kwargs["status"] != ResponseStatus.SUCCESS.value


async def test_exception_retries_vacancy_until_limit(worker, mocker, fake_session):
    """Exception из Playwright → pending (retry), а не терминальный failed."""
    vacancy = mocker.Mock(
        hh_id="123", url="https://hh.ru/vacancy/123", title="Python Developer"
    )
    vac_repo = mocker.AsyncMock()
    vac_repo.get_random_unresponded.return_value = vacancy
    err_repo = mocker.AsyncMock()
    err_repo.count_for_vacancy.return_value = 0
    state_repo = mocker.AsyncMock()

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
    worker.response_service.respond_to_vacancy = AsyncMock(
        side_effect=RuntimeError("browser crashed")
    )

    await worker._do_response(10, date.today())

    err_repo.count_for_vacancy.assert_awaited_once()
    err_repo.add.assert_awaited_once()
    assert err_repo.add.await_args.kwargs["error_type"] == "exception"
    last = vac_repo.mark_responded.await_args
    assert last.kwargs["status"] == "pending"
    assert last.kwargs["commit"] is False
    # ошибка и статус пишутся одним commit
    fake_session.commit.assert_awaited_once()


async def test_exception_becomes_failed_after_max_attempts(worker, mocker, fake_session):
    vacancy = mocker.Mock(
        hh_id="123", url="https://hh.ru/vacancy/123", title="Python Developer"
    )
    vac_repo = mocker.AsyncMock()
    vac_repo.get_random_unresponded.return_value = vacancy
    err_repo = mocker.AsyncMock()
    err_repo.count_for_vacancy.return_value = 10
    mocker.patch(
        "app.scheduler.account_worker.VacancyRepository", return_value=vac_repo
    )
    mocker.patch(
        "app.scheduler.account_worker.ResponseErrorRepository", return_value=err_repo
    )
    mocker.patch.object(worker, "_log_response", AsyncMock())
    worker.response_service.respond_to_vacancy = AsyncMock(
        side_effect=RuntimeError("browser crashed")
    )

    await worker._do_response(10, date.today())

    last = vac_repo.mark_responded.await_args
    assert last.kwargs["status"] == ResponseStatus.FAILED.value
    assert last.kwargs["commit"] is False


async def test_permanent_error_marks_failed_without_retry(
    worker, mocker, fake_session
):
    """Permanent-ошибка Playwright → сразу терминальный failed, без ретраев."""
    vacancy = mocker.Mock(
        hh_id="123", url="https://hh.ru/vacancy/123", title="Python Developer"
    )
    vac_repo = mocker.AsyncMock()
    vac_repo.get_random_unresponded.return_value = vacancy
    err_repo = mocker.AsyncMock()
    state_repo = mocker.AsyncMock()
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
    worker.response_service.respond_to_vacancy = AsyncMock(
        return_value=ResponseResult(
            status=ResponseStatus.FAILED,
            error_type="permanent",
            details="locator not found",
            transient=False,
        )
    )

    await worker._do_response(10, date.today())

    err_repo.count_for_vacancy.assert_not_awaited()
    final_calls = [
        call for call in vac_repo.mark_responded.await_args_list
        if call.kwargs.get("status") != "pending"
    ]
    assert len(final_calls) == 1
    assert final_calls[0].kwargs["status"] == ResponseStatus.FAILED.value
    assert final_calls[0].kwargs["commit"] is False
    state_repo.increment_done.assert_not_awaited()
    vac_repo.increment_used_count.assert_not_awaited()


async def test_transaction_rolls_back_when_increment_fails(worker, mocker, fake_session):
    """Сбой внутри транзакции → commit не вызывается, исключение не глотается."""
    vacancy = mocker.Mock(
        hh_id="123", url="https://hh.ru/vacancy/123", title="Python Developer"
    )
    vac_repo = mocker.AsyncMock()
    vac_repo.get_random_unresponded.return_value = vacancy
    vac_repo.increment_used_count.side_effect = RuntimeError("db down")
    mocker.patch(
        "app.scheduler.account_worker.VacancyRepository", return_value=vac_repo
    )
    mocker.patch("app.scheduler.account_worker.ResponseErrorRepository")
    mocker.patch("app.scheduler.account_worker.AccountStateRepository")
    mocker.patch.object(worker, "_log_response", AsyncMock())
    worker.response_service.respond_to_vacancy = AsyncMock(
        return_value=ResponseResult(status=ResponseStatus.SUCCESS)
    )

    with pytest.raises(RuntimeError):
        await worker._do_response(10, date.today())

    fake_session.commit.assert_not_awaited()


async def test_unknown_raw_status_recorded_with_original_value(worker, mocker, fake_session):
    """Сервис вернул статус вне enum → failed + unknown_status с исходным значением."""
    vacancy = mocker.Mock(
        hh_id="123", url="https://hh.ru/vacancy/123", title="Python Developer"
    )
    vac_repo = mocker.AsyncMock()
    vac_repo.get_random_unresponded.return_value = vacancy
    err_repo = mocker.AsyncMock()
    mocker.patch(
        "app.scheduler.account_worker.VacancyRepository", return_value=vac_repo
    )
    mocker.patch(
        "app.scheduler.account_worker.ResponseErrorRepository", return_value=err_repo
    )
    mocker.patch("app.scheduler.account_worker.AccountStateRepository")
    mocker.patch.object(worker, "_log_response", AsyncMock())
    worker.response_service.respond_to_vacancy = AsyncMock(
        return_value=ResponseResult(
            status=ResponseStatus.FAILED,
            raw_status="some_future_status",
            error_type="unknown_status",
        )
    )

    await worker._do_response(10, date.today())

    err_repo.add.assert_awaited_once()
    assert err_repo.add.await_args.kwargs["error_type"] == "unknown_status"
    assert "some_future_status" in err_repo.add.await_args.args[2]
    last = vac_repo.mark_responded.await_args
    assert last.kwargs["status"] == ResponseStatus.FAILED.value


async def test_transient_result_retries_as_pending(worker, mocker, fake_session):
    """Transient-результат сервиса (сбой Playwright) → pending, не терминальный failed."""
    vacancy = mocker.Mock(
        hh_id="123", url="https://hh.ru/vacancy/123", title="Python Developer"
    )
    vac_repo = mocker.AsyncMock()
    vac_repo.get_random_unresponded.return_value = vacancy
    err_repo = mocker.AsyncMock()
    err_repo.count_for_vacancy.return_value = 0
    mocker.patch(
        "app.scheduler.account_worker.VacancyRepository", return_value=vac_repo
    )
    mocker.patch(
        "app.scheduler.account_worker.ResponseErrorRepository", return_value=err_repo
    )
    mocker.patch.object(worker, "_log_response", AsyncMock())
    worker.response_service.respond_to_vacancy = AsyncMock(
        return_value=ResponseResult(
            status=ResponseStatus.FAILED,
            error_type="exception",
            details="browser crashed",
            transient=True,
        )
    )

    await worker._do_response(10, date.today())

    last = vac_repo.mark_responded.await_args
    assert last.kwargs["status"] == "pending"
    assert err_repo.add.await_args.kwargs["error_type"] == "exception"
    fake_session.commit.assert_awaited_once()


def _prepare_auth_unknown(worker, mocker, err_repo):
    vacancy = mocker.Mock(
        hh_id="123", url="https://hh.ru/vacancy/123", title="Python Developer"
    )
    vac_repo = mocker.AsyncMock()
    vac_repo.get_random_unresponded.return_value = vacancy
    mocker.patch(
        "app.scheduler.account_worker.VacancyRepository", return_value=vac_repo
    )
    mocker.patch(
        "app.scheduler.account_worker.ResponseErrorRepository", return_value=err_repo
    )
    mocker.patch.object(worker, "_log_response", AsyncMock())
    worker.response_service.respond_to_vacancy = AsyncMock(
        return_value=ResponseResult(
            status=ResponseStatus.FAILED,
            error_type="auth_unknown",
            details="не удалось определить статус авторизации",
            transient=True,
        )
    )
    return vac_repo


async def test_auth_unknown_exhaustion_pauses_account_without_failing_vacancy(
    worker, mocker, fake_session
):
    """Исчерпание auth_unknown: пауза аккаунта, вакансия остаётся retryable (pending)."""
    err_repo = mocker.AsyncMock()
    err_repo.count_for_vacancy.return_value = 0
    vac_repo = _prepare_auth_unknown(worker, mocker, err_repo)
    stop = mocker.patch.object(worker, "_stop_for_auth_review", AsyncMock())

    await worker._do_response(10, date.today())
    assert vac_repo.mark_responded.await_args.kwargs["status"] == "pending"
    stop.assert_not_awaited()

    err_repo.count_for_vacancy.return_value = 1
    await worker._do_response(10, date.today())
    # Вакансия не помечена терминальным failed, аккаунт остановлен.
    assert vac_repo.mark_responded.await_args.kwargs["status"] == "pending"
    assert all(
        call.kwargs.get("status") != ResponseStatus.FAILED.value
        for call in vac_repo.mark_responded.await_args_list
    )
    stop.assert_awaited_once()


async def test_three_auth_unknowns_stop_account(worker, mocker, fake_session):
    """Серия из 3 auth_unknown останавливает аккаунт на ручную проверку cookies."""
    err_repo = mocker.AsyncMock()
    err_repo.count_for_vacancy.return_value = 0
    _prepare_auth_unknown(worker, mocker, err_repo)
    stop = mocker.patch.object(worker, "_stop_for_auth_review", AsyncMock())

    for expected in (1, 2):
        await worker._do_response(10, date.today())
        assert worker.auth_failures == expected
        stop.assert_not_awaited()

    await worker._do_response(10, date.today())
    assert worker.auth_failures == 3
    stop.assert_awaited_once()


async def test_stop_for_auth_review_pauses_account(worker, mocker, fake_session):
    state_repo = mocker.AsyncMock()
    mocker.patch(
        "app.scheduler.account_worker.AccountStateRepository",
        return_value=state_repo,
    )

    await worker._stop_for_auth_review()

    args, kwargs = state_repo.update_status.await_args
    assert args[2] == 'paused'
    assert kwargs == {'pause_until': None, 'manual_override': False}
    assert worker.auth_paused is True
    # Задача остаётся живой, чтобы подхватить новый файл cookies без рестарта.
    assert not worker.stop_event.is_set()


async def test_auth_pause_resumes_after_cookie_update(
    worker, mocker, fake_session, tmp_path
):
    cookie_file = tmp_path / "user.txt"
    cookie_file.write_text("old", encoding="utf-8")
    worker.cookie_file = cookie_file
    worker.auth_paused = True
    worker.auth_failures = 3
    worker._auth_pause_cookie_digest = "old-digest"
    worker.browser_manager = mocker.AsyncMock()
    cookies = [{"name": "hhul", "value": "new"}]
    load = mocker.patch(
        "app.scheduler.account_worker.load_cookies_full",
        return_value=cookies,
    )
    state_repo = mocker.AsyncMock()
    mocker.patch(
        "app.scheduler.account_worker.AccountStateRepository",
        return_value=state_repo,
    )
    verify = mocker.patch.object(
        worker, "_verify_auth_logged_in", AsyncMock(return_value=True)
    )
    cookie_file.write_text("new", encoding="utf-8")

    await worker._handle_auth_pause()

    load.assert_called_once_with(str(cookie_file))
    worker.browser_manager.reload_cookies.assert_awaited_once_with(
        worker.context, cookies
    )
    verify.assert_awaited_once()
    state_repo.update_status.assert_awaited_once()
    assert state_repo.update_status.await_args.args[2] == 'active'
    assert worker.auth_paused is False
    assert worker.auth_failures == 0
    assert worker._auth_pause_cookie_digest is None


def _auth_paused_worker(worker, mocker, tmp_path):
    """Воркер на паузе авторизации с зафиксированным digest текущих cookies."""
    from app.hh_client.cookie_loader import cookie_file_digest

    cookie_file = tmp_path / "user.txt"
    cookie_file.write_text("same", encoding="utf-8")
    worker.cookie_file = cookie_file
    worker.auth_paused = True
    worker.auth_failures = 3
    worker._auth_pause_cookie_digest = cookie_file_digest(cookie_file)
    worker.browser_manager = mocker.AsyncMock()
    return cookie_file


async def test_auth_pause_resumes_on_manual_ui_resume(
    worker, mocker, fake_session, tmp_path
):
    _auth_paused_worker(worker, mocker, tmp_path)
    state_repo = mocker.AsyncMock()
    state_repo.get_for_today.return_value = mocker.Mock(status='active')
    mocker.patch(
        "app.scheduler.account_worker.AccountStateRepository",
        return_value=state_repo,
    )
    verify = mocker.patch.object(
        worker, "_verify_auth_logged_in", AsyncMock(return_value=True)
    )

    await worker._handle_auth_pause()

    verify.assert_awaited_once()
    state_repo.update_status.assert_awaited_once()
    assert state_repo.update_status.await_args.args[2] == 'active'
    assert worker.auth_paused is False
    assert worker.auth_failures == 0
    assert worker._auth_pause_cookie_digest is None


async def test_paused_with_manual_override_is_not_auth_pause(
    worker, mocker, fake_session
):
    """paused + manual_override — ручной режим, а не пауза авторизации."""
    state = mocker.Mock(
        daily_limit=10,
        done_count=0,
        status="paused",
        pauses=[],
        manual_override=True,
        pause_until=None,
    )
    state_repo = mocker.AsyncMock()
    state_repo.get_for_today.return_value = state
    mocker.patch(
        "app.scheduler.account_worker.AccountStateRepository",
        return_value=state_repo,
    )
    handle = mocker.patch.object(worker, "_handle_auth_pause", AsyncMock())
    mocker.patch.object(worker, "_interruptible_sleep", AsyncMock())
    mocker.patch(
        "app.scheduler.account_worker.get_setting",
        AsyncMock(return_value='true'),
    )
    do_response = mocker.patch.object(worker, "_do_response", AsyncMock())

    worker.auth_paused = False
    await worker._run_iteration()

    handle.assert_not_awaited()
    do_response.assert_awaited_once()
    assert worker.auth_paused is False


async def test_pending_new_day_keeps_auth_pause(
    worker, mocker, fake_session, tmp_path
):
    """pending нового дня не снимает паузу авторизации."""
    _auth_paused_worker(worker, mocker, tmp_path)
    state = mocker.Mock(status='pending', pause_until=None, manual_override=False)
    state_repo = mocker.AsyncMock()
    state_repo.get_for_today.return_value = state
    mocker.patch(
        "app.scheduler.account_worker.AccountStateRepository",
        return_value=state_repo,
    )
    sleep = mocker.patch.object(worker, "_interruptible_sleep", AsyncMock())

    await worker._handle_auth_pause()

    state_repo.update_status.assert_awaited_once()
    args, kwargs = state_repo.update_status.await_args
    assert args[0] == worker.account_id
    assert args[2] == 'paused'
    assert kwargs == {'pause_until': None, 'manual_override': False}
    assert worker.auth_paused is True
    sleep.assert_awaited_once()


async def test_missing_state_new_day_keeps_auth_pause(
    worker, mocker, fake_session, tmp_path
):
    """Отсутствующий state нового дня создаётся в paused, а не active."""
    _auth_paused_worker(worker, mocker, tmp_path)
    state_repo = mocker.AsyncMock()
    state_repo.get_for_today.return_value = None
    mocker.patch(
        "app.scheduler.account_worker.AccountStateRepository",
        return_value=state_repo,
    )
    ensure = mocker.patch(
        "app.scheduler.account_worker.ensure_daily_state", AsyncMock()
    )
    sleep = mocker.patch.object(worker, "_interruptible_sleep", AsyncMock())

    await worker._handle_auth_pause()

    ensure.assert_awaited_once()
    assert ensure.await_args.kwargs['status'] == 'paused'
    assert worker.auth_paused is True
    sleep.assert_awaited_once()


@pytest.mark.parametrize("verify_result", [False, None])
async def test_cookie_update_failed_verification_keeps_auth_pause(
    worker, mocker, fake_session, tmp_path, verify_result
):
    """Новые cookies без подтверждения авторизации: пауза, без повторного reload."""
    from app.hh_client.cookie_loader import cookie_file_digest

    cookie_file = tmp_path / "user.txt"
    cookie_file.write_text("old", encoding="utf-8")
    worker.cookie_file = cookie_file
    worker.auth_paused = True
    worker.auth_failures = 3
    worker._auth_pause_cookie_digest = "old-digest"
    worker.browser_manager = mocker.AsyncMock()
    cookies = [{"name": "hhul", "value": "new"}]
    load = mocker.patch(
        "app.scheduler.account_worker.load_cookies_full",
        return_value=cookies,
    )
    state_repo = mocker.AsyncMock()
    state_repo.get_for_today.return_value = mocker.Mock(
        status='paused', pause_until=None, manual_override=False
    )
    mocker.patch(
        "app.scheduler.account_worker.AccountStateRepository",
        return_value=state_repo,
    )
    verify = mocker.patch.object(
        worker, "_verify_auth_logged_in",
        AsyncMock(return_value=verify_result),
    )
    mocker.patch.object(worker, "_interruptible_sleep", AsyncMock())
    cookie_file.write_text("new", encoding="utf-8")
    new_digest = cookie_file_digest(cookie_file)

    await worker._handle_auth_pause()

    assert worker.auth_paused is True
    assert worker.auth_failures == 3
    assert worker._auth_pause_cookie_digest == new_digest
    state_repo.update_status.assert_not_awaited()
    load.assert_called_once()
    verify.assert_awaited_once()

    # Повторный тик с теми же cookies не перезагружает их заново.
    await worker._handle_auth_pause()
    assert load.call_count == 1
    assert verify.await_count == 1
    assert worker.auth_paused is True


@pytest.mark.parametrize("manual_override", [False, True])
async def test_manual_resume_without_auth_confirmation_returns_to_pause(
    worker, mocker, fake_session, tmp_path, manual_override
):
    """Ручной resume (/resume или /manual?enabled=true) без проверки → paused."""
    _auth_paused_worker(worker, mocker, tmp_path)
    state = mocker.Mock(
        status='active', pause_until=None, manual_override=manual_override
    )
    state_repo = mocker.AsyncMock()
    state_repo.get_for_today.return_value = state
    mocker.patch(
        "app.scheduler.account_worker.AccountStateRepository",
        return_value=state_repo,
    )
    mocker.patch.object(
        worker, "_verify_auth_logged_in", AsyncMock(return_value=False)
    )
    sleep = mocker.patch.object(worker, "_interruptible_sleep", AsyncMock())

    await worker._handle_auth_pause()

    state_repo.update_status.assert_awaited_once()
    args, kwargs = state_repo.update_status.await_args
    assert args[0] == worker.account_id
    assert args[2] == 'paused'
    assert kwargs == {'pause_until': None, 'manual_override': False}
    assert worker.auth_paused is True
    sleep.assert_awaited_once()


async def test_verify_auth_logged_in_checks_new_page(worker, mocker):
    page = mocker.AsyncMock()
    worker.context.new_page = mocker.AsyncMock(return_value=page)
    check = mocker.patch(
        "app.scheduler.account_worker.is_logged_in",
        AsyncMock(return_value=True),
    )

    result = await worker._verify_auth_logged_in()

    assert result is True
    page.goto.assert_awaited_once()
    assert page.goto.await_args.args[0] == "https://hh.ru/"
    check.assert_awaited_once()
    page.close.assert_awaited_once()


def test_setup_account_logger_updates_level_on_reuse(mocker, tmp_path):
    """Повторный вызов (hot-reload) применяет новый LOG_LEVEL."""
    import logging

    from app.config import settings as app_settings
    from app.scheduler.account_worker import setup_account_logger

    mocker.patch.object(app_settings, "LOGS_DIR", str(tmp_path))
    logger = setup_account_logger(999)
    logger.setLevel(logging.WARNING)

    mocker.patch.object(app_settings, "LOG_LEVEL", "DEBUG")
    again = setup_account_logger(999)

    assert again is logger
    assert again.level == logging.DEBUG
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()


async def test_midnight_rollover_keeps_iteration_day(worker, mocker, fake_session):
    """Дата берётся один раз в начале итерации: полночь не даёт двойной отклик."""
    worker.work_start = time(0, 0)
    worker.work_end = time(23, 59)
    start = datetime(2027, 1, 1, 23, 59, 58, tzinfo=MSK_TZ)
    after_midnight = datetime(2027, 1, 2, 0, 0, 5, tzinfo=MSK_TZ)
    mocker.patch(
        "app.scheduler.account_worker.msk_now",
        side_effect=[start, after_midnight],
    )

    state = mocker.Mock(
        daily_limit=10,
        done_count=0,
        status='active',
        pauses=[],
        manual_override=False,
        pause_until=None,
    )
    state_repo = mocker.AsyncMock()
    state_repo.get_for_today.return_value = state
    mocker.patch(
        "app.scheduler.account_worker.AccountStateRepository",
        return_value=state_repo,
    )
    mocker.patch.object(worker, "_interruptible_sleep", AsyncMock())
    mocker.patch(
        "app.scheduler.account_worker.get_setting",
        AsyncMock(return_value='true'),
    )
    do_response = mocker.patch.object(worker, "_do_response", AsyncMock())

    await worker._run_iteration()

    assert state_repo.get_for_today.await_args.args[1] == date(2027, 1, 1)
    assert do_response.await_args.args == (10, date(2027, 1, 1))


async def test_auth_required_pauses_account_immediately(worker, mocker, fake_session):
    """auth_required сразу переводит аккаунт в паузу авторизации, не ждёт серии."""
    vacancy = mocker.Mock(
        hh_id="123", url="https://hh.ru/vacancy/123", title="Python Developer"
    )
    vac_repo = mocker.AsyncMock()
    vac_repo.get_random_unresponded.return_value = vacancy
    err_repo = mocker.AsyncMock()
    state_repo = mocker.AsyncMock()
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
    worker.response_service.respond_to_vacancy = AsyncMock(
        return_value=ResponseResult(status=ResponseStatus.AUTH_REQUIRED)
    )

    await worker._do_response(10, date.today())

    assert worker.auth_paused is True
    assert state_repo.update_status.await_args.args[2] == "paused"
    assert state_repo.update_status.await_args.kwargs == {
        "pause_until": None,
        "manual_override": False,
    }
    err_repo.add.assert_awaited_once()
    assert err_repo.add.await_args.kwargs["error_type"] == "auth_required"


async def test_unconfirmed_records_error_and_spends_quota(worker, mocker, fake_session):
    """unconfirmed: ????????? ??????? ?????, ?? ??????????? used_count, ????? unconfirmed ??????."""
    vacancy = mocker.Mock(
        hh_id="123", url="https://hh.ru/vacancy/123", title="Python Developer"
    )
    vac_repo = mocker.AsyncMock()
    vac_repo.get_random_unresponded.return_value = vacancy
    err_repo = mocker.AsyncMock()
    err_repo.add.return_value = mocker.Mock(id=77)
    err_repo.attach_artifacts = mocker.AsyncMock()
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
    log = mocker.patch.object(worker, "_log_response", AsyncMock())
    worker.response_service.respond_to_vacancy = AsyncMock(
        return_value=ResponseResult(
            status=ResponseStatus.UNCONFIRMED,
            artifacts=["logs/debug/a.png", "logs/debug/a.html", "logs/debug/a.qa.json"],
        )
    )

    await worker._do_response(10, date.today())

    state_repo.increment_done.assert_awaited_once()
    vac_repo.increment_used_count.assert_not_called()
    err_repo.add.assert_awaited_once()
    assert err_repo.add.await_args.kwargs["error_type"] == "unconfirmed"
    err_repo.attach_artifacts.assert_awaited_once_with(77, ["logs/debug/a.png", "logs/debug/a.html", "logs/debug/a.qa.json"], commit=False)
    assert vac_repo.mark_responded.await_args.kwargs["status"] == "unconfirmed"
    assert log.await_args.args[3] == "unconfirmed"


async def test_paused_without_pause_until_skips_selection_and_sending(
    worker, mocker, fake_session
):
    """Рестарт с паузой авторизации (paused без pause_until) не выбирает вакансию."""
    state = mocker.Mock(
        daily_limit=10,
        done_count=0,
        status="paused",
        pauses=[],
        manual_override=False,
        pause_until=None,
    )
    state_repo = mocker.AsyncMock()
    state_repo.get_for_today.return_value = state
    mocker.patch(
        "app.scheduler.account_worker.AccountStateRepository",
        return_value=state_repo,
    )
    handle = mocker.patch.object(worker, "_handle_auth_pause", AsyncMock())
    send = mocker.patch.object(worker, "_do_response", AsyncMock())

    worker.auth_paused = False
    await worker._run_iteration()

    assert worker.auth_paused is True
    handle.assert_awaited_once()
    send.assert_not_awaited()
