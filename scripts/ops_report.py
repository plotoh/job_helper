# scripts/ops_report.py
"""Снимок эксплуатационных метрик в JSON (для ручного запуска/крона).

    python -m scripts.ops_report
"""
import asyncio
import json
from datetime import timedelta
from pathlib import Path

from sqlalchemy import func, or_, select

from app.config import settings
from app.db import AsyncSessionLocal
from app.db.models import Account, AccountVacancy, ParsingLog, ResponseError, Vacancy
from app.hh_client.response_status import SUCCESS_STATUSES
from app.utils.time_utils import msk_day_start_utc_naive, msk_now, utc_now_naive


def _dir_size_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    total = 0
    for p in path.rglob("*"):
        try:
            if p.is_file():
                total += p.stat().st_size
        except OSError:
            continue
    return total


async def _collect() -> dict:
    now = utc_now_naive()
    today = msk_now().date()
    start_of_day = msk_day_start_utc_naive(today)
    hour_ago = now - timedelta(hours=1)

    not_unknown = or_(
        ResponseError.error_type.is_(None),
        ResponseError.error_type != "outcome_unknown",
    )

    async with AsyncSessionLocal() as session:
        accounts_total = (await session.execute(
            select(func.count(Account.id))
        )).scalar() or 0
        vacancies_actual = (await session.execute(
            select(func.count(Vacancy.hh_id)).where(Vacancy.is_actual == True)
        )).scalar() or 0
        responses_success = (await session.execute(
            select(func.count(AccountVacancy.hh_id)).where(
                AccountVacancy.response_date >= start_of_day,
                AccountVacancy.response_status.in_(SUCCESS_STATUSES),
            )
        )).scalar() or 0
        responses_unknown = (await session.execute(
            select(func.count(AccountVacancy.hh_id)).where(
                AccountVacancy.response_date >= start_of_day,
                AccountVacancy.response_status == "outcome_unknown",
            )
        )).scalar() or 0
        errors_last_hour = (await session.execute(
            select(func.count(ResponseError.id)).where(
                ResponseError.created_at >= hour_ago, not_unknown
            )
        )).scalar() or 0
        auth_errors_last_hour = (await session.execute(
            select(func.count(ResponseError.id)).where(
                ResponseError.created_at >= hour_ago,
                ResponseError.error_type == "auth",
            )
        )).scalar() or 0
        last_parsing = (await session.execute(
            select(func.max(ParsingLog.finished_at))
        )).scalar() or (await session.execute(
            select(func.max(ParsingLog.started_at))
        )).scalar()

    return {
        "generated_at_utc": now.isoformat(),
        "accounts_total": accounts_total,
        "vacancies_actual": vacancies_actual,
        "responses_today": {
            "success": responses_success,
            "unknown": responses_unknown,
        },
        "response_errors_last_hour": errors_last_hour,
        "auth_errors_last_hour": auth_errors_last_hour,
        "last_parsing_at_utc": last_parsing.isoformat() if last_parsing else None,
        "last_parsing_age_seconds": (
            round((now - last_parsing).total_seconds(), 1) if last_parsing else None
        ),
        "logs_dir": settings.LOGS_DIR,
        "logs_size_bytes": _dir_size_bytes(Path(settings.LOGS_DIR)),
    }


def main() -> None:
    print(json.dumps(asyncio.run(_collect()), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
