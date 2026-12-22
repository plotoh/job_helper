from typing import Dict, List, Optional

from sqlalchemy import and_, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import ResponseError, Vacancy
from app.db.sql_defaults import utcnow


class ResponseErrorRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def add(self, account_id: int, vacancy_id: str, error_text: str,
                  error_type: Optional[str] = None, commit: bool = True):
        error = ResponseError(
            account_id=account_id,
            vacancy_id=vacancy_id,
            error_text=error_text,
            error_type=error_type
        )
        self.session.add(error)
        if commit:
            await self.session.commit()
        return error

    async def count_for_vacancy(
            self,
            account_id: int,
            vacancy_id: str,
            error_type: Optional[str] = None,
    ) -> int:
        """Сколько раз уже падали на этой паре (account, vacancy)."""
        conditions = [
            ResponseError.account_id == account_id,
            ResponseError.vacancy_id == vacancy_id,
        ]
        if error_type is not None:
            conditions.append(ResponseError.error_type == error_type)
        stmt = select(func.count(ResponseError.id)).where(and_(*conditions))
        result = await self.session.execute(stmt)
        return result.scalar() or 0

    async def get_unreported_errors(self, account_id: int) -> List[Dict]:
        stmt = (
            select(ResponseError, Vacancy.url, Vacancy.title)
            .join(Vacancy, ResponseError.vacancy_id == Vacancy.hh_id)
            .where(and_(ResponseError.account_id == account_id, ResponseError.reported == False))
            .order_by(ResponseError.created_at.desc())
        )
        result = await self.session.execute(stmt)
        rows = result.all()
        return [
            {
                "id": err.id,
                "vacancy_id": err.vacancy_id,
                "title": title,
                "url": url,
                "error_text": err.error_text,
                "error_type": err.error_type,
                "created_at": err.created_at,
            }
            for err, url, title in rows
        ]

    async def mark_as_reported(self, error_ids: List[int]):
        stmt = (
            update(ResponseError)
            .where(ResponseError.id.in_(error_ids))
            .values(reported=True, reported_at=utcnow())
        )
        await self.session.execute(stmt)
        await self.session.commit()

    async def attach_artifacts(self, error_id: int, artifacts: list[str], commit: bool = True) -> None:
        if not artifacts:
            return
        stmt = (
            update(ResponseError)
            .where(ResponseError.id == error_id)
            .values(artifacts_json=list(artifacts))
        )
        await self.session.execute(stmt)
        if commit:
            await self.session.commit()

    async def list_unconfirmed_pending(self, limit: int = 200) -> list[dict]:
        stmt = (
            select(ResponseError, Vacancy.url, Vacancy.title, Vacancy.is_actual)
            .join(Vacancy, ResponseError.vacancy_id == Vacancy.hh_id)
            .where(
                and_(
                    ResponseError.error_type == "unconfirmed",
                    ResponseError.resolved_at.is_(None),
                )
            )
            .order_by(ResponseError.created_at.desc())
            .limit(limit)
        )
        rows = (await self.session.execute(stmt)).all()
        return [
            {
                "id": err.id,
                "account_id": err.account_id,
                "vacancy_id": err.vacancy_id,
                "title": title,
                "url": url,
                "is_actual": bool(is_actual),
                "error_text": err.error_text,
                "error_type": err.error_type,
                "created_at": err.created_at,
                "artifacts_json": err.artifacts_json or [],
            }
            for err, url, title, is_actual in rows
        ]

    async def get_unconfirmed_for_review(self, error_id: int) -> Optional[ResponseError]:
        stmt = select(ResponseError).where(
            and_(
                ResponseError.id == error_id,
                ResponseError.error_type == "unconfirmed",
                ResponseError.resolved_at.is_(None),
            )
        )
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def resolve(
        self,
        error_id: int,
        *,
        resolution: str,
        resolution_note: Optional[str] = None,
        resolved_at=None,
        commit: bool = True,
    ) -> Optional[ResponseError]:
        resolved_at = resolved_at or utcnow()
        stmt = (
            update(ResponseError)
            .where(ResponseError.id == error_id)
            .where(ResponseError.error_type == "unconfirmed")
            .where(ResponseError.resolved_at.is_(None))
            .values(
                resolved_at=resolved_at,
                resolution=resolution,
                resolution_note=resolution_note,
                reported=True,
                reported_at=resolved_at,
            )
            .returning(ResponseError.id)
        )
        result = await self.session.execute(stmt)
        resolved_id = result.scalar_one_or_none()
        if resolved_id is None:
            return None
        if commit:
            await self.session.commit()
        else:
            await self.session.flush()
        return await self.session.get(ResponseError, resolved_id)

    async def list_unconfirmed_artifacts_for_retention(self) -> list[dict]:
        stmt = select(
            ResponseError.id,
            ResponseError.artifacts_json,
            ResponseError.resolved_at,
            ResponseError.created_at,
        ).where(ResponseError.error_type == "unconfirmed")
        rows = (await self.session.execute(stmt)).all()
        out = []
        for row in rows:
            out.append(
                {
                    "id": row.id,
                    "artifacts_json": row.artifacts_json or [],
                    "resolved_at": row.resolved_at,
                    "created_at": row.created_at,
                }
            )
        return out
