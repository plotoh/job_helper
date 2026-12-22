"""Vacancy lease core table for multi-account distribution (issue #9).

Revision ID: 0010_vacancy_lease
Revises: 0009_unconfirmed_manual_review
Create Date: 2026-12-23
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0010_vacancy_lease"
down_revision: Union[str, None] = "0009_unconfirmed_manual_review"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "vacancy_lease",
        sa.Column("hh_id", sa.String(), sa.ForeignKey("vacancies.hh_id"), primary_key=True),
        sa.Column("allocation_bucket", sa.String(length=16), nullable=False, server_default=sa.text("'unassigned'")),
        sa.Column("bucket_date_msk", sa.Date(), nullable=True),
        sa.Column("reserved_until", sa.DateTime(), nullable=True),
        sa.Column("claimed_by_account_id", sa.BigInteger(), sa.ForeignKey("accounts.id"), nullable=True),
        sa.Column("claimed_at", sa.DateTime(), nullable=True),
        sa.Column("claim_lease_until", sa.DateTime(), nullable=True),
        sa.Column("next_attempt_at", sa.DateTime(), nullable=True),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("confirmed_success_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("last_attempt_at", sa.DateTime(), nullable=True),
        sa.Column("last_attempt_account_id", sa.BigInteger(), sa.ForeignKey("accounts.id"), nullable=True),
        sa.Column("manual_review", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("manual_review_reason", sa.Text(), nullable=True),
        sa.Column("manual_review_decided_at", sa.DateTime(), nullable=True),
        sa.Column("manual_review_decided_by", sa.String(length=255), nullable=True),
        sa.CheckConstraint("attempt_count >= 0", name="ck_vacancy_lease_attempt_count_non_negative"),
        sa.CheckConstraint("confirmed_success_count >= 0", name="ck_vacancy_lease_confirmed_success_count_non_negative"),
    )
    op.create_index("ix_vacancy_lease_bucket", "vacancy_lease", ["allocation_bucket", "bucket_date_msk"])
    op.create_index("ix_vacancy_lease_claimed_by", "vacancy_lease", ["claimed_by_account_id", "claim_lease_until"])
    op.create_index("ix_vacancy_lease_next_attempt_at", "vacancy_lease", ["next_attempt_at"])

    # Backfill existing vacancies: unassigned, no 24h lease and no lease_until backfill.
    op.execute(
        sa.text(
            """
            INSERT INTO vacancy_lease (hh_id, allocation_bucket)
            SELECT v.hh_id, 'unassigned'
            FROM vacancies v
            ON CONFLICT (hh_id) DO NOTHING
            """
        )
    )


def downgrade() -> None:
    op.drop_index("ix_vacancy_lease_next_attempt_at", table_name="vacancy_lease")
    op.drop_index("ix_vacancy_lease_claimed_by", table_name="vacancy_lease")
    op.drop_index("ix_vacancy_lease_bucket", table_name="vacancy_lease")
    op.drop_table("vacancy_lease")
