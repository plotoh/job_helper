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


def test_downgrade_to_base_drops_schema(alembic_cfg):
    asyncio.run(_reset_schema())
    command.upgrade(alembic_cfg, "head")
    command.downgrade(alembic_cfg, "base")

    has_vacancies = asyncio.run(_scalar(
        "SELECT to_regclass('public.vacancies') IS NOT NULL"
    ))
    assert has_vacancies is False
