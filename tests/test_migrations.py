# tests/test_migrations.py
"""Статические проверки цепочки Alembic (без подключения к БД)."""
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

from app.db.models import Base

BASELINE = Path("migrations/versions/0001_baseline.py")


def test_revision_chain_is_linear():
    script = ScriptDirectory.from_config(Config("alembic.ini"))
    heads = script.get_heads()
    assert len(heads) == 1, f"несколько head-ревизий: {heads}"

    seen = []
    revision = script.get_revision(heads[0])
    while revision is not None:
        assert not isinstance(revision.down_revision, tuple), "merge-ревизия"
        seen.append(revision.revision)
        revision = (
            script.get_revision(revision.down_revision)
            if revision.down_revision else None
        )

    assert seen[-1] == "0001_baseline"
    assert len(seen) == len(set(seen))


def test_0006_adds_nullable_parsing_log_drift_columns():
    from app.db.models import ParsingLog

    assert ParsingLog.__table__.c.error_type.nullable is True
    assert ParsingLog.__table__.c.selector.nullable is True
    source = Path("migrations/versions/0006_parsing_log_drift.py").read_text(
        encoding="utf-8"
    )
    assert 'sa.Column("error_type", sa.String(), nullable=True)' in source
    assert 'sa.Column("selector", sa.String(), nullable=True)' in source


def test_baseline_covers_all_tables():
    source = BASELINE.read_text(encoding="utf-8")
    for table in Base.metadata.tables:
        assert f'"{table}"' in source, f"baseline не создаёт таблицу {table}"
