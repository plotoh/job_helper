# tests/test_web.py
"""Характеризационные тесты HTTP-слоя (web.main) на in-memory SQLite.

Сессии веба патчатся на фабрику от отдельного engine со StaticPool:
TestClient работает в своём потоке, обычный :memory: там теряет данные.
"""
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.db.models import (
    Account,
    AccountDailyState,
    AccountVacancy,
    Base,
    ParsingLog,
    ResponseError,
    Vacancy,
)
from app.hh_client.layout_drift import LAYOUT_DRIFT_ERROR_TYPE
from app.hh_client.list_parser import CARD_SELECTOR
from app.utils.time_utils import msk_today, utc_now_naive


@pytest.fixture
async def web_factory(mocker):
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    yield factory
    await engine.dispose()


@pytest.fixture
def client(web_factory):
    from app.web.deps import get_session
    from app.web.main import app

    async def _override():
        async with web_factory() as session:
            yield session

    app.dependency_overrides[get_session] = _override
    yield TestClient(app)
    app.dependency_overrides.clear()


async def _seed_account(factory, account_id=1):
    async with factory() as session:
        session.add(Account(id=account_id, tg_username="tester", resume_id="res1"))
        await session.commit()


def test_healthz(client):
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_index_page(client):
    resp = client.get("/")
    assert resp.status_code == 200
    assert "Неподтверждённых сегодня" in resp.text
    assert "unconfirmed-today" in resp.text


async def test_create_and_list_account_hides_password(client, web_factory):
    resp = client.post(
        "/api/accounts",
        json={
            "id": 99,
            "tg_username": "newbie",
            "resume_id": "res99",
            "proxy_password": "secret",
        },
    )
    assert resp.status_code == 200

    items = client.get("/api/accounts").json()
    assert len(items) == 1
    assert items[0]["tg_username"] == "newbie"
    assert "proxy_password" not in items[0]


async def test_pause_and_resume(client, web_factory):
    await _seed_account(web_factory)
    async with web_factory() as session:
        session.add(
            AccountDailyState(
                account_id=1,
                date=msk_today(),
                daily_limit=100,
                done_count=0,
                pauses=[],
                status="active",
            )
        )
        await session.commit()

    resp = client.post("/api/accounts/1/pause", json={"duration_minutes": 30})
    assert resp.status_code == 200
    assert resp.json()["pause_until"].endswith("+03:00")

    resp = client.post("/api/accounts/1/resume")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "mode": "schedule"}


async def test_auth_pause_shown_in_stats_and_account_page(client, web_factory):
    await _seed_account(web_factory)
    async with web_factory() as session:
        session.add(
            AccountDailyState(
                account_id=1,
                date=msk_today(),
                daily_limit=100,
                done_count=0,
                pauses=[],
                status="paused",
                pause_until=None,
                manual_override=False,
            )
        )
        await session.commit()

    stats = client.get("/api/stats").json()
    assert stats["accounts"][0]["auth_paused"] is True

    page = client.get("/accounts/1")
    assert page.status_code == 200
    assert "пауза авторизации" in page.text


async def test_pause_without_state_is_404(client, web_factory):
    await _seed_account(web_factory)
    resp = client.post("/api/accounts/1/pause", json={"duration_minutes": 30})
    assert resp.status_code == 404


async def test_stats_and_metrics(client, web_factory):
    await _seed_account(web_factory)
    now = utc_now_naive()
    async with web_factory() as session:
        session.add(
            AccountDailyState(
                account_id=1,
                date=msk_today(),
                daily_limit=100,
                done_count=5,
                pauses=[],
                status="active",
            )
        )
        session.add_all(
            [
                Vacancy(hh_id="v1", title="Python", url="u1", is_actual=True, created_at=now),
                Vacancy(hh_id="v2", title="Java", url="u2", is_actual=True, created_at=now),
                Vacancy(hh_id="v3", title="Go", url="u3", is_actual=True, created_at=now),
                AccountVacancy(
                    account_id=1, hh_id="v1", responded=True,
                    response_status="success", response_date=now,
                ),
                AccountVacancy(
                    account_id=1, hh_id="v2", responded=True,
                    response_status="outcome_unknown", response_date=now,
                ),
                AccountVacancy(
                    account_id=1, hh_id="v3", responded=True,
                    response_status="unconfirmed", response_date=now,
                ),
                ResponseError(
                    account_id=1, vacancy_id="v1",
                    error_text="unknown", error_type="outcome_unknown", created_at=now,
                ),
                ResponseError(
                    account_id=1, vacancy_id="v1",
                    error_text="unconfirmed", error_type="unconfirmed", created_at=now,
                ),
                ResponseError(
                    account_id=1, vacancy_id="v1",
                    error_text="auth_required", error_type="auth_required", created_at=now,
                ),
                ResponseError(
                    account_id=1, vacancy_id="v1",
                    error_text="auth_unknown", error_type="auth_unknown", created_at=now,
                ),
            ]
        )
        await session.commit()

    stats = client.get("/api/stats").json()
    assert stats["responses_today"] == 1
    assert stats["unknown_today"] == 1
    assert stats["unconfirmed_today"] == 1
    # outcome_unknown/unconfirmed НЕ входят в ошибки; auth_unknown — ошибка,
    # но не попадает в отдельную метрику auth_errors_last_hour.
    assert stats["errors_today"] == 2
    acc = stats["accounts"][0]
    assert acc["done"] == 5
    assert acc["unknown_today"] == 1
    assert acc["unconfirmed_today"] == 1
    assert acc["errors_today"] == 2

    metrics = client.get("/metrics").text
    assert "hhparser_accounts_total 1" in metrics
    assert 'hhparser_responses_today{outcome="success"} 1' in metrics
    assert 'hhparser_responses_today{outcome="unknown"} 1' in metrics
    assert "hhparser_unconfirmed_today 1" in metrics
    assert "hhparser_auth_errors_last_hour 1" in metrics
    assert "hhparser_last_parsing_age_seconds -1" in metrics  # parsing_log пуст


async def test_stats_and_metrics_expose_parsing_layout_drift(client, web_factory):
    await _seed_account(web_factory)
    now = utc_now_naive()
    selector = CARD_SELECTOR
    async with web_factory() as session:
        session.add_all([
            ParsingLog(
                window_index=0,
                started_at=now,
                finished_at=now,
                status="failed",
                error="дрейф вёрстки: неизвестное состояние списка",
                error_type=LAYOUT_DRIFT_ERROR_TYPE,
                selector=selector,
            ),
            ParsingLog(
                window_index=1,
                started_at=now,
                finished_at=now,
                status="failed",
                error="boom",
                error_type="exception",
            ),
        ])
        await session.commit()

    stats = client.get("/api/stats").json()
    assert stats["parsing_layout_drift_today"] == 1

    metrics = client.get("/metrics").text
    assert "hhparser_parsing_layout_drift_today 1" in metrics
    escaped_selector = selector.replace('"', '\\"')
    assert (
        "hhparser_parsing_failures_today{"
        f'error_type="{LAYOUT_DRIFT_ERROR_TYPE}",selector="{escaped_selector}"'
        "} 1"
    ) in metrics
    assert (
        "hhparser_parsing_failures_today{"
        'error_type="exception",selector=""'
        "} 1"
    ) in metrics


async def test_stats_and_metrics_expose_response_layout_drift_and_wo_soprovod(
    client, web_factory
):
    await _seed_account(web_factory)
    now = utc_now_naive()
    async with web_factory() as session:
        session.add_all([
            AccountVacancy(
                account_id=1, hh_id="v1", responded=True,
                response_status="wo_soprovod", response_date=now,
            ),
            AccountVacancy(
                account_id=1, hh_id="v2", responded=True,
                response_status="success", response_date=now,
            ),
            ResponseError(
                account_id=1, vacancy_id="v1",
                error_text="дрейф вёрстки: кнопка отклика не найдена",
                error_type=LAYOUT_DRIFT_ERROR_TYPE, created_at=now,
            ),
        ])
        await session.commit()

    stats = client.get("/api/stats").json()
    assert stats["wo_soprovod_today"] == 1
    assert stats["success_with_letter_today"] == 1
    assert stats["responses_today"] == 2
    assert stats["response_layout_drift_today"] == 1
    assert stats["accounts"][0]["wo_soprovod_today"] == 1
    assert stats["accounts"][0]["success_with_letter_today"] == 1
    assert stats["accounts"][0]["responses_today"] == 2

    metrics = client.get("/metrics").text
    assert "hhparser_success_with_letter_today 1" in metrics
    assert "hhparser_wo_soprovod_today 1" in metrics
    assert 'hhparser_responses_today{outcome="success"} 2' in metrics
    assert "hhparser_response_layout_drift_today 1" in metrics


async def test_stats_expose_unknown_rate(client, web_factory):
    await _seed_account(web_factory)
    now = utc_now_naive()
    async with web_factory() as session:
        session.add_all([
            AccountVacancy(
                account_id=1, hh_id="ok1", responded=True,
                response_status="success", response_date=now,
            ),
            AccountVacancy(
                account_id=1, hh_id="unk1", responded=True,
                response_status="outcome_unknown", response_date=now,
            ),
        ])
        await session.commit()

    stats = client.get("/api/stats").json()
    assert stats["unknown_rate_today"] == 0.5
    metrics = client.get("/metrics").text
    assert "hhparser_outcome_unknown_rate_today 0.5000" in metrics


async def test_questionnaires_endpoint_lists_test_required(client, web_factory):
    await _seed_account(web_factory, account_id=1)
    now = utc_now_naive()
    async with web_factory() as session:
        session.add_all([
            Account(id=2, tg_username="tester2", resume_id="res2"),
            Vacancy(hh_id="v1", title="Python", url="https://hh.ru/vacancy/1",
                    is_actual=True, created_at=now),
            Vacancy(hh_id="v2", title="Java", url="https://hh.ru/vacancy/2",
                    is_actual=True, created_at=now),
            AccountVacancy(
                account_id=1, hh_id="v1", responded=True,
                response_status="test_required", response_date=now,
            ),
            AccountVacancy(
                account_id=1, hh_id="v2", responded=True,
                response_status="success", response_date=now,
            ),
        ])
        await session.commit()

    resp = client.get("/api/questionnaires?account_id=1")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["total"] == 1
    assert payload["items"][0]["hh_id"] == "v1"
    assert payload["items"][0]["url"] == "https://hh.ru/vacancy/1"
    assert payload["items"][0]["account_id"] == 1
    assert payload["items"][0]["response_date"].endswith("+03:00")

    assert client.get("/api/questionnaires?account_id=2").json() == {
        "total": 0, "items": [],
    }


async def test_vacancies_api_dates_in_msk(client, web_factory):
    async with web_factory() as session:
        session.add(
            Vacancy(
                hh_id="v1", title="Python Dev", url="u1",
                is_actual=True, created_at=utc_now_naive(),
            )
        )
        await session.commit()

    resp = client.get("/api/vacancies?status=actual")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["total"] == 1
    assert payload["items"][0]["created_at"].endswith("+03:00")


async def test_search_filters_crud(client, web_factory):
    resp = client.post(
        "/api/search-filters",
        json={"name": "py", "url": "https://hh.ru/search/vacancy?text=Python", "is_active": True},
    )
    assert resp.status_code == 200

    items = client.get("/api/search-filters").json()
    assert len(items) == 1
    assert items[0]["name"] == "py"
    assert items[0]["is_active"] is True
