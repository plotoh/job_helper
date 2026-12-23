# app/scheduler/daily_planner.py
import random
from typing import Dict, List

from app.config import settings


def generate_pauses(
        work_start_hour: int = None,
        work_start_minute: int = None,
        work_end_hour: int = None,
        work_end_minute: int = None,
        pause_count: int = None,
        pause_min: int = None,
        pause_max: int = None,
        min_gap: int = None,
) -> List[Dict[str, str]]:
    work_start_hour = work_start_hour if work_start_hour is not None else settings.WORK_START_HOUR
    work_start_minute = work_start_minute if work_start_minute is not None else settings.WORK_START_MINUTE
    work_end_hour = work_end_hour if work_end_hour is not None else settings.WORK_END_HOUR
    work_end_minute = work_end_minute if work_end_minute is not None else settings.WORK_END_MINUTE
    pause_count = pause_count if pause_count is not None else settings.PAUSE_COUNT
    pause_min = pause_min if pause_min is not None else settings.PAUSE_MIN_MINUTES
    pause_max = pause_max if pause_max is not None else settings.PAUSE_MAX_MINUTES
    min_gap = min_gap if min_gap is not None else settings.MIN_GAP_MINUTES

    start_minutes = work_start_hour * 60 + work_start_minute
    end_minutes = work_end_hour * 60 + work_end_minute

    pauses: List[Dict[str, str]] = []
    attempts = 0
    max_attempts = 1000
    while len(pauses) < pause_count and attempts < max_attempts:
        durations = [random.randint(pause_min, pause_max) for _ in range(pause_count)]
        temp_pauses = []
        current_start = start_minutes
        valid = True
        for i in range(pause_count):
            max_start = end_minutes - durations[i]
            if current_start > max_start:
                valid = False
                break
            start = random.randint(current_start, max_start)
            end = start + durations[i]
            temp_pauses.append({"start": start, "end": end})
            current_start = end + min_gap
        if valid:
            pauses = [
                {
                    "start": f"{p['start'] // 60:02d}:{p['start'] % 60:02d}",
                    "end": f"{p['end'] // 60:02d}:{p['end'] % 60:02d}",
                }
                for p in temp_pauses
            ]
            break
        attempts += 1

    if not pauses:
        step = (end_minutes - start_minutes) // (pause_count + 1) if pause_count else 0
        for i in range(1, pause_count + 1):
            start = start_minutes + i * step - pause_min // 2
            end = start + pause_min
            pauses.append({
                "start": f"{start // 60:02d}:{start % 60:02d}",
                "end": f"{end // 60:02d}:{end % 60:02d}",
            })
    return pauses


def generate_daily_limit(min_limit: int = None, max_limit: int = None) -> int:
    min_limit = min_limit if min_limit is not None else settings.DAILY_LIMIT_MIN
    max_limit = max_limit if max_limit is not None else settings.DAILY_LIMIT_MAX
    return random.randint(min_limit, max_limit)


async def ensure_daily_state(state_repo, account_id, today, cfg: Dict, *, status: str = "active"):
    """Получить стейт на сегодня или создать (лимит+паузы из cfg).

    Единая точка создания для AccountWorker и Worker._daily_planner_loop:
    раньше логика дублировалась, а статус расходился ('active' vs 'pending'
    в зависимости от того, кто создал). Статус теперь параметр вызывающего.
    Возвращает (state, created).
    """
    existing = await state_repo.get_for_today(account_id, today)
    if existing is not None:
        return existing, False

    # Issue #13: per-account fixed daily_limit from settings (applies on new day creation only).
    configured_limit = None
    session = getattr(state_repo, "session", None)
    if session is not None:
        from sqlalchemy import select as _select

        from app.db.models import AccountAllocationSettings

        row = (await session.execute(
            _select(AccountAllocationSettings.daily_limit).where(AccountAllocationSettings.account_id == account_id)
        )).scalar_one_or_none()
        if row is not None:
            configured_limit = int(row)

    if configured_limit is not None:
        if configured_limit < 0:
            configured_limit = 0
        limit = configured_limit
    else:
        limit = generate_daily_limit(cfg["daily_limit_min"], cfg["daily_limit_max"])
    pauses = generate_pauses(
        cfg["work_start_hour"], cfg["work_start_minute"],
        cfg["work_end_hour"], cfg["work_end_minute"],
        cfg["pause_count"],
        cfg["pause_min_minutes"], cfg["pause_max_minutes"],
        cfg["min_gap_minutes"],
    )
    data = {
        'daily_limit': limit,
        'pauses': pauses,
        'done_count': 0,
        'status': status,
        'manual_override': False,
    }
    state = await state_repo.create_or_update(account_id, today, data)
    return state, True
