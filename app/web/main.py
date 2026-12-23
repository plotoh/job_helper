# app/web/main.py
"""Сборка FastAPI-приложения: роутеры по доменам лежат в app/web/routes/."""
from fastapi import FastAPI

from app.utils.logging_setup import setup_logging
from app.web.routes import (
    accounts,
    allocation,
    filters,
    manual_review,
    metrics,
    pages,
    settings,
    stats,
    vacancies,
)

setup_logging()

app = FastAPI(title="HH Parser Dashboard")

app.include_router(pages.router)
app.include_router(accounts.router)
app.include_router(stats.router)
app.include_router(vacancies.router)
app.include_router(settings.router)
app.include_router(filters.router)
app.include_router(manual_review.router)
app.include_router(allocation.router)
app.include_router(metrics.router)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)
