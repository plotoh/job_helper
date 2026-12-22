import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.db.models import Account, AccountVacancy, Base, ResponseError, Vacancy
from app.utils.time_utils import utc_now_naive


@pytest.fixture
async def web_factory():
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


async def _seed(factory):
    async with factory() as session:
        session.add(Account(id=1, tg_username="u1", resume_id="r1"))
        session.add(Vacancy(hh_id="123", title="Vac", url="https://hh.ru/vacancy/123"))
        await session.flush()
        session.add(
            AccountVacancy(
                account_id=1,
                hh_id="123",
                responded=False,
                response_status="unconfirmed",
                response_date=utc_now_naive(),
            )
        )
        session.add(
            ResponseError(
                account_id=1,
                vacancy_id="123",
                error_text="unconfirmed: needs review",
                error_type="unconfirmed",
                artifacts_json=["logs/debug/a.html"],
            )
        )
        await session.commit()


@pytest.mark.asyncio
async def test_manual_review_page_and_api_list(client, web_factory):
    await _seed(web_factory)
    page = client.get("/manual-review")
    assert page.status_code == 200
    assert "Ручной разбор" in page.text
    assert "Vac" in page.text

    api = client.get("/api/manual-review")
    assert api.status_code == 200
    data = api.json()
    assert data["count"] == 1
    assert data["items"][0]["vacancy_id"] == "123"


@pytest.mark.asyncio
async def test_manual_review_actions(client, web_factory):
    await _seed(web_factory)
    # return to queue
    resp = client.post("/api/manual-review/1/return")
    assert resp.status_code == 200
    assert resp.json()["resolution"] == "manual_returned"

    # already resolved
    resp2 = client.post("/api/manual-review/1/sent")
    assert resp2.status_code == 400


@pytest.mark.asyncio
async def test_manual_review_sent_and_close_actions(client, web_factory):
    await _seed(web_factory)
    resp = client.post("/api/manual-review/1/sent")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["resolution"] == "manual_sent"

    # closed on a separate record
    async with web_factory() as session:
        session.add(Vacancy(hh_id="124", title="Vac2", url="https://hh.ru/vacancy/124"))
        await session.flush()
        session.add(
            AccountVacancy(
                account_id=1,
                hh_id="124",
                responded=False,
                response_status="unconfirmed",
                response_date=utc_now_naive(),
            )
        )
        session.add(
            ResponseError(
                account_id=1,
                vacancy_id="124",
                error_text="unconfirmed",
                error_type="unconfirmed",
            )
        )
        await session.commit()

    resp2 = client.post("/api/manual-review/2/close")
    assert resp2.status_code == 200
    assert resp2.json()["resolution"] == "manual_closed"
