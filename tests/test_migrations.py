# tests/test_migrations.py
"""Статические проверки цепочки Alembic (без подключения к БД)."""
import importlib.util
from pathlib import Path
from unittest.mock import MagicMock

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


def test_0006_adds_nullable_parsing_log_drift_columns(monkeypatch):
    from app.db.models import ParsingLog

    assert ParsingLog.__table__.c.error_type.nullable is True
    assert ParsingLog.__table__.c.selector.nullable is True

    migration_path = Path("migrations/versions/0006_parsing_log_drift.py")
    spec = importlib.util.spec_from_file_location("migration_0006", migration_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    fake_op = MagicMock()
    monkeypatch.setattr(module, "op", fake_op)

    module.upgrade()

    added = {
        call.args[1].name: call.args[1].nullable
        for call in fake_op.add_column.call_args_list
    }
    assert added == {"error_type": True, "selector": True}
    assert all(call.args[0] == "parsing_log" for call in fake_op.add_column.call_args_list)

    fake_op.reset_mock()
    module.downgrade()
    dropped = [call.args[1] for call in fake_op.drop_column.call_args_list]
    assert dropped == ["selector", "error_type"]


def test_0007_migrates_auth_to_auth_required(monkeypatch):
    migration_path = Path("migrations/versions/0007_auth_required.py")
    spec = importlib.util.spec_from_file_location("migration_0007", migration_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    fake_op = MagicMock()
    monkeypatch.setattr(module, "op", fake_op)

    module.upgrade()

    # Проверяем, что выполнился UPDATE запрос
    executed = [str(call) for call in fake_op.execute.call_args_list]
    assert any("UPDATE response_errors SET error_type='auth_required'" in e for e in executed)

    fake_op.reset_mock()
    module.downgrade()

    executed = [str(call) for call in fake_op.execute.call_args_list]
    assert any("UPDATE response_errors SET error_type='auth'" in e for e in executed)


def test_baseline_covers_all_tables():
    source = BASELINE.read_text(encoding="utf-8")
    later_sources = "".join(
        path.read_text(encoding="utf-8")
        for path in sorted(Path("migrations/versions").glob("*.py"))
        if path.name != BASELINE.name
    )
    for table in Base.metadata.tables:
        assert f'"{table}"' in source or f'"{table}"' in later_sources, (
            f"ни baseline, ни миграции не создают таблицу {table}"
        )
