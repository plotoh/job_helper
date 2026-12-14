# tests/test_db_defaults.py
"""Схемные дефолты: UTC-нормализация и NOT NULL счётчики вакансий."""
from sqlalchemy import CheckConstraint, DateTime, select
from sqlalchemy.dialects import postgresql, sqlite

from app.db.database import seed_settings
from app.db.models import Base, Setting, Vacancy
from app.db.sql_defaults import utcnow


def test_utcnow_compiles_to_utc_per_dialect():
    # На PG дефолт не зависит от timezone сессии; на SQLite (тесты) — CURRENT_TIMESTAMP.
    assert str(utcnow().compile(dialect=postgresql.dialect())) == "timezone('UTC', now())"
    assert str(utcnow().compile(dialect=sqlite.dialect())) == "CURRENT_TIMESTAMP"


def test_all_datetime_server_defaults_are_utc_normalized():
    """Ни один DateTime-дефолт не должен остаться на голом func.now()/now()."""
    for table in Base.metadata.tables.values():
        for column in table.columns:
            default = column.server_default
            if default is None or not isinstance(column.type, DateTime):
                continue
            rendered = str(default.arg.compile(dialect=postgresql.dialect()))
            assert "timezone('UTC'" in rendered, (
                f"{table.name}.{column.name}: дефолт без UTC-нормализации: {rendered}"
            )


def test_vacancy_counters_not_null_with_default_and_checks():
    table = Base.metadata.tables["vacancies"]
    for name in ("used_count", "score"):
        column = table.c[name]
        assert column.nullable is False
        assert column.server_default is not None
        assert str(column.server_default.arg) == "0"

    checks = {
        constraint.name
        for constraint in table.constraints
        if isinstance(constraint, CheckConstraint)
    }
    assert checks == {
        "ck_vacancies_used_count_non_negative",
        "ck_vacancies_score_non_negative",
    }


async def test_vacancy_insert_defaults_counters_to_zero(session):
    session.add(Vacancy(hh_id="v1", title="t", url="u"))
    await session.commit()

    fetched = await session.get(Vacancy, "v1")
    assert fetched.used_count == 0
    assert fetched.score == 0
    assert fetched.created_at is not None


async def test_seed_settings_is_idempotent(session):
    """Повторный сидинг не падает на дублях PK и не дублирует строки."""
    await seed_settings(session)
    await seed_settings(session)

    keys = sorted((await session.execute(select(Setting.key))).scalars().all())
    assert keys == ["force_parsing", "responses_enabled"]
