# app/hh_client/list_parser.py
import logging

from app.hh_client import debug_dump, page_utils
from app.hh_client.interfaces import IVacancyListParser
from app.hh_client.layout_drift import LayoutDriftError
from app.hh_client.selectors.list import (
    BLOCKED_SELECTORS,
    BLOCKED_TITLE_MARKERS,
    CARD_FALLBACK_LINK_SELECTOR,
    CARD_SELECTOR,
    CARD_TITLE_LINK_SELECTOR,
    CARD_TITLE_TEXT_SELECTORS,
    EMPTY_RESULTS_SELECTOR,
)

logger = logging.getLogger(__name__)

LIST_READY_TIMEOUT_SECONDS = 15.0
POLL_INTERVAL_SECONDS = 0.25


class ParsingBlockedError(RuntimeError):
    """hh.ru показал captcha или ответил HTTP 429/403 — нужен cooldown."""

    def __init__(self, kind: str, reason: str):
        self.kind = kind
        self.reason = reason
        super().__init__(f"hh.ru search blocked ({kind}): {reason}")


def _build_page_url(url: str, page: int, order_by_publication: bool) -> str:
    params = [url if "?" in url else url + "?"]
    params.append(f"page={page}")
    if order_by_publication:
        params.append("order_by=publication_time")
    return "&".join(params)


def _raise_if_blocked_response(response, page: int) -> None:
    status = getattr(response, "status", None)
    if status == 429:
        logger.error(f"⛔ hh.ru вернул HTTP 429 на странице поиска {page}")
        raise ParsingBlockedError("rate_limit", "HTTP 429")
    if status == 403:
        logger.error(f"⛔ hh.ru вернул HTTP 403 на странице поиска {page}")
        raise ParsingBlockedError("access_denied", "HTTP 403")


async def _dump_unknown_list_state(page_obj, page: int) -> None:
    try:
        await debug_dump.dump_page_debug(
            page_obj, f"list_unknown_p{page}", screenshot=False
        )
    except Exception:
        pass


class HHVacancyListParser(IVacancyListParser):
    async def _detect_blocked(self, page_obj):
        for sel in BLOCKED_SELECTORS:
            try:
                loc = await page_utils.first_visible(page_obj.locator(sel))
            except Exception:
                loc = None
            if loc is not None:
                return sel
        try:
            title = (await page_obj.title()) or ""
        except Exception:
            title = ""
        low_title = title.lower()
        if any(marker in low_title for marker in BLOCKED_TITLE_MARKERS):
            return f"title={title[:80]!r}"
        return None

    async def _wait_for_list_state(self, page_obj):
        async def _check():
            blocked = await self._detect_blocked(page_obj)
            if blocked:
                return ("blocked", blocked)
            try:
                card = await page_utils.first_visible(page_obj.locator(CARD_SELECTOR))
            except Exception:
                card = None
            if card is not None:
                return ("cards", None)
            try:
                empty = await page_utils.first_visible(
                    page_obj.locator(EMPTY_RESULTS_SELECTOR)
                )
            except Exception:
                empty = None
            if empty is not None:
                return ("empty", None)
            return None

        return await page_utils.poll_until(
            _check,
            timeout=LIST_READY_TIMEOUT_SECONDS,
            interval=POLL_INTERVAL_SECONDS,
        )

    @staticmethod
    def _extract_vacancy_id(link: str | None) -> str | None:
        if not link or "/vacancy/" not in link:
            return None
        vacancy_id = link.split("/vacancy/")[-1].split("?")[0].split("#")[0]
        return vacancy_id or None

    @staticmethod
    def _normalize_link(link: str) -> str:
        if link.startswith("/"):
            return "https://hh.ru" + link
        if link.startswith("//"):
            return "https:" + link
        return link

    async def _read_card_link(self, card):
        link = None
        try:
            link_locator = card.locator(CARD_TITLE_LINK_SELECTOR).first
            if await link_locator.count() > 0:
                link = await link_locator.get_attribute("href")
        except Exception:
            link = None
        if not link:
            try:
                fallback_link = card.locator(CARD_FALLBACK_LINK_SELECTOR).first
                if await fallback_link.count() > 0:
                    link = await fallback_link.get_attribute("href")
            except Exception:
                link = None
        return link

    async def _read_card_title(self, card):
        title = None
        for sel in CARD_TITLE_TEXT_SELECTORS:
            try:
                title_locator = card.locator(sel).first
                if await title_locator.count() > 0:
                    title = await title_locator.text_content()
            except Exception:
                title = None
            if title and title.strip():
                break
        return title

    async def _read_card(self, card):
        link = await self._read_card_link(card)
        if not link:
            return None

        link = self._normalize_link(link)
        vacancy_id = self._extract_vacancy_id(link)
        if not vacancy_id:
            return None

        title = await self._read_card_title(card)
        return {
            "id": vacancy_id,
            "title": (title or "").strip() or "Без названия",
            "url": link,
        }

    async def _collect_cards(self, page_obj, page: int):
        vacancies = []
        cards = page_obj.locator(CARD_SELECTOR)
        count = await cards.count()
        logger.info(f"Найдено вакансий на странице {page}: {count}")
        for i in range(count):
            try:
                vacancy = await self._read_card(cards.nth(i))
            except Exception as e:
                logger.debug(f"Не удалось разобрать карточку {i}: {e}")
                continue
            if vacancy is not None:
                vacancies.append(vacancy)
        return vacancies

    async def fetch_ids(self, url: str, page: int, context, order_by_publication: bool = False):
        page_url = _build_page_url(url, page, order_by_publication)
        logger.info(f"Переход на страницу поиска: {page_url}")
        page_obj = await context.new_page()
        try:
            response = await page_obj.goto(
                page_url, wait_until="domcontentloaded", timeout=30000
            )
            _raise_if_blocked_response(response, page)

            state = await self._wait_for_list_state(page_obj)
            if state is None:
                logger.warning(
                    "Страница поиска %s: не дождались карточек или блока "
                    "пустого поиска — состояние не распознано",
                    page,
                )
                await _dump_unknown_list_state(page_obj, page)
                logger.error(
                    "🚨 Дрейф вёрстки: неизвестное состояние списка на странице %s "
                    "(нет карточек, пустого блока и captcha)",
                    page,
                )
                raise LayoutDriftError(
                    selector=CARD_SELECTOR,
                    reason=(
                        f"страница поиска {page}: не найдены карточки, "
                        "блок пустого результата или captcha"
                    ),
                )
            if state[0] == "blocked":
                logger.error(
                    f"⛔ hh.ru показал блокировку/captcha на странице поиска: {state[1]}"
                )
                raise ParsingBlockedError("captcha", str(state[1]))
            if state[0] == "empty":
                logger.info(f"Страница поиска {page} пуста: вакансий не найдено")
                return []

            vacancies = await self._collect_cards(page_obj, page)
            if not vacancies:
                logger.warning(
                    "Страница поиска %s: карточки найдены, но ни одна не разобрана "
                    "(ссылки/идентификаторы не извлечены)",
                    page,
                )
                await _dump_unknown_list_state(page_obj, page)
                logger.error(
                    "🚨 Дрейф вёрстки: карточки на странице %s есть, "
                    "но ни одна не разобрана",
                    page,
                )
                raise LayoutDriftError(
                    selector=CARD_TITLE_LINK_SELECTOR,
                    reason=(
                        f"страница поиска {page}: карточки найдены, "
                        "но ссылки/идентификаторы вакансий не извлечены"
                    ),
                )
            return vacancies
        finally:
            await page_obj.close()
