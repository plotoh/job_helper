"""счётчики вакансий NOT NULL + UTC-нормализованные DateTime-дефолты

Revision ID: 0004_utc_defaults
Revises: 0003_indexes
Create Date: 2026-12-14

Что и зачем:

1. `vacancies.used_count` / `vacancies.score` были nullable без server_default.
   Строка, вставленная в обход ORM (raw SQL, legacy create_all), получала NULL,
   а выборка `used_count < MAX_USES` для NULL даёт UNKNOWN — вакансия навсегда
   выпадала из откликов. Backfill NULL→0, NOT NULL, server_default='0',
   CHECK >= 0 (счётчики не бывают отрицательными).

2. Все `server_default=func.now()` заменены на `timezone('UTC', now())`:
   func.now() пишет время сессионного GUC `timezone`, а не UTC. Теперь
   naive-UTC гарантирован на уровне схемы, даже если сессия выставит МСК.
"""
import logging
from typing import Sequence, Union

from alembic import context, op
import sqlalchemy as sa

revision: str = "0004_utc_defaults"
down_revision: Union[str, None] = "0003_indexes"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

logger = logging.getLogger("alembic.runtime.migration")

# Колонки с server_default=func.now() (и onupdate=func.now() в моделях).
_NOW_COLUMNS = [
    ("vacancies", "created_at"),
    ("accounts", "created_at"),
    ("accounts", "updated_at"),
    ("account_vacancy", "created_at"),
    ("response_errors", "created_at"),
    ("account_daily_state", "last_updated"),
    ("parsing_progress", "updated_at"),
    ("filtered_out_vacancies", "created_at"),
]

_COUNTERS = ("used_count", "score")


def _report_data_issues() -> None:
    """Лог NULL/отрицательных счётчиков до правки — искать raw-insert путь."""
    bind = op.get_bind()
    for column in _COUNTERS:
        nulls = bind.execute(sa.text(
            f"SELECT count(*) FROM vacancies WHERE {column} IS NULL"
        )).scalar()
        negatives = bind.execute(sa.text(
            f"SELECT count(*) FROM vacancies WHERE {column} < 0"
        )).scalar()
        if nulls or negatives:
            logger.warning(
                "vacancies.%s: NULL=%s, отрицательных=%s — будет исправлено на 0 "
                "(проверьте, кто пишет в обход модели)",
                column, nulls, negatives,
            )


def upgrade() -> None:
    if not context.is_offline_mode():
        _report_data_issues()

    for column in _COUNTERS:
        op.execute(sa.text(
            f"UPDATE vacancies SET {column} = 0 "
            f"WHERE {column} IS NULL OR {column} < 0"
        ))
        op.alter_column(
            "vacancies", column,
            existing_type=sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        )

    op.create_check_constraint(
        "ck_vacancies_used_count_non_negative", "vacancies", "used_count >= 0"
    )
    op.create_check_constraint(
        "ck_vacancies_score_non_negative", "vacancies", "score >= 0"
    )

    for table, column in _NOW_COLUMNS:
        op.alter_column(
            table, column,
            existing_type=sa.DateTime(),
            server_default=sa.text("timezone('UTC', now())"),
        )


def downgrade() -> None:
    for table, column in _NOW_COLUMNS:
        op.alter_column(
            table, column,
            existing_type=sa.DateTime(),
            server_default=sa.text("now()"),
        )

    op.drop_constraint(
        "ck_vacancies_score_non_negative", "vacancies", type_="check"
    )
    op.drop_constraint(
        "ck_vacancies_used_count_non_negative", "vacancies", type_="check"
    )

    for column in _COUNTERS:
        op.alter_column(
            "vacancies", column,
            existing_type=sa.Integer(),
            nullable=True,
            server_default=None,
        )
