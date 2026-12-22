from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from app.db.models import Account, AccountVacancy, ResponseError, Vacancy
from app.db.repositories.vacancy_repo import VacancyRepository
from app.manual_review import (
    apply_manual_closed,
    apply_manual_returned,
    apply_manual_sent,
    get_protected_unconfirmed_artifact_paths,
)
from app.utils.log_retention import prune_logs


def _utc(y, m, d, hh=12, mm=0, ss=0):
    return datetime(y, m, d, hh, mm, ss)


async def _seed_unconfirmed(session, *, hh_id="123", account_id=1, error_id=None):
    session.add(Account(id=account_id, tg_username=f"u{account_id}", resume_id="r1"))
    session.add(Vacancy(hh_id=hh_id, title="T", url=f"https://hh.ru/vacancy/{hh_id}"))
    await session.flush()
    session.add(
        AccountVacancy(
            account_id=account_id,
            hh_id=hh_id,
            responded=False,
            response_status="unconfirmed",
            response_date=_utc(2026, 1, 1),
        )
    )
    err = ResponseError(
        account_id=account_id,
        vacancy_id=hh_id,
        error_text="unconfirmed",
        error_type="unconfirmed",
        artifacts_json=["logs/debug/old.html"],
    )
    session.add(err)
    await session.commit()
    await session.refresh(err)
    return err


@pytest.mark.pg
@pytest.mark.asyncio
async def test_unconfirmed_blocks_vacancy_for_all_accounts(session):
    session.add(Account(id=1, tg_username="u1", resume_id="r1"))
    session.add(Account(id=2, tg_username="u2", resume_id="r2"))
    session.add(Vacancy(hh_id="123", title="T", url="https://hh.ru/vacancy/123"))
    await session.flush()
    session.add(
        AccountVacancy(
            account_id=1,
            hh_id="123",
            responded=False,
            response_status="unconfirmed",
            response_date=_utc(2026, 1, 1),
        )
    )
    session.add(ResponseError(account_id=1, vacancy_id="123", error_text="x", error_type="unconfirmed"))
    await session.commit()

    repo = VacancyRepository(session)
    got = await repo.get_random_unresponded(
        account_id=2,
        include_junior=False,
        include_senior=False,
        skip_test_required_by_others=False,
    )
    assert got is None


@pytest.mark.asyncio
async def test_manual_sent_confirms_success_and_cooldown(session):
    err = await _seed_unconfirmed(session)
    now = _utc(2026, 1, 2, 10, 0, 0)

    result = await apply_manual_sent(session, error_id=err.id, now_utc=now)
    assert result.ok is True

    av = (await session.execute(select(AccountVacancy).where(AccountVacancy.hh_id == "123"))).scalar_one()
    vac = (await session.execute(select(Vacancy).where(Vacancy.hh_id == "123"))).scalar_one()
    err2 = (await session.execute(select(ResponseError).where(ResponseError.id == err.id))).scalar_one()

    assert av.responded is True
    assert av.response_status == "success"
    assert av.manual_confirmed is True
    assert av.cooldown_until == now + timedelta(hours=72)
    assert vac.used_count == 1
    assert err2.resolved_at == now
    assert err2.resolution == "manual_sent"


@pytest.mark.asyncio
async def test_manual_returned_returns_queue_with_24h_and_msk_day_ban(session):
    err = await _seed_unconfirmed(session)
    # 2026-01-02 20:00:00 UTC = 2026-01-02 23:00:00 MSK, same MSK day ends later than +24h? +24h is 2026-01-03 20:00:00 UTC.
    now = _utc(2026, 1, 2, 20, 0, 0)

    result = await apply_manual_returned(session, error_id=err.id, now_utc=now)
    assert result.ok is True

    av = (await session.execute(select(AccountVacancy).where(AccountVacancy.hh_id == "123"))).scalar_one()
    vac = (await session.execute(select(Vacancy).where(Vacancy.hh_id == "123"))).scalar_one()
    err2 = (await session.execute(select(ResponseError).where(ResponseError.id == err.id))).scalar_one()

    assert av.responded is False
    assert av.response_status == "manual_returned"
    assert av.manual_confirmed is False
    assert av.cooldown_until >= now + timedelta(hours=24)
    # same MSK day as decision (2026-01-02 MSK) must be prohibited; cooldown_until must be >= end of that MSK day in UTC
    assert av.cooldown_until >= datetime(2026, 1, 2, 20, 59, 59, 999999)
    assert vac.used_count == 0
    assert err2.resolved_at == now
    assert err2.resolution == "manual_returned"

    # status is no longer unconfirmed (global block removed), cooldown controls availability
    assert av.response_status != "unconfirmed"


@pytest.mark.asyncio
async def test_manual_closed_deactivates_vacancy(session):
    err = await _seed_unconfirmed(session)
    now = _utc(2026, 1, 2, 10, 0, 0)

    result = await apply_manual_closed(session, error_id=err.id, now_utc=now)
    assert result.ok is True

    vac = (await session.execute(select(Vacancy).where(Vacancy.hh_id == "123"))).scalar_one()
    err2 = (await session.execute(select(ResponseError).where(ResponseError.id == err.id))).scalar_one()
    assert vac.is_actual is False
    assert err2.resolution == "manual_closed"
    assert err2.resolved_at == now


def test_prune_logs_keeps_unconfirmed_artifacts_until_resolved_plus_7_days(tmp_path):
    logs = tmp_path / "logs"
    debug = logs / "debug"
    debug.mkdir(parents=True)
    old = debug / "20260101_unconfirmed.html"
    old.write_text("<html>sanitized</html>", encoding="utf-8")
    past = (datetime.now().timestamp() - 10 * 86400)
    os_utime = __import__("os").utime
    os_utime(old, (past, past))

    # unresolved -> protected
    result = prune_logs(logs_dir=logs, max_age_days=1, max_total_bytes=1024**3, protected_paths={str(old)})
    assert old.exists()
    assert result["removed"] == 0

    # not protected -> removed
    result2 = prune_logs(logs_dir=logs, max_age_days=1, max_total_bytes=1024**3, protected_paths=set())
    assert not old.exists()
    assert result2["removed"] == 1


@pytest.mark.asyncio
async def test_get_protected_unconfirmed_artifact_paths(session):
    now = _utc(2026, 1, 10, 0, 0, 0)
    session.add(Account(id=1, tg_username="u1", resume_id="r1"))
    session.add(Vacancy(hh_id="1", title="T1", url="u1"))
    session.add(Vacancy(hh_id="2", title="T2", url="u2"))
    session.add(Vacancy(hh_id="3", title="T3", url="u3"))
    await session.flush()
    # unresolved - protected
    session.add(ResponseError(account_id=1, vacancy_id="1", error_text="x", error_type="unconfirmed", artifacts_json=["a.png"], resolved_at=None))
    # resolved recently - protected
    session.add(ResponseError(account_id=1, vacancy_id="2", error_text="x", error_type="unconfirmed", artifacts_json=["b.png"], resolved_at=_utc(2026, 1, 5, 0, 0, 0)))
    # resolved long ago - not protected
    session.add(ResponseError(account_id=1, vacancy_id="3", error_text="x", error_type="unconfirmed", artifacts_json=["c.png"], resolved_at=_utc(2026, 1, 1, 0, 0, 0)))
    await session.commit()

    protected = await get_protected_unconfirmed_artifact_paths(session, now_utc=now)
    assert "a.png" in protected
    assert "b.png" in protected
    assert "c.png" not in protected


@pytest.mark.pg
@pytest.mark.asyncio
async def test_manual_returned_cooldown_blocks_then_allows_selection(session):
    err = await _seed_unconfirmed(session)
    from app.utils.time_utils import utc_now_naive
    now = utc_now_naive()
    result = await apply_manual_returned(session, error_id=err.id, now_utc=now)
    assert result.ok is True

    repo = VacancyRepository(session)
    got = await repo.get_random_unresponded(
        account_id=1, include_junior=False, include_senior=False, skip_test_required_by_others=False
    )
    assert got is None

    av = (await session.execute(select(AccountVacancy).where(AccountVacancy.hh_id == "123"))).scalar_one()
    av.cooldown_until = now - timedelta(hours=1)
    await session.commit()
    got2 = await repo.get_random_unresponded(
        account_id=1, include_junior=False, include_senior=False, skip_test_required_by_others=False
    )
    assert got2 is not None
    assert got2.hh_id == "123"
