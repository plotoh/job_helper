# app/scheduler/worker.py
import asyncio
import logging
import signal
from datetime import datetime, time, timedelta
from pathlib import Path

from app.config import settings
from app.db import AsyncSessionLocal, init_db
from app.db.repositories.account_repo import AccountRepository
from app.db.repositories.account_state_repo import AccountStateRepository
from app.hh_client.browser_manager import BrowserManager
from app.hh_client.cookie_loader import (
    check_cookies_unique,
    log_cookie_file_health,
    resolve_parsing_cookie_file,
)
from app.hh_client.cookie_watcher import CookieWatcher
from app.hh_client.profile import ProfileFingerprint
from app.scheduler.account_worker import AccountWorker
from app.scheduler.daily_planner import ensure_daily_state
from app.scheduler.healthcheck import HEARTBEAT_FILE
from app.scheduler.parsing_scheduler import ParsingScheduler
from app.utils.async_sleep import interruptible_sleep
from app.utils.log_retention import prune_logs
from app.utils.logging_setup import setup_logging as _setup_logging
from app.utils.proxy_utils import build_proxy_dict
from app.utils.settings_utils import effective_settings, get_setting, set_setting
from app.utils.time_utils import MSK_TZ, msk_now, msk_today


def setup_logging():
    _setup_logging(Path(settings.LOGS_DIR) / "worker.log")
    logging.getLogger(__name__).info(
        "Логирование настроено: stdout + %s/worker.log", settings.LOGS_DIR
    )


class Worker:
    def __init__(self):
        self.browser_manager = BrowserManager(headless=settings.PLAYWRIGHT_HEADLESS)
        self.parsing_context = None
        self.account_workers = []
        self.worker_tasks = []
        self.parsing_scheduler = None
        self.parsing_task = None
        self.force_parsing_task = None
        self.daily_planner_task = None
        self.maintenance_task = None
        self.heartbeat_task = None
        self.cookie_watch_task = None
        self.alerts_task = None
        self.cookie_watcher = CookieWatcher(self.browser_manager)
        self.fatal_error: BaseException | None = None
        self.stop_event = asyncio.Event()
        self.template = self._load_template()

    def _load_template(self) -> str:
        template_path = Path(settings.MESSAGE_TEMPLATE_FILE)
        if not template_path.exists():
            raise FileNotFoundError(f"Template file {template_path} not found")
        return template_path.read_text(encoding='utf-8')

    # ---------- Supervision ----------

    def _spawn(self, name: str, coro) -> asyncio.Task:
        """Создать именованную задачу и повесить на неё done-callback."""
        task = asyncio.create_task(coro, name=name)
        task.add_done_callback(self._on_task_done)
        return task

    def _on_task_done(self, task: asyncio.Task) -> None:
        """Fail-fast: необработанное исключение в задаче останавливает worker.

        Контейнер перезапускается политикой `restart: unless-stopped`,
        поэтому in-process restart не нужен (и не безопасен: контексты
        браузера и аккаунтов не гарантируют восстановление).
        """
        logger = logging.getLogger(__name__)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is None:
            logger.warning("Задача %s завершилась без ошибки", task.get_name())
            return
        logger.error(
            "Задача %s упала: %s", task.get_name(), exc, exc_info=exc
        )
        if self.fatal_error is None:
            self.fatal_error = exc
        self.stop_event.set()

    async def _heartbeat_loop(self):
        """Обновляет heartbeat-файл для Docker healthcheck."""
        logger = logging.getLogger(__name__)
        while not self.stop_event.is_set():
            try:
                HEARTBEAT_FILE.parent.mkdir(parents=True, exist_ok=True)
                HEARTBEAT_FILE.write_text(str(msk_now().timestamp()), encoding="utf-8")
            except OSError:
                logger.warning("Не удалось обновить heartbeat", exc_info=True)
            await self._interruptible_sleep(30)

    async def _check_force_parsing(self):
        logger = logging.getLogger(__name__)
        while not self.stop_event.is_set():
            await self._interruptible_sleep(10)
            if self.stop_event.is_set():
                break
            force = await get_setting('force_parsing', 'false')
            if force == 'true':
                logger.info("🚀 Принудительный запуск парсинга по запросу из веб-интерфейса")
                await self.parsing_scheduler.force_parse(pages=3)
                await set_setting('force_parsing', 'false')
                logger.info("✅ Принудительный парсинг завершён, флаг сброшен")

    def _check_cookies_unique(self, accounts) -> None:
        check_cookies_unique(accounts, Path(settings.COOKIES_DIR))

    async def _prepare_account_profile(self, acc) -> ProfileFingerprint:
        """Заморозить отпечаток профиля аккаунта и сохранить его в БД.

        При смене версии Chromium/схемы отпечаток пересоздаётся целиком
        (нельзя оставлять старый UA рядом с новыми Client Hints).
        """
        profile_key = f"account-{acc.id}"
        fp, refrozen = self.browser_manager.resolve_profile_fingerprint(
            profile_key,
            seed=f"account:{acc.id}",
            stored_version=acc.profile_version,
            stored_fingerprint=acc.profile_fingerprint,
        )
        changed = (
            refrozen
            or acc.profile_version != fp.version
            or acc.profile_fingerprint is None
        )
        if changed:
            async with AsyncSessionLocal() as session:
                await AccountRepository(session).update_profile(
                    acc.id, fp.version, fp.to_dict()
                )
            if acc.profile_version:
                logging.getLogger(__name__).warning(
                    "🧬 Аккаунт %s: отпечаток профиля пересоздан (%s -> %s)",
                    acc.id, acc.profile_version, fp.version,
                )
            else:
                logging.getLogger(__name__).info(
                    "🧬 Аккаунт %s: отпечаток профиля заморожен (%s)",
                    acc.id, fp.version,
                )
            acc.profile_version = fp.version
            acc.profile_fingerprint = fp.to_dict()
        return fp

    async def start(self):
        logger = logging.getLogger(__name__)
        logger.info("Starting worker")
        await init_db()
        await self.browser_manager.start()

        # Аккаунты читаем до парсинг-контекста: от них зависит выбор файла
        # cookies основного аккаунта, если он не задан явно в .env.
        async with AsyncSessionLocal() as session:
            accounts = await AccountRepository(session).list_all(only_enabled=True)

        parsing_cookies = resolve_parsing_cookie_file(accounts)
        logger.info(
            "Основной аккаунт: cookies %s (парсинг и отклики)", parsing_cookies
        )

        cookie_labels: dict[Path, list[str]] = {parsing_cookies: ["парсинг"]}
        if settings.RESPONSES_ENABLED:
            for acc in accounts:
                cookies_file = (
                    Path(settings.COOKIES_DIR) / f"{acc.tg_username}.txt"
                )
                if cookies_file.exists():
                    cookie_labels.setdefault(cookies_file, []).append(
                        f"аккаунт {acc.id}"
                    )
        for path, labels in cookie_labels.items():
            log_cookie_file_health(path, ", ".join(labels))

        # --- Парсинг-контекст (файл основного аккаунта) ---
        parsing_proxy = None
        if settings.PROXY_SERVER:
            parsing_proxy = {"server": settings.PROXY_SERVER}
            if settings.PROXY_USERNAME:
                parsing_proxy["username"] = settings.PROXY_USERNAME
            if settings.PROXY_PASSWORD:
                parsing_proxy["password"] = settings.PROXY_PASSWORD
            logger.info(f"Parsing will use proxy {settings.PROXY_SERVER}")

        self.parsing_context = await self.browser_manager.create_context(
            cookies_source=str(parsing_cookies),
            proxy=parsing_proxy,
            profile_key=f"parsing-{parsing_cookies.stem}",
            seed=f"parsing:{parsing_cookies.name}",
        )

        self.parsing_scheduler = ParsingScheduler(
            self.parsing_context, cookie_file=parsing_cookies
        )
        self.cookie_watcher.register(
            parsing_cookies,
            "парсинг",
            lambda: self.parsing_scheduler.context if self.parsing_scheduler else None,
        )
        self.parsing_task = self._spawn("parsing", self.parsing_scheduler.run())
        self.force_parsing_task = self._spawn("force-parsing", self._check_force_parsing())

        # --- Аккаунты (отклики; дополнительные файлы cookies только для откликов) ---
        if settings.RESPONSES_ENABLED:
            logger.info(f"Responses ENABLED. Found {len(accounts)} enabled accounts.")

            # Sanity check — не одинаковые ли cookies
            self._check_cookies_unique(accounts)

            for acc in accounts:
                cookies_file = (
                    Path(settings.COOKIES_DIR) / f"{acc.tg_username}.txt"
                )
                if not cookies_file.exists():
                    logger.warning(
                        f"Cookies for account {acc.id} not found at {cookies_file}, skipping"
                    )
                    continue

                proxy = build_proxy_dict(acc)
                if acc.proxy_server is None and settings.PROXY_SERVER:
                    logger.info(f"Account {acc.id}: используется глобальный прокси")
                elif acc.proxy_server == "":
                    logger.info(f"Account {acc.id}: без прокси")
                elif acc.proxy_server:
                    logger.info(f"Account {acc.id}: прокси {acc.proxy_server}")

                profile_fingerprint = await self._prepare_account_profile(acc)
                context = await self.browser_manager.create_context(
                    cookies_source=str(cookies_file),
                    proxy=proxy,
                    profile_key=f"account-{acc.id}",
                    fingerprint=profile_fingerprint,
                )
                worker = AccountWorker(
                    account=acc,
                    browser_context=context,
                    template=self.template,
                    browser_manager=self.browser_manager,
                    cookie_file=cookies_file,
                    profile_key=f"account-{acc.id}",
                    profile_fingerprint=profile_fingerprint,
                )
                self.account_workers.append(worker)
                self.worker_tasks.append(
                    self._spawn(f"account-{acc.id}", worker.run())
                )
                self.cookie_watcher.register(
                    cookies_file,
                    f"аккаунт {acc.id}",
                    lambda w=worker: w.context,
                )
        else:
            logger.info("Responses DISABLED. No account workers started.")

        self.daily_planner_task = self._spawn("daily-planner", self._daily_planner_loop())
        self.maintenance_task = self._spawn("maintenance", self._maintenance_loop())
        self.heartbeat_task = self._spawn("heartbeat", self._heartbeat_loop())
        self.cookie_watch_task = self._spawn("cookie-watch", self._cookies_watch_loop())
        self.alerts_task = self._spawn("alerts", self._alerts_loop())

        await self.stop_event.wait()
        await self.stop()

        if self.fatal_error is not None:
            logger.error(
                "Worker остановлен из-за падения задачи: %r", self.fatal_error
            )
            raise SystemExit(1)

    async def _daily_planner_loop(self):
        logger = logging.getLogger(__name__)
        try:
            while not self.stop_event.is_set():
                next_run = datetime.combine(
                    msk_today() + timedelta(days=1), time(0, 5)
                ).replace(tzinfo=MSK_TZ)
                sleep_seconds = (next_run - msk_now()).total_seconds()
                if sleep_seconds > 0:
                    await self._interruptible_sleep(sleep_seconds)

                # Пересчитываем «сейчас» после сна, иначе планировщик
                # работает с датой предыдущего дня.
                now = msk_now()
                logger.info("Generating daily limits and pauses for all accounts")
                async with AsyncSessionLocal() as session:
                    accounts = await AccountRepository(session).list_all(only_enabled=True)
                    today = now.date()
                    state_repo = AccountStateRepository(session)
                    for acc in accounts:
                        cfg = effective_settings(acc, settings)
                        state, created = await ensure_daily_state(
                            state_repo, acc.id, today, cfg, status='pending'
                        )
                        if created:
                            logger.info(f"Account {acc.id}: limit={state.daily_limit}")

                await self._cleanup_old_vacancies()
        except asyncio.CancelledError:
            logger.info("Daily planner loop cancelled")
            raise

    async def _cookies_watch_loop(self):
        """Проверяет файлы cookies в volume и обновляет активные контексты."""
        logger = logging.getLogger(__name__)
        interval = max(1, int(settings.COOKIE_RELOAD_INTERVAL_SECONDS))
        while not self.stop_event.is_set():
            await self._interruptible_sleep(interval)
            if self.stop_event.is_set():
                break
            try:
                await self.cookie_watcher.poll()
            except Exception:
                logger.exception("Ошибка проверки изменений cookies")


    async def _alerts_loop(self):
        """Periodic alert evaluation (issue #14).

        Runs in all modes; notifier is no-op when alerts are disabled/not configured.
        """
        logger = logging.getLogger(__name__)
        interval = 300
        backoff = interval
        while not self.stop_event.is_set():
            try:
                from app.allocation_alerts import dispatch_alerts

                async with AsyncSessionLocal() as session:
                    results = await dispatch_alerts(session, commit=True)
                for r in results:
                    if r.get("triggered") or r.get("sent"):
                        logger.info("Alert %s: %s", r.get("alert_type"), r.get("send_reason"))
                backoff = interval
            except Exception:
                logger.exception("Alert evaluation failed")
                backoff = min(1800, max(interval, backoff * 2))
            jitter = min(30, max(0, backoff // 10))
            sleep_s = backoff + (int(__import__("time").time()) % (jitter + 1))
            await self._interruptible_sleep(sleep_s)
    async def _maintenance_loop(self):
        """???????????? ?????: ???????? + ????? responses, ??? ? ?????."""
        logger = logging.getLogger(__name__)
        while not self.stop_event.is_set():
            try:
                from app.manual_review import get_protected_unconfirmed_artifact_paths

                protected_paths: set[str] = set()
                try:
                    async with AsyncSessionLocal() as session:
                        protected_paths = await get_protected_unconfirmed_artifact_paths(session)
                except Exception:
                    logger.exception("?? ??????? ???????? protected unconfirmed artifacts")

                result = await asyncio.to_thread(
                    prune_logs,
                    logs_dir=settings.LOGS_DIR,
                    archive_responses_dir=settings.RESPONSES_ARCHIVE_DIR,
                    max_age_days=settings.LOG_MAX_AGE_DAYS,
                    max_total_bytes=settings.LOG_MAX_TOTAL_BYTES,
                    category_max_age_days={
                        "debug": settings.LOG_DEBUG_MAX_AGE_DAYS,
                        "responses": settings.LOG_RESPONSES_MAX_AGE_DAYS,
                        "tests": settings.LOG_MAX_AGE_DAYS,
                        "rejected": settings.LOG_MAX_AGE_DAYS,
                    },
                    protected_paths=protected_paths,
                )
                logger.info("????: %s", result)
            except Exception:
                logger.exception("?????? ???????????? ?????")
            await self._interruptible_sleep(24 * 3600)

    async def _cleanup_old_vacancies(self):
        logger = logging.getLogger(__name__)
        logger.info("Cleaning up old vacancies...")
        from app.db.repositories.vacancy_repo import VacancyRepository
        async with AsyncSessionLocal() as session:
            repo = VacancyRepository(session)
            await repo.deactivate_old_vacancies(settings.VACANCY_TTL_DAYS)
        logger.info("Cleanup completed.")

    async def _interruptible_sleep(self, seconds: float):
        await interruptible_sleep(seconds, self.stop_event)

    async def stop(self):
        logger = logging.getLogger(__name__)
        logger.info("Stopping worker")
        self.stop_event.set()

        for w in self.account_workers:
            await w.stop()

        if self.parsing_scheduler:
            await self.parsing_scheduler.stop()

        tasks = []
        for t in [self.parsing_task, self.force_parsing_task,
                  self.daily_planner_task, self.maintenance_task,
                  self.heartbeat_task, self.cookie_watch_task]:
            if t:
                tasks.append(t)
        tasks.extend(self.worker_tasks)

        for task in tasks:
            task.cancel()

        await asyncio.gather(*tasks, return_exceptions=True)

        # heartbeat удаляем последним: healthcheck не должен «мигать» во время
        # штатной остановки, пока задачи ещё завершаются.
        try:
            HEARTBEAT_FILE.unlink()
        except OSError:
            pass
        await self.browser_manager.stop()
        logger.info("Worker stopped")


async def main():
    setup_logging()
    worker = Worker()
    loop = asyncio.get_running_loop()

    def shutdown():
        asyncio.create_task(worker.stop())

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, shutdown)
        except (NotImplementedError, RuntimeError):
            # Windows/ProactorEventLoop не поддерживает add_signal_handler
            pass

    await worker.start()


if __name__ == "__main__":
    asyncio.run(main())
