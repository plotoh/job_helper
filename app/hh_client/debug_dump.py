# app/hh_client/debug_dump.py
"""Сохранение отладочных артефактов страницы hh.ru: HTML, PNG, QA-инвентарь."""
import asyncio
import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Optional

from app.config import settings

logger = logging.getLogger(__name__)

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
