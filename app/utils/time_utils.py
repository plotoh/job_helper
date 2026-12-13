import zoneinfo
from datetime import date, datetime, time, timezone

MSK_TZ = zoneinfo.ZoneInfo("Europe/Moscow")
UTC = timezone.utc


def msk_now() -> datetime:
    """Возвращает текущее московское время с таймзоной."""
    return datetime.now(MSK_TZ)


def msk_today() -> date:
    """Возвращает сегодняшнюю дату по московскому времени."""
    return msk_now().date()


def utc_now() -> datetime:
    return datetime.now(UTC)


def utc_now_naive() -> datetime:
    """Текущее UTC без tzinfo — формат всех DateTime-колонок."""
    return utc_now().replace(tzinfo=None)


def as_utc_naive(dt: datetime) -> datetime:
    """Привести datetime к naive UTC (naive считается уже UTC)."""
    if dt.tzinfo is None:
        return dt
    return dt.astimezone(UTC).replace(tzinfo=None)


def msk_day_start_utc_naive(day: date) -> datetime:
    """Начало бизнес-дня (MSK) в naive UTC."""
    return datetime.combine(
        day, time(0, 0), tzinfo=MSK_TZ
    ).astimezone(UTC).replace(tzinfo=None)


def to_msk(dt: datetime) -> datetime:
    """Привести naive UTC/aware datetime к MSK для UI и логов."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(MSK_TZ)
