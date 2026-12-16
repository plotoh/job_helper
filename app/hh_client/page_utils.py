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
import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable, Optional

from app.config import settings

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

# Видимые data-qa на странице — главный след при дрейфе селекторов hh.ru.
_VISIBLE_QA_INVENTORY_SCRIPT = """() => {
  const isVisible = (el) => {
    const style = window.getComputedStyle(el);
    if (!style || style.display === 'none' || style.visibility === 'hidden'
        || style.opacity === '0') {
      return false;
    }
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  };
  return Array.from(document.querySelectorAll('[data-qa]'))
    .filter(isVisible)
    .map((el) => ({
      qa: el.getAttribute('data-qa'),
      tag: el.tagName.toLowerCase(),
      text: (el.innerText || el.textContent || '')
        .trim().replace(/\\s+/g, ' ').slice(0, 160),
    }))
    .slice(0, 500);
}"""


# Профиль страницы для разбора поломок (не секреты: только navigator.*).
_NAVIGATOR_INFO_SCRIPT = """() => ({
  userAgent: navigator.userAgent,
  platform: navigator.platform,
  languages: Array.from(navigator.languages || []),
})"""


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
    for sel in (
        'button[data-qa="confirm-phone-region"]',
        'button[data-qa="cookies-policy-agree"]',
    ):
        try:
            loc = await first_visible(page.locator(sel))
            if loc is not None:
                await safe_click(loc, sel, timeout=2000)
        except Exception:
            continue


async def dump_page_debug(page, tag: str, *, screenshot: bool = True) -> Optional[str]:
    """Сохранить HTML, PNG и видимую data-qa карту страницы в LOGS_DIR/debug.

    Возвращает путь к PNG, если скриншот сохранён, иначе None.
    """
    debug_dir = Path(settings.LOGS_DIR) / "debug"
    debug_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    screenshot_path: Optional[str] = None
    saved_something = False

    if screenshot:
        try:
            # НЕ full_page — быстрее и не висит на анимациях
            await page.screenshot(
                path=str(debug_dir / f"{ts}_{tag}.png"),
                full_page=False,
                timeout=5000,
            )
            screenshot_path = str(debug_dir / f"{ts}_{tag}.png")
            saved_something = True
        except Exception as e:
            logger.warning(f"Screenshot не сохранился: {e}")

    try:
        html = await asyncio.wait_for(page.content(), timeout=5.0)
        (debug_dir / f"{ts}_{tag}.html").write_text(html, encoding="utf-8")
        saved_something = True
    except Exception as e:
        logger.warning(f"Не удалось сохранить debug: {e}")

    try:
        qa_items = await asyncio.wait_for(
            page.evaluate(_VISIBLE_QA_INVENTORY_SCRIPT), timeout=5.0
        )
        navigator_info = None
        try:
            raw_info = await asyncio.wait_for(
                page.evaluate(_NAVIGATOR_INFO_SCRIPT), timeout=5.0
            )
            if isinstance(raw_info, dict):
                navigator_info = raw_info
        except Exception as e:
            logger.debug(f"Не удалось снять navigator.*: {e}")
        payload = {
            "url": getattr(page, "url", None),
            "visible_data_qa": qa_items,
            "navigator": navigator_info,
        }
        (debug_dir / f"{ts}_{tag}.qa.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        saved_something = True
    except Exception as e:
        logger.debug(f"Не удалось сохранить data-qa inventory: {e}")

    if saved_something:
        logger.info(f"🖼️ Debug сохранён: {ts}_{tag}")

    return screenshot_path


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
