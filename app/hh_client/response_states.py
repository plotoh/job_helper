# app/hh_client/response_states.py
"""Детекторы состояний страницы hh.ru до и после клика «Откликнуться»."""
from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from app.hh_client import page_utils
from app.hh_client.response_errors import status_from_error_code
from app.hh_client.response_status import ResponseStatus
from app.hh_client.response_timing import (
    POLL_INTERVAL_SECONDS,
    VERIFY_OUTCOME_WAIT_SECONDS,
)
from app.hh_client.selectors.base import text_pattern_selector
from app.hh_client.selectors.common import ARCHIVED_SELECTORS
from app.hh_client.selectors.response import (
    ALREADY_RESPONDED_SELECTORS,
    ALREADY_RESPONDED_TEXT_PATTERNS,
    ARCHIVED_TEXT_PATTERNS,
    ATTACH_LETTER_SELECTORS,
    ERROR_CODE_ATTRIBUTE,
    ERROR_CODE_SELECTOR,
    ERROR_NOTIFICATION_SELECTORS,
    GUEST_FORM_FALLBACK_MARKERS,
    GUEST_MARKERS,
    IFRAME_SELECTOR,
    LETTER_FIELD_SELECTORS,
    LETTER_SENT_SELECTORS,
    LETTER_SENT_TEXT_PATTERNS,
    LOGGED_IN_DOM_FALLBACK_MARKERS,
    LOGGED_IN_MARKERS,
    LOGIN_FORM_SELECTORS,
    OTHER_COUNTRY_MODAL_SELECTORS,
    RESPOND_BUTTON_SELECTORS,
    RESPONSE_WITHOUT_LETTER_SELECTORS,
    RESPONSE_WITHOUT_LETTER_TEXT_PATTERNS,
    SUCCESS_SELECTORS,
    SUCCESS_TEXT_PATTERNS,
    TEST_ERROR_CODES,
    TEST_INDICATORS,
)

if TYPE_CHECKING:
    from app.hh_client.hh_response import HHResponseService

logger = logging.getLogger(__name__)


async def _first_present_dom_selector(page, selectors) -> str | None:
    for sel in selectors:
        try:
            if await page.locator(sel).count() > 0:
                return sel
        except Exception:
            continue
    return None


async def probe_auth_state(page) -> bool | None:
    """Однократная проверка авторизации по видимым/присутствующим маркерам."""
    # Явные видимые маркеры гостя
    sel, loc = await page_utils.first_visible_match(page, GUEST_MARKERS)
    if loc is not None:
        logger.debug(f"🔍 Признак гостя: {sel}")
        return False

    # Явные видимые маркеры авторизованного
    sel, loc = await page_utils.first_visible_match(page, LOGGED_IN_MARKERS)
    if loc is not None:
        logger.debug(f"🔍 Признак авторизации: {sel}")
        return True

    # Некоторые маркеры профиля лежат в закрытом меню — проверяем DOM.
    dom_sel = await _first_present_dom_selector(
        page, LOGGED_IN_DOM_FALLBACK_MARKERS
    )
    if dom_sel is not None:
        logger.debug(f"🔍 Признак авторизации (DOM): {dom_sel}")
        return True

    # Гостевая форма в DOM (даже если анимация ещё не показала её видимой).
    guest_sel = await _first_present_dom_selector(
        page, GUEST_FORM_FALLBACK_MARKERS
    )
    if guest_sel is not None:
        logger.debug(f"🔍 Признак гостя (DOM): {guest_sel}")
        return False

    return None


async def is_logged_in(page, timeout: float = 0.0) -> bool | None:
    """
    Проверяет, залогинен ли пользователь.

    True  — явные признаки авторизации.
    False — явные признаки гостя (форма логина/регистрации/кнопка входа).
    None  — вёрстка не дала однозначного ответа.
    """
    if timeout <= 0:
        return await probe_auth_state(page)

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        state = await probe_auth_state(page)
        if state is not None:
            return state
        if loop.time() >= deadline:
            break
        await asyncio.sleep(min(0.25, max(0.0, deadline - loop.time())))

    # Не удалось определить — не считаем залогиненным молча (fail-closed:
    # вызывающий код поднимет AuthUndeterminedError).
    logger.warning("🤔 Не удалось определить статус авторизации")
    return None


async def has_visible_text_pattern(page, pattern: str) -> bool:
    try:
        loc = await page_utils.first_visible(
            page.locator(text_pattern_selector(pattern))
        )
    except Exception:
        return False
    return loc is not None


async def find_attach_button(page):
    _, loc = await page_utils.first_visible_match(page, ATTACH_LETTER_SELECTORS)
    return loc


async def is_already_responded(page) -> bool:
    _, loc = await page_utils.first_visible_match(
        page, ALREADY_RESPONDED_SELECTORS
    )
    if loc is not None:
        return True
    if await find_attach_button(page) is not None:
        return True
    for pattern in ALREADY_RESPONDED_TEXT_PATTERNS:
        if await has_visible_text_pattern(page, pattern):
            return True
    return False


async def get_error_code(page) -> str | None:
    try:
        loc = await page_utils.first_visible(page.locator(ERROR_CODE_SELECTOR))
        if loc is None:
            return None
        raw = await loc.get_attribute(ERROR_CODE_ATTRIBUTE)
    except Exception:
        return None
    if not raw:
        return None
    value = str(raw).strip()
    return value or None


async def has_error_notification(page) -> bool:
    _, loc = await page_utils.first_visible_match(page, ERROR_NOTIFICATION_SELECTORS)
    return loc is not None


async def is_test_modal(page) -> bool:
    code = await get_error_code(page)
    if code and code.strip().lower() in TEST_ERROR_CODES:
        logger.debug(f"🧪 Тест-код ошибки: {code}")
        return True
    sel, loc = await page_utils.first_visible_match(page, TEST_INDICATORS)
    if loc is not None:
        logger.debug(f"🧪 Тест-индикатор: {sel}")
        return True
    return False


async def is_other_country_modal(page) -> bool:
    """Модалка 'вакансия в другой стране'. Только по актуальным data-qa."""
    _, loc = await page_utils.first_visible_match(
        page, OTHER_COUNTRY_MODAL_SELECTORS
    )
    return loc is not None


async def is_vacancy_archived(page) -> bool:
    """Вакансия в архиве — отклик невозможен."""
    _, loc = await page_utils.first_visible_match(page, ARCHIVED_SELECTORS)
    if loc is not None:
        return True
    for pattern in ARCHIVED_TEXT_PATTERNS:
        if await has_visible_text_pattern(page, pattern):
            return True
    return False


async def is_login_required(page) -> bool:
    """HH показывает форму логина — сессия для этого запроса недействительна."""
    sel, loc = await page_utils.first_visible_match(page, LOGIN_FORM_SELECTORS)
    if loc is not None:
        logger.debug(f"🔐 Признак логина: {sel}")
        return True
    return False


async def has_success_marker(page) -> bool:
    _, loc = await page_utils.first_visible_match(page, SUCCESS_SELECTORS)
    if loc is not None:
        return True
    for pattern in SUCCESS_TEXT_PATTERNS:
        if await has_visible_text_pattern(page, pattern):
            return True
    return False


async def has_letter_sent_marker(page) -> bool:
    """hh.ru явно подтвердил отправку сопроводительного письма."""
    _, loc = await page_utils.first_visible_match(page, LETTER_SENT_SELECTORS)
    if loc is not None:
        return True
    for pattern in LETTER_SENT_TEXT_PATTERNS:
        if await has_visible_text_pattern(page, pattern):
            return True
    return False


async def has_response_without_letter_marker(page) -> bool:
    """hh.ru явно подтвердил отклик без сопроводительного письма."""
    _, loc = await page_utils.first_visible_match(
        page, RESPONSE_WITHOUT_LETTER_SELECTORS
    )
    if loc is not None:
        return True
    for pattern in RESPONSE_WITHOUT_LETTER_TEXT_PATTERNS:
        if await has_visible_text_pattern(page, pattern):
            return True
    return False


async def find_letter_field(page_or_frame):
    for sel in LETTER_FIELD_SELECTORS:
        try:
            loc = await page_utils.first_visible(page_or_frame.locator(sel))
        except Exception:
            continue
        if loc is not None:
            logger.info(f"✅ Поле письма найдено: {sel}")
            return loc
    return None


async def check_iframe(page):
    iframes = page.locator(IFRAME_SELECTOR)
    try:
        count = await iframes.count()
    except Exception:
        return None
    for i in range(min(count, 5)):
        try:
            iframe = iframes.nth(i)
            if not await iframe.is_visible():
                continue
            frame = await iframe.content_frame()
            if frame is not None:
                return frame
        except Exception:
            continue
    return None


async def locate_letter_field(service: HHResponseService, page):
    field = await service._find_letter_field(page)
    if field is not None:
        return field
    frame = await service._check_iframe(page)
    if frame is not None:
        return await service._find_letter_field(frame)
    return None


# Единый порядок приоритетов классификации страницы hh.ru (сверху вниз):
#   test modal → login → archived → attach → success → already responded →
#   error code → error notification.
# Пост-клик детекция и reload-верификация используют общий каскад
# _classify_post_click_kind, чтобы порядок не расходился между сценариями.
# detect_post_click_state продолжает каскад полем письма, выбором резюме и
# модалкой «другая страна»; detect_pre_response_state — отдельный срез того
# же порядка для страницы до клика:
# login → archived → attach → respond → already responded.
async def _classify_post_click_kind(
    service: HHResponseService, page
) -> tuple[str, object] | None:
    """Общий каскад классификации состояния после клика/перезагрузки."""
    if await service._is_test_modal(page):
        return ("test", None)
    if await service._is_login_required(page):
        return ("login", None)
    if await service._is_vacancy_archived(page):
        return ("archived", None)
    attach_btn = await service._find_attach_button(page)
    if attach_btn is not None:
        # Кнопка «Приложить письмо» появляется у уже отправленного отклика.
        return ("attach", attach_btn)
    if await service._has_response_without_letter_marker(page):
        # Явное подтверждение hh.ru, что отклик ушёл без письма.
        return ("wo_soprovod", None)
    if await service._has_letter_sent_marker(page):
        return ("success", None)
    if await service._has_success_marker(page):
        return ("success", None)
    if await service._is_already_responded(page):
        return ("already", None)
    code = await service._get_error_code(page)
    if code:
        return ("error", code)
    if await service._has_error_notification(page):
        return ("error", None)
    return None


def _status_from_classified(
    kind: str, payload: object
) -> ResponseStatus | None:
    if kind == "test":
        return ResponseStatus.TEST_REQUIRED
    if kind == "login":
        return ResponseStatus.AUTH_REQUIRED
    if kind == "archived":
        return ResponseStatus.ARCHIVED
    if kind in ("attach", "success"):
        return ResponseStatus.SUCCESS
    if kind == "wo_soprovod":
        return ResponseStatus.WO_SOPROVOD
    if kind == "already":
        return ResponseStatus.ALREADY_RESPONDED
    if kind == "error":
        code = payload if isinstance(payload, str) else None
        return status_from_error_code(code) or ResponseStatus.FAILED
    return None


async def detect_pre_response_state(service: HHResponseService, page):
    if await service._is_login_required(page):
        return ("login_required", None)
    if await service._is_vacancy_archived(page):
        return ("archived", None)
    attach_btn = await service._find_attach_button(page)
    if attach_btn is not None:
        return ("attach", attach_btn)
    sel, btn = await page_utils.first_visible_match(page, RESPOND_BUTTON_SELECTORS)
    if btn is not None:
        return ("respond", sel, btn)
    if await service._is_already_responded(page):
        return ("already_responded", None)
    return None


async def verify_post_click_outcome(
    service: HHResponseService, page
) -> ResponseStatus:
    """Проверить фактическое состояние вакансии после клика перезагрузкой.

    Возвращает подтверждённый исход; если явного подтверждения или отказа нет,
    возвращает UNCONFIRMED — неопределённость не превращается в успех.
    После reload маркеры могут появиться не сразу, поэтому делаем короткий
    poll_until до определённого состояния (таймаут/интервал — константы
    модуля, тесты могут их подменять).
    """
    try:
        await page.reload(wait_until="domcontentloaded", timeout=60000)
    except Exception as e:
        logger.warning(f"⚠️ Не удалось перезагрузить страницу для проверки: {e}")
        return ResponseStatus.UNCONFIRMED

    await service._handle_dialogs(page)

    async def _probe() -> ResponseStatus | None:
        classified = await _classify_post_click_kind(service, page)
        if classified is None:
            # Определённого исхода нет, продолжаем опрос до таймаута.
            return None
        return _status_from_classified(*classified)

    verified = await page_utils.poll_until(
        _probe,
        timeout=VERIFY_OUTCOME_WAIT_SECONDS,
        interval=POLL_INTERVAL_SECONDS,
    )
    if verified is None:
        # По таймауту — только UNCONFIRMED, не успех.
        return ResponseStatus.UNCONFIRMED
    return verified


async def detect_post_click_state(
    service: HHResponseService,
    page,
    resume_id: str | None = None,
    resume_state: dict | None = None,
):
    if await service._is_test_modal(page):
        return ("test", None)
    classified = await _classify_post_click_kind(service, page)
    if classified is not None:
        return classified
    field = await service._locate_letter_field(page)
    if field is not None:
        return ("letter_field", field)
    if (
        resume_id
        and resume_state is not None
        and not resume_state.get("tried")
        and await service._select_resume_if_needed(page, resume_id)
    ):
        resume_state["tried"] = True
        field = await service._locate_letter_field(page)
        if field is not None:
            return ("letter_field", field)
    if await service._is_other_country_modal(page):
        return ("country", None)
    return None
