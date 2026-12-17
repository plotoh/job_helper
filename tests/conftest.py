import os

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.models import Base


@pytest.fixture
async def browser():
    """Запустить Chromium для теста (в том же event loop, что и тест)."""
    from playwright.async_api import async_playwright

    pw = await async_playwright().start()
    browser = await pw.chromium.launch(headless=True)
    try:
        yield browser
    finally:
        await browser.close()
        await pw.stop()

# По умолчанию — SQLite в памяти. Тесты с маркером `pg` требуют PostgreSQL:
#   $env:HH_TEST_PG_URL="postgresql+asyncpg://user:pass@localhost:5432/hhparser_test"
TEST_DATABASE_URL = os.environ.get(
    "HH_TEST_PG_URL", "sqlite+aiosqlite:///:memory:"
)


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "pg: требует PostgreSQL (AT TIME ZONE и др.)"
    )


def pytest_collection_modifyitems(config, items):
    if os.environ.get("HH_TEST_PG_URL"):
        return
    skip = pytest.mark.skip(reason="нужен PostgreSQL: задайте HH_TEST_PG_URL")
    for item in items:
        if "pg" in item.keywords:
            item.add_marker(skip)


# engine создаётся для каждой тестовой функции (scope="function")
@pytest.fixture(scope="function")
async def engine():
    engine = create_async_engine(TEST_DATABASE_URL, echo=False)
    async with engine.begin() as conn:
        # На PostgreSQL БД общая между тестами (в отличие от sqlite :memory:),
        # без очистки данные (аккаунты с id=1 и т.п.) перетекают между тестами.
        if TEST_DATABASE_URL.startswith("postgresql"):
            await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


@pytest.fixture
async def session(engine):
    # Создаём сессию без begin() – управление транзакциями оставляем тестам
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        yield session
        # Откатываем незакоммиченные изменения после теста
        await session.rollback()
        await session.close()


@pytest.fixture
def mock_browser_context(mocker):
    context = mocker.AsyncMock()
    context.new_page = mocker.AsyncMock(return_value=mocker.AsyncMock())
    return context


@pytest.fixture
def mock_page(mocker):
    page = mocker.AsyncMock()
    page.locator.return_value.count = mocker.AsyncMock(return_value=1)
    page.locator.return_value.text_content = mocker.AsyncMock(return_value="text")
    page.locator.return_value.get_attribute = mocker.AsyncMock(return_value="https://hh.ru/vacancy/123")
    page.goto = mocker.AsyncMock()
    page.wait_for_selector = mocker.AsyncMock()
    page.close = mocker.AsyncMock()

    return page
