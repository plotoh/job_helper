# app/scheduler/account_worker.py
import asyncio
import logging
from datetime import time, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

from sqlalchemy import update as sa_update

from app.config import settings
from app.db import AsyncSessionLocal
from app.db.models import Account, Vacancy
from app.db.repositories.account_repo import AccountRepository
from app.db.repositories.account_state_repo import (
    AccountStateRepository,
    is_auth_pause_state,
)
from app.db.repositories.response_error_repo import ResponseErrorRepository
from app.db.repositories.selector_breaker_repo import SelectorBreakerRepository
from app.db.repositories.vacancy_repo import VacancyRepository
from app.hh_client.cookie_loader import (
    cookie_file_digest,
    load_cookies_full,
)
from app.hh_client.error_types import ResponseErrorType
from app.hh_client.hh_response import HHResponseService
from app.hh_client.message_generator import generate_message
from app.hh_client.response_states import is_logged_in
from app.hh_client.response_status import (
    PENDING_STATUS,
    SUCCESS_STATUSES,
    ResponseStatus,
)
from app.hh_client.response_timing import AUTH_WAIT_SECONDS
from app.scheduler.daily_planner import ensure_daily_state
from app.scheduler.day_policy import DayActionKind, decide_day_action
from app.scheduler.day_policy import check_pause as _policy_check_pause
from app.scheduler.day_policy import next_pause_start as _policy_next_pause_start
from app.scheduler.response_outcome import outcome_effects
from app.utils.async_sleep import interruptible_sleep
from app.utils.proxy_utils import build_proxy_dict
from app.utils.settings_utils import (
    effective_settings,
    get_include_junior,
    get_include_senior,
    get_setting,
)
from app.utils.time_utils import msk_now, utc_now_naive
from app.vacancy_claim import (
    apply_confirmed_success,
    apply_failure_cooldown,
    claim_lease_minutes,
    claim_specific_vacancy,
    ensure_account_vacancy_cooldown,
    failure_cooldown_until,
    heartbeat_claim,
    is_attempt_fact_status,
    record_attempt,
    release_claim,
    success_followup_cooldown_until,
)

logger = logging.getLogger(__name__)


def setup_account_logger(account_id: int) -> logging.Logger:
    """Отдельный logger с файлом logs/accounts/{id}.log + propagate в root."""
    acc_logger = logging.getLogger(f"account.{account_id}")
    # Уровень и propagate ставим до early-return: повторный вызов после
    # hot-reload должен применять актуальный LOG_LEVEL.
    acc_logger.setLevel(getattr(logging, settings.LOG_LEVEL, logging.INFO))
    acc_logger.propagate = True
    if acc_logger.handlers:
        return acc_logger

    log_dir = Path(settings.LOGS_DIR) / "accounts"
    log_dir.mkdir(parents=True, exist_ok=True)
    fh = RotatingFileHandler(
        log_dir / f"{account_id}.log",
        maxBytes=10 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    fh.setFormatter(logging.Formatter(
        "%(asctime)s - %(levelname)s - %(message)s"
    ))
    acc_logger.addHandler(fh)
    return acc_logger


class AccountWorker:
    def __init__(self, account: Account, browser_context, template: str,
                 browser_manager=None, cookie_file: Optional[Path | str] = None,
                 profile_key: Optional[str] = None,
                 profile_fingerprint=None):
        self.account = account
        self.account_id = account.id
        self.resume_id = account.resume_id
        self.context = browser_context
        self.browser_manager = browser_manager
        self.profile_key = profile_key
        self.profile_fingerprint = profile_fingerprint
        self.cookie_file = (
            Path(cookie_file)
            if cookie_file
            else Path(settings.COOKIES_DIR) / f"{account.tg_username}.txt"
        )
        self.template = template
        self.response_service = HHResponseService()
        self.stop_event = asyncio.Event()
        self.consecutive_failures = 0
        self.log = setup_account_logger(account.id)
        self._iterations = 0
        self._apply_settings(account)
        self.auth_failures = 0
        self.auth_paused = False
        self._auth_pause_cookie_digest: Optional[str] = None

    def _apply_settings(self, account: Account):
        cfg = effective_settings(account, settings)
        self.cfg = cfg
        self.work_start = time(cfg["work_start_hour"], cfg["work_start_minute"])
        self.work_end = time(cfg["work_end_hour"], cfg["work_end_minute"])

    async def _reload_account(self) -> bool:
        async with AsyncSessionLocal() as session:
            repo = AccountRepository(session)
            fresh = await repo.get(self.account_id)
            if not fresh:
                return False
            self.account = fresh
            self.resume_id = fresh.resume_id
            self._apply_settings(fresh)
            # обновляем include-настройки
            self.cfg["include_junior"] = await get_include_junior()
            self.cfg["include_senior"] = await get_include_senior()
            return bool(fresh.is_enabled)

    # ---------- Сон с проверками ----------

    async def _interruptible_sleep(self, seconds: float, watch_pause: bool = False):
        if seconds >= 300:
            self.log.info(f"💤 Сон {seconds / 60:.1f} мин (watch_pause={watch_pause})")

        async def _should_break() -> bool:
            try:
                responses_enabled = await get_setting('responses_enabled', 'true')
                if responses_enabled != 'true':
                    self.log.debug("Глобальные отклики отключены, прерываем сон")
                    return True

                if watch_pause:
                    async with AsyncSessionLocal() as session:
                        state_repo = AccountStateRepository(session)
                        today = msk_now().date()
                        state = await state_repo.get_for_today(self.account_id, today)
                        if state and state.manual_override:
                            self.log.debug("Ручной override включён, прерываем сон")
                            return True
            except Exception as e:
                self.log.warning(f"Ошибка проверки статуса в БД во время сна: {e}")
            return False

        await interruptible_sleep(seconds, self.stop_event, should_break=_should_break)

    # ---------- Проверка и пересоздание браузерного контекста ----------

    async def _check_browser_alive(self) -> bool:
        try:
            page = await asyncio.wait_for(self.context.new_page(), timeout=10)
            await page.close()
            return True
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.log.error(f"Browser context dead: {type(e).__name__}: {e}")
            return False

    async def _recreate_browser_context(self) -> bool:
        self.log.warning("♻️ Пересоздаём browser context...")
        try:
            if self.browser_manager is not None:
                # Через менеджер: закрытый контекст убирается из его списка,
                # иначе contexts бесконечно растёт и stop() закрывает мёртвые.
                await asyncio.wait_for(
                    self.browser_manager.close_context(self.context), timeout=10
                )
            else:
                await asyncio.wait_for(self.context.close(), timeout=10)
        except Exception as e:
            self.log.warning(f"Не удалось закрыть старый контекст: {e}")

        if self.browser_manager is None:
            self.log.error("browser_manager не передан — рестарт не возможен")
            return False

        try:
            proxy = build_proxy_dict(self.account)
            self.context = await self.browser_manager.create_context(
                cookies_source=str(self.cookie_file),
                proxy=proxy,
                profile_key=self.profile_key,
                fingerprint=self.profile_fingerprint,
            )
            self.log.info("♻️ Browser context пересоздан")
            return True
        except Exception as e:
            self.log.error(f"Не удалось пересоздать контекст: {e}")
            return False

    # ---------- Основной цикл ----------

    async def run(self):
        self.log.info(f"Starting worker for account {self.account_id}")

        while not self.stop_event.is_set():
            try:
                await self._run_iteration()
            except asyncio.CancelledError:
                self.log.info("worker cancelled")
                raise
            except Exception as e:
                self.log.exception(f"unexpected error in iteration: {e}")
                try:
                    await self._interruptible_sleep(30, watch_pause=False)
                except asyncio.CancelledError:
                    self.log.info("worker cancelled during error recovery")
                    raise

        self.log.info("worker stopped")

    async def _run_iteration(self):
        if self.auth_paused:
            await self._handle_auth_pause()
            return

        self._iterations += 1

        # Hot-reload настроек из БД
        if self._iterations % 5 == 0:
            if not await self._reload_account():
                self.log.info("Аккаунт отключён в UI (is_enabled=false), пауза 60 сек")
                await self._interruptible_sleep(60, watch_pause=False)
                return

        today = msk_now().date()

        # ============================================================
        # КОРОТКАЯ СЕССИЯ: читаем state и вытаскиваем примитивы
        # ============================================================
        daily_limit = 0
        done_count = 0
        state_status = None
        state_pauses = []
        state_manual_override = False
        state_pause_until = None

        async with AsyncSessionLocal() as session:
            state_repo = AccountStateRepository(session)
            state = await state_repo.get_for_today(self.account_id, today)

            if not state:
                state, created = await ensure_daily_state(
                    state_repo, self.account_id, today, self.cfg, status='active'
                )
                if created:
                    self.log.info(
                        f"📅 Создан state на {today}: limit={state.daily_limit}, "
                        f"pauses={len(state.pauses or [])}"
                    )
                return

            daily_limit = state.daily_limit
            done_count = state.done_count
            state_status = state.status
            state_pauses = list(state.pauses) if state.pauses else []
            state_manual_override = bool(state.manual_override)
            state_pause_until = state.pause_until
            auth_pause_state = is_auth_pause_state(state)

        now = msk_now()

        # ============================================================
        # Пауза авторизации (status='paused' без срока и без manual_override):
        # не выбираем вакансии и не отправляем отклики, пока cookies не
        # обновятся (или статус не сменят на active вручную).
        # ============================================================
        if auth_pause_state:
            if not self.auth_paused:
                self.auth_paused = True
                self._auth_pause_cookie_digest = cookie_file_digest(
                    self.cookie_file
                )
                self.log.warning(
                    "🛑 Аккаунт на паузе без срока — отклики приостановлены "
                    "до обновления cookies или ручного возобновления"
                )
            await self._handle_auth_pause()
            return

        # ============================================================
        # Проверка дневного лимита (вне сессии)
        # ============================================================
        if done_count >= daily_limit:
            self.log.info(f"✅ Daily limit reached ({done_count}/{daily_limit})")
            async with AsyncSessionLocal() as s:
                await AccountStateRepository(s).update_status(
                    self.account_id, today, 'completed'
                )
            return

        # ============================================================
        # Общая проверка браузера (для обоих режимов)
        # ============================================================
        if self._iterations % 3 == 0:
            if not await self._check_browser_alive():
                ok = await self._recreate_browser_context()
                if not ok:
                    await self._interruptible_sleep(60, watch_pause=False)
                    return

        # ============================================================
        # Политика дня (чистая функция): ветвление — там, исполнение — здесь
        # ============================================================
        action = decide_day_action(
            now,
            now_utc_naive=utc_now_naive(),
            state_status=state_status,
            state_pauses=state_pauses,
            manual_override=state_manual_override,
            pause_until=state_pause_until,
            work_start=self.work_start,
            work_end=self.work_end,
        )

        if action.clear_pause and action.kind not in (
            DayActionKind.PAUSED_UNTIL, DayActionKind.SCHEDULED_PAUSE
        ):
            async with AsyncSessionLocal() as s:
                await AccountStateRepository(s).update_status(
                    self.account_id, today, 'active', pause_until=None
                )

        if action.kind is DayActionKind.MANUAL_RESPONSE:
            self.log.debug(f"manual_override активен, ждём {action.sleep_seconds:.1f}s")
            await self._interruptible_sleep(action.sleep_seconds, watch_pause=False)
            if await get_setting('responses_enabled', 'true') != 'true':
                await self._interruptible_sleep(30, watch_pause=False)
                return
            await self._do_response(daily_limit, today)
            return

        if action.kind is DayActionKind.SLEEP_UNTIL_WORK_START:
            self.log.info(
                f"⏰ До начала рабочего дня {action.sleep_seconds / 60:.1f} мин "
                f"(старт в {self.work_start.strftime('%H:%M')})"
            )
            await self._interruptible_sleep(action.sleep_seconds, watch_pause=True)
            return

        if action.kind is DayActionKind.END_OF_DAY:
            if action.mark_completed:
                async with AsyncSessionLocal() as s:
                    await AccountStateRepository(s).mark_completed(self.account_id, today)
            self.log.info(
                f"🌙 Конец рабочего дня. Следующий старт "
                f"{action.next_start.strftime('%d.%m %H:%M')} ({action.sleep_seconds / 3600:.1f} ч)"
            )
            await self._interruptible_sleep(action.sleep_seconds, watch_pause=True)
            return

        if action.kind is DayActionKind.PAUSED_UNTIL:
            self.log.info(
                f"⏸️ Пауза до {state_pause_until} ({action.sleep_seconds / 60:.1f} мин)"
            )
            await self._interruptible_sleep(action.sleep_seconds, watch_pause=True)
            async with AsyncSessionLocal() as s:
                await AccountStateRepository(s).update_status(
                    self.account_id, today, 'active', pause_until=None
                )
            return

        if action.kind is DayActionKind.SCHEDULED_PAUSE:
            self.log.info(
                f"☕ Запланированная пауза до {action.pause_end.strftime('%H:%M')} "
                f"({action.sleep_seconds / 60:.1f} мин)"
            )
            pause_until_naive = utc_now_naive() + timedelta(seconds=action.sleep_seconds)
            async with AsyncSessionLocal() as s:
                await AccountStateRepository(s).update_status(
                    self.account_id, today, 'paused', pause_until=pause_until_naive
                )
            await self._interruptible_sleep(action.sleep_seconds, watch_pause=True)
            async with AsyncSessionLocal() as s:
                await AccountStateRepository(s).update_status(
                    self.account_id, today, 'active', pause_until=None
                )
            return

        if action.kind is DayActionKind.NONE:
            return

        # RESPOND_AFTER_INTERVAL
        self.log.info(f"Waiting {action.sleep_seconds:.1f}s before next response")
        await self._interruptible_sleep(action.sleep_seconds, watch_pause=False)

        if await get_setting('responses_enabled', 'true') != 'true':
            await self._interruptible_sleep(30, watch_pause=False)
            return

        await self._do_response(daily_limit, today)

    def _check_pause(self, current_time: time, pauses: list) -> tuple[bool, Optional[time]]:
        return _policy_check_pause(current_time, pauses)

    def _next_pause_start(self, current_time: time, pauses: list) -> Optional[time]:
        return _policy_next_pause_start(current_time, pauses)

    # ---------- Логирование откликов ----------

    async def _log_response(self, vacancy_id: str, title: str, url: str,
                            status: str, error_text: str = ""):
        timestamp = msk_now().strftime("%Y-%m-%d %H:%M:%S")
        emoji = {
            "success": "✅",
            "wo_soprovod": "⚠️",
            "failed": "❌",
            "test_required": "🧪",
            "already_responded": "♻️",
            "other_country_skipped": "🌍",
            "auth_required": "🔐",
            "vacancy_archived": "📦",
            "outcome_unknown": "❔",
            "unconfirmed": "❓",
            "layout_drift": "🧩",
            "pending": "🔁",
        }.get(status, "❓")

        log_dir = Path(settings.LOGS_DIR) / "responses"
        log_dir.mkdir(parents=True, exist_ok=True)
        today_str = msk_now().strftime("%Y-%m-%d")
        log_file = log_dir / f"responses_{today_str}.txt"
        line = (
            f"[{timestamp}] {emoji} Account {self.account_id} | "
            f"Vacancy {vacancy_id} - {title} | Ссылка: {url} | Статус: {status}"
        )
        if error_text:
            line += f" | Ошибка: {error_text}"
        line += "\n"

        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self._write_log, log_file, line)

        if status == 'test_required':
            test_dir = Path(settings.LOGS_DIR) / "tests"
            test_dir.mkdir(parents=True, exist_ok=True)
            test_file = test_dir / f"tests_{today_str}.txt"
            test_line = (
                f"[{timestamp}] 🧪 Account {self.account_id} | "
                f"Vacancy {vacancy_id} - {title} | Ссылка: {url} | Требуется тест\n"
            )
            await loop.run_in_executor(None, self._write_log, test_file, test_line)

    def _write_log(self, log_file: Path, line: str):
        with open(log_file, "a", encoding="utf-8") as f:
            f.write(line)

    # ---------- Отклик ----------

    async def _handle_transient_failure(
        self, v_id: str, v_title: str, v_url: str, *, error_type: str, details: str
    ) -> bool:
        """Транзиентный сбой отклика: pending (retry), после лимита — failed.

        Возвращает True, если лимит попыток по этой вакансии исчерпан.
        Для auth_unknown вакансия НИКОГДА не переводится в терминальный
        failed: это проблема авторизации аккаунта, а не вакансии.
        """
        # auth_unknown — не сбой среды, а неопределённая авторизация: хватит
        # одного повтора, чтобы не жечь вакансию вслепую (см. _do_response).
        max_attempts = (
            2
            if error_type == ResponseErrorType.AUTH_UNKNOWN.value
            else settings.MAX_RESPONSE_ATTEMPTS
        )
        exhausted = False
        async with AsyncSessionLocal() as s2:
            error_repo = ResponseErrorRepository(s2)
            attempts = await error_repo.count_for_vacancy(
                self.account_id, v_id, error_type=error_type
            )
            await error_repo.add(
                self.account_id, v_id, details,
                error_type=error_type, commit=False,
            )
            exhausted = attempts + 1 >= max_attempts
            if error_type == ResponseErrorType.AUTH_UNKNOWN.value:
                # Оставляем pending: после TTL вакансию можно будет взять
                # снова, когда аккаунт вернётся после проверки cookies.
                retry_status = PENDING_STATUS
            elif not exhausted:
                # pending → reclaim через PENDING_TTL_MINUTES;
                retry_status = PENDING_STATUS
            else:
                # после лимита — терминальный failed,
                # чтобы «отравленная» вакансия не крутилась бесконечно.
                retry_status = ResponseStatus.FAILED.value
            await VacancyRepository(s2).mark_responded(
                self.account_id, v_id, status=retry_status, commit=False
            )
            try:
                if is_attempt_fact_status(retry_status):
                    await record_attempt(
                        s2,
                        hh_id=v_id,
                        account_id=self.account_id,
                        now=utc_now_naive(),
                        commit=False,
                    )
                else:
                    await release_claim(
                        s2,
                        hh_id=v_id,
                        account_id=self.account_id,
                        commit=False,
                    )
            except Exception:
                self.log.warning(f"?? ??????? ???????? claim-?????? ??? {v_id}", exc_info=True)
            await s2.commit()
        self.log.warning(
            f"🔁 вакансия {v_id}: попытка {attempts + 1}/{max_attempts}, "
            f"статус {retry_status}"
        )
        await self._log_response(v_id, v_title, v_url, retry_status, details)
        return exhausted

    async def _stop_for_auth_review(self) -> None:
        """Серия неопределённых авторизаций: остановить отклики до проверки cookies.

        Задача воркера при этом остаётся живой: замена файла cookies в volume
        или ручное «Обычный режим» в UI автоматически возобновляют аккаунт.
        Ручной режим (manual_override) сбрасывается: иначе после рестарта
        аккаунт не попадёт в ветку паузы авторизации.
        """
        today = msk_now().date()
        async with AsyncSessionLocal() as s:
            await AccountStateRepository(s).update_status(
                self.account_id, today, 'paused',
                pause_until=None, manual_override=False,
            )
        self.auth_paused = True
        self._auth_pause_cookie_digest = cookie_file_digest(self.cookie_file)
        self.log.critical(
            "🛑 Пауза авторизации: отклики аккаунта остановлены. "
            "Обновите %s (подхватится автоматически) "
            "или нажмите «Обычный режим» в UI.", self.cookie_file
        )

    async def _verify_auth_logged_in(self) -> bool | None:
        """Проверить фактическую авторизацию на новой странице hh.ru.

        True — залогинен, False — явный гость, None — не определено/ошибка.
        """
        page = None
        try:
            page = await asyncio.wait_for(self.context.new_page(), timeout=15)
            await page.goto(
                "https://hh.ru/", wait_until="domcontentloaded", timeout=60000
            )
            result = await is_logged_in(page, timeout=AUTH_WAIT_SECONDS)
            self.log.info(f"🔐 Проверка авторизации: {result!r}")
            return result
        except Exception as e:
            self.log.error(f"Не удалось проверить авторизацию: {e}")
            return None
        finally:
            if page is not None:
                try:
                    await page.close()
                except Exception:
                    pass

    async def _handle_auth_pause(self) -> None:
        """Ждём обновления cookies или ручного возобновления из UI."""
        digest = cookie_file_digest(self.cookie_file)
        if (
            digest is not None
            and digest != self._auth_pause_cookie_digest
        ):
            try:
                cookies = load_cookies_full(str(self.cookie_file))
                if self.browser_manager is not None:
                    await self.browser_manager.reload_cookies(self.context, cookies)
            except Exception as e:
                self.log.error(
                    f"Не удалось применить обновлённые cookies {self.cookie_file}: {e}"
                )
                await self._interruptible_sleep(
                    max(1, int(settings.COOKIE_RELOAD_INTERVAL_SECONDS)),
                    watch_pause=False,
                )
                return
            # Фиксируем digest сразу после применения: при неудачной проверке
            # те же cookies не перезагружаем бесконечно.
            self._auth_pause_cookie_digest = digest
            verified = await self._verify_auth_logged_in()
            if verified is True:
                async with AsyncSessionLocal() as s:
                    await AccountStateRepository(s).update_status(
                        self.account_id, msk_now().date(), 'active',
                        pause_until=None,
                    )
                self.auth_paused = False
                self._auth_pause_cookie_digest = None
                self.auth_failures = 0
                self.log.info(
                    "♻️ Cookies обновлены, авторизация подтверждена — "
                    "аккаунт автоматически возобновлён"
                )
                return
            self.log.warning(
                f"⏸️ Cookies обновлены, но авторизация не подтверждена "
                f"({verified!r}) — аккаунт остаётся на паузе"
            )
            await self._interruptible_sleep(
                max(1, int(settings.COOKIE_RELOAD_INTERVAL_SECONDS)),
                watch_pause=False,
            )
            return

        today = msk_now().date()
        async with AsyncSessionLocal() as s:
            state = await AccountStateRepository(s).get_for_today(
                self.account_id, today
            )

        if state is not None and state.status == 'active':
            # Ручное возобновление из UI подтверждаем фактической проверкой.
            verified = await self._verify_auth_logged_in()
            if verified is True:
                async with AsyncSessionLocal() as s:
                    await AccountStateRepository(s).update_status(
                        self.account_id, today, 'active', pause_until=None,
                    )
                self.auth_paused = False
                self._auth_pause_cookie_digest = None
                self.auth_failures = 0
                self.log.info(
                    "▶️ Ручное возобновление подтверждено проверкой авторизации"
                )
                return
            async with AsyncSessionLocal() as s:
                await AccountStateRepository(s).update_status(
                    self.account_id, today, 'paused',
                    pause_until=None, manual_override=False,
                )
            self.log.warning(
                f"⏸️ Ручное возобновление не подтверждено авторизацией "
                f"({verified!r}) — аккаунт возвращён на паузу"
            )
            await self._interruptible_sleep(
                max(1, int(settings.COOKIE_RELOAD_INTERVAL_SECONDS)),
                watch_pause=False,
            )
            return

        async with AsyncSessionLocal() as s:
            repo = AccountStateRepository(s)
            if state is None:
                # Новый день без state — не повод возобновлять аккаунт.
                await ensure_daily_state(
                    repo, self.account_id, today, self.cfg, status='paused'
                )
                self.log.info(
                    "⏸️ Пауза авторизации сохранена: новый state создан в paused"
                )
            elif state.status == 'pending':
                # Планировщик создаёт pending на новый день — это не ручное
                # возобновление, переводим в паузу авторизации.
                await repo.update_status(
                    self.account_id, today, 'paused',
                    pause_until=None, manual_override=False,
                )
                self.log.info(
                    "⏸️ Пауза авторизации сохранена: pending переведён в paused"
                )
            elif state.status == 'paused':
                if state.pause_until is not None or state.manual_override:
                    # Временная пауза (/pause) или ручной режим не снимают
                    # паузу авторизации — приводим к канонической паузе авторизации.
                    await repo.update_status(
                        self.account_id, today, 'paused',
                        pause_until=None, manual_override=False,
                    )
                    self.log.info(
                        "⏸️ Пауза авторизации сохранена: состояние приведено "
                        "к paused без срока и manual_override"
                    )
            else:
                # Прочие статусы (например, completed) не возобновляют аккаунт.
                await repo.update_status(
                    self.account_id, today, 'paused',
                    pause_until=None, manual_override=False,
                )
                self.log.warning(
                    f"⏸️ Пауза авторизации сохранена: статус {state.status!r} "
                    "приведён к paused"
                )

        await self._interruptible_sleep(
            max(1, int(settings.COOKIE_RELOAD_INTERVAL_SECONDS)),
            watch_pause=False,
        )

    async def _run_claim_heartbeat(self, *, hh_id: str, stop_event: asyncio.Event) -> None:
        interval = max(30, min(300, claim_lease_minutes() * 60 // 3))
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval)
                break
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                raise
            try:
                async with AsyncSessionLocal() as session:
                    renewed = await heartbeat_claim(
                        session,
                        hh_id=hh_id,
                        account_id=self.account_id,
                        now=utc_now_naive(),
                        commit=True,
                    )
                if not renewed:
                    self.log.warning(f"Claim heartbeat: аренда {hh_id} не продлена (истекла/чужая)")
                    return
            except asyncio.CancelledError:
                raise
            except Exception:
                self.log.warning(f"Claim heartbeat failed for {hh_id}", exc_info=True)


    async def _do_response(self, daily_limit: int, today):
        """
        Отклик на одну вакансию.
        Использует короткие сессии: долгие операции (Playwright) — вне транзакций.
        """
        v_id = v_url = v_title = None

        # ============================================================
        # ТРАНЗАКЦИЯ 1: выбрать вакансию и пометить pending
        # ============================================================
        async with AsyncSessionLocal() as s1:
            vacancy_repo = VacancyRepository(s1)

            # include_junior/senior — из self.cfg, не из БД каждый раз
            vacancy = await vacancy_repo.get_random_unresponded(
                self.account_id,
                self.cfg.get("include_junior", True),
                self.cfg.get("include_senior", True),
                skip_test_required_by_others=settings.SKIP_TEST_REQUIRED_BY_OTHERS,
            )

            if vacancy is None:
                # выходим из сессии до sleep
                pass
            else:
                self.consecutive_failures = 0
                v_id = vacancy.hh_id
                v_url = vacancy.url
                v_title = vacancy.title
                # mark_responded — ВНУТРИ сессии
                try:
                    await claim_specific_vacancy(
                        s1,
                        hh_id=v_id,
                        account_id=self.account_id,
                        now=utc_now_naive(),
                        commit=False,
                    )
                except Exception:
                    self.log.warning(f"Не удалось выставить claim-аренду для {v_id}", exc_info=True)
                await vacancy_repo.mark_responded(
                    self.account_id, v_id, status="pending", commit=True
                )

        if v_id is None:
            async with AsyncSessionLocal() as s_breaker:
                if await SelectorBreakerRepository(s_breaker).is_open("response"):
                    self.log.error("⛔ Отклики остановлены: открыт предохранитель response")
                    await self._interruptible_sleep(60, watch_pause=False)
                    return
            self.consecutive_failures += 1
            wait_min = 30 if self.consecutive_failures >= 5 else 10
            self.log.warning(
                f"🔍 Нет подходящих вакансий "
                f"(attempt {self.consecutive_failures}/5), следующая попытка через {wait_min} мин"
            )
            if self.consecutive_failures >= 5:
                await self._interruptible_sleep(1800, watch_pause=False)
                self.consecutive_failures = 0
            else:
                await self._interruptible_sleep(600, watch_pause=False)
            return

        # ============================================================
        # БЕЗ ТРАНЗАКЦИИ: письмо + Playwright
        # ============================================================
        tg = self.account.tg_username or settings.TG_USERNAME or ""
        if tg and not tg.startswith("@"):
            tg = f"@{tg}"
        context = {"vacancy_name": v_title, "tg_username": tg}
        message = generate_message(self.template, context)

        heartbeat_stop = asyncio.Event()
        heartbeat_task = asyncio.create_task(
            self._run_claim_heartbeat(hh_id=v_id, stop_event=heartbeat_stop)
        )
        try:
            result = await self.response_service.respond_to_vacancy(
                v_url, self.resume_id, message, self.context
            )
        except Exception as e:
            self.log.exception("exception during response")
            await self._handle_transient_failure(
                v_id, v_title, v_url,
                error_type=ResponseErrorType.EXCEPTION.value, details=str(e)
            )
            return
        finally:
            heartbeat_stop.set()
            heartbeat_task.cancel()
            try:
                await heartbeat_task
            except asyncio.CancelledError:
                pass

        if result.transient:
            error_type = result.error_type or ResponseErrorType.EXCEPTION.value
            self.log.warning(
                f"🔁 transient failure на {v_id}: {result.details}"
            )
            exhausted = await self._handle_transient_failure(
                v_id, v_title, v_url,
                error_type=error_type,
                details=result.details,
            )
            if error_type == ResponseErrorType.AUTH_UNKNOWN.value:
                self.auth_failures += 1
                if exhausted or self.auth_failures >= 3:
                    # Вакансия осталась pending (не failed) — не теряем её.
                    await self._stop_for_auth_review()
            return

        response_status = result.status
        if response_status != ResponseStatus.AUTH_REQUIRED:
            self.auth_failures = 0

        # ============================================================
        # ТРАНЗАКЦИЯ 2: записать результат — один commit на отклик
        # ============================================================
        status_value = response_status.value
        if result.raw_status and result.raw_status != status_value:
            self.log.error(f"❓ неизвестный статус отклика: {result.raw_status!r}")
        effects = outcome_effects(
            status_value, raw_status=result.raw_status, details=result.details
        )

        new_done = None
        async with AsyncSessionLocal() as s3:
            vacancy_repo = VacancyRepository(s3)
            error_repo = ResponseErrorRepository(s3)
            state_repo = AccountStateRepository(s3)
            try:
                if is_attempt_fact_status(status_value):
                    await record_attempt(
                        s3,
                        hh_id=v_id,
                        account_id=self.account_id,
                        now=utc_now_naive(),
                        commit=False,
                    )
                else:
                    await release_claim(
                        s3,
                        hh_id=v_id,
                        account_id=self.account_id,
                        commit=False,
                    )
            except Exception:
                self.log.warning(f"?? ??????? ???????? claim-?????? ??? {v_id}", exc_info=True)

            now_utc = utc_now_naive()
            if effects.increment_used:
                # Confirmed success: source of truth in vacancy_lease, used_count is legacy mirror (issue #11).
                applied = await apply_confirmed_success(s3, hh_id=v_id, now=now_utc, commit=False)
                if not applied:
                    await vacancy_repo.increment_used_count(v_id, commit=False)
                # Persist per-account success cooldown (#38 debt #11); mark_responded updates status/date later.
                await ensure_account_vacancy_cooldown(
                    s3,
                    account_id=self.account_id,
                    hh_id=v_id,
                    now=now_utc,
                    cooldown_until=success_followup_cooldown_until(now_utc),
                    commit=False,
                )
            if effects.increment_done:
                new_done = await state_repo.increment_done(
                    self.account_id, today, commit=False
                )

            if status_value in {ResponseStatus.FAILED.value, ResponseStatus.ALREADY_RESPONDED.value}:
                await apply_failure_cooldown(s3, hh_id=v_id, now=now_utc, commit=False)
                await ensure_account_vacancy_cooldown(
                    s3,
                    account_id=self.account_id,
                    hh_id=v_id,
                    now=now_utc,
                    cooldown_until=failure_cooldown_until(now_utc),
                    commit=False,
                )
            if effects.error_type is not None:
                err_row = await error_repo.add(
                    self.account_id, v_id,
                    effects.error_text or effects.error_type,
                    error_type=effects.error_type, commit=False,
                )
                if effects.error_type == ResponseErrorType.UNCONFIRMED.value and result.artifacts:
                    await s3.flush()
                    await error_repo.attach_artifacts(err_row.id, result.artifacts, commit=False)
            if effects.deactivate_vacancy:
                await s3.execute(
                    sa_update(Vacancy).where(Vacancy.hh_id == v_id)
                    .values(is_actual=False)
                )

            await vacancy_repo.mark_responded(
                self.account_id, v_id, status=status_value, commit=False
            )
            await s3.commit()

        # ---------- Побочные эффекты — только после успешного commit ----------
        if status_value in SUCCESS_STATUSES:
            label = ('✅ отклик с письмом'
                     if status_value == ResponseStatus.SUCCESS.value
                     else '⚠️ отклик без письма')
            self.log.info(
                f"{label} на {v_id}, done {'?' if new_done is None else new_done}"
                f"/{daily_limit}"
            )
            await self._log_response(v_id, v_title, v_url, status_value)
            return

        if status_value == ResponseStatus.TEST_REQUIRED.value:
            self.log.info(f"🧪 вакансия {v_id} требует теста")
            await self._log_response(v_id, v_title, v_url, status_value,
                                     'тест от работодателя')
            return

        if status_value == ResponseStatus.ALREADY_RESPONDED.value:
            self.log.info(f"♻️ вакансия {v_id} уже откликнута ранее")
            await self._log_response(v_id, v_title, v_url, status_value,
                                     'отклик уже был сделан ранее')
            return

        if status_value == ResponseStatus.OTHER_COUNTRY.value:
            self.log.info(f"🌍 вакансия {v_id} в другой стране — пропускаем")
            await self._log_response(v_id, v_title, v_url, status_value,
                                     'вакансия в другой стране')
            return

        if status_value == ResponseStatus.ARCHIVED.value:
            self.log.info(f"📦 вакансия {v_id} в архиве — деактивируем")
            await self._log_response(v_id, v_title, v_url, status_value,
                                     'вакансия в архиве на hh.ru')
            return

        if status_value == ResponseStatus.AUTH_REQUIRED.value:
            self.log.warning(f"🔐 вакансия {v_id}: требуется авторизация на hh.ru")
            await self._log_response(v_id, v_title, v_url, status_value,
                                     'требуется авторизация hh.ru')
            self.auth_failures += 1
            # auth_required сразу переводит аккаунт в паузу авторизации:
            # cookies не станут валидными сами, нужна ручная проверка.
            await self._stop_for_auth_review()
            return

        if status_value == ResponseStatus.LAYOUT_DRIFT.value:
            self.log.warning(
                f"🧩 вакансия {v_id}: дрейф вёрстки в отклике — "
                "попытка аккаунта не засчитана, лимит не списан"
            )
            await self._log_response(
                v_id, v_title, v_url, status_value,
                effects.error_text or ""
            )
            async with AsyncSessionLocal() as s_breaker:
                opened = await SelectorBreakerRepository(s_breaker).record_drift(
                    "response",
                    "respond_button",
                    f"layout_drift: {effects.error_text or ''}",
                    immediate=False,
                )
                if opened:
                    self.log.error(
                        "🚨 Предохранитель response открыт: selector=respond_button"
                    )
            return

        if status_value == ResponseStatus.UNCONFIRMED.value:
            self.log.warning(
                f"❓ вакансия {v_id}: отклик не подтверждён — "
                "вакансия заблокирована для всех до ручного разбора"
            )
            await self._log_response(v_id, v_title, v_url, status_value,
                                     'отклик не подтверждён, требуется ручной разбор')
            return

        if status_value == ResponseStatus.OUTCOME_UNKNOWN.value:
            self.log.warning(
                f"❔ вакансия {v_id}: результат отклика неизвестен — проверьте вручную"
            )
            await self._log_response(v_id, v_title, v_url, status_value,
                                     'нет маркера успеха, проверьте отклик')
            return

        self.log.warning(f"❌ вакансия {v_id}: неудача при отклике")
        await self._log_response(v_id, v_title, v_url, ResponseStatus.FAILED.value, '')

    async def stop(self):
        self.stop_event.set()
