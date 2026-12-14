from typing import Optional

from sqlalchemy import select

from app.db import AsyncSessionLocal
from app.db.models import Setting


async def get_setting(key: str, default: Optional[str] = None) -> Optional[str]:
    async with AsyncSessionLocal() as session:
        stmt = select(Setting).where(Setting.key == key)
        result = await session.execute(stmt)
        setting = result.scalar_one_or_none()
        if setting:
            # legacy Column-модель: value типизирован как Column[str]
            return str(setting.value) if setting.value is not None else None
        return default


async def set_setting(key: str, value: str) -> None:
    async with AsyncSessionLocal() as session:
        stmt = select(Setting).where(Setting.key == key)
        result = await session.execute(stmt)
        setting = result.scalar_one_or_none()
        if setting:
            setting.value = value
        else:
            setting = Setting(key=key, value=value)
            session.add(setting)
        await session.commit()


async def get_include_junior() -> bool:
    val = await get_setting('include_junior', 'true')
    return val == 'true'


async def get_include_senior() -> bool:
    val = await get_setting('include_senior', 'true')
    return val == 'true'


def effective_settings(account, settings) -> dict:
    """Возвращает настройки аккаунта с fallback на глобальные.

    Fallback — только по None: значения 0 (старт в полночь, ноль пауз,
    нулевой лимит) являются валидными и не должны заменяться глобальными.
    """
    def pick(value, fallback):
        return value if value is not None else fallback

    return {
        "work_start_hour": pick(account.work_start_hour, settings.WORK_START_HOUR),
        "work_start_minute": pick(account.work_start_minute, settings.WORK_START_MINUTE),
        "work_end_hour": pick(account.work_end_hour, settings.WORK_END_HOUR),
        "work_end_minute": pick(account.work_end_minute, settings.WORK_END_MINUTE),
        "pause_count": pick(account.pause_count, settings.PAUSE_COUNT),
        "pause_min_minutes": pick(account.pause_min_minutes, settings.PAUSE_MIN_MINUTES),
        "pause_max_minutes": pick(account.pause_max_minutes, settings.PAUSE_MAX_MINUTES),
        "min_gap_minutes": pick(account.min_gap_minutes, settings.MIN_GAP_MINUTES),
        "daily_limit_min": pick(account.daily_limit_min, settings.DAILY_LIMIT_MIN),
        "daily_limit_max": pick(account.daily_limit_max, settings.DAILY_LIMIT_MAX),
    }
