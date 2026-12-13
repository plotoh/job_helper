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
from app.db.models import Base

logger = logging.getLogger(__name__)

BASELINE_REVISION = "0001_baseline"


async def _needs_baseline_stamp() -> bool:
    async with engine.connect() as conn:
        tables = set(await conn.run_sync(
            lambda sync_conn: inspect(sync_conn).get_table_names()
        ))

    if "alembic_version" in tables:
        return False
    if not tables:
        return False  # пустая БД — `upgrade head` создаст схему с нуля

    missing = set(Base.metadata.tables) - tables
    if missing:
        # Частично созданная схема: штамповать baseline нельзя — миграции
        # попытаются создать уже существующие таблицы/колонки.
        raise RuntimeError(
            "Схема не пустая, но в ней нет таблиц: "
            f"{', '.join(sorted(missing))}. Нужна ручная проверка/восстановление."
        )
    return True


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
