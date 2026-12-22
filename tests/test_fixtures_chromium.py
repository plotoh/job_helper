# tests/test_fixtures_chromium.py
"""Page-level тесты парсеров и детекторов на санитизированных HTML-фикстурах через реальный Chromium."""
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from app.config import settings
from app.hh_client import detail_parser as detail_parser_module
from app.hh_client import list_parser as list_parser_module
from app.hh_client.debug_dump import dump_page_debug
from app.hh_client.detail_parser import HHVacancyDetailParser
from app.hh_client.hh_response import HHResponseService
from app.hh_client.layout_drift import (
    LAYOUT_DRIFT_ERROR_TYPE,
    OPTIONAL_DETAIL_FIELDS,
    LayoutDriftError,
)
from app.hh_client.list_parser import (
    CARD_SELECTOR,
    CARD_TITLE_LINK_SELECTOR,
    HHVacancyListParser,
    ParsingBlockedError,
)
from app.hh_client.response_states import (
    detect_post_click_state,
    detect_pre_response_state,
    find_letter_field,
    get_error_code,
    has_success_marker,
    is_already_responded,
    is_login_required,
    is_test_modal,
    is_vacancy_archived,
    probe_auth_state,
    verify_post_click_outcome,
)
from app.hh_client.response_status import ResponseStatus
from app.hh_client.selectors.detail import PRIMARY_TITLE_SELECTOR

FIXTURES_DIR = Path(__file__).parent / "fixtures" / "hh"


def load_fixture(name: str) -> str:
    """Загрузить санитизированную HTML-фикстуру по имени."""
    return (FIXTURES_DIR / f"{name}.html").read_text(encoding="utf-8")


class FixturePage:
    """Обёртка над реальной страницей Chromium: goto подставляет фикстуру вместо сети."""

    def __init__(
        self,
        page,
        html: str,
        reload_htmls: list[str] | None = None,
        click_transitions: dict[str, str] | None = None,
        reload_errors: list[Exception | None] | None = None,
    ):
        self._page = page
        self._html = html
        self._reload_htmls = list(reload_htmls or [])
        self._click_transitions = dict(click_transitions or {})
        self._reload_errors = list(reload_errors or [])
        self._current_html = html
        self.reload_count = 0

    async def _apply_html(self, html: str):
        self._current_html = html
        await self._page.set_content(html, wait_until="domcontentloaded")
        if self._click_transitions:
            await self._page.evaluate(
                _CLICK_TRANSITIONS_SCRIPT, self._click_transitions
            )

    async def goto(self, url: str, **kwargs):
        await self._apply_html(self._html)
        return None

    async def reload(self, **kwargs):
        """Перезагрузка: следующая фикстура из очереди (или та же страница)."""
        self.reload_count += 1
        if self._reload_errors:
            error = self._reload_errors.pop(0)
            if error is not None:
                raise error
        if self._reload_htmls:
            self._current_html = self._reload_htmls.pop(0)
        await self._apply_html(self._current_html)
        return None

    def __getattr__(self, name):
        return getattr(self._page, name)


_CLICK_TRANSITIONS_SCRIPT = """(transitions) => {
  window.__fixtureClickTransitions = transitions;
  function install() {
    if (window.__fixtureClickHandler) {
      document.removeEventListener('click', window.__fixtureClickHandler, true);
    }
    window.__fixtureClickHandler = (event) => {
      const current = window.__fixtureClickTransitions || {};
      const target = event.target;
      if (!target || typeof target.closest !== 'function') return;
      for (const [selector, html] of Object.entries(current)) {
        if (target.closest(selector)) {
          event.preventDefault();
          event.stopImmediatePropagation();
          document.open();
          document.write(html);
          document.close();
          window.__fixtureClickTransitions = current;
          install();
          return;
        }
      }
    };
    document.addEventListener('click', window.__fixtureClickHandler, true);
  }
  install();
}"""


class FixtureContext:
    """Контекст, отдающий страницу с фикстурой (без выхода в сеть)."""

    def __init__(
        self,
        browser,
        fixture_name: str,
        reload_fixtures: list[str] | None = None,
        click_fixtures: dict[str, str] | None = None,
        reload_errors: list[Exception | None] | None = None,
    ):
        self._browser = browser
        self._fixture_name = fixture_name
        self._html = load_fixture(fixture_name)
        self._reload_htmls = [
            load_fixture(name) for name in (reload_fixtures or [])
        ]
        self._click_transitions = {
            selector: load_fixture(name)
            for selector, name in (click_fixtures or {}).items()
        }
        self._reload_errors = list(reload_errors or [])
        self._context = None
        self._raw_page = None
        self._page = None

    @property
    def page(self) -> FixturePage | None:
        return self._page

    async def new_page(self):
        if self._page is None:
            self._context = await self._browser.new_context()
            self._raw_page = await self._context.new_page()
            self._page = FixturePage(
                self._raw_page,
                self._html,
                self._reload_htmls,
                self._click_transitions,
                self._reload_errors,
            )
        return self._page

    async def close(self):
        if self._context is not None:
            await self._context.close()

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        if exc_type is not None and self._raw_page is not None:
            await dump_page_debug(self._raw_page, f"fixture_{self._fixture_name}")
        await self.close()


@asynccontextmanager
async def fixture_page(browser, fixture_name: str):
    """Открыть фикстуру как страницу Chromium; при падении теста сохранить дамп."""
    async with FixtureContext(browser, fixture_name) as context:
        page = await context.new_page()
        await page.goto("https://hh.ru/fixture")
        yield page


@pytest.fixture
def service() -> HHResponseService:
    return HHResponseService()


def _patch_fast_response_timeouts(monkeypatch):
    """Короткие таймауты опросов, чтобы Chromium-тесты не ждали секунды."""
    monkeypatch.setattr(
        "app.hh_client.hh_response.POST_CLICK_WAIT_SECONDS", 0.2
    )
    monkeypatch.setattr(
        "app.hh_client.hh_response.PRE_RESPONSE_WAIT_SECONDS", 0.2
    )
    monkeypatch.setattr(
        "app.hh_client.hh_response.POLL_INTERVAL_SECONDS", 0.05
    )
    monkeypatch.setattr(
        "app.hh_client.response_states.VERIFY_OUTCOME_WAIT_SECONDS", 0.2
    )
    monkeypatch.setattr(
        "app.hh_client.response_states.POLL_INTERVAL_SECONDS", 0.05
    )
    monkeypatch.setattr(
        "app.hh_client.response_actions.SUBMIT_OUTCOME_WAIT_SECONDS", 0.2
    )
    monkeypatch.setattr(
        "app.hh_client.response_actions.ATTACH_OUTCOME_WAIT_SECONDS", 0.2
    )
    monkeypatch.setattr(
        "app.hh_client.response_actions.ATTACH_FIELD_WAIT_SECONDS", 0.2
    )
    monkeypatch.setattr(
        "app.hh_client.response_actions.POLL_INTERVAL_SECONDS", 0.05
    )


# === LIST PARSER TESTS ===

@pytest.mark.asyncio
async def test_list_parser_normal_page(browser):
    """Парсер списка извлекает вакансии с обычной страницы поиска."""
    async with FixtureContext(browser, "list_normal") as context:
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
    async with FixtureContext(browser, "list_empty") as context:
        parser = HHVacancyListParser()
        vacancies = await parser.fetch_ids(
            "https://hh.ru/search/vacancy?text=nonexistent", 0, context
        )

        assert vacancies == []


@pytest.mark.asyncio
async def test_list_parser_captcha_raises(browser):
    """Парсер поднимает ParsingBlockedError при captcha."""
    async with FixtureContext(browser, "list_captcha") as context:
        parser = HHVacancyListParser()
        with pytest.raises(ParsingBlockedError) as exc_info:
            await parser.fetch_ids(
                "https://hh.ru/search/vacancy?text=python", 0, context
            )

        assert exc_info.value.kind == "captcha"


@pytest.mark.asyncio
async def test_list_parser_unknown_state_raises_layout_drift(
    browser, monkeypatch, tmp_path
):
    """Неизвестное состояние списка → дрейф вёрстки, дамп и алерт в логе."""
    monkeypatch.setattr(list_parser_module, "LIST_READY_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(settings, "LOGS_DIR", str(tmp_path))
    async with FixtureContext(browser, "list_unknown") as context:
        parser = HHVacancyListParser()
        with pytest.raises(LayoutDriftError) as exc_info:
            await parser.fetch_ids(
                "https://hh.ru/search/vacancy?text=python", 3, context
            )

        assert exc_info.value.error_type == LAYOUT_DRIFT_ERROR_TYPE
        assert exc_info.value.selector == CARD_SELECTOR

    dumps = list((tmp_path / "debug").glob("*_list_unknown_p3.html"))
    assert dumps, "дамп неизвестного состояния списка не сохранён"


@pytest.mark.asyncio
async def test_list_parser_cards_without_links_raises_layout_drift(
    browser, monkeypatch, tmp_path
):
    """Карточки без ссылок/идентификаторов → дрейф вёрстки, дамп и алерт."""
    monkeypatch.setattr(settings, "LOGS_DIR", str(tmp_path))
    async with FixtureContext(browser, "list_cards_without_links") as context:
        parser = HHVacancyListParser()
        with pytest.raises(LayoutDriftError) as exc_info:
            await parser.fetch_ids(
                "https://hh.ru/search/vacancy?text=python", 4, context
            )

        assert exc_info.value.error_type == LAYOUT_DRIFT_ERROR_TYPE
        assert exc_info.value.selector == CARD_TITLE_LINK_SELECTOR

    dumps = list((tmp_path / "debug").glob("*_list_unknown_p4.html"))
    assert dumps, "дамп страницы с неразобранными карточками не сохранён"


# === DETAIL PARSER TESTS ===

@pytest.mark.asyncio
async def test_detail_parser_extracts_all_fields(browser):
    """Парсер детальной страницы извлекает зарплату, опыт, формат, навыки, описание."""
    async with FixtureContext(browser, "detail_page") as context:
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
    async with FixtureContext(browser, "archived") as context:
        parser = HHVacancyDetailParser()
        details = await parser.parse("https://hh.ru/vacancy/100001", context)

        assert details == {
            "salary": None,
            "experience": None,
            "work_format": None,
            "skills": [],
            "description": None,
        }
        assert parser.missing_field_counts == {}


@pytest.mark.asyncio
async def test_detail_parser_missing_mandatory_raises_layout_drift(
    browser, monkeypatch, tmp_path
):
    """Детальная без заголовка/архива → дрейф вёрстки и дамп страницы."""
    monkeypatch.setattr(detail_parser_module, "READY_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(settings, "LOGS_DIR", str(tmp_path))
    async with FixtureContext(browser, "detail_no_mandatory") as context:
        parser = HHVacancyDetailParser()
        with pytest.raises(LayoutDriftError) as exc_info:
            await parser.parse("https://hh.ru/vacancy/100001", context)

        assert exc_info.value.error_type == LAYOUT_DRIFT_ERROR_TYPE
        assert exc_info.value.selector == PRIMARY_TITLE_SELECTOR

    dumps = list((tmp_path / "debug").glob("*_detail_fail_100001.html"))
    assert dumps, "дамп детальной страницы с дрейфом вёрстки не сохранён"


@pytest.mark.asyncio
async def test_detail_parser_missing_optional_fields_counted(browser):
    """Отсутствие необязательных полей — не ошибка, но счётчик по каждому."""
    async with FixtureContext(browser, "detail_missing_optional") as context:
        parser = HHVacancyDetailParser()
        details = await parser.parse("https://hh.ru/vacancy/100001", context)

        assert details == {
            "salary": None,
            "experience": None,
            "work_format": None,
            "skills": [],
            "description": None,
        }
        assert parser.missing_field_counts == {
            field: 1 for field in OPTIONAL_DETAIL_FIELDS
        }


# === RESPONSE STATE DETECTORS ===

@pytest.mark.asyncio
async def test_guest_state_detection(browser, service):
    """Гостевая страница: не авторизован, требуется логин."""
    async with fixture_page(browser, "guest") as page:
        assert await probe_auth_state(page) is False
        assert await is_login_required(page) is True
        state = await detect_pre_response_state(service, page)
        assert state == ("login_required", None)


@pytest.mark.asyncio
async def test_detail_state_detection(browser, service):
    """Обычная детальная страница: не архив, есть кнопка отклика."""
    async with fixture_page(browser, "detail_page") as page:
        assert await is_vacancy_archived(page) is False
        assert await is_test_modal(page) is False
        assert await has_success_marker(page) is False
        assert await is_already_responded(page) is False
        assert await is_login_required(page) is False
        assert await get_error_code(page) is None
        state = await detect_pre_response_state(service, page)
        assert state is not None
        assert state[0] == "respond"


@pytest.mark.asyncio
async def test_archived_state_detection(browser, service):
    """Архивная вакансия: детектор архива и pre-state."""
    async with fixture_page(browser, "archived") as page:
        assert await is_vacancy_archived(page) is True
        state = await detect_pre_response_state(service, page)
        assert state == ("archived", None)


@pytest.mark.asyncio
async def test_test_modal_state_detection(browser, service):
    """Тестовая модалка: ошибка test-required и состояние test."""
    async with fixture_page(browser, "test_modal") as page:
        assert await get_error_code(page) == "test-required"
        assert await is_test_modal(page) is True
        state = await detect_post_click_state(service, page)
        assert state == ("test", None)


@pytest.mark.asyncio
async def test_success_state_detection(browser, service):
    """Успех: маркер успеха и post-state success."""
    async with fixture_page(browser, "success") as page:
        assert await has_success_marker(page) is True
        state = await detect_post_click_state(service, page)
        assert state == ("success", None)


@pytest.mark.asyncio
async def test_already_responded_state_detection(browser, service):
    """Уже откликались: детектор и post-state already."""
    async with fixture_page(browser, "already_responded") as page:
        assert await is_already_responded(page) is True
        state = await detect_post_click_state(service, page)
        assert state == ("already", None)


@pytest.mark.asyncio
async def test_error_state_detection(browser, service):
    """Ошибка отклика: код letter-required и post-state error."""
    async with fixture_page(browser, "error") as page:
        assert await get_error_code(page) == "letter-required"
        state = await detect_post_click_state(service, page)
        assert state == ("error", "letter-required")


@pytest.mark.asyncio
async def test_letter_field_state_detection(browser, service):
    """Поле письма находится и заполняется; кнопка attach даёт pre-state attach."""
    async with fixture_page(browser, "letter_field") as page:
        field = await find_letter_field(page)
        assert field is not None
        await field.fill("Тестовое сопроводительное письмо")
        assert (
            await field.input_value() == "Тестовое сопроводительное письмо"
        )

        state = await detect_pre_response_state(service, page)
        assert state is not None
        assert state[0] == "attach"


@pytest.mark.asyncio
async def test_response_button_state_detection(browser, service):
    """Кнопка отклика: pre-state respond."""
    async with fixture_page(browser, "response_button") as page:
        state = await detect_pre_response_state(service, page)
        assert state is not None
        assert state[0] == "respond"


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
async def test_response_service_statuses(
    browser, service, fixture_name, expected_status
):
    """HHResponseService возвращает корректный статус на фикстуре без выхода в сеть."""
    async with FixtureContext(browser, fixture_name) as context:
        result = await service.respond_to_vacancy(
            "https://hh.ru/vacancy/1", "resume-1", "Тест", context
        )

        assert result.status == expected_status


# === POST-CLICK VERIFICATION & CLASSIFICATION ===

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fixture_name,expected_status",
    [
        ("success", ResponseStatus.SUCCESS),
        ("success_without_letter", ResponseStatus.WO_SOPROVOD),
        # Кнопка «Приложить письмо» означает уже отправленный отклик,
        # но не подтверждает успех с письмом.
        ("letter_field", ResponseStatus.ALREADY_RESPONDED),
        ("already_responded", ResponseStatus.ALREADY_RESPONDED),
        ("test_modal", ResponseStatus.TEST_REQUIRED),
        ("guest", ResponseStatus.AUTH_REQUIRED),
        ("archived", ResponseStatus.ARCHIVED),
        ("error", ResponseStatus.FAILED),
        ("error_notification", ResponseStatus.FAILED),
        ("response_button", ResponseStatus.UNCONFIRMED),
    ],
)
async def test_verify_post_click_outcome(
    browser, service, monkeypatch, fixture_name, expected_status
):
    """Верификация перезагрузкой различает все исходы и не выдаёт неопределённость за успех."""
    _patch_fast_response_timeouts(monkeypatch)
    async with fixture_page(browser, fixture_name) as page:
        assert (
            await verify_post_click_outcome(service, page) == expected_status
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fixture_name,reload_fixtures,expected_status",
    [
        ("response_button", ["success"], ResponseStatus.SUCCESS),
        ("response_button", ["already_responded"], ResponseStatus.ALREADY_RESPONDED),
        ("response_button", [], ResponseStatus.UNCONFIRMED),
    ],
)
async def test_response_service_post_click_verification(
    browser, service, monkeypatch, tmp_path,
    fixture_name, reload_fixtures, expected_status,
):
    """После клика сервис перезагружает вакансию и классифицирует фактический исход."""
    from app.config import settings

    monkeypatch.setattr(settings, "LOGS_DIR", str(tmp_path))
    _patch_fast_response_timeouts(monkeypatch)

    async with FixtureContext(
        browser, fixture_name, reload_fixtures=reload_fixtures
    ) as context:
        result = await service.respond_to_vacancy(
            "https://hh.ru/vacancy/1", "resume-1", "Тест", context
        )

    assert result.status == expected_status


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reload_fixtures,expected_status",
    [
        (["success"], ResponseStatus.SUCCESS),
        (["already_responded"], ResponseStatus.SUCCESS),
        (["response_button"], ResponseStatus.UNCONFIRMED),
        (["success_without_letter"], ResponseStatus.WO_SOPROVOD),
    ],
)
async def test_response_service_confirmed_success_branch(
    browser, service, monkeypatch, tmp_path, reload_fixtures, expected_status
):
    """Ветка kind=success после клика: reload подтверждает успех и не теряет его."""
    from app.config import settings

    monkeypatch.setattr(settings, "LOGS_DIR", str(tmp_path))
    _patch_fast_response_timeouts(monkeypatch)
    respond_selector = 'button[data-qa="vacancy-response-link-top"]'

    async with FixtureContext(
        browser,
        "response_button",
        click_fixtures={respond_selector: "success"},
        reload_fixtures=reload_fixtures,
    ) as context:
        result = await service.respond_to_vacancy(
            "https://hh.ru/vacancy/1", "resume-1", "Тест", context
        )

    assert result.status == expected_status
    if expected_status == ResponseStatus.UNCONFIRMED:
        assert result.screenshot is not None
    else:
        assert result.screenshot is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reload_fixtures,expected_status",
    [
        (["success_without_letter"], ResponseStatus.WO_SOPROVOD),
        (["already_responded"], ResponseStatus.WO_SOPROVOD),
        # Reload с кнопкой «Приложить письмо» не должен превращать в success.
        (["letter_field"], ResponseStatus.WO_SOPROVOD),
    ],
)
async def test_response_service_confirmed_wo_soprovod_branch(
    browser, service, monkeypatch, tmp_path, reload_fixtures, expected_status
):
    """Явное подтверждение hh.ru без письма: wo_soprovod после reload."""
    from app.config import settings

    monkeypatch.setattr(settings, "LOGS_DIR", str(tmp_path))
    _patch_fast_response_timeouts(monkeypatch)
    respond_selector = 'button[data-qa="vacancy-response-link-top"]'

    async with FixtureContext(
        browser,
        "response_button",
        click_fixtures={respond_selector: "success_without_letter"},
        reload_fixtures=reload_fixtures,
    ) as context:
        result = await service.respond_to_vacancy(
            "https://hh.ru/vacancy/1", "resume-1", "Тест", context
        )
        reloads = context.page.reload_count if context.page is not None else 0

    assert result.status == expected_status
    assert result.status != ResponseStatus.SUCCESS
    assert reloads == 1
    assert result.screenshot is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "submit_fixture,reload_fixtures,expected_status",
    [
        ("success", ["success"], ResponseStatus.SUCCESS),
        ("success", ["already_responded"], ResponseStatus.SUCCESS),
        ("success", ["response_button"], ResponseStatus.UNCONFIRMED),
        ("success", ["success_without_letter"], ResponseStatus.FAILED),
        (None, ["success"], ResponseStatus.SUCCESS),
        (None, ["error"], ResponseStatus.FAILED),
        (None, ["response_button"], ResponseStatus.UNCONFIRMED),
        ("error", [], ResponseStatus.FAILED),
        ("success_without_letter", [], ResponseStatus.FAILED),
    ],
)
async def test_response_service_letter_field_branch(
    browser,
    service,
    monkeypatch,
    tmp_path,
    submit_fixture,
    reload_fixtures,
    expected_status,
):
    """Ветка letter_field: отправка письма и reload-подтверждение/обработка ошибок."""
    from app.config import settings

    monkeypatch.setattr(settings, "LOGS_DIR", str(tmp_path))
    _patch_fast_response_timeouts(monkeypatch)
    respond_selector = 'button[data-qa="vacancy-response-link-top"]'
    submit_selector = 'button[data-qa="vacancy-response-submit-popup"]'
    click_fixtures = {respond_selector: "letter_popup"}
    if submit_fixture is not None:
        click_fixtures[submit_selector] = submit_fixture

    async with FixtureContext(
        browser,
        "response_button",
        click_fixtures=click_fixtures,
        reload_fixtures=reload_fixtures,
    ) as context:
        result = await service.respond_to_vacancy(
            "https://hh.ru/vacancy/1", "resume-1", "Тест", context
        )

    assert result.status == expected_status


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "initial_fixture,submit_fixture,reload_fixtures,expected_status,expect_reload",
    [
        (
            "letter_field",
            "success",
            ["success"],
            ResponseStatus.SUCCESS,
            True,
        ),
        (
            "letter_field",
            "success",
            ["already_responded"],
            ResponseStatus.SUCCESS,
            True,
        ),
        (
            "letter_field",
            "success",
            ["response_button"],
            ResponseStatus.UNCONFIRMED,
            True,
        ),
        (
            "letter_field",
            None,
            ["success"],
            ResponseStatus.SUCCESS,
            True,
        ),
        (
            "letter_field",
            None,
            ["already_responded"],
            ResponseStatus.UNCONFIRMED,
            True,
        ),
        (
            "letter_field",
            None,
            ["error"],
            ResponseStatus.FAILED,
            True,
        ),
        (
            "letter_field",
            None,
            ["response_button"],
            ResponseStatus.UNCONFIRMED,
            True,
        ),
        (
            "letter_field",
            "success",
            ["success_without_letter"],
            ResponseStatus.FAILED,
            True,
        ),
        (
            "letter_field",
            None,
            ["success_without_letter"],
            ResponseStatus.UNCONFIRMED,
            True,
        ),
        (
            "letter_field",
            None,
            ["letter_field"],
            ResponseStatus.UNCONFIRMED,
            True,
        ),
        (
            "attach_no_field",
            None,
            ["success"],
            ResponseStatus.FAILED,
            False,
        ),
    ],
)
async def test_response_service_attach_branch(
    browser,
    service,
    monkeypatch,
    tmp_path,
    initial_fixture,
    submit_fixture,
    reload_fixtures,
    expected_status,
    expect_reload,
):
    """Ветка attach: провал прикладывания — FAILED, успех/неопределённость — reload."""
    from app.config import settings

    monkeypatch.setattr(settings, "LOGS_DIR", str(tmp_path))
    _patch_fast_response_timeouts(monkeypatch)
    submit_selector = 'button[data-qa="vacancy-response-submit-popup"]'
    click_fixtures = {}
    if submit_fixture is not None:
        click_fixtures[submit_selector] = submit_fixture

    async with FixtureContext(
        browser,
        initial_fixture,
        click_fixtures=click_fixtures,
        reload_fixtures=reload_fixtures,
    ) as context:
        result = await service.respond_to_vacancy(
            "https://hh.ru/vacancy/1", "resume-1", "Тест", context
        )
        reloads = context.page.reload_count if context.page is not None else 0

    assert result.status == expected_status
    if expect_reload:
        assert reloads == 1
    else:
        assert reloads == 0


@pytest.mark.asyncio
async def test_reload_error_returns_unconfirmed(
    browser, service, monkeypatch, tmp_path
):
    """Ошибка reload при верификации даёт UNCONFIRMED (не успех) и debug-дамп."""
    from app.config import settings

    monkeypatch.setattr(settings, "LOGS_DIR", str(tmp_path))
    _patch_fast_response_timeouts(monkeypatch)

    async with FixtureContext(
        browser,
        "response_button",
        reload_errors=[RuntimeError("net::ERR_FAILED")],
    ) as context:
        result = await service.respond_to_vacancy(
            "https://hh.ru/vacancy/1", "resume-1", "Тест", context
        )

    assert result.status == ResponseStatus.UNCONFIRMED
    assert result.screenshot is not None


@pytest.mark.asyncio
async def test_post_click_state_detection_letter_popup_and_error_notification(
    browser, service
):
    """Классификация post-click: поле письма попапа и ошибка без кода."""
    async with fixture_page(browser, "letter_popup") as page:
        state = await detect_post_click_state(service, page)
        assert state is not None
        assert state[0] == "letter_field"

    async with fixture_page(browser, "error_notification") as page:
        state = await detect_post_click_state(service, page)
        assert state == ("error", None)


@pytest.mark.asyncio
async def test_response_service_layout_drift_returns_error_type_and_dump(
    browser, service, monkeypatch, tmp_path
):
    """Селектор кнопки отклика не найден → layout_drift с дампом, не failed."""
    from app.config import settings

    monkeypatch.setattr(settings, "LOGS_DIR", str(tmp_path))
    _patch_fast_response_timeouts(monkeypatch)

    async with FixtureContext(browser, "response_layout_drift") as context:
        result = await service.respond_to_vacancy(
            "https://hh.ru/vacancy/1", "resume-1", "Тест", context
        )
        reloads = context.page.reload_count if context.page is not None else 0

    assert result.status == ResponseStatus.LAYOUT_DRIFT
    assert result.error_type == LAYOUT_DRIFT_ERROR_TYPE
    assert result.status != ResponseStatus.FAILED
    assert result.screenshot is not None
    assert reloads == 0


@pytest.mark.asyncio
async def test_response_layout_drift_through_worker_records_error_without_limits(
    browser, mocker, monkeypatch, tmp_path
):
    """layout_drift в отклике: response_errors, без done_count/used_count."""
    from datetime import date

    from app.config import settings
    from app.scheduler.account_worker import AccountWorker

    class _FakeSession:
        def __init__(self, mock):
            self.mock = mock

        async def __aenter__(self):
            return self.mock

        async def __aexit__(self, *exc_info):
            return False

    monkeypatch.setattr(settings, "LOGS_DIR", str(tmp_path))
    _patch_fast_response_timeouts(monkeypatch)
    session = mocker.AsyncMock()
    monkeypatch.setattr(
        "app.scheduler.account_worker.AsyncSessionLocal",
        lambda: _FakeSession(session),
    )
    mocker.patch(
        "app.scheduler.account_worker.setup_account_logger",
        return_value=mocker.Mock(),
    )
    mocker.patch.object(AccountWorker, "_apply_settings")

    account = mocker.Mock()
    account.id = 1
    account.resume_id = "resume-1"
    account.tg_username = "user"
    account.is_enabled = True
    vacancy = mocker.Mock(
        hh_id="1", url="https://hh.ru/vacancy/1", title="Python Developer"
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

    async with FixtureContext(browser, "response_layout_drift") as context:
        worker = AccountWorker(
            account=account,
            browser_context=context,
            template="Hello {vacancy_name}",
        )
        worker.cfg = {"include_junior": True, "include_senior": True}
        worker.cookie_file = tmp_path / "user.txt"
        mocker.patch.object(worker, "_log_response", mocker.AsyncMock())

        await worker._do_response(10, date.today())

    state_repo.increment_done.assert_not_called()
    vac_repo.increment_used_count.assert_not_called()
    err_repo.add.assert_awaited_once()
    assert err_repo.add.await_args.kwargs["error_type"] == LAYOUT_DRIFT_ERROR_TYPE
    final = [
        call for call in vac_repo.mark_responded.await_args_list
        if call.kwargs.get("status") != "pending"
    ]
    assert final[-1].kwargs["status"] == ResponseStatus.LAYOUT_DRIFT.value


@pytest.mark.asyncio
async def test_auth_required_on_fixture_pauses_account_through_worker(
    browser, mocker, monkeypatch, tmp_path
):
    """Реальный Chromium-отклик на guest-фикстуре → auth_required → пауза авторизации."""
    from datetime import date

    from app.config import settings
    from app.scheduler.account_worker import AccountWorker

    class _FakeSession:
        def __init__(self, mock):
            self.mock = mock

        async def __aenter__(self):
            return self.mock

        async def __aexit__(self, *exc_info):
            return False

    monkeypatch.setattr(settings, "LOGS_DIR", str(tmp_path))
    session = mocker.AsyncMock()
    monkeypatch.setattr(
        "app.scheduler.account_worker.AsyncSessionLocal",
        lambda: _FakeSession(session),
    )
    mocker.patch(
        "app.scheduler.account_worker.setup_account_logger",
        return_value=mocker.Mock(),
    )
    mocker.patch.object(AccountWorker, "_apply_settings")

    account = mocker.Mock()
    account.id = 1
    account.resume_id = "resume-1"
    account.tg_username = "user"
    account.is_enabled = True

    vacancy = mocker.Mock(
        hh_id="1", url="https://hh.ru/vacancy/1", title="Python Developer"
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

    async with FixtureContext(browser, "guest") as context:
        worker = AccountWorker(
            account=account,
            browser_context=context,
            template="Hello {vacancy_name}",
        )
        worker.cfg = {"include_junior": True, "include_senior": True}
        worker.cookie_file = tmp_path / "user.txt"
        mocker.patch.object(worker, "_log_response", mocker.AsyncMock())

        await worker._do_response(10, date.today())

    assert worker.auth_paused is True
    assert state_repo.update_status.await_args.args[2] == "paused"
    final = [
        call for call in vac_repo.mark_responded.await_args_list
        if call.kwargs.get("status") != "pending"
    ]
    assert final[-1].kwargs["status"] == ResponseStatus.AUTH_REQUIRED.value


@pytest.mark.asyncio
async def test_auth_pause_full_lifecycle_through_worker(
    browser, mocker, monkeypatch, tmp_path
):
    """Полный цикл паузы авторизации через воркер на Chromium-фикстурах.

    auth_required → пауза; pending нового дня/рестарт её сохраняют;
    новые cookies с успешной проверкой возобновляют; новые cookies с
    неуспешной проверкой оставляют на паузе; ручное возобновление
    проверяется фактической авторизацией.
    """
    from datetime import date

    from app.config import settings
    from app.hh_client.cookie_loader import cookie_file_digest
    from app.scheduler.account_worker import AccountWorker

    class _FakeSession:
        def __init__(self, mock):
            self.mock = mock

        async def __aenter__(self):
            return self.mock

        async def __aexit__(self, *exc_info):
            return False

    monkeypatch.setattr(settings, "LOGS_DIR", str(tmp_path))
    session = mocker.AsyncMock()
    monkeypatch.setattr(
        "app.scheduler.account_worker.AsyncSessionLocal",
        lambda: _FakeSession(session),
    )
    mocker.patch(
        "app.scheduler.account_worker.setup_account_logger",
        return_value=mocker.Mock(),
    )
    mocker.patch.object(AccountWorker, "_apply_settings")

    account = mocker.Mock()
    account.id = 1
    account.resume_id = "resume-1"
    account.tg_username = "user"
    account.is_enabled = True
    vacancy = mocker.Mock(
        hh_id="1", url="https://hh.ru/vacancy/1", title="Python Developer"
    )

    vac_repo = mocker.AsyncMock()
    vac_repo.get_random_unresponded.return_value = vacancy
    err_repo = mocker.AsyncMock()
    state_repo = mocker.AsyncMock()
    state_repo.increment_done.return_value = 1
    canonical_paused = mocker.Mock(
        daily_limit=10,
        done_count=0,
        pauses=[],
        status="paused",
        pause_until=None,
        manual_override=False,
    )
    state_repo.get_for_today.return_value = canonical_paused
    mocker.patch(
        "app.scheduler.account_worker.VacancyRepository", return_value=vac_repo
    )
    mocker.patch(
        "app.scheduler.account_worker.ResponseErrorRepository", return_value=err_repo
    )
    mocker.patch(
        "app.scheduler.account_worker.AccountStateRepository", return_value=state_repo
    )
    new_cookies = [{"name": "hhul", "value": "new"}]
    load_cookies = mocker.patch(
        "app.scheduler.account_worker.load_cookies_full",
        return_value=new_cookies,
    )

    def make_worker(context, cookie_file):
        worker = AccountWorker(
            account=account,
            browser_context=context,
            template="Hello {vacancy_name}",
        )
        worker.cfg = {"include_junior": True, "include_senior": True}
        worker.cookie_file = cookie_file
        worker._log_response = mocker.AsyncMock()
        worker._interruptible_sleep = mocker.AsyncMock()
        return worker

    # 1. auth_required на guest-фикстуре → пауза авторизации.
    cookie_file = tmp_path / "user.txt"
    cookie_file.write_text("old", encoding="utf-8")
    old_digest = cookie_file_digest(cookie_file)
    async with FixtureContext(browser, "guest") as guest_context:
        worker = make_worker(guest_context, cookie_file)
        await worker._do_response(10, date.today())

    assert worker.auth_paused is True
    assert worker._auth_pause_cookie_digest == old_digest
    paused_calls = [
        call for call in state_repo.update_status.await_args_list
        if call.args[2] == "paused"
    ]
    assert paused_calls
    assert paused_calls[-1].kwargs == {
        "pause_until": None,
        "manual_override": False,
    }
    final = [
        call for call in vac_repo.mark_responded.await_args_list
        if call.kwargs.get("status") != "pending"
    ]
    assert final[-1].kwargs["status"] == ResponseStatus.AUTH_REQUIRED.value

    # 2a. pending нового дня не возобновляет паузу.
    state_repo.update_status.reset_mock()
    vac_repo.get_random_unresponded.reset_mock()
    state_repo.get_for_today.return_value = mocker.Mock(
        status="pending", pause_until=None, manual_override=False
    )
    async with FixtureContext(browser, "guest") as pending_context:
        pending_worker = make_worker(pending_context, cookie_file)
        pending_worker.auth_paused = True
        pending_worker._auth_pause_cookie_digest = old_digest
        await pending_worker._handle_auth_pause()

    assert pending_worker.auth_paused is True
    state_repo.update_status.assert_awaited_once()
    args, kwargs = state_repo.update_status.await_args
    assert args[2] == "paused"
    assert kwargs == {"pause_until": None, "manual_override": False}
    vac_repo.get_random_unresponded.assert_not_awaited()

    # 2b. Рестарт с канонической паузой не выбирает вакансии.
    state_repo.update_status.reset_mock()
    state_repo.get_for_today.return_value = canonical_paused
    async with FixtureContext(browser, "guest") as restart_context:
        restarted = make_worker(restart_context, cookie_file)
        restarted.auth_paused = False
        await restarted._run_iteration()

    assert restarted.auth_paused is True
    vac_repo.get_random_unresponded.assert_not_awaited()
    state_repo.update_status.assert_not_awaited()

    # 3. Новые cookies + успешная проверка авторизации → active.
    state_repo.update_status.reset_mock()
    cookie_file.write_text("new-success", encoding="utf-8")
    worker.browser_manager = mocker.AsyncMock()
    async with FixtureContext(browser, "response_button") as logged_in_context:
        worker.context = logged_in_context
        await worker._handle_auth_pause()

    assert worker.auth_paused is False
    assert worker.auth_failures == 0
    assert worker._auth_pause_cookie_digest is None
    load_cookies.assert_called_once_with(str(cookie_file))
    worker.browser_manager.reload_cookies.assert_awaited_once_with(
        worker.context, new_cookies
    )
    state_repo.update_status.assert_awaited_once()
    args, kwargs = state_repo.update_status.await_args
    assert args[2] == "active"
    assert kwargs == {"pause_until": None}

    # 4. Новые cookies + неуспешная проверка → пауза сохранена.
    fail_cookie_file = tmp_path / "failed.txt"
    fail_cookie_file.write_text("old", encoding="utf-8")
    fail_old_digest = cookie_file_digest(fail_cookie_file)
    state_repo.update_status.reset_mock()
    state_repo.get_for_today.return_value = canonical_paused
    async with FixtureContext(browser, "guest") as guest_context:
        fail_worker = make_worker(guest_context, fail_cookie_file)
        fail_worker.auth_paused = True
        fail_worker.auth_failures = 3
        fail_worker._auth_pause_cookie_digest = fail_old_digest
        fail_worker.browser_manager = mocker.AsyncMock()
        fail_cookie_file.write_text("new-fail", encoding="utf-8")
        await fail_worker._handle_auth_pause()

    assert fail_worker.auth_paused is True
    assert fail_worker.auth_failures == 3
    assert fail_worker._auth_pause_cookie_digest == cookie_file_digest(
        fail_cookie_file
    )
    state_repo.update_status.assert_not_awaited()
    fail_worker.browser_manager.reload_cookies.assert_awaited_once()
    fail_worker._interruptible_sleep.assert_awaited_once()

    # 5a. Ручное возобновление подтверждается успешной проверкой.
    manual_cookie_file = tmp_path / "manual.txt"
    manual_cookie_file.write_text("same", encoding="utf-8")
    manual_digest = cookie_file_digest(manual_cookie_file)
    state_repo.update_status.reset_mock()
    state_repo.get_for_today.return_value = mocker.Mock(
        status="active", pause_until=None, manual_override=False
    )
    async with FixtureContext(browser, "response_button") as logged_in_context:
        manual_worker = make_worker(logged_in_context, manual_cookie_file)
        manual_worker.auth_paused = True
        manual_worker.auth_failures = 3
        manual_worker._auth_pause_cookie_digest = manual_digest
        await manual_worker._handle_auth_pause()

    assert manual_worker.auth_paused is False
    assert manual_worker.auth_failures == 0
    assert manual_worker._auth_pause_cookie_digest is None
    state_repo.update_status.assert_awaited_once()
    args, kwargs = state_repo.update_status.await_args
    assert args[2] == "active"
    assert kwargs == {"pause_until": None}

    # 5b. Ручное возобновление без валидной авторизации → возврат в paused.
    state_repo.update_status.reset_mock()
    state_repo.get_for_today.return_value = mocker.Mock(
        status="active", pause_until=None, manual_override=True
    )
    async with FixtureContext(browser, "guest") as guest_context:
        manual_fail = make_worker(guest_context, manual_cookie_file)
        manual_fail.auth_paused = True
        manual_fail.auth_failures = 3
        manual_fail._auth_pause_cookie_digest = manual_digest
        await manual_fail._handle_auth_pause()

    assert manual_fail.auth_paused is True
    assert manual_fail.auth_failures == 3
    state_repo.update_status.assert_awaited_once()
    args, kwargs = state_repo.update_status.await_args
    assert args[2] == "paused"
    assert kwargs == {"pause_until": None, "manual_override": False}
    manual_fail._interruptible_sleep.assert_awaited_once()
