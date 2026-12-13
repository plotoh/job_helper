# app/scheduler/worker.py
import asyncio
import logging
import signal
from datetime import datetime, time, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path

from app.config import settings
from app.db import AsyncSessionLocal, init_db
from app.db.repositories.account_repo import AccountRepository
from app.db.repositories.account_state_repo import AccountStateRepository
from app.hh_client.browser_manager import BrowserManager
from app.scheduler.account_worker import AccountWorker
from app.scheduler.daily_planner import generate_daily_limit, generate_pauses
from app.scheduler.healthcheck import HEARTBEAT_FILE
from app.scheduler.parsing_scheduler import ParsingScheduler
from app.utils.settings_utils import get_setting, set_setting, effective_settings
from app.utils.log_retention import prune_logs
from app.utils.proxy_utils import build_proxy_dict
from app.utils.time_utils import msk_now, MSK_TZ, msk_today


def setup_logging():
    log_level = getattr(logging, settings.LOG_LEVEL, logging.INFO)
    log_format = '%(asctime)s - %(name)s - %(levelname)s - %(message)s'

    root_logger = logging.getLogger()
    for handler in root_logger.handlers[:]:
        root_logger.removeHandler(handler)

    console_handler = logging.StreamHandler()
    console_handler.setLevel(log_level)
    console_handler.setFormatter(logging.Formatter(log_format))
    root_logger.addHandler(console_handler)

    log_dir = Path(settings.LOGS_DIR)
    log_dir.mkdir(parents=True, exist_ok=True)
    file_handler = RotatingFileHandler(
        str(log_dir / "worker.log"),
        maxBytes=10 * 1024 * 1024,
        backupCount=5,
        encoding='utf-8',
    )
    file_handler.setLevel(log_level)
    file_handler.setFormatter(logging.Formatter(log_format))
    root_logger.addHandler(file_handler)

    root_logger.setLevel(log_level)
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
            await asyncio.sleep(10)
            force = await get_setting('force_parsing', 'false')
            if force == 'true':
                logger.info("🚀 Принудительный запуск парсинга по запросу из веб-интерфейса")
                await self.parsing_scheduler.force_parse(pages=3)
                await set_setting('force_parsing', 'false')
                logger.info("✅ Принудительный парсинг завершён, флаг сброшен")

    def _check_cookies_unique(self, accounts) -> None:
        """
        Sanity check: не загружены ли одинаковые cookies под разные аккаунты.
        Читает hhul из каждого файла cookies и логирует коллизии.
        """
        logger = logging.getLogger(__name__)
        hhul_map = {}  # hhul → "account_id (tg_username)"

        for acc in accounts:
            cookies_file = Path(settings.COOKIES_DIR) / f"{acc.tg_username}.txt"
            if not cookies_file.exists():
                continue
            try:
                with open(cookies_file, encoding="utf-8") as f:
                    for line in f:
                        parts = line.strip().split("\t")
                        if len(parts) >= 7 and parts[5] == "hhul":
                            hhul = parts[6].strip()
                            if not hhul:
                                continue
                            label = f"{acc.id} ({acc.tg_username})"
                            if hhul in hhul_map:
                                logger.error(
                                    f"❌ КРИТИЧНО: cookies {label} и {hhul_map[hhul]} "
                                    f"имеют одинаковый hhul={hhul[:8]}..."
                                )
                            else:
                                hhul_map[hhul] = label
                            break
            except Exception as e:
                logger.warning(f"Не удалось прочитать cookies {cookies_file}: {e}")

        if hhul_map and len(hhul_map) < len(accounts):
            logger.warning(
                f"⚠️ Найдено {len(hhul_map)} уникальных hhul для {len(accounts)} аккаунтов. "
                "Проверьте файлы cookies!"
            )
        else:
            logger.info(f"✅ Cookies проверены: {len(hhul_map)} уникальных hhul")

    async def start(self):
        logger = logging.getLogger(__name__)
        logger.info("Starting worker")
        await init_db()
        await self.browser_manager.start()

        # --- Парсинг-контекст ---
        parsing_proxy = None
        if settings.PROXY_SERVER:
            parsing_proxy = {"server": settings.PROXY_SERVER}
            if settings.PROXY_USERNAME:
                parsing_proxy["username"] = settings.PROXY_USERNAME
            if settings.PROXY_PASSWORD:
                parsing_proxy["password"] = settings.PROXY_PASSWORD
            logger.info(f"Parsing will use proxy {settings.PROXY_SERVER}")

        parsing_cookies = getattr(settings, 'PARSING_COOKIES_FILE', None)
        self.parsing_context = await self.browser_manager.create_context(
            cookies_source=parsing_cookies,
            proxy=parsing_proxy,
        )

        self.parsing_scheduler = ParsingScheduler(self.parsing_context)
        self.parsing_task = self._spawn("parsing", self.parsing_scheduler.run())
        self.force_parsing_task = self._spawn("force-parsing", self._check_force_parsing())

        # --- Аккаунты ---
        async with AsyncSessionLocal() as session:
            accounts = await AccountRepository(session).list_all(only_enabled=True)

        if settings.RESPONSES_ENABLED:
            logger.info(f"Responses ENABLED. Found {len(accounts)} enabled accounts.")

            # Sanity check — не одинаковые ли cookies
            self._check_cookies_unique(accounts)

            for acc in accounts:
                cookies_file = Path(settings.COOKIES_DIR) / f"{acc.tg_username}.txt"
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

                context = await self.browser_manager.create_context(
                    cookies_source=str(cookies_file),
                    proxy=proxy,
                )
                worker = AccountWorker(
                    account=acc,
                    browser_context=context,
                    template=self.template,
                    browser_manager=self.browser_manager,
                )
                self.account_workers.append(worker)
                self.worker_tasks.append(
                    self._spawn(f"account-{acc.id}", worker.run())
                )
        else:
            logger.info("Responses DISABLED. No account workers started.")

        self.daily_planner_task = self._spawn("daily-planner", self._daily_planner_loop())
        self.maintenance_task = self._spawn("maintenance", self._maintenance_loop())
        self.heartbeat_task = self._spawn("heartbeat", self._heartbeat_loop())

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
                        existing = await state_repo.get_for_today(acc.id, today)
                        if existing:
                            continue
                        cfg = effective_settings(acc, settings)
                        limit = generate_daily_limit(
                            cfg["daily_limit_min"], cfg["daily_limit_max"]
                        )
                        pauses = generate_pauses(
                            cfg["work_start_hour"], cfg["work_start_minute"],
                            cfg["work_end_hour"], cfg["work_end_minute"],
                            cfg["pause_count"],
                            cfg["pause_min_minutes"], cfg["pause_max_minutes"],
                            cfg["min_gap_minutes"],
                        )
                        data = {
                            'daily_limit': limit,
                            'pauses': pauses,
                            'done_count': 0,
                            'status': 'pending',
                            'manual_override': False,
                        }
                        await state_repo.create_or_update(acc.id, today, data)
                        logger.info(f"Account {acc.id}: limit={limit}")

                await self._cleanup_old_vacancies()
        except asyncio.CancelledError:
            logger.info("Daily planner loop cancelled")
            raise

    async def _maintenance_loop(self):
        """Обслуживание логов: ретеншен + архив responses, раз в сутки."""
        logger = logging.getLogger(__name__)
        while not self.stop_event.is_set():
            try:
                result = await asyncio.to_thread(
                    prune_logs,
                    logs_dir=settings.LOGS_DIR,
                    archive_responses_dir=settings.RESPONSES_ARCHIVE_DIR,
                    max_age_days=settings.LOG_MAX_AGE_DAYS,
                    max_total_bytes=settings.LOG_MAX_TOTAL_BYTES,
                )
                logger.info("Логи: %s", result)
            except Exception:
                logger.exception("Ошибка обслуживания логов")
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
        end_time = asyncio.get_running_loop().time() + seconds
        while not self.stop_event.is_set():
            remaining = end_time - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            await asyncio.sleep(min(remaining, 10))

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
                  self.heartbeat_task]:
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
