from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, or_, select, true
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.notifier import TelegramNotifier
from app.config import settings
from app.db.models import AccountVacancy, AlertState, ResponseError, SelectorBreaker
from app.hh_client.response_status import TERMINAL_STATUSES, ResponseStatus

logger = logging.getLogger(__name__)

DRIFT_ALERT_TYPE = "selector_breaker_drift"
UNCONFIRMED_ALERT_TYPE = "unconfirmed_share"


def _utc_naive(now: datetime | None = None) -> datetime:
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now
    return now.astimezone(timezone.utc).replace(tzinfo=None)


@dataclass
class AlertDecision:
    alert_type: str
    should_send: bool
    reason: str
    dedup_key: str | None
    payload: dict[str, Any]


async def _get_state(session: AsyncSession, alert_type: str) -> AlertState | None:
    return await session.get(AlertState, alert_type)


def _insert_for_session(session: AsyncSession):
    bind = session.get_bind()
    dialect = bind.dialect.name if bind is not None else ""
    if dialect == "postgresql":
        return pg_insert
    if dialect == "sqlite":
        return sqlite_insert
    # Fallback: try generic insert with on_conflict_do_update (works for sqlite/pg in SA2)
    from sqlalchemy import insert as generic_insert

    return generic_insert


async def _upsert_state_observability(
    session: AsyncSession,
    *,
    alert_type: str,
    dedup_key: str | None,
    now: datetime,
    payload: dict[str, Any],
) -> None:
    """Persist last seen payload/dedup without consuming cooldown/send markers."""
    insert_fn = _insert_for_session(session)
    stmt = insert_fn(AlertState).values(
        alert_type=alert_type,
        dedup_key=dedup_key,
        last_sent_at=None,
        cooldown_until=None,
        last_payload=payload,
        updated_at=now,
    )
    excluded = stmt.excluded
    stmt = stmt.on_conflict_do_update(
        index_elements=["alert_type"],
        set_={
            "dedup_key": excluded.dedup_key,
            "last_payload": excluded.last_payload,
            "updated_at": excluded.updated_at,
            # preserve last_sent_at/cooldown_until
            "last_sent_at": AlertState.last_sent_at,
            "cooldown_until": AlertState.cooldown_until,
        },
    )
    await session.execute(stmt)
    await session.flush()


async def _claim_send_slot(
    session: AsyncSession,
    *,
    alert_type: str,
    dedup_key: str | None,
    now: datetime,
    cooldown_minutes: int,
    payload: dict[str, Any],
) -> bool:
    """Atomically claim the right to send an alert.

    Returns True only for the winner when cooldown is not active and the same
    condition was not already sent (dedup). Prevents double-send under
    concurrent dispatchers.
    """
    insert_fn = _insert_for_session(session)
    cooldown_until = now + timedelta(minutes=cooldown_minutes)
    stmt = insert_fn(AlertState).values(
        alert_type=alert_type,
        dedup_key=dedup_key,
        last_sent_at=now,
        cooldown_until=cooldown_until,
        last_payload=payload,
        updated_at=now,
    )
    excluded = stmt.excluded
    # Send allowed when no active cooldown and not a duplicate already-sent condition.
    allowed = or_(
        AlertState.cooldown_until.is_(None),
        AlertState.cooldown_until <= now,
    )
    # dedup_key is always a non-empty string for triggered decisions; keep a safe fallback.
    if dedup_key is None:
        not_duplicate = true()
    else:
        not_duplicate = or_(
            AlertState.last_sent_at.is_(None),
            AlertState.dedup_key.is_(None),
            AlertState.dedup_key != dedup_key,
        )
    stmt = stmt.on_conflict_do_update(
        index_elements=["alert_type"],
        set_={
            "dedup_key": excluded.dedup_key,
            "last_sent_at": excluded.last_sent_at,
            "cooldown_until": excluded.cooldown_until,
            "last_payload": excluded.last_payload,
            "updated_at": excluded.updated_at,
        },
        where=allowed & not_duplicate,
    ).returning(AlertState.alert_type)
    res = await session.execute(stmt)
    claimed = res.scalar_one_or_none() is not None
    await session.flush()
    return claimed


async def _release_failed_claim(
    session: AsyncSession,
    *,
    alert_type: str,
    dedup_key: str | None,
    claimed_at: datetime,
    payload: dict[str, Any],
) -> None:
    """Release a claimed send slot when notifier send failed.

    Clears send markers only if our claim is still the active row, so a failed
    external send does not consume cooldown and can be retried.
    """
    from sqlalchemy import update

    where = [
        AlertState.alert_type == alert_type,
        AlertState.last_sent_at == claimed_at,
    ]
    if dedup_key is None:
        where.append(AlertState.dedup_key.is_(None))
    else:
        where.append(AlertState.dedup_key == dedup_key)
    await session.execute(
        update(AlertState)
        .where(*where)
        .values(
            last_sent_at=None,
            cooldown_until=None,
            last_payload=payload,
            updated_at=claimed_at,
        )
    )
    await session.flush()


def _cooldown_active(state: AlertState | None, now: datetime) -> bool:
    return bool(state and state.cooldown_until and state.cooldown_until > now)


async def evaluate_drift_breaker_alert(session: AsyncSession, *, now: datetime | None = None) -> AlertDecision:
    now_utc = _utc_naive(now)
    window_minutes = int(getattr(settings, "ALERT_DRIFT_WINDOW_MINUTES", 15))
    threshold = int(getattr(settings, "ALERT_DRIFT_LAYOUT_THRESHOLD", 3))
    since = now_utc - timedelta(minutes=window_minutes)

    open_breakers = list((await session.execute(
        select(SelectorBreaker)
        .where(SelectorBreaker.subsystem == "response")
        .where(SelectorBreaker.status == "open")
        .order_by(SelectorBreaker.triggered_at.desc(), SelectorBreaker.id.desc())
    )).scalars().all())

    drift_count = (await session.execute(
        select(func.count(ResponseError.id))
        .where(ResponseError.error_type == "layout_drift")
        .where(ResponseError.created_at >= since)
        .where(ResponseError.created_at <= now_utc)
    )).scalar_one()

    open_ids = [int(b.id) for b in open_breakers]
    payload = {
        "open_response_breaker_ids": open_ids,
        "open_response_breaker_count": len(open_ids),
        "layout_drift_count_window": int(drift_count or 0),
        "window_minutes": window_minutes,
        "threshold": threshold,
    }

    triggered = bool(open_ids) or int(drift_count or 0) >= threshold
    if not triggered:
        return AlertDecision(DRIFT_ALERT_TYPE, False, "not_triggered", None, payload)

    dedup_key = (
        f"open:{','.join(map(str, open_ids))}|drift:{int(drift_count or 0)}>={threshold}@{window_minutes}m"
        if open_ids
        else f"drift:{int(drift_count or 0)}>={threshold}@{window_minutes}m"
    )
    state = await _get_state(session, DRIFT_ALERT_TYPE)
    if _cooldown_active(state, now_utc):
        return AlertDecision(DRIFT_ALERT_TYPE, False, "cooldown_active", dedup_key, payload)
    if state and state.dedup_key == dedup_key and state.last_sent_at is not None:
        # same condition already sent; do not spam until condition changes
        return AlertDecision(DRIFT_ALERT_TYPE, False, "duplicate_condition", dedup_key, payload)
    return AlertDecision(DRIFT_ALERT_TYPE, True, "triggered", dedup_key, payload)


async def evaluate_unconfirmed_share_alert(session: AsyncSession, *, now: datetime | None = None) -> AlertDecision:
    now_utc = _utc_naive(now)
    window_hours = int(getattr(settings, "ALERT_UNCONFIRMED_WINDOW_HOURS", 24))
    min_attempts = int(getattr(settings, "ALERT_UNCONFIRMED_MIN_ATTEMPTS", 5))
    threshold = float(getattr(settings, "ALERT_UNCONFIRMED_SHARE_THRESHOLD", 0.10))
    since = now_utc - timedelta(hours=window_hours)

    rows = (await session.execute(
        select(AccountVacancy.response_status, func.count(AccountVacancy.hh_id))
        .where(AccountVacancy.response_date.is_not(None))
        .where(AccountVacancy.response_date >= since)
        .where(AccountVacancy.response_date <= now_utc)
        .where(AccountVacancy.response_status.in_(list(TERMINAL_STATUSES)))
        .group_by(AccountVacancy.response_status)
    )).all()
    counts = {str(status): int(cnt or 0) for status, cnt in rows}
    unconfirmed = counts.get(ResponseStatus.UNCONFIRMED.value, 0)
    terminal_total = sum(counts.values())
    share = (unconfirmed / terminal_total) if terminal_total else 0.0

    payload = {
        "window_hours": window_hours,
        "min_attempts": min_attempts,
        "threshold": threshold,
        "terminal_total": terminal_total,
        "unconfirmed": unconfirmed,
        "share": share,
        "status_counts": counts,
    }

    triggered = terminal_total >= min_attempts and share > threshold
    if not triggered:
        return AlertDecision(UNCONFIRMED_ALERT_TYPE, False, "not_triggered", None, payload)

    dedup_key = f"unconfirmed:{unconfirmed}/{terminal_total}@{window_hours}h>{threshold}"
    state = await _get_state(session, UNCONFIRMED_ALERT_TYPE)
    if _cooldown_active(state, now_utc):
        return AlertDecision(UNCONFIRMED_ALERT_TYPE, False, "cooldown_active", dedup_key, payload)
    if state and state.dedup_key == dedup_key and state.last_sent_at is not None:
        return AlertDecision(UNCONFIRMED_ALERT_TYPE, False, "duplicate_condition", dedup_key, payload)
    return AlertDecision(UNCONFIRMED_ALERT_TYPE, True, "triggered", dedup_key, payload)


def _format_drift_message(payload: dict[str, Any]) -> str:
    return (
        "⚠ HH Parser: drift/breaker alert\n"
        f"open_response_breakers={payload.get('open_response_breaker_count')}\n"
        f"layout_drift_last_{payload.get('window_minutes')}m={payload.get('layout_drift_count_window')} (threshold={payload.get('threshold')})\n"
        f"breaker_ids={payload.get('open_response_breaker_ids')}"
    )


def _format_unconfirmed_message(payload: dict[str, Any]) -> str:
    share = float(payload.get('share') or 0.0)
    return (
        "⚠ HH Parser: unconfirmed share alert\n"
        f"unconfirmed={payload.get('unconfirmed')}/{payload.get('terminal_total')} ({share:.1%})\n"
        f"window={payload.get('window_hours')}h min_attempts={payload.get('min_attempts')} threshold={float(payload.get('threshold') or 0.0):.1%}"
    )


async def dispatch_alerts(session: AsyncSession, *, now: datetime | None = None, notifier: TelegramNotifier | None = None, commit: bool = False) -> list[dict[str, Any]]:
    now_utc = _utc_naive(now)
    notifier = notifier or TelegramNotifier()
    cooldown_minutes = int(getattr(settings, "ALERT_COOLDOWN_MINUTES", 60))
    results: list[dict[str, Any]] = []

    for decision, formatter in (
        (await evaluate_drift_breaker_alert(session, now=now_utc), _format_drift_message),
        (await evaluate_unconfirmed_share_alert(session, now=now_utc), _format_unconfirmed_message),
    ):
        sent = False
        send_reason = decision.reason
        if decision.should_send:
            if not notifier.is_configured():
                notify = await notifier.send_message(formatter(decision.payload))
                sent = notify.sent
                send_reason = notify.reason
                await _upsert_state_observability(
                    session,
                    alert_type=decision.alert_type,
                    dedup_key=decision.dedup_key,
                    now=now_utc,
                    payload=decision.payload,
                )
            else:
                claimed = await _claim_send_slot(
                    session,
                    alert_type=decision.alert_type,
                    dedup_key=decision.dedup_key,
                    now=now_utc,
                    cooldown_minutes=cooldown_minutes,
                    payload=decision.payload,
                )
                if claimed:
                    notify = await notifier.send_message(formatter(decision.payload))
                    sent = notify.sent
                    send_reason = notify.reason
                    if not sent:
                        await _release_failed_claim(
                            session,
                            alert_type=decision.alert_type,
                            dedup_key=decision.dedup_key,
                            claimed_at=now_utc,
                            payload=decision.payload,
                        )
                else:
                    send_reason = "cooldown_or_duplicate_race"
        else:
            # keep last seen payload for observability; do not extend cooldown
            await _upsert_state_observability(
                session,
                alert_type=decision.alert_type,
                dedup_key=decision.dedup_key,
                now=now_utc,
                payload=decision.payload,
            )
        results.append({
            "alert_type": decision.alert_type,
            "triggered": decision.should_send,
            "decision_reason": decision.reason,
            "sent": sent,
            "send_reason": send_reason,
            "dedup_key": decision.dedup_key,
            "payload": decision.payload,
        })

    if commit:
        await session.commit()
    return results
