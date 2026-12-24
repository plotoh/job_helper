from datetime import datetime

from app.hh_client.response_status import ResponseStatus
from scripts.test_respond import simulate_normal_outcome, simulate_transient_outcome


class _R:
    def __init__(self, *, status, raw_status=None, error_type=None, details="", transient=False, artifacts=None, screenshot=None):
        self.status = status
        self.raw_status = raw_status
        self.error_type = error_type
        self.details = details
        self.transient = transient
        self.artifacts = artifacts
        self.screenshot = screenshot


def test_simulate_transient_exception_does_not_use_normal_attempt_path():
    now = datetime(2026, 1, 2, 10, 0, 0)
    plan = simulate_transient_outcome(
        account_id=1,
        hh_id="123",
        result=_R(status=ResponseStatus.FAILED, raw_status="exception", error_type="exception", details="boom", transient=True),
        now_utc=now,
        previous_error_count=0,
        source="exception",
    )
    assert plan["branch"] == "transient_exception"
    assert plan["transient"] is True
    assert plan["is_attempt_fact_status"] is False
    assert plan["outcome_effects"] is None
    assert plan["transient_decision"]["retry_status"] == "pending"
    assert plan["transient_decision"]["retry_status_is_attempt_fact"] is False
    assert any("release_claim" in x for x in plan["worker_would_do"])
    assert not any("apply_confirmed_success" in x for x in plan["worker_would_do"])


def test_simulate_transient_exhausted_non_auth_unknown_becomes_failed_attempt_fact():
    now = datetime(2026, 1, 2, 10, 0, 0)
    plan = simulate_transient_outcome(
        account_id=1,
        hh_id="123",
        result=_R(status=ResponseStatus.FAILED, raw_status="network_error", error_type="network_error", details="timeout", transient=True),
        now_utc=now,
        previous_error_count=2,  # MAX_RESPONSE_ATTEMPTS default is 3 => attempts_after_this=3 exhausted
        source="result.transient",
    )
    assert plan["transient_decision"]["exhausted"] is True
    assert plan["transient_decision"]["retry_status"] == "failed"
    assert plan["transient_decision"]["retry_status_is_attempt_fact"] is True
    assert any("record_attempt()" in x for x in plan["worker_would_do"])


def test_simulate_normal_outcome_reports_success_branch():
    now = datetime(2026, 1, 2, 10, 0, 0)
    plan = simulate_normal_outcome(
        account_id=1,
        hh_id="123",
        result=_R(status=ResponseStatus.SUCCESS, raw_status="success", details="ok", transient=False),
        now_utc=now,
    )
    assert plan["branch"] == "normal_outcome"
    assert plan["is_attempt_fact_status"] is True
    assert plan["outcome_effects"]["increment_used"] is True
    assert plan["outcome_effects"]["increment_done"] is True
    assert any("apply_confirmed_success" in x for x in plan["worker_would_do"])
    assert any("increment AccountDailyState.done_count" in x for x in plan["worker_would_do"])
