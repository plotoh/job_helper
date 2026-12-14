# tests/test_settings_utils.py
"""effective_settings: fallback только по None, нули аккаунта уважаем."""
from types import SimpleNamespace

from app.utils.settings_utils import effective_settings

GLOBAL = SimpleNamespace(
    WORK_START_HOUR=9,
    WORK_START_MINUTE=13,
    WORK_END_HOUR=18,
    WORK_END_MINUTE=41,
    PAUSE_COUNT=3,
    PAUSE_MIN_MINUTES=30,
    PAUSE_MAX_MINUTES=60,
    MIN_GAP_MINUTES=10,
    DAILY_LIMIT_MIN=97,
    DAILY_LIMIT_MAX=156,
)


def _account(**overrides):
    fields = dict(
        work_start_hour=None,
        work_start_minute=None,
        work_end_hour=None,
        work_end_minute=None,
        pause_count=None,
        pause_min_minutes=None,
        pause_max_minutes=None,
        min_gap_minutes=None,
        daily_limit_min=None,
        daily_limit_max=None,
    )
    fields.update(overrides)
    return SimpleNamespace(**fields)


def test_none_falls_back_to_global():
    cfg = effective_settings(_account(), GLOBAL)
    assert cfg["work_start_hour"] == 9
    assert cfg["pause_count"] == 3
    assert cfg["daily_limit_min"] == 97


def test_zero_values_are_honored():
    cfg = effective_settings(
        _account(
            work_start_hour=0,
            pause_count=0,
            pause_min_minutes=0,
            daily_limit_min=0,
            daily_limit_max=0,
        ),
        GLOBAL,
    )
    assert cfg["work_start_hour"] == 0
    assert cfg["pause_count"] == 0
    assert cfg["pause_min_minutes"] == 0
    assert cfg["daily_limit_min"] == 0
    assert cfg["daily_limit_max"] == 0
    # Незаполненные поля по-прежнему глобальные
    assert cfg["work_end_hour"] == 18
