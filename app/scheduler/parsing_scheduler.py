import asyncio
import logging
import random
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from pathlib import Path

from playwright.async_api import BrowserContext
from sqlalchemy import and_, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.config import settings
from app.db import (
    AsyncSessionLocal,
    FilteredOutVacancy,
    ParsingLog,
    ParsingProgressRepository,
    VacancyRepository,
)
from app.db.repositories.search_filter_repo import SearchFilterRepository
from app.db.repositories.selector_breaker_repo import SelectorBreakerRepository
from app.hh_client.detail_parser import HHVacancyDetailParser
from app.hh_client.error_types import ResponseErrorType
from app.hh_client.layout_drift import LayoutDriftError
from app.hh_client.list_parser import HHVacancyListParser, ParsingBlockedError
from app.hh_client.vacancy_filter import VacancyFilter
from app.scoring.scorer import VacancyScorer
from app.utils.async_sleep import interruptible_sleep
from app.utils.time_utils import (
    MSK_TZ,
    as_utc_naive,
    msk_day_start_utc_naive,
    msk_now,
    utc_now_naive,
)

logger = logging.getLogger(__name__)

PARSING_WINDOWS = [
    (9, 0, 10, 0),
    (12, 30, 13, 00),
    (13, 0, 14, 0),
    (15, 0, 16, 0),
    (21, 0, 23, 0),
]


@dataclass
class _ParseDetailsResult:
    successful: list[dict] = field(default_factory=list)
    drift_errors: list[LayoutDriftError] = field(default_factory=list)
    errors: list[Exception] = field(default_factory=list)


class ParsingScheduler:
    def __init__(self, browser_context: BrowserContext, cookie_file: Path | str | None = None):
        self.context = browser_context
        self.cookie_file = Path(cookie_file) if cookie_file else None
        self.list_parser = HHVacancyListParser()
        self.detail_parser = HHVacancyDetailParser()
        self.filter_service = VacancyFilter()
        self.stop_event = asyncio.Event()
        self.scorer = VacancyScorer()
        # Captcha/429: cooldown с экспоненциальным ростом, сбрасывается успехом.
        self._block_cooldown_until: datetime | None = None
        self._block_streak = 0

    def _cooldown_active(self) -> bool:
        return (
            self._block_cooldown_until is not None
            and utc_now_naive() < self._block_cooldown_until
        )

    def _enter_block_cooldown(self, kind: str) -> int:
        self._block_streak += 1
        base = max(1, int(settings.PARSING_BLOCK_BASE_COOLDOWN_SECONDS))
        cap = max(base, int(settings.PARSING_BLOCK_MAX_COOLDOWN_SECONDS))
        delay = min(base * (2 ** (self._block_streak - 1)), cap)
        self._block_cooldown_until = utc_now_naive() + timedelta(seconds=delay)
        logger.error(
            "⛔ Парсинг заблокирован (%s): cooldown %s сек (серия %s), до %s UTC",
            kind, delay, self._block_streak, self._block_cooldown_until,
        )
        return delay

    def _reset_block_cooldown(self) -> None:
        self._block_streak = 0
        self._block_cooldown_until = None

    async def _parsing_breaker_open(self) -> bool:
        async with AsyncSessionLocal() as session:
            return await SelectorBreakerRepository(session).is_open("parsing")

    async def _record_parsing_drift_breaker(
        self,
        *,
        selector: str,
        reason: str,
        immediate: bool = False,
    ) -> None:
        async with AsyncSessionLocal() as session:
            repo = SelectorBreakerRepository(session)
            opened = await repo.record_drift(
                "parsing",
                selector,
                reason,
                immediate=immediate,
            )
            if opened:
                logger.error(
                    "🚨 Предохранитель парсинга открыт: selector=%s reason=%s",
                    selector,
                    reason,
                )

    async def _get_active_search_url(self) -> str:
        """URL активного фильтра, иначе из .env."""
        try:
            async with AsyncSessionLocal() as session:
                active = await SearchFilterRepository(session).get_active()
                if active:
                    return str(active.url)
        except Exception as e:
            logger.warning(f"Не удалось получить активный фильтр: {e}")
        return settings.HH_SEARCH_URL

    # ---------- Общий пайплайн страницы ----------
    # list → categorize → save rejected → detail+score → save → progress.
    # Используется и окнами по расписанию (_run_parsing), и force_parse;
    # различия между ними — только параметры вызовов (логирование категорий,
    # сохранение rejected, запись в parsing_log).

    def _categorize(
        self, vacancies_list: list, *, log_counts: bool = False, page: int | None = None
    ) -> list:
        all_vacancies = []
        for vac in vacancies_list:
            category = self.filter_service.categorize(vac['title'])
            vac['category'] = category
            all_vacancies.append(vac)
        if log_counts:
            counts = {
                level: sum(1 for v in all_vacancies if v['category'] == level)
                for level in ('regular', 'junior', 'senior', 'reject')
            }
            logger.info(
                f"Page {page}: regular={counts['regular']}, junior={counts['junior']}, "
                f"senior={counts['senior']}, rejected={counts['reject']}"
            )
        return all_vacancies

    async def _save_rejected(self, rejected: list) -> None:
        if not rejected:
            return
        async with AsyncSessionLocal() as session:
            for vac in rejected:
                stmt = pg_insert(FilteredOutVacancy).values(
                    hh_id=vac['id'],
                    title=vac['title'],
                    url=vac['url'],
                    filter_reason='filtered out by criteria'
                ).on_conflict_do_nothing(index_elements=['hh_id'])
                await session.execute(stmt)
            await session.commit()
        log_dir = (
            Path(settings.REJECTED_LOGS_DIR)
            if settings.REJECTED_LOGS_DIR
            else Path(settings.LOGS_DIR) / "rejected"
        )
        log_dir.mkdir(parents=True, exist_ok=True)
        today_str = msk_now().strftime("%Y-%m-%d")
        log_file = log_dir / f"rejected_{today_str}.txt"
        with open(log_file, "a", encoding="utf-8") as f:
            for vac in rejected:
                f.write(f"{vac['title']} | {vac['url']}\n")
        logger.info(f"Appended {len(rejected)} rejected vacancies to {log_file}")

    async def _parse_details(self, to_parse: list) -> _ParseDetailsResult:
        semaphore = asyncio.Semaphore(settings.MAX_CONCURRENT)

        async def parse_one(vac):
            async with semaphore:
                logger.debug(f"🔍 Парсинг вакансии {vac['id']} - {vac['title']}")
                try:
                    details = await self.detail_parser.parse(vac['url'], self.context)
                    vacancy_data = {**vac, **details}
                    # Вычисляем скор
                    vacancy_data['score'] = self.scorer.compute(vacancy_data)
                    # Устанавливаем уровень (из категории)
                    vacancy_data['level'] = vac['category']
                    logger.debug(
                        f"Vacancy {vac['id']} (\"{vac['title']}\") "
                        f"score: {vacancy_data['score']}, level: {vacancy_data['level']}"
                    )
                    return vacancy_data, None
                except LayoutDriftError as e:
                    logger.error(
                        "🚨 Дрейф вёрстки при парсинге %s (%s): %s",
                        vac['id'],
                        vac['url'],
                        e,
                        exc_info=True,
                    )
                    return None, e
                except Exception as e:
                    logger.error(f"❌ Ошибка парсинга {vac['id']}: {e}", exc_info=True)
                    return None, e

        results = await asyncio.gather(*[parse_one(v) for v in to_parse])
        outcome = _ParseDetailsResult()
        for payload, error in results:
            if error is None:
                outcome.successful.append(payload)
            elif isinstance(error, LayoutDriftError):
                outcome.drift_errors.append(error)
            else:
                outcome.errors.append(error)
        if not outcome.successful and (outcome.drift_errors or outcome.errors):
            # Все вакансии страницы упали: пробрасываем ошибку, чтобы окно
            # стало failed, а прогресс страницы не сдвинулся.
            if outcome.drift_errors:
                raise outcome.drift_errors[0]
            raise outcome.errors[0]
        return outcome

    async def _save_vacancies(self, successful: list) -> int:
        saved_this_page = 0
        async with AsyncSessionLocal() as session:
            repo = VacancyRepository(session)
            for vac in successful:
                inserted = await repo.save_if_not_exists(vac, commit=False)
                if inserted:
                    saved_this_page += 1
            await session.commit()
        return saved_this_page

    async def _update_progress(self, search_url: str, page: int) -> None:
        async with AsyncSessionLocal() as session:
            await ParsingProgressRepository(session).update_last_page(search_url, page)

    async def _record_parsing_failure(
        self,
        *,
        window_index: int | None,
        started_at: datetime,
        error: str,
        error_type: str | None,
        selector: str | None = None,
        vacancies_found: int = 0,
    ) -> None:
        """Записать отдельный failed-исход (force_parse: window_index=None)."""
        async with AsyncSessionLocal() as session:
            session.add(
                ParsingLog(
                    window_index=window_index,
                    started_at=started_at,
                    finished_at=utc_now_naive(),
                    status="failed",
                    error=error,
                    error_type=error_type,
                    selector=selector,
                    vacancies_found=vacancies_found,
                )
            )
            await session.commit()

    async def _record_drift_events(
        self,
        *,
        window_index: int | None,
        started_at: datetime,
        errors: list[LayoutDriftError],
    ) -> None:
        """Зафиксировать дрейф отдельных вакансий даже на частично успешной странице."""
        if not errors:
            return
        async with AsyncSessionLocal() as session:
            session.add_all([
                ParsingLog(
                    window_index=window_index,
                    started_at=started_at,
                    finished_at=utc_now_naive(),
                    status="failed",
                    error=str(e),
                    error_type=e.error_type,
                    selector=e.selector,
                    vacancies_found=0,
                )
                for e in errors
            ])
            await session.commit()
        for e in errors:
            await self._record_parsing_drift_breaker(
                selector=e.selector or "unknown",
                reason=f"layout_drift: {e}",
                immediate=False,
            )

    def _log_missing_optional_fields_summary(self, scope: str) -> None:
        counts = getattr(self.detail_parser, "missing_field_counts", None)
        if isinstance(counts, dict) and counts:
            logger.warning(
                "%s: счётчик отсутствующих необязательных полей (за процесс): %s",
                scope,
                counts,
            )

    async def _mark_parsing_failed(
        self,
        log_id: int,
        *,
        error: str,
        error_type: str | None = None,
        selector: str | None = None,
        vacancies_found: int | None = None,
    ) -> None:
        async with AsyncSessionLocal() as session:
            stmt = select(ParsingLog).where(ParsingLog.id == log_id)
            result = await session.execute(stmt)
            log_entry_db = result.scalar_one()
            log_entry_db.finished_at = utc_now_naive()
            log_entry_db.status = 'failed'
            log_entry_db.error = error
            log_entry_db.error_type = error_type
            log_entry_db.selector = selector
            if vacancies_found is not None:
                log_entry_db.vacancies_found = vacancies_found
            await session.commit()

    async def _mark_parsing_success(self, log_id: int, total_saved: int) -> None:
        async with AsyncSessionLocal() as session:
            stmt = select(ParsingLog).where(ParsingLog.id == log_id)
            result = await session.execute(stmt)
            log_entry_db = result.scalar_one()
            log_entry_db.finished_at = utc_now_naive()
            log_entry_db.vacancies_found = total_saved
            log_entry_db.status = 'success'
            await session.commit()

    @staticmethod
    def _seconds_until_next_check(now: datetime) -> float:
        """Секунды от `now` до завтрашних 00:05 МСК (пересчитывать при каждом вызове)."""
        tomorrow = now.date() + timedelta(days=1)
        next_check = datetime.combine(tomorrow, time(0, 5)).replace(tzinfo=MSK_TZ)
        return (next_check - now).total_seconds()

    async def _interruptible_sleep(self, seconds: float):
        """Спит с проверкой stop_event каждые 10 секунд."""
        await interruptible_sleep(seconds, self.stop_event)

    async def force_parse(self, pages: int = 3):
        """
        Принудительный парсинг вне расписания: без лога окна, но сбои
        фиксируются в ParsingLog (window_index=None) для метрик/алертов.
        """
        logger.info(f"🚀 Принудительный парсинг {pages} страниц")
        if self._cooldown_active():
            logger.warning(
                "⛔ Принудительный парсинг пропущен: cooldown до %s UTC",
                self._block_cooldown_until,
            )
            return
        if await self._parsing_breaker_open():
            logger.error("⛔ Принудительный парсинг пропущен: открыт предохранитель парсинга")
            return
        started_at = utc_now_naive()
        total_saved = 0
        try:
            search_url = await self._get_active_search_url()
            logger.info(f"Force parse will use URL: {search_url}")
            async with AsyncSessionLocal() as session:
                progress_repo = ParsingProgressRepository(session)
                progress = await progress_repo.get_or_create(search_url)
                start_page = progress.last_page + 1  # начинаем со следующей страницы за последней сохранённой

            for i in range(pages):
                page = start_page + i
                logger.info(f"Принудительный парсинг страницы {page}")
                vacancies_list = await self.list_parser.fetch_ids(search_url, page, self.context)
                if not vacancies_list:
                    logger.info(f"Нет вакансий на странице {page}, остановка")
                    break

                # Общий пайплайн страницы, но без сохранения rejected.
                all_vacancies = self._categorize(vacancies_list)
                to_parse = [v for v in all_vacancies if v['category'] != 'reject']
                if not to_parse:
                    continue

                outcome = await self._parse_details(to_parse)
                await self._record_drift_events(
                    window_index=None,
                    started_at=started_at,
                    errors=outcome.drift_errors,
                )
                saved_this_page = await self._save_vacancies(outcome.successful)
                await self._update_progress(search_url, page)
                total_saved += saved_this_page
                logger.info(f"Принудительно: страница {page} сохранено {saved_this_page} вакансий")

            self._reset_block_cooldown()
            from app.db.repositories.selector_breaker_repo import clear_consecutive_drifts

            clear_consecutive_drifts("parsing")
            logger.info(f"✅ Принудительный парсинг завершён, сохранено {total_saved} вакансий")
        except LayoutDriftError as e:
            logger.error(
                "🚨 ALERT дрейф вёрстки: принудительный парсинг остановлен: %s "
                "(selector=%s)",
                e,
                e.selector,
            )
            await self._record_parsing_failure(
                window_index=None,
                started_at=started_at,
                error=str(e),
                error_type=e.error_type,
                selector=e.selector,
                vacancies_found=total_saved,
            )
            await self._record_parsing_drift_breaker(
                selector=e.selector or "unknown",
                reason=f"layout_drift: {e}",
                immediate=True,
            )
        except ParsingBlockedError as e:
            logger.error(f"⛔ Принудительный парсинг остановлен: {e}")
            self._enter_block_cooldown(e.kind)
            await self._record_parsing_failure(
                window_index=None,
                started_at=started_at,
                error=str(e),
                error_type=e.kind,
                vacancies_found=total_saved,
            )
        except Exception as e:
            logger.exception(f"Ошибка при принудительном парсинге: {e}")
            await self._record_parsing_failure(
                window_index=None,
                started_at=started_at,
                error=str(e),
                error_type="exception",
                vacancies_found=total_saved,
            )
            await self._record_parsing_drift_breaker(
                selector="vacancy_page_all_failed",
                reason=f"all_vacancies_failed: {e}",
                immediate=True,
            )
        finally:
            self._log_missing_optional_fields_summary("Force parse")

    async def run(self):
        try:
            while not self.stop_event.is_set():
                for idx, (sh, sm, eh, em) in enumerate(PARSING_WINDOWS):
                    # now пересчитываем на каждое окно: после сна или
                    # парсинга значение начала цикла устаревает.
                    now = msk_now()
                    window_start = time(sh, sm)
                    window_end = time(eh, em)
                    if now.time() > window_end:
                        continue

                    async with AsyncSessionLocal() as session:
                        stmt = select(ParsingLog).where(
                            and_(
                                ParsingLog.window_index == idx,
                                ParsingLog.started_at >= msk_day_start_utc_naive(now.date())
                            )
                        ).order_by(ParsingLog.started_at.desc())
                        # TODO: при масштабировании использовать with_for_update(skip_locked=True)
                        result = await session.execute(stmt)
                        existing = result.scalars().first()

                        if existing:
                            started_ago = (
                                utc_now_naive() - as_utc_naive(existing.started_at)
                            ).total_seconds()
                            if existing.status == 'started' and started_ago > 1800:
                                logger.warning(f"Window {idx} stuck as 'started' for >30min, removing and re-running")
                                await session.delete(existing)
                                await session.commit()
                            else:
                                logger.info(f"Window {idx} already has a log entry today ({existing.status}), skipping")
                                continue

                    start_dt = datetime.combine(now.date(), window_start).replace(tzinfo=MSK_TZ)
                    end_dt = datetime.combine(now.date(), window_end).replace(tzinfo=MSK_TZ)

                    if now < start_dt:
                        max_delay = (end_dt - start_dt).total_seconds()
                        delay = random.uniform(0, max_delay)
                        run_at = start_dt + timedelta(seconds=delay)
                    else:
                        if (end_dt - now).total_seconds() < 300:
                            logger.info(f"Window {idx} ends soon (<5 min), skipping")
                            continue
                        max_delay = (end_dt - now).total_seconds() - 300
                        delay = random.uniform(0, max_delay)
                        run_at = now + timedelta(seconds=delay)

                    wait_seconds = (run_at - now).total_seconds()
                    if wait_seconds > 0:
                        logger.info(f"Parsing window {idx} scheduled at {run_at}")
                        await self._interruptible_sleep(wait_seconds)

                    await self._run_parsing(idx)

                # Пересчитываем «сейчас» после окон, иначе сон до завтра
                # завышается на длительность уже прошедшего парсинга.
                now = msk_now()
                sleep_seconds = self._seconds_until_next_check(now)
                if sleep_seconds > 0:
                    logger.info(
                        f"Parsing scheduler: next check in {sleep_seconds / 3600:.1f} h"
                    )
                    await self._interruptible_sleep(sleep_seconds)
        except asyncio.CancelledError:
            logger.info("Parsing scheduler cancelled")
            raise

    async def _run_parsing(self, window_idx: int):
        if self._cooldown_active():
            logger.info(
                "Парсинг окна %s пропущен: cooldown после captcha/429 до %s UTC",
                window_idx, self._block_cooldown_until,
            )
            return
        if await self._parsing_breaker_open():
            logger.error(
                "⛔ Парсинг окна %s пропущен: открыт предохранитель парсинга",
                window_idx,
            )
            return
        logger.info(f"Starting parsing for window {window_idx}")
        start_time = msk_now()
        start_time_naive = utc_now_naive()

        # Проверка дневного лимита
        today_start = msk_day_start_utc_naive(start_time.date())
        async with AsyncSessionLocal() as session:
            total_today = await session.execute(
                select(func.sum(ParsingLog.vacancies_found))
                .where(ParsingLog.started_at >= today_start)
            )
            total = total_today.scalar() or 0
            if total >= settings.DAILY_PARSING_LIMIT:
                logger.info(f"Daily parsing limit reached ({total} >= {settings.DAILY_PARSING_LIMIT}), skipping window")
                return

        # Создаём лог-запись
        async with AsyncSessionLocal() as session:
            log_entry = ParsingLog(
                window_index=window_idx,
                started_at=start_time_naive,
                status='started'
            )
            session.add(log_entry)
            await session.commit()
            await session.refresh(log_entry)
            log_id = log_entry.id

        total_saved = 0
        pages_processed = 0
        try:
            search_url = await self._get_active_search_url()
            logger.info(f"Parsing will use URL: {search_url}")

            async with AsyncSessionLocal() as session:
                progress_repo = ParsingProgressRepository(session)
                progress = await progress_repo.get_or_create(search_url)

            pages_to_do = settings.PAGES_PER_WINDOW

            for i in range(1, pages_to_do + 1):
                if total_saved >= settings.DAILY_PARSING_LIMIT:
                    logger.info("Daily limit reached, stopping further pages.")
                    break

                next_page = progress.last_page + i
                logger.info(f"Parsing page {next_page} for window {window_idx}")

                vacancies_list = await self.list_parser.fetch_ids(
                    search_url, next_page, self.context,
                    order_by_publication=True,
                )

                if not vacancies_list:
                    logger.info(f"No vacancies found on page {next_page}, stopping further pages.")
                    break

                # Категоризируем все вакансии (regular/junior/senior/reject)
                all_vacancies = self._categorize(
                    vacancies_list, log_counts=True, page=next_page
                )

                # Сохраняем rejected отдельно (в таблицу и файл)
                rejected = [v for v in all_vacancies if v['category'] == 'reject']
                await self._save_rejected(rejected)

                # Оставляем только те, что не rejected (regular, junior, senior).
                # NB: если страница целиком rejected, прогресс по ней не двигаем —
                # поведение сохранено как в legacy-логике.
                to_parse = [v for v in all_vacancies if v['category'] != 'reject']
                if not to_parse:
                    logger.info("No non-rejected vacancies to parse on this page.")
                    continue

                outcome = await self._parse_details(to_parse)
                await self._record_drift_events(
                    window_index=window_idx,
                    started_at=start_time_naive,
                    errors=outcome.drift_errors,
                )
                saved_this_page = await self._save_vacancies(outcome.successful)
                logger.info(f"Page {next_page}: saved {saved_this_page} new vacancies")
                total_saved += saved_this_page

                await self._update_progress(search_url, next_page)
                pages_processed += 1

            # Обновляем лог
            await self._mark_parsing_success(log_id, total_saved)
            self._reset_block_cooldown()
            from app.db.repositories.selector_breaker_repo import clear_consecutive_drifts

            clear_consecutive_drifts("parsing")
            logger.info(f"Window {window_idx} completed. Total saved: {total_saved}")

        except LayoutDriftError as e:
            logger.error(
                "🚨 ALERT дрейф вёрстки: окно %s остановлено: %s (selector=%s)",
                window_idx,
                e,
                e.selector,
            )
            await self._mark_parsing_failed(
                log_id,
                error=str(e),
                error_type=e.error_type,
                selector=e.selector,
                vacancies_found=total_saved,
            )
            await self._record_parsing_drift_breaker(
                selector=e.selector or "unknown",
                reason=f"layout_drift: {e}",
                immediate=True,
            )

        except ParsingBlockedError as e:
            logger.error(f"⛔ Parsing blocked for window {window_idx}: {e}")
            self._enter_block_cooldown(e.kind)
            await self._mark_parsing_failed(
                log_id,
                error=str(e),
                error_type=e.kind,
                vacancies_found=total_saved,
            )

        except Exception as e:
            logger.exception(f"Parsing failed for window {window_idx}")
            await self._mark_parsing_failed(
                log_id,
                error=str(e),
                error_type=ResponseErrorType.EXCEPTION.value,
                vacancies_found=total_saved,
            )
            await self._record_parsing_drift_breaker(
                selector="vacancy_page_all_failed",
                reason=f"all_vacancies_failed: {e}",
                immediate=True,
            )
        finally:
            self._log_missing_optional_fields_summary(f"Window {window_idx}")

    async def stop(self):
        self.stop_event.set()
