from datetime import datetime

import pytest
from sqlalchemy import select, text

from app.db.models import Account, AccountDailyState, AccountVacancy, Vacancy, VacancyLease
from app.vacancy_claim import select_and_claim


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
    # lower score
    await _add_vacancy(session, "1", score=10, created_at=_utc(2026, 1, 2, 9, 0, 0))
    # higher score but older
    await _add_vacancy(session, "2", score=20, created_at=_utc(2025, 12, 25, 9, 0, 0))
    # same score as 1 but fresher
    await _add_vacancy(session, "3", score=10, created_at=_utc(2026, 1, 2, 9, 30, 0))
    await session.commit()

    got = await select_and_claim(session, account_id=1, now=now)
    assert got is not None
    # score 20 wins over 10 despite older freshness
    assert got.hh_id == "2"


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
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary")
    await _seed_base(session)
    # primary has only 1 remaining slot, so slice protects only top-1; secondary can take y.
    st = (await session.execute(select(AccountDailyState).where(AccountDailyState.account_id == 1, AccountDailyState.date == datetime(2026, 1, 2).date()))).scalar_one()
    st.daily_limit = 1
    await session.flush()

    now = _utc(2026, 1, 2, 10, 0, 0)
    await _add_vacancy(session, "x", score=100, created_at=_utc(2026, 1, 2))
    await _add_vacancy(session, "y", score=90, created_at=_utc(2026, 1, 2))
    await session.commit()

    import asyncio

    from sqlalchemy.ext.asyncio import async_sessionmaker

    maker = async_sessionmaker(session.bind, expire_on_commit=False)

    async def claim(aid):
        async with maker() as s:
            v = await select_and_claim(s, account_id=aid, now=now)
            return v.hh_id if v else None

    r1, r2 = await asyncio.gather(claim(1), claim(2))
    assert r1 is not None
    assert r2 is not None
    assert r1 != r2
    assert {r1, r2} == {"x", "y"}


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

    # restore and mark one vacancy as already attempted by account 2
    st.done_count = 0
    await session.commit()
    session.add(AccountVacancy(account_id=2, hh_id="r1", responded=True, response_status="failed", response_date=_utc(2026,1,2)))
    await session.commit()
    got = await select_and_claim(session, account_id=2, now=now)
    assert got is not None
    assert got.hh_id == "r2"
