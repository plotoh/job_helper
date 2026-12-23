from datetime import datetime

import pytest
from sqlalchemy import select

from app.allocation_settings import (
    get_effective_global_allocation,
    upsert_account_allocation_setting,
    upsert_global_allocation_settings,
    validate_daily_limit,
    validate_global_percents,
    validate_reserve_ttl_days,
)
from app.db.models import (
    Account,
    AccountAllocationAudit,
    AccountAllocationSettings,
    AccountDailyState,
    AllocationEvent,
    Vacancy,
    VacancyLease,
)
from app.db.repositories.account_state_repo import AccountStateRepository
from app.scheduler.daily_planner import ensure_daily_state
from app.vacancy_claim import ensure_daily_buckets


def _utc(y, m, d, hh=12, mm=0, ss=0):
    return datetime(y, m, d, hh, mm, ss)


def test_validate_global_percents_boundaries():
    assert validate_global_percents(secondary=30, tertiary=30) == (30, 30, 40)
    assert validate_global_percents(secondary=40, tertiary=40) == (40, 40, 20)
    for sec, ter in [(29, 35), (41, 35), (35, 29), (35, 41), (30, 29), (41, 40)]:
        with pytest.raises(ValueError):
            validate_global_percents(secondary=sec, tertiary=ter)
    # reserve outside 20..40
    with pytest.raises(ValueError):
        validate_global_percents(secondary=30, tertiary=29)  # reserve 41
    with pytest.raises(ValueError):
        validate_global_percents(secondary=41, tertiary=40)


def test_validate_reserve_ttl_and_daily_limit():
    assert validate_reserve_ttl_days(7) == 7
    assert validate_reserve_ttl_days(14) == 14
    for bad in [6, 15, -1, True, False]:
        # bool is subclass of int; our validator rejects bool
        with pytest.raises(ValueError):
            validate_reserve_ttl_days(bad)  # type: ignore[arg-type]

    assert validate_daily_limit(None) is None
    assert validate_daily_limit(0) == 0
    assert validate_daily_limit(100000) == 100000
    for bad in [-1, 100001, True, False]:
        with pytest.raises(ValueError):
            validate_daily_limit(bad)  # type: ignore[arg-type]


@pytest.mark.pg
@pytest.mark.asyncio
async def test_upsert_settings_writes_audit_and_values(session):
    session.add(Account(id=1, tg_username="a1", resume_id="r1", is_enabled=True))
    await session.commit()

    await upsert_global_allocation_settings(
        session,
        secondary_allocation_percent=30,
        tertiary_allocation_percent=30,
        reserve_ttl_days=7,
        actor="tester",
        comment="init",
        now=_utc(2026, 1, 1, 0, 0, 0),
    )
    await upsert_account_allocation_setting(
        session,
        account_id=1,
        daily_limit=55,
        actor="tester",
        comment="set limit",
        now=_utc(2026, 1, 1, 0, 0, 1),
    )
    await session.commit()

    g = await get_effective_global_allocation(session)
    assert (g.secondary_allocation_percent, g.tertiary_allocation_percent, g.reserve_percent, g.reserve_ttl_days, g.source) == (30, 30, 40, 7, "db")

    s = (await session.execute(select(AccountAllocationSettings).where(AccountAllocationSettings.account_id == 1))).scalar_one()
    assert s.daily_limit == 55

    audits = list((await session.execute(select(AccountAllocationAudit).order_by(AccountAllocationAudit.id))).scalars().all())
    assert len(audits) == 2
    assert audits[0].entity == "global_allocation_settings"
    assert audits[0].old_value is None
    assert audits[0].new_value["secondary_allocation_percent"] == 30
    assert audits[1].entity == "account_allocation_settings"
    assert audits[1].account_id == 1
    assert audits[1].old_value is None
    assert audits[1].new_value == {"daily_limit": 55}


@pytest.mark.pg
@pytest.mark.asyncio
async def test_daily_limit_applies_next_day_only(session, monkeypatch):
    monkeypatch.setattr("app.scheduler.daily_planner.settings.DAILY_LIMIT_MIN", 10)
    monkeypatch.setattr("app.scheduler.daily_planner.settings.DAILY_LIMIT_MAX", 10)
    session.add(Account(id=1, tg_username="a1", resume_id="r1", is_enabled=True))
    await session.commit()

    # Existing today state must not be changed by settings.
    today = datetime(2026, 1, 2).date()
    session.add(AccountDailyState(account_id=1, date=today, daily_limit=77, done_count=3, pauses=[], status="active"))
    await session.commit()

    await upsert_account_allocation_setting(session, account_id=1, daily_limit=55, actor="tester", now=_utc(2026, 1, 2, 10, 0, 0))
    await session.commit()

    repo = AccountStateRepository(session)
    cfg = {
        "work_start_hour": 9, "work_start_minute": 0, "work_end_hour": 18, "work_end_minute": 0,
        "pause_count": 0, "pause_min_minutes": 30, "pause_max_minutes": 30, "min_gap_minutes": 10,
        "daily_limit_min": 10, "daily_limit_max": 10,
    }
    state_today, created_today = await ensure_daily_state(repo, 1, today, cfg)
    assert not created_today
    assert state_today.daily_limit == 77

    state_next, created_next = await ensure_daily_state(repo, 1, datetime(2026, 1, 3).date(), cfg)
    assert created_next
    assert state_next.daily_limit == 55


@pytest.mark.pg
@pytest.mark.asyncio
async def test_preview_save_does_not_touch_current_day_state_and_global_applies_next_pass(session, monkeypatch):
    # current day state exists
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary")
    monkeypatch.setattr("app.vacancy_claim.settings.SECONDARY_ALLOCATION_PERCENT", 35)
    monkeypatch.setattr("app.vacancy_claim.settings.TERTIARY_ALLOCATION_PERCENT", 35)
    session.add(Account(id=1, tg_username="primary", resume_id="r1", is_enabled=True))
    session.add(Account(id=2, tg_username="sec", resume_id="r2", is_enabled=True))
    session.add(AccountDailyState(account_id=1, date=datetime(2026, 1, 2).date(), daily_limit=1, done_count=0, pauses=[], status="active"))
    session.add(AccountDailyState(account_id=2, date=datetime(2026, 1, 2).date(), daily_limit=5, done_count=0, pauses=[], status="active"))
    # 4 vacancies: primary gets 1, remainder 3. floor(3*35/100)=1 => sec gets 1, ter has no account => reserve gets rest.
    for i in range(4):
        session.add(Vacancy(hh_id=f"v{i}", title=f"V{i}", url=f"https://hh.ru/vacancy/v{i}", score=100-i, is_actual=True, used_count=0, created_at=_utc(2026,1,2,9,0,i)))
        session.add(VacancyLease(hh_id=f"v{i}", allocation_bucket="unassigned"))
    await session.commit()

    await ensure_daily_buckets(session, now=_utc(2026, 1, 2, 10, 0, 0), commit=True)
    assert (await session.get(VacancyLease, "v0")).allocation_bucket == "primary"
    assert (await session.get(VacancyLease, "v1")).allocation_bucket == "secondary"
    assert (await session.get(VacancyLease, "v2")).allocation_bucket == "reserve"
    assert (await session.get(VacancyLease, "v3")).allocation_bucket == "reserve"

    # Save global settings; must not reshuffle today's buckets.
    await upsert_global_allocation_settings(session, secondary_allocation_percent=40, tertiary_allocation_percent=40, reserve_ttl_days=14, actor="tester", now=_utc(2026,1,2,11,0,0))
    await session.commit()
    await ensure_daily_buckets(session, now=_utc(2026, 1, 2, 12, 0, 0), commit=True)
    assert (await session.get(VacancyLease, "v0")).allocation_bucket == "primary"
    assert (await session.get(VacancyLease, "v1")).allocation_bucket == "secondary"
    assert (await session.get(VacancyLease, "v2")).allocation_bucket == "reserve"  # no reshuffle today
    assert (await session.get(VacancyLease, "v3")).allocation_bucket == "reserve"  # no reshuffle today

    # Next day pass: old non-reserve buckets are released and reassigned (new day).
    session.add(Account(id=3, tg_username="ter", resume_id="r3", is_enabled=True))
    session.add(AccountDailyState(account_id=1, date=datetime(2026, 1, 3).date(), daily_limit=1, done_count=0, pauses=[], status="active"))
    session.add(AccountDailyState(account_id=2, date=datetime(2026, 1, 3).date(), daily_limit=5, done_count=0, pauses=[], status="active"))
    session.add(AccountDailyState(account_id=3, date=datetime(2026, 1, 3).date(), daily_limit=5, done_count=0, pauses=[], status="active"))
    await session.commit()
    await ensure_daily_buckets(session, now=_utc(2026, 1, 3, 10, 0, 0), commit=True)
    # New day: stale non-reserve buckets released/reassigned; active reserve preserved until TTL.
    assert (await session.get(VacancyLease, "v0")).allocation_bucket == "primary"
    v1 = await session.get(VacancyLease, "v1")
    assert v1 is not None
    assert v1.bucket_date_msk == datetime(2026, 1, 3).date()  # was secondary day2 -> released/reassigned day3
    v2 = await session.get(VacancyLease, "v2")
    v3 = await session.get(VacancyLease, "v3")
    assert v2 is not None and v3 is not None
    assert v2.allocation_bucket == "reserve"  # active reserve preserved (TTL not expired)
    assert v3.allocation_bucket == "reserve"


@pytest.mark.pg
@pytest.mark.asyncio
async def test_allocation_events_recorded_for_assign_release_and_expire(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary")
    monkeypatch.setattr("app.vacancy_claim.settings.SECONDARY_ALLOCATION_PERCENT", 35)
    monkeypatch.setattr("app.vacancy_claim.settings.TERTIARY_ALLOCATION_PERCENT", 35)
    monkeypatch.setattr("app.vacancy_claim.settings.RESERVE_TTL_DAYS", 7)
    session.add(Account(id=1, tg_username="primary", resume_id="r1", is_enabled=True))
    session.add(AccountDailyState(account_id=1, date=datetime(2026, 1, 2).date(), daily_limit=0, done_count=0, pauses=[], status="active"))
    session.add(Vacancy(hh_id="r1v", title="V", url="https://hh.ru/vacancy/r1v", score=10, is_actual=True, used_count=0, created_at=_utc(2026,1,2,9,0,0)))
    session.add(VacancyLease(hh_id="r1v", allocation_bucket="unassigned"))
    await session.commit()

    await ensure_daily_buckets(session, now=_utc(2026, 1, 2, 10, 0, 0), commit=True)
    events = list((await session.execute(select(AllocationEvent).order_by(AllocationEvent.id))).scalars().all())
    assert any(e.event_type == "bucket_assign" and e.hh_id == "r1v" and e.bucket == "reserve" for e in events)

    # expire
    await ensure_daily_buckets(session, now=_utc(2026, 1, 9, 10, 0, 0), commit=True)
    events2 = list((await session.execute(select(AllocationEvent).order_by(AllocationEvent.id))).scalars().all())
    assert any(e.event_type == "reserve_expire" and e.hh_id == "r1v" for e in events2)

    # next day release of non-reserve buckets
    session.add(AccountDailyState(account_id=1, date=datetime(2026, 1, 10).date(), daily_limit=1, done_count=0, pauses=[], status="active"))
    # make it assigned as primary on day 10 then release on day 11
    await ensure_daily_buckets(session, now=_utc(2026, 1, 10, 10, 0, 0), commit=True)
    await ensure_daily_buckets(session, now=_utc(2026, 1, 11, 10, 0, 0), commit=True)
    events3 = list((await session.execute(select(AllocationEvent).order_by(AllocationEvent.id))).scalars().all())
    assert any(e.event_type == "bucket_release" and e.hh_id == "r1v" for e in events3)


@pytest.mark.pg
@pytest.mark.asyncio
async def test_db_global_settings_override_config_fallback(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary")
    monkeypatch.setattr("app.vacancy_claim.settings.SECONDARY_ALLOCATION_PERCENT", 30)
    monkeypatch.setattr("app.vacancy_claim.settings.TERTIARY_ALLOCATION_PERCENT", 30)
    monkeypatch.setattr("app.vacancy_claim.settings.RESERVE_TTL_DAYS", 10)
    session.add(Account(id=1, tg_username="primary", resume_id="r1", is_enabled=True))
    session.add(Account(id=2, tg_username="sec", resume_id="r2", is_enabled=True))
    session.add(Account(id=3, tg_username="ter", resume_id="r3", is_enabled=True))
    session.add(AccountDailyState(account_id=1, date=datetime(2026, 1, 2).date(), daily_limit=1, done_count=0, pauses=[], status="active"))
    session.add(AccountDailyState(account_id=2, date=datetime(2026, 1, 2).date(), daily_limit=5, done_count=0, pauses=[], status="active"))
    session.add(AccountDailyState(account_id=3, date=datetime(2026, 1, 2).date(), daily_limit=5, done_count=0, pauses=[], status="active"))
    for i in range(4):
        session.add(Vacancy(hh_id=f"g{i}", title=f"V{i}", url=f"https://hh.ru/vacancy/g{i}", score=100-i, is_actual=True, used_count=0, created_at=_utc(2026,1,2,9,0,i)))
        session.add(VacancyLease(hh_id=f"g{i}", allocation_bucket="unassigned"))
    await session.commit()

    # DB settings 40/40 should override config 30/30.
    await upsert_global_allocation_settings(session, secondary_allocation_percent=40, tertiary_allocation_percent=40, reserve_ttl_days=14, actor="tester", now=_utc(2026,1,2,9,30,0))
    await session.commit()
    await ensure_daily_buckets(session, now=_utc(2026, 1, 2, 10, 0, 0), commit=True)

    assert (await session.get(VacancyLease, "g0")).allocation_bucket == "primary"
    assert (await session.get(VacancyLease, "g1")).allocation_bucket == "secondary"
    assert (await session.get(VacancyLease, "g2")).allocation_bucket == "tertiary"
    assert (await session.get(VacancyLease, "g3")).allocation_bucket == "reserve"
    # reserve TTL comes from DB (14 days)
    lease = await session.get(VacancyLease, "g3")
    assert lease is not None and lease.reserved_until == _utc(2026, 1, 16, 10, 0, 0)
