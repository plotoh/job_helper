# app/scheduler/day_policy.py
"""Чистая политика рабочего дня аккаунта: (состояние, время) -> действие.

Выделено из AccountWorker._run_iteration, чтобы расписание дня
(старт/конец/паузы/manual override) тестировалось без БД и браузера.
Порядок веток и семантика повторяют legacy-логику один в один.
"""
import random
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from enum import Enum, auto
from typing import Optional

from app.utils.time_utils import MSK_TZ, as_utc_naive


class DayActionKind(Enum):
    MANUAL_RESPONSE = auto()       # manual override: поспать и откликнуться
    SLEEP_UNTIL_WORK_START = auto()
    END_OF_DAY = auto()            # конец дня/завершено: спать до завтрашнего старта
    PAUSED_UNTIL = auto()          # пауза по pause_until ещё не истекла
    SCHEDULED_PAUSE = auto()       # пауза из расписания на сегодня
    RESPOND_AFTER_INTERVAL = auto()
    NONE = auto()                  # ничего не делать в этой итерации


@dataclass(frozen=True)
class DayAction:
    kind: DayActionKind
    sleep_seconds: float = 0.0
    mark_completed: bool = False
    clear_pause: bool = False
    pause_end: Optional[time] = None
    next_start: Optional[datetime] = None


def check_pause(current_time: time, pauses: list) -> tuple[bool, Optional[time]]:
    for p in pauses:
        start = datetime.strptime(p['start'], "%H:%M").time()
        end = datetime.strptime(p['end'], "%H:%M").time()
        if start <= current_time < end:
            return True, end
    return False, None


def next_pause_start(current_time: time, pauses: list) -> Optional[time]:
    starts = [datetime.strptime(p['start'], "%H:%M").time() for p in pauses]
    future_starts = [t for t in starts if t > current_time]
    return min(future_starts) if future_starts else None


def decide_day_action(
    now: datetime,
    *,
    now_utc_naive: datetime,
    state_status: Optional[str],
    state_pauses: list,
    manual_override: bool,
    pause_until,
    work_start: time,
    work_end: time,
) -> DayAction:
    """Решение для обычного режима и manual override (лимит/браузер — вне политики)."""
    current_time = now.time()

    # MANUAL OVERRIDE: игнорируем расписание и паузы
    if manual_override:
        return DayAction(
            kind=DayActionKind.MANUAL_RESPONSE,
            sleep_seconds=random.uniform(34, 117),
        )

    # --- До начала рабочего дня ---
    if current_time < work_start:
        start_dt = datetime.combine(now.date(), work_start).replace(tzinfo=MSK_TZ)
        return DayAction(
            kind=DayActionKind.SLEEP_UNTIL_WORK_START,
            sleep_seconds=(start_dt - now).total_seconds(),
        )

    # --- После конца рабочего дня / завершено ---
    if current_time >= work_end or state_status == 'completed':
        tomorrow = now.date() + timedelta(days=1)
        next_start = datetime.combine(tomorrow, work_start).replace(tzinfo=MSK_TZ)
        return DayAction(
            kind=DayActionKind.END_OF_DAY,
            sleep_seconds=(next_start - now).total_seconds(),
            mark_completed=state_status != 'completed',
            next_start=next_start,
        )

    clear_pause = False

    # --- Пауза по pause_until ---
    if state_status == 'paused' and pause_until:
        pause_until_naive = as_utc_naive(pause_until)
        if pause_until_naive > now_utc_naive:
            return DayAction(
                kind=DayActionKind.PAUSED_UNTIL,
                sleep_seconds=(pause_until_naive - now_utc_naive).total_seconds(),
            )
        clear_pause = True  # пауза истекла: статус сбросит вызывающий код

    # --- Запланированные паузы из расписания ---
    in_pause, pause_end = check_pause(current_time, state_pauses)
    if in_pause:
        pause_end_dt = datetime.combine(now.date(), pause_end).replace(tzinfo=MSK_TZ)
        sleep_seconds = (pause_end_dt - now).total_seconds()
        if sleep_seconds <= 0:
            return DayAction(kind=DayActionKind.NONE, clear_pause=clear_pause)
        return DayAction(
            kind=DayActionKind.SCHEDULED_PAUSE,
            sleep_seconds=sleep_seconds,
            clear_pause=clear_pause,
            pause_end=pause_end,
        )

    # --- Интервал до следующего отклика ---
    upcoming = next_pause_start(current_time, state_pauses)
    max_sleep = None
    if upcoming:
        next_pause_dt = datetime.combine(now.date(), upcoming).replace(tzinfo=MSK_TZ)
        seconds_to_pause = (next_pause_dt - now).total_seconds()
        max_sleep = max(0.0, seconds_to_pause - 60)

    min_interval = 34
    max_interval = 117
    upper_bound = min(max_interval, max_sleep) if max_sleep is not None else max_interval
    if upper_bound < min_interval:
        upper_bound = min_interval

    return DayAction(
        kind=DayActionKind.RESPOND_AFTER_INTERVAL,
        sleep_seconds=random.uniform(min_interval, upper_bound),
        clear_pause=clear_pause,
    )
