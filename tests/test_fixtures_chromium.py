# tests/test_fixtures_chromium.py
"""Page-level тесты парсеров и детекторов на санитизированных HTML-фикстурах через реальный Chromium."""
from pathlib import Path

import pytest

from app.hh_client.detail_parser import HHVacancyDetailParser
from app.hh_client.hh_response import HHResponseService
from app.hh_client.list_parser import HHVacancyListParser, ParsingBlockedError
from app.hh_client.response_states import (
    detect_post_click_state,
    detect_pre_response_state,
    get_error_code,
    has_success_marker,
    is_already_responded,
    is_login_required,
    is_test_modal,
    is_vacancy_archived,
    probe_auth_state,
)
from app.hh_client.response_status import ResponseStatus

FIXTURES_DIR = Path(__file__).parent / "fixtures" / "hh"


def load_fixture(name: str) -> str:
    """Загрузить санитизированную HTML-фикстуру по имени."""
    return (FIXTURES_DIR / f"{name}.html").read_text(encoding="utf-8")


class FixturePage:
    """Обёртка над реальной страницей Chromium: goto подставляет фикстуру вместо сети."""

    def __init__(self, page, html: str):
        self._page = page
        self._html = html

    async def goto(self, url: str, **kwargs):
        await self._page.set_content(self._html, wait_until="domcontentloaded")
        return None

    def __getattr__(self, name):
        return getattr(self._page, name)


class FixtureContext:
    """Контекст, отдающий одну страницу с фикстурой (без выхода в сеть)."""

    def __init__(self, browser, html: str):
        self._browser = browser
        self._html = html
        self._context = None
        self._page = None

    async def new_page(self):
        if self._page is None:
            self._context = await self._browser.new_context()
            raw_page = await self._context.new_page()
            self._page = FixturePage(raw_page, self._html)
        return self._page

    async def close(self):
        if self._context is not None:
            await self._context.close()

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        await self.close()


async def open_fixture_page(browser, fixture_name: str):
    context = FixtureContext(browser, load_fixture(fixture_name))
    page = await context.new_page()
    await page.goto("https://hh.ru/fixture")
    return context, page


# === LIST PARSER TESTS ===

@pytest.mark.asyncio
async def test_list_parser_normal_page(browser):
    """Парсер списка извлекает вакансии с обычной страницы поиска."""
    async with FixtureContext(browser, load_fixture("list_normal")) as context:
        parser = HHVacancyListParser()
        vacancies = await parser.fetch_ids(
            "https://hh.ru/search/vacancy?text=python", 0, context
        )

    assert vacancies == [
        {
            "id": "100001",
            "title": "Python Developer",
            "url": "https://hh.ru/vacancy/100001",
        },
        {
            "id": "100002",
            "title": "Data Scientist",
            "url": "https://hh.ru/vacancy/100002",
        },
        {
            "id": "100003",
            "title": "Backend Engineer",
            "url": "https://hh.ru/vacancy/100003",
        },
    ]


@pytest.mark.asyncio
async def test_list_parser_empty_page(browser):
    """Парсер возвращает пустой список для страницы без результатов."""
    async with FixtureContext(browser, load_fixture("list_empty")) as context:
        parser = HHVacancyListParser()
        vacancies = await parser.fetch_ids(
            "https://hh.ru/search/vacancy?text=nonexistent", 0, context
        )

    assert vacancies == []


@pytest.mark.asyncio
async def test_list_parser_captcha_raises(browser):
    """Парсер поднимает ParsingBlockedError при captcha."""
    async with FixtureContext(browser, load_fixture("list_captcha")) as context:
        parser = HHVacancyListParser()
        with pytest.raises(ParsingBlockedError) as exc_info:
            await parser.fetch_ids(
                "https://hh.ru/search/vacancy?text=python", 0, context
            )

    assert exc_info.value.kind == "captcha"


# === DETAIL PARSER TESTS ===

@pytest.mark.asyncio
async def test_detail_parser_extracts_all_fields(browser):
    """Парсер детальной страницы извлекает зарплату, опыт, формат, навыки, описание."""
    async with FixtureContext(browser, load_fixture("detail_page")) as context:
        parser = HHVacancyDetailParser()
        details = await parser.parse("https://hh.ru/vacancy/100001", context)

    assert details["salary"] == "150 000 — 200 000 ₽ на руки"
    assert details["experience"] == (3, 5)
    assert "Удалённо" in details["work_format"]
    assert "Полная занятость" in details["work_format"]
    assert details["skills"] == [
        "Python",
        "PostgreSQL",
        "Docker",
        "Kubernetes",
        "FastAPI",
    ]
    assert "опытного Python-разработчика" in details["description"]


@pytest.mark.asyncio
async def test_detail_parser_archived_vacancy(browser):
    """Парсер возвращает пустые детали для архивированной вакансии."""
    async with FixtureContext(browser, load_fixture("archived")) as context:
        parser = HHVacancyDetailParser()
        details = await parser.parse("https://hh.ru/vacancy/100001", context)

    assert details == {
        "salary": None,
        "experience": None,
        "work_format": None,
        "skills": [],
        "description": None,
    }


# === RESPONSE STATE DETECTORS ===

@pytest.mark.asyncio
async def test_guest_state_detection(browser):
    """Гостевая страница: не авторизован, требуется логин."""
    context, page = await open_fixture_page(browser, "guest")
    try:
        assert await probe_auth_state(page) is False
        assert await is_login_required(page) is True
        state = await detect_pre_response_state(HHResponseService(), page)
        assert state == ("login_required", None)
    finally:
        await context.close()


@pytest.mark.asyncio
async def test_detail_state_detection(browser):
    """Обычная детальная страница: не архив, есть кнопка отклика."""
    context, page = await open_fixture_page(browser, "detail_page")
    try:
        assert await is_vacancy_archived(page) is False
        assert await is_test_modal(page) is False
        assert await has_success_marker(page) is False
        assert await is_already_responded(page) is False
        assert await is_login_required(page) is False
        assert await get_error_code(page) is None
        state = await detect_pre_response_state(HHResponseService(), page)
        assert state is not None
        assert state[0] == "respond"
    finally:
        await context.close()


@pytest.mark.asyncio
async def test_archived_state_detection(browser):
    """Архивная вакансия: детектор архива и pre-state."""
    context, page = await open_fixture_page(browser, "archived")
    try:
        assert await is_vacancy_archived(page) is True
        state = await detect_pre_response_state(HHResponseService(), page)
        assert state == ("archived", None)
    finally:
        await context.close()


@pytest.mark.asyncio
async def test_test_modal_state_detection(browser):
    """Тестовая модалка: ошибка test-required и состояние test."""
    context, page = await open_fixture_page(browser, "test_modal")
    try:
        assert await get_error_code(page) == "test-required"
        assert await is_test_modal(page) is True
        state = await detect_post_click_state(HHResponseService(), page)
        assert state == ("test", None)
    finally:
        await context.close()


@pytest.mark.asyncio
async def test_success_state_detection(browser):
    """Успех: маркер успеха и post-state success."""
    context, page = await open_fixture_page(browser, "success")
    try:
        assert await has_success_marker(page) is True
        state = await detect_post_click_state(HHResponseService(), page)
        assert state == ("success", None)
    finally:
        await context.close()


@pytest.mark.asyncio
async def test_already_responded_state_detection(browser):
    """Уже откликались: детектор и post-state already."""
    context, page = await open_fixture_page(browser, "already_responded")
    try:
        assert await is_already_responded(page) is True
        state = await detect_post_click_state(HHResponseService(), page)
        assert state == ("already", None)
    finally:
        await context.close()


@pytest.mark.asyncio
async def test_error_state_detection(browser):
    """Ошибка отклика: код letter-required и post-state error."""
    context, page = await open_fixture_page(browser, "error")
    try:
        assert await get_error_code(page) == "letter-required"
        state = await detect_post_click_state(HHResponseService(), page)
        assert state == ("error", "letter-required")
    finally:
        await context.close()


@pytest.mark.asyncio
async def test_letter_field_state_detection(browser):
    """Поле письма/кнопка приложить письмо: pre-state attach."""
    context, page = await open_fixture_page(browser, "letter_field")
    try:
        state = await detect_pre_response_state(HHResponseService(), page)
        assert state is not None
        assert state[0] == "attach"
    finally:
        await context.close()


@pytest.mark.asyncio
async def test_response_button_state_detection(browser):
    """Кнопка отклика: pre-state respond."""
    context, page = await open_fixture_page(browser, "response_button")
    try:
        state = await detect_pre_response_state(HHResponseService(), page)
        assert state is not None
        assert state[0] == "respond"
    finally:
        await context.close()


# === INTEGRATION: HHResponseService facade ===

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fixture_name,expected_status",
    [
        ("guest", ResponseStatus.AUTH_REQUIRED),
        ("archived", ResponseStatus.ARCHIVED),
        ("already_responded", ResponseStatus.ALREADY_RESPONDED),
    ],
)
async def test_response_service_statuses(browser, fixture_name, expected_status):
    """HHResponseService возвращает корректный статус на фикстуре без выхода в сеть."""
    async with FixtureContext(browser, load_fixture(fixture_name)) as context:
        service = HHResponseService()
        result = await service.respond_to_vacancy(
            "https://hh.ru/vacancy/1", "resume-1", "Тест", context
        )

    assert result.status == expected_status
