"""baseline: схема, созданная create_all до перехода на Alembic

Revision ID: 0001_baseline
Revises:
Create Date: 2026-12-13
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0001_baseline"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "vacancies",
        sa.Column("hh_id", sa.String(), primary_key=True),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column("url", sa.String(), nullable=False),
        sa.Column("salary_text", sa.String(), nullable=True),
        sa.Column("experience_min", sa.Integer(), nullable=True),
        sa.Column("experience_max", sa.Integer(), nullable=True),
        sa.Column("work_format", sa.String(), nullable=True),
        sa.Column("skills", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()")),
        sa.Column(
            "is_actual", sa.Boolean(), nullable=False, server_default=sa.text("true")
        ),
        sa.Column("used_count", sa.Integer(), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("score", sa.Integer(), nullable=True),
        sa.Column("level", sa.String(length=20), nullable=False),
    )

    op.create_table(
        "accounts",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("tg_username", sa.String(), unique=True, nullable=True),
        sa.Column("resume_id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()")),
        sa.Column(
            "is_enabled", sa.Boolean(), server_default=sa.text("true"), nullable=True
        ),
        sa.Column("proxy_server", sa.String(), nullable=True),
        sa.Column("proxy_username", sa.String(), nullable=True),
        sa.Column("proxy_password", sa.String(), nullable=True),
        sa.Column("work_start_hour", sa.Integer(), nullable=True),
        sa.Column("work_start_minute", sa.Integer(), nullable=True),
        sa.Column("work_end_hour", sa.Integer(), nullable=True),
        sa.Column("work_end_minute", sa.Integer(), nullable=True),
        sa.Column("pause_count", sa.Integer(), nullable=True),
        sa.Column("pause_min_minutes", sa.Integer(), nullable=True),
        sa.Column("pause_max_minutes", sa.Integer(), nullable=True),
        sa.Column("min_gap_minutes", sa.Integer(), nullable=True),
        sa.Column("daily_limit_min", sa.Integer(), nullable=True),
        sa.Column("daily_limit_max", sa.Integer(), nullable=True),
    )

    op.create_table(
        "account_vacancy",
        sa.Column(
            "account_id",
            sa.BigInteger(),
            sa.ForeignKey("accounts.id"),
            primary_key=True,
        ),
        sa.Column(
            "hh_id",
            sa.String(),
            sa.ForeignKey("vacancies.hh_id"),
            primary_key=True,
        ),
        sa.Column("responded", sa.Boolean(), nullable=True),
        sa.Column("response_status", sa.String(), nullable=True),
        sa.Column("response_date", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()")),
    )

    op.create_table(
        "response_errors",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "account_id", sa.BigInteger(), sa.ForeignKey("accounts.id"), nullable=False
        ),
        sa.Column(
            "vacancy_id", sa.String(), sa.ForeignKey("vacancies.hh_id"), nullable=False
        ),
        sa.Column("error_text", sa.String(), nullable=False),
        sa.Column("error_type", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()")),
        sa.Column("reported", sa.Boolean(), nullable=True),
        sa.Column("reported_at", sa.DateTime(), nullable=True),
    )

    op.create_table(
        "account_daily_state",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "account_id", sa.BigInteger(), sa.ForeignKey("accounts.id"), nullable=False
        ),
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column("daily_limit", sa.Integer(), nullable=False),
        sa.Column("done_count", sa.Integer(), nullable=True),
        sa.Column("pauses", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(), nullable=True),
        sa.Column("pause_until", sa.DateTime(), nullable=True),
        sa.Column("completed_at", sa.DateTime(), nullable=True),
        sa.Column(
            "last_updated", sa.DateTime(), server_default=sa.text("now()")
        ),
        sa.Column(
            "manual_override", sa.Boolean(), server_default=sa.text("false"),
            nullable=True,
        ),
        sa.UniqueConstraint(
            "account_id", "date", name="uq_account_daily_state"
        ),
    )

    op.create_table(
        "parsing_log",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("window_index", sa.Integer(), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("vacancies_found", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("error", sa.String(), nullable=True),
    )

    op.create_table(
        "parsing_progress",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("search_url", sa.String(), nullable=False, unique=True),
        sa.Column("last_page", sa.Integer(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.text("now()")),
    )

    op.create_table(
        "filtered_out_vacancies",
        sa.Column("hh_id", sa.String(), primary_key=True),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column("url", sa.String(), nullable=False),
        sa.Column("filter_reason", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()")),
    )

    op.create_table(
        "search_filters",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        "ix_search_filters_is_active", "search_filters", ["is_active"]
    )

    op.create_table(
        "settings",
        sa.Column("key", sa.String(), primary_key=True),
        sa.Column("value", sa.String(), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("settings")
    op.drop_index("ix_search_filters_is_active", table_name="search_filters")
    op.drop_table("search_filters")
    op.drop_table("filtered_out_vacancies")
    op.drop_table("parsing_progress")
    op.drop_table("parsing_log")
    op.drop_table("account_daily_state")
    op.drop_table("response_errors")
    op.drop_table("account_vacancy")
    op.drop_table("accounts")
    op.drop_table("vacancies")
