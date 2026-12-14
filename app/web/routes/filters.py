# app/web/routes/filters.py
"""CRUD сохранённых поисковых фильтров парсинга."""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.repositories.search_filter_repo import SearchFilterRepository
from app.web.deps import get_session
from app.web.schemas import SearchFilterCreate, SearchFilterUpdate

router = APIRouter()


@router.get("/api/search-filters")
async def list_search_filters(session: AsyncSession = Depends(get_session)):
    repo = SearchFilterRepository(session)
    items = await repo.list_all()
    return [
        {
            "id": f.id,
            "name": f.name,
            "url": f.url,
            "is_active": f.is_active,
            "created_at": f.created_at.isoformat() if f.created_at else None,
        }
        for f in items
    ]


@router.post("/api/search-filters")
async def create_search_filter(
    data: SearchFilterCreate,
    session: AsyncSession = Depends(get_session),
):
    repo = SearchFilterRepository(session)
    obj = await repo.create(data.name, data.url, data.is_active)
    return {"status": "ok", "id": obj.id}


@router.patch("/api/search-filters/{filter_id}")
async def update_search_filter(
    filter_id: int,
    data: SearchFilterUpdate,
    session: AsyncSession = Depends(get_session),
):
    repo = SearchFilterRepository(session)
    obj = await repo.update(filter_id, data.name, data.url)
    if not obj:
        raise HTTPException(404, "Filter not found")
    return {"status": "ok"}


@router.post("/api/search-filters/{filter_id}/activate")
async def activate_search_filter(
    filter_id: int,
    session: AsyncSession = Depends(get_session),
):
    repo = SearchFilterRepository(session)
    obj = await repo.activate(filter_id)
    if not obj:
        raise HTTPException(404, "Filter not found")
    return {"status": "ok", "id": obj.id}


@router.delete("/api/search-filters/{filter_id}")
async def delete_search_filter(
    filter_id: int,
    session: AsyncSession = Depends(get_session),
):
    repo = SearchFilterRepository(session)
    ok = await repo.delete(filter_id)
    if not ok:
        raise HTTPException(404, "Filter not found")
    return {"status": "ok"}
