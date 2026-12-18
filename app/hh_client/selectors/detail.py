# app/hh_client/selectors/detail.py
"""Селекторы и текстовые маркеры страницы вакансии hh.ru."""
from app.hh_client.selectors.base import Selector, SelectorList

PRIMARY_TITLE_SELECTOR: Selector = '[data-qa="vacancy-title"]'
TITLE_SELECTORS: SelectorList = [
    PRIMARY_TITLE_SELECTOR,
    'h1[data-qa="vacancy-title"]',
    'h1.bloko-header-section-1',
    'h1',
]

# Актуальные Magritte-селекторы + старые fallback-и.
WORK_FORMAT_SELECTORS: SelectorList = [
    '[data-qa="work-formats-text"]',
    '[data-qa="common-employment-text"]',
    '[data-qa="vacancy-hiring-formats"]',
    '[data-qa="vacancy-employment-mode"]',
]
WORK_FORMAT_RAW_INFO_SELECTOR: Selector = '[data-qa="vacancy-view-raw-info__item"]'
WORK_FORMAT_FALLBACK_MARKERS: tuple[str, ...] = (
    "удален",
    "удалён",
    "гибрид",
    "офис",
    "на месте",
)

SKILL_ITEM_SELECTORS: SelectorList = [
    '[data-qa="skills-element"]',
]
SKILL_FALLBACK_SELECTORS: SelectorList = [
    '[data-qa="vacancy-skill-list"] [data-qa="bloko-tag__text"]',
    '[data-qa="bloko-tag__text"]',
]

SALARY_SELECTOR: Selector = '[data-qa="vacancy-salary"]'
EXPERIENCE_SELECTOR: Selector = '[data-qa="vacancy-experience"]'
DESCRIPTION_SELECTOR: Selector = '[data-qa="vacancy-description"]'

NO_EXPERIENCE_MARKERS: tuple[str, ...] = (
    "нет опыта",
    "без опыта",
)
