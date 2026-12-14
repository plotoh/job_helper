# tests/test_hh_response_status.py
"""Честные статусы HHResponseService: без ложного успеха и без ложного логина."""
from unittest.mock import AsyncMock

import pytest

from app.hh_client.hh_response import (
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


async def test_attach_letter_without_success_marker_is_outcome_unknown(mocker):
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
    mocker.patch("app.hh_client.hh_response.asyncio.sleep", AsyncMock())

    assert await service._attach_cover_letter(page, "Привет") == "outcome_unknown"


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
    mocker.patch("app.hh_client.hh_response.asyncio.sleep", AsyncMock())

    assert await service._attach_cover_letter(page, "Привет") == "success"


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
