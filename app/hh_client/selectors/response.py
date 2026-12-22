# app/hh_client/selectors/response.py
"""Селекторы и текстовые маркеры сценария отклика на hh.ru."""
from app.hh_client.selectors.base import Selector, SelectorList
from app.hh_client.selectors.common import ARCHIVED_SELECTORS

_GUEST_FORM_SELECTORS: SelectorList = [
    'form[data-qa="auth-form"]',
    'form[data-qa="account-login-form"]',
    '[data-qa="applicant-login-card"]',
    '[data-qa="applicant-login-input-email"]',
    '[data-qa="expand-login-by-password"]',
    'input[data-qa="login"]',
]

# Гость: форма логина/регистрации или кнопка входа в шапке.
GUEST_MARKERS: SelectorList = [
    *_GUEST_FORM_SELECTORS,
    '[data-qa="account-signup-email"]',
    'a[data-qa*="mainmenu_loginButton"]',
    'button[data-qa*="mainmenu_loginButton"]',
]

# Сильные гостевые маркеры для fallback по DOM (на случай скрытых mobile-дублей).
GUEST_FORM_FALLBACK_MARKERS: SelectorList = [
    *_GUEST_FORM_SELECTORS[:3],
    '[data-qa="account-type-cards"]',
]

LOGIN_FORM_SELECTORS: SelectorList = [
    _GUEST_FORM_SELECTORS[1],
    _GUEST_FORM_SELECTORS[0],
    *_GUEST_FORM_SELECTORS[2:],
]

_LOGGED_IN_BASE_SELECTORS: SelectorList = [
    '[data-qa*="mainmenu_logoffUser"]',
    '[data-qa="applicant-header-resumes"]',
    '[data-qa*="mainmenu_profile-link"]',
    '[data-qa*="mainmenu_vacancyResponses"]',
    '[data-qa="profileAndResumes-button"]',
    '[data-qa="applicantProfileDesktopDrop-button"]',
    '[data-qa="vacancyResponses-button"]',
]

# Авторизованный пользователь: актуальная Magritte-шапка + старые маркеры.
LOGGED_IN_MARKERS: SelectorList = [
    *_LOGGED_IN_BASE_SELECTORS,
    '[data-qa="applicantProfileDesktopDrop"]',
]

# Логаут может лежать в закрытом меню — присутствие в DOM тоже явный признак входа.
LOGGED_IN_DOM_FALLBACK_MARKERS: SelectorList = list(_LOGGED_IN_BASE_SELECTORS)

RESPOND_BUTTON_SELECTORS: SelectorList = [
    'a[data-qa="vacancy-response-link-top"]',
    'button[data-qa="vacancy-response-link-top"]',
    'a[data-qa="vacancy-response-link-bottom"]',
    'button[data-qa="vacancy-response-link-bottom"]',
]

ATTACH_LETTER_SELECTOR: Selector = '[data-qa="responded-success-attach-cover-letter"]'
ATTACH_LETTER_SELECTORS: SelectorList = [
    ATTACH_LETTER_SELECTOR,
    '[data-qa="responded-success-attach-cover-letter-text"]',
]

TEST_INDICATORS: SelectorList = [
    '[data-qa="employer-asking-for-test"]',
    '[data-qa="task-question"]',
    '[data-qa="task-body"]',
    '[data-qa="test-description"]',
]

# Актуальный ответ hh.ru: код ошибки лежит в атрибуте data-qa-popup-error-code.
ERROR_CODE_SELECTOR: Selector = '[data-qa-popup-error-code]'
ERROR_CODE_ATTRIBUTE: str = "data-qa-popup-error-code"
TEST_ERROR_CODES: frozenset[str] = frozenset({"test-required", "test-service-down"})
ALREADY_RESPONDED_ERROR_CODES: frozenset[str] = frozenset({"alreadyapplied"})

LETTER_FIELD_SELECTORS: SelectorList = [
    'textarea[data-qa="vacancy-response-popup-form-letter-input"]',
    'textarea[data-qa="vacancy-response-letter"]',
    '[contenteditable="true"][data-qa="vacancy-response-popup-form-letter-input"]',
]

SUBMIT_POPUP_SELECTORS: SelectorList = [
    'button[data-qa="vacancy-response-submit-popup"]',
    'button[data-qa="vacancy-response-letter-submit"]',
]

SUCCESS_SELECTORS: SelectorList = [
    '[data-qa="vacancy-response-success-standard-notification"]',
    '[data-qa="vacancy-response-success"]',
    '[data-qa="cover-letter-after-send"]',
    '[data-qa="vacancy-response-success-notification"]',
]

SUCCESS_TEXT_PATTERNS: tuple[str, ...] = (
    r'резюме доставлено',
    r'отклик отправлен',
    r'вы откликнулись',
    r'отклик успешно отправлен',
)

# Явное подтверждение hh.ru, что письмо ушло вместе с откликом.
LETTER_SENT_SELECTORS: SelectorList = [
    '[data-qa="cover-letter-after-send"]',
]
LETTER_SENT_TEXT_PATTERNS: tuple[str, ...] = (
    r'сопроводительное письмо отправлено',
)

# Явное подтверждение hh.ru, что отклик ушёл без сопроводительного письма.
RESPONSE_WITHOUT_LETTER_SELECTORS: SelectorList = [
    '[data-qa="vacancy-response-success-without-letter"]',
    '[data-qa="vacancy-response-success-no-letter"]',
]
RESPONSE_WITHOUT_LETTER_TEXT_PATTERNS: tuple[str, ...] = (
    r'отклик отправлен без сопроводительного письма',
    r'отклик ушёл без сопроводительного письма',
    r'отклик без сопроводительного письма',
)

ERROR_NOTIFICATION_SELECTORS: SelectorList = [
    '[data-qa="vacancy-response-error-notification"]',
    'div[data-qa="vacancy-response-error"]',
]

ALREADY_RESPONDED_SELECTORS: SelectorList = [
    '[data-qa="already-responded-text"]',
    '[data-qa="vacancy-response-link-view-topic"]',
]

ALREADY_RESPONDED_TEXT_PATTERNS: tuple[str, ...] = (
    r'вы откликнулись',
    r'резюме доставлено',
    r'вы уже откликались',
)

ARCHIVED_TEXT_PATTERNS: tuple[str, ...] = (
    r'Вакансия в архиве',
)

_RELOCATION_WARNING_CONFIRM_SELECTOR: Selector = '[data-qa="relocation-warning-confirm"]'

# Модалка «вакансия в другой стране» (актуальные Magritte data-qa + старые).
OTHER_COUNTRY_MODAL_SELECTORS: SelectorList = [
    '[data-qa="relocation-warning-title"]',
    _RELOCATION_WARNING_CONFIRM_SELECTOR,
    '[data-qa="relocation-warning"]',
    '[data-qa="vacancy-response-relocation-warning"]',
    '[data-qa="other-country-warning"]',
]

OTHER_COUNTRY_CONFIRM_SELECTORS: SelectorList = [
    _RELOCATION_WARNING_CONFIRM_SELECTOR,
    '[data-qa="relocation-warning-submit"]',
    '[data-qa="apply-anyway"]',
    'button:has-text("Всё равно откликнуться")',
    'button:has-text("Все равно откликнуться")',
]

OTHER_COUNTRY_CANCEL_SELECTORS: SelectorList = [
    '[data-qa="relocation-warning-abort"]',
    'button:has-text("Отменить")',
    'button:has-text("Отмена")',
]

IFRAME_SELECTOR: Selector = 'iframe[src*="vacancy-response"], iframe[src*="response"]'
RESUME_SELECTOR: Selector = 'div[data-qa="resume-selector"]'
RESUME_NAME_RADIO_SELECTOR: Selector = 'input[type="radio"][name="resume"]'


def resume_radio_selector(resume_id: str) -> str:
    return f'input[type="radio"][value="{resume_id}"]'


__all__ = [
    "GUEST_MARKERS",
    "GUEST_FORM_FALLBACK_MARKERS",
    "LOGIN_FORM_SELECTORS",
    "LOGGED_IN_MARKERS",
    "LOGGED_IN_DOM_FALLBACK_MARKERS",
    "RESPOND_BUTTON_SELECTORS",
    "ATTACH_LETTER_SELECTOR",
    "ATTACH_LETTER_SELECTORS",
    "TEST_INDICATORS",
    "ERROR_CODE_SELECTOR",
    "ERROR_CODE_ATTRIBUTE",
    "TEST_ERROR_CODES",
    "ALREADY_RESPONDED_ERROR_CODES",
    "LETTER_FIELD_SELECTORS",
    "SUBMIT_POPUP_SELECTORS",
    "SUCCESS_SELECTORS",
    "SUCCESS_TEXT_PATTERNS",
    "LETTER_SENT_SELECTORS",
    "LETTER_SENT_TEXT_PATTERNS",
    "RESPONSE_WITHOUT_LETTER_SELECTORS",
    "RESPONSE_WITHOUT_LETTER_TEXT_PATTERNS",
    "ERROR_NOTIFICATION_SELECTORS",
    "ALREADY_RESPONDED_SELECTORS",
    "ALREADY_RESPONDED_TEXT_PATTERNS",
    "ARCHIVED_SELECTORS",
    "ARCHIVED_TEXT_PATTERNS",
    "OTHER_COUNTRY_MODAL_SELECTORS",
    "OTHER_COUNTRY_CONFIRM_SELECTORS",
    "OTHER_COUNTRY_CANCEL_SELECTORS",
    "IFRAME_SELECTOR",
    "RESUME_SELECTOR",
    "RESUME_NAME_RADIO_SELECTOR",
    "resume_radio_selector",
]
