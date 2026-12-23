# tests/test_migrate_guard.py
"""Классификация схемы БД в app.db.migrate (чистая функция, без БД)."""
from alembic.config import Config
from alembic.script import ScriptDirectory

from app.db.migrate import MANAGED_INDEXES, classify_schema
from app.db.models import Base


def _model_columns() -> dict[str, set[str]]:
    return {
        name: {column.name for column in table.columns}
        for name, table in Base.metadata.tables.items()
    }


def _baseline_columns() -> dict[str, set[str]]:
    columns = _model_columns()
    columns["accounts"].difference_update(
        {"updated_at", "profile_version", "profile_fingerprint"}
    )
    columns["parsing_log"].difference_update({"error_type", "selector"})
    return columns


def test_empty_db():
    action, _ = classify_schema(set(), {}, set())
    assert action == "empty"


def test_already_versioned_db():
    action, _ = classify_schema({"alembic_version"}, {}, set())
    assert action == "already_versioned"


def test_missing_table_is_partial():
    columns = _baseline_columns()
    tables = set(columns) - {"vacancies"}
    action, detail = classify_schema(tables, columns, set())
    assert action == "partial"
    assert "vacancies" in detail


def test_baseline_snapshot():
    columns = _baseline_columns()
    action, _ = classify_schema(set(columns), columns, set())
    assert action == "baseline"


def test_current_models_snapshot_is_head():
    columns = _model_columns()
    action, _ = classify_schema(set(columns), columns, set(MANAGED_INDEXES))
    assert action == "head"


def test_updated_at_without_indexes_is_partial():
    columns = _model_columns()
    action, _ = classify_schema(set(columns), columns, set())
    assert action == "partial"


def test_indexes_without_updated_at_is_partial():
    columns = _baseline_columns()
    action, _ = classify_schema(set(columns), columns, set(MANAGED_INDEXES))
    assert action == "partial"


def test_partial_indexes_is_partial():
    columns = _model_columns()
    action, _ = classify_schema(
        set(columns), columns, set(MANAGED_INDEXES) - {"ix_parsing_log_window_started"}
    )
    assert action == "partial"


def test_baseline_missing_column_is_partial():
    columns = _baseline_columns()
    columns["vacancies"].discard("title")
    action, detail = classify_schema(set(columns), columns, set())
    assert action == "partial"
    assert "vacancies.title" in detail


def test_managed_indexes_match_0003_revision():
    """MANAGED_INDEXES не должен разойтись с фактической ревизией 0003."""
    from pathlib import Path

    source = Path("migrations/versions/0003_indexes.py").read_text(encoding="utf-8")
    for index in MANAGED_INDEXES:
        assert index in source


def test_single_head_revision():
    heads = ScriptDirectory.from_config(Config("alembic.ini")).get_heads()
    assert heads == ["0011_allocation_settings_audit_events"]
