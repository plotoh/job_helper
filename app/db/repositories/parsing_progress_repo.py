from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import ParsingProgress
from app.db.sql_defaults import utcnow


class ParsingProgressRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def get_or_create(self, search_url: str) -> ParsingProgress:
        stmt = select(ParsingProgress).where(ParsingProgress.search_url == search_url)
        result = await self.session.execute(stmt)
        progress = result.scalar_one_or_none()
        if not progress:
            progress = ParsingProgress(search_url=search_url, last_page=0)
            self.session.add(progress)
            await self.session.commit()
            await self.session.refresh(progress)
        return progress

    async def update_last_page(self, search_url: str, page: int) -> None:
        """UPSERT прогресса: строка создаётся, даже если её ещё не было.

        Раньше это был обычный UPDATE — без существующей строки вызов молча
        ничего не делал и прогресс терялся.
        """
        bind = self.session.get_bind()
        dialect = bind.dialect.name if bind is not None else "postgresql"
        insert_fn = sqlite_insert if dialect == "sqlite" else pg_insert

        stmt = insert_fn(ParsingProgress).values(
            search_url=search_url,
            last_page=page,
            updated_at=utcnow(),
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[ParsingProgress.search_url],
            set_={"last_page": page, "updated_at": utcnow()},
        )
        await self.session.execute(stmt)
        await self.session.commit()
