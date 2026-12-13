# scripts/check_alerts.py
"""Проверка эксплуатационных алертов без привязки к транспорту.

Возвращает exit code 1, если есть алерт, и JSON в stdout:
    {"ok": false, "alerts": [{"code": "...", "message": "..."}], "metrics": {...}}

Пороги задаются переменными окружения:
    ALERT_MAX_PARSING_AGE_HOURS=6
    ALERT_AUTH_STREAK=3
    ALERT_ZERO_RESPONSES_BY_HOUR=12

Запуск:
    python -m scripts.check_alerts
Дальше подключается любой транспорт: Task Scheduler + curl, бот, healthchecks.io.
"""
import asyncio
import json
import os
import sys
from datetime import timedelta

from sqlalchemy import func, or_, select

from app.db import AsyncSessionLocal
from app.db.models import AccountVacancy, ParsingLog, ResponseError
from app.hh_client.response_status import SUCCESS_STATUSES
from app.utils.time_utils import msk_day_start_utc_naive, msk_now, utc_now_naive

MAX_PARSING_AGE_HOURS = float(os.environ.get("ALERT_MAX_PARSING_AGE_HOURS", "6"))
AUTH_STREAK = int(os.environ.get("ALERT_AUTH_STREAK", "3"))
ZERO_BY_HOUR = int(os.environ.get("ALERT_ZERO_RESPONSES_BY_HOUR", "12"))


async def _collect() -> tuple[list[dict], dict]:
    now = utc_now_naive()
    today = msk_now().date()
    start_of_day = msk_day_start_utc_naive(today)
    hour_ago = now - timedelta(hours=1)

    not_unknown = or_(
        ResponseError.error_type.is_(None),
        ResponseError.error_type != "outcome_unknown",
    )

    async with AsyncSessionLocal() as session:
        last_parsing = (await session.execute(
            select(func.max(ParsingLog.finished_at))
        )).scalar() or (await session.execute(
            select(func.max(ParsingLog.started_at))
        )).scalar()

        responses_success = (await session.execute(
            select(func.count(AccountVacancy.hh_id)).where(
                AccountVacancy.response_date >= start_of_day,
                AccountVacancy.response_status.in_(SUCCESS_STATUSES),
            )
        )).scalar() or 0

        errors_last_hour = (await session.execute(
            select(func.count(ResponseError.id)).where(
                ResponseError.created_at >= hour_ago, not_unknown
            )
        )).scalar() or 0

        recent_types = (await session.execute(
            select(ResponseError.error_type)
            .order_by(ResponseError.created_at.desc())
            .limit(AUTH_STREAK)
        )).scalars().all()

    parsing_age = (
        max(0.0, (now - last_parsing).total_seconds()) if last_parsing else None
    )
    alerts: list[dict] = []

    if parsing_age is None:
        alerts.append({
            "code": "parsing_never_ran",
            "message": "В parsing_log нет ни одной записи",
        })
    elif parsing_age > MAX_PARSING_AGE_HOURS * 3600:
        alerts.append({
            "code": "parsing_stale",
            "message": (
                f"Парсинг не запускался {parsing_age / 3600:.1f} ч "
                f"(порог {MAX_PARSING_AGE_HOURS} ч)"
            ),
        })

    if len(recent_types) >= AUTH_STREAK and all(
        t == "auth" for t in recent_types
    ):
        alerts.append({
            "code": "auth_required_streak",
            "message": (
                f"{AUTH_STREAK} подряд ошибок auth_required — обновите cookies"
            ),
        })

    if msk_now().hour >= ZERO_BY_HOUR and responses_success == 0:
        alerts.append({
            "code": "zero_responses",
            "message": (
                f"0 успешных откликов к {ZERO_BY_HOUR}:00 МСК"
            ),
        })

    metrics = {
        "last_parsing_age_seconds": (
            round(parsing_age, 1) if parsing_age is not None else None
        ),
        "responses_today_success": responses_success,
        "response_errors_last_hour": errors_last_hour,
        "recent_error_types": list(recent_types),
    }
    return alerts, metrics


def main() -> int:
    alerts, metrics = asyncio.run(_collect())
    payload = {"ok": not alerts, "alerts": alerts, "metrics": metrics}
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if not alerts else 1


if __name__ == "__main__":
    sys.exit(main())
