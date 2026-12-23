from datetime import datetime

import pytest
from sqlalchemy import select

from app.db.models import Account, AccountDailyState, Vacancy, VacancyLease
from app.vacancy_claim import ensure_daily_buckets, select_and_claim


def _utc(y, m, d, hh=12, mm=0, ss=0):
    return datetime(y, m, d, hh, mm, ss)


async def _seed(session, *, primary_limit=100, sec_limit=55, ter_limit=55):
    session.add(Account(id=1, tg_username="primary", resume_id="r1", is_enabled=True))
    session.add(Account(id=2, tg_username="secondary", resume_id="r2", is_enabled=True))
    session.add(Account(id=3, tg_username="tertiary", resume_id="r3", is_enabled=True))
    for aid, lim in [(1, primary_limit), (2, sec_limit), (3, ter_limit)]:
        session.add(AccountDailyState(account_id=aid, date=datetime(2026, 1, 2).date(), daily_limit=lim, done_count=0, pauses=[], status="active"))
    await session.flush()


async def _add_vacancy(session, hh_id, *, score=0, created_at=None):
    v = Vacancy(
        hh_id=hh_id,
        title=f"V{hh_id}",
        url=f"https://hh.ru/vacancy/{hh_id}",
        score=score,
        is_actual=True,
        used_count=0,
        created_at=created_at or _utc(2026, 1, 1),
    )
    session.add(v)
    await session.flush()
    session.add(VacancyLease(hh_id=hh_id, allocation_bucket="unassigned"))
    await session.flush()
    return v


@pytest.mark.pg
@pytest.mark.asyncio
async def test_buckets_split_35_35_30_and_fixed(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary")
    monkeypatch.setattr("app.vacancy_claim.settings.SECONDARY_ALLOCATION_PERCENT", 35)
    monkeypatch.setattr("app.vacancy_claim.settings.TERTIARY_ALLOCATION_PERCENT", 35)
    await _seed(session, primary_limit=2)
    now = _utc(2026, 1, 2, 10, 0, 0)
    # 2 primary + 20 remainder => 7/7/6
    for i in range(22):
        await _add_vacancy(session, f"v{i}", score=100 - i, created_at=_utc(2026, 1, 2, 9, 0, i))
    await session.commit()

    await ensure_daily_buckets(session, now=now, commit=True)

    rows = list((await session.execute(select(VacancyLease).order_by(VacancyLease.hh_id))).scalars().all())
    counts = {"primary": 0, "secondary": 0, "tertiary": 0, "reserve": 0, "unassigned": 0}
    for r in rows:
        counts[r.allocation_bucket] = counts.get(r.allocation_bucket, 0) + 1
        assert r.bucket_date_msk == datetime(2026, 1, 2).date()
        if r.allocation_bucket == "reserve":
            assert r.reserved_until is not None
        else:
            assert r.reserved_until is None
    assert counts["primary"] == 2
    assert counts["secondary"] == 7
    assert counts["tertiary"] == 7
    assert counts["reserve"] == 6

    # fixed on next pass (no reshuffle)
    before = {r.hh_id: r.allocation_bucket for r in rows}
    await ensure_daily_buckets(session, now=now, commit=True)
    rows2 = list((await session.execute(select(VacancyLease).order_by(VacancyLease.hh_id))).scalars().all())
    after = {r.hh_id: r.allocation_bucket for r in rows2}
    assert before == after


@pytest.mark.pg
@pytest.mark.asyncio
async def test_spillover_when_share_exceeds_daily_limit(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary")
    monkeypatch.setattr("app.vacancy_claim.settings.SECONDARY_ALLOCATION_PERCENT", 40)
    monkeypatch.setattr("app.vacancy_claim.settings.TERTIARY_ALLOCATION_PERCENT", 40)
    await _seed(session, primary_limit=1, sec_limit=2, ter_limit=10)
    now = _utc(2026, 1, 2, 10, 0, 0)
    # R=10, sec target 4 but limit 2 => sec gets 2, ter target 4 gets 4, reserve gets 4
    for i in range(11):
        await _add_vacancy(session, f"s{i}", score=100 - i, created_at=_utc(2026, 1, 2, 9, 0, i))
    await session.commit()

    await ensure_daily_buckets(session, now=now, commit=True)
    rows = list((await session.execute(select(VacancyLease))).scalars().all())
    counts = {"primary": 0, "secondary": 0, "tertiary": 0, "reserve": 0}
    for r in rows:
        counts[r.allocation_bucket] += 1
    assert counts["primary"] == 1
    assert counts["secondary"] == 2  # limited by daily limit
    assert counts["tertiary"] == 4
    assert counts["reserve"] == 4   # includes spillover


@pytest.mark.pg
@pytest.mark.asyncio
async def test_reserve_not_processed_on_formation_day_then_released(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary")
    monkeypatch.setattr("app.vacancy_claim.settings.SECONDARY_ALLOCATION_PERCENT", 35)
    monkeypatch.setattr("app.vacancy_claim.settings.TERTIARY_ALLOCATION_PERCENT", 35)
    monkeypatch.setattr("app.vacancy_claim.settings.RESERVE_TTL_DAYS", 10)
    await _seed(session, primary_limit=1, sec_limit=1, ter_limit=1)
    now = _utc(2026, 1, 2, 10, 0, 0)
    # 1 primary + 3 remainder => 1/1/1
    for i in range(4):
        await _add_vacancy(session, f"r{i}", score=100 - i, created_at=_utc(2026, 1, 2, 9, 0, i))
    await session.commit()

    await ensure_daily_buckets(session, now=now, commit=True)
    reserve = (await session.execute(select(VacancyLease).where(VacancyLease.allocation_bucket == "reserve"))).scalar_one()
    assert reserve.bucket_date_msk == datetime(2026, 1, 2).date()

    # formation day: reserve is not claimable
    got = await select_and_claim(session, account_id=2, now=now)
    assert got is not None
    assert got.hh_id == "r1"  # secondary slice, not reserve r3

    # next day: reserve becomes claimable
    # mark r1/r2 as already attempted so only reserve remains for this account context
    from app.db.models import AccountVacancy
    session.add(AccountVacancy(account_id=2, hh_id="r1", responded=True, response_status="failed", response_date=_utc(2026,1,2,10,0,0)))
    session.add(AccountVacancy(account_id=2, hh_id="r2", responded=True, response_status="failed", response_date=_utc(2026,1,2,10,0,0)))
    session.add(AccountDailyState(account_id=2, date=datetime(2026, 1, 3).date(), daily_limit=10, done_count=0, pauses=[], status="active"))
    # expire old claim from previous day
    lease_r1 = await session.get(VacancyLease, "r1")
    if lease_r1:
        lease_r1.claim_lease_until = _utc(2026, 1, 2, 10, 45, 0)
    await session.commit()
    got2 = await select_and_claim(session, account_id=2, now=_utc(2026, 1, 3, 10, 0, 0))
    assert got2 is not None
    assert got2.hh_id == "r3"


@pytest.mark.pg
@pytest.mark.asyncio
async def test_reserve_ttl_returns_to_pool(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary")
    monkeypatch.setattr("app.vacancy_claim.settings.SECONDARY_ALLOCATION_PERCENT", 35)
    monkeypatch.setattr("app.vacancy_claim.settings.TERTIARY_ALLOCATION_PERCENT", 35)
    monkeypatch.setattr("app.vacancy_claim.settings.RESERVE_TTL_DAYS", 7)
    await _seed(session, primary_limit=0, sec_limit=0, ter_limit=0)
    now = _utc(2026, 1, 2, 10, 0, 0)
    await _add_vacancy(session, "old", score=50, created_at=_utc(2026, 1, 2, 9, 0, 0))
    await session.commit()

    await ensure_daily_buckets(session, now=now, commit=True)
    lease = await session.get(VacancyLease, "old")
    assert lease is not None
    assert lease.allocation_bucket == "reserve"
    assert lease.reserved_until == _utc(2026, 1, 9, 10, 0, 0)

    # after TTL expired it returns to pool (unassigned) and can be reassigned
    session.add(AccountDailyState(account_id=2, date=datetime(2026, 1, 10).date(), daily_limit=10, done_count=0, pauses=[], status="active"))
    await session.commit()
    got = await select_and_claim(session, account_id=2, now=_utc(2026, 1, 10, 10, 0, 0))
    assert got is not None
    assert got.hh_id == "old"
    lease2 = await session.get(VacancyLease, "old")
    assert lease2 is not None
    assert lease2.allocation_bucket in {"secondary", "tertiary", "reserve", "primary", "unassigned"}


@pytest.mark.pg
@pytest.mark.asyncio
async def test_primary_unavailable_then_returns_priority(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary")
    monkeypatch.setattr("app.vacancy_claim.settings.SECONDARY_ALLOCATION_PERCENT", 35)
    monkeypatch.setattr("app.vacancy_claim.settings.TERTIARY_ALLOCATION_PERCENT", 35)
    await _seed(session, primary_limit=2, sec_limit=10, ter_limit=10)
    now = _utc(2026, 1, 2, 10, 0, 0)
    for i in range(4):
        await _add_vacancy(session, f"p{i}", score=100 - i, created_at=_utc(2026, 1, 2, 9, 0, i))
    await session.commit()

    # primary unavailable (paused) -> secondary can take primary-bucket vacancy
    st = (await session.execute(select(AccountDailyState).where(AccountDailyState.account_id == 1, AccountDailyState.date == datetime(2026,1,2).date()))).scalar_one()
    st.status = "paused"
    st.pause_until = None
    st.manual_override = False
    await session.commit()

    got = await select_and_claim(session, account_id=2, now=now)
    assert got is not None
    assert got.hh_id == "p0"  # was primary slice, opened to others

    # primary returns -> primary gets remaining primary bucket first
    st.status = "active"
    await session.commit()
    got_primary = await select_and_claim(session, account_id=1, now=now)
    assert got_primary is not None
    assert got_primary.hh_id == "p1"


@pytest.mark.pg
@pytest.mark.asyncio
async def test_empty_remainder_after_primary(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary")
    monkeypatch.setattr("app.vacancy_claim.settings.SECONDARY_ALLOCATION_PERCENT", 35)
    monkeypatch.setattr("app.vacancy_claim.settings.TERTIARY_ALLOCATION_PERCENT", 35)
    await _seed(session, primary_limit=5, sec_limit=5, ter_limit=5)
    now = _utc(2026, 1, 2, 10, 0, 0)
    for i in range(2):
        await _add_vacancy(session, f"e{i}", score=100 - i, created_at=_utc(2026, 1, 2, 9, 0, i))
    await session.commit()

    await ensure_daily_buckets(session, now=now, commit=True)
    rows = list((await session.execute(select(VacancyLease))).scalars().all())
    counts = {"primary": 0, "secondary": 0, "tertiary": 0, "reserve": 0}
    for r in rows:
        counts[r.allocation_bucket] += 1
    assert counts["primary"] == 2
    assert counts["secondary"] == 0
    assert counts["tertiary"] == 0
    assert counts["reserve"] == 0

@pytest.mark.pg
@pytest.mark.asyncio
async def test_new_vacancy_gets_bucket_on_next_pass(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary")
    monkeypatch.setattr("app.vacancy_claim.settings.SECONDARY_ALLOCATION_PERCENT", 35)
    monkeypatch.setattr("app.vacancy_claim.settings.TERTIARY_ALLOCATION_PERCENT", 35)
    await _seed(session, primary_limit=1, sec_limit=5, ter_limit=5)
    now = _utc(2026, 1, 2, 10, 0, 0)
    await _add_vacancy(session, "n1", score=100, created_at=_utc(2026, 1, 2, 9, 0, 0))
    await session.commit()
    await ensure_daily_buckets(session, now=now, commit=True)
    l1 = await session.get(VacancyLease, "n1")
    assert l1 is not None and l1.allocation_bucket == "primary"

    # new vacancy appears later same day
    await _add_vacancy(session, "n2", score=50, created_at=_utc(2026, 1, 2, 11, 0, 0))
    await session.commit()
    await ensure_daily_buckets(session, now=_utc(2026, 1, 2, 12, 0, 0), commit=True)
    l2 = await session.get(VacancyLease, "n2")
    assert l2 is not None
    assert l2.allocation_bucket in {"secondary", "tertiary", "reserve"}


@pytest.mark.pg
@pytest.mark.asyncio
async def test_reserve_respects_cooldown_and_max_uses(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary")
    monkeypatch.setattr("app.vacancy_claim.settings.SECONDARY_ALLOCATION_PERCENT", 35)
    monkeypatch.setattr("app.vacancy_claim.settings.TERTIARY_ALLOCATION_PERCENT", 35)
    monkeypatch.setattr("app.vacancy_claim.settings.MAX_USES_PER_VACANCY", 3)
    monkeypatch.setattr("app.vacancy_claim.settings.SUCCESS_FOLLOWUP_COOLDOWN_HOURS", 72)
    await _seed(session, primary_limit=0, sec_limit=0, ter_limit=0)
    now = _utc(2026, 1, 2, 10, 0, 0)
    await _add_vacancy(session, "c1", score=100, created_at=_utc(2026, 1, 2, 9, 0, 0))
    await session.commit()
    await ensure_daily_buckets(session, now=now, commit=True)
    lease = await session.get(VacancyLease, "c1")
    assert lease is not None and lease.allocation_bucket == "reserve"

    # make it releasable next day but under cooldown and at max uses
    lease.bucket_date_msk = datetime(2026, 1, 1).date()
    lease.reserved_until = _utc(2026, 1, 20, 0, 0, 0)
    lease.next_attempt_at = _utc(2026, 1, 4, 10, 0, 0)
    lease.confirmed_success_count = 3
    await session.commit()

    session.add(AccountDailyState(account_id=2, date=datetime(2026, 1, 3).date(), daily_limit=10, done_count=0, pauses=[], status="active"))
    await session.commit()
    got = await select_and_claim(session, account_id=2, now=_utc(2026, 1, 3, 10, 0, 0))
    assert got is None
