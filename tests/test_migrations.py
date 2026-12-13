# tests/test_migrations.py
"""Статические проверки цепочки Alembic (без подключения к БД)."""
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

from app.db.models import Base

BASELINE = Path("migrations/versions/0001_baseline.py")


def test_revision_chain_is_linear():
    script = ScriptDirectory.from_config(Config("alembic.ini"))
    assert script.get_heads() == ["0003_indexes"]
    revisions = [rev.revision for rev in script.walk_revisions()]
    assert revisions == ["0003_indexes", "0002_msk_to_utc", "0001_baseline"]


def test_baseline_covers_all_tables():
    source = BASELINE.read_text(encoding="utf-8")
    for table in Base.metadata.tables:
        assert f'"{table}"' in source, f"baseline не создаёт таблицу {table}"
