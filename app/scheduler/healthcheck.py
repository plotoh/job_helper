# app/scheduler/healthcheck.py
"""Проверка живости worker по heartbeat-файлу.

Worker обновляет `logs/heartbeat` каждые 30 секунд. Если файл старше
`HEARTBEAT_MAX_AGE` секунд — контейнер считается нездоровым.

Используется как Docker healthcheck: `python -m app.scheduler.healthcheck`.
"""
import sys
import time
from pathlib import Path

from app.config import settings

HEARTBEAT_FILE = Path(settings.HEARTBEAT_FILE)
MAX_AGE_SECONDS = settings.HEARTBEAT_MAX_AGE


def is_alive(
    path: Path = HEARTBEAT_FILE,
    max_age: int = MAX_AGE_SECONDS,
    now: float | None = None,
) -> bool:
    """True, если heartbeat обновлялся не позже max_age секунд назад."""
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return False
    return ((now if now is not None else time.time()) - mtime) <= max_age


def main() -> int:
    if is_alive():
        return 0
    print(
        f"heartbeat отсутствует или устарел (>{MAX_AGE_SECONDS}s): {HEARTBEAT_FILE}",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
