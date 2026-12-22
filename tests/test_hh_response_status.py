# tests/test_hh_response_status.py
"""Честные статусы HHResponseService: без ложного успеха и без ложного логина."""
from unittest.mock import AsyncMock

import pytest

from app.hh_client import debug_dump, response_states
from app.hh_client.hh_response import (
    ERROR_CODE_SELECTOR,
    GUEST_FORM_FALLBACK_MARKERS,
    GUEST_MARKERS,
    SUCCESS_SELECTORS,
    AuthUndeterminedError,
    HHResponseService,
    TransientResponseError,
    is_permanent_response_error,
)
from app.hh_client.response_status import ResponseStatus


def _page_with_button(mocker):
    """Page, у которой есть кликабельная кнопка и поле письма."""
    page = mocker.Mock()
    locator = mocker.Mock()
    locator.count = AsyncMock(return_value=1)
    locator.first = mocker.Mock()
    locator.first.count = AsyncMock(return_value=1)
    locator.first.is_visible = AsyncMock(return_value=True)
    locator.first.click = AsyncMock()
    locator.first.fill = AsyncMock()
    locator.first.scroll_into_view_if_needed = AsyncMock()
    page.locator.return_value = locator
    page.wait_for_selector = AsyncMock()
    return page


async def test_is_logged_in_returns_none_on_unknown_layout(mocker):
    service = HHResponseService()
    page = mocker.Mock()
    locator = mocker.Mock()
    locator.count = AsyncMock(return_value=0)
    page.locator.return_value = locator

    assert await service._is_logged_in(page) is None


async def test_is_logged_in_returns_false_on_guest_form(mocker):
    service = HHResponseService()
    page = mocker.Mock()
    locator = mocker.Mock()
    locator.count = AsyncMock(return_value=1)
    locator.first = mocker.Mock()
    locator.first.is_visible = AsyncMock(return_value=True)
    page.locator.return_value = locator

    assert await service._is_logged_in(page) is False


async def test_attach_letter_without_success_marker_is_unconfirmed(mocker):
    service = HHResponseService()
    page = _page_with_button(mocker)
    letter_field = mocker.Mock()
    letter_field.click = AsyncMock()
    letter_field.fill = AsyncMock()

    mocker.patch.object(service, "_close_overlays", AsyncMock())
    mocker.patch.object(service, "_safe_click", AsyncMock(return_value=True))
    mocker.patch.object(service, "_check_iframe", AsyncMock(return_value=None))
    mocker.patch.object(service, "_find_letter_field", AsyncMock(return_value=letter_field))
    mocker.patch.object(service, "_is_test_modal", AsyncMock(return_value=False))
    mocker.patch.object(service, "_has_success_marker", AsyncMock(return_value=False))
    mocker.patch.object(
        service, "_has_response_without_letter_marker", AsyncMock(return_value=False)
    )
    mocker.patch.object(service, "_is_login_required", AsyncMock(return_value=False))
    mocker.patch.object(service, "_get_error_code", AsyncMock(return_value=None))
    mocker.patch.object(service, "_has_error_notification", AsyncMock(return_value=False))
    mocker.patch.object(service, "_dump_page_debug", AsyncMock())
    mocker.patch("app.hh_client.hh_response.asyncio.sleep", AsyncMock())

    assert await service._attach_cover_letter(page, "Привет") == "unconfirmed"


async def test_attach_letter_with_success_marker_is_success(mocker):
    service = HHResponseService()
    page = _page_with_button(mocker)
    letter_field = mocker.Mock()
    letter_field.click = AsyncMock()
    letter_field.fill = AsyncMock()

    mocker.patch.object(service, "_close_overlays", AsyncMock())
    mocker.patch.object(service, "_safe_click", AsyncMock(return_value=True))
    mocker.patch.object(service, "_check_iframe", AsyncMock(return_value=None))
    mocker.patch.object(service, "_find_letter_field", AsyncMock(return_value=letter_field))
    mocker.patch.object(service, "_is_test_modal", AsyncMock(return_value=False))
    mocker.patch.object(service, "_has_success_marker", AsyncMock(return_value=True))
    mocker.patch.object(
        service, "_has_response_without_letter_marker", AsyncMock(return_value=False)
    )
    mocker.patch("app.hh_client.hh_response.asyncio.sleep", AsyncMock())

    assert await service._attach_cover_letter(page, "Привет") == "success"


async def test_attach_letter_click_failure_is_failed_not_wo_soprovod(mocker):
    service = HHResponseService()
    page = mocker.Mock()
    mocker.patch.object(service, "_find_attach_button", AsyncMock(return_value=mocker.Mock()))
    mocker.patch.object(service, "_close_overlays", AsyncMock())
    mocker.patch.object(service, "_safe_click", AsyncMock(return_value=False))
    dump = mocker.patch.object(service, "_dump_page_debug", AsyncMock())

    assert await service._attach_cover_letter(page, "Привет") == ResponseStatus.FAILED
    dump.assert_awaited_once_with(page, "attach_click_failed")


async def test_attach_letter_no_field_is_failed_not_wo_soprovod(mocker):
    service = HHResponseService()
    page = mocker.Mock()
    mocker.patch.object(service, "_find_attach_button", AsyncMock(return_value=mocker.Mock()))
    mocker.patch.object(service, "_close_overlays", AsyncMock())
    mocker.patch.object(service, "_safe_click", AsyncMock(return_value=True))
    mocker.patch.object(service, "_locate_letter_field", AsyncMock(return_value=None))
    mocker.patch.object(service, "_is_test_modal", AsyncMock(return_value=False))
    dump = mocker.patch.object(service, "_dump_page_debug", AsyncMock())
    mocker.patch("app.hh_client.hh_response.asyncio.sleep", AsyncMock())

    assert await service._attach_cover_letter(page, "Привет") == ResponseStatus.FAILED
    dump.assert_awaited_once_with(page, "attach_no_field")


async def test_attach_letter_fill_failure_is_failed(mocker):
    service = HHResponseService()
    page = mocker.Mock()
    letter_field = mocker.Mock()
    mocker.patch.object(service, "_find_attach_button", AsyncMock(return_value=mocker.Mock()))
    mocker.patch.object(service, "_close_overlays", AsyncMock())
    mocker.patch.object(service, "_safe_click", AsyncMock(return_value=True))
    mocker.patch.object(service, "_locate_letter_field", AsyncMock(return_value=letter_field))
    mocker.patch.object(service, "_is_test_modal", AsyncMock(return_value=False))
    mocker.patch.object(
        service, "_fill_letter_field", AsyncMock(side_effect=RuntimeError("fill"))
    )
    dump = mocker.patch.object(service, "_dump_page_debug", AsyncMock())

    assert await service._attach_cover_letter(page, "Привет") == ResponseStatus.FAILED
    dump.assert_awaited_once_with(page, "attach_fill_failed")


async def test_attach_letter_submit_click_failure_is_failed(mocker):
    service = HHResponseService()
    page = mocker.Mock()
    letter_field = mocker.Mock()
    mocker.patch.object(service, "_find_attach_button", AsyncMock(return_value=mocker.Mock()))
    mocker.patch.object(service, "_close_overlays", AsyncMock())
    mocker.patch.object(service, "_safe_click", AsyncMock(side_effect=[True, False]))
    mocker.patch.object(service, "_locate_letter_field", AsyncMock(return_value=letter_field))
    mocker.patch.object(service, "_is_test_modal", AsyncMock(return_value=False))
    mocker.patch.object(service, "_fill_letter_field", AsyncMock())
    mocker.patch.object(service, "_find_submit_button", AsyncMock(return_value=mocker.Mock()))
    dump = mocker.patch.object(service, "_dump_page_debug", AsyncMock())

    assert await service._attach_cover_letter(page, "Привет") == ResponseStatus.FAILED
    dump.assert_awaited_once_with(page, "attach_submit_click_failed")


async def test_unknown_raw_status_is_preserved_in_result(mocker):
    """Неизвестная строка статуса не теряется: FAILED + raw_status + unknown_status."""
    service = HHResponseService()
    mocker.patch.object(
        service, "_respond_to_vacancy", AsyncMock(return_value="some_future_status")
    )

    result = await service.respond_to_vacancy("https://hh.ru/vacancy/1", "r", "m", mocker.Mock())

    assert result.status == ResponseStatus.FAILED
    assert result.raw_status == "some_future_status"
    assert result.error_type == "unknown_status"
    assert "some_future_status" in result.details
    assert result.transient is False


async def test_transient_error_becomes_transient_result(mocker):
    """Сбой исполнения → transient-результат для политики повторов воркера."""
    service = HHResponseService()
    mocker.patch.object(
        service,
        "_respond_to_vacancy",
        AsyncMock(side_effect=TransientResponseError("browser crashed")),
    )

    result = await service.respond_to_vacancy("https://hh.ru/vacancy/1", "r", "m", mocker.Mock())

    assert result.status == ResponseStatus.FAILED
    assert result.transient is True
    assert result.error_type == "exception"
    assert "browser crashed" in result.details


async def test_undetermined_auth_becomes_transient_auth_unknown(mocker):
    """Ни логина, ни профиля → transient auth_unknown (воркер считает серию)."""
    service = HHResponseService()
    mocker.patch.object(
        service,
        "_respond_to_vacancy",
        AsyncMock(side_effect=AuthUndeterminedError("не определить")),
    )

    result = await service.respond_to_vacancy(
        "https://hh.ru/vacancy/1", "r", "m", mocker.Mock()
    )

    assert result.status == ResponseStatus.FAILED
    assert result.transient is True
    assert result.error_type == "auth_unknown"


@pytest.mark.parametrize(
    "message",
    [
        "Timeout 30000ms exceeded",
        "Target closed",
        "net::ERR_CONNECTION_RESET",
        "strict mode violation: locator resolved to 2 elements",
        "element is not attached to the DOM",
    ],
)
def test_transient_errors_are_not_permanent(message):
    """Таймауты/сеть/строгий режим — повторяем, а не закрываем вакансию."""
    assert is_permanent_response_error(RuntimeError(message)) is False


@pytest.mark.parametrize(
    "message",
    [
        "locator resolved to 0 elements",
        "no element found for selector",
        "Locator not found",
    ],
)
def test_locator_not_found_is_permanent(message):
    assert is_permanent_response_error(RuntimeError(message)) is True


def _visible_locator(mocker, *, visible: bool = True):
    loc = mocker.Mock()
    loc.count = AsyncMock(return_value=1)
    loc.first = mocker.Mock()
    loc.first.is_visible = AsyncMock(return_value=visible)
    return loc


def _empty_locator(mocker):
    loc = mocker.Mock()
    loc.count = AsyncMock(return_value=0)
    return loc


def _page_by_selector(mocker, visible_selectors: set[str]):
    page = mocker.Mock()

    def locator(sel):
        if sel in visible_selectors:
            return _visible_locator(mocker)
        return _empty_locator(mocker)

    page.locator.side_effect = locator
    return page


async def test_is_logged_in_detects_visible_header_login_button(mocker):
    service = HHResponseService()
    selector = 'a[data-qa*="mainmenu_loginButton"]'
    page = _page_by_selector(mocker, {selector})

    assert await service._is_logged_in(page) is False


async def test_is_logged_in_detects_visible_logged_in_marker(mocker):
    service = HHResponseService()
    selector = '[data-qa="applicant-header-resumes"]'
    page = _page_by_selector(mocker, {selector})

    assert await service._is_logged_in(page) is True


async def test_is_logged_in_detects_hidden_logged_in_marker_in_dom(mocker):
    service = HHResponseService()
    guest_selectors = set(GUEST_MARKERS) | set(GUEST_FORM_FALLBACK_MARKERS)
    page = mocker.Mock()

    def locator(sel):
        if sel in guest_selectors:
            return _empty_locator(mocker)
        return _visible_locator(mocker, visible=False)

    page.locator.side_effect = locator

    assert await service._is_logged_in(page) is True


async def test_is_test_modal_reads_current_error_code(mocker):
    service = HHResponseService()
    page = mocker.Mock()

    def locator(sel):
        if sel == ERROR_CODE_SELECTOR:
            loc = _visible_locator(mocker)
            loc.first.get_attribute = AsyncMock(return_value="test-required")
            return loc
        return _empty_locator(mocker)

    page.locator.side_effect = locator

    assert await service._is_test_modal(page) is True


async def test_success_marker_detects_current_notification(mocker):
    service = HHResponseService()
    selector = SUCCESS_SELECTORS[0]
    page = _page_by_selector(mocker, {selector})

    assert await service._has_success_marker(page) is True


async def test_attach_letter_with_test_modal_requires_test(mocker):
    service = HHResponseService()
    page = _page_with_button(mocker)
    mocker.patch.object(service, "_close_overlays", AsyncMock())
    mocker.patch.object(service, "_safe_click", AsyncMock(return_value=True))
    mocker.patch.object(service, "_locate_letter_field", AsyncMock(return_value=None))
    mocker.patch.object(service, "_is_test_modal", AsyncMock(return_value=True))

    assert await service._attach_cover_letter(page, "Привет") == ResponseStatus.TEST_REQUIRED


async def test_wait_for_submit_outcome_maps_error_code(mocker):
    service = HHResponseService()
    page = mocker.Mock()
    mocker.patch.object(service, "_is_test_modal", AsyncMock(return_value=False))
    mocker.patch.object(service, "_has_success_marker", AsyncMock(return_value=False))
    mocker.patch.object(service, "_is_login_required", AsyncMock(return_value=False))
    mocker.patch.object(service, "_get_error_code", AsyncMock(return_value="letter-required"))
    mocker.patch.object(service, "_has_error_notification", AsyncMock(return_value=False))

    assert await service._wait_for_submit_outcome(page) == ResponseStatus.FAILED


async def test_wait_for_submit_outcome_detects_success(mocker):
    service = HHResponseService()
    page = mocker.Mock()
    mocker.patch.object(service, "_is_test_modal", AsyncMock(return_value=False))
    mocker.patch.object(service, "_has_success_marker", AsyncMock(return_value=True))

    assert await service._wait_for_submit_outcome(page) == ResponseStatus.SUCCESS


def _patch_empty_verify_checks(service, mocker):
    patch = mocker.patch.object
    patch(service, "_handle_dialogs", AsyncMock())
    patch(service, "_is_test_modal", AsyncMock(return_value=False))
    patch(service, "_is_login_required", AsyncMock(return_value=False))
    patch(service, "_is_vacancy_archived", AsyncMock(return_value=False))
    patch(service, "_find_attach_button", AsyncMock(return_value=None))
    patch(service, "_has_success_marker", AsyncMock(return_value=False))
    patch(service, "_is_already_responded", AsyncMock(return_value=False))
    patch(service, "_get_error_code", AsyncMock(return_value=None))
    patch(service, "_has_error_notification", AsyncMock(return_value=False))


async def test_verify_post_click_outcome_reload_error_is_unconfirmed(mocker):
    """Ошибка reload при верификации → UNCONFIRMED, не успех."""
    service = HHResponseService()
    page = mocker.Mock()
    page.reload = AsyncMock(side_effect=RuntimeError("net::ERR_FAILED"))

    result = await service._verify_post_click_outcome(page)

    assert result == ResponseStatus.UNCONFIRMED


async def test_verify_post_click_outcome_timeout_is_unconfirmed(
    mocker, monkeypatch
):
    """Нет определённого состояния по таймауту → UNCONFIRMED."""
    service = HHResponseService()
    page = mocker.Mock()
    page.reload = AsyncMock()
    _patch_empty_verify_checks(service, mocker)
    monkeypatch.setattr(response_states, "VERIFY_OUTCOME_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(response_states, "POLL_INTERVAL_SECONDS", 0.01)

    result = await service._verify_post_click_outcome(page)

    assert result == ResponseStatus.UNCONFIRMED


async def test_verify_post_click_outcome_polls_until_marker_appears(
    mocker, monkeypatch
):
    """Маркер успеха появился после domcontentloaded → poll дожидается его."""
    service = HHResponseService()
    page = mocker.Mock()
    page.reload = AsyncMock()
    _patch_empty_verify_checks(service, mocker)
    calls = {"n": 0}

    def _marker(*_args):
        calls["n"] += 1
        return calls["n"] >= 2

    mocker.patch.object(
        service, "_has_success_marker", AsyncMock(side_effect=_marker)
    )
    monkeypatch.setattr(response_states, "VERIFY_OUTCOME_WAIT_SECONDS", 0.5)
    monkeypatch.setattr(response_states, "POLL_INTERVAL_SECONDS", 0.01)

    result = await service._verify_post_click_outcome(page)

    assert result == ResponseStatus.SUCCESS
    assert calls["n"] >= 2


async def test_verify_post_click_outcome_explicit_without_letter_is_wo_soprovod(
    mocker, monkeypatch
):
    """Явное подтверждение hh.ru без письма после reload → WO_SOPROVOD."""
    service = HHResponseService()
    page = mocker.Mock()
    page.reload = AsyncMock()
    _patch_empty_verify_checks(service, mocker)
    mocker.patch.object(
        service, "_has_success_marker", AsyncMock(return_value=True)
    )
    mocker.patch.object(
        service, "_has_response_without_letter_marker", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(response_states, "VERIFY_OUTCOME_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(response_states, "POLL_INTERVAL_SECONDS", 0.01)

    result = await service._verify_post_click_outcome(page)

    assert result == ResponseStatus.WO_SOPROVOD


async def test_verify_and_dump_saves_screenshot_on_unconfirmed(mocker):
    """UNCONFIRMED → дамп и путь скриншота в _last_debug_screenshot."""
    service = HHResponseService()
    page = mocker.Mock()
    mocker.patch.object(
        service,
        "_verify_post_click_outcome",
        AsyncMock(return_value=ResponseStatus.UNCONFIRMED),
    )
    dump = mocker.patch.object(
        debug_dump,
        "dump_page_debug_result",
        AsyncMock(return_value=debug_dump.DebugDumpResult(screenshot_path="logs/debug/shot.png", artifacts=["logs/debug/shot.png"])),
    )

    result = await service._verify_and_dump(page, "unconfirmed_after_click")

    assert result == ResponseStatus.UNCONFIRMED
    dump.assert_awaited_once_with(page, "unconfirmed_after_click", screenshot=True)
    assert service._last_debug_screenshot == "logs/debug/shot.png"


async def test_verify_and_dump_does_not_dump_confirmed_outcome(mocker):
    """Подтверждённый исход не требует debug-дампа."""
    service = HHResponseService()
    service._last_debug_screenshot = None
    page = mocker.Mock()
    mocker.patch.object(
        service,
        "_verify_post_click_outcome",
        AsyncMock(return_value=ResponseStatus.SUCCESS),
    )
    dump = mocker.patch.object(debug_dump, "dump_page_debug_result", AsyncMock(return_value=debug_dump.DebugDumpResult()))

    result = await service._verify_and_dump(page, "success_not_verified")

    assert result == ResponseStatus.SUCCESS
    dump.assert_not_awaited()
    assert service._last_debug_screenshot is None


async def test_verify_and_dump_keeps_confirmed_success_over_already(mocker):
    """Подтверждённый до reload успех не понижается до ALREADY_RESPONDED."""
    service = HHResponseService()
    page = mocker.Mock()
    mocker.patch.object(
        service,
        "_verify_post_click_outcome",
        AsyncMock(return_value=ResponseStatus.ALREADY_RESPONDED),
    )
    dump = mocker.patch.object(debug_dump, "dump_page_debug_result", AsyncMock(return_value=debug_dump.DebugDumpResult()))

    confirmed = await service._verify_and_dump(
        page, "success_not_verified",
        preserved_status=ResponseStatus.SUCCESS,
    )
    unconfirmed = await service._verify_and_dump(
        page, "success_not_verified"
    )

    assert confirmed == ResponseStatus.SUCCESS
    assert unconfirmed == ResponseStatus.ALREADY_RESPONDED
    dump.assert_not_awaited()


async def test_verify_and_dump_keeps_confirmed_wo_soprovod_over_already(mocker):
    """Подтверждённый hh.ru wo_soprovod не понижается до ALREADY_RESPONDED."""
    service = HHResponseService()
    page = mocker.Mock()
    mocker.patch.object(
        service,
        "_verify_post_click_outcome",
        AsyncMock(return_value=ResponseStatus.ALREADY_RESPONDED),
    )
    dump = mocker.patch.object(debug_dump, "dump_page_debug_result", AsyncMock(return_value=debug_dump.DebugDumpResult()))

    result = await service._verify_and_dump(
        page,
        "wo_soprovod_not_verified",
        preserved_status=ResponseStatus.WO_SOPROVOD,
    )

    assert result == ResponseStatus.WO_SOPROVOD
    dump.assert_not_awaited()


@pytest.mark.parametrize(
    "preserved_status,verified_status,expected",
    [
        (
            ResponseStatus.WO_SOPROVOD,
            ResponseStatus.SUCCESS,
            ResponseStatus.WO_SOPROVOD,
        ),
        (
            ResponseStatus.UNCONFIRMED,
            ResponseStatus.SUCCESS,
            ResponseStatus.SUCCESS,
        ),
        (
            ResponseStatus.UNCONFIRMED,
            ResponseStatus.WO_SOPROVOD,
            ResponseStatus.UNCONFIRMED,
        ),
    ],
)
async def test_verify_and_dump_preserves_outcome_semantics(
    mocker, preserved_status, verified_status, expected
):
    """Reload не превращает wo_soprovod в success, а unconfirmed — в wo_soprovod.

    Подтверждённый reload'ом success может закрыть неопределённость.
    """
    service = HHResponseService()
    page = mocker.Mock()
    mocker.patch.object(
        service,
        "_verify_post_click_outcome",
        AsyncMock(return_value=verified_status),
    )
    dump = mocker.patch.object(
        debug_dump,
        "dump_page_debug_result",
        AsyncMock(return_value=debug_dump.DebugDumpResult(screenshot_path="logs/debug/a.png", artifacts=["logs/debug/a.png"])),
    )

    result = await service._verify_and_dump(
        page, "check_after_reload", preserved_status=preserved_status
    )

    assert result == expected
    if expected == ResponseStatus.UNCONFIRMED:
        dump.assert_awaited_once()
    else:
        dump.assert_not_awaited()


@pytest.mark.parametrize(
    "attach_status,verified_status,expected,expects_verify",
    [
        (
            ResponseStatus.FAILED,
            ResponseStatus.SUCCESS,
            ResponseStatus.FAILED,
            False,
        ),
        (
            ResponseStatus.TEST_REQUIRED,
            ResponseStatus.SUCCESS,
            ResponseStatus.TEST_REQUIRED,
            False,
        ),
        (
            ResponseStatus.SUCCESS,
            ResponseStatus.SUCCESS,
            ResponseStatus.SUCCESS,
            True,
        ),
        (
            ResponseStatus.SUCCESS,
            ResponseStatus.ALREADY_RESPONDED,
            ResponseStatus.SUCCESS,
            True,
        ),
        (
            ResponseStatus.SUCCESS,
            ResponseStatus.WO_SOPROVOD,
            ResponseStatus.FAILED,
            True,
        ),
        (
            ResponseStatus.UNCONFIRMED,
            ResponseStatus.UNCONFIRMED,
            ResponseStatus.UNCONFIRMED,
            True,
        ),
        (
            ResponseStatus.UNCONFIRMED,
            ResponseStatus.ALREADY_RESPONDED,
            ResponseStatus.UNCONFIRMED,
            True,
        ),
        (
            ResponseStatus.UNCONFIRMED,
            ResponseStatus.SUCCESS,
            ResponseStatus.SUCCESS,
            True,
        ),
        (
            ResponseStatus.UNCONFIRMED,
            ResponseStatus.WO_SOPROVOD,
            ResponseStatus.UNCONFIRMED,
            True,
        ),
        (
            ResponseStatus.UNCONFIRMED,
            ResponseStatus.FAILED,
            ResponseStatus.FAILED,
            True,
        ),
        (
            ResponseStatus.OUTCOME_UNKNOWN,
            ResponseStatus.ALREADY_RESPONDED,
            ResponseStatus.ALREADY_RESPONDED,
            True,
        ),
        (
            ResponseStatus.OUTCOME_UNKNOWN,
            ResponseStatus.UNCONFIRMED,
            ResponseStatus.UNCONFIRMED,
            True,
        ),
    ],
)
async def test_attach_and_verify_reload_policy(
    mocker,
    attach_status,
    verified_status,
    expected,
    expects_verify,
):
    """Подтверждённые исходы и неопределённость проверяются reload'ом."""
    service = HHResponseService()
    page = mocker.Mock()
    mocker.patch.object(
        service, "_attach_cover_letter", AsyncMock(return_value=attach_status)
    )
    verify = mocker.patch.object(
        service,
        "_verify_post_click_outcome",
        AsyncMock(return_value=verified_status),
    )
    dump = mocker.patch.object(
        debug_dump,
        "dump_page_debug_result",
        AsyncMock(return_value=debug_dump.DebugDumpResult(screenshot_path="logs/debug/attach.png", artifacts=["logs/debug/attach.png"])),
    )

    result = await service._attach_and_verify(page, "Письмо")

    assert result == expected
    assert verify.await_count == (1 if expects_verify else 0)
    if expected == ResponseStatus.UNCONFIRMED and expects_verify:
        dump.assert_awaited_once_with(
            page, "unconfirmed_after_attach", screenshot=True
        )
        assert service._last_debug_screenshot == "logs/debug/attach.png"
    else:
        dump.assert_not_awaited()


@pytest.mark.parametrize(
    "wait_method",
    ["_wait_for_attach_outcome", "_wait_for_submit_outcome"],
)
async def test_wait_outcomes_treat_without_letter_marker_as_failure(
    mocker, monkeypatch, wait_method
):
    """Явное подтверждение «без письма» после отправки письма — не success."""
    service = HHResponseService()
    page = mocker.Mock()
    mocker.patch.object(service, "_is_test_modal", AsyncMock(return_value=False))
    mocker.patch.object(
        service, "_has_response_without_letter_marker", AsyncMock(return_value=True)
    )
    mocker.patch.object(service, "_has_success_marker", AsyncMock(return_value=True))
    monkeypatch.setattr(
        "app.hh_client.response_actions.ATTACH_OUTCOME_WAIT_SECONDS", 0.05
    )
    monkeypatch.setattr(
        "app.hh_client.response_actions.SUBMIT_OUTCOME_WAIT_SECONDS", 0.05
    )
    monkeypatch.setattr(
        "app.hh_client.response_actions.POLL_INTERVAL_SECONDS", 0.01
    )

    result = await getattr(service, wait_method)(page)

    assert result == ResponseStatus.FAILED


def test_without_letter_markers_ignore_pre_send_hints():
    """Подсказка до отправки не должна выглядеть подтверждением без письма."""
    import re

    from app.hh_client.selectors.response import (
        RESPONSE_WITHOUT_LETTER_TEXT_PATTERNS,
    )

    hint = "Отправить отклик без сопроводительного письма"
    assert not any(
        re.search(pattern, hint, re.IGNORECASE)
        for pattern in RESPONSE_WITHOUT_LETTER_TEXT_PATTERNS
    )
    confirmed = "Отклик отправлен без сопроводительного письма"
    assert any(
        re.search(pattern, confirmed, re.IGNORECASE)
        for pattern in RESPONSE_WITHOUT_LETTER_TEXT_PATTERNS
    )


def test_status_from_error_code():
    assert HHResponseService._status_from_error_code("test-required") == ResponseStatus.TEST_REQUIRED
    assert HHResponseService._status_from_error_code("alreadyApplied") == ResponseStatus.ALREADY_RESPONDED
    assert HHResponseService._status_from_error_code("letter-required") == ResponseStatus.FAILED
    assert HHResponseService._status_from_error_code(None) is None
