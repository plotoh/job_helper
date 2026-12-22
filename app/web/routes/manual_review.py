from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.repositories.response_error_repo import ResponseErrorRepository
from app.manual_review import apply_manual_closed, apply_manual_returned, apply_manual_sent
from app.web.deps import get_session
from app.web.templates import render

router = APIRouter()


def _safe_artifact_path(raw: str) -> Path:
    path = Path(raw)
    logs_dir = Path(settings.LOGS_DIR).resolve()
    resolved = path.resolve()
    if not str(resolved).startswith(str(logs_dir)):
        raise HTTPException(404, "Artifact not found")
    if not resolved.exists() or not resolved.is_file():
        raise HTTPException(404, "Artifact not found")
    return resolved


@router.get("/manual-review")
async def manual_review_page(request: Request, session: AsyncSession = Depends(get_session)):
    items = await ResponseErrorRepository(session).list_unconfirmed_pending(limit=200)
    return render(request, "manual_review.html", {"items": items})


@router.get("/api/manual-review")
async def api_manual_review_list(session: AsyncSession = Depends(get_session)):
    items = await ResponseErrorRepository(session).list_unconfirmed_pending(limit=200)
    return {"items": items, "count": len(items)}


@router.get("/api/manual-review/{error_id}/artifact")
async def api_manual_review_artifact(
    error_id: int,
    path: str,
    session: AsyncSession = Depends(get_session),
):
    row = await session.get(__import__("app.db.models", fromlist=["ResponseError"]).ResponseError, error_id)
    if row is None or row.error_type != "unconfirmed":
        raise HTTPException(404, "Not found")
    artifacts = row.artifacts_json or []
    if path not in artifacts:
        raise HTTPException(404, "Artifact not found")
    resolved = _safe_artifact_path(path)
    return FileResponse(str(resolved))


@router.post("/api/manual-review/{error_id}/sent")
async def api_manual_review_sent(error_id: int, session: AsyncSession = Depends(get_session)):
    result = await apply_manual_sent(session, error_id=error_id)
    if not result.ok:
        raise HTTPException(400, result.message)
    return {"status": "ok", "result": result.message, "resolution": result.resolution}


@router.post("/api/manual-review/{error_id}/return")
async def api_manual_review_return(error_id: int, session: AsyncSession = Depends(get_session)):
    result = await apply_manual_returned(session, error_id=error_id)
    if not result.ok:
        raise HTTPException(400, result.message)
    return {"status": "ok", "result": result.message, "resolution": result.resolution}


@router.post("/api/manual-review/{error_id}/close")
async def api_manual_review_close(error_id: int, session: AsyncSession = Depends(get_session)):
    result = await apply_manual_closed(session, error_id=error_id)
    if not result.ok:
        raise HTTPException(400, result.message)
    return {"status": "ok", "result": result.message, "resolution": result.resolution}
