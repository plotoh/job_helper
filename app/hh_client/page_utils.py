# app/hh_client/page_utils.py
"""Общие примитивы работы с Playwright-страницей для hh_response и detail_parser.

Раньше _handle_dialogs/_dump_page_debug были скопированы в оба сервиса
и успели разойтись (png+html против только html).
"""
import asyncio
import logging
from datetime import datetime
from pathlib import Path
from typing import Optional

from app.config import settings

logger = logging.getLogger(__name__)


async def handle_dialogs(page) -> None:
    """Закрыть типовые диалоги hh.ru (регион, cookies), если появились."""
    try:
        region_confirm = page.locator('button[data-qa="confirm-phone-region"]')
        if await region_confirm.count() > 0:
            await region_confirm.click()
            await asyncio.sleep(1)
        cookie_agree = page.locator('button[data-qa="cookies-policy-agree"]')
        if await cookie_agree.count() > 0:
            await cookie_agree.click()
            await asyncio.sleep(1)
    except Exception:
        pass


async def dump_page_debug(page, tag: str, *, screenshot: bool = True) -> Optional[str]:
    """Сохранить HTML (и опционально PNG) страницы в LOGS_DIR/debug.

    Возвращает путь к PNG, если скриншот сохранён, иначе None.
    """
    debug_dir = Path(settings.LOGS_DIR) / "debug"
    debug_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    screenshot_path: Optional[str] = None

    if screenshot:
        try:
            # НЕ full_page — быстрее и не висит на анимациях
            await page.screenshot(
                path=str(debug_dir / f"{ts}_{tag}.png"),
                full_page=False,
                timeout=5000,
            )
            screenshot_path = str(debug_dir / f"{ts}_{tag}.png")
        except Exception as e:
            logger.warning(f"Screenshot не сохранился: {e}")

    try:
        html = await page.content()
        (debug_dir / f"{ts}_{tag}.html").write_text(html, encoding="utf-8")
        logger.info(f"🖼️ Debug сохранён: {ts}_{tag}")
    except Exception as e:
        logger.warning(f"Не удалось сохранить debug: {e}")

    return screenshot_path


async def safe_click(locator, label: str = "element") -> bool:
    """Пробует 4 стратегии клика. True, если хоть одна сработала."""
    try:
        await locator.click(timeout=5000)
        logger.info(f"✅ Обычный клик по {label}")
        return True
    except Exception as e:
        logger.debug(f"Обычный клик по {label} не сработал: {e}")

    try:
        await locator.click(force=True, timeout=5000)
        logger.warning(f"⚠️ force=True клик по {label}")
        return True
    except Exception as e:
        logger.debug(f"force-клик по {label} не сработал: {e}")

    try:
        await locator.dispatch_event('click')
        logger.warning(f"⚠️ dispatch_event('click') по {label}")
        return True
    except Exception as e:
        logger.debug(f"dispatch_event по {label} не сработал: {e}")

    try:
        await locator.evaluate("el => el.click()")
        logger.warning(f"⚠️ JS .click() по {label}")
        return True
    except Exception as e:
        logger.debug(f"JS .click() по {label} не сработал: {e}")

    return False
