# app/utils/async_sleep.py
"""Прерываемый сон для scheduler-задач: один механизм вместо трёх копий."""
import asyncio
from asyncio import Event
from collections.abc import Awaitable, Callable


async def interruptible_sleep(
    seconds: float,
    stop_event: Event,
    *,
    should_break: Callable[[], Awaitable[bool]] | None = None,
    check_interval: float = 30.0,
    slice_seconds: float = 10.0,
) -> bool:
    """Спать `seconds`, просыпаясь каждые `slice_seconds` для проверки stop_event.

    `should_break` (если задан) вызывается не чаще раза в `check_interval`
    секунд; True — закончить сон досрочно. Возвращает True, если сон
    длился полную продолжительность.
    """
    loop = asyncio.get_running_loop()
    end_time = loop.time() + seconds
    last_check = loop.time()
    while not stop_event.is_set():
        remaining = end_time - loop.time()
        if remaining <= 0:
            break
        if should_break is not None and loop.time() - last_check >= check_interval:
            last_check = loop.time()
            if await should_break():
                return False
        await asyncio.sleep(min(remaining, slice_seconds))
    return not stop_event.is_set() and loop.time() >= end_time
