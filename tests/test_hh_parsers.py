# tests/test_hh_parsers.py
"""Тесты detail/list парсеров на фейковой DOM-модели (без сети и Playwright)."""
import logging
from unittest.mock import AsyncMock

import pytest

from app.hh_client import debug_dump
from app.hh_client import detail_parser as detail_parser_module
from app.hh_client import list_parser as list_parser_module
from app.hh_client.detail_parser import HHVacancyDetailParser
from app.hh_client.layout_drift import (
    LAYOUT_DRIFT_ERROR_TYPE,
    OPTIONAL_DETAIL_FIELDS,
    LayoutDriftError,
)
from app.hh_client.list_parser import (
    BLOCKED_SELECTORS,
    CARD_SELECTOR,
    CARD_TITLE_LINK_SELECTOR,
    EMPTY_RESULTS_SELECTOR,
    HHVacancyListParser,
    ParsingBlockedError,
)
from app.hh_client.selectors.detail import PRIMARY_TITLE_SELECTOR


class _Element:
    def __init__(self, text="", attrs=None, visible=True):
        self.text = text
        self.attrs = attrs or {}
        self.visible = visible

    async def count(self):
        return 1

    @property
    def first(self):
        return self

    def nth(self, i):
        return self

    async def is_visible(self):
        return self.visible

    async def text_content(self):
        return self.text

    async def get_attribute(self, name):
        return self.attrs.get(name)


class _Locator:
    def __init__(self, elements):
        self.elements = list(elements)

    async def count(self):
        return len(self.elements)

    @property
    def first(self):
        return self.elements[0]

    def nth(self, i):
        return self.elements[i]


class _Card:
    def __init__(self, link=None, title=None):
        self.link = link
        self.title = title

    async def is_visible(self):
        return True

    def locator(self, selector):
        if selector == '[data-qa="serp-item__title"]':
            return _Locator([_Element("", {"href": self.link})] if self.link else [])
        if selector == '[data-qa="serp-item__title-text"]':
            return _Locator([_Element(self.title)] if self.title else [])
        if selector == 'a[href*="/vacancy/"]':
            return _Locator([_Element("", {"href": self.link})] if self.link else [])
        return _Locator([])


class _FakePage:
    def __init__(self, mapping=None, cards=None, title=""):
        self.mapping = mapping or {}
        self.cards = cards or []
        self._title = title
        self.closed = False

    def locator(self, selector):
        if selector == CARD_SELECTOR:
            return _Locator(self.cards)
        return _Locator(self.mapping.get(selector, []))

    async def goto(self, *args, **kwargs):
        return None

    async def title(self):
        return self._title

    async def close(self):
        self.closed = True


def _context_for(page):
    context = AsyncMock()
    context.new_page = AsyncMock(return_value=page)
    return context


async def test_detail_parser_reads_current_selectors():
    page = _FakePage({
        '[data-qa="vacancy-title"]': [_Element("Python Developer")],
        '[data-qa="vacancy-salary"]': [_Element("100 000 ₽")],
        '[data-qa="vacancy-experience"]': [_Element("1–3 года")],
        '[data-qa="work-formats-text"]': [_Element("Формат работы: удалённо")],
        '[data-qa="common-employment-text"]': [_Element("Тип занятости: Полная занятость")],
        '[data-qa="vacancy-hiring-formats"]': [_Element("Оформление: Трудовой договор")],
        '[data-qa="skills-element"]': [_Element("Python"), _Element("PostgreSQL")],
        '[data-qa="vacancy-description"]': [_Element("Описание вакансии")],
    })

    parser = HHVacancyDetailParser()
    details = await parser.parse("https://hh.ru/vacancy/1", _context_for(page))

    assert details["salary"] == "100 000 ₽"
    assert details["experience"] == (1, 3)
    assert "удалённо" in details["work_format"]
    assert details["skills"] == ["Python", "PostgreSQL"]
    assert details["description"] == "Описание вакансии"
    assert parser.missing_field_counts == {}
    assert page.closed is True


async def test_detail_parser_returns_empty_details_for_archived_vacancy():
    page = _FakePage({
        '[data-qa="vacancy-title-archived-text"]': [_Element("Вакансия в архиве")],
    })

    parser = HHVacancyDetailParser()
    details = await parser.parse(
        "https://hh.ru/vacancy/1", _context_for(page)
    )

    assert details == {
        "salary": None,
        "experience": None,
        "work_format": None,
        "skills": [],
        "description": None,
    }
    # Архивная страница — валидное состояние, не считаем отсутствие
    # необязательных полей дрейфом вёрстки.
    assert parser.missing_field_counts == {}
    assert page.closed is True


async def test_detail_parser_missing_mandatory_raises_layout_drift(
    monkeypatch, mocker
):
    monkeypatch.setattr(detail_parser_module, "READY_TIMEOUT_SECONDS", 0.0)
    dump = mocker.patch.object(debug_dump, "dump_page_debug", AsyncMock())
    page = _FakePage({})

    with pytest.raises(LayoutDriftError) as exc_info:
        await HHVacancyDetailParser().parse(
            "https://hh.ru/vacancy/77", _context_for(page)
        )

    assert exc_info.value.error_type == LAYOUT_DRIFT_ERROR_TYPE
    assert exc_info.value.selector == PRIMARY_TITLE_SELECTOR
    dump.assert_awaited_once_with(page, "detail_fail_77", screenshot=False)
    assert page.closed is True


async def test_detail_parser_counts_and_warns_missing_optional_fields(caplog):
    caplog.set_level(logging.WARNING, logger="app.hh_client.detail_parser")
    page = _FakePage({
        '[data-qa="vacancy-title"]': [_Element("Python Developer")],
    })
    parser = HHVacancyDetailParser()

    details = await parser.parse(
        "https://hh.ru/vacancy/2", _context_for(page)
    )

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
    messages = [record.getMessage() for record in caplog.records]
    for field in OPTIONAL_DETAIL_FIELDS:
        assert any(field in message for message in messages)
        assert any("необязательное поле" in message for message in messages
                   if field in message)
    assert page.closed is True


async def test_list_parser_returns_empty_for_explicit_empty_results():
    page = _FakePage({
        EMPTY_RESULTS_SELECTOR: [_Element("Ничего не найдено")],
    })

    result = await HHVacancyListParser().fetch_ids(
        "https://hh.ru/search/vacancy?text=Python", 0, _context_for(page)
    )

    assert result == []
    assert page.closed is True


async def test_list_parser_raises_on_captcha_instead_of_silent_empty():
    page = _FakePage({
        BLOCKED_SELECTORS[0]: [_Element("captcha")],
    })

    with pytest.raises(ParsingBlockedError, match="blocked") as exc_info:
        await HHVacancyListParser().fetch_ids(
            "https://hh.ru/search/vacancy?text=Python", 0, _context_for(page)
        )
    assert exc_info.value.kind == "captcha"
    assert page.closed is True


async def test_list_parser_unknown_state_raises_layout_drift_and_dumps(
    monkeypatch, mocker
):
    monkeypatch.setattr(list_parser_module, "LIST_READY_TIMEOUT_SECONDS", 0.0)
    dump = mocker.patch.object(debug_dump, "dump_page_debug", AsyncMock())
    page = _FakePage({})

    with pytest.raises(LayoutDriftError) as exc_info:
        await HHVacancyListParser().fetch_ids(
            "https://hh.ru/search/vacancy?text=Python", 2, _context_for(page)
        )

    assert exc_info.value.error_type == LAYOUT_DRIFT_ERROR_TYPE
    assert exc_info.value.selector == CARD_SELECTOR
    dump.assert_awaited_once_with(page, "list_unknown_p2", screenshot=False)
    assert page.closed is True


async def test_list_parser_cards_without_links_raise_layout_drift(mocker):
    dump = mocker.patch.object(debug_dump, "dump_page_debug", AsyncMock())
    page = _FakePage(cards=[_Card(link=None, title="No link")])

    with pytest.raises(LayoutDriftError) as exc_info:
        await HHVacancyListParser().fetch_ids(
            "https://hh.ru/search/vacancy?text=Python", 1, _context_for(page)
        )

    assert exc_info.value.error_type == LAYOUT_DRIFT_ERROR_TYPE
    assert exc_info.value.selector == CARD_TITLE_LINK_SELECTOR
    dump.assert_awaited_once_with(page, "list_unknown_p1", screenshot=False)
    assert page.closed is True


async def test_list_parser_raises_rate_limit_on_http_429():
    class _RateLimitedPage(_FakePage):
        async def goto(self, *args, **kwargs):
            return type("Resp", (), {"status": 429})()

    page = _RateLimitedPage()
    with pytest.raises(ParsingBlockedError) as exc_info:
        await HHVacancyListParser().fetch_ids(
            "https://hh.ru/search/vacancy?text=Python", 0, _context_for(page)
        )
    assert exc_info.value.kind == "rate_limit"
    assert page.closed is True


async def test_list_parser_skips_cards_without_link_and_tolerates_missing_title():
    cards = [
        _Card(link="/vacancy/123?query=x", title="Python Developer"),
        _Card(link="/vacancy/456?query=x", title=None),
        _Card(link=None, title="No link"),
    ]
    page = _FakePage(cards=cards)

    result = await HHVacancyListParser().fetch_ids(
        "https://hh.ru/search/vacancy?text=Python", 1, _context_for(page)
    )

    assert result == [
        {
            "id": "123",
            "title": "Python Developer",
            "url": "https://hh.ru/vacancy/123?query=x",
        },
        {
            "id": "456",
            "title": "Без названия",
            "url": "https://hh.ru/vacancy/456?query=x",
        },
    ]
    assert page.closed is True
