# app/web/deps.py
"""Зависимости FastAPI: сессия БД на запрос (подменяется в тестах через dependency_overrides)."""
from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import AsyncSession

from app.db import AsyncSessionLocal


async def get_session() -> AsyncIterator[AsyncSession]:
    async with AsyncSessionLocal() as session:
        yield session
