from __future__ import annotations

from typing import Optional

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.models import SelectorBreaker
from app.utils.time_utils import utc_now_naive

# Счётчик подряд идущих дрейфов в рамках процесса.
# Open-состояние хранится в БД и переживает рестарт; счётчик после
# рестарта начинается заново (безопасно: можно лишь позже сработать).
_CONSECUTIVE_DRIFTS: dict[tuple[str, str], int] = {}


def clear_consecutive_drifts(subsystem: Optional[str] = None) -> None:
    """Сбросить накопленные подряд дрейфы (после успеха/ручного сброса)."""
    if subsystem is None:
        _CONSECUTIVE_DRIFTS.clear()
        return
    for key in [k for k in _CONSECUTIVE_DRIFTS if k[0] == subsystem]:
        _CONSECUTIVE_DRIFTS.pop(key, None)


class SelectorBreakerRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def list_open(self, subsystem: Optional[str] = None) -> list[SelectorBreaker]:
        stmt: Select[tuple[SelectorBreaker]] = select(SelectorBreaker).where(
            SelectorBreaker.status == "open"
        )
        if subsystem:
            stmt = stmt.where(SelectorBreaker.subsystem == subsystem)
        stmt = stmt.order_by(SelectorBreaker.triggered_at.desc(), SelectorBreaker.id.desc())
        return list((await self.session.execute(stmt)).scalars().all())

    async def is_open(self, subsystem: str) -> bool:
        stmt = (
            select(SelectorBreaker.id)
            .where(
                SelectorBreaker.subsystem == subsystem,
                SelectorBreaker.status == "open",
            )
            .limit(1)
        )
        return (await self.session.execute(stmt)).scalar_one_or_none() is not None

    async def get_open_for_selector(
        self, subsystem: str, selector: str
    ) -> SelectorBreaker | None:
        stmt = select(SelectorBreaker).where(
            SelectorBreaker.subsystem == subsystem,
            SelectorBreaker.selector == selector,
            SelectorBreaker.status == "open",
        )
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def record_success(self, subsystem: str, selector: str) -> None:
        """Успешный проход по критическому селектору сбрасывает серию дрейфов."""
        _CONSECUTIVE_DRIFTS.pop((subsystem, selector), None)

    async def record_drift(
        self,
        subsystem: str,
        selector: str,
        reason: str,
        *,
        immediate: bool = False,
        threshold: Optional[int] = None,
        commit: bool = True,
    ) -> SelectorBreaker | None:
        """Зарегистрировать drift; открыть breaker при пороге/немедленном триггере.

        Возвращает открытую строку, если breaker был открыт сейчас.
        """
        if await self.get_open_for_selector(subsystem, selector):
            return None

        key = (subsystem, selector)
        _CONSECUTIVE_DRIFTS[key] = _CONSECUTIVE_DRIFTS.get(key, 0) + 1
        count = _CONSECUTIVE_DRIFTS[key]
        limit = threshold or settings.SELECTOR_DRIFT_BREAKER_THRESHOLD
        should_open = immediate or count >= limit
        if not should_open:
            return None

        row = SelectorBreaker(
            subsystem=subsystem,
            selector=selector,
            status="open",
            reason=reason,
            triggered_at=utc_now_naive(),
            drift_count=count,
        )
        self.session.add(row)
        if commit:
            try:
                await self.session.commit()
            except Exception:
                await self.session.rollback()
                # Гонка: другой процесс уже открыл breaker.
                existing = await self.get_open_for_selector(subsystem, selector)
                if existing:
                    return None
                raise
        else:
            await self.session.flush()
        _CONSECUTIVE_DRIFTS.pop(key, None)
        return row

    async def reset(
        self,
        breaker_id: int,
        *,
        reset_by: str,
        reset_note: str,
        commit: bool = True,
    ) -> SelectorBreaker | None:
        """Закрыть open-breaker с аудитом. Возвращает обновлённую строку."""
        row = await self.session.get(SelectorBreaker, breaker_id)
        if row is None or row.status != "open":
            return None
        row.status = "closed"
        row.reset_at = utc_now_naive()
        row.reset_by = reset_by
        row.reset_note = reset_note
        if commit:
            await self.session.commit()
        else:
            await self.session.flush()
        return row

    async def reset_open(
        self,
        *,
        subsystem: str,
        selector: Optional[str] = None,
        reset_by: str,
        reset_note: str,
    ) -> list[SelectorBreaker]:
        """Закрыть все open-breaker'ы подсистемы/селектора с аудитом."""
        rows = await self.list_open(subsystem=subsystem)
        if selector:
            rows = [r for r in rows if r.selector == selector]
        now = utc_now_naive()
        changed: list[SelectorBreaker] = []
        for row in rows:
            row.status = "closed"
            row.reset_at = now
            row.reset_by = reset_by
            row.reset_note = reset_note
            changed.append(row)
        if changed:
            await self.session.commit()
            for row in changed:
                clear_consecutive_drifts(row.subsystem)
        return changed
