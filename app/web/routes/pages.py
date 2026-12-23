# app/web/routes/pages.py
"""HTML-страницы и /healthz."""
import logging
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.models import AccountVacancy, ResponseError
from app.db.repositories.account_repo import AccountRepository
from app.db.repositories.account_state_repo import (
    AccountStateRepository,
    is_auth_pause_state,
)
from app.web.deps import get_session
from app.web.templates import render

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/healthz")
async def healthz(session: AsyncSession = Depends(get_session)):
    """Liveness + readiness: приложение отвечает и БД доступна."""
    try:
        await session.execute(select(1))
    except Exception as e:
        logger.error("healthz: БД недоступна: %s", e)
        raise HTTPException(503, "database unavailable")
    return {"status": "ok"}


@router.get("/")
async def index(request: Request):
    return render(request, "index.html")


@router.get("/vacancies")
async def vacancies_page(request: Request):
    return render(request, "vacancies.html")


@router.get("/logs")
async def view_logs(request: Request):
    log_dir = Path(settings.LOGS_DIR) / "responses"
    logs = []
    if log_dir.exists():
        for file in sorted(log_dir.glob("responses_*.txt"), reverse=True)[:5]:
            with open(file, "r", encoding="utf-8") as f:
                logs.extend(f.readlines()[-50:])
    return render(request, "logs.html", {"logs": logs})


@router.get("/worker-logs")
async def view_worker_logs(request: Request):
    log_file = Path(settings.LOGS_DIR) / "worker.log"
    logs = []
    if log_file.exists():
        with open(log_file, "r", encoding="utf-8") as f:
            logs = f.readlines()[-200:]
    return render(request, "worker_logs.html", {"logs": logs})


@router.get("/accounts/new")
async def new_account_page(request: Request):
    return render(
        request,
        "account_form.html",
        {"account": None, "is_new": True, "cookies_exists": False},
    )


@router.get("/accounts/{account_id}/edit")
async def edit_account_page(
    account_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    account = await AccountRepository(session).get(account_id)
    if not account:
        raise HTTPException(404, "Account not found")
    cookies_path = Path(settings.COOKIES_DIR) / f"{account.tg_username}.txt"
    return render(
        request,
        "account_form.html",
        {"account": account, "is_new": False, "cookies_exists": cookies_path.exists()},
    )


@router.get("/accounts/{account_id}/logs")
async def account_logs(
    account_id: int,
    request: Request,
):
    log_file = Path(settings.LOGS_DIR) / "accounts" / f"{account_id}.log"
    logs = []
    if log_file.exists():
        with open(log_file, "r", encoding="utf-8") as f:
            logs = f.readlines()[-300:]
    return render(request, "worker_logs.html", {"logs": logs})


@router.get("/allocation-settings")
async def allocation_settings_page(request: Request):
    return render(request, "allocation_settings.html")


@router.get("/allocation-metrics")
async def metrics_page(request: Request):
    return render(request, "metrics.html")


@router.get("/accounts/{account_id}")
async def account_detail(
    account_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    from app.utils.time_utils import msk_now

    account = await AccountRepository(session).get(account_id)
    if not account:
        raise HTTPException(404, "Account not found")

    today = msk_now().date()
    state = await AccountStateRepository(session).get_for_today(account_id, today)

    responses = (await session.execute(
        select(AccountVacancy)
        .where(AccountVacancy.account_id == account_id)
        .order_by(desc(AccountVacancy.response_date))
        .limit(20)
    )).scalars().all()

    errors = (await session.execute(
        select(ResponseError)
        .where(ResponseError.account_id == account_id)
        .order_by(desc(ResponseError.created_at))
        .limit(20)
    )).scalars().all()

    return render(
        request,
        "account.html",
        {
            "account": account,
            "state": state,
            "auth_paused": is_auth_pause_state(state),
            "responses": responses,
            "errors": errors,
        },
    )
