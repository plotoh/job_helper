# app/hh_client/response_states.py
"""Детекторы состояний страницы hh.ru до и после клика «Откликнуться»."""
from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from app.hh_client import page_utils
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
    LOGGED_IN_DOM_FALLBACK_MARKERS,
    LOGGED_IN_MARKERS,
    LOGIN_FORM_SELECTORS,
    OTHER_COUNTRY_MODAL_SELECTORS,
    RESPOND_BUTTON_SELECTORS,
    SUCCESS_SELECTORS,
    SUCCESS_TEXT_PATTERNS,
    TEST_ERROR_CODES,
    TEST_INDICATORS,
)

if TYPE_CHECKING:
    from app.hh_client.hh_response import HHResponseService

logger = logging.getLogger(__name__)

AUTH_WAIT_SECONDS = 5.0
PRE_RESPONSE_WAIT_SECONDS = 8.0
POST_CLICK_WAIT_SECONDS = 12.0
POLL_INTERVAL_SECONDS = 0.3


async def probe_auth_state(page) -> bool | None:
    """Однократная проверка авторизации по видимым/присутствующим маркерам."""
    # Явные видимые маркеры гостя
    for sel in GUEST_MARKERS:
        try:
            loc = await page_utils.first_visible(page.locator(sel))
        except Exception:
            loc = None
        if loc is not None:
            logger.debug(f"🔍 Признак гостя: {sel}")
            return False

    # Явные видимые маркеры авторизованного
    for sel in LOGGED_IN_MARKERS:
        try:
            loc = await page_utils.first_visible(page.locator(sel))
        except Exception:
            loc = None
        if loc is not None:
            logger.debug(f"🔍 Признак авторизации: {sel}")
            return True

    # Некоторые маркеры профиля лежат в закрытом меню — проверяем DOM.
    for sel in LOGGED_IN_DOM_FALLBACK_MARKERS:
        try:
            if await page.locator(sel).count() > 0:
                logger.debug(f"🔍 Признак авторизации (DOM): {sel}")
                return True
        except Exception:
            continue

    # Гостевая форма в DOM (даже если анимация ещё не показала её видимой).
    for sel in GUEST_FORM_FALLBACK_MARKERS:
        try:
            if await page.locator(sel).count() > 0:
                logger.debug(f"🔍 Признак гостя (DOM): {sel}")
                return False
        except Exception:
            continue

    return None


async def is_logged_in(
    service: HHResponseService, page, timeout: float = 0.0
) -> bool | None:
    """
    Проверяет, залогинен ли пользователь.

    True  — явные признаки авторизации.
    False — явные признаки гостя (форма логина/регистрации/кнопка входа).
    None  — вёрстка не дала однозначного ответа.
    """
    if timeout <= 0:
        return await service._probe_auth_state(page)

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        state = await service._probe_auth_state(page)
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


async def is_already_responded(service: HHResponseService, page) -> bool:
    for sel in ALREADY_RESPONDED_SELECTORS:
        try:
            loc = await page_utils.first_visible(page.locator(sel))
        except Exception:
            loc = None
        if loc is not None:
            return True
    if await service._find_attach_button(page) is not None:
        return True
    for pattern in ALREADY_RESPONDED_TEXT_PATTERNS:
        if await service._has_visible_text_pattern(page, pattern):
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


async def is_test_modal(service: HHResponseService, page) -> bool:
    code = await service._get_error_code(page)
    if code and code.strip().lower() in TEST_ERROR_CODES:
        logger.debug(f"🧪 Тест-код ошибки: {code}")
        return True
    for sel in TEST_INDICATORS:
        try:
            loc = await page_utils.first_visible(page.locator(sel))
        except Exception:
            loc = None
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


async def is_vacancy_archived(service: HHResponseService, page) -> bool:
    """Вакансия в архиве — отклик невозможен."""
    _, loc = await page_utils.first_visible_match(page, ARCHIVED_SELECTORS)
    if loc is not None:
        return True
    for pattern in ARCHIVED_TEXT_PATTERNS:
        if await service._has_visible_text_pattern(page, pattern):
            return True
    return False


async def is_login_required(page) -> bool:
    """HH показывает форму логина — сессия для этого запроса недействительна."""
    sel, loc = await page_utils.first_visible_match(page, LOGIN_FORM_SELECTORS)
    if loc is not None:
        logger.debug(f"🔐 Признак логина: {sel}")
        return True
    return False


async def has_success_marker(service: HHResponseService, page) -> bool:
    _, loc = await page_utils.first_visible_match(page, SUCCESS_SELECTORS)
    if loc is not None:
        return True
    for pattern in SUCCESS_TEXT_PATTERNS:
        if await service._has_visible_text_pattern(page, pattern):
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


async def detect_pre_response_state(service: HHResponseService, page):
    attach_btn = await service._find_attach_button(page)
    if attach_btn is not None:
        return ("attach", attach_btn)
    if await service._is_vacancy_archived(page):
        return ("archived", None)
    if await service._is_login_required(page):
        return ("login_required", None)
    sel, btn = await page_utils.first_visible_match(page, RESPOND_BUTTON_SELECTORS)
    if btn is not None:
        return ("respond", sel, btn)
    if await service._is_already_responded(page):
        return ("already_responded", None)
    return None


async def detect_post_click_state(
    service: HHResponseService,
    page,
    resume_id: str | None = None,
    resume_state: dict | None = None,
):
    if await service._is_test_modal(page):
        return ("test", None)
    if await service._is_other_country_modal(page):
        return ("country", None)
    attach_btn = await service._find_attach_button(page)
    if attach_btn is not None:
        return ("attach", attach_btn)
    if await service._has_success_marker(page):
        return ("success", None)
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
    if await service._is_login_required(page):
        return ("login", None)
    code = await service._get_error_code(page)
    if code:
        return ("error", code)
    if await service._has_error_notification(page):
        return ("error", None)
    if await service._is_already_responded(page):
        return ("already", None)
    return None
