from typing import Literal, Optional

from pydantic import PostgresDsn
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        # Устаревшие переменные в .env (например, от удалённого бота)
        # не должны ронять старт приложения.
        extra="ignore",
    )

    RESPONSES_ENABLED: bool = True  # по умолчанию включено

    # База данных (оставляем, если нужна для других целей)
    DB_HOST: str = "localhost"
    DB_PORT: int = 5432
    DB_NAME: str = "hhparser"
    DB_USER: str = "user"
    DB_PASSWORD: str = "pass"
    DB_DSN: Optional[PostgresDsn] = None

    # Параметры парсинга
    HH_SEARCH_URL: str = "https://hh.ru/search/vacancy?text=Python+Developer&area=1"
    MAX_CONCURRENT: int = 5
    PAGES_PER_WINDOW: int = 3

    # Cookies и шаблон
    MESSAGE_TEMPLATE_FILE: str = "app/message_template.txt"
    RESUME_ID: str = ""
    TG_USERNAME: str = ""
    # Основной аккаунт: cookies/<username>.txt — один файл и для парсинга,
    # и для откликов. Если PRIMARY_ACCOUNT_USERNAME пуст, берётся TG_USERNAME
    # без @, иначе первый включённый аккаунт из БД.
    PRIMARY_ACCOUNT_USERNAME: Optional[str] = None
    # Явный путь к файлу cookies парсинга (переопределяет выбор основного аккаунта).
    PARSING_COOKIES_FILE: str = ""
    COOKIES_DIR: str = "cookies"
    # Как часто проверять изменение файлов cookies (секунды).
    COOKIE_RELOAD_INTERVAL_SECONDS: int = 15
    # За сколько дней до истечения ключевых cookies (hhul/hhtoken) писать warning.
    COOKIE_EXPIRY_WARN_DAYS: int = 14
    # Одинаковый hhul в cookies разных аккаунтов: warn — только лог,
    # fail — остановить старт (аккаунты будут мешать друг другу).
    COOKIES_DUPLICATE_POLICY: Literal["warn", "fail"] = "warn"

    # Playwright
    PLAYWRIGHT_HEADLESS: bool = True
    # Persistent-профили Chromium (по одному каталогу на аккаунт/профиль).
    PROFILES_DIR: str = "profiles"

    # Параметры рабочего дня и пауз
    WORK_START_HOUR: int = 9
    WORK_START_MINUTE: int = 13
    WORK_END_HOUR: int = 18
    WORK_END_MINUTE: int = 41
    PAUSE_COUNT: int = 3
    PAUSE_MIN_MINUTES: int = 30
    PAUSE_MAX_MINUTES: int = 60
    MIN_GAP_MINUTES: int = 10
    DAILY_LIMIT_MIN: int = 97
    DAILY_LIMIT_MAX: int = 156

    # Не тратить отклики на вакансии, где другой аккаунт уже получил test_required
    SKIP_TEST_REQUIRED_BY_OTHERS: bool = True
    RESPOND_TO_OTHER_COUNTRY: bool = True

    # Прокси (опционально)
    PROXY_SERVER: Optional[str] = None  # например "http://proxy.example.com:8080"
    PROXY_USERNAME: Optional[str] = None
    PROXY_PASSWORD: Optional[str] = None

    DAILY_PARSING_LIMIT: int = 200
    # Cooldown парсинга после captcha/HTTP 429: экспоненциально от base до max.
    PARSING_BLOCK_BASE_COOLDOWN_SECONDS: int = 900
    PARSING_BLOCK_MAX_COOLDOWN_SECONDS: int = 4 * 3600
    # Предохранитель дрейфа: N подряд layout_drift одного критического селектора.
    SELECTOR_DRIFT_BREAKER_THRESHOLD: int = 3
    VACANCY_TTL_DAYS: int = 45
    MAX_USES_PER_VACANCY: int = 3
    SUCCESS_FOLLOWUP_COOLDOWN_HOURS: int = 72
    ACCOUNT_VACANCY_COOLDOWN_HOURS: int = 24

    # Issue #12: daily buckets over remainder R (after primary). Reserve = 100-secondary-tertiary.
    SECONDARY_ALLOCATION_PERCENT: int = 35
    TERTIARY_ALLOCATION_PERCENT: int = 35
    RESERVE_TTL_DAYS: int = 10
    ERROR_REPORT_HOUR: int = 19
    ERROR_REPORT_MINUTE: int = 0
    # Пусто = писать rejected-логи в LOGS_DIR (не разъезжается при смене каталога).
    REJECTED_LOGS_DIR: str = ""
    RESPONSES_ARCHIVE_DIR: str = "../job_helper_responses_logs"
    PENDING_TTL_MINUTES: int = 15
    # Сколько раз пробуем отклик, если Playwright упал с исключением.
    MAX_RESPONSE_ATTEMPTS: int = 3
    # Короткая claim-аренда на время реальной попытки отклика (issue #10).
    CLAIM_LEASE_MINUTES: int = 45

    # --- Alerts / Telegram notifier (issue #14) ---
    ALERTS_ENABLED: bool = False
    TELEGRAM_BOT_TOKEN: Optional[str] = None
    TELEGRAM_CHAT_ID: Optional[str] = None
    ALERT_COOLDOWN_MINUTES: int = 60
    ALERT_DRIFT_WINDOW_MINUTES: int = 15
    ALERT_DRIFT_LAYOUT_THRESHOLD: int = 3
    ALERT_UNCONFIRMED_WINDOW_HOURS: int = 24
    ALERT_UNCONFIRMED_MIN_ATTEMPTS: int = 5
    ALERT_UNCONFIRMED_SHARE_THRESHOLD: float = 0.10

    # Логирование и ретеншен
    LOG_LEVEL: str = "INFO"
    LOG_JSON: bool = False  # true — структурные JSON-логи (для сборщиков)
    LOGS_DIR: str = "logs"
    LOG_MAX_AGE_DAYS: int = 21  # fallback для категорий без своего TTL
    LOG_DEBUG_MAX_AGE_DAYS: int = 7
    LOG_RESPONSES_MAX_AGE_DAYS: int = 90
    LOG_MAX_TOTAL_BYTES: int = 1024 ** 3  # 1 ГБ
    HEARTBEAT_FILE: str = "logs/heartbeat"
    HEARTBEAT_MAX_AGE: int = 120


    @property
    def database_dsn(self) -> PostgresDsn:
        if self.DB_DSN:
            return self.DB_DSN
        return PostgresDsn.build(
            scheme="postgresql+asyncpg",
            username=self.DB_USER,
            password=self.DB_PASSWORD,
            host=self.DB_HOST,
            port=self.DB_PORT,
            path=self.DB_NAME,
        )


settings = Settings()
