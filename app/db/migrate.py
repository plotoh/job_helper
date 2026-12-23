# app/db/migrate.py
"""Применение миграций Alembic с авто-штампом существующей БД.

Сценарии:
  * пустая БД                             → `alembic upgrade head` создаёт схему;
  * БД уже под Alembic                    → `alembic upgrade head`;
  * БД, созданная старым `create_all` в   → штамп baseline (0001) + upgrade;
    снимке схемы 0001 (нет updated_at,
    колонок профилей 0005, полей дрейфа
    0006 и индексов 0003);
  * БД, созданная `create_all` актуаль-   → штамп head + upgrade (no-op):
    ными моделями (есть updated_at,
    колонки профилей/0006 и все индексы 0003);
  * всё остальное (частичная схема)       → RuntimeError, ручная проверка.
"""
import asyncio
import logging
from typing import Dict, Set, Tuple

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import inspect

from app.db.database import engine
from app.db.models import Base

logger = logging.getLogger(__name__)

BASELINE_REVISION = "0001_baseline"

# Индексы, созданные ревизией 0003_indexes (см. migrations/versions/0003_indexes.py).
MANAGED_INDEXES = {
    "ix_vacancies_actual_created",
    "ix_account_vacancy_account_date",
    "ix_account_vacancy_hh_status",
    "ix_response_errors_account_created",
    "ix_parsing_log_window_started",
}


def _model_columns() -> Dict[str, Set[str]]:
    return {
        table_name: {column.name for column in table.columns}
        for table_name, table in Base.metadata.tables.items()
    }


def classify_schema(
    tables: Set[str],
    columns: Dict[str, Set[str]],
    indexes: Set[str],
) -> Tuple[str, str]:
    """Классифицировать существующую схему БД.

    Возвращает (action, detail): action — "empty" | "already_versioned" |
    "baseline" | "head" | "partial".

    "baseline" — снимок 0001 (нет accounts.updated_at, полей 0005/0006 и
    индексов 0003); "head" — все колонки актуальных моделей (включая
    parsing_log.error_type/selector из 0006) и все 5 индексов 0003.
    """
    if not tables:
        return "empty", "таблиц нет"
    if "alembic_version" in tables:
        return "already_versioned", "alembic_version уже существует"

    model_columns = _model_columns()
    missing_tables = set(model_columns) - tables
    existing_model_tables = set(model_columns) & tables
    # Таблицы, добавленные миграциями после 0001_baseline (create_all-era DB
    # их не имеет; stamp baseline + upgrade их создаст).
    post_baseline_tables = {
        "selector_breaker",
        "vacancy_lease",
        "account_allocation_settings",
        "global_allocation_settings",
        "account_allocation_audit",
        "allocation_events",
        "alert_state",
    }
    missing_baseline_tables = missing_tables - post_baseline_tables
    if missing_baseline_tables:
        return "partial", f"нет таблиц: {', '.join(sorted(missing_baseline_tables))}"

    head_missing = [
        f"{table}.{column}"
        for table, cols in model_columns.items()
        if table in existing_model_tables
        for column in sorted(cols - columns.get(table, set()))
    ]
    managed_present = MANAGED_INDEXES & indexes

    # Схема уже соответствует актуальным моделям (create_all последним
    # снимком): штампуем head, иначе 0003 упадёт на дублях колонки/индексов.
    if not missing_tables and not head_missing and managed_present == MANAGED_INDEXES:
        return "head", "схема соответствует актуальным моделям"

    # Схема в снимке 0001: отличительные признаки — нет accounts.updated_at,
    # нет колонок профилей из 0005 и ни одного индекса из 0003.
    baseline_columns = {t: set(c) for t, c in model_columns.items()}
    baseline_columns["accounts"].difference_update(
        {"updated_at", "profile_version", "profile_fingerprint"}
    )
    baseline_columns["parsing_log"].difference_update({"error_type", "selector"})
    baseline_columns["account_vacancy"].difference_update(
        {"manual_confirmed", "cooldown_until"}
    )
    baseline_columns["response_errors"].difference_update(
        {"artifacts_json", "resolved_at", "resolution", "resolution_note"}
    )
    baseline_missing = [
        f"{table}.{column}"
        for table, cols in baseline_columns.items()
        if table in existing_model_tables
        for column in sorted(cols - columns.get(table, set()))
    ]
    if (
        not baseline_missing
        and "updated_at" not in columns.get("accounts", set())
        and not managed_present
    ):
        detail = "схема соответствует снимку 0001_baseline"
        if missing_tables:
            detail += (
                "; отсутствуют новые таблицы (будут созданы upgrade): "
                + ", ".join(sorted(missing_tables))
            )
        return "baseline", detail

    details = []
    if missing_tables:
        details.append(f"нет таблиц: {', '.join(sorted(missing_tables))}")
    if head_missing:
        details.append(f"нет колонок актуальных моделей: {', '.join(head_missing[:10])}")
    if managed_present and managed_present != MANAGED_INDEXES:
        details.append(
            f"присутствуют не все индексы 0003: {', '.join(sorted(managed_present))}"
        )
    if "updated_at" in columns.get("accounts", set()) and not managed_present:
        details.append("accounts.updated_at есть, но индексов 0003 нет")
    if "updated_at" not in columns.get("accounts", set()) and managed_present:
        details.append("индексы 0003 есть, но accounts.updated_at нет")
    return "partial", "; ".join(details) or "неизвестная комбинация колонок/индексов"


async def _inspect_schema() -> Tuple[Set[str], Dict[str, Set[str]], Set[str]]:
    async with engine.connect() as conn:
        def _read(sync_conn):
            inspector = inspect(sync_conn)
            tables = set(inspector.get_table_names())
            columns: Dict[str, Set[str]] = {}
            indexes: Set[str] = set()
            for table in tables & set(Base.metadata.tables):
                columns[table] = {
                    column["name"] for column in inspector.get_columns(table)
                }
                for index in inspector.get_indexes(table):
                    indexes.add(index["name"])
            return tables, columns, indexes

        return await conn.run_sync(_read)


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    cfg = Config("alembic.ini")
    heads = ScriptDirectory.from_config(cfg).get_heads()
    if len(heads) != 1:
        raise RuntimeError(f"Ожидалась одна head-ревизия, получено: {heads}")
    head_revision = heads[0]

    tables, columns, indexes = asyncio.run(_inspect_schema())
    action, detail = classify_schema(tables, columns, indexes)
    logger.info("Классификация схемы существующей БД: %s (%s)", action, detail)

    if action == "partial":
        raise RuntimeError(
            f"Схема не пустая, не под Alembic и не соответствует ни снимку "
            f"0001_baseline, ни актуальным моделям: {detail}. "
            "Нужна ручная проверка/восстановление перед применением миграций."
        )
    if action == "baseline":
        logger.info("Штампуем baseline %s", BASELINE_REVISION)
        command.stamp(cfg, BASELINE_REVISION)
    elif action == "head":
        logger.info("Штампуем head %s (схема уже актуальна)", head_revision)
        command.stamp(cfg, head_revision)

    command.upgrade(cfg, "head")
    logger.info("Миграции применены")


if __name__ == "__main__":
    main()
