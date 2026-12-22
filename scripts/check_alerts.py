# scripts/check_alerts.py
"""Проверка эксплуатационных алертов без привязки к транспорту.

Возвращает exit code 1, если есть алерт, и JSON в stdout:
    {"ok": false, "alerts": [{"code": "...", "message": "..."}], "metrics": {...}}

Пороги задаются переменными окружения:
    ALERT_MAX_PARSING_AGE_HOURS=6
    ALERT_AUTH_STREAK=3
    ALERT_UNCONFIRMED_TODAY=1
    ALERT_ZERO_RESPONSES_BY_HOUR=12
    ALERT_UNKNOWN_RATE=0.25
    ALERT_UNKNOWN_MIN_TOTAL=5
    ALERT_LAYOUT_DRIFT_HOURS=24
    ALERT_RESPONSE_LAYOUT_DRIFT_HOURS=24

Запуск:
    python -m scripts.check_alerts
Дальше подключается любой транспорт: Task Scheduler + curl, бот, healthchecks.io.
"""
import asyncio
import json
import os
import sys
from datetime import timedelta

from sqlalchemy import select

from app.db import AsyncSessionLocal
from app.db import stats as db_stats
from app.db.models import ResponseError
from app.hh_client.error_types import ResponseErrorType
from app.hh_client.layout_drift import LAYOUT_DRIFT_ERROR_TYPE
from app.utils.time_utils import msk_day_start_utc_naive, msk_now, utc_now_naive

MAX_PARSING_AGE_HOURS = float(os.environ.get("ALERT_MAX_PARSING_AGE_HOURS", "6"))
AUTH_STREAK = int(os.environ.get("ALERT_AUTH_STREAK", "3"))
UNCONFIRMED_TODAY = int(os.environ.get("ALERT_UNCONFIRMED_TODAY", "1"))
ZERO_BY_HOUR = int(os.environ.get("ALERT_ZERO_RESPONSES_BY_HOUR", "12"))
UNKNOWN_RATE = float(os.environ.get("ALERT_UNKNOWN_RATE", "0.25"))
UNKNOWN_MIN_TOTAL = int(os.environ.get("ALERT_UNKNOWN_MIN_TOTAL", "5"))
LAYOUT_DRIFT_HOURS = float(os.environ.get("ALERT_LAYOUT_DRIFT_HOURS", "24"))
RESPONSE_LAYOUT_DRIFT_HOURS = float(
    os.environ.get("ALERT_RESPONSE_LAYOUT_DRIFT_HOURS", "24")
)

# Серия auth_required (и легаси auth_unknown) для ops-уведомления.
# Не путать с паузой авторизации: она ставится сразу по первому auth_required.
_AUTH_ERROR_TYPES = frozenset({
    ResponseErrorType.AUTH_REQUIRED.value,
    ResponseErrorType.AUTH_UNKNOWN.value,
})


async def _collect() -> tuple[list[dict], dict]:
    now = utc_now_naive()
    today = msk_now().date()
    start_of_day = msk_day_start_utc_naive(today)
    hour_ago = now - timedelta(hours=1)

    async with AsyncSessionLocal() as session:
        last_parsing = await db_stats.last_parsing_at(session)

        responses_today = await db_stats.responses_today(session, start_of_day)

        errors_last_hour = await db_stats.errors_since(session, hour_ago)
        unconfirmed_today = await db_stats.unconfirmed_count_since(
            session, start_of_day
        )

        recent_types = (await session.execute(
            select(ResponseError.error_type)
            .where(db_stats.NOT_UNKNOWN_ERROR)
            .order_by(ResponseError.created_at.desc())
            .limit(AUTH_STREAK)
        )).scalars().all()

        layout_drift_since = now - timedelta(hours=LAYOUT_DRIFT_HOURS)
        parsing_failures = await db_stats.parsing_failures_since(
            session, layout_drift_since
        )
        response_layout_drift_events = await db_stats.response_layout_drift_since(
            session, now - timedelta(hours=RESPONSE_LAYOUT_DRIFT_HOURS)
        )

        selector_breakers_open = await db_stats.open_selector_breakers(session)

    parsing_age = (
        max(0.0, (now - last_parsing).total_seconds()) if last_parsing else None
    )
    responses_success = responses_today.success
    responses_unknown = responses_today.unknown
    layout_drift_events = db_stats.count_layout_drift(parsing_failures)
    layout_drift_selectors = sorted({
        selector or ""
        for error_type, selector, _count in parsing_failures
        if error_type == LAYOUT_DRIFT_ERROR_TYPE
    })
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

    if layout_drift_events:
        selectors_text = ", ".join(
            selector or "—" for selector in layout_drift_selectors
        ) or "—"
        alerts.append({
            "code": "parsing_layout_drift",
            "message": (
                f"Дрейф вёрстки парсинга: {layout_drift_events} failed-записей "
                f"за {LAYOUT_DRIFT_HOURS:g} ч (селекторы: {selectors_text})"
            ),
        })

    if response_layout_drift_events:
        alerts.append({
            "code": "response_layout_drift",
            "message": (
                f"Дрейф вёрстки в откликах: {response_layout_drift_events} "
                f"записей за {RESPONSE_LAYOUT_DRIFT_HOURS:g} ч — проверьте "
                "селекторы отклика"
            ),
        })


    if selector_breakers_open:
        labels = ", ".join(
            f"{b['subsystem']}:{b['selector']}" for b in selector_breakers_open
        )
        alerts.append({
            "code": "selector_breaker_open",
            "message": (
                f"Открыт предохранитель дрейфа: {labels}. "
                "Автосброса нет, нужен ручной сброс после проверки."
            ),
        })

    if len(recent_types) >= AUTH_STREAK and all(
        t in _AUTH_ERROR_TYPES for t in recent_types
    ):
        alerts.append({
            "code": "auth_required_streak",
            "message": (
                f"{AUTH_STREAK} подряд ошибок авторизации "
                "(auth_required/auth_unknown) — обновите cookies"
            ),
        })

    if UNCONFIRMED_TODAY > 0 and unconfirmed_today >= UNCONFIRMED_TODAY:
        alerts.append({
            "code": "unconfirmed_today",
            "message": (
                f"Неподтверждённых откликов сегодня: {unconfirmed_today} "
                f"(порог {UNCONFIRMED_TODAY}) — требуется ручной разбор"
            ),
        })

    if msk_now().hour >= ZERO_BY_HOUR and responses_success == 0:
        alerts.append({
            "code": "zero_responses",
            "message": (
                f"0 успешных откликов к {ZERO_BY_HOUR}:00 МСК"
            ),
        })

    unknown_total = responses_success + responses_unknown
    unknown_ratio = db_stats.unknown_rate(responses_success, responses_unknown)
    if unknown_total >= UNKNOWN_MIN_TOTAL and unknown_ratio >= UNKNOWN_RATE:
        alerts.append({
            "code": "outcome_unknown_rate",
            "message": (
                f"Доля outcome_unknown {unknown_ratio:.0%} "
                f"({responses_unknown}/{unknown_total}) при пороге "
                f"{UNKNOWN_RATE:.0%} — проверьте авторизацию/селекторы"
            ),
        })

    metrics = {
        "last_parsing_age_seconds": (
            round(parsing_age, 1) if parsing_age is not None else None
        ),
        "responses_today_success": responses_success,
        "responses_today_success_with_letter": (
            responses_today.success_with_letter
        ),
        "responses_today_wo_soprovod": responses_today.wo_soprovod,
        "responses_today_unknown": responses_unknown,
        "responses_today_unknown_rate": round(unknown_ratio, 4),
        "response_errors_last_hour": errors_last_hour,
        "unconfirmed_today": unconfirmed_today,
        "recent_error_types": list(recent_types),
        "parsing_layout_drift_events": layout_drift_events,
        "parsing_layout_drift_selectors": layout_drift_selectors,
        "response_layout_drift_events": response_layout_drift_events,
        "selector_breaker_open": selector_breakers_open,
    }
    return alerts, metrics


def main() -> int:
    alerts, metrics = asyncio.run(_collect())
    payload = {"ok": not alerts, "alerts": alerts, "metrics": metrics}
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if not alerts else 1


if __name__ == "__main__":
    sys.exit(main())
