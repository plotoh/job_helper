# app/hh_client/selectors/common.py
"""Селекторы, общие для парсинга и отклика: диалоги, оверлеи, архив."""
from app.hh_client.selectors.base import SelectorList

# Типовые диалоги hh.ru (регион, cookies), которые закрываем перед работой.
DIALOG_DISMISS_SELECTORS: SelectorList = [
    'button[data-qa="confirm-phone-region"]',
    'button[data-qa="cookies-policy-agree"]',
]

# Плавающие оверлеи (виджет чата и т.п.), мешающие кликам.
OVERLAY_HIDE_SELECTORS: SelectorList = [
    '[data-qa="chatik-activator-navi-item"]',
    '[data-qa="chatik-activator"]',
    '.chatik-activator-navi-item',
]

# Вакансия в архиве — отклик невозможен. Используется и парсером детальной,
# и детекторами отклика.
ARCHIVED_SELECTORS: SelectorList = [
    '[data-qa="vacancy-title-archived-text"]',
    '[data-qa="vacancy-archive-description"]',
    '[data-qa="vacancy-view-vacancies-from-search"]',
]
