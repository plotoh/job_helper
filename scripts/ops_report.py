# scripts/ops_report.py
"""Снимок эксплуатационных метрик в JSON (для ручного запуска/крона).

    python -m scripts.ops_report
"""
import asyncio
import json
from datetime import timedelta
from pathlib import Path

from app.config import settings
from app.db import AsyncSessionLocal
from app.db import stats as db_stats
from app.hh_client.error_types import ResponseErrorType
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

    async with AsyncSessionLocal() as session:
        accounts_total = await db_stats.count_accounts(session)
        vacancies_actual = await db_stats.count_actual_vacancies(session)
        responses_success, responses_unknown = await db_stats.responses_today(
            session, start_of_day
        )
        responses_wo_soprovod = await db_stats.wo_soprovod_today(
            session, start_of_day
        )
        errors_last_hour = await db_stats.errors_since(session, hour_ago)
        auth_errors_last_hour = await db_stats.errors_since(
            session, hour_ago, error_type=ResponseErrorType.AUTH_REQUIRED.value
        )
        unconfirmed_today = await db_stats.unconfirmed_count_since(
            session, start_of_day
        )
        response_layout_drift_today = await db_stats.response_layout_drift_since(
            session, start_of_day
        )
        last_parsing = await db_stats.last_parsing_at(session)

    return {
        "generated_at_utc": now.isoformat(),
        "accounts_total": accounts_total,
        "vacancies_actual": vacancies_actual,
        "responses_today": {
            "success": responses_success,
            "wo_soprovod": responses_wo_soprovod,
            "unknown": responses_unknown,
        },
        "response_errors_last_hour": errors_last_hour,
        "unconfirmed_today": unconfirmed_today,
        "response_layout_drift_today": response_layout_drift_today,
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
