"""индексы под фактические запросы + accounts.updated_at

Revision ID: 0003_indexes
Revises: 0002_msk_to_utc
Create Date: 2026-12-13
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0003_indexes"
down_revision: Union[str, None] = "0002_msk_to_utc"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "accounts",
        sa.Column(
            "updated_at",
            sa.DateTime(),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )

    op.create_index(
        "ix_vacancies_actual_created",
        "vacancies",
        ["is_actual", "created_at"],
    )
    op.create_index(
        "ix_account_vacancy_account_date",
        "account_vacancy",
        ["account_id", "response_date"],
    )
    op.create_index(
        "ix_account_vacancy_hh_status",
        "account_vacancy",
        ["hh_id", "response_status"],
    )
    op.create_index(
        "ix_response_errors_account_created",
        "response_errors",
        ["account_id", "created_at"],
    )
    op.create_index(
        "ix_parsing_log_window_started",
        "parsing_log",
        ["window_index", "started_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_parsing_log_window_started", table_name="parsing_log")
    op.drop_index("ix_response_errors_account_created", table_name="response_errors")
    op.drop_index("ix_account_vacancy_hh_status", table_name="account_vacancy")
    op.drop_index("ix_account_vacancy_account_date", table_name="account_vacancy")
    op.drop_index("ix_vacancies_actual_created", table_name="vacancies")
    op.drop_column("accounts", "updated_at")
