"""Alert state and metrics indexes (issue #14).

Revision ID: 0012_alert_state
Revises: 0011_alloc_settings
Create Date: 2026-12-23
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0012_alert_state"
down_revision: Union[str, None] = "0011_alloc_settings"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "alert_state",
        sa.Column("alert_type", sa.String(length=64), primary_key=True),
        sa.Column("dedup_key", sa.String(length=255), nullable=True),
        sa.Column("last_sent_at", sa.DateTime(), nullable=True),
        sa.Column("cooldown_until", sa.DateTime(), nullable=True),
        sa.Column("last_payload", sa.JSON(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )

    # Metrics query indexes (issue #14).
    op.create_index(
        "ix_alloc_events_type_bucket_day",
        "allocation_events",
        ["event_type", "bucket_date_msk", "created_at"],
    )
    op.create_index(
        "ix_account_vacancy_account_status_date",
        "account_vacancy",
        ["account_id", "response_status", "response_date"],
    )


def downgrade() -> None:
    op.drop_index("ix_account_vacancy_account_status_date", table_name="account_vacancy")
    op.drop_index("ix_alloc_events_type_bucket_day", table_name="allocation_events")
    op.drop_table("alert_state")
