# tests/test_migrations_pg.py
"""Проверки миграций на реальном PostgreSQL.

Запуск:
    $env:HH_TEST_PG_URL="postgresql+asyncpg://user:pass@localhost:5432/hhparser_test"
    pytest -m pg -q

Без HH_TEST_PG_URL все тесты пропускаются (см. tests/conftest.py).
Тесты разрушают схему public в тестовой БД — используйте только отдельную БД.
"""
import asyncio
import os

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.db.models import Base

pytestmark = pytest.mark.pg

URL = os.environ.get("HH_TEST_PG_URL", "")
EXPECTED_INDEXES = {
    "ix_vacancies_actual_created",
    "ix_account_vacancy_account_date",
    "ix_account_vacancy_hh_status",
    "ix_response_errors_account_created",
    "ix_parsing_log_window_started",
}


@pytest.fixture
def alembic_cfg():
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", URL)
    return cfg


def _dsn() -> str:
    return URL.replace("postgresql+asyncpg://", "postgresql://")


async def _reset_schema() -> None:
    import asyncpg

    conn = await asyncpg.connect(_dsn())
    try:
        await conn.execute("DROP SCHEMA public CASCADE")
        await conn.execute("CREATE SCHEMA public")
    finally:
        await conn.close()


async def _scalar(sql: str):
    eng = create_async_engine(URL, poolclass=None)
    try:
        async with eng.connect() as conn:
            result = await conn.execute(text(sql))
            return result.scalar()
    finally:
        await eng.dispose()


async def _execute(sql: str, **params) -> None:
    eng = create_async_engine(URL, poolclass=None)
    try:
        async with eng.begin() as conn:
            await conn.execute(text(sql), params)
    finally:
        await eng.dispose()


async def _index_names() -> set[str]:
    eng = create_async_engine(URL, poolclass=None)
    try:
        async with eng.connect() as conn:
            result = await conn.execute(text(
                "SELECT indexname FROM pg_indexes WHERE schemaname = 'public'"
            ))
            return {row[0] for row in result}
    finally:
        await eng.dispose()


async def _table_column_diffs() -> list:
    from alembic.operations import ops

    eng = create_async_engine(URL, poolclass=None)
    try:
        async with eng.connect() as conn:
            def _compare(sync_conn):
                ctx = MigrationContext.configure(
                    sync_conn, opts={"compare_type": False}
                )
                return compare_metadata(ctx, Base.metadata)

            diffs = await conn.run_sync(_compare)
    finally:
        await eng.dispose()

    def _is_table_or_column(diff) -> bool:
        cmd = diff[0]
        if isinstance(cmd, str):
            return cmd in {
                "add_table", "remove_table", "add_column", "remove_column"
            }
        return isinstance(cmd, (ops.AddTableOp, ops.DropTableOp,
                                ops.AddColumnOp, ops.DropColumnOp))

    return [d for d in diffs if _is_table_or_column(d)]


def test_upgrade_head_creates_schema_and_indexes(alembic_cfg):
    asyncio.run(_reset_schema())
    command.upgrade(alembic_cfg, "head")

    script = ScriptDirectory.from_config(alembic_cfg)
    assert asyncio.run(_scalar("SELECT version_num FROM alembic_version")) \
        == script.get_current_head()

    idx = asyncio.run(_index_names())
    assert EXPECTED_INDEXES <= idx

    # baseline + миграции покрывают все модели (без таблиц/колонок в обе стороны)
    assert asyncio.run(_table_column_diffs()) == []


def test_msk_conversion_shifts_historical_values(alembic_cfg):
    asyncio.run(_reset_schema())
    command.upgrade(alembic_cfg, "0001_baseline")

    # Историческая запись в MSK-naive: +3 часа к текущему UTC.
    asyncio.run(_execute(
        """
        INSERT INTO parsing_log (window_index, started_at, status)
        VALUES (0, (now() AT TIME ZONE 'UTC') + INTERVAL '3 hours', 'success')
        """
    ))

    command.upgrade(alembic_cfg, "0002_msk_to_utc")

    hours = asyncio.run(_scalar(
        """
        SELECT EXTRACT(EPOCH FROM (
            started_at - (now() AT TIME ZONE 'UTC')
        )) / 3600.0
        FROM parsing_log ORDER BY id DESC LIMIT 1
        """
    ))
    assert abs(float(hours)) < 0.1, f"сдвиг не применён: {hours} ч"


def _run_migrate_subprocess():
    """Запуск настоящего app.db.migrate отдельным процессом на тестовой БД."""
    import subprocess
    import sys
    from pathlib import Path
    from urllib.parse import urlsplit

    parts = urlsplit(_dsn())
    env = os.environ.copy()
    env.pop("DB_DSN", None)
    env.update({
        "DB_HOST": parts.hostname or "localhost",
        "DB_PORT": str(parts.port or 5432),
        "DB_NAME": parts.path.lstrip("/"),
        "DB_USER": parts.username or "",
        "DB_PASSWORD": parts.password or "",
    })
    repo_root = Path(__file__).resolve().parents[1]
    return subprocess.run(
        [sys.executable, "-m", "app.db.migrate"],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )


def test_migrate_stamps_head_for_create_all_schema(alembic_cfg):
    """Схема от create_all актуальными моделями: migrate штампует head, без дублей."""
    asyncio.run(_reset_schema())

    async def _create_all():
        eng = create_async_engine(URL)
        try:
            async with eng.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
        finally:
            await eng.dispose()

    asyncio.run(_create_all())

    result = _run_migrate_subprocess()
    assert result.returncode == 0, result.stdout + result.stderr

    script = ScriptDirectory.from_config(alembic_cfg)
    assert asyncio.run(_scalar("SELECT version_num FROM alembic_version")) \
        == script.get_current_head()
    assert asyncio.run(_table_column_diffs()) == []


def test_migrate_stamps_baseline_and_converts_historical_msk(alembic_cfg):
    """Схема снимка 0001 без alembic_version: migrate ставит baseline и конвертирует MSK."""
    asyncio.run(_reset_schema())
    command.upgrade(alembic_cfg, "0001_baseline")
    asyncio.run(_execute("DROP TABLE alembic_version"))

    # Историческая запись в MSK-naive: +3 часа к текущему UTC.
    asyncio.run(_execute(
        """
        INSERT INTO parsing_log (window_index, started_at, status)
        VALUES (0, (now() AT TIME ZONE 'UTC') + INTERVAL '3 hours', 'success')
        """
    ))

    result = _run_migrate_subprocess()
    assert result.returncode == 0, result.stdout + result.stderr

    script = ScriptDirectory.from_config(alembic_cfg)
    assert asyncio.run(_scalar("SELECT version_num FROM alembic_version")) \
        == script.get_current_head()

    hours = asyncio.run(_scalar(
        """
        SELECT EXTRACT(EPOCH FROM (
            started_at - (now() AT TIME ZONE 'UTC')
        )) / 3600.0
        FROM parsing_log ORDER BY id DESC LIMIT 1
        """
    ))
    assert abs(float(hours)) < 0.1, f"сдвиг не применён: {hours} ч"


def test_downgrade_to_base_drops_schema(alembic_cfg):
    asyncio.run(_reset_schema())
    command.upgrade(alembic_cfg, "head")
    command.downgrade(alembic_cfg, "base")

    has_vacancies = asyncio.run(_scalar(
        "SELECT to_regclass('public.vacancies') IS NOT NULL"
    ))
    assert has_vacancies is False

def _column_meta(column: str) -> tuple[str, str | None]:
    raw = asyncio.run(_scalar(
        "SELECT is_nullable || '|' || coalesce(column_default, '') "
        "FROM information_schema.columns "
        f"WHERE table_name = 'vacancies' AND column_name = '{column}'"
    ))
    is_nullable, _, default = str(raw).partition("|")
    return is_nullable, default or None


def test_counters_are_not_null_with_zero_default(alembic_cfg):
    asyncio.run(_reset_schema())
    command.upgrade(alembic_cfg, "head")

    for column in ("used_count", "score"):
        is_nullable, default = _column_meta(column)
        assert is_nullable == "NO", f"{column} всё ещё nullable"
        assert default == "0", f"{column}: неожиданный default {default!r}"

    checks = asyncio.run(_scalar(
        "SELECT count(*) FROM pg_constraint WHERE contype = 'c' AND conname IN ("
        "'ck_vacancies_used_count_non_negative', 'ck_vacancies_score_non_negative')"
    ))
    assert int(checks) == 2

    # server_default срабатывает на raw-insert без счётчиков
    asyncio.run(_execute(
        "INSERT INTO vacancies (hh_id, title, url, level) "
        "VALUES ('defaults', 't', 'u', 'regular')"
    ))
    assert asyncio.run(_scalar(
        "SELECT used_count + score FROM vacancies WHERE hh_id = 'defaults'"
    )) == 0

    with pytest.raises(Exception, match="null value"):
        asyncio.run(_execute(
            "INSERT INTO vacancies (hh_id, title, url, level, used_count) "
            "VALUES ('null-counter', 't', 'u', 'regular', NULL)"
        ))
    with pytest.raises(Exception, match="ck_vacancies_used_count_non_negative"):
        asyncio.run(_execute(
            "INSERT INTO vacancies (hh_id, title, url, level, used_count) "
            "VALUES ('negative-counter', 't', 'u', 'regular', -1)"
        ))


async def _insert_vacancy_under_msk_session() -> None:
    eng = create_async_engine(URL, poolclass=None)
    try:
        async with eng.begin() as conn:
            await conn.execute(text("SET TIME ZONE 'Europe/Moscow'"))
            await conn.execute(text(
                "INSERT INTO vacancies (hh_id, title, url, level) "
                "VALUES ('tz-check', 't', 'u', 'regular')"
            ))
    finally:
        await eng.dispose()


def test_created_at_default_is_utc_even_in_moscow_session(alembic_cfg):
    """Raw-insert в сессии Europe/Moscow: created_at должен быть naive UTC."""
    asyncio.run(_reset_schema())
    command.upgrade(alembic_cfg, "head")
    asyncio.run(_insert_vacancy_under_msk_session())

    hours = asyncio.run(_scalar(
        "SELECT EXTRACT(EPOCH FROM (created_at - (now() AT TIME ZONE 'UTC'))) / 3600.0 "
        "FROM vacancies WHERE hh_id = 'tz-check'"
    ))
    assert abs(float(hours)) < 0.1, f"created_at не UTC: сдвиг {hours} ч"

def test_0005_adds_profile_columns_and_preserves_accounts(alembic_cfg):
    """Миграция 0005 добавляет колонки профиля, не теряя существующие аккаунты."""
    asyncio.run(_reset_schema())
    command.upgrade(alembic_cfg, "0004_utc_defaults")
    asyncio.run(_execute(
        "INSERT INTO accounts (id, tg_username, resume_id) "
        "VALUES (42, 'user42', 'resume42')"
    ))

    command.upgrade(alembic_cfg, "head")

    cols = asyncio.run(_scalar(
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_name = 'accounts' "
        "AND column_name IN ('profile_version', 'profile_fingerprint')"
    ))
    assert int(cols) == 2
    row = asyncio.run(_scalar(
        "SELECT resume_id FROM accounts WHERE id = 42"
    ))
    assert row == "resume42"
    assert asyncio.run(_scalar(
        "SELECT profile_version IS NULL AND profile_fingerprint IS NULL "
        "FROM accounts WHERE id = 42"
    )) is True


def test_0006_adds_parsing_log_drift_columns_without_data_loss(alembic_cfg):
    """Миграция 0006 добавляет nullable error_type/selector, сохраняя логи."""
    asyncio.run(_reset_schema())
    command.upgrade(alembic_cfg, "0005_browser_profiles")
    asyncio.run(_execute(
        "INSERT INTO parsing_log (window_index, started_at, status, error) "
        "VALUES (0, now(), 'failed', 'legacy error')"
    ))

    command.upgrade(alembic_cfg, "head")

    cols = asyncio.run(_scalar(
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_name = 'parsing_log' "
        "AND column_name IN ('error_type', 'selector') "
        "AND is_nullable = 'YES'"
    ))
    assert int(cols) == 2
    row = asyncio.run(_scalar(
        "SELECT error || '|' || coalesce(error_type, '') || '|' "
        "|| coalesce(selector, '') FROM parsing_log LIMIT 1"
    ))
    assert row == "legacy error||"


def test_0007_migrates_auth_to_auth_required_in_response_errors(alembic_cfg):
    """Миграция 0007 обновляет auth -> auth_required в response_errors."""
    asyncio.run(_reset_schema())
    command.upgrade(alembic_cfg, "0006_parsing_log_drift")

    # Нужны account и vacancy для FK
    asyncio.run(_execute(
        "INSERT INTO accounts (id, tg_username, resume_id) VALUES (1, 'test', 'res1')"
    ))
    asyncio.run(_execute(
        "INSERT INTO vacancies (hh_id, title, url, level) VALUES ('v1', 'Test', 'https://hh.ru/v1', 'regular')"
    ))
    asyncio.run(_execute(
        "INSERT INTO response_errors (account_id, vacancy_id, error_text, error_type) "
        "VALUES (1, 'v1', 'old auth error', 'auth')"
    ))
    asyncio.run(_execute(
        "INSERT INTO response_errors (account_id, vacancy_id, error_text, error_type) "
        "VALUES (1, 'v1', 'another auth error', 'auth')"
    ))
    asyncio.run(_execute(
        "INSERT INTO response_errors (account_id, vacancy_id, error_text, error_type) "
        "VALUES (1, 'v1', 'other error', 'response_failed')"
    ))
    asyncio.run(_execute(
        "INSERT INTO response_errors (account_id, vacancy_id, error_text, error_type) "
        "VALUES (1, 'v1', 'legacy unknown', 'outcome_unknown')"
    ))

    command.upgrade(alembic_cfg, "head")

    # Проверяем, что auth обновились в auth_required
    auth_required_count = asyncio.run(_scalar(
        "SELECT count(*) FROM response_errors WHERE error_type = 'auth_required'"
    ))
    assert int(auth_required_count) == 2

    # Проверяем, что другие типы не изменились
    response_failed_count = asyncio.run(_scalar(
        "SELECT count(*) FROM response_errors WHERE error_type = 'response_failed'"
    ))
    assert int(response_failed_count) == 1
    legacy_unknown_count = asyncio.run(_scalar(
        "SELECT count(*) FROM response_errors WHERE error_type = 'outcome_unknown'"
    ))
    assert int(legacy_unknown_count) == 1

    auth_count = asyncio.run(_scalar(
        "SELECT count(*) FROM response_errors WHERE error_type = 'auth'"
    ))
    assert int(auth_count) == 0


def test_0004_backfills_legacy_null_counters(alembic_cfg):
    """Строка, вставленная в обход ORM с NULL-счётчиками, чинится миграцией."""
    asyncio.run(_reset_schema())
    command.upgrade(alembic_cfg, "0001_baseline")
    asyncio.run(_execute(
        "INSERT INTO vacancies (hh_id, title, url, level, used_count, score) "
        "VALUES ('legacy-null', 't', 'u', 'regular', NULL, NULL)"
    ))

    command.upgrade(alembic_cfg, "head")

    assert asyncio.run(_scalar(
        "SELECT used_count + score FROM vacancies WHERE hh_id = 'legacy-null'"
    )) == 0
    assert asyncio.run(_scalar(
        "SELECT count(*) FROM vacancies WHERE used_count IS NULL OR score IS NULL"
    )) == 0
