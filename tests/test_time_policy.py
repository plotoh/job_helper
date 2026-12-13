# tests/test_time_policy.py
"""Единая политика времени: naive UTC в БД, MSK — только на границах."""
from datetime import date, datetime, timedelta, timezone

from app.utils.time_utils import (
    as_utc_naive,
    msk_day_start_utc_naive,
    msk_now,
    to_msk,
    utc_now_naive,
)


def test_utc_now_naive_has_no_tzinfo():
    assert utc_now_naive().tzinfo is None


def test_as_utc_naive_converts_aware():
    aware = datetime(2026, 11, 29, 12, 0, tzinfo=timezone(timedelta(hours=3)))
    assert as_utc_naive(aware) == datetime(2026, 11, 29, 9, 0)


def test_as_utc_naive_keeps_naive_as_is():
    naive = datetime(2026, 11, 29, 9, 0)
    assert as_utc_naive(naive) == naive


def test_msk_day_start_is_previous_day_in_utc():
    # Москва = UTC+3, начало дня 29.11 MSK = 28.11 21:00 UTC
    assert msk_day_start_utc_naive(date(2026, 11, 29)) == datetime(2026, 11, 28, 21, 0)


def test_to_msk_adds_three_hours():
    assert to_msk(datetime(2026, 11, 29, 9, 0)).hour == 12
    assert to_msk(datetime(2026, 11, 29, 9, 0)).utcoffset() == timedelta(hours=3)


def test_to_msk_isoformat_has_moscow_offset():
    # /api/stats отдаёт строки: фронтенд должен видеть +03:00, а не naive.
    assert to_msk(datetime(2026, 11, 29, 9, 0)).isoformat().endswith("+03:00")


def test_msk_now_is_aware():
    assert msk_now().tzinfo is not None


def test_stale_started_at_arithmetic_does_not_raise():
    """Регрессия: naive-время из БД минус aware-время давало TypeError."""
    stale_started = datetime(2020, 1, 1, 0, 0)  # naive, как в колонке
    delta = (utc_now_naive() - as_utc_naive(stale_started)).total_seconds()
    assert delta > 0
