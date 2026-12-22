# app/hh_client/response_actions.py
"""Действия сценария отклика: клики, ввод письма, прикладывание, отправка."""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from app.config import settings
from app.hh_client import page_utils
from app.hh_client.response_errors import status_from_error_code
from app.hh_client.response_status import ResponseStatus
from app.hh_client.response_timing import (
    ATTACH_FIELD_WAIT_SECONDS,
    ATTACH_OUTCOME_WAIT_SECONDS,
    POLL_INTERVAL_SECONDS,
    SUBMIT_OUTCOME_WAIT_SECONDS,
)
from app.hh_client.selectors.common import OVERLAY_HIDE_SELECTORS
from app.hh_client.selectors.response import (
    OTHER_COUNTRY_CANCEL_SELECTORS,
    OTHER_COUNTRY_CONFIRM_SELECTORS,
    RESUME_NAME_RADIO_SELECTOR,
    RESUME_SELECTOR,
    SUBMIT_POPUP_SELECTORS,
    resume_radio_selector,
)

if TYPE_CHECKING:
    from app.hh_client.hh_response import HHResponseService

logger = logging.getLogger(__name__)


async def close_overlays(page) -> None:
    """Скрывает плавающие оверлеи (виджет чата и т.п.), мешающие кликам."""
    for sel in OVERLAY_HIDE_SELECTORS:
        try:
            loc = await page_utils.first_visible(page.locator(sel))
            if loc is not None:
                await page.evaluate(
                    "sel => document.querySelectorAll(sel).forEach(e => e.style.display='none')",
                    sel,
                )
                logger.debug(f"Скрыли оверлей: {sel}")
        except Exception:
            pass


async def fill_letter_field(letter_field, message: str) -> None:
    try:
        await letter_field.click(timeout=3000)
    except Exception:
        # Иногда поле уже в фокусе/перекрыто анимацией — fill сам сфокусирует.
        pass
    await letter_field.fill(message, timeout=10000)
    logger.info("📨 Письмо вставлено")


async def handle_other_country_modal(
    service: HHResponseService, page
) -> str:
    """'not_found' | 'proceed' | 'skipped'."""
    if not await service._is_other_country_modal(page):
        return 'not_found'

    logger.warning("🌍 Модалка 'другая страна'")
    await service._close_overlays(page)

    if not settings.RESPOND_TO_OTHER_COUNTRY:
        _, cancel_btn = await page_utils.first_visible_match(
            page, OTHER_COUNTRY_CANCEL_SELECTORS
        )
        if cancel_btn is not None:
            await service._safe_click(cancel_btn, "«Отменить» (другая страна)")
        return 'skipped'

    sel, confirm_btn = await page_utils.first_visible_match(
        page, OTHER_COUNTRY_CONFIRM_SELECTORS
    )
    if confirm_btn is None:
        logger.error("❌ Кнопка подтверждения не найдена")
        await service._dump_page_debug(page, "other_country_no_confirm")
        return 'skipped'

    logger.info(f"✅ Кнопка 'Всё равно откликнуться': {sel}")
    ok = await service._safe_click(confirm_btn, "«Всё равно откликнуться»")
    if not ok:
        return 'skipped'

    async def _modal_gone():
        return not await service._is_other_country_modal(page)

    await page_utils.poll_until(_modal_gone, timeout=3.0, interval=0.2)
    return 'proceed'


async def find_submit_button(page, timeout: float = 3.0):
    _, btn = await page_utils.wait_for_visible_match(
        page, SUBMIT_POPUP_SELECTORS, timeout=timeout
    )
    return btn


async def wait_for_attach_outcome(service: HHResponseService, page):
    async def _probe():
        if await service._is_test_modal(page):
            return ResponseStatus.TEST_REQUIRED
        if await service._has_response_without_letter_marker(page):
            # Явное подтверждение, что письмо не приложено: провал attach.
            return ResponseStatus.FAILED
        if await service._has_success_marker(page):
            return ResponseStatus.SUCCESS
        if await service._is_login_required(page):
            return ResponseStatus.AUTH_REQUIRED
        code = await service._get_error_code(page)
        if code:
            return status_from_error_code(code) or ResponseStatus.FAILED
        if await service._has_error_notification(page):
            return ResponseStatus.FAILED
        return None

    return await page_utils.poll_until(
        _probe,
        timeout=ATTACH_OUTCOME_WAIT_SECONDS,
        interval=POLL_INTERVAL_SECONDS,
    )


async def attach_cover_letter(
    service: HHResponseService, page, message: str
) -> ResponseStatus:
    """Приложить письмо к уже отправленному отклику.

    Любой провал прикладывания (кнопка/поле/клик/заполнение/отправка) —
    ошибка, а не WO_SOPROVOD: успех без письма возможен только при явном
    подтверждении hh.ru в основном сценарии отклика.
    """
    attach_btn = await service._find_attach_button(page)
    if attach_btn is None:
        logger.error("❌ Кнопка 'Приложить сопроводительное' не найдена")
        await service._dump_page_debug(page, "attach_no_button")
        return ResponseStatus.FAILED

    await service._close_overlays(page)
    try:
        await attach_btn.scroll_into_view_if_needed(timeout=3000)
    except Exception:
        pass

    logger.info("🖱️ Кликаем 'Приложить сопроводительное письмо'")
    clicked = await service._safe_click(attach_btn, "«Приложить сопроводительное»")
    if not clicked:
        logger.error("❌ Клик по 'Приложить сопроводительное' не удался")
        await service._dump_page_debug(page, "attach_click_failed")
        return ResponseStatus.FAILED

    async def _find_field():
        return await service._locate_letter_field(page)

    letter_field = await page_utils.poll_until(
        _find_field,
        timeout=ATTACH_FIELD_WAIT_SECONDS,
        interval=POLL_INTERVAL_SECONDS,
    )

    if await service._is_test_modal(page):
        return ResponseStatus.TEST_REQUIRED

    if letter_field is None:
        logger.error("❌ Поле письма не появилось после 'Приложить сопроводительное'")
        await service._dump_page_debug(page, "attach_no_field")
        return ResponseStatus.FAILED

    try:
        await service._fill_letter_field(letter_field, message)
    except Exception as e:
        logger.error(f"❌ Не удалось заполнить поле: {e}")
        await service._dump_page_debug(page, "attach_fill_failed")
        return ResponseStatus.FAILED

    submit_button = await service._find_submit_button(page)
    if submit_button is None:
        logger.error("❌ Кнопка отправки письма не найдена")
        await service._dump_page_debug(page, "attach_no_submit_button")
        return ResponseStatus.FAILED

    clicked_submit = await service._safe_click(submit_button, "«Отправить письмо»")
    if not clicked_submit:
        logger.warning("⚠️ Клик по «Отправить письмо» не сработал")
        await service._dump_page_debug(page, "attach_submit_click_failed")
        return ResponseStatus.FAILED

    status = await service._wait_for_attach_outcome(page)
    if status is not None:
        return status

    # Маркера успеха нет — отклик мог уйти, но подтверждения нет.
    logger.warning("⚠️ Письмо отправлено, но маркер успеха не найден")
    await service._dump_page_debug(page, "attach_outcome_unconfirmed")
    return ResponseStatus.UNCONFIRMED


async def select_resume_if_needed(
    service: HHResponseService, page, resume_id: str
) -> bool:
    """Fallback старой формы: выбрать резюме, если селектор виден без поля письма."""
    try:
        selector = await page_utils.first_visible(
            page.locator(RESUME_SELECTOR)
        )
    except Exception:
        selector = None
    if selector is None:
        return False

    radio = page.locator(resume_radio_selector(resume_id))
    chosen = await page_utils.first_visible(radio)
    if chosen is None:
        radio = page.locator(RESUME_NAME_RADIO_SELECTOR)
        chosen = await page_utils.first_visible(radio)
    if chosen is None:
        return False
    await service._safe_click(chosen, "выбор резюме")
    return True


async def wait_for_submit_outcome(service: HHResponseService, page):
    async def _probe():
        if await service._is_test_modal(page):
            return ResponseStatus.TEST_REQUIRED
        if await service._has_response_without_letter_marker(page):
            # Письмо не ушло вместе с откликом: это не success с письмом.
            return ResponseStatus.FAILED
        if await service._has_success_marker(page):
            return ResponseStatus.SUCCESS
        if await service._is_login_required(page):
            return ResponseStatus.AUTH_REQUIRED
        code = await service._get_error_code(page)
        if code:
            return status_from_error_code(code) or ResponseStatus.FAILED
        if await service._has_error_notification(page):
            return ResponseStatus.FAILED
        return None

    return await page_utils.poll_until(
        _probe,
        timeout=SUBMIT_OUTCOME_WAIT_SECONDS,
        interval=POLL_INTERVAL_SECONDS,
    )


async def submit_letter(
    service: HHResponseService, page, letter_field, message: str
) -> ResponseStatus:
    logger.debug("🔬 [diag] заполняем поле письма")
    try:
        await service._fill_letter_field(letter_field, message)
    except Exception as e:
        logger.error(f"❌ Не удалось заполнить поле: {e}")
        return ResponseStatus.FAILED

    submit_button = await service._find_submit_button(page)
    if submit_button is None:
        if await service._has_success_marker(page):
            return ResponseStatus.SUCCESS
        logger.warning("❌ Кнопка отправки не найдена")
        return ResponseStatus.FAILED

    logger.debug("🔬 [diag] клик отправки")
    clicked = await service._safe_click(submit_button, "«Отправить отклик»", timeout=4000)
    if not clicked:
        logger.warning("⚠️ Клик по кнопке отправки не сработал")

    status = await service._wait_for_submit_outcome(page)
    if status is not None:
        return status

    await service._dump_page_debug(page, "unclear_result")
    return ResponseStatus.OUTCOME_UNKNOWN
