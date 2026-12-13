"""нормализация исторических MSK-naive значений в naive UTC

До этапа 1 часть колонок писалась московским временем без tzinfo
(`msk_now().replace(tzinfo=None)`), а остальные — через `func.now()`
(UTC). Эта ревизия сдвигает только те колонки, где источник — MSK:

  * account_vacancy.response_date
  * account_daily_state.pause_until
  * parsing_log.started_at
  * parsing_log.finished_at

Остальные DateTime-колонки создавались `server_default=func.now()` и уже UTC.

Защита: миграция определяет по данным, что значения действительно MSK
(медианный сдвиг response_date относительно created_at ≈ +3 ч), и
пропускает конверсию, если данные уже UTC. Приложение при этом должно быть
остановлено, иначе появится окно смешанных значений.

Revision ID: 0002_msk_to_utc
Revises: 0001_baseline
Create Date: 2026-12-13
"""
from typing import Sequence, Union

from alembic import context, op
import sqlalchemy as sa

revision: str = "0002_msk_to_utc"
down_revision: Union[str, None] = "0001_baseline"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_COLUMNS = [
    ("account_vacancy", "response_date"),
    ("account_daily_state", "pause_until"),
    ("parsing_log", "started_at"),
    ("parsing_log", "finished_at"),
]


def _detect_msk(bind) -> bool:
    """True, если исторические значения выглядят как MSK-naive."""
    skew = bind.execute(sa.text(
        """
        SELECT percentile_cont(0.5) WITHIN GROUP (
            ORDER BY EXTRACT(EPOCH FROM (response_date - created_at)) / 3600.0
        )
        FROM account_vacancy
        WHERE response_date IS NOT NULL
        """
    )).scalar()
    if skew is not None:
        return float(skew) > 1.5

    # Нет откликов — смотрим на parsing_log: MSK уходил в будущее
    # относительно UTC примерно на 3 часа.
    in_future = bind.execute(sa.text(
        """
        SELECT max(started_at) > (now() AT TIME ZONE 'UTC') + INTERVAL '1 hour'
        FROM parsing_log
        """
    )).scalar()
    return bool(in_future)


def upgrade() -> None:
    if context.is_offline_mode():
        # В offline-режиме нельзя выполнить SHOW timezone и проверить данные.
        # Предполагаем, что БД содержит исторические MSK-значения.
        for table, column in _COLUMNS:
            op.execute(sa.text(
                f"UPDATE {table} SET {column} = {column} - INTERVAL '3 hours' "
                f"WHERE {column} IS NOT NULL"
            ))
        return

    bind = op.get_bind()
    tz = bind.execute(sa.text("SHOW timezone")).scalar()
    # Разные установки Postgres называют UTC по-разному.
    if str(tz).strip().upper() not in {
        "UTC", "ETC/UTC", "GMT", "ETC/GMT", "UCT", "ETC/UCT", "ZULU"
    }:
        raise RuntimeError(
            f"Ожидается timezone=UTC у PostgreSQL, получено {tz!r}. "
            "Иначе func.now() писал не UTC и конверсия небезопасна."
        )

    if not _detect_msk(bind):
        return

    for table, column in _COLUMNS:
        bind.execute(sa.text(
            f"UPDATE {table} SET {column} = {column} - INTERVAL '3 hours' "
            f"WHERE {column} IS NOT NULL"
        ))


def downgrade() -> None:
    if context.is_offline_mode():
        for table, column in _COLUMNS:
            op.execute(sa.text(
                f"UPDATE {table} SET {column} = {column} + INTERVAL '3 hours' "
                f"WHERE {column} IS NOT NULL"
            ))
        return

    bind = op.get_bind()
    for table, column in _COLUMNS:
        bind.execute(sa.text(
            f"UPDATE {table} SET {column} = {column} + INTERVAL '3 hours' "
            f"WHERE {column} IS NOT NULL"
        ))
