"""замороженные отпечатки persistent-профилей аккаунтов

Revision ID: 0005_browser_profiles
Revises: 0004_utc_defaults
Create Date: 2026-12-16

Добавляет accounts.profile_version и accounts.profile_fingerprint:
версия отпечатка (схема + версия Chromium) и сам замороженный набор
(UA, Client Hints, platform, locale, timezone, WebGL, fonts).
При смене версии браузера/схемы воркер пересоздаёт отпечаток и обновляет
эти колонки; каталоги профилей живут в PROFILES_DIR.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0005_browser_profiles"
down_revision: Union[str, None] = "0004_utc_defaults"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "accounts",
        sa.Column("profile_version", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "accounts",
        sa.Column("profile_fingerprint", sa.JSON(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("accounts", "profile_fingerprint")
    op.drop_column("accounts", "profile_version")
