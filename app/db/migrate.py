# app/db/migrate.py
"""Применение миграций Alembic с авто-штампом существующей БД.

Сценарии:
  * пустая БД                  → `alembic upgrade head` создаёт схему;
  * БД, созданная `create_all` → схема есть, `alembic_version` нет:
                                 ставим baseline-штамп и накатываем остальное.
"""
import asyncio
import logging

from alembic import command
from alembic.config import Config
from sqlalchemy import inspect

from app.db.database import engine

logger = logging.getLogger(__name__)

BASELINE_REVISION = "0001_baseline"


async def _needs_baseline_stamp() -> bool:
    async with engine.connect() as conn:
        has_schema = await conn.run_sync(
            lambda sync_conn: inspect(sync_conn).has_table("vacancies")
        )
        has_version = await conn.run_sync(
            lambda sync_conn: inspect(sync_conn).has_table("alembic_version")
        )
    return has_schema and not has_version


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    cfg = Config("alembic.ini")

    if asyncio.run(_needs_baseline_stamp()):
        logger.info(
            "Схема существует без alembic_version — штампуем %s", BASELINE_REVISION
        )
        command.stamp(cfg, BASELINE_REVISION)

    command.upgrade(cfg, "head")
    logger.info("Миграции применены")


if __name__ == "__main__":
    main()
