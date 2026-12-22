# app/hh_client/debug_dump.py
"""Сохранение отладочных артефактов страницы hh.ru: HTML, PNG, QA-инвентарь."""
import asyncio
import json
import logging
from dataclasses import dataclass, field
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




@dataclass
class DebugDumpResult:
    screenshot_path: Optional[str] = None
    artifacts: list[str] = field(default_factory=list)


last_dump_result: DebugDumpResult | None = None


async def dump_page_debug_result(page, tag: str, *, screenshot: bool = True) -> DebugDumpResult:
    """????????? HTML, PNG ? ??????? data-qa ????? ???????? ? LOGS_DIR/debug."""
    global last_dump_result
    debug_dir = Path(settings.LOGS_DIR) / "debug"
    debug_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    result = DebugDumpResult()

    if screenshot:
        try:
            await page.screenshot(
                path=str(debug_dir / f"{ts}_{tag}.png"),
                full_page=False,
                timeout=5000,
            )
            result.screenshot_path = str(debug_dir / f"{ts}_{tag}.png")
            result.artifacts.append(result.screenshot_path)
        except Exception as e:
            logger.warning(f"Screenshot ?? ??????????: {e}")

    try:
        html = await asyncio.wait_for(page.content(), timeout=5.0)
        html_path = str(debug_dir / f"{ts}_{tag}.html")
        (debug_dir / f"{ts}_{tag}.html").write_text(html, encoding="utf-8")
        result.artifacts.append(html_path)
    except Exception as e:
        logger.warning(f"?? ??????? ????????? debug: {e}")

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
            logger.debug(f"?? ??????? ????? navigator.*: {e}")
        payload = {
            "url": getattr(page, "url", None),
            "visible_data_qa": qa_items,
            "navigator": navigator_info,
        }
        qa_path = str(debug_dir / f"{ts}_{tag}.qa.json")
        Path(qa_path).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        result.artifacts.append(qa_path)
    except Exception as e:
        logger.debug(f"?? ??????? ????????? data-qa inventory: {e}")

    if result.artifacts:
        logger.info(f"??? Debug ????????: {ts}_{tag}")
    last_dump_result = result
    return result


async def dump_page_debug(page, tag: str, *, screenshot: bool = True) -> Optional[str]:
    """????????? HTML, PNG ? ??????? data-qa ????? ???????? ? LOGS_DIR/debug.

    ?????????? ???? ? PNG, ???? ???????? ????????, ????? None.
    """
    result = await dump_page_debug_result(page, tag, screenshot=screenshot)
    return result.screenshot_path
