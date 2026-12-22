# app/web/routes/stats.py
"""GET /api/stats, /metrics и /api/questionnaires."""
from datetime import timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import stats as db_stats
from app.db.models import AccountVacancy, Vacancy
from app.db.repositories.account_repo import AccountRepository
from app.db.repositories.account_state_repo import is_auth_pause_state
from app.db.repositories.selector_breaker_repo import SelectorBreakerRepository
from app.hh_client.error_types import ResponseErrorType
from app.hh_client.response_status import ResponseStatus
from app.utils.time_utils import msk_day_start_utc_naive, msk_now, to_msk, utc_now_naive
from app.web.deps import get_session

router = APIRouter()


def _prom_label_escape(value: str) -> str:
    """Экранирование значения label для текстового формата Prometheus."""
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


@router.get("/api/stats")
async def api_stats(session: AsyncSession = Depends(get_session)):
    total_vacancies = await db_stats.count_total_vacancies(session)
    actual_vacancies = await db_stats.count_actual_vacancies(session)
    total_accounts = await db_stats.count_accounts(session)

    today = msk_now().date()
    start_of_day = msk_day_start_utc_naive(today)
    response_counts_today = await db_stats.responses_today(
        session, start_of_day
    )
    errors_today_total = await db_stats.errors_since(session, start_of_day)
    unconfirmed_today = await db_stats.unconfirmed_count_since(session, start_of_day)
    parsing_failures_today = await db_stats.parsing_failures_since(
        session, start_of_day
    )
    parsing_layout_drift_today = db_stats.count_layout_drift(parsing_failures_today)
    response_layout_drift_today = await db_stats.response_layout_drift_since(
        session, start_of_day
    )
    selector_breakers_open = await db_stats.open_selector_breakers(session)

    states, response_counts, error_counts = await db_stats.accounts_daily_breakdown(
        session, today, start_of_day
    )

    accounts = await AccountRepository(session).list_all()
    accounts_data = []
    for acc in accounts:
        acc_id = int(acc.id)  # legacy Column-модель: id типизирован как Column[int]
        state = states.get(acc_id)
        resp_acc = db_stats.responses_for_account(response_counts, acc_id)
        accounts_data.append({
            "id": acc.id,
            "username": acc.tg_username,
            "resume_id": acc.resume_id,
            "is_enabled": acc.is_enabled,
            "done": state.done_count if state else 0,
            "limit": state.daily_limit if state else "?",
            "status": state.status if state else "no data",
            "pause_until": (
                to_msk(state.pause_until).isoformat()
                if state and state.pause_until else None
            ),
            "manual_override": bool(state.manual_override) if state else False,
            "auth_paused": is_auth_pause_state(state),
            "responses_today": resp_acc.success,
            "success_with_letter_today": resp_acc.success_with_letter,
            "wo_soprovod_today": resp_acc.wo_soprovod,
            "unknown_today": resp_acc.unknown,
            "unconfirmed_today": resp_acc.unconfirmed,
            "tests_today": resp_acc.tests,
            "errors_today": error_counts.get(acc_id, 0),
        })

    return {
        "vacancies_total": total_vacancies,
        "vacancies_actual": actual_vacancies,
        "accounts_total": total_accounts,
        "responses_today": response_counts_today.success,
        "success_with_letter_today": response_counts_today.success_with_letter,
        "wo_soprovod_today": response_counts_today.wo_soprovod,
        "unknown_today": response_counts_today.unknown,
        "unconfirmed_today": unconfirmed_today,
        "unknown_rate_today": round(
            db_stats.unknown_rate(
                response_counts_today.success, response_counts_today.unknown
            ),
            4,
        ),
        "errors_today": errors_today_total,
        "parsing_layout_drift_today": parsing_layout_drift_today,
        "response_layout_drift_today": response_layout_drift_today,
        "selector_breaker_open": selector_breakers_open,
        "accounts": accounts_data,
    }


@router.get("/api/questionnaires")
async def api_questionnaires(
    account_id: Optional[int] = None,
    session: AsyncSession = Depends(get_session),
):
    """Очередь вакансий с анкетой/тестом для ручного ответа владельцем."""
    stmt = (
        select(
            AccountVacancy.account_id,
            AccountVacancy.hh_id,
            Vacancy.title,
            Vacancy.url,
            AccountVacancy.response_date,
        )
        .join(Vacancy, Vacancy.hh_id == AccountVacancy.hh_id)
        .where(
            AccountVacancy.response_status
            == ResponseStatus.TEST_REQUIRED.value
        )
        .order_by(AccountVacancy.response_date.desc())
    )
    if account_id is not None:
        stmt = stmt.where(AccountVacancy.account_id == account_id)
    rows = (await session.execute(stmt)).all()
    items = [
        {
            "account_id": int(acc_id),
            "hh_id": hh_id,
            "title": title,
            "url": url,
            "response_date": (
                to_msk(response_date).isoformat() if response_date else None
            ),
        }
        for acc_id, hh_id, title, url, response_date in rows
    ]
    return {"total": len(items), "items": items}


@router.get("/metrics")
async def metrics(session: AsyncSession = Depends(get_session)):
    """Минимальные метрики в формате Prometheus (без внешних зависимостей)."""
    now = utc_now_naive()
    today = msk_now().date()
    start_of_day = msk_day_start_utc_naive(today)
    hour_ago = now - timedelta(hours=1)

    accounts_total = await db_stats.count_accounts(session)
    vacancies_actual = await db_stats.count_actual_vacancies(session)
    response_counts_today = await db_stats.responses_today(
        session, start_of_day
    )
    errors_last_hour = await db_stats.errors_since(session, hour_ago)
    unconfirmed_today = await db_stats.unconfirmed_count_since(session, start_of_day)
    auth_errors_last_hour = await db_stats.errors_since(
        session, hour_ago, error_type=ResponseErrorType.AUTH_REQUIRED.value
    )
    last_parsing = await db_stats.last_parsing_at(session)
    parsing_age = (
        max(0.0, (now - last_parsing).total_seconds())
        if last_parsing else -1.0
    )
    parsing_failures_today = await db_stats.parsing_failures_since(
        session, start_of_day
    )
    parsing_layout_drift_today = db_stats.count_layout_drift(parsing_failures_today)
    response_layout_drift_today = await db_stats.response_layout_drift_since(
        session, start_of_day
    )
    selector_breakers_open = await db_stats.open_selector_breakers(session)

    lines = [
        "# HELP hhparser_accounts_total Количество аккаунтов",
        "# TYPE hhparser_accounts_total gauge",
        f"hhparser_accounts_total {accounts_total}",
        "# TYPE hhparser_vacancies_actual gauge",
        f"hhparser_vacancies_actual {vacancies_actual}",
        "# TYPE hhparser_responses_today gauge",
        f'hhparser_responses_today{{outcome="success"}} '
        f"{response_counts_today.success}",
        f'hhparser_responses_today{{outcome="unknown"}} '
        f"{response_counts_today.unknown}",
        "# TYPE hhparser_success_with_letter_today gauge",
        f"hhparser_success_with_letter_today "
        f"{response_counts_today.success_with_letter}",
        "# TYPE hhparser_wo_soprovod_today gauge",
        f"hhparser_wo_soprovod_today {response_counts_today.wo_soprovod}",
        "# TYPE hhparser_unconfirmed_today gauge",
        f"hhparser_unconfirmed_today {unconfirmed_today}",
        "# TYPE hhparser_outcome_unknown_rate_today gauge",
        "hhparser_outcome_unknown_rate_today "
        f"{db_stats.unknown_rate(response_counts_today.success, response_counts_today.unknown):.4f}",
        "# TYPE hhparser_response_errors_last_hour gauge",
        f"hhparser_response_errors_last_hour {errors_last_hour}",
        "# TYPE hhparser_auth_errors_last_hour gauge",
        f"hhparser_auth_errors_last_hour {auth_errors_last_hour}",
        "# TYPE hhparser_last_parsing_age_seconds gauge",
        f"hhparser_last_parsing_age_seconds {parsing_age:.0f}",
        "# TYPE hhparser_parsing_layout_drift_today gauge",
        f"hhparser_parsing_layout_drift_today {parsing_layout_drift_today}",
        "# TYPE hhparser_response_layout_drift_today gauge",
        f"hhparser_response_layout_drift_today {response_layout_drift_today}",
        "# TYPE hhparser_selector_breaker_open gauge",
        f"hhparser_selector_breaker_open {len(selector_breakers_open)}",
        "# TYPE hhparser_parsing_failures_today gauge",
        *[
            "hhparser_parsing_failures_today{"
            f'error_type="{_prom_label_escape(error_type or "")}",'
            f'selector="{_prom_label_escape(selector or "")}"'
            f"}} {count}"
            for error_type, selector, count in parsing_failures_today
        ],
    ]
    return PlainTextResponse("\n".join(lines) + "\n")


class BreakerResetRequest(BaseModel):
    subsystem: str
    selector: str | None = None
    note: str
    confirm: bool = False
    reset_by: str = "web-ui"


@router.post("/api/selector-breaker/reset")
async def reset_selector_breaker(
    payload: BreakerResetRequest,
    session: AsyncSession = Depends(get_session),
):
    if not payload.confirm:
        raise HTTPException(status_code=400, detail="Требуется подтверждение сброса")
    if payload.subsystem not in {"parsing", "response"}:
        raise HTTPException(status_code=400, detail="Неизвестная подсистема")
    note = (payload.note or "").strip()
    if not note:
        raise HTTPException(status_code=400, detail="Укажите причину/комментарий сброса")
    repo = SelectorBreakerRepository(session)
    rows = await repo.reset_open(
        subsystem=payload.subsystem,
        selector=payload.selector or None,
        reset_by=payload.reset_by or "web-ui",
        reset_note=note,
    )
    return {
        "status": "ok",
        "reset_count": len(rows),
        "items": [
            {
                "id": row.id,
                "subsystem": row.subsystem,
                "selector": row.selector,
                "reset_by": row.reset_by,
                "reset_note": row.reset_note,
            }
            for row in rows
        ],
    }
