# app/db/sql_defaults.py
"""UTC-нормализованные SQL-дефолты для DateTime-колонок.

`utcnow()` — замена `func.now()` в `server_default`/`onupdate`:
  * PostgreSQL — `timezone('UTC', now())`: naive UTC независимо от
    сессионного `timezone` (func.now() писал бы время сессии);
  * SQLite (тесты) — `CURRENT_TIMESTAMP`, он уже UTC.
"""
from sqlalchemy import DateTime
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.functions import GenericFunction


class utcnow(GenericFunction):
    """now() в UTC, приведённый к naive DateTime."""

    type = DateTime()
    inherit_cache = True


@compiles(utcnow, "postgresql")
def _utcnow_postgresql(element, compiler, **kw):
    return "timezone('UTC', now())"


@compiles(utcnow, "sqlite")
def _utcnow_sqlite(element, compiler, **kw):
    return "CURRENT_TIMESTAMP"
