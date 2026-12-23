"""Allocation settings, audit, and allocation events (issue #13).

Revision ID: 0011_allocation_settings_audit_events
Revises: 0010_vacancy_lease
Create Date: 2026-12-23
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0011_allocation_settings_audit_events"
down_revision: Union[str, None] = "0010_vacancy_lease"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "account_allocation_settings",
        sa.Column("account_id", sa.BigInteger(), sa.ForeignKey("accounts.id"), primary_key=True),
        sa.Column("daily_limit", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("updated_by", sa.String(length=255), nullable=True),
        sa.CheckConstraint("daily_limit >= 0", name="ck_account_allocation_settings_daily_limit_non_negative"),
        sa.CheckConstraint("daily_limit <= 100000", name="ck_account_allocation_settings_daily_limit_max"),
    )

    op.create_table(
        "global_allocation_settings",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("secondary_allocation_percent", sa.Integer(), nullable=False),
        sa.Column("tertiary_allocation_percent", sa.Integer(), nullable=False),
        sa.Column("reserve_ttl_days", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("updated_by", sa.String(length=255), nullable=True),
        sa.CheckConstraint("secondary_allocation_percent >= 30 AND secondary_allocation_percent <= 40", name="ck_global_alloc_secondary_pct"),
        sa.CheckConstraint("tertiary_allocation_percent >= 30 AND tertiary_allocation_percent <= 40", name="ck_global_alloc_tertiary_pct"),
        sa.CheckConstraint("(100 - secondary_allocation_percent - tertiary_allocation_percent) >= 20 AND (100 - secondary_allocation_percent - tertiary_allocation_percent) <= 40", name="ck_global_alloc_reserve_pct"),
        sa.CheckConstraint("reserve_ttl_days >= 7 AND reserve_ttl_days <= 14", name="ck_global_alloc_ttl_days"),
        sa.CheckConstraint("id = 1", name="ck_global_alloc_singleton"),
    )

    op.create_table(
        "account_allocation_audit",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("actor", sa.String(length=255), nullable=True),
        sa.Column("account_id", sa.BigInteger(), sa.ForeignKey("accounts.id"), nullable=True),
        sa.Column("entity", sa.String(length=64), nullable=False),
        sa.Column("old_value", sa.JSON(), nullable=True),
        sa.Column("new_value", sa.JSON(), nullable=True),
        sa.Column("comment", sa.Text(), nullable=True),
    )
    op.create_index("ix_account_allocation_audit_created_at", "account_allocation_audit", ["created_at"])
    op.create_index("ix_account_allocation_audit_account_id", "account_allocation_audit", ["account_id", "created_at"])

    op.create_table(
        "allocation_events",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("hh_id", sa.String(), sa.ForeignKey("vacancies.hh_id"), nullable=False),
        sa.Column("account_id", sa.BigInteger(), sa.ForeignKey("accounts.id"), nullable=True),
        sa.Column("event_type", sa.String(length=32), nullable=False),
        sa.Column("bucket", sa.String(length=16), nullable=True),
        sa.Column("bucket_date_msk", sa.Date(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=True),
    )
    op.create_index("ix_allocation_events_created_at", "allocation_events", ["created_at"])
    op.create_index("ix_allocation_events_hh_id", "allocation_events", ["hh_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_allocation_events_hh_id", table_name="allocation_events")
    op.drop_index("ix_allocation_events_created_at", table_name="allocation_events")
    op.drop_table("allocation_events")
    op.drop_index("ix_account_allocation_audit_account_id", table_name="account_allocation_audit")
    op.drop_index("ix_account_allocation_audit_created_at", table_name="account_allocation_audit")
    op.drop_table("account_allocation_audit")
    op.drop_table("global_allocation_settings")
    op.drop_table("account_allocation_settings")
