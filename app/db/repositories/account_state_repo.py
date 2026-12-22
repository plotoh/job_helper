import logging
from datetime import date
from typing import Any, Dict, Optional

from sqlalchemy import and_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AccountDailyState
from app.db.sql_defaults import utcnow

logger = logging.getLogger(__name__)

# Sentinel для различения "не передано" и "передано None"
_UNSET = object()


class AccountStateRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def get_for_today(self, account_id: int, today: date) -> Optional[AccountDailyState]:
        """Получить состояние аккаунта на сегодня"""
        stmt = select(AccountDailyState).where(
            and_(
                AccountDailyState.account_id == account_id,
                AccountDailyState.date == today
            )
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def create_or_update(self, account_id: int, today: date, data: Dict[str, Any]) -> AccountDailyState:
        """Создать новую запись или обновить существующую (если уже есть)"""
        # Проверяем, есть ли уже
        existing = await self.get_for_today(account_id, today)
        if existing:
            # Обновляем поля, кроме id, account_id, date
            for key, value in data.items():
                if hasattr(existing, key) and key not in ('id', 'account_id', 'date'):
                    setattr(existing, key, value)
            await self.session.commit()
            await self.session.refresh(existing)
            return existing
        else:
            new_state = AccountDailyState(
                account_id=account_id,
                date=today,
                **data
            )
            self.session.add(new_state)
            await self.session.commit()
            await self.session.refresh(new_state)
            return new_state

    async def increment_done(
        self, account_id: int, today: date, commit: bool = True
    ) -> Optional[int]:
        """Увеличить счётчик выполненных откликов на 1 и вернуть новое значение.

        None — строки состояния на этот день нет (например, отклик завершился
        сразу после полуночи, до создания стейта планировщиком). Не роняем
        транзакцию записи результата: отклик уже состоялся, терять его нельзя.
        """
        stmt = (
            update(AccountDailyState)
            .where(
                and_(
                    AccountDailyState.account_id == account_id,
                    AccountDailyState.date == today
                )
            )
            .values(done_count=AccountDailyState.done_count + 1)
            .returning(AccountDailyState.done_count)
        )
        result = await self.session.execute(stmt)
        new_done = result.scalar_one_or_none()
        if new_done is None:
            logger.error(
                "increment_done: нет account_daily_state для account_id=%s на %s",
                account_id, today,
            )
        if commit:
            await self.session.commit()
        return new_done

    async def update_status(
            self,
            account_id: int,
            today: date,
            status: str,
            pause_until: Any = _UNSET,
            manual_override: Any = _UNSET,
    ):
        """
        Обновить статус и, опционально, время окончания паузы / manual_override.

        Если pause_until не передан — поле не трогается.
        Если pause_until=None — поле явно очищается в БД.
        Если pause_until=<datetime> — поле устанавливается.
        """
        values = {'status': status}
        if pause_until is not _UNSET:
            values['pause_until'] = pause_until  # может быть None — это очистит поле
        if manual_override is not _UNSET:
            values['manual_override'] = manual_override
        stmt = (
            update(AccountDailyState)
            .where(
                and_(
                    AccountDailyState.account_id == account_id,
                    AccountDailyState.date == today
                )
            )
            .values(**values)
        )
        await self.session.execute(stmt)
        await self.session.commit()

    async def mark_completed(self, account_id: int, today: date):
        """Отметить день как завершённый (достигнут лимит или конец рабочего дня)"""
        stmt = (
            update(AccountDailyState)
            .where(
                and_(
                    AccountDailyState.account_id == account_id,
                    AccountDailyState.date == today
                )
            )
            .values(status='completed', completed_at=utcnow())
        )
        await self.session.execute(stmt)
        await self.session.commit()


def is_auth_pause_state(state: Optional[AccountDailyState]) -> bool:
    """Состояние дня «пауза авторизации»: paused без срока и без manual_override."""
    return bool(
        state is not None
        and state.status == 'paused'
        and state.pause_until is None
        and not state.manual_override
    )
