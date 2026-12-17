"""классификация сбоев парсинга в parsing_log

Revision ID: 0006_parsing_log_drift
Revises: 0005_browser_profiles
Create Date: 2026-12-18

Добавляет parsing_log.error_type и parsing_log.selector (nullable), чтобы
метрики и алерты агрегировались по типу/селектору, а не парсились из текста
поля error. Старые записи остаются валидными: обе колонки NULL.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0006_parsing_log_drift"
down_revision: Union[str, None] = "0005_browser_profiles"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "parsing_log",
        sa.Column("error_type", sa.String(), nullable=True),
    )
    op.add_column(
        "parsing_log",
        sa.Column("selector", sa.String(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("parsing_log", "selector")
    op.drop_column("parsing_log", "error_type")
