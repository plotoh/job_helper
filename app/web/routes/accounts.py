# app/web/routes/accounts.py
"""CRUD аккаунтов и управление дневным состоянием (пауза/resume/manual)."""
from datetime import timedelta
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.models import AccountDailyState
from app.db.repositories.account_repo import AccountRepository
from app.db.repositories.account_state_repo import AccountStateRepository
from app.utils.proxy_utils import normalize_proxy_server
from app.utils.time_utils import as_utc_naive, msk_now
from app.web.deps import get_session
from app.web.schemas import (
    AccountCreate,
    AccountSettingsUpdate,
    AccountUpdate,
    PauseRequest,
)

router = APIRouter()


@router.get("/api/accounts")
async def list_accounts(session: AsyncSession = Depends(get_session)):
    accounts = await AccountRepository(session).list_all()
    return [
        {
            "id": a.id,
            "tg_username": a.tg_username,
            "resume_id": a.resume_id,
            "is_enabled": a.is_enabled,
            "proxy_server": a.proxy_server,
            "proxy_username": a.proxy_username,
            # proxy_password намеренно не отдаём
            "work_start_hour": a.work_start_hour,
            "work_start_minute": a.work_start_minute,
            "work_end_hour": a.work_end_hour,
            "work_end_minute": a.work_end_minute,
            "pause_count": a.pause_count,
            "pause_min_minutes": a.pause_min_minutes,
            "pause_max_minutes": a.pause_max_minutes,
            "min_gap_minutes": a.min_gap_minutes,
            "daily_limit_min": a.daily_limit_min,
            "daily_limit_max": a.daily_limit_max,
            "cookies_exists": (
                    Path(settings.COOKIES_DIR) / f"{a.tg_username}.txt"
            ).exists(),
        }
        for a in accounts
    ]


@router.post("/api/accounts")
async def create_account(
    data: AccountCreate,
    session: AsyncSession = Depends(get_session),
):
    repo = AccountRepository(session)
    if await repo.get(data.id):
        raise HTTPException(400, "Account with this id already exists")

    payload = data.model_dump()
    payload["proxy_server"] = normalize_proxy_server(payload.get("proxy_server"))
    await repo.create(payload)
    return {"status": "ok", "id": data.id}


@router.patch("/api/accounts/{account_id}")
async def update_account(
    account_id: int,
    data: AccountUpdate,
    session: AsyncSession = Depends(get_session),
):
    repo = AccountRepository(session)
    payload = data.model_dump(exclude={"id"})

    # Нормализуем прокси при сохранении
    if "proxy_server" in payload:
        payload["proxy_server"] = normalize_proxy_server(payload.get("proxy_server"))

    # Если proxy_password пустой — не перетираем
    if not payload.get("proxy_password"):
        payload.pop("proxy_password", None)

    acc = await repo.update(account_id, payload)
    if not acc:
        raise HTTPException(404, "Account not found")
    return {"status": "ok"}


@router.delete("/api/accounts/{account_id}")
async def delete_account(
    account_id: int,
    session: AsyncSession = Depends(get_session),
):
    ok = await AccountRepository(session).delete(account_id)
    if not ok:
        raise HTTPException(404, "Account not found")
    return {"status": "ok"}


# ---------- API: настройки аккаунта (для старого UI) ----------
@router.post("/api/accounts/{account_id}/settings")
async def update_account_settings(
    account_id: int,
    data: AccountSettingsUpdate,
    session: AsyncSession = Depends(get_session),
):
    account = await AccountRepository(session).get(account_id)
    if not account:
        raise HTTPException(404, "Account not found")
    account.resume_id = data.resume_id

    today = msk_now().date()
    state_repo = AccountStateRepository(session)
    state = await state_repo.get_for_today(account_id, today)
    if state:
        state.daily_limit = data.daily_limit
    else:
        from app.scheduler.daily_planner import generate_pauses

        pauses = generate_pauses()
        session.add(AccountDailyState(
            account_id=account_id, date=today,
            daily_limit=data.daily_limit, pauses=pauses,
            done_count=0, status='pending',
        ))
    await session.commit()
    return {"status": "ok"}


# ---------- API: pause / resume / manual ----------
@router.post("/api/accounts/{account_id}/pause")
async def api_pause_account(
    account_id: int,
    request: PauseRequest,
    session: AsyncSession = Depends(get_session),
):
    today = msk_now().date()
    repo = AccountStateRepository(session)
    state = await repo.get_for_today(account_id, today)
    if not state:
        raise HTTPException(404, "Account state not found")

    # Считаем aware-время (для возврата в API), но в БД пишем naive
    pause_until_aware = (
        msk_now() + timedelta(days=365)
        if request.duration_minutes is None
        else msk_now() + timedelta(minutes=request.duration_minutes)
    )
    state.status = 'paused'
    state.pause_until = as_utc_naive(pause_until_aware)  # в БД — naive UTC
    state.manual_override = False
    await session.commit()
    return {"status": "ok", "pause_until": pause_until_aware.isoformat()}


@router.post("/api/accounts/{account_id}/resume")
async def api_resume_account(
    account_id: int,
    session: AsyncSession = Depends(get_session),
):
    today = msk_now().date()
    repo = AccountStateRepository(session)
    state = await repo.get_for_today(account_id, today)
    if not state:
        raise HTTPException(404, "Account state not found")
    state.status = 'active'
    state.pause_until = None
    state.manual_override = False  # обычный режим расписания
    await session.commit()
    return {"status": "ok", "mode": "schedule"}


@router.post("/api/accounts/{account_id}/manual")
async def api_manual_account(
    account_id: int,
    enabled: bool = Query(...),
    session: AsyncSession = Depends(get_session),
):
    today = msk_now().date()
    repo = AccountStateRepository(session)
    state = await repo.get_for_today(account_id, today)
    if not state:
        raise HTTPException(404, "Account state not found")
    state.manual_override = enabled
    if enabled:
        state.status = 'active'
        state.pause_until = None
    await session.commit()
    return {"status": "ok", "manual_override": enabled}
