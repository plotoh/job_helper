# app/hh_client/selectors/list.py
"""Селекторы и текстовые маркеры страницы поиска вакансий hh.ru."""
from app.hh_client.selectors.base import Selector, SelectorList

CARD_SELECTOR: Selector = '[data-qa="vacancy-serp__vacancy"]'
CARD_TITLE_LINK_SELECTOR: Selector = '[data-qa="serp-item__title"]'
CARD_FALLBACK_LINK_SELECTOR: Selector = 'a[href*="/vacancy/"]'
CARD_TITLE_TEXT_SELECTORS: SelectorList = [
    '[data-qa="serp-item__title-text"]',
    '[data-qa="serp-item__title"]',
]
EMPTY_RESULTS_SELECTOR: Selector = '[data-qa="empty-vacancy-search-block"]'
BLOCKED_SELECTORS: SelectorList = [
    '[data-qa="captcha"]',
    'form[action*="captcha"]',
    'iframe[src*="captcha"]',
]
BLOCKED_TITLE_MARKERS: tuple[str, ...] = (
    "captcha",
    "капч",
    "подтвердите",
    "доступ ограничен",
)
