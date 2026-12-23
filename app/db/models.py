# app/db/models.py

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import declarative_base

from app.db.sql_defaults import utcnow
from app.utils.time_utils import utc_now_naive

Base = declarative_base()


class Vacancy(Base):
    __tablename__ = 'vacancies'

    hh_id = Column(String, primary_key=True)  # ID с hh.ru
    title = Column(String, nullable=False)
    url = Column(String, nullable=False)
    salary_text = Column(String, nullable=True)
    experience_min = Column(Integer, nullable=True)
    experience_max = Column(Integer, nullable=True)
    work_format = Column(String, nullable=True)
    skills = Column(JSON, nullable=True)  # список навыков в JSON
    created_at = Column(DateTime, server_default=utcnow())
    is_actual = Column(Boolean, nullable=False, server_default='true')  # или default=True
    # NOT NULL + server_default обязательны: legacy-строки с NULL выпадали
    # из выборки (`NULL < MAX_USES` → UNKNOWN), см. миграцию 0004.
    used_count = Column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    description = Column(Text, nullable=True)  # полное описание вакансии
    score = Column(Integer, nullable=False, default=0, server_default=text("0"))
    level = Column(String(20), nullable=False, default='regular')

    __table_args__ = (
        Index('ix_vacancies_actual_created', 'is_actual', 'created_at'),
        CheckConstraint(
            'used_count >= 0', name='ck_vacancies_used_count_non_negative'
        ),
        CheckConstraint('score >= 0', name='ck_vacancies_score_non_negative'),
    )


# app/db/models.py

class Account(Base):
    __tablename__ = 'accounts'

    id = Column(BigInteger, primary_key=True)  # tg_id
    tg_username = Column(String, unique=True, nullable=True)
    resume_id = Column(String, nullable=False)
    created_at = Column(DateTime, server_default=utcnow())
    updated_at = Column(
        DateTime, server_default=utcnow(), onupdate=utcnow(), nullable=False
    )

    # --- Активация ---
    is_enabled = Column(Boolean, default=True, server_default='true')

    # --- Прокси (пусто = fallback на глобальный из settings) ---
    proxy_server = Column(String, nullable=True)
    proxy_username = Column(String, nullable=True)
    proxy_password = Column(String, nullable=True)

    # --- Рабочее расписание ---
    work_start_hour = Column(Integer, nullable=True)  # NULL = брать из settings
    work_start_minute = Column(Integer, nullable=True)
    work_end_hour = Column(Integer, nullable=True)
    work_end_minute = Column(Integer, nullable=True)

    # --- Паузы ---
    pause_count = Column(Integer, nullable=True)
    pause_min_minutes = Column(Integer, nullable=True)
    pause_max_minutes = Column(Integer, nullable=True)
    min_gap_minutes = Column(Integer, nullable=True)

    # --- Дневной лимит ---
    daily_limit_min = Column(Integer, nullable=True)
    daily_limit_max = Column(Integer, nullable=True)

    # --- Замороженный отпечаток persistent-профиля (миграция 0005) ---
    profile_version = Column(String(64), nullable=True)
    profile_fingerprint = Column(JSON, nullable=True)


class AccountVacancy(Base):
    __tablename__ = 'account_vacancy'

    account_id = Column(BigInteger, ForeignKey('accounts.id'), primary_key=True)
    hh_id = Column(String, ForeignKey('vacancies.hh_id'), primary_key=True)
    responded = Column(Boolean, default=False)
    response_status = Column(String, nullable=True)
    response_date = Column(DateTime, nullable=True)
    created_at = Column(DateTime, server_default=utcnow())
    manual_confirmed = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    cooldown_until = Column(DateTime, nullable=True)

    __table_args__ = (
        Index('ix_account_vacancy_account_date', 'account_id', 'response_date'),
        Index('ix_account_vacancy_hh_status', 'hh_id', 'response_status'),
        Index('ix_account_vacancy_account_status_date', 'account_id', 'response_status', 'response_date'),
    )


class ResponseError(Base):
    """Ошибки при откликах"""
    __tablename__ = 'response_errors'

    id = Column(Integer, primary_key=True)
    account_id = Column(BigInteger, ForeignKey('accounts.id'), nullable=False)
    vacancy_id = Column(String, ForeignKey('vacancies.hh_id'), nullable=False)
    error_text = Column(String, nullable=False)
    error_type = Column(String, nullable=True)  # канонический ResponseErrorType (app/hh_client/error_types.py)
    created_at = Column(DateTime, server_default=utcnow())
    reported = Column(Boolean, default=False)  # отправлено ли пользователю
    reported_at = Column(DateTime, nullable=True)  # когда отрепортили
    artifacts_json = Column(JSON, nullable=True)
    resolved_at = Column(DateTime, nullable=True)
    resolution = Column(String(32), nullable=True)
    resolution_note = Column(Text, nullable=True)

    __table_args__ = (
        Index('ix_response_errors_account_created', 'account_id', 'created_at'),
        Index('ix_response_errors_unconfirmed_queue', 'error_type', 'resolved_at', 'created_at'),
    )


class AccountDailyState(Base):
    """Ежедневное состояние аккаунта: лимит, выполнено, паузы"""
    __tablename__ = 'account_daily_state'

    id = Column(Integer, primary_key=True)
    account_id = Column(BigInteger, ForeignKey('accounts.id'), nullable=False)
    date = Column(Date, nullable=False)  # день, к которому относится состояние
    daily_limit = Column(Integer, nullable=False)  # сколько нужно сделать сегодня
    done_count = Column(Integer, default=0)  # сколько уже сделано
    pauses = Column(JSON, nullable=False)  # список пауз: [{"start": "HH:MM", "end": "HH:MM"}, ...]
    status = Column(String, default='pending')  # pending, active, paused, completed
    pause_until = Column(DateTime, nullable=True)  # если в паузе, до какого момента
    completed_at = Column(DateTime, nullable=True)  # когда завершён день (достигнут лимит или конец дня)
    last_updated = Column(DateTime, server_default=utcnow(), onupdate=utcnow())
    manual_override = Column(Boolean, default=False, server_default='false')

    # Индексы для быстрого поиска
    __table_args__ = (
        # уникальность: один аккаунт на дату
        UniqueConstraint('account_id', 'date', name='uq_account_daily_state'),
    )


class ParsingLog(Base):
    """Лог сессий парсинга"""
    __tablename__ = 'parsing_log'

    id = Column(Integer, primary_key=True)
    window_index = Column(Integer)  # 0,1,2 (какое окно)
    started_at = Column(DateTime, nullable=False)
    finished_at = Column(DateTime, nullable=True)
    vacancies_found = Column(Integer, default=0)
    status = Column(String, nullable=False)  # success, failed
    error = Column(String, nullable=True)
    # Классификация сбоя для метрик/алертов: не парсим error-текст.
    error_type = Column(String, nullable=True)  # код класса (LAYOUT_DRIFT_ERROR_TYPE)
    selector = Column(String, nullable=True)  # ожидаемый селектор реестра

    __table_args__ = (
        Index('ix_parsing_log_window_started', 'window_index', 'started_at'),
    )


class ParsingProgress(Base):
    __tablename__ = 'parsing_progress'
    id = Column(Integer, primary_key=True)
    search_url = Column(String, nullable=False, unique=True)  # или хеш, но для простоты сам URL
    last_page = Column(Integer, default=0)  # номер последней успешно обработанной страницы (0 – ещё не начинали)
    updated_at = Column(DateTime, server_default=utcnow(), onupdate=utcnow())


class FilteredOutVacancy(Base):
    __tablename__ = 'filtered_out_vacancies'
    hh_id = Column(String, primary_key=True)
    title = Column(String, nullable=False)
    url = Column(String, nullable=False)
    filter_reason = Column(String, nullable=True)
    created_at = Column(DateTime, server_default=utcnow())


class SearchFilter(Base):
    """Сохранённые ссылки-фильтры для парсинга вакансий."""
    __tablename__ = "search_filters"

    id = Column(Integer, primary_key=True)
    name = Column(String(255), nullable=False)
    url = Column(Text, nullable=False)
    is_active = Column(Boolean, nullable=False, default=False, index=True)
    created_at = Column(DateTime, nullable=False, default=utc_now_naive)

    def __repr__(self):
        return f"<SearchFilter(id={self.id}, name={self.name!r}, active={self.is_active})>"


class SelectorBreaker(Base):
    """Предохранитель дрейфа селектора (парсинг/отклик)."""

    __tablename__ = "selector_breaker"

    id = Column(Integer, primary_key=True)
    subsystem = Column(String(32), nullable=False)  # parsing | response
    selector = Column(String(255), nullable=False)
    status = Column(String(16), nullable=False)  # open | closed
    reason = Column(Text, nullable=False)
    triggered_at = Column(DateTime, nullable=False, server_default=utcnow())
    reset_at = Column(DateTime, nullable=True)
    reset_by = Column(String(255), nullable=True)
    reset_note = Column(Text, nullable=True)
    # Счётчик подряд идущих дрейфов для порога; состояние в БД переживает рестарт.
    drift_count = Column(Integer, nullable=False, default=0, server_default=text("0"))

    __table_args__ = (
        Index(
            "uq_selector_breaker_open_subsystem_selector",
            "subsystem",
            "selector",
            unique=True,
            postgresql_where=text("status = 'open'"),
            sqlite_where=text("status = 'open'"),
        ),
        Index("ix_selector_breaker_subsystem_status", "subsystem", "status"),
    )


class VacancyLease(Base):
    """Координация выдачи вакансий между аккаунтами (issue #9)."""

    __tablename__ = "vacancy_lease"

    hh_id = Column(String, ForeignKey("vacancies.hh_id"), primary_key=True)
    allocation_bucket = Column(
        String(16), nullable=False, default="unassigned", server_default=text("'unassigned'")
    )
    bucket_date_msk = Column(Date, nullable=True)
    reserved_until = Column(DateTime, nullable=True)
    claimed_by_account_id = Column(BigInteger, ForeignKey("accounts.id"), nullable=True)
    claimed_at = Column(DateTime, nullable=True)
    claim_lease_until = Column(DateTime, nullable=True)
    next_attempt_at = Column(DateTime, nullable=True)
    attempt_count = Column(Integer, nullable=False, default=0, server_default=text("0"))
    confirmed_success_count = Column(Integer, nullable=False, default=0, server_default=text("0"))
    last_attempt_at = Column(DateTime, nullable=True)
    last_attempt_account_id = Column(BigInteger, ForeignKey("accounts.id"), nullable=True)
    manual_review = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    manual_review_reason = Column(Text, nullable=True)
    manual_review_decided_at = Column(DateTime, nullable=True)
    manual_review_decided_by = Column(String(255), nullable=True)

    __table_args__ = (
        CheckConstraint("attempt_count >= 0", name="ck_vacancy_lease_attempt_count_non_negative"),
        CheckConstraint(
            "confirmed_success_count >= 0",
            name="ck_vacancy_lease_confirmed_success_count_non_negative",
        ),
        Index("ix_vacancy_lease_bucket", "allocation_bucket", "bucket_date_msk"),
        Index("ix_vacancy_lease_claimed_by", "claimed_by_account_id", "claim_lease_until"),
        Index("ix_vacancy_lease_next_attempt_at", "next_attempt_at"),
    )


class Setting(Base):
    __tablename__ = 'settings'
    key = Column(String, primary_key=True)
    value = Column(String)


class AccountAllocationSettings(Base):
    """Per-account allocation settings (issue #13)."""

    __tablename__ = "account_allocation_settings"

    account_id = Column(BigInteger, ForeignKey("accounts.id"), primary_key=True)
    daily_limit = Column(Integer, nullable=True)
    created_at = Column(DateTime, nullable=False, default=utc_now_naive)
    updated_at = Column(DateTime, nullable=False, default=utc_now_naive, onupdate=utc_now_naive)
    updated_by = Column(String(255), nullable=True)

    __table_args__ = (
        CheckConstraint("daily_limit >= 0", name="ck_account_allocation_settings_daily_limit_non_negative"),
        CheckConstraint("daily_limit <= 100000", name="ck_account_allocation_settings_daily_limit_max"),
    )


class GlobalAllocationSettings(Base):
    """Global allocation settings singleton (issue #13)."""

    __tablename__ = "global_allocation_settings"

    id = Column(Integer, primary_key=True)
    secondary_allocation_percent = Column(Integer, nullable=False)
    tertiary_allocation_percent = Column(Integer, nullable=False)
    reserve_ttl_days = Column(Integer, nullable=False)
    created_at = Column(DateTime, nullable=False, default=utc_now_naive)
    updated_at = Column(DateTime, nullable=False, default=utc_now_naive, onupdate=utc_now_naive)
    updated_by = Column(String(255), nullable=True)

    __table_args__ = (
        CheckConstraint("secondary_allocation_percent >= 30 AND secondary_allocation_percent <= 40", name="ck_global_alloc_secondary_pct"),
        CheckConstraint("tertiary_allocation_percent >= 30 AND tertiary_allocation_percent <= 40", name="ck_global_alloc_tertiary_pct"),
        CheckConstraint("(100 - secondary_allocation_percent - tertiary_allocation_percent) >= 20 AND (100 - secondary_allocation_percent - tertiary_allocation_percent) <= 40", name="ck_global_alloc_reserve_pct"),
        CheckConstraint("reserve_ttl_days >= 7 AND reserve_ttl_days <= 14", name="ck_global_alloc_ttl_days"),
        CheckConstraint("id = 1", name="ck_global_alloc_singleton"),
    )


class AccountAllocationAudit(Base):
    """Append-only audit for allocation settings changes (issue #13)."""

    __tablename__ = "account_allocation_audit"

    id = Column(Integer, primary_key=True, autoincrement=True)
    created_at = Column(DateTime, nullable=False, default=utc_now_naive)
    actor = Column(String(255), nullable=True)
    account_id = Column(BigInteger, ForeignKey("accounts.id"), nullable=True)
    entity = Column(String(64), nullable=False)
    old_value = Column(JSON, nullable=True)
    new_value = Column(JSON, nullable=True)
    comment = Column(Text, nullable=True)

    __table_args__ = (
        Index("ix_account_allocation_audit_created_at", "created_at"),
        Index("ix_account_allocation_audit_account_id", "account_id", "created_at"),
    )


class AllocationEvent(Base):
    """Append-only allocation/reserve events for #14 metrics (issue #13)."""

    __tablename__ = "allocation_events"

    id = Column(Integer, primary_key=True, autoincrement=True)
    hh_id = Column(String, ForeignKey("vacancies.hh_id"), nullable=False)
    account_id = Column(BigInteger, ForeignKey("accounts.id"), nullable=True)
    event_type = Column(String(32), nullable=False)
    bucket = Column(String(16), nullable=True)
    bucket_date_msk = Column(Date, nullable=True)
    created_at = Column(DateTime, nullable=False, default=utc_now_naive)
    payload = Column(JSON, nullable=True)

    __table_args__ = (
        Index("ix_allocation_events_created_at", "created_at"),
        Index("ix_allocation_events_hh_id", "hh_id", "created_at"),
        Index("ix_alloc_events_type_bucket_day", "event_type", "bucket", "bucket_date_msk", "created_at"),
    )


class AlertState(Base):
    """Cooldown/dedup state for alerts (issue #14)."""

    __tablename__ = "alert_state"

    alert_type = Column(String(64), primary_key=True)
    dedup_key = Column(String(255), nullable=True)
    last_sent_at = Column(DateTime, nullable=True)
    cooldown_until = Column(DateTime, nullable=True)
    last_payload = Column(JSON, nullable=True)
    updated_at = Column(DateTime, nullable=False, default=utc_now_naive, onupdate=utc_now_naive)
