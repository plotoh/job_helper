from datetime import date, datetime

import pytest
from sqlalchemy import select

from app.db.models import Account, AccountDailyState, AccountVacancy, Vacancy, VacancyLease
from app.manual_review import apply_manual_returned
from app.scheduler.response_outcome import outcome_effects
from app.vacancy_claim import (
    apply_confirmed_success,
    apply_failure_cooldown,
    failure_cooldown_until,
    record_attempt,
    select_and_claim,
)


def _utc(y, m, d, hh=12, mm=0, ss=0):
    return datetime(y, m, d, hh, mm, ss)


async def _seed(session):
    session.add(Account(id=1, tg_username="primary", resume_id="r1", is_enabled=True))
    session.add(Account(id=2, tg_username="secondary", resume_id="r2", is_enabled=True))
    session.add(AccountDailyState(account_id=1, date=datetime(2026, 1, 2).date(), daily_limit=10, done_count=0, pauses=[], status="active"))
    session.add(AccountDailyState(account_id=2, date=datetime(2026, 1, 2).date(), daily_limit=10, done_count=0, pauses=[], status="active"))
    await session.flush()


async def _vac(session, hh_id="v1", *, score=10, created_at=None, used_count=0, is_actual=True):
    session.add(Vacancy(
        hh_id=hh_id,
        title=f"V{hh_id}",
        url=f"https://hh.ru/vacancy/{hh_id}",
        score=score,
        is_actual=is_actual,
        used_count=used_count,
        created_at=created_at or _utc(2026, 1, 2, 9, 0, 0),
    ))
    await session.flush()
    session.add(VacancyLease(hh_id=hh_id, allocation_bucket="unassigned"))
    await session.flush()


@pytest.mark.pg
@pytest.mark.asyncio
async def test_success_cooldown_72h_blocks_then_allows(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary")
    monkeypatch.setattr("app.vacancy_claim.settings.MAX_USES_PER_VACANCY", 3)
    monkeypatch.setattr("app.vacancy_claim.settings.SUCCESS_FOLLOWUP_COOLDOWN_HOURS", 72)
    await _seed(session)
    await _vac(session, "v1")
    await session.commit()
    session.expire_all()

    now = _utc(2026, 1, 2, 10, 0, 0)
    got = await select_and_claim(session, account_id=1, now=now)
    assert got is not None
    await record_attempt(session, hh_id="v1", account_id=1, now=now, commit=False)
    await apply_confirmed_success(session, hh_id="v1", now=now, commit=True)
    session.expire_all()

    lease = await session.get(VacancyLease, "v1")
    vac = await session.get(Vacancy, "v1")
    assert lease is not None and vac is not None
    assert lease.confirmed_success_count == 1
    assert vac.used_count == 1  # legacy mirror
    assert lease.next_attempt_at == _utc(2026, 1, 5, 10, 0, 0)

    # before 72h - blocked globally
    await session.commit()
    session.add(AccountDailyState(account_id=1, date=date(2026, 1, 5), done_count=0, daily_limit=100, pauses=[], status="active"))
    await session.commit()
    from sqlalchemy.ext.asyncio import async_sessionmaker
    maker = async_sessionmaker(session.bind, expire_on_commit=False)
    async with maker() as s_blocked:
        blocked = await select_and_claim(s_blocked, account_id=1, now=_utc(2026, 1, 5, 9, 59, 59))
        assert blocked is None

    # after 72h - available again (cooldown elapsed)
    async with maker() as s2:
        allowed = await select_and_claim(s2, account_id=1, now=_utc(2026, 1, 5, 10, 0, 1))
        assert allowed is not None
        assert allowed.hh_id == "v1"


@pytest.mark.pg
@pytest.mark.asyncio
async def test_failed_cooldown_24h_and_same_msk_day(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary")
    monkeypatch.setattr("app.vacancy_claim.settings.MAX_USES_PER_VACANCY", 3)
    monkeypatch.setattr("app.vacancy_claim.settings.ACCOUNT_VACANCY_COOLDOWN_HOURS", 24)
    await _seed(session)
    await _vac(session, "v1")
    await session.commit()
    session.expire_all()

    # Failure at 23:30 MSK (20:30 UTC) => 24h would be next day 23:30 MSK, but same-day ban already passed;
    # use 10:00 UTC (13:00 MSK) so 24h later is next day 13:00 MSK but end-of-day ban keeps until end of same MSK day.
    now = _utc(2026, 1, 2, 10, 0, 0)  # 13:00 MSK
    got = await select_and_claim(session, account_id=1, now=now)
    assert got is not None
    await record_attempt(session, hh_id="v1", account_id=1, now=now, commit=False)
    await apply_failure_cooldown(session, hh_id="v1", now=now, commit=False)
    # mark account1 as terminal failed so it can't re-take
    session.add(AccountVacancy(account_id=1, hh_id="v1", responded=True, response_status="failed", response_date=now, cooldown_until=failure_cooldown_until(now)))
    await session.commit()
    session.expire_all()

    lease = await session.get(VacancyLease, "v1")
    assert lease is not None
    # 24h from 10:00 UTC is 2026-01-03 10:00 UTC; end of MSK day for 13:00 MSK is 20:59:59.999999 UTC same day
    # max(24h later, end of MSK day) = 2026-01-03 10:00:00 UTC
    assert lease.next_attempt_at == _utc(2026, 1, 3, 10, 0, 0)

    # same MSK day / before cooldown - blocked
    session.add(AccountDailyState(account_id=2, date=date(2026, 1, 3), done_count=0, daily_limit=100, pauses=[], status="active"))
    await session.commit()
    from sqlalchemy.ext.asyncio import async_sessionmaker
    maker = async_sessionmaker(session.bind, expire_on_commit=False)
    async with maker() as s_blocked:
        blocked = await select_and_claim(s_blocked, account_id=2, now=_utc(2026, 1, 2, 20, 59, 59))
        assert blocked is None

    # after cooldown - allowed for another account (acc1 already terminal for this vacancy)
    async with maker() as s2:
        allowed = await select_and_claim(s2, account_id=2, now=_utc(2026, 1, 3, 10, 0, 1))
        assert allowed is not None
        assert allowed.hh_id == "v1"


@pytest.mark.pg
@pytest.mark.asyncio
async def test_failure_cooldown_uses_24h_when_later_than_end_of_msk_day(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.ACCOUNT_VACANCY_COOLDOWN_HOURS", 24)
    await _seed(session)
    await _vac(session, "v1")
    await session.commit()
    session.expire_all()

    # 22:30 UTC = 01:30 MSK next calendar day (2026-01-03). 24h later = 2026-01-03 22:30 UTC,
    # but end of that MSK day (2026-01-03) is 2026-01-03 20:59:59.999999 UTC, so 24h wins.
    # Pick a case where end-of-day wins: 02:00 UTC = 05:00 MSK same day.
    # 24h later = 2026-01-03 02:00 UTC, end of MSK day 2026-01-02 = 2026-01-02 20:59:59.999999 UTC => 24h wins.
    # Case where end-of-day wins: 20:00 UTC = 23:00 MSK same day.
    # 24h later = 2026-01-03 20:00 UTC, end of MSK day 2026-01-02 = 2026-01-02 20:59:59.999999 UTC => 24h wins.
    # For end-of-day to win need 24h < end_of_msk_day (impossible since end of day is < 24h away only late at night; 24h is always next day).
    # Therefore rule is max(now+24h, end_of_msk_day) and for this case 24h dominates; still bans same MSK day.
    now = _utc(2026, 1, 2, 20, 0, 0)  # 23:00 MSK
    until = failure_cooldown_until(now)
    assert until == _utc(2026, 1, 3, 20, 0, 0)
    await apply_failure_cooldown(session, hh_id="v1", now=now, commit=True)
    lease = await session.get(VacancyLease, "v1")
    assert lease is not None
    assert lease.next_attempt_at == _utc(2026, 1, 3, 20, 0, 0)


@pytest.mark.pg
@pytest.mark.asyncio
async def test_max_uses_3_closes_vacancy_and_blocks_selection(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary")
    monkeypatch.setattr("app.vacancy_claim.settings.MAX_USES_PER_VACANCY", 3)
    monkeypatch.setattr("app.vacancy_claim.settings.SUCCESS_FOLLOWUP_COOLDOWN_HOURS", 0)
    await _seed(session)
    # add third account
    session.add(Account(id=3, tg_username="a3", resume_id="r3", is_enabled=True))
    session.add(AccountDailyState(account_id=3, date=datetime(2026, 1, 2).date(), daily_limit=10, done_count=0, pauses=[], status="active"))
    await _vac(session, "v1")
    await session.commit()
    session.expire_all()

    for acc_id, minute in [(1, 0), (2, 10), (3, 20)]:
        got = await select_and_claim(session, account_id=acc_id, now=_utc(2026, 1, 2, 10, minute, 0))
        assert got is not None
        await record_attempt(session, hh_id="v1", account_id=acc_id, now=_utc(2026, 1, 2, 10, minute, 1), commit=False)
        await apply_confirmed_success(session, hh_id="v1", now=_utc(2026, 1, 2, 10, minute, 1), commit=False)
        session.add(AccountVacancy(account_id=acc_id, hh_id="v1", responded=True, response_status="success", response_date=_utc(2026, 1, 2, 10, minute, 1)))
        await session.commit()
    session.expire_all()

    lease = await session.get(VacancyLease, "v1")
    vac = await session.get(Vacancy, "v1")
    assert lease is not None and vac is not None
    assert lease.confirmed_success_count == 3
    assert vac.used_count == 3  # legacy mirror synced
    assert vac.is_actual is False

    # closed permanently
    got = await select_and_claim(session, account_id=1, now=_utc(2026, 1, 10, 10, 0, 0))
    assert got is None


@pytest.mark.pg
@pytest.mark.asyncio
async def test_non_attempt_statuses_do_not_trigger_cooldown_or_counters(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary")
    monkeypatch.setattr("app.vacancy_claim.settings.MAX_USES_PER_VACANCY", 3)
    await _seed(session)
    await _vac(session, "v1")
    await session.commit()
    session.expire_all()

    for status in ["layout_drift", "auth_required", "test_required", "other_country_skipped", "vacancy_archived"]:
        effects = outcome_effects(status)
        assert effects.increment_used is False
        assert effects.increment_done is False

    lease = await session.get(VacancyLease, "v1")
    vac = await session.get(Vacancy, "v1")
    assert lease is not None and vac is not None
    assert lease.attempt_count == 0
    assert lease.confirmed_success_count == 0
    assert vac.used_count == 0
    assert lease.next_attempt_at is None


@pytest.mark.pg
@pytest.mark.asyncio
async def test_manual_returned_sets_cooldown_from_decision_and_blocks_same_day(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary")
    monkeypatch.setattr("app.vacancy_claim.settings.MAX_USES_PER_VACANCY", 3)
    await _seed(session)
    await _vac(session, "v1")
    await session.commit()
    session.expire_all()

    # simulate unconfirmed record
    session.add(AccountVacancy(account_id=1, hh_id="v1", responded=False, response_status="unconfirmed", response_date=_utc(2026, 1, 1, 10, 0, 0)))
    await session.commit()
    session.expire_all()
    # create response_error row directly
    from app.db.models import ResponseError
    err = ResponseError(account_id=1, vacancy_id="v1", error_type="unconfirmed", error_text="x", created_at=_utc(2026, 1, 1, 10, 0, 0))
    session.add(err)
    await session.commit()
    session.expire_all()
    await session.refresh(err)

    now = _utc(2026, 1, 2, 10, 0, 0)  # decision moment
    res = await apply_manual_returned(session, error_id=err.id, now_utc=now)
    assert res.ok is True
    session.expire_all()

    lease = await session.get(VacancyLease, "v1")
    assert lease is not None
    assert lease.next_attempt_at == _utc(2026, 1, 3, 10, 0, 0)

    session.add(AccountDailyState(account_id=1, date=date(2026, 1, 3), done_count=0, daily_limit=100, pauses=[], status="active"))
    await session.commit()
    from sqlalchemy.ext.asyncio import async_sessionmaker
    maker = async_sessionmaker(session.bind, expire_on_commit=False)
    async with maker() as s_blocked:
        blocked = await select_and_claim(s_blocked, account_id=1, now=_utc(2026, 1, 2, 20, 0, 0))
        assert blocked is None
    async with maker() as s2:
        allowed = await select_and_claim(s2, account_id=1, now=_utc(2026, 1, 3, 10, 0, 1))
        assert allowed is not None


@pytest.mark.pg
@pytest.mark.asyncio
async def test_one_account_one_attempt_and_unconfirmed_blocks_all(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary")
    monkeypatch.setattr("app.vacancy_claim.settings.MAX_USES_PER_VACANCY", 3)
    await _seed(session)
    await _vac(session, "v1")
    await _vac(session, "v2")
    await session.commit()
    session.expire_all()

    # one account one attempt
    session.add(AccountVacancy(account_id=1, hh_id="v1", responded=True, response_status="failed", response_date=_utc(2026,1,2,9,0,0)))
    await session.commit()
    session.expire_all()
    got = await select_and_claim(session, account_id=1, now=_utc(2026,1,2,10,0,0))
    assert got is not None
    assert got.hh_id == "v2"  # v1 already attempted by same account

    # unconfirmed blocks all accounts (fresh vacancy)
    await _vac(session, "v3")
    session.add(AccountVacancy(account_id=2, hh_id="v3", responded=False, response_status="unconfirmed", response_date=_utc(2026,1,2,10,0,0)))
    await session.commit()
    session.expire_all()
    blocked1 = await select_and_claim(session, account_id=1, now=_utc(2026,1,2,12,0,0))
    blocked2 = await select_and_claim(session, account_id=2, now=_utc(2026,1,2,12,0,0))
    assert blocked1 is None or blocked1.hh_id != "v3"
    assert blocked2 is None or blocked2.hh_id != "v3"
    # v3 specifically must remain unselectable while unconfirmed
    from app.vacancy_claim import _eligible_vacancy_ids_stmt
    c1 = list((await session.execute(_eligible_vacancy_ids_stmt(account_id=1, now_utc=_utc(2026,1,2,12,0,0)))).scalars().all())
    c2 = list((await session.execute(_eligible_vacancy_ids_stmt(account_id=2, now_utc=_utc(2026,1,2,12,0,0)))).scalars().all())
    assert "v3" not in c1
    assert "v3" not in c2

@pytest.mark.pg
@pytest.mark.asyncio
async def test_already_responded_sets_failure_cooldown_and_blocks_same_day(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary")
    monkeypatch.setattr("app.vacancy_claim.settings.MAX_USES_PER_VACANCY", 3)
    monkeypatch.setattr("app.vacancy_claim.settings.ACCOUNT_VACANCY_COOLDOWN_HOURS", 24)
    await _seed(session)
    await _vac(session, "v1")
    await session.commit()
    session.expire_all()

    now = _utc(2026, 1, 2, 10, 0, 0)
    await record_attempt(session, hh_id="v1", account_id=1, now=now, commit=False)
    await apply_failure_cooldown(session, hh_id="v1", now=now, commit=True)
    session.expire_all()

    blocked = await select_and_claim(session, account_id=2, now=_utc(2026, 1, 2, 20, 59, 59))
    assert blocked is None

    session.add(AccountDailyState(account_id=2, date=date(2026, 1, 3), done_count=0, daily_limit=100, pauses=[], status="active"))
    await session.commit()
    from sqlalchemy.ext.asyncio import async_sessionmaker
    maker = async_sessionmaker(session.bind, expire_on_commit=False)
    async with maker() as s2:
        allowed = await select_and_claim(s2, account_id=2, now=_utc(2026, 1, 3, 10, 0, 1))
        assert allowed is not None
        assert allowed.hh_id == "v1"


@pytest.mark.pg
@pytest.mark.asyncio
async def test_manual_review_flag_blocks_selection_for_all_accounts(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.PRIMARY_ACCOUNT_USERNAME", "primary")
    monkeypatch.setattr("app.vacancy_claim.settings.MAX_USES_PER_VACANCY", 3)
    await _seed(session)
    await _vac(session, "v1")
    await session.commit()
    session.expire_all()

    lease = await session.get(VacancyLease, "v1")
    assert lease is not None
    lease.manual_review = True
    lease.manual_review_reason = "unconfirmed"
    await session.commit()
    session.expire_all()

    from app.vacancy_claim import _eligible_vacancy_ids_stmt
    c1 = list((await session.execute(_eligible_vacancy_ids_stmt(account_id=1, now_utc=_utc(2026,1,2,12,0,0)))).scalars().all())
    c2 = list((await session.execute(_eligible_vacancy_ids_stmt(account_id=2, now_utc=_utc(2026,1,2,12,0,0)))).scalars().all())
    assert "v1" not in c1
    assert "v1" not in c2

@pytest.mark.pg
@pytest.mark.asyncio
async def test_apply_confirmed_success_without_lease_row_creates_lease_and_syncs_used_count(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.MAX_USES_PER_VACANCY", 3)
    monkeypatch.setattr("app.vacancy_claim.settings.SUCCESS_FOLLOWUP_COOLDOWN_HOURS", 72)
    session.add(Account(id=1, tg_username="primary", resume_id="r1", is_enabled=True))
    session.add(Vacancy(
        hh_id="v1",
        title="V1",
        url="https://hh.ru/vacancy/v1",
        score=10,
        is_actual=True,
        used_count=0,
        created_at=_utc(2026, 1, 2, 9, 0, 0),
    ))
    await session.commit()
    session.expire_all()

    now = _utc(2026, 1, 2, 10, 0, 0)
    applied = await apply_confirmed_success(session, hh_id="v1", now=now, commit=True)
    assert applied is True
    session.expire_all()

    lease = await session.get(VacancyLease, "v1")
    vac = await session.get(Vacancy, "v1")
    assert lease is not None
    assert vac is not None
    assert lease.confirmed_success_count == 1
    assert lease.next_attempt_at == _utc(2026, 1, 5, 10, 0, 0)
    assert vac.used_count == 1
    assert vac.is_actual is True


@pytest.mark.pg
@pytest.mark.asyncio
async def test_apply_confirmed_success_without_lease_row_preserves_legacy_used_count(session, monkeypatch):
    monkeypatch.setattr("app.vacancy_claim.settings.MAX_USES_PER_VACANCY", 3)
    monkeypatch.setattr("app.vacancy_claim.settings.SUCCESS_FOLLOWUP_COOLDOWN_HOURS", 72)
    session.add(Vacancy(
        hh_id="v1",
        title="V1",
        url="https://hh.ru/vacancy/v1",
        score=10,
        is_actual=True,
        used_count=2,  # legacy fallback increments happened before lease row existed
        created_at=_utc(2026, 1, 2, 9, 0, 0),
    ))
    await session.commit()
    session.expire_all()

    now = _utc(2026, 1, 2, 10, 0, 0)
    applied = await apply_confirmed_success(session, hh_id="v1", now=now, commit=True)
    assert applied is True
    session.expire_all()

    lease = await session.get(VacancyLease, "v1")
    vac = await session.get(Vacancy, "v1")
    assert lease is not None
    assert vac is not None
    assert lease.confirmed_success_count == 3
    assert vac.used_count == 3
    assert vac.is_actual is False  # reached MAX_USES_PER_VACANCY
    assert lease.next_attempt_at == _utc(2026, 1, 5, 10, 0, 0)


@pytest.mark.pg
@pytest.mark.asyncio
async def test_ensure_account_vacancy_cooldown_creates_missing_av_row(session):
    from app.vacancy_claim import ensure_account_vacancy_cooldown

    session.add(Account(id=1, tg_username="primary", resume_id="r1", is_enabled=True))
    session.add(Vacancy(hh_id="v1", title="V1", url="https://hh.ru/vacancy/v1", score=1, is_actual=True, used_count=0, created_at=_utc(2026, 1, 2, 9, 0, 0)))
    await session.commit()
    session.expire_all()

    now = _utc(2026, 1, 2, 10, 0, 0)
    until = _utc(2026, 1, 3, 10, 0, 0)
    await ensure_account_vacancy_cooldown(session, account_id=1, hh_id="v1", now=now, cooldown_until=until, commit=True)
    session.expire_all()

    av = (await session.execute(select(AccountVacancy).where(AccountVacancy.account_id == 1, AccountVacancy.hh_id == "v1"))).scalar_one()
    assert av.cooldown_until == until

    # existing row: updates cooldown, does not create duplicate
    later = _utc(2026, 1, 4, 10, 0, 0)
    await ensure_account_vacancy_cooldown(session, account_id=1, hh_id="v1", now=now, cooldown_until=later, commit=True)
    session.expire_all()
    rows = (await session.execute(select(AccountVacancy).where(AccountVacancy.account_id == 1, AccountVacancy.hh_id == "v1"))).scalars().all()
    assert len(rows) == 1
    assert rows[0].cooldown_until == later

