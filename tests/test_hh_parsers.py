# tests/test_hh_parsers.py
"""Тесты detail/list парсеров на фейковой DOM-модели (без сети и Playwright)."""
from unittest.mock import AsyncMock

import pytest

from app.hh_client.detail_parser import HHVacancyDetailParser
from app.hh_client.list_parser import (
    BLOCKED_SELECTORS,
    CARD_SELECTOR,
    EMPTY_RESULTS_SELECTOR,
    HHVacancyListParser,
    ParsingBlockedError,
)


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

    details = await HHVacancyDetailParser().parse(
        "https://hh.ru/vacancy/1", _context_for(page)
    )

    assert details["salary"] == "100 000 ₽"
    assert details["experience"] == (1, 3)
    assert "удалённо" in details["work_format"]
    assert details["skills"] == ["Python", "PostgreSQL"]
    assert details["description"] == "Описание вакансии"
    assert page.closed is True


async def test_detail_parser_returns_empty_details_for_archived_vacancy():
    page = _FakePage({
        '[data-qa="vacancy-title-archived-text"]': [_Element("Вакансия в архиве")],
    })

    details = await HHVacancyDetailParser().parse(
        "https://hh.ru/vacancy/1", _context_for(page)
    )

    assert details == {
        "salary": None,
        "experience": None,
        "work_format": None,
        "skills": [],
        "description": None,
    }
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
