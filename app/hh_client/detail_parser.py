# app/hh_client/detail_parser.py
import logging
import re
from typing import Any, Dict, List, Optional, Tuple

from playwright.async_api import BrowserContext

from app.hh_client import page_utils
from app.hh_client.interfaces import IVacancyDetailParser

logger = logging.getLogger(__name__)

TITLE_SELECTORS = [
    '[data-qa="vacancy-title"]',
    'h1[data-qa="vacancy-title"]',
    'h1.bloko-header-section-1',
    'h1',
]

ARCHIVE_SELECTORS = [
    '[data-qa="vacancy-title-archived-text"]',
    '[data-qa="vacancy-archive-description"]',
    '[data-qa="vacancy-view-vacancies-from-search"]',
]

# Актуальные Magritte-селекторы + старые fallback-и.
WORK_FORMAT_SELECTORS = [
    '[data-qa="work-formats-text"]',
    '[data-qa="common-employment-text"]',
    '[data-qa="vacancy-hiring-formats"]',
    '[data-qa="vacancy-employment-mode"]',
]

SKILL_ITEM_SELECTORS = [
    '[data-qa="skills-element"]',
]

SKILL_FALLBACK_SELECTORS = [
    '[data-qa="vacancy-skill-list"] [data-qa="bloko-tag__text"]',
    '[data-qa="bloko-tag__text"]',
]

READY_TIMEOUT_SECONDS = 8.0
POLL_INTERVAL_SECONDS = 0.25


def _parse_experience(exp_text: str) -> Optional[Tuple[int, int]]:
    if not exp_text:
        return None
    text = exp_text.lower().strip()
    if "нет опыта" in text or "без опыта" in text:
        return 0, 0
    numbers = re.findall(r'\d+', text)
    if len(numbers) == 2:
        return int(numbers[0]), int(numbers[1])
    elif len(numbers) == 1:
        num = int(numbers[0])
        return num, num
    return None


class HHVacancyDetailParser(IVacancyDetailParser):
    async def _handle_dialogs(self, page):
        await page_utils.handle_dialogs(page)

    async def _dump_page_debug(self, page, url: str):
        m = re.search(r'/vacancy/(\d+)', url)
        vac_id = m.group(1) if m else "unknown"
        await page_utils.dump_page_debug(page, f"detail_fail_{vac_id}", screenshot=False)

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
        _, loc = await page_utils.first_visible_match(page, ARCHIVE_SELECTORS)
        return loc is not None

    async def _collect_skills(self, page) -> List[str]:
        skills: List[str] = []

        def add(text: Optional[str]) -> None:
            cleaned = (text or "").strip()
            if cleaned and cleaned not in skills:
                skills.append(cleaned)

        for selector in SKILL_ITEM_SELECTORS:
            try:
                items = page.locator(selector)
                count = await items.count()
            except Exception:
                continue
            for i in range(count):
                try:
                    add(await items.nth(i).text_content())
                except Exception:
                    continue
            if skills:
                return skills

        for selector in SKILL_FALLBACK_SELECTORS:
            try:
                items = page.locator(selector)
                count = await items.count()
            except Exception:
                continue
            for i in range(count):
                try:
                    add(await items.nth(i).text_content())
                except Exception:
                    continue
            if skills:
                return skills
        return skills

    async def _collect_work_format(self, page) -> Optional[str]:
        parts: List[str] = []
        for selector in WORK_FORMAT_SELECTORS:
            text = await self._first_text(page, selector)
            if text and text not in parts:
                parts.append(text)
        if parts:
            return "; ".join(parts)

        # Старый fallback: ищем подходящий пункт в raw-info.
        try:
            info_items = page.locator('[data-qa="vacancy-view-raw-info__item"]')
            count = await info_items.count()
        except Exception:
            count = 0
        for i in range(count):
            try:
                text = ((await info_items.nth(i).text_content()) or "").strip()
            except Exception:
                continue
            low = text.lower()
            if text and any(
                key in low
                for key in ("удален", "удалён", "гибрид", "офис", "на месте")
            ):
                return text
        return None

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

            async def _ready_check():
                if await self._is_archived(page):
                    return "archived"
                _, title = await page_utils.first_visible_match(page, TITLE_SELECTORS)
                if title is not None:
                    return "title"
                return None

            ready = await page_utils.poll_until(
                _ready_check,
                timeout=READY_TIMEOUT_SECONDS,
                interval=POLL_INTERVAL_SECONDS,
            )

            if ready == "archived":
                logger.info(f"📦 Вакансия в архиве: {url}")
                return details

            if ready is None:
                logger.warning(f"Заголовок не найден на {url} — вероятно архив или регион")
                await self._dump_page_debug(page, url)
                return details

            # Зарплата
            salary_text = await self._first_text(page, '[data-qa="vacancy-salary"]')
            if salary_text:
                details["salary"] = salary_text

            # Опыт
            exp_text = await self._first_text(page, '[data-qa="vacancy-experience"]')
            if exp_text:
                details["experience"] = _parse_experience(exp_text)

            # Формат работы
            details["work_format"] = await self._collect_work_format(page)

            # Навыки
            details["skills"] = await self._collect_skills(page)

            # Описание
            desc_text = await self._first_text(page, '[data-qa="vacancy-description"]')
            if desc_text:
                details["description"] = desc_text

        except Exception as e:
            logger.error(f"Ошибка при парсинге {url}: {e}")
            raise
        finally:
            await page.close()
        return details
