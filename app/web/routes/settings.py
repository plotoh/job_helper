# app/web/routes/settings.py
"""Глобальные настройки: отклики вкл/выкл, force-parsing, уровни junior/senior."""
from fastapi import APIRouter, Query

from app.utils.settings_utils import get_setting, set_setting

router = APIRouter()


@router.post("/api/settings/responses/enable")
async def enable_responses():
    await set_setting('responses_enabled', 'true')
    return {"status": "ok"}


@router.post("/api/settings/responses/disable")
async def disable_responses():
    await set_setting('responses_enabled', 'false')
    return {"status": "ok"}


@router.get("/api/settings/responses/status")
async def responses_status():
    val = await get_setting('responses_enabled', 'true')
    return {"enabled": val == 'true'}


@router.post("/api/parsing/start")
async def force_parsing():
    await set_setting('force_parsing', 'true')
    return {"status": "ok", "message": "Парсинг будет запущен в течение 10 секунд"}


@router.post("/api/settings/include-junior")
async def set_include_junior(enabled: bool = Query(...)):
    await set_setting('include_junior', 'true' if enabled else 'false')
    return {"status": "ok"}


@router.get("/api/settings/include-junior")
async def get_include_junior_status():
    val = await get_setting('include_junior', 'true')
    return {"enabled": val == 'true'}


@router.post("/api/settings/include-senior")
async def set_include_senior(enabled: bool = Query(...)):
    await set_setting('include_senior', 'true' if enabled else 'false')
    return {"status": "ok"}


@router.get("/api/settings/include-senior")
async def get_include_senior_status():
    val = await get_setting('include_senior', 'true')
    return {"enabled": val == 'true'}
