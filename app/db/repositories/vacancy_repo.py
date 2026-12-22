# app/db/repositories/vacancy_repo.py
import logging
from datetime import timedelta
from typing import Any, Optional

from sqlalchemy import (
    and_,
    func,
    literal_column,
    not_,
    or_,
    select,
    update,
)
from sqlalchemy import select as sa_select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.models import AccountVacancy, Vacancy
from app.hh_client.base_interfaces import IVacancyRepository
from app.hh_client.response_status import (
    NON_ATTEMPT_STATUSES,
    PENDING_STATUS,
    TERMINAL_STATUSES,
    ResponseStatus,
)
from app.utils.time_utils import utc_now_naive

logger = logging.getLogger(__name__)

# =============================================================
# Freshness — отдельная шкала 0-100, не входит в score.
# Считается в Postgres, чтобы ORDER BY работал на стороне БД.
# ВАЖНО: таблица называется vacancies (без алиаса), поэтому
# в SQL пишем vacancies.created_at, а не v.created_at.
# =============================================================
_FRESHNESS_SQL = """
    CASE
        WHEN vacancies.created_at >= (CURRENT_TIMESTAMP AT TIME ZONE 'UTC') - INTERVAL '1 day'  THEN 100
        WHEN vacancies.created_at >= (CURRENT_TIMESTAMP AT TIME ZONE 'UTC') - INTERVAL '2 days' THEN 90
        WHEN vacancies.created_at >= (CURRENT_TIMESTAMP AT TIME ZONE 'UTC') - INTERVAL '3 days' THEN 85
        WHEN vacancies.created_at >= (CURRENT_TIMESTAMP AT TIME ZONE 'UTC') - INTERVAL '4 days' THEN 75
        WHEN vacancies.created_at >= (CURRENT_TIMESTAMP AT TIME ZONE 'UTC') - INTERVAL '5 days' THEN 56
        WHEN vacancies.created_at >= (CURRENT_TIMESTAMP AT TIME ZONE 'UTC') - INTERVAL '6 days' THEN 38
        WHEN vacancies.created_at >= (CURRENT_TIMESTAMP AT TIME ZONE 'UTC') - INTERVAL '7 days' THEN 19
        ELSE 0
    END
"""


class VacancyRepository(IVacancyRepository):
    def __init__(self, session: AsyncSession):
        self.session = session

    async def save_if_not_exists(self, vacancy: dict, commit: bool = True) -> bool:
        """
        :param commit: True — коммит сразу (для одиночных вызовов).
                       False — коммит делает вызывающий (для батчевой вставки).
        """
        stmt = select(Vacancy.hh_id).where(Vacancy.hh_id == vacancy['id'])
        result = await self.session.execute(stmt)
        if result.scalar_one_or_none() is not None:
            logger.debug(f"Vacancy {vacancy['id']} already exists")
            return False

        # Безопасное извлечение experience
        exp = vacancy.get('experience')
        exp_min = exp_max = None
        if exp is not None:
            if isinstance(exp, (tuple, list)) and len(exp) == 2:
                exp_min, exp_max = exp
            else:
                logger.warning(f"Unexpected experience format for {vacancy['id']}: {exp}")

        skills = vacancy.get('skills') or []
        level = (vacancy.get('level') or 'regular').lower()

        new_vac = Vacancy(
            hh_id=vacancy['id'],
            title=vacancy['title'],
            url=vacancy['url'],
            salary_text=vacancy.get('salary'),
            experience_min=exp_min,
            experience_max=exp_max,
            work_format=vacancy.get('work_format'),
            score=vacancy.get('score', 0),
            skills=skills,
            is_actual=True,
            level=level,
        )
        # Savepoint: параллельный парсер (окно + force_parse) может успеть
        # вставить ту же вакансию между SELECT выше и INSERT — тогда падаем
        # только на этой строке, а не на всей странице/транзакции вызывающего.
        try:
            async with self.session.begin_nested():
                self.session.add(new_vac)
                await self.session.flush()
                # Issue #9: every vacancy gets a lease row (unassigned by default).
                from app.db.models import VacancyLease
                self.session.add(VacancyLease(hh_id=vacancy["id"], allocation_bucket="unassigned"))
                await self.session.flush()
        except IntegrityError:
            logger.debug(f"Vacancy {vacancy['id']} already exists (race)")
            return False
        if commit:
            await self.session.commit()
        logger.debug(f"Saved new vacancy {vacancy['id']} - {vacancy['title']}")
        return True

    async def mark_responded(
            self,
            account_id: int,
            hh_id: str,
            status: str = "success",
            commit: bool = True,
    ) -> None:
        stmt = select(AccountVacancy).where(
            and_(
                AccountVacancy.account_id == account_id,
                AccountVacancy.hh_id == hh_id,
            )
        )
        result = await self.session.execute(stmt)
        existing = result.scalar_one_or_none()

        # naive UTC — единый формат всех DateTime-колонок
        now_utc = utc_now_naive()
        # Не-попытки (layout_drift, auth_required, test_required и т.п.)
        # не должны выглядеть в БД как состоявшийся отклик.
        is_attempt = status not in NON_ATTEMPT_STATUSES

        if existing:
            existing.responded = is_attempt
            existing.response_status = status
            existing.response_date = now_utc
        else:
            self.session.add(AccountVacancy(
                account_id=account_id,
                hh_id=hh_id,
                responded=is_attempt,
                response_status=status,
                response_date=now_utc,
            ))
        if commit:
            await self.session.commit()

    async def get_random_unresponded(
            self,
            account_id: int,
            include_junior: bool,
            include_senior: bool,
            skip_test_required_by_others: bool = True,
    ) -> Optional[Vacancy]:
        """
        Выбор вакансии:
          1) freshness DESC (свежие первыми),
          2) score DESC,
          3) random() — чтобы аккаунты не дрались за одну.
        Freshness считается в PostgreSQL, отдельно от score.
        """
        # Открытый response-предохранитель: не захватываем вакансии.
        from app.db.models import SelectorBreaker

        breaker_open = await self.session.execute(
            select(SelectorBreaker.id)
            .where(
                SelectorBreaker.subsystem == "response",
                SelectorBreaker.status == "open",
            )
            .limit(1)
        )
        if breaker_open.scalar_one_or_none() is not None:
            return None
        levels = ['regular']
        if include_junior:
            levels.append('junior')
        if include_senior:
            levels.append('senior')

        # literal_column — обёртка, у которой есть .desc()
        freshness_expr: Any = literal_column(_FRESHNESS_SQL)

        # NOT EXISTS: вакансия уже закрыта для этого аккаунта.
        # Терминальные статусы — навсегда; pending — только пока «в полёте».
        # Протухший pending (старше TTL) снова доступен — reclaim после падения.
        pending_cutoff = utc_now_naive() - timedelta(minutes=settings.PENDING_TTL_MINUTES)
        already_responded = (
            sa_select(AccountVacancy.hh_id)
            .where(AccountVacancy.hh_id == Vacancy.hh_id)
            .where(AccountVacancy.account_id == account_id)
            .where(
                or_(
                    AccountVacancy.response_status.in_(TERMINAL_STATUSES),
                    AccountVacancy.response_status.is_(None),
                    and_(
                        AccountVacancy.response_status == PENDING_STATUS,
                        AccountVacancy.response_date >= pending_cutoff,
                    ),
                )
            )
            .exists()
        )

                # unconfirmed ????????? ???????? ??? ???? ????????? ?? ??????? ???????.
        unconfirmed_anywhere = (
            sa_select(AccountVacancy.hh_id)
            .where(AccountVacancy.hh_id == Vacancy.hh_id)
            .where(
                AccountVacancy.response_status
                == ResponseStatus.UNCONFIRMED.value
            )
            .exists()
        )

        # ??????? ????? ??????? ??????? (72? ????? "??????????",
        # 24? + ?????? ???? ?? ???????????? ??? ??? ?? ??????? ???????).
        cooldown_active = (
            sa_select(AccountVacancy.hh_id)
            .where(AccountVacancy.account_id == account_id)
            .where(AccountVacancy.hh_id == Vacancy.hh_id)
            .where(AccountVacancy.cooldown_until.is_not(None))
            .where(AccountVacancy.cooldown_until > utc_now_naive())
            .exists()
        )

        # Активная claim-аренда другого/этого воркера блокирует выбор (issue #10).
        from app.db.models import VacancyLease

        lease_claim_active = (
            sa_select(VacancyLease.hh_id)
            .where(VacancyLease.hh_id == Vacancy.hh_id)
            .where(VacancyLease.claim_lease_until.is_not(None))
            .where(VacancyLease.claim_lease_until > utc_now_naive())
            .exists()
        )

        stmt = (
            sa_select(Vacancy)
            .where(Vacancy.is_actual == True)  # noqa: E712
            .where(Vacancy.used_count < settings.MAX_USES_PER_VACANCY)
            .where(Vacancy.level.in_(levels))
            .where(not_(already_responded))
            .where(not_(unconfirmed_anywhere))
            .where(not_(cooldown_active))
            .where(not_(lease_claim_active))
        )

        if skip_test_required_by_others:
            test_by_others = (
                sa_select(AccountVacancy.hh_id)
                .where(AccountVacancy.hh_id == Vacancy.hh_id)
                .where(AccountVacancy.response_status == 'test_required')
                .exists()
            )
            stmt = stmt.where(not_(test_by_others))

        stmt = (
            stmt
            .order_by(
                freshness_expr.desc(),
                Vacancy.score.desc(),
                func.random(),
            )
            .with_for_update(skip_locked=True)
            .limit(1)
        )

        result = await self.session.execute(stmt)
        return result.scalars().first()

    async def increment_used_count(self, hh_id: str, commit: bool = True) -> int:
        stmt = (
            update(Vacancy)
            .where(Vacancy.hh_id == hh_id)
            .values(used_count=Vacancy.used_count + 1)
            .returning(Vacancy.used_count)
        )
        result = await self.session.execute(stmt)
        if commit:
            await self.session.commit()
        return result.scalar_one()

    async def select_and_claim(self, account_id: int, now):
        """Единый вход выбора и атомарного захвата вакансии (issue #9)."""
        from app.vacancy_claim import select_and_claim

        return await select_and_claim(self.session, account_id=account_id, now=now)

    async def deactivate_old_vacancies(self, days: int) -> None:
        # naive UTC — совпадает с форматом created_at
        cutoff = utc_now_naive() - timedelta(days=days)
        stmt = (
            update(Vacancy)
            .where(
                or_(
                    Vacancy.created_at < cutoff,
                    Vacancy.used_count >= settings.MAX_USES_PER_VACANCY,
                )
            )
            .values(is_actual=False)
        )
        await self.session.execute(stmt)
        await self.session.commit()
