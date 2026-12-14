# app/web/templates.py
"""Jinja-шаблоны веб-интерфейса и фильтр даты в МСК."""
from fastapi import Request
from fastapi.templating import Jinja2Templates

from app.utils.time_utils import to_msk

templates = Jinja2Templates(directory="app/web/templates")


def _format_msk(dt) -> str:
    """Naive UTC из БД → строка в МСК для шаблонов."""
    if not dt:
        return ""
    return to_msk(dt).strftime("%d.%m.%Y %H:%M")


templates.env.filters["msk"] = _format_msk


def render(request: Request, name: str, context: dict | None = None):
    """TemplateResponse в современном сигнатуре (request первым параметром)."""
    return templates.TemplateResponse(request, name, {"request": request, **(context or {})})
