# tests/test_check_alerts.py
"""Пороги алертов check_alerts._collect на in-memory БД с замороженным МСК-временем."""
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.models import Account, AccountVacancy, Base, ParsingLog, ResponseError
from app.hh_client.layout_drift import LAYOUT_DRIFT_ERROR_TYPE
from app.hh_client.list_parser import CARD_SELECTOR
from app.utils.time_utils import MSK_TZ, msk_day_start_utc_naive, utc_now_naive

FIXED_MSK_NOW = datetime(2026, 12, 14, 13, 0, tzinfo=MSK_TZ)  # 13:00 МСК, после порога 12:00


@pytest.fixture
async def alerts_factory(mocker):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    class _Ctx:
        async def __aenter__(self):
            self.session = factory()
            return self.session

        async def __aexit__(self, *exc):
            await self.session.close()
            return False

    mocker.patch("scripts.check_alerts.AsyncSessionLocal", lambda: _Ctx())
    mocker.patch("scripts.check_alerts.msk_now", lambda: FIXED_MSK_NOW)
    yield factory
    await engine.dispose()


def _codes(alerts):
    return {a["code"] for a in alerts}


async def test_stale_parsing_and_zero_responses(alerts_factory):
    from scripts.check_alerts import _collect

    old = utc_now_naive() - timedelta(days=7)
    async with alerts_factory() as session:
        session.add(ParsingLog(window_index=0, started_at=old, finished_at=old, status="success"))
        await session.commit()

    alerts, metrics = await _collect()
    assert _codes(alerts) == {"parsing_stale", "zero_responses"}
    assert metrics["responses_today_success"] == 0


async def test_healthy(alerts_factory):
    from scripts.check_alerts import _collect

    now = utc_now_naive()
    day_start = msk_day_start_utc_naive(date(2026, 12, 14))
    async with alerts_factory() as session:
        session.add_all(
            [
                Account(id=1, tg_username="tester", resume_id="r"),
                ParsingLog(
                    window_index=0, started_at=now - timedelta(hours=1),
                    finished_at=now - timedelta(hours=1), status="success",
                ),
                AccountVacancy(
                    account_id=1, hh_id="v1", responded=True,
                    response_status="success", response_date=day_start + timedelta(hours=2),
                ),
            ]
        )
        await session.commit()

    alerts, _ = await _collect()
    assert alerts == []


async def test_auth_streak(alerts_factory):
    from scripts.check_alerts import _collect

    now = utc_now_naive()
    async with alerts_factory() as session:
        session.add(Account(id=1, tg_username="tester", resume_id="r"))
        session.add(
            ParsingLog(
                window_index=0, started_at=now - timedelta(hours=1),
                finished_at=now - timedelta(hours=1), status="success",
            )
        )
        # Успешный отклик сегодня убирает zero_responses из картины
        day_start = msk_day_start_utc_naive(date(2026, 12, 14))
        session.add(
            AccountVacancy(
                account_id=1, hh_id="v1", responded=True,
                response_status="success", response_date=day_start + timedelta(hours=2),
            )
        )
        for i in range(3):
            session.add(
                ResponseError(
                    account_id=1, vacancy_id="v1",
                    error_text="auth_required", error_type="auth_required",
                    created_at=now - timedelta(minutes=i + 1),
                )
            )
        await session.commit()

    alerts, metrics = await _collect()
    assert _codes(alerts) == {"auth_required_streak"}
    assert metrics["recent_error_types"] == [
        "auth_required", "auth_required", "auth_required"
    ]


def _seed_fresh_parsing(session, now):
    session.add(
        ParsingLog(
            window_index=0,
            started_at=now - timedelta(hours=1),
            finished_at=now - timedelta(hours=1),
            status="success",
        )
    )


async def test_unconfirmed_separate_from_auth_streak_and_error_metrics(
    alerts_factory,
):
    from scripts.check_alerts import _collect

    now = utc_now_naive()
    day_start = msk_day_start_utc_naive(date(2026, 12, 14))
    async with alerts_factory() as session:
        _seed_fresh_parsing(session, now)
        session.add(Account(id=1, tg_username="tester", resume_id="r"))
        session.add(
            AccountVacancy(
                account_id=1, hh_id="ok1", responded=True,
                response_status="success",
                response_date=day_start + timedelta(hours=2),
            )
        )
        for i in range(3):
            session.add(
                ResponseError(
                    account_id=1, vacancy_id="v1",
                    error_text="unconfirmed", error_type="unconfirmed",
                    created_at=now - timedelta(minutes=i + 1),
                )
            )
        await session.commit()

    alerts, metrics = await _collect()
    assert "auth_required_streak" not in _codes(alerts)
    assert "outcome_unknown_rate" not in _codes(alerts)
    assert "unconfirmed_today" in _codes(alerts)
    assert metrics["recent_error_types"] == []
    assert metrics["response_errors_last_hour"] == 0
    assert metrics["unconfirmed_today"] == 3


async def test_auth_streak_accepts_legacy_auth_unknown(alerts_factory):
    """Легаси auth_unknown не мешает срабатыванию серии auth_required."""
    from scripts.check_alerts import _collect

    now = utc_now_naive()
    day_start = msk_day_start_utc_naive(date(2026, 12, 14))
    async with alerts_factory() as session:
        _seed_fresh_parsing(session, now)
        session.add(Account(id=1, tg_username="tester", resume_id="r"))
        session.add(
            AccountVacancy(
                account_id=1, hh_id="ok1", responded=True,
                response_status="success",
                response_date=day_start + timedelta(hours=2),
            )
        )
        for i, error_type in enumerate(
            ["auth_required", "auth_unknown", "auth_required"]
        ):
            session.add(
                ResponseError(
                    account_id=1, vacancy_id="v1",
                    error_text=error_type, error_type=error_type,
                    created_at=now - timedelta(minutes=i + 1),
                )
            )
        await session.commit()

    alerts, metrics = await _collect()
    assert "auth_required_streak" in _codes(alerts)
    assert metrics["recent_error_types"] == [
        "auth_required", "auth_unknown", "auth_required"
    ]


async def test_outcome_unknown_rate_alert(alerts_factory):
    from scripts.check_alerts import _collect

    now = utc_now_naive()
    day_start = msk_day_start_utc_naive(date(2026, 12, 14))
    async with alerts_factory() as session:
        _seed_fresh_parsing(session, now)
        for i in range(2):
            session.add(
                AccountVacancy(
                    account_id=1, hh_id=f"ok{i}", responded=True,
                    response_status="success",
                    response_date=day_start + timedelta(hours=2),
                )
            )
        for i in range(3):
            session.add(
                AccountVacancy(
                    account_id=1, hh_id=f"unk{i}", responded=True,
                    response_status="outcome_unknown",
                    response_date=day_start + timedelta(hours=2),
                )
            )
        await session.commit()

    alerts, metrics = await _collect()
    assert _codes(alerts) == {"outcome_unknown_rate"}
    assert metrics["responses_today_unknown"] == 3
    assert metrics["responses_today_unknown_rate"] == 0.6


async def test_parsing_layout_drift_alert(alerts_factory):
    from scripts.check_alerts import _collect

    now = utc_now_naive()
    day_start = msk_day_start_utc_naive(date(2026, 12, 14))
    selector = CARD_SELECTOR
    async with alerts_factory() as session:
        _seed_fresh_parsing(session, now)
        session.add_all([
            Account(id=1, tg_username="tester", resume_id="r"),
            AccountVacancy(
                account_id=1, hh_id="v1", responded=True,
                response_status="success", response_date=day_start + timedelta(hours=2),
            ),
            ParsingLog(
                window_index=1,
                started_at=now - timedelta(minutes=30),
                finished_at=now - timedelta(minutes=29),
                status="failed",
                error="дрейф вёрстки: неизвестное состояние списка",
                error_type=LAYOUT_DRIFT_ERROR_TYPE,
                selector=selector,
            ),
        ])
        await session.commit()

    alerts, metrics = await _collect()
    assert _codes(alerts) == {"parsing_layout_drift"}
    assert any("Дрейф вёрстки" in a["message"] for a in alerts)
    assert metrics["parsing_layout_drift_events"] == 1
    assert metrics["parsing_layout_drift_selectors"] == [selector]


async def test_parsing_layout_drift_older_than_window_ignored(alerts_factory):
    from scripts.check_alerts import _collect

    now = utc_now_naive()
    async with alerts_factory() as session:
        _seed_fresh_parsing(session, now)
        session.add(
            ParsingLog(
                window_index=1,
                started_at=now - timedelta(hours=25),
                finished_at=now - timedelta(hours=25) + timedelta(minutes=1),
                status="failed",
                error="дрейф вёрстки: неизвестное состояние списка",
                error_type=LAYOUT_DRIFT_ERROR_TYPE,
                selector=CARD_SELECTOR,
            )
        )
        await session.commit()

    alerts, metrics = await _collect()
    assert "parsing_layout_drift" not in _codes(alerts)
    assert metrics["parsing_layout_drift_events"] == 0


async def test_response_layout_drift_alert(alerts_factory):
    from scripts.check_alerts import _collect

    now = utc_now_naive()
    day_start = msk_day_start_utc_naive(date(2026, 12, 14))
    async with alerts_factory() as session:
        _seed_fresh_parsing(session, now)
        session.add_all([
            Account(id=1, tg_username="tester", resume_id="r"),
            AccountVacancy(
                account_id=1, hh_id="ok1", responded=True,
                response_status="success",
                response_date=day_start + timedelta(hours=2),
            ),
            ResponseError(
                account_id=1, vacancy_id="v1",
                error_text="дрейф вёрстки: кнопка отклика не найдена",
                error_type=LAYOUT_DRIFT_ERROR_TYPE,
                created_at=now - timedelta(minutes=10),
            ),
        ])
        await session.commit()

    alerts, metrics = await _collect()
    assert _codes(alerts) == {"response_layout_drift"}
    assert metrics["response_layout_drift_events"] == 1
    assert metrics["parsing_layout_drift_events"] == 0


async def test_wo_soprovod_has_separate_metric(alerts_factory):
    from scripts.check_alerts import _collect

    now = utc_now_naive()
    day_start = msk_day_start_utc_naive(date(2026, 12, 14))
    async with alerts_factory() as session:
        _seed_fresh_parsing(session, now)
        session.add_all([
            AccountVacancy(
                account_id=1, hh_id="v1", responded=True,
                response_status="wo_soprovod",
                response_date=day_start + timedelta(hours=2),
            ),
            AccountVacancy(
                account_id=1, hh_id="v2", responded=True,
                response_status="success",
                response_date=day_start + timedelta(hours=2),
            ),
        ])
        await session.commit()

    alerts, metrics = await _collect()
    assert alerts == []
    assert metrics["responses_today_success"] == 2
    assert metrics["responses_today_success_with_letter"] == 1
    assert metrics["responses_today_wo_soprovod"] == 1


async def test_outcome_unknown_rate_ignores_small_sample(alerts_factory):
    from scripts.check_alerts import _collect

    now = utc_now_naive()
    day_start = msk_day_start_utc_naive(date(2026, 12, 14))
    async with alerts_factory() as session:
        _seed_fresh_parsing(session, now)
        session.add_all([
            AccountVacancy(
                account_id=1, hh_id="ok0", responded=True,
                response_status="success",
                response_date=day_start + timedelta(hours=2),
            ),
            AccountVacancy(
                account_id=1, hh_id="unk0", responded=True,
                response_status="outcome_unknown",
                response_date=day_start + timedelta(hours=2),
            ),
        ])
        await session.commit()

    alerts, metrics = await _collect()
    assert alerts == []
    assert metrics["responses_today_unknown"] == 1
