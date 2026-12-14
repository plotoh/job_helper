# app/web/routes/vacancies.py
"""GET /api/vacancies и пересчёт скора."""
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import asc, desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Vacancy
from app.utils.time_utils import to_msk
from app.web.deps import get_session

router = APIRouter()


@router.get("/api/vacancies")
async def api_vacancies(
        page: int = Query(1, ge=1),
        per_page: int = Query(50, ge=1, le=200),
        sort_by: str = Query("created_at"),
        order: str = Query("desc"),
        status: str = Query("all"),
        session: AsyncSession = Depends(get_session),
):
    stmt = select(Vacancy)
    if status == "actual":
        stmt = stmt.where(Vacancy.is_actual == True)  # noqa: E712
    elif status == "not_actual":
        stmt = stmt.where(Vacancy.is_actual == False)  # noqa: E712

    order_func = asc if order == "asc" else desc
    if sort_by == "title":
        stmt = stmt.order_by(order_func(Vacancy.title))
    elif sort_by == "score":
        stmt = stmt.order_by(order_func(Vacancy.score))
    elif sort_by == "used_count":
        stmt = stmt.order_by(order_func(Vacancy.used_count))
    elif sort_by == "is_actual":
        stmt = stmt.order_by(order_func(Vacancy.is_actual))
    else:
        stmt = stmt.order_by(order_func(Vacancy.created_at))

    total = (await session.execute(
        select(func.count()).select_from(stmt.subquery())
    )).scalar() or 0
    stmt = stmt.offset((page - 1) * per_page).limit(per_page)
    vacancies = (await session.execute(stmt)).scalars().all()

    return {
        "items": [
            {
                "hh_id": v.hh_id,
                "title": v.title,
                "url": v.url,
                "score": v.score,
                "used_count": v.used_count,
                "is_actual": v.is_actual,
                "created_at": (
                    to_msk(v.created_at).isoformat() if v.created_at else None
                ),
                "salary_text": v.salary_text,
            }
            for v in vacancies
        ],
        "total": total,
        "page": page,
        "per_page": per_page,
        "pages": (total + per_page - 1) // per_page,
    }


@router.post("/api/vacancies/recalculate-scores")
async def recalculate_scores(force: bool = Query(False)):
    try:
        from app.utils.update_vacancies import update_vacancies

        await update_vacancies(force=force)
        return {"status": "ok",
                "message": "Скор пересчитан" + (" принудительно" if force else " (только новые)")}
    except Exception as e:
        raise HTTPException(500, str(e))
