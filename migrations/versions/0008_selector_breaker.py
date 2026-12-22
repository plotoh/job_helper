"""Предохранитель дрейфа селекторов (selector_breaker).

Revision ID: 0008_selector_breaker
Revises: 0007_auth_required
Create Date: 2026-12-22

Таблица selector_breaker хранит эпизоды срабатывания/сброса предохранителя
дрейфа отдельно для подсистем parsing/response. Частичный уникальный индекс
разрешает только одну открытую запись на (subsystem, selector).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0008_selector_breaker"
down_revision: Union[str, None] = "0007_auth_required"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "selector_breaker",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("subsystem", sa.String(length=32), nullable=False),
        sa.Column("selector", sa.String(length=255), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column(
            "triggered_at",
            sa.DateTime(),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.Column("reset_at", sa.DateTime(), nullable=True),
        sa.Column("reset_by", sa.String(length=255), nullable=True),
        sa.Column("reset_note", sa.Text(), nullable=True),
        sa.Column(
            "drift_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.create_index(
        "ix_selector_breaker_subsystem_status",
        "selector_breaker",
        ["subsystem", "status"],
    )
    op.create_index(
        "uq_selector_breaker_open_subsystem_selector",
        "selector_breaker",
        ["subsystem", "selector"],
        unique=True,
        sqlite_where=sa.text("status = 'open'"),
        postgresql_where=sa.text("status = 'open'"),
    )


def downgrade() -> None:
    op.drop_index(
        "uq_selector_breaker_open_subsystem_selector",
        table_name="selector_breaker",
    )
    op.drop_index(
        "ix_selector_breaker_subsystem_status",
        table_name="selector_breaker",
    )
    op.drop_table("selector_breaker")
