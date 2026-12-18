# app/hh_client/detail_parser.py
import logging
import re
from collections import Counter
from typing import Any, Dict, List, Optional, Tuple

from playwright.async_api import BrowserContext

from app.hh_client import debug_dump, page_utils
from app.hh_client.interfaces import IVacancyDetailParser
from app.hh_client.layout_drift import (
    OPTIONAL_DETAIL_FIELDS,
    LayoutDriftError,
    missing_optional_fields,
)
from app.hh_client.selectors.common import ARCHIVED_SELECTORS
from app.hh_client.selectors.detail import (
    DESCRIPTION_SELECTOR,
    EXPERIENCE_SELECTOR,
    NO_EXPERIENCE_MARKERS,
    PRIMARY_TITLE_SELECTOR,
    SALARY_SELECTOR,
    SKILL_FALLBACK_SELECTORS,
    SKILL_ITEM_SELECTORS,
    TITLE_SELECTORS,
    WORK_FORMAT_FALLBACK_MARKERS,
    WORK_FORMAT_RAW_INFO_SELECTOR,
    WORK_FORMAT_SELECTORS,
)

logger = logging.getLogger(__name__)

READY_TIMEOUT_SECONDS = 8.0
POLL_INTERVAL_SECONDS = 0.25


def _parse_experience(exp_text: str) -> Optional[Tuple[int, int]]:
    if not exp_text:
        return None
    text = exp_text.lower().strip()
    if any(marker in text for marker in NO_EXPERIENCE_MARKERS):
        return 0, 0
    numbers = re.findall(r'\d+', text)
    if len(numbers) == 2:
        return int(numbers[0]), int(numbers[1])
    elif len(numbers) == 1:
        num = int(numbers[0])
        return num, num
    return None


class HHVacancyDetailParser(IVacancyDetailParser):
    def __init__(self) -> None:
        self._missing_field_counts: Counter[str] = Counter()

    @property
    def missing_field_counts(self) -> Dict[str, int]:
        return dict(self._missing_field_counts)

    async def _handle_dialogs(self, page):
        await page_utils.handle_dialogs(page)

    async def _dump_page_debug(self, page, url: str):
        m = re.search(r'/vacancy/(\d+)', url)
        vac_id = m.group(1) if m else "unknown"
        await debug_dump.dump_page_debug(page, f"detail_fail_{vac_id}", screenshot=False)

    async def _first_text(self, page, selector: str) -> Optional[str]:
        try:
            loc = await page_utils.first_visible(page.locator(selector))
            if loc is None:
                return None
            text = await loc.text_content()
        except Exception as e:
            logger.debug(f"Не удалось прочитать {selector}: {e}")
            return None
        if text is None:
            return None
        cleaned = text.strip()
        return cleaned or None

    async def _is_archived(self, page) -> bool:
        _, loc = await page_utils.first_visible_match(page, ARCHIVED_SELECTORS)
        return loc is not None

    async def _collect_skill_texts(self, page, selectors) -> List[str]:
        skills: List[str] = []
        for selector in selectors:
            try:
                items = page.locator(selector)
                count = await items.count()
            except Exception:
                continue
            for i in range(count):
                try:
                    raw_text = await items.nth(i).text_content()
                except Exception:
                    continue
                cleaned = (raw_text or "").strip()
                if cleaned and cleaned not in skills:
                    skills.append(cleaned)
            if skills:
                return skills
        return skills

    async def _collect_skills(self, page) -> List[str]:
        skills = await self._collect_skill_texts(page, SKILL_ITEM_SELECTORS)
        if skills:
            return skills
        return await self._collect_skill_texts(page, SKILL_FALLBACK_SELECTORS)

    async def _collect_work_format_labels(self, page) -> List[str]:
        parts: List[str] = []
        for selector in WORK_FORMAT_SELECTORS:
            text = await self._first_text(page, selector)
            if text and text not in parts:
                parts.append(text)
        return parts

    async def _find_work_format_fallback(self, page) -> Optional[str]:
        # Старый fallback: ищем подходящий пункт в raw-info.
        try:
            info_items = page.locator(WORK_FORMAT_RAW_INFO_SELECTOR)
            count = await info_items.count()
        except Exception:
            count = 0
        for i in range(count):
            try:
                text = ((await info_items.nth(i).text_content()) or "").strip()
            except Exception:
                continue
            low = text.lower()
            if text and any(key in low for key in WORK_FORMAT_FALLBACK_MARKERS):
                return text
        return None

    async def _collect_work_format(self, page) -> Optional[str]:
        parts = await self._collect_work_format_labels(page)
        if parts:
            return "; ".join(parts)
        return await self._find_work_format_fallback(page)

    async def _wait_for_ready(self, page) -> Optional[str]:
        async def _ready_check():
            if await self._is_archived(page):
                return "archived"
            _, title = await page_utils.first_visible_match(page, TITLE_SELECTORS)
            if title is not None:
                return "title"
            return None

        return await page_utils.poll_until(
            _ready_check,
            timeout=READY_TIMEOUT_SECONDS,
            interval=POLL_INTERVAL_SECONDS,
        )

    async def _collect_details(self, page, details: Dict[str, Any]) -> None:
        # Зарплата
        salary_text = await self._first_text(page, SALARY_SELECTOR)
        if salary_text:
            details["salary"] = salary_text

        # Опыт
        exp_text = await self._first_text(page, EXPERIENCE_SELECTOR)
        if exp_text:
            details["experience"] = _parse_experience(exp_text)

        # Формат работы
        details["work_format"] = await self._collect_work_format(page)

        # Навыки
        details["skills"] = await self._collect_skills(page)

        # Описание
        desc_text = await self._first_text(page, DESCRIPTION_SELECTOR)
        if desc_text:
            details["description"] = desc_text

    async def parse(self, url: str, context: BrowserContext) -> Dict[str, Any]:
        details: Dict[str, Any] = {
            "salary": None,
            "experience": None,
            "work_format": None,
            "skills": [],
            "description": None,
        }
        page = await context.new_page()
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=45000)
            await self._handle_dialogs(page)

            ready = await self._wait_for_ready(page)
            if ready == "archived":
                logger.info(f"📦 Вакансия в архиве: {url}")
                return details

            if ready is None:
                logger.warning(
                    "Заголовок и признак архива не найдены на %s — дрейф вёрстки",
                    url,
                )
                await self._dump_page_debug(page, url)
                selector = PRIMARY_TITLE_SELECTOR
                logger.error(
                    "🚨 Дрейф вёрстки: детальная страница %s без заголовка/архива "
                    "(selector=%s)",
                    url,
                    selector,
                )
                raise LayoutDriftError(
                    selector=selector,
                    reason=(
                        f"страница {url}: не найдены заголовок вакансии "
                        "или признак архива"
                    ),
                )

            await self._collect_details(page, details)
            missing = missing_optional_fields(details, OPTIONAL_DETAIL_FIELDS)
            for field in missing:
                self._missing_field_counts[field] += 1
                logger.warning(
                    "⚠️ Дрейф вёрстки: отсутствует необязательное поле %s "
                    "на %s (счётчик=%d)",
                    field,
                    url,
                    self._missing_field_counts[field],
                )
        except LayoutDriftError:
            raise
        except Exception as e:
            logger.error(f"Ошибка при парсинге {url}: {e}")
            raise
        finally:
            await page.close()
        return details
