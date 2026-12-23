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
    session.add(AccountDailyState(account_id=1, date=datetime(2026, 1, 3).date(), daily_limit=10, done_count=0, pauses=[], status="active"))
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
async def test_new_high_score_vacancy_does_not_overassign_primary(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary")
    monkeypatch.setattr("app.vacancy_claim.settings.SECONDARY_ALLOCATION_PERCENT", 35)
    monkeypatch.setattr("app.vacancy_claim.settings.TERTIARY_ALLOCATION_PERCENT", 35)
    await _seed(session, primary_limit=1, sec_limit=1, ter_limit=1)
    now = _utc(2026, 1, 2, 10, 0, 0)
    # initial: v0 primary, v1 secondary, v2 tertiary, v3 reserve
    for i in range(4):
        await _add_vacancy(session, f"v{i}", score=100 - i, created_at=_utc(2026, 1, 2, 9, 0, i))
    await session.commit()
    await ensure_daily_buckets(session, now=now, commit=True)

    # new higher-score vacancy appears later the same day
    await _add_vacancy(session, "v_new", score=500, created_at=_utc(2026, 1, 2, 11, 0, 0))
    await session.commit()
    await ensure_daily_buckets(session, now=_utc(2026, 1, 2, 12, 0, 0), commit=True)

    rows = list((await session.execute(select(VacancyLease).order_by(VacancyLease.hh_id))).scalars().all())
    counts = {"primary": 0, "secondary": 0, "tertiary": 0, "reserve": 0}
    for r in rows:
        counts[r.allocation_bucket] = counts.get(r.allocation_bucket, 0) + 1
    # no over-assignment: limits are 1/1/1
    assert counts["primary"] == 1
    assert counts["secondary"] == 1
    assert counts["tertiary"] == 1
    assert counts["reserve"] == 2
    # old assignments stay stable
    assert (await session.get(VacancyLease, "v0")).allocation_bucket == "primary"
    assert (await session.get(VacancyLease, "v1")).allocation_bucket == "secondary"
    assert (await session.get(VacancyLease, "v2")).allocation_bucket == "tertiary"
    assert (await session.get(VacancyLease, "v3")).allocation_bucket == "reserve"
    # new vacancy goes to reserve because other buckets are at daily limit
    assert (await session.get(VacancyLease, "v_new")).allocation_bucket == "reserve"


@pytest.mark.pg
@pytest.mark.asyncio
async def test_new_vacancy_fills_secondary_capacity_without_overassign(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary")
    monkeypatch.setattr("app.vacancy_claim.settings.SECONDARY_ALLOCATION_PERCENT", 35)
    monkeypatch.setattr("app.vacancy_claim.settings.TERTIARY_ALLOCATION_PERCENT", 35)
    await _seed(session, primary_limit=1, sec_limit=10, ter_limit=10)
    now = _utc(2026, 1, 2, 10, 0, 0)
    # 1 primary + 20 remainder => 7/7/6
    for i in range(21):
        await _add_vacancy(session, f"b{i}", score=100 - i, created_at=_utc(2026, 1, 2, 9, 0, i))
    await session.commit()
    await ensure_daily_buckets(session, now=now, commit=True)

    # 3 new vacancies appear; capacities remain (sec limit 10, assigned 7)
    for i, vid in enumerate(["b_new1", "b_new2", "b_new3"]):
        await _add_vacancy(session, vid, score=200 - i, created_at=_utc(2026, 1, 2, 11, 0, i))
    await session.commit()
    await ensure_daily_buckets(session, now=_utc(2026, 1, 2, 12, 0, 0), commit=True)

    rows = list((await session.execute(select(VacancyLease))).scalars().all())
    counts = {"primary": 0, "secondary": 0, "tertiary": 0, "reserve": 0}
    for r in rows:
        counts[r.allocation_bucket] += 1
    assert counts["primary"] == 1
    assert counts["secondary"] == 8  # +1 within remaining capacity
    assert counts["tertiary"] == 8   # +1 within remaining capacity
    assert counts["reserve"] == 7    # +1 overflow/remaining
    assert (await session.get(VacancyLease, "b_new1")).allocation_bucket == "secondary"
    assert (await session.get(VacancyLease, "b_new2")).allocation_bucket == "tertiary"
    assert (await session.get(VacancyLease, "b_new3")).allocation_bucket == "reserve"


@pytest.mark.pg
@pytest.mark.asyncio
async def test_select_and_claim_commit_false_does_not_persist(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary")
    await _seed(session, primary_limit=1)
    now = _utc(2026, 1, 2, 10, 0, 0)
    await _add_vacancy(session, "c1", score=100, created_at=_utc(2026, 1, 2, 9, 0, 0))
    await session.commit()

    got = await select_and_claim(session, account_id=1, now=now, commit=False)
    assert got is not None
    await session.rollback()  # simulate outer transaction rollback

    lease = await session.get(VacancyLease, "c1")
    assert lease is not None
    assert lease.claimed_by_account_id is None
    assert lease.allocation_bucket == "unassigned"


@pytest.mark.pg
@pytest.mark.asyncio
async def test_select_and_claim_commit_true_persists_on_early_return(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary")
    from app.db.models import SelectorBreaker
    await _seed(session, primary_limit=1)
    now = _utc(2026, 1, 2, 10, 0, 0)
    await _add_vacancy(session, "e1", score=100, created_at=_utc(2026, 1, 2, 9, 0, 0))
    # expired claim that should be released by select_and_claim pre-pass
    lease = await session.get(VacancyLease, "e1")
    lease.claimed_by_account_id = 2
    lease.claimed_at = _utc(2026, 1, 2, 9, 0, 0)
    lease.claim_lease_until = _utc(2026, 1, 2, 9, 30, 0)
    session.add(SelectorBreaker(subsystem="response", selector="x", status="open", reason="test", drift_count=1))
    await session.commit()

    got = await select_and_claim(session, account_id=1, now=now, commit=True)
    assert got is None  # breaker open early return

    # in a fresh read, pre-pass side effects must be committed
    await session.rollback()
    lease2 = await session.get(VacancyLease, "e1")
    assert lease2 is not None
    assert lease2.claimed_by_account_id is None
    assert lease2.claim_lease_until is None
    assert lease2.allocation_bucket == "primary"  # bucket assignment persisted


@pytest.mark.pg
@pytest.mark.asyncio
async def test_reserve_ttl_boundary_releases_and_new_account_can_claim(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary")
    monkeypatch.setattr("app.vacancy_claim.settings.SECONDARY_ALLOCATION_PERCENT", 35)
    monkeypatch.setattr("app.vacancy_claim.settings.TERTIARY_ALLOCATION_PERCENT", 35)
    monkeypatch.setattr("app.vacancy_claim.settings.RESERVE_TTL_DAYS", 7)
    await _seed(session, primary_limit=0, sec_limit=0, ter_limit=0)
    now = _utc(2026, 1, 2, 10, 0, 0)
    await _add_vacancy(session, "ttl", score=50, created_at=_utc(2026, 1, 2, 9, 0, 0))
    await session.commit()
    await ensure_daily_buckets(session, now=now, commit=True)
    lease = await session.get(VacancyLease, "ttl")
    assert lease is not None
    assert lease.reserved_until == _utc(2026, 1, 9, 10, 0, 0)

    # exactly at reserved_until => expired/released (boundary)
    # primary has explicit day state with limit 0, so primary slice identity is 0 (not fallback).
    session.add(AccountDailyState(account_id=1, date=datetime(2026, 1, 9).date(), daily_limit=0, done_count=0, pauses=[], status="active"))
    session.add(Account(id=4, tg_username="newacc", resume_id="r4", is_enabled=True))
    session.add(AccountDailyState(account_id=4, date=datetime(2026, 1, 9).date(), daily_limit=5, done_count=0, pauses=[], status="active"))
    await session.commit()
    got = await select_and_claim(session, account_id=4, now=_utc(2026, 1, 9, 10, 0, 0))
    assert got is not None
    assert got.hh_id == "ttl"


@pytest.mark.pg
@pytest.mark.asyncio
async def test_reserve_not_claimable_on_formation_day_but_claimable_next_day(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary")
    monkeypatch.setattr("app.vacancy_claim.settings.SECONDARY_ALLOCATION_PERCENT", 35)
    monkeypatch.setattr("app.vacancy_claim.settings.TERTIARY_ALLOCATION_PERCENT", 35)
    monkeypatch.setattr("app.vacancy_claim.settings.RESERVE_TTL_DAYS", 10)
    await _seed(session, primary_limit=0, sec_limit=0, ter_limit=0)
    now = _utc(2026, 1, 2, 10, 0, 0)
    await _add_vacancy(session, "rv", score=50, created_at=_utc(2026, 1, 2, 9, 0, 0))
    await session.commit()
    await ensure_daily_buckets(session, now=now, commit=True)
    lease = await session.get(VacancyLease, "rv")
    assert lease is not None and lease.allocation_bucket == "reserve"

    # formation day: not claimable
    got_same_day = await select_and_claim(session, account_id=2, now=_utc(2026, 1, 2, 12, 0, 0))
    assert got_same_day is None

    # next day: new enabled account can claim active reserve (bucket_date < today)
    session.add(Account(id=4, tg_username="newacc", resume_id="r4", is_enabled=True))
    session.add(AccountDailyState(account_id=4, date=datetime(2026, 1, 3).date(), daily_limit=5, done_count=0, pauses=[], status="active"))
    session.add(AccountDailyState(account_id=1, date=datetime(2026, 1, 3).date(), daily_limit=0, done_count=0, pauses=[], status="active"))
    await session.commit()
    got_next = await select_and_claim(session, account_id=4, now=_utc(2026, 1, 3, 10, 0, 0))
    assert got_next is not None
    assert got_next.hh_id == "rv"


@pytest.mark.pg
@pytest.mark.asyncio
async def test_msk_midnight_bucket_date_boundary(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary")
    await _seed(session, primary_limit=1)
    # 20:59:59 UTC = 23:59:59 MSK (same MSK day 2026-01-02)
    before_midnight = _utc(2026, 1, 2, 20, 59, 59)
    await _add_vacancy(session, "m1", score=10, created_at=_utc(2026, 1, 2, 9, 0, 0))
    await session.commit()
    await ensure_daily_buckets(session, now=before_midnight, commit=True)
    lease = await session.get(VacancyLease, "m1")
    assert lease is not None
    assert str(lease.bucket_date_msk) == "2026-01-02"

    # 21:00:00 UTC = 00:00:00 MSK next day (2026-01-03)
    after_midnight = _utc(2026, 1, 2, 21, 0, 0)
    await _add_vacancy(session, "m2", score=20, created_at=_utc(2026, 1, 2, 21, 0, 0))
    await session.commit()
    await ensure_daily_buckets(session, now=after_midnight, commit=True)
    lease2 = await session.get(VacancyLease, "m2")
    assert lease2 is not None
    assert str(lease2.bucket_date_msk) == "2026-01-03"


@pytest.mark.pg
@pytest.mark.asyncio
async def test_commit_false_early_return_does_not_persist(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary")
    await _seed(session, primary_limit=1)
    now = _utc(2026, 1, 2, 10, 0, 0)
    await _add_vacancy(session, "x1", score=100, created_at=_utc(2026, 1, 2, 9, 0, 0))
    # make account disabled => early return
    acc = await session.get(Account, 1)
    acc.is_enabled = False
    await session.commit()

    got = await select_and_claim(session, account_id=1, now=now, commit=False)
    assert got is None
    await session.rollback()

    lease = await session.get(VacancyLease, "x1")
    assert lease is not None
    assert lease.claimed_by_account_id is None
    assert lease.allocation_bucket == "unassigned"  # no commit => no bucket assignment persisted


@pytest.mark.pg
@pytest.mark.asyncio
async def test_no_double_count_done_and_assigned_today_capacity(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary")
    monkeypatch.setattr("app.vacancy_claim.settings.SECONDARY_ALLOCATION_PERCENT", 35)
    monkeypatch.setattr("app.vacancy_claim.settings.TERTIARY_ALLOCATION_PERCENT", 35)
    await _seed(session, primary_limit=1, sec_limit=5, ter_limit=5)
    now = _utc(2026, 1, 2, 10, 0, 0)
    await _add_vacancy(session, "d1", score=100, created_at=_utc(2026, 1, 2, 9, 0, 0))
    await _add_vacancy(session, "d2", score=90, created_at=_utc(2026, 1, 2, 9, 1, 0))
    await session.commit()
    await ensure_daily_buckets(session, now=now, commit=True)
    assert (await session.get(VacancyLease, "d1")).allocation_bucket == "primary"

    # simulate primary taking d1 and finishing it (done_count increments, terminal AV exists)
    from app.db.models import AccountVacancy
    from app.vacancy_claim import apply_confirmed_success, record_attempt
    await record_attempt(session, hh_id="d1", account_id=1, now=now, commit=False)
    await apply_confirmed_success(session, hh_id="d1", now=now, commit=False)
    session.add(AccountVacancy(account_id=1, hh_id="d1", responded=True, response_status="success", response_date=now))
    st = (await session.execute(select(AccountDailyState).where(AccountDailyState.account_id == 1, AccountDailyState.date == datetime(2026,1,2).date()))).scalar_one()
    st.done_count = 1
    await session.commit()

    # add a new vacancy: should be assignable (no double-count of done_count + assigned_today)
    await _add_vacancy(session, "d3", score=80, created_at=_utc(2026, 1, 2, 11, 0, 0))
    await session.commit()
    await ensure_daily_buckets(session, now=_utc(2026, 1, 2, 12, 0, 0), commit=True)

    # d2 was already distributed (non-primary remainder) and remains; d3 should also be distributed, not blocked by phantom capacity
    lease_d3 = await session.get(VacancyLease, "d3")
    assert lease_d3 is not None
    assert lease_d3.allocation_bucket in {"secondary", "tertiary", "reserve"}

    # ensure primary did not get over-assigned beyond limit across the day
    rows = list((await session.execute(select(VacancyLease))).scalars().all())
    primary_today = [r for r in rows if r.allocation_bucket == "primary" and str(r.bucket_date_msk) == "2026-01-02"]
    assert len(primary_today) == 1


@pytest.mark.pg
@pytest.mark.asyncio
async def test_expired_reserve_not_reassigned_to_reserve_same_pass(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary")
    monkeypatch.setattr("app.vacancy_claim.settings.SECONDARY_ALLOCATION_PERCENT", 35)
    monkeypatch.setattr("app.vacancy_claim.settings.TERTIARY_ALLOCATION_PERCENT", 35)
    monkeypatch.setattr("app.vacancy_claim.settings.RESERVE_TTL_DAYS", 7)
    await _seed(session, primary_limit=0, sec_limit=0, ter_limit=0)
    now = _utc(2026, 1, 2, 10, 0, 0)
    await _add_vacancy(session, "loop", score=50, created_at=_utc(2026, 1, 2, 9, 0, 0))
    await session.commit()
    await ensure_daily_buckets(session, now=now, commit=True)

    lease = await session.get(VacancyLease, "loop")
    assert lease is not None
    assert lease.allocation_bucket == "reserve"
    assert lease.bucket_date_msk == datetime(2026, 1, 2).date()
    assert lease.reserved_until == _utc(2026, 1, 9, 10, 0, 0)

    # Expiry moment: one pass must release it, not re-reserve with a new TTL.
    await ensure_daily_buckets(session, now=_utc(2026, 1, 9, 10, 0, 0), commit=True)
    lease2 = await session.get(VacancyLease, "loop")
    assert lease2 is not None
    assert lease2.allocation_bucket == "unassigned"
    assert lease2.reserved_until is None
    assert lease2.bucket_date_msk == datetime(2026, 1, 9).date()  # released marker for same day

    # It must be claimable (returned to pool) rather than stuck in reserve.
    session.add(AccountDailyState(account_id=1, date=datetime(2026, 1, 9).date(), daily_limit=0, done_count=0, pauses=[], status="active"))
    session.add(AccountDailyState(account_id=2, date=datetime(2026, 1, 9).date(), daily_limit=5, done_count=0, pauses=[], status="active"))
    await session.commit()
    got = await select_and_claim(session, account_id=2, now=_utc(2026, 1, 9, 10, 0, 0))
    assert got is not None
    assert got.hh_id == "loop"


@pytest.mark.pg
@pytest.mark.asyncio
async def test_expired_reserve_redistributes_next_day_by_score(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary")
    monkeypatch.setattr("app.vacancy_claim.settings.SECONDARY_ALLOCATION_PERCENT", 35)
    monkeypatch.setattr("app.vacancy_claim.settings.TERTIARY_ALLOCATION_PERCENT", 35)
    monkeypatch.setattr("app.vacancy_claim.settings.RESERVE_TTL_DAYS", 7)
    await _seed(session, primary_limit=1, sec_limit=0, ter_limit=0)
    now = _utc(2026, 1, 2, 10, 0, 0)
    # v1 fills primary slice; rv has no sec/ter capacity => reserve.
    await _add_vacancy(session, "v1", score=100, created_at=_utc(2026, 1, 2, 9, 0, 0))
    await _add_vacancy(session, "rv", score=50, created_at=_utc(2026, 1, 2, 9, 1, 0))
    await session.commit()
    await ensure_daily_buckets(session, now=now, commit=True)

    assert (await session.get(VacancyLease, "v1")).allocation_bucket == "primary"
    lease = await session.get(VacancyLease, "rv")
    assert lease is not None
    assert lease.allocation_bucket == "reserve"

    # Expire and release on D9 (same pass must not re-reserve).
    await ensure_daily_buckets(session, now=_utc(2026, 1, 9, 10, 0, 0), commit=True)
    lease2 = await session.get(VacancyLease, "rv")
    assert lease2 is not None
    assert lease2.allocation_bucket == "unassigned"
    assert lease2.reserved_until is None

    # Next day it is distributed normally (not stuck unassigned / not re-reserved).
    session.add(AccountDailyState(account_id=1, date=datetime(2026, 1, 10).date(), daily_limit=1, done_count=0, pauses=[], status="active"))
    session.add(AccountDailyState(account_id=2, date=datetime(2026, 1, 10).date(), daily_limit=5, done_count=0, pauses=[], status="active"))
    session.add(AccountDailyState(account_id=3, date=datetime(2026, 1, 10).date(), daily_limit=5, done_count=0, pauses=[], status="active"))
    await session.commit()
    await ensure_daily_buckets(session, now=_utc(2026, 1, 10, 10, 0, 0), commit=True)
    lease3 = await session.get(VacancyLease, "rv")
    assert lease3 is not None
    assert lease3.allocation_bucket != "unassigned"
    assert lease3.bucket_date_msk == datetime(2026, 1, 10).date()
    # If it lands in reserve on a fresh day, that is a normal fresh assignment (new TTL), not a TTL-loop.
    if lease3.allocation_bucket == "reserve":
        assert lease3.reserved_until == _utc(2026, 1, 17, 10, 0, 0)
    else:
        assert lease3.reserved_until is None


@pytest.mark.pg
@pytest.mark.asyncio
async def test_reserve_formation_day_near_msk_midnight(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary")
    monkeypatch.setattr("app.vacancy_claim.settings.SECONDARY_ALLOCATION_PERCENT", 35)
    monkeypatch.setattr("app.vacancy_claim.settings.TERTIARY_ALLOCATION_PERCENT", 35)
    await _seed(session, primary_limit=0, sec_limit=5, ter_limit=5)
    # 20:59:59 UTC = 23:59:59 MSK on 2026-01-02 (formation day is still 2026-01-02 MSK)
    before_midnight = _utc(2026, 1, 2, 20, 59, 59)
    await _add_vacancy(session, "rm", score=10, created_at=_utc(2026, 1, 2, 9, 0, 0))
    await session.commit()
    await ensure_daily_buckets(session, now=before_midnight, commit=True)
    lease = await session.get(VacancyLease, "rm")
    assert lease is not None
    assert lease.allocation_bucket == "reserve"
    assert str(lease.bucket_date_msk) == "2026-01-02"

    # Same instant before MSK midnight: reserve must not be claimable (formation day)
    got_before = await select_and_claim(session, account_id=2, now=before_midnight)
    assert got_before is None

    # 21:00:00 UTC = 00:00:00 MSK on 2026-01-03: next MSK day => reserve becomes claimable
    session.add(AccountDailyState(account_id=2, date=datetime(2026, 1, 3).date(), daily_limit=5, done_count=0, pauses=[], status="active"))
    await session.commit()
    got_after = await select_and_claim(session, account_id=2, now=_utc(2026, 1, 2, 21, 0, 0))
    assert got_after is not None
    assert got_after.hh_id == "rm"


def test_allocation_percent_and_ttl_validation():
    from app.vacancy_claim import allocation_percents

    class S:
        SECONDARY_ALLOCATION_PERCENT = 35
        TERTIARY_ALLOCATION_PERCENT = 35
        RESERVE_TTL_DAYS = 10

    # valid boundaries
    S.SECONDARY_ALLOCATION_PERCENT = 30
    S.TERTIARY_ALLOCATION_PERCENT = 30
    assert allocation_percents.__globals__["settings"].SECONDARY_ALLOCATION_PERCENT >= 0  # sanity
    # direct function reads settings; test via monkeypatch-like manual call
    import app.vacancy_claim as vc
    old = (vc.settings.SECONDARY_ALLOCATION_PERCENT, vc.settings.TERTIARY_ALLOCATION_PERCENT, vc.settings.RESERVE_TTL_DAYS)
    try:
        vc.settings.SECONDARY_ALLOCATION_PERCENT = 30
        vc.settings.TERTIARY_ALLOCATION_PERCENT = 30
        assert vc.allocation_percents() == (30, 30, 40)
        vc.settings.SECONDARY_ALLOCATION_PERCENT = 40
        vc.settings.TERTIARY_ALLOCATION_PERCENT = 40
        assert vc.allocation_percents() == (40, 40, 20)
        vc.settings.SECONDARY_ALLOCATION_PERCENT = 29
        vc.settings.TERTIARY_ALLOCATION_PERCENT = 35
        with pytest.raises(ValueError):
            vc.allocation_percents()
        vc.settings.SECONDARY_ALLOCATION_PERCENT = 41
        with pytest.raises(ValueError):
            vc.allocation_percents()
        vc.settings.SECONDARY_ALLOCATION_PERCENT = 35
        vc.settings.TERTIARY_ALLOCATION_PERCENT = 29
        with pytest.raises(ValueError):
            vc.allocation_percents()
        vc.settings.TERTIARY_ALLOCATION_PERCENT = 41
        with pytest.raises(ValueError):
            vc.allocation_percents()
        vc.settings.RESERVE_TTL_DAYS = 7
        assert vc.reserve_ttl_days() == 7
        vc.settings.RESERVE_TTL_DAYS = 14
        assert vc.reserve_ttl_days() == 14
        vc.settings.RESERVE_TTL_DAYS = 6
        with pytest.raises(ValueError):
            vc.reserve_ttl_days()
        vc.settings.RESERVE_TTL_DAYS = 15
        with pytest.raises(ValueError):
            vc.reserve_ttl_days()
    finally:
        (vc.settings.SECONDARY_ALLOCATION_PERCENT, vc.settings.TERTIARY_ALLOCATION_PERCENT, vc.settings.RESERVE_TTL_DAYS) = old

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

@pytest.mark.pg
@pytest.mark.asyncio
async def test_concurrent_ensure_daily_buckets_no_overassignment(engine, monkeypatch):
    """Two concurrent ensure_daily_buckets passes must not over-assign buckets (issue #31)."""
    import asyncio

    from sqlalchemy.ext.asyncio import async_sessionmaker

    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary")
    monkeypatch.setattr("app.vacancy_claim.settings.SECONDARY_ALLOCATION_PERCENT", 35)
    monkeypatch.setattr("app.vacancy_claim.settings.TERTIARY_ALLOCATION_PERCENT", 35)

    maker = async_sessionmaker(engine, expire_on_commit=False)
    now = _utc(2026, 1, 2, 10, 0, 0)

    async with maker() as session:
        await _seed(session, primary_limit=2, sec_limit=10, ter_limit=10)
        for i in range(22):
            await _add_vacancy(session, f"c{i}", score=100 - i, created_at=_utc(2026, 1, 2, 9, 0, i))
        await session.commit()

    async def run_once():
        async with maker() as session:
            return await ensure_daily_buckets(session, now=now, commit=True)

    r1, r2 = await asyncio.gather(run_once(), run_once())
    assert isinstance(r1, dict)
    assert isinstance(r2, dict)

    async with maker() as session:
        rows = list((await session.execute(select(VacancyLease).order_by(VacancyLease.hh_id))).scalars().all())
        counts = {"primary": 0, "secondary": 0, "tertiary": 0, "reserve": 0, "unassigned": 0}
        for r in rows:
            counts[r.allocation_bucket] = counts.get(r.allocation_bucket, 0) + 1
            assert r.bucket_date_msk == datetime(2026, 1, 2).date()
        assert counts["primary"] == 2
        assert counts["secondary"] == 7
        assert counts["tertiary"] == 7
        assert counts["reserve"] == 6
        assert counts["unassigned"] == 0

        # idempotent repeated pass: no reshuffle, no extra assignments
        before = {r.hh_id: (r.allocation_bucket, r.bucket_date_msk) for r in rows}
        res3 = await ensure_daily_buckets(session, now=now, commit=True)
        assert res3 == {"primary": 0, "secondary": 0, "tertiary": 0, "reserve": 0}
        rows2 = list((await session.execute(select(VacancyLease).order_by(VacancyLease.hh_id))).scalars().all())
        after = {r.hh_id: (r.allocation_bucket, r.bucket_date_msk) for r in rows2}
        assert before == after
