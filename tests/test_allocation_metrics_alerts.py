import asyncio
from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.allocation_alerts import (
    DRIFT_ALERT_TYPE,
    UNCONFIRMED_ALERT_TYPE,
    _claim_send_slot,
    _format_drift_message,
    _format_unconfirmed_message,
    dispatch_alerts,
)
from app.allocation_metrics import _global_percents_for_day, compute_allocation_metrics
from app.db.models import (
    Account,
    AccountAllocationAudit,
    AccountDailyState,
    AccountVacancy,
    AllocationEvent,
    Base,
    GlobalAllocationSettings,
    ResponseError,
    SelectorBreaker,
    Vacancy,
)
from app.web.deps import get_session
from app.web.main import app


def _utc(y, m, d, hh=12, mm=0, ss=0):
    return datetime(y, m, d, hh, mm, ss)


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
    async def _override():
        async with web_factory() as session:
            yield session

    app.dependency_overrides[get_session] = _override
    yield TestClient(app)
    app.dependency_overrides.clear()


async def _snapshot(factory):
    async with factory() as session:
        return {
            "accounts": (await session.execute(select(func.count()).select_from(Account))).scalar_one(),
            "states": (await session.execute(select(func.count()).select_from(AccountDailyState))).scalar_one(),
            "settings": (await session.execute(select(func.count()).select_from(GlobalAllocationSettings))).scalar_one(),
            "audits": (await session.execute(select(func.count()).select_from(select(Account).subquery()))).scalar_one(),  # placeholder not used
        }


async def _db_counts(factory):
    async with factory() as session:
        return {
            "global": (await session.execute(select(func.count()).select_from(GlobalAllocationSettings))).scalar_one(),
            "daily_state": (await session.execute(select(func.count()).select_from(AccountDailyState))).scalar_one(),
            "events": (await session.execute(select(func.count()).select_from(AllocationEvent))).scalar_one(),
            "audit": (await session.execute(select(func.count()).select_from(__import__("app.db.models", fromlist=["AccountAllocationAudit"]).AccountAllocationAudit))).scalar_one(),
        }


@pytest.mark.pg
@pytest.mark.asyncio
async def test_metrics_empty_history(session):
    res = await compute_allocation_metrics(session, now=_utc(2026, 1, 15, 12, 0, 0), days=14)
    assert res["window_days"] == 14
    assert res["from_msk"] == "2026-01-02"
    assert res["to_msk"] == "2026-01-15"
    assert len(res["per_day"]) == 14
    assert res["totals"]["reserve_created"] == 0
    assert res["totals"]["reserve_taken_approx"] == 0
    assert res["totals"]["unconfirmed_share"] is None
    assert res["coverage"]["actual_total"] == 0
    assert res["coverage"]["coverage_share"] is None


@pytest.mark.pg
@pytest.mark.asyncio
async def test_metrics_assigned_reserve_usage_outcomes_coverage(session):
    # accounts/states
    session.add(Account(id=1, tg_username="primary", resume_id="r1", is_enabled=True))
    session.add(Account(id=2, tg_username="sec", resume_id="r2", is_enabled=True))
    session.add(AccountDailyState(account_id=1, date=datetime(2026, 1, 15).date(), daily_limit=100, done_count=40, pauses=[], status="active"))
    session.add(AccountDailyState(account_id=2, date=datetime(2026, 1, 15).date(), daily_limit=50, done_count=10, pauses=[], status="active"))

    # vacancies
    for i in range(5):
        session.add(Vacancy(hh_id=f"v{i}", title=f"V{i}", url=f"https://hh.ru/vacancy/v{i}", score=1, is_actual=True))
    await session.flush()

    # allocation events (day 2026-01-15 MSK)
    session.add(AllocationEvent(hh_id="v0", event_type="bucket_assign", bucket="primary", bucket_date_msk=datetime(2026, 1, 15).date(), created_at=_utc(2026, 1, 15, 6, 0, 0), payload={}))
    session.add(AllocationEvent(hh_id="v1", event_type="bucket_assign", bucket="secondary", bucket_date_msk=datetime(2026, 1, 15).date(), created_at=_utc(2026, 1, 15, 6, 0, 1), payload={}))
    session.add(AllocationEvent(hh_id="v2", event_type="bucket_assign", bucket="reserve", bucket_date_msk=datetime(2026, 1, 15).date(), created_at=_utc(2026, 1, 15, 6, 0, 2), payload={}))
    session.add(AllocationEvent(hh_id="v2", event_type="reserve_expire", bucket="unassigned", bucket_date_msk=datetime(2026, 1, 15).date(), created_at=_utc(2026, 1, 15, 8, 0, 0), payload={"reason": "ttl_expired"}))
    # released reserve (rare case, synthetic)
    session.add(AllocationEvent(hh_id="v3", event_type="bucket_assign", bucket="reserve", bucket_date_msk=datetime(2026, 1, 14).date(), created_at=_utc(2026, 1, 14, 6, 0, 0), payload={}))
    session.add(AllocationEvent(hh_id="v3", event_type="bucket_release", bucket="reserve", bucket_date_msk=datetime(2026, 1, 14).date(), created_at=_utc(2026, 1, 14, 7, 0, 0), payload={"reason": "manual"}))

    # outcomes (response_date in UTC, MSK day 2026-01-15)
    session.add(AccountVacancy(account_id=1, hh_id="v0", responded=True, response_status="success", response_date=_utc(2026, 1, 15, 9, 0, 0)))
    session.add(AccountVacancy(account_id=1, hh_id="v1", responded=True, response_status="failed", response_date=_utc(2026, 1, 15, 9, 10, 0)))
    session.add(AccountVacancy(account_id=2, hh_id="v4", responded=True, response_status="unconfirmed", response_date=_utc(2026, 1, 15, 9, 20, 0)))
    await session.commit()

    res = await compute_allocation_metrics(session, now=_utc(2026, 1, 15, 12, 0, 0), days=14)
    day = next(d for d in res["per_day"] if d["day_msk"] == "2026-01-15")
    assert day["assigned"]["primary"] == 1
    assert day["assigned"]["secondary"] == 1
    assert day["assigned"]["reserve"] == 1
    assert day["reserve_created"] == 1
    assert day["reserve_expired"] == 1

    day14 = next(d for d in res["per_day"] if d["day_msk"] == "2026-01-14")
    assert day14["reserve_created"] == 1
    assert day14["reserve_released"] == 1

    # usage
    usage = [u for u in res["usage_by_account_day"] if u["day_msk"] == "2026-01-15"]
    assert {u["account_id"]: u["remaining"] for u in usage} == {1: 60, 2: 40}

    # outcomes
    outcomes = [o for o in res["outcomes_by_account_day"] if o["day_msk"] == "2026-01-15"]
    by_acc = {o["account_id"]: o for o in outcomes}
    assert by_acc[1]["success"] == 1
    assert by_acc[1]["failed"] == 1
    assert by_acc[2]["unconfirmed"] == 1
    assert res["totals"]["unconfirmed"] == 1
    assert res["totals"]["terminal_total"] == 3

    # coverage: actual 5, covered by terminal(v0,v1,v4) or assign(v0,v1,v2,v3) => v0,v1,v2,v3,v4 = 5
    assert res["coverage"]["actual_total"] == 5
    assert res["coverage"]["covered_actual"] == 5
    assert res["coverage"]["coverage_share"] == 1.0


@pytest.mark.pg
@pytest.mark.asyncio
async def test_metrics_reserve_taken_approximation_excludes_expired(session):
    session.add(Account(id=1, tg_username="a", resume_id="r1", is_enabled=True))
    session.add(Vacancy(hh_id="r1", title="V1", url="https://hh.ru/vacancy/r1", score=1, is_actual=True))
    session.add(Vacancy(hh_id="r2", title="V2", url="https://hh.ru/vacancy/r2", score=1, is_actual=True))
    await session.flush()

    # r1: reserve assigned then terminal response (taken)
    session.add(AllocationEvent(hh_id="r1", event_type="bucket_assign", bucket="reserve", bucket_date_msk=datetime(2026, 1, 10).date(), created_at=_utc(2026, 1, 10, 6, 0, 0), payload={}))
    session.add(AccountVacancy(account_id=1, hh_id="r1", responded=True, response_status="success", response_date=_utc(2026, 1, 10, 9, 0, 0)))

    # r2: reserve assigned, expired, then response after expire should not count
    session.add(AllocationEvent(hh_id="r2", event_type="bucket_assign", bucket="reserve", bucket_date_msk=datetime(2026, 1, 10).date(), created_at=_utc(2026, 1, 10, 6, 0, 0), payload={}))
    session.add(AllocationEvent(hh_id="r2", event_type="reserve_expire", bucket="unassigned", bucket_date_msk=datetime(2026, 1, 10).date(), created_at=_utc(2026, 1, 10, 7, 0, 0), payload={}))
    session.add(AccountVacancy(account_id=1, hh_id="r2", responded=True, response_status="success", response_date=_utc(2026, 1, 10, 9, 0, 0)))
    await session.commit()

    res = await compute_allocation_metrics(session, now=_utc(2026, 1, 10, 12, 0, 0), days=1)
    day = res["per_day"][0]
    assert day["reserve_created"] == 2
    assert day["reserve_taken_approx"] == 1


class FakeNotifier:
    def __init__(self, configured: bool = True):
        self.messages = []
        self.configured = configured

    def is_configured(self) -> bool:
        return self.configured

    async def send_message(self, text: str):
        self.messages.append(text)
        from app.bot.notifier import NotifyResult

        return NotifyResult(True, "sent")


@pytest.mark.pg
@pytest.mark.asyncio
async def test_drift_alert_trigger_cooldown_and_dedup(session, monkeypatch):
    monkeypatch.setattr("app.allocation_alerts.settings.ALERTS_ENABLED", True)
    monkeypatch.setattr("app.allocation_alerts.settings.ALERT_DRIFT_WINDOW_MINUTES", 15)
    monkeypatch.setattr("app.allocation_alerts.settings.ALERT_DRIFT_LAYOUT_THRESHOLD", 3)
    monkeypatch.setattr("app.allocation_alerts.settings.ALERT_COOLDOWN_MINUTES", 60)

    # Stable condition: open response breaker (does not depend on time window)
    session.add(SelectorBreaker(subsystem="response", selector="apply_button", status="open", reason="layout drift", triggered_at=_utc(2026, 1, 10, 11, 0, 0)))
    await session.commit()

    notifier = FakeNotifier()
    now = _utc(2026, 1, 10, 12, 10, 0)
    res1 = await dispatch_alerts(session, now=now, notifier=notifier, commit=True)
    drift1 = next(r for r in res1 if r["alert_type"] == DRIFT_ALERT_TYPE)
    assert drift1["triggered"] is True
    assert drift1["sent"] is True
    assert len(notifier.messages) == 1

    # same condition within cooldown => no send
    res2 = await dispatch_alerts(session, now=_utc(2026, 1, 10, 12, 20, 0), notifier=notifier, commit=True)
    drift2 = next(r for r in res2 if r["alert_type"] == DRIFT_ALERT_TYPE)
    assert drift2["sent"] is False
    assert drift2["decision_reason"] in {"cooldown_active", "duplicate_condition"}
    assert len(notifier.messages) == 1

    # after cooldown but same dedup key (same open breaker) => still no spam
    res3 = await dispatch_alerts(session, now=_utc(2026, 1, 10, 13, 20, 0), notifier=notifier, commit=True)
    drift3 = next(r for r in res3 if r["alert_type"] == DRIFT_ALERT_TYPE)
    assert drift3["sent"] is False
    assert drift3["decision_reason"] == "duplicate_condition"
    assert len(notifier.messages) == 1


@pytest.mark.pg
@pytest.mark.asyncio
async def test_drift_alert_triggers_on_layout_drift_threshold(session, monkeypatch):
    monkeypatch.setattr("app.allocation_alerts.settings.ALERTS_ENABLED", True)
    monkeypatch.setattr("app.allocation_alerts.settings.ALERT_DRIFT_WINDOW_MINUTES", 15)
    monkeypatch.setattr("app.allocation_alerts.settings.ALERT_DRIFT_LAYOUT_THRESHOLD", 2)
    monkeypatch.setattr("app.allocation_alerts.settings.ALERT_COOLDOWN_MINUTES", 60)
    session.add(Account(id=1, tg_username="a", resume_id="r1", is_enabled=True))
    session.add(Vacancy(hh_id="v1", title="V1", url="https://hh.ru/vacancy/v1", score=1, is_actual=True))
    await session.flush()
    for i in range(2):
        session.add(ResponseError(account_id=1, vacancy_id="v1", error_text="x", error_type="layout_drift", created_at=_utc(2026, 1, 10, 12, i, 0)))
    await session.commit()
    notifier = FakeNotifier()
    res = await dispatch_alerts(session, now=_utc(2026, 1, 10, 12, 10, 0), notifier=notifier, commit=True)
    drift = next(r for r in res if r["alert_type"] == DRIFT_ALERT_TYPE)
    assert drift["triggered"] is True
    assert drift["sent"] is True


@pytest.mark.pg
@pytest.mark.asyncio
async def test_drift_alert_opens_on_breaker_and_not_triggered_when_clean(session, monkeypatch):
    monkeypatch.setattr("app.allocation_alerts.settings.ALERTS_ENABLED", True)
    monkeypatch.setattr("app.allocation_alerts.settings.ALERT_DRIFT_LAYOUT_THRESHOLD", 99)
    monkeypatch.setattr("app.allocation_alerts.settings.ALERT_COOLDOWN_MINUTES", 60)
    now = _utc(2026, 1, 10, 12, 0, 0)

    # clean
    res = await dispatch_alerts(session, now=now, notifier=FakeNotifier(), commit=True)
    assert next(r for r in res if r["alert_type"] == DRIFT_ALERT_TYPE)["triggered"] is False

    # open breaker => trigger
    session.add(SelectorBreaker(subsystem="response", selector="apply_button", status="open", reason="layout drift", triggered_at=_utc(2026, 1, 10, 11, 0, 0)))
    await session.commit()
    notifier = FakeNotifier()
    res2 = await dispatch_alerts(session, now=now, notifier=notifier, commit=True)
    drift = next(r for r in res2 if r["alert_type"] == DRIFT_ALERT_TYPE)
    assert drift["triggered"] is True
    assert drift["sent"] is True


@pytest.mark.pg
@pytest.mark.asyncio
async def test_unconfirmed_alert_threshold_and_cooldown(session, monkeypatch):
    monkeypatch.setattr("app.allocation_alerts.settings.ALERTS_ENABLED", True)
    monkeypatch.setattr("app.allocation_alerts.settings.ALERT_UNCONFIRMED_WINDOW_HOURS", 24)
    monkeypatch.setattr("app.allocation_alerts.settings.ALERT_UNCONFIRMED_MIN_ATTEMPTS", 5)
    monkeypatch.setattr("app.allocation_alerts.settings.ALERT_UNCONFIRMED_SHARE_THRESHOLD", 0.10)
    monkeypatch.setattr("app.allocation_alerts.settings.ALERT_COOLDOWN_MINUTES", 60)

    session.add(Account(id=1, tg_username="a", resume_id="r1", is_enabled=True))
    # 4 terminal (below min attempts) -> no trigger
    for i in range(4):
        session.add(Vacancy(hh_id=f"v{i}", title="V", url=f"https://hh.ru/vacancy/v{i}", score=1, is_actual=True))
    await session.flush()
    for i in range(4):
        session.add(AccountVacancy(account_id=1, hh_id=f"v{i}", responded=True, response_status="success", response_date=_utc(2026, 1, 10, 10, i, 0)))
    await session.commit()
    notifier = FakeNotifier()
    now = _utc(2026, 1, 10, 12, 0, 0)
    res = await dispatch_alerts(session, now=now, notifier=notifier, commit=True)
    u = next(r for r in res if r["alert_type"] == UNCONFIRMED_ALERT_TYPE)
    assert u["triggered"] is False
    assert len(notifier.messages) == 0

    # add 1 unconfirmed => 1/5 = 20% > 10%
    session.add(Vacancy(hh_id="v4", title="V", url="https://hh.ru/vacancy/v4", score=1, is_actual=True))
    await session.flush()
    session.add(AccountVacancy(account_id=1, hh_id="v4", responded=True, response_status="unconfirmed", response_date=_utc(2026, 1, 10, 10, 5, 0)))
    await session.commit()
    res2 = await dispatch_alerts(session, now=now, notifier=notifier, commit=True)
    u2 = next(r for r in res2 if r["alert_type"] == UNCONFIRMED_ALERT_TYPE)
    assert u2["triggered"] is True
    assert u2["sent"] is True
    assert len(notifier.messages) == 1

    # restart-like: new notifier instance, but state is in DB => no spam
    notifier2 = FakeNotifier()
    res3 = await dispatch_alerts(session, now=_utc(2026, 1, 10, 12, 30, 0), notifier=notifier2, commit=True)
    u3 = next(r for r in res3 if r["alert_type"] == UNCONFIRMED_ALERT_TYPE)
    assert u3["sent"] is False
    assert len(notifier2.messages) == 0


async def test_preview_regression_http_does_not_change_db(client, web_factory):
    # seed
    async with web_factory() as session:
        session.add(Account(id=1, tg_username="a1", resume_id="r1", is_enabled=True))
        session.add(AccountDailyState(account_id=1, date=__import__("app.utils.time_utils", fromlist=["msk_today"]).msk_today(), daily_limit=10, done_count=2, pauses=[], status="active"))
        await session.commit()

    async def counts():
        async with web_factory() as session:
            from app.db.models import AccountAllocationAudit, AccountAllocationSettings
            return {
                "global": (await session.execute(select(func.count()).select_from(GlobalAllocationSettings))).scalar_one(),
                "account_settings": (await session.execute(select(func.count()).select_from(AccountAllocationSettings))).scalar_one(),
                "audit": (await session.execute(select(func.count()).select_from(AccountAllocationAudit))).scalar_one(),
                "daily_state": (await session.execute(select(func.count()).select_from(AccountDailyState))).scalar_one(),
            }

    before = await counts()
    resp = client.post("/api/allocation-settings/preview", json={
        "secondary_allocation_percent": 35,
        "tertiary_allocation_percent": 35,
        "reserve_ttl_days": 10,
        "accounts": [{"account_id": 1, "daily_limit": 99}],
        "actor": "tester",
    })
    assert resp.status_code == 200
    body = resp.json()
    assert body["global"]["reserve_percent"] == 30
    after = await counts()
    assert after == before

    # invalid preview also must not change DB
    bad = client.post("/api/allocation-settings/preview", json={
        "secondary_allocation_percent": 10,
        "tertiary_allocation_percent": 35,
        "reserve_ttl_days": 10,
        "accounts": [{"account_id": 1, "daily_limit": 99}],
    })
    assert bad.status_code == 400
    after_bad = await counts()
    assert after_bad == before

@pytest.mark.pg
@pytest.mark.asyncio
async def test_concurrent_dispatch_sends_only_once(engine, monkeypatch):
    """Two concurrent dispatches must produce exactly one notification (atomic alert_state upsert)."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.db.models import AlertState

    monkeypatch.setattr("app.allocation_alerts.settings.ALERTS_ENABLED", True)
    monkeypatch.setattr("app.allocation_alerts.settings.ALERT_UNCONFIRMED_WINDOW_HOURS", 24)
    monkeypatch.setattr("app.allocation_alerts.settings.ALERT_UNCONFIRMED_MIN_ATTEMPTS", 5)
    monkeypatch.setattr("app.allocation_alerts.settings.ALERT_UNCONFIRMED_SHARE_THRESHOLD", 0.10)
    monkeypatch.setattr("app.allocation_alerts.settings.ALERT_COOLDOWN_MINUTES", 60)

    maker = async_sessionmaker(engine, expire_on_commit=False)

    # Seed a triggered unconfirmed condition.
    async with maker() as session:
        session.add(Account(id=1, tg_username="a", resume_id="r1", is_enabled=True))
        for i in range(4):
            session.add(Vacancy(hh_id=f"v{i}", title="V", url=f"https://hh.ru/vacancy/v{i}", score=1, is_actual=True))
        await session.flush()
        for i in range(4):
            session.add(AccountVacancy(account_id=1, hh_id=f"v{i}", responded=True, response_status="success", response_date=_utc(2026, 1, 10, 10, i, 0)))
        session.add(Vacancy(hh_id="v4", title="V", url="https://hh.ru/vacancy/v4", score=1, is_actual=True))
        await session.flush()
        session.add(AccountVacancy(account_id=1, hh_id="v4", responded=True, response_status="unconfirmed", response_date=_utc(2026, 1, 10, 10, 5, 0)))
        await session.commit()

    notifier = FakeNotifier()
    now = _utc(2026, 1, 10, 12, 0, 0)

    async def run_once():
        async with maker() as session:
            return await dispatch_alerts(session, now=now, notifier=notifier, commit=True)

    r1, r2 = await asyncio.gather(run_once(), run_once())

    # Exactly one real send.
    assert len(notifier.messages) == 1
    sent_flags = [next(r for r in res if r["alert_type"] == UNCONFIRMED_ALERT_TYPE)["sent"] for res in (r1, r2)]
    assert sorted(sent_flags) == [False, True]

    async with maker() as session:
        state = (await session.execute(select(AlertState).where(AlertState.alert_type == UNCONFIRMED_ALERT_TYPE))).scalar_one()
        assert state.last_sent_at == now
        assert state.cooldown_until == _utc(2026, 1, 10, 13, 0, 0)
        rows = (await session.execute(select(func.count()).select_from(AlertState).where(AlertState.alert_type == UNCONFIRMED_ALERT_TYPE))).scalar_one()
        assert rows == 1

def test_alert_formatters_use_warning_emoji():
    drift = _format_drift_message({
        "open_response_breaker_count": 1,
        "window_minutes": 15,
        "layout_drift_count_window": 3,
        "threshold": 3,
        "open_response_breaker_ids": [7],
    })
    unconfirmed = _format_unconfirmed_message({
        "unconfirmed": 1,
        "terminal_total": 5,
        "share": 0.2,
        "window_hours": 24,
        "min_attempts": 5,
        "threshold": 0.1,
    })
    assert "⚠" in drift
    assert "??" not in drift
    assert "⚠" in unconfirmed
    assert "??" not in unconfirmed


@pytest.mark.asyncio
async def test_claim_send_slot_dedup_key_none_cooldown_only(session):
    now = _utc(2026, 1, 10, 12, 0, 0)
    payload = {"k": "v"}
    claimed = await _claim_send_slot(
        session,
        alert_type="t1",
        dedup_key=None,
        now=now,
        cooldown_minutes=60,
        payload=payload,
    )
    assert claimed is True
    await session.commit()

    # active cooldown => blocked
    claimed2 = await _claim_send_slot(
        session,
        alert_type="t1",
        dedup_key=None,
        now=_utc(2026, 1, 10, 12, 30, 0),
        cooldown_minutes=60,
        payload=payload,
    )
    assert claimed2 is False

    # after cooldown expiry => allowed again even without dedup key
    claimed3 = await _claim_send_slot(
        session,
        alert_type="t1",
        dedup_key=None,
        now=_utc(2026, 1, 10, 13, 0, 0),
        cooldown_minutes=60,
        payload=payload,
    )
    assert claimed3 is True


@pytest.mark.asyncio
async def test_claim_send_slot_dedup_key_string_still_dedupes(session):
    now = _utc(2026, 1, 10, 12, 0, 0)
    payload = {"k": "v"}
    claimed = await _claim_send_slot(
        session,
        alert_type="t2",
        dedup_key="same",
        now=now,
        cooldown_minutes=60,
        payload=payload,
    )
    assert claimed is True
    await session.commit()

    # after cooldown but same dedup key => blocked
    claimed2 = await _claim_send_slot(
        session,
        alert_type="t2",
        dedup_key="same",
        now=_utc(2026, 1, 10, 13, 1, 0),
        cooldown_minutes=60,
        payload=payload,
    )
    assert claimed2 is False

    # changed dedup key after cooldown => allowed
    claimed3 = await _claim_send_slot(
        session,
        alert_type="t2",
        dedup_key="changed",
        now=_utc(2026, 1, 10, 13, 2, 0),
        cooldown_minutes=60,
        payload=payload,
    )
    assert claimed3 is True

@pytest.mark.pg
@pytest.mark.asyncio
async def test_metrics_reserve_taken_reassign_after_expire_counts_new_cycle(session):
    session.add(Account(id=1, tg_username="a", resume_id="r1", is_enabled=True))
    session.add(Vacancy(hh_id="r1", title="V1", url="https://hh.ru/vacancy/r1", score=1, is_actual=True))
    await session.flush()

    # old cycle: assigned then expired (must NOT block new cycle)
    session.add(AllocationEvent(hh_id="r1", event_type="bucket_assign", bucket="reserve", bucket_date_msk=datetime(2026, 1, 9).date(), created_at=_utc(2026, 1, 9, 6, 0, 0), payload={}))
    session.add(AllocationEvent(hh_id="r1", event_type="reserve_expire", bucket="unassigned", bucket_date_msk=datetime(2026, 1, 9).date(), created_at=_utc(2026, 1, 9, 20, 0, 0), payload={"reason": "ttl_expired"}))
    # new cycle: reassigned next day, then taken
    session.add(AllocationEvent(hh_id="r1", event_type="bucket_assign", bucket="reserve", bucket_date_msk=datetime(2026, 1, 10).date(), created_at=_utc(2026, 1, 10, 6, 0, 0), payload={}))
    session.add(AccountVacancy(account_id=1, hh_id="r1", responded=True, response_status="success", response_date=_utc(2026, 1, 10, 9, 0, 0)))
    await session.commit()

    res = await compute_allocation_metrics(session, now=_utc(2026, 1, 10, 12, 0, 0), days=2)
    day9 = next(d for d in res["per_day"] if d["day_msk"] == "2026-01-09")
    day10 = next(d for d in res["per_day"] if d["day_msk"] == "2026-01-10")
    assert day9["reserve_taken_approx"] == 0
    assert day10["reserve_taken_approx"] == 1


@pytest.mark.pg
@pytest.mark.asyncio
async def test_metrics_reserve_taken_ignores_non_reserve_bucket_release(session):
    session.add(Account(id=1, tg_username="a", resume_id="r1", is_enabled=True))
    session.add(Vacancy(hh_id="r1", title="V1", url="https://hh.ru/vacancy/r1", score=1, is_actual=True))
    await session.flush()

    session.add(AllocationEvent(hh_id="r1", event_type="bucket_assign", bucket="reserve", bucket_date_msk=datetime(2026, 1, 10).date(), created_at=_utc(2026, 1, 10, 6, 0, 0), payload={}))
    # non-reserve bucket_release (stale non-reserve release) must NOT exclude reserve_taken
    session.add(AllocationEvent(hh_id="r1", event_type="bucket_release", bucket="unassigned", bucket_date_msk=datetime(2026, 1, 10).date(), created_at=_utc(2026, 1, 10, 7, 0, 0), payload={"from_bucket": "secondary", "reason": "new_msk_day"}))
    session.add(AccountVacancy(account_id=1, hh_id="r1", responded=True, response_status="success", response_date=_utc(2026, 1, 10, 9, 0, 0)))
    await session.commit()

    res = await compute_allocation_metrics(session, now=_utc(2026, 1, 10, 12, 0, 0), days=1)
    day = res["per_day"][0]
    assert day["reserve_taken_approx"] == 1


@pytest.mark.asyncio
async def test_global_percents_fallback_chain_audit_db_config(session, monkeypatch):
    day = datetime(2026, 1, 10).date()

    # (c) no audit, no db row => config
    monkeypatch.setattr("app.allocation_metrics.app_settings.SECONDARY_ALLOCATION_PERCENT", 31)
    monkeypatch.setattr("app.allocation_metrics.app_settings.TERTIARY_ALLOCATION_PERCENT", 32)
    got = await _global_percents_for_day(session, day)
    assert got == {"secondary": 31, "tertiary": 32, "reserve": 37, "source": "config"}

    # (b) db_current present, no audit => db_current
    session.add(GlobalAllocationSettings(id=1, secondary_allocation_percent=33, tertiary_allocation_percent=34, reserve_ttl_days=10))
    await session.commit()
    got = await _global_percents_for_day(session, day)
    assert got["source"] == "db_current"
    assert (got["secondary"], got["tertiary"], got["reserve"]) == (33, 34, 33)

    # (a) audit snapshot before end of MSK day => audit wins
    # end of 2026-01-10 MSK is 2026-01-10 20:59:59.999999 UTC; audit created before that
    session.add(AccountAllocationAudit(
        created_at=_utc(2026, 1, 10, 20, 0, 0),
        actor="test",
        account_id=None,
        entity="global_allocation_settings",
        old_value=None,
        new_value={"secondary_allocation_percent": 35, "tertiary_allocation_percent": 35, "reserve_ttl_days": 10},
        comment=None,
    ))
    await session.commit()
    got = await _global_percents_for_day(session, day)
    assert got == {"secondary": 35, "tertiary": 35, "reserve": 30, "source": "audit"}


@pytest.mark.asyncio
async def test_global_percents_no_audit_does_not_crash(session, monkeypatch):
    monkeypatch.setattr("app.allocation_metrics.app_settings.SECONDARY_ALLOCATION_PERCENT", 35)
    monkeypatch.setattr("app.allocation_metrics.app_settings.TERTIARY_ALLOCATION_PERCENT", 35)
    got = await _global_percents_for_day(session, datetime(2026, 1, 10).date())
    assert got["source"] in {"config", "db_current"}
    assert got["reserve"] == 100 - got["secondary"] - got["tertiary"]

@pytest.mark.pg
@pytest.mark.asyncio
async def test_dispatch_not_configured_no_cooldown_written(session, monkeypatch):
    from app.db.models import AlertState

    monkeypatch.setattr("app.allocation_alerts.settings.ALERTS_ENABLED", True)
    monkeypatch.setattr("app.allocation_alerts.settings.ALERT_COOLDOWN_MINUTES", 60)
    monkeypatch.setattr("app.allocation_alerts.settings.ALERT_DRIFT_LAYOUT_THRESHOLD", 1)
    session.add(SelectorBreaker(subsystem="response", selector="apply_button", status="open", reason="layout drift", triggered_at=_utc(2026, 1, 10, 11, 0, 0)))
    await session.commit()

    notifier = FakeNotifier(configured=False)

    async def _no(_text):
        from app.bot.notifier import NotifyResult

        return NotifyResult(False, "not_configured")

    notifier.send_message = _no
    res = await dispatch_alerts(session, now=_utc(2026, 1, 10, 12, 0, 0), notifier=notifier, commit=True)
    drift = next(r for r in res if r["alert_type"] == DRIFT_ALERT_TYPE)
    assert drift["sent"] is False
    st = await session.get(AlertState, DRIFT_ALERT_TYPE)
    assert st is None or (st.last_sent_at is None and st.cooldown_until is None)
