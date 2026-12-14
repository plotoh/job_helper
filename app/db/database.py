# app/db/database.py
from typing import Any, Dict

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.db.models import Setting

_DSN = str(settings.database_dsn)

_ENGINE_KWARGS: Dict[str, Any] = {"echo": False}
if _DSN.startswith("postgresql+asyncpg"):
    # timezone сессии = UTC на каждом новом соединении. Без этого
    # server_default/onupdate=now() (и любой func.now() в приложении) писали
    # бы время сессионного GUC `timezone`, а не UTC. Для SQLite ничего не нужно:
    # CURRENT_TIMESTAMP там уже UTC.
    _ENGINE_KWARGS["connect_args"] = {"server_settings": {"timezone": "UTC"}}

engine = create_async_engine(_DSN, **_ENGINE_KWARGS)
AsyncSessionLocal = async_sessionmaker(engine, expire_on_commit=False)


_DEFAULT_SETTINGS = (('responses_enabled', 'true'), ('force_parsing', 'false'))


async def seed_settings(session) -> None:
    """Идемпотентно вставить служебные настройки.

    Каждый ключ — в savepoint: гонка двух воркеров даёт IntegrityError только
    на дубле, откатывается до savepoint и не роняет транзакцию
    (check-then-insert оставлял окно для гонки).
    """
    for key, default in _DEFAULT_SETTINGS:
        try:
            async with session.begin_nested():
                session.add(Setting(key=key, value=default))
        except IntegrityError:
            pass
    await session.commit()


async def init_db():
    """Сидинг служебных настроек. Схему создаёт Alembic (`app.db.migrate`)."""
    async with AsyncSessionLocal() as session:
        await seed_settings(session)
