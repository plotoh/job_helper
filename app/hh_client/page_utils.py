# app/hh_client/page_utils.py
"""Общие примитивы работы с Playwright-страницей для hh_response и парсеров.

Раньше _handle_dialogs/_dump_page_debug были скопированы в оба сервиса
и успели разойтись (png+html против только html).

Стандарт выбора селекторов (hh.ru — SPA с Magritte-разметкой):
1. `[data-qa="..."]` — главный и приоритетный якорь hh.ru (стабильнее текста
   и классов). При поломке селектора сначала смотреть `*.qa.json` из
   последнего dump_page_debug, а не гадать.
2. role/text (`get_by_role` / `get_by_text`) — смысловой fallback, только если
   подходящего data-qa нет; текст может меняться локализацией/вёрсткой.
3. CSS — структурные/атрибутные связи вокруг data-qa.
4. XPath — последний fallback.

Shadow DOM: Playwright автоматически проходит открытые shadow roots.
Если hh.ru начнёт использовать closed shadow roots для кнопок отклика —
это блокер (обход потребует инъекции); проверяем closed shadow DOM при
следующей поломке селектора.
"""
import asyncio
import logging
from typing import Any, Awaitable, Callable, Iterable

# Реэкспорт сохранён для совместимости: тесты патчат page_utils.settings
# и вызывают page_utils.dump_page_debug.
from app.config import settings as settings
from app.hh_client.debug_dump import dump_page_debug as dump_page_debug
from app.hh_client.selectors.common import DIALOG_DISMISS_SELECTORS

logger = logging.getLogger(__name__)

DEFAULT_CLICK_TIMEOUT_MS = 3000
JS_ACTION_TIMEOUT_SECONDS = 2.0
POLL_INTERVAL_SECONDS = 0.25

_DEAD_PAGE_MARKERS = (
    "target closed",
    "target crashed",
    "page closed",
    "page has been closed",
    "browser has been closed",
    "context or browser has been closed",
    "has been closed",
)

def is_dead_page_error(error: BaseException) -> bool:
    """True для закрытой/упавшей страницы или браузера — дальше пробовать бессмысленно."""
    text = str(error).lower()
    return any(marker in text for marker in _DEAD_PAGE_MARKERS)


async def first_visible(locator, *, max_check: int = 10):
    """Вернуть первый видимый элемент локатора или None.

    hh.ru часто держит несколько совпадений (desktop/mobile/скрытые шаблоны),
    поэтому проверяем не только `.first`. Для count == 1 используем `.first`,
    чтобы сохранять совместимость с простыми моками в тестах.
    """
    try:
        count = await locator.count()
    except Exception:
        return None
    if count <= 0:
        return None
    if count == 1:
        try:
            if await locator.first.is_visible():
                return locator.first
        except Exception:
            return None
        return None
    for i in range(min(count, max_check)):
        try:
            item = locator.nth(i)
            if await item.is_visible():
                return item
        except Exception:
            continue
    return None


async def first_visible_match(page, selectors: Iterable[str]):
    """Первый видимый элемент по списку CSS-селекторов: (selector, locator)."""
    for sel in selectors:
        try:
            loc = await first_visible(page.locator(sel))
        except Exception:
            continue
        if loc is not None:
            return sel, loc
    return None, None


async def wait_for_visible_match(
        page,
        selectors: Iterable[str],
        timeout: float = 5.0,
        interval: float = POLL_INTERVAL_SECONDS,
):
    """Ждать появления любого видимого элемента из selectors."""
    selector_list = list(selectors)

    async def _check():
        sel, loc = await first_visible_match(page, selector_list)
        if loc is not None:
            return sel, loc
        return None

    return await poll_until(_check, timeout=timeout, interval=interval) or (None, None)


async def poll_until(
        check: Callable[[], Awaitable[Any]],
        timeout: float,
        interval: float = POLL_INTERVAL_SECONDS,
) -> Any:
    """Опрашивать check до truthy-результата, ограничивая и время, и число попыток.

    Ограничение по попыткам важно, когда в тестах asyncio.sleep замокан:
    иначе цикл крутился бы до реального дедлайна.
    """
    loop = asyncio.get_running_loop()
    timeout = max(0.0, timeout)
    interval = max(0.01, interval)
    deadline = loop.time() + timeout
    max_attempts = max(1, int(timeout / interval) + 1)
    for attempt in range(max_attempts):
        result = await check()
        if result:
            return result
        if attempt == max_attempts - 1 or loop.time() >= deadline:
            return None
        await asyncio.sleep(interval)
    return None


async def handle_dialogs(page) -> None:
    """Закрыть типовые диалоги hh.ru (регион, cookies), если они видимы."""
    for sel in DIALOG_DISMISS_SELECTORS:
        try:
            loc = await first_visible(page.locator(sel))
            if loc is not None:
                await safe_click(loc, sel, timeout=2000)
        except Exception:
            continue


async def safe_click(
        locator,
        label: str = "element",
        timeout: int = DEFAULT_CLICK_TIMEOUT_MS,
) -> bool:
    """Ограниченный по времени клик: обычный → JS .click() → dispatch_event.

    force=True намеренно не используется: если клик перехватывает modal-overlay,
    force-клик бьёт по оверлею, а не по кнопке. JS .click() вызывает обработчик
    самой кнопки в обход перекрытия. Упавшая/закрытая страница сразу даёт False,
    чтобы не тратить оставшиеся таймауты.
    """
    timeout_ms = max(500, int(timeout))
    hard_timeout = timeout_ms / 1000.0 + 1.0

    try:
        await asyncio.wait_for(
            locator.click(timeout=timeout_ms), timeout=hard_timeout
        )
        logger.info(f"✅ Обычный клик по {label}")
        return True
    except Exception as e:
        if is_dead_page_error(e):
            logger.warning(f"⚠️ Страница недоступна при клике по {label}: {e}")
            return False
        logger.debug(f"Обычный клик по {label} не сработал: {e}")

    try:
        await asyncio.wait_for(
            locator.evaluate("(el) => el.click()"),
            timeout=JS_ACTION_TIMEOUT_SECONDS,
        )
        logger.warning(f"⚠️ JS .click() по {label}")
        return True
    except Exception as e:
        if is_dead_page_error(e):
            logger.warning(f"⚠️ Страница недоступна при JS-клике по {label}: {e}")
            return False
        logger.debug(f"JS .click() по {label} не сработал: {e}")

    try:
        await asyncio.wait_for(
            locator.dispatch_event("click"),
            timeout=JS_ACTION_TIMEOUT_SECONDS,
        )
        logger.warning(f"⚠️ dispatch_event('click') по {label}")
        return True
    except Exception as e:
        if is_dead_page_error(e):
            logger.warning(
                f"⚠️ Страница недоступна при dispatch_event по {label}: {e}"
            )
            return False
        logger.debug(f"dispatch_event по {label} не сработал: {e}")

    return False
