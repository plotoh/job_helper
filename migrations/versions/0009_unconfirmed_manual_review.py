"""Manual review fields for unconfirmed (issue #7).

Revision ID: 0009_unconfirmed_manual_review
Revises: 0008_selector_breaker
Create Date: 2026-12-23
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0009_unconfirmed_manual_review"
down_revision: Union[str, None] = "0008_selector_breaker"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("response_errors", sa.Column("artifacts_json", sa.JSON(), nullable=True))
    op.add_column("response_errors", sa.Column("resolved_at", sa.DateTime(), nullable=True))
    op.add_column("response_errors", sa.Column("resolution", sa.String(length=32), nullable=True))
    op.add_column("response_errors", sa.Column("resolution_note", sa.Text(), nullable=True))
    op.create_index(
        "ix_response_errors_unconfirmed_queue",
        "response_errors",
        ["error_type", "resolved_at", "created_at"],
    )

    op.add_column(
        "account_vacancy",
        sa.Column("manual_confirmed", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.add_column("account_vacancy", sa.Column("cooldown_until", sa.DateTime(), nullable=True))


def downgrade() -> None:
    op.drop_column("account_vacancy", "cooldown_until")
    op.drop_column("account_vacancy", "manual_confirmed")
    op.drop_index("ix_response_errors_unconfirmed_queue", table_name="response_errors")
    op.drop_column("response_errors", "resolution_note")
    op.drop_column("response_errors", "resolution")
    op.drop_column("response_errors", "resolved_at")
    op.drop_column("response_errors", "artifacts_json")
