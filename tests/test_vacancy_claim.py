from datetime import datetime

import pytest
from sqlalchemy import select, text

from app.db.models import Account, AccountDailyState, AccountVacancy, Vacancy, VacancyLease
from app.vacancy_claim import (
    claim_lease_minutes,
    heartbeat_claim,
    record_attempt,
    release_expired_claims,
    select_and_claim,
)


def _utc(y, m, d, hh=12, mm=0, ss=0):
    return datetime(y, m, d, hh, mm, ss)


async def _seed_base(session):
    # primary (by username) + secondary
    session.add(Account(id=1, tg_username="primary", resume_id="r1", is_enabled=True))
    session.add(Account(id=2, tg_username="secondary", resume_id="r2", is_enabled=True))
    # daily states
    session.add(AccountDailyState(account_id=1, date=datetime(2026, 1, 2).date(), daily_limit=2, done_count=0, pauses=[], status="active"))
    session.add(AccountDailyState(account_id=2, date=datetime(2026, 1, 2).date(), daily_limit=2, done_count=0, pauses=[], status="active"))
    await session.flush()


async def _add_vacancy(session, hh_id, *, score=0, created_at=None, is_actual=True, used_count=0):
    v = Vacancy(
        hh_id=hh_id,
        title=f"V{hh_id}",
        url=f"https://hh.ru/vacancy/{hh_id}",
        score=score,
        is_actual=is_actual,
        used_count=used_count,
        created_at=created_at or _utc(2026, 1, 1),
    )
    session.add(v)
    await session.flush()
    session.add(VacancyLease(hh_id=hh_id, allocation_bucket="unassigned"))
    await session.flush()
    return v


@pytest.mark.pg
@pytest.mark.asyncio
async def test_vacancy_lease_backfill_sql(session):
    session.add(Vacancy(hh_id="100", title="T", url="u", created_at=_utc(2026, 1, 1)))
    session.add(Vacancy(hh_id="101", title="T2", url="u2", created_at=_utc(2026, 1, 1)))
    await session.commit()

    # simulate migration backfill
    await session.execute(text(
        """
        INSERT INTO vacancy_lease (hh_id, allocation_bucket)
        SELECT v.hh_id, 'unassigned'
        FROM vacancies v
        ON CONFLICT (hh_id) DO NOTHING
        """
    ))
    await session.commit()

    rows = list((await session.execute(select(VacancyLease).order_by(VacancyLease.hh_id))).scalars().all())
    assert [r.hh_id for r in rows] == ["100", "101"]
    assert all(r.allocation_bucket == "unassigned" for r in rows)
    assert all(r.claim_lease_until is None for r in rows)
    assert all(r.reserved_until is None for r in rows)
    assert all(r.claimed_by_account_id is None for r in rows)


@pytest.mark.pg
@pytest.mark.asyncio
async def test_select_and_claim_sorts_by_score_then_freshness(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary")
    await _seed_base(session)
    now = _utc(2026, 1, 2, 10, 0, 0)
    # lower score, fresh
    await _add_vacancy(session, "1", score=10, created_at=_utc(2026, 1, 2, 9, 0, 0))
    # higher score but older (freshness lower relative to injected now)
    await _add_vacancy(session, "2", score=20, created_at=_utc(2025, 12, 25, 9, 0, 0))
    # same score as 1 but fresher by created_at
    await _add_vacancy(session, "3", score=10, created_at=_utc(2026, 1, 2, 9, 30, 0))
    await session.commit()

    got1 = await select_and_claim(session, account_id=1, now=now)
    assert got1 is not None
    # score desc wins first (even with older freshness)
    assert got1.hh_id == "2"

    # Next by score tie: freshness/created_at desc => id 3 before id 1
    got2 = await select_and_claim(session, account_id=1, now=now)
    assert got2 is not None
    assert got2.hh_id == "3"


@pytest.mark.pg
@pytest.mark.asyncio
async def test_primary_priority_slice_blocks_secondary(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary")
    await _seed_base(session)
    now = _utc(2026, 1, 2, 10, 0, 0)
    # top 2 by score are primary slice (primary remaining limit = 2)
    await _add_vacancy(session, "a", score=100, created_at=_utc(2026, 1, 2))
    await _add_vacancy(session, "b", score=90, created_at=_utc(2026, 1, 2))
    await _add_vacancy(session, "c", score=10, created_at=_utc(2026, 1, 2))
    # extra remainder so issue #12 bucket split leaves a non-reserve item for secondary on formation day
    await _add_vacancy(session, "d", score=9, created_at=_utc(2026, 1, 2))
    await _add_vacancy(session, "e", score=8, created_at=_utc(2026, 1, 2))
    await _add_vacancy(session, "f", score=7, created_at=_utc(2026, 1, 2))
    await session.commit()

    got_secondary = await select_and_claim(session, account_id=2, now=now)
    assert got_secondary is not None
    # secondary must not take from primary slice (a,b) while primary is available
    assert got_secondary.hh_id == "c"

    # primary takes from top of slice
    got_primary = await select_and_claim(session, account_id=1, now=now)
    assert got_primary is not None
    assert got_primary.hh_id == "a"


@pytest.mark.pg
@pytest.mark.asyncio
async def test_select_and_claim_is_atomic(session, monkeypatch):
    # Primary exists but is unavailable (auth pause) => no slice exclusion, real contention.
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary_paused")
    session.add(Account(id=10, tg_username="primary_paused", resume_id="r0", is_enabled=True))
    session.add(Account(id=1, tg_username="a1", resume_id="r1", is_enabled=True))
    session.add(Account(id=2, tg_username="a2", resume_id="r2", is_enabled=True))
    session.add(AccountDailyState(account_id=10, date=datetime(2026, 1, 2).date(), daily_limit=10, done_count=0, pauses=[], status="paused", pause_until=None, manual_override=False))
    session.add(AccountDailyState(account_id=1, date=datetime(2026, 1, 2).date(), daily_limit=2, done_count=0, pauses=[], status="active"))
    session.add(AccountDailyState(account_id=2, date=datetime(2026, 1, 2).date(), daily_limit=2, done_count=0, pauses=[], status="active"))
    await session.flush()

    now = _utc(2026, 1, 2, 10, 0, 0)
    await _add_vacancy(session, "only", score=100, created_at=_utc(2026, 1, 2))
    await session.commit()

    import asyncio

    from sqlalchemy.ext.asyncio import async_sessionmaker

    maker = async_sessionmaker(session.bind, expire_on_commit=False)

    async def claim(aid):
        async with maker() as s:
            v = await select_and_claim(s, account_id=aid, now=now)
            return v.hh_id if v else None

    r1, r2 = await asyncio.gather(claim(1), claim(2))
    results = [r for r in (r1, r2) if r is not None]
    # Same vacancy must not be claimed twice.
    assert results.count("only") == 1
    assert len(results) == 1


@pytest.mark.pg
@pytest.mark.asyncio
async def test_select_and_claim_respects_auth_pause_daily_limit_and_repeat(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary")
    await _seed_base(session)
    now = _utc(2026, 1, 2, 10, 0, 0)
    await _add_vacancy(session, "r1", score=100, created_at=_utc(2026, 1, 2))
    await _add_vacancy(session, "r2", score=90, created_at=_utc(2026, 1, 2))
    await session.commit()

    # auth pause blocks
    st = (await session.execute(select(AccountDailyState).where(AccountDailyState.account_id==1, AccountDailyState.date==datetime(2026,1,2).date()))).scalar_one()
    st.status = "paused"
    st.pause_until = None
    st.manual_override = False
    await session.commit()
    got = await select_and_claim(session, account_id=1, now=now)
    assert got is None

    # unpause but daily limit exhausted
    st.status = "active"
    st.done_count = 2
    st.daily_limit = 2
    await session.commit()
    got = await select_and_claim(session, account_id=1, now=now)
    assert got is None

    # restore and mark one vacancy as already attempted by primary (repeat attempt prohibited)
    st.done_count = 0
    session.add(AccountVacancy(account_id=1, hh_id="r1", responded=True, response_status="failed", response_date=_utc(2026,1,2)))
    await session.commit()
    got = await select_and_claim(session, account_id=1, now=now)
    assert got is not None
    assert got.hh_id == "r2"


@pytest.mark.pg
@pytest.mark.asyncio
async def test_claim_lease_uses_config_and_clamps(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary")
    monkeypatch.setattr("app.vacancy_claim.settings.CLAIM_LEASE_MINUTES", 90)
    await _seed_base(session)
    now = _utc(2026, 1, 2, 10, 0, 0)
    await _add_vacancy(session, "x1", score=100, created_at=_utc(2026, 1, 2))
    await session.commit()

    got = await select_and_claim(session, account_id=1, now=now)
    assert got is not None
    lease = await session.get(VacancyLease, "x1")
    assert lease is not None
    # clamp to 60 minutes max
    assert lease.claim_lease_until == _utc(2026, 1, 2, 11, 0, 0)
    assert claim_lease_minutes() == 60


@pytest.mark.pg
@pytest.mark.asyncio
async def test_active_claim_blocks_other_account_until_expired(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary_paused")
    session.add(Account(id=10, tg_username="primary_paused", resume_id="r0", is_enabled=True))
    session.add(Account(id=1, tg_username="a1", resume_id="r1", is_enabled=True))
    session.add(Account(id=2, tg_username="a2", resume_id="r2", is_enabled=True))
    session.add(AccountDailyState(account_id=10, date=datetime(2026, 1, 2).date(), daily_limit=10, done_count=0, pauses=[], status="paused", pause_until=None, manual_override=False))
    session.add(AccountDailyState(account_id=1, date=datetime(2026, 1, 2).date(), daily_limit=2, done_count=0, pauses=[], status="active"))
    session.add(AccountDailyState(account_id=2, date=datetime(2026, 1, 2).date(), daily_limit=2, done_count=0, pauses=[], status="active"))
    await session.flush()
    now = _utc(2026, 1, 2, 10, 0, 0)
    await _add_vacancy(session, "only", score=100, created_at=_utc(2026, 1, 2))
    await session.commit()

    got1 = await select_and_claim(session, account_id=1, now=now)
    assert got1 is not None and got1.hh_id == "only"

    # active lease blocks other account
    got2 = await select_and_claim(session, account_id=2, now=_utc(2026, 1, 2, 10, 30, 0))
    assert got2 is None

    # after expiry without click it returns to pool same day
    got3 = await select_and_claim(session, account_id=2, now=_utc(2026, 1, 2, 10, 46, 0))
    assert got3 is not None
    assert got3.hh_id == "only"
    lease = await session.get(VacancyLease, "only")
    assert lease is not None
    assert lease.claimed_by_account_id == 2
    assert lease.claim_lease_until == _utc(2026, 1, 2, 11, 31, 0)


@pytest.mark.pg
@pytest.mark.asyncio
async def test_heartbeat_extends_active_lease_and_prevents_expiry(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary_paused")
    session.add(Account(id=10, tg_username="primary_paused", resume_id="r0", is_enabled=True))
    session.add(Account(id=1, tg_username="a1", resume_id="r1", is_enabled=True))
    session.add(Account(id=2, tg_username="a2", resume_id="r2", is_enabled=True))
    session.add(AccountDailyState(account_id=10, date=datetime(2026, 1, 2).date(), daily_limit=10, done_count=0, pauses=[], status="paused", pause_until=None, manual_override=False))
    session.add(AccountDailyState(account_id=1, date=datetime(2026, 1, 2).date(), daily_limit=2, done_count=0, pauses=[], status="active"))
    session.add(AccountDailyState(account_id=2, date=datetime(2026, 1, 2).date(), daily_limit=2, done_count=0, pauses=[], status="active"))
    await session.flush()
    now = _utc(2026, 1, 2, 10, 0, 0)
    await _add_vacancy(session, "only", score=100, created_at=_utc(2026, 1, 2))
    await session.commit()

    got1 = await select_and_claim(session, account_id=1, now=now)
    assert got1 is not None

    renewed = await heartbeat_claim(session, hh_id="only", account_id=1, now=_utc(2026, 1, 2, 10, 30, 0), commit=True)
    assert renewed is True
    lease = await session.get(VacancyLease, "only")
    assert lease is not None
    assert lease.claim_lease_until == _utc(2026, 1, 2, 11, 15, 0)

    # still active at original expiry moment because heartbeat extended it
    got2 = await select_and_claim(session, account_id=2, now=_utc(2026, 1, 2, 10, 46, 0))
    assert got2 is None

    # but expires after extended window (no heartbeat anymore)
    got3 = await select_and_claim(session, account_id=2, now=_utc(2026, 1, 2, 11, 16, 0))
    assert got3 is not None
    assert got3.hh_id == "only"


@pytest.mark.pg
@pytest.mark.asyncio
async def test_expired_claim_without_heartbeat_returns_to_pool_same_day(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary_paused")
    session.add(Account(id=10, tg_username="primary_paused", resume_id="r0", is_enabled=True))
    session.add(Account(id=1, tg_username="a1", resume_id="r1", is_enabled=True))
    session.add(Account(id=2, tg_username="a2", resume_id="r2", is_enabled=True))
    session.add(AccountDailyState(account_id=10, date=datetime(2026, 1, 2).date(), daily_limit=10, done_count=0, pauses=[], status="paused", pause_until=None, manual_override=False))
    session.add(AccountDailyState(account_id=1, date=datetime(2026, 1, 2).date(), daily_limit=2, done_count=0, pauses=[], status="active"))
    session.add(AccountDailyState(account_id=2, date=datetime(2026, 1, 2).date(), daily_limit=2, done_count=0, pauses=[], status="active"))
    await session.flush()
    now = _utc(2026, 1, 2, 10, 0, 0)
    await _add_vacancy(session, "only", score=100, created_at=_utc(2026, 1, 2))
    await session.commit()

    got1 = await select_and_claim(session, account_id=1, now=now)
    assert got1 is not None

    # Simulate restart/no heartbeat: no heartbeat calls, just time passes.
    released = await release_expired_claims(session, now=_utc(2026, 1, 2, 10, 46, 0), commit=True)
    assert released == ["only"]

    lease = await session.get(VacancyLease, "only")
    assert lease is not None
    assert lease.claimed_by_account_id is None
    assert lease.claim_lease_until is None

    got2 = await select_and_claim(session, account_id=2, now=_utc(2026, 1, 2, 10, 46, 0))
    assert got2 is not None
    assert got2.hh_id == "only"


@pytest.mark.pg
@pytest.mark.asyncio
async def test_record_attempt_prevents_return_to_pool_as_free(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary_paused")
    session.add(Account(id=10, tg_username="primary_paused", resume_id="r0", is_enabled=True))
    session.add(Account(id=1, tg_username="a1", resume_id="r1", is_enabled=True))
    session.add(Account(id=2, tg_username="a2", resume_id="r2", is_enabled=True))
    session.add(AccountDailyState(account_id=10, date=datetime(2026, 1, 2).date(), daily_limit=10, done_count=0, pauses=[], status="paused", pause_until=None, manual_override=False))
    session.add(AccountDailyState(account_id=1, date=datetime(2026, 1, 2).date(), daily_limit=2, done_count=0, pauses=[], status="active"))
    session.add(AccountDailyState(account_id=2, date=datetime(2026, 1, 2).date(), daily_limit=2, done_count=0, pauses=[], status="active"))
    await session.flush()
    now = _utc(2026, 1, 2, 10, 0, 0)
    await _add_vacancy(session, "only", score=100, created_at=_utc(2026, 1, 2))
    await session.commit()

    got1 = await select_and_claim(session, account_id=1, now=now)
    assert got1 is not None

    # Actual attempt happened (click/response flow) -> record attempt.
    recorded = await record_attempt(session, hh_id="only", account_id=1, now=_utc(2026, 1, 2, 10, 5, 0), commit=True)
    assert recorded is True

    lease = await session.get(VacancyLease, "only")
    assert lease is not None
    assert lease.attempt_count == 1
    assert lease.last_attempt_account_id == 1
    assert lease.last_attempt_at == _utc(2026, 1, 2, 10, 5, 0)
    assert lease.claim_lease_until is None

    # Even after original lease window passes, vacancy is not "returned as free":
    # account 1 already attempted it; account 2 has no terminal AccountVacancy yet,
    # but lease attempt fact is recorded and there is no active claim.
    # Mark account 1 as having attempted in AccountVacancy to model real flow.
    session.add(AccountVacancy(account_id=1, hh_id="only", responded=True, response_status="failed", response_date=_utc(2026, 1, 2, 10, 5, 0)))
    await session.commit()

    got2 = await select_and_claim(session, account_id=1, now=_utc(2026, 1, 2, 10, 50, 0))
    assert got2 is None
    # Another account may still be eligible by account-vacancy rules (not attempted by them),
    # but this is not a "free return" of the same claim; claim was consumed by attempt.
    got_other = await select_and_claim(session, account_id=2, now=_utc(2026, 1, 2, 10, 50, 0))
    assert got_other is not None
    assert got_other.hh_id == "only"
