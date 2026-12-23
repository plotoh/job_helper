"""Widen allocation_events metrics index with bucket (issue #38).

Revision ID: 0013_alloc_metrics_idx
Revises: 0012_alert_state
Create Date: 2026-12-24
"""
from typing import Sequence, Union

from alembic import op

revision: str = "0013_alloc_metrics_idx"
down_revision: Union[str, None] = "0012_alert_state"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_index("ix_alloc_events_type_bucket_day", table_name="allocation_events")
    op.create_index(
        "ix_alloc_events_type_bucket_day",
        "allocation_events",
        ["event_type", "bucket", "bucket_date_msk", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_alloc_events_type_bucket_day", table_name="allocation_events")
    op.create_index(
        "ix_alloc_events_type_bucket_day",
        "allocation_events",
        ["event_type", "bucket_date_msk", "created_at"],
    )
