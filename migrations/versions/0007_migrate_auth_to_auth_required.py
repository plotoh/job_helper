"""миграция auth -> auth_required в response_errors

Revision ID: 0007_migrate_auth_to_auth_required
Revises: 0006_parsing_log_drift
Create Date: 2026-12-18

Миграция старых значений error_type='auth' в 'auth_required' для единого
канонического enum error_type.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0007_migrate_auth_to_auth_required"
down_revision: Union[str, None] = "0006_parsing_log_drift"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        "UPDATE response_errors SET error_type='auth_required' WHERE error_type='auth'"
    )


def downgrade() -> None:
    # Обратная миграция не восстанавливает исходные данные точно (были ли auth_required
    # до этого отдельно), но для консистентности возвращаем auth_required -> auth.
    op.execute(
        "UPDATE response_errors SET error_type='auth' WHERE error_type='auth_required'"
    )
