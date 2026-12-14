# tests/test_day_policy.py
"""Чистая политика дня: ветвление decide_day_action без БД и браузера."""
from datetime import datetime, time

from app.scheduler import day_policy
from app.scheduler.day_policy import DayActionKind, decide_day_action
from app.utils.time_utils import MSK_TZ

WORK_START = time(9, 13)
WORK_END = time(18, 41)


def _decide(now, mocker, **overrides):
    kwargs = dict(
        now_utc_naive=datetime(2026, 12, 14, 7, 0),
        state_status="active",
        state_pauses=[],
        manual_override=False,
        pause_until=None,
        work_start=WORK_START,
        work_end=WORK_END,
    )
    kwargs.update(overrides)
    return decide_day_action(now, **kwargs)


def _at(hour, minute=0, second=0):
    return datetime(2026, 12, 14, hour, minute, second, tzinfo=MSK_TZ)


def test_manual_override_ignores_schedule(mocker):
    mocker.patch.object(day_policy.random, "uniform", return_value=55.0)
    action = _decide(_at(3, 0), mocker, manual_override=True)
    assert action.kind is DayActionKind.MANUAL_RESPONSE
    assert action.sleep_seconds == 55.0


def test_before_work_start(mocker):
    action = _decide(_at(8, 0), mocker)
    assert action.kind is DayActionKind.SLEEP_UNTIL_WORK_START
    assert action.sleep_seconds == 73 * 60  # 08:00 -> 09:13


def test_after_work_end_marks_completed(mocker):
    action = _decide(_at(19, 0), mocker)
    assert action.kind is DayActionKind.END_OF_DAY
    assert action.mark_completed is True
    # 19:00 -> завтра 09:13 = 14ч13мин
    assert action.sleep_seconds == 14 * 3600 + 13 * 60


def test_completed_status_during_day_is_end_of_day_without_mark(mocker):
    action = _decide(_at(10, 0), mocker, state_status="completed")
    assert action.kind is DayActionKind.END_OF_DAY
    assert action.mark_completed is False


def test_active_pause_in_future(mocker):
    pause_until = datetime(2026, 12, 14, 7, 10)  # naive UTC, +10 мин от now_utc
    action = _decide(_at(10, 0), mocker, state_status="paused", pause_until=pause_until)
    assert action.kind is DayActionKind.PAUSED_UNTIL
    assert action.sleep_seconds == 600


def test_expired_pause_clears_and_responds(mocker):
    mocker.patch.object(day_policy.random, "uniform", return_value=40.0)
    pause_until = datetime(2026, 12, 14, 6, 0)  # в прошлом относительно 07:00 UTC
    action = _decide(_at(10, 0), mocker, state_status="paused", pause_until=pause_until)
    assert action.kind is DayActionKind.RESPOND_AFTER_INTERVAL
    assert action.clear_pause is True
    assert action.sleep_seconds == 40.0


def test_scheduled_pause(mocker):
    pauses = [{"start": "12:00", "end": "13:00"}]
    action = _decide(_at(12, 30), mocker, state_pauses=pauses)
    assert action.kind is DayActionKind.SCHEDULED_PAUSE
    assert action.sleep_seconds == 1800
    assert action.pause_end == time(13, 0)


def test_interval_capped_by_next_pause(mocker):
    captured = {}

    def fake_uniform(a, b):
        captured["range"] = (a, b)
        return a

    mocker.patch.object(day_policy.random, "uniform", side_effect=fake_uniform)
    pauses = [{"start": "12:00", "end": "13:00"}]
    # 11:59:30 — до паузы 30с, верхняя граница упирается в минимум 34
    action = _decide(_at(11, 59, 30), mocker, state_pauses=pauses)
    assert action.kind is DayActionKind.RESPOND_AFTER_INTERVAL
    assert captured["range"] == (34, 34)


def test_interval_without_pauses(mocker):
    mocker.patch.object(day_policy.random, "uniform", return_value=100.0)
    action = _decide(_at(10, 0), mocker)
    assert action.kind is DayActionKind.RESPOND_AFTER_INTERVAL
    assert action.sleep_seconds == 100.0
    assert action.clear_pause is False
