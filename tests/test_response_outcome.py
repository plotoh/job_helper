# tests/test_response_outcome.py
"""Чистая политика исходов отклика: квоты, used_count, типы ошибок."""
import pytest

from app.hh_client.response_status import SUCCESS_STATUSES, ResponseStatus
from app.scheduler.response_outcome import outcome_effects


@pytest.mark.parametrize("status", sorted(SUCCESS_STATUSES))
def test_success_increments_used_and_done(status):
    effects = outcome_effects(status)
    assert effects.increment_used is True
    assert effects.increment_done is True
    assert effects.error_type is None


def test_outcome_unknown_spends_quota_but_not_used_count():
    effects = outcome_effects(ResponseStatus.OUTCOME_UNKNOWN.value)
    assert effects.increment_done is True
    assert effects.increment_used is False
    assert effects.error_type == "outcome_unknown"


def test_failed():
    effects = outcome_effects(ResponseStatus.FAILED.value)
    assert effects.error_type == "response_failed"
    assert effects.increment_done is False
    assert effects.increment_used is False


def test_unknown_raw_status():
    effects = outcome_effects(
        ResponseStatus.FAILED.value, raw_status="some_future_status"
    )
    assert effects.error_type == "unknown_status"
    assert "some_future_status" in effects.error_text


def test_auth_required():
    effects = outcome_effects(ResponseStatus.AUTH_REQUIRED.value)
    assert effects.error_type == "auth_required"
    assert effects.increment_done is False


def test_archived_deactivates_vacancy():
    effects = outcome_effects(ResponseStatus.ARCHIVED.value)
    assert effects.deactivate_vacancy is True
    assert effects.error_type is None


@pytest.mark.parametrize(
    "status",
    [
        ResponseStatus.TEST_REQUIRED.value,
        ResponseStatus.ALREADY_RESPONDED.value,
        ResponseStatus.OTHER_COUNTRY.value,
    ],
)
def test_other_terminal_statuses_have_no_side_effects(status):
    effects = outcome_effects(status)
    assert effects.increment_used is False
    assert effects.increment_done is False
    assert effects.error_type is None
    assert effects.deactivate_vacancy is False


def test_unconfirmed_spends_quota_not_used_count():
    effects = outcome_effects(ResponseStatus.UNCONFIRMED.value)
    assert effects.increment_done is True
    assert effects.increment_used is False
    assert effects.error_type == "unconfirmed"


def test_wo_soprovod_is_confirmed_success_status():
    assert ResponseStatus.WO_SOPROVOD.value in SUCCESS_STATUSES
    assert ResponseStatus.WO_SOPROVOD.value != ResponseStatus.SUCCESS.value
    effects = outcome_effects(ResponseStatus.WO_SOPROVOD.value)
    assert effects.increment_done is True
    assert effects.increment_used is True
    assert effects.error_type is None


def test_layout_drift_is_not_attempt_and_keeps_quota():
    effects = outcome_effects(
        ResponseStatus.LAYOUT_DRIFT.value, details="кнопка отклика не найдена"
    )
    assert effects.increment_done is False
    assert effects.increment_used is False
    assert effects.deactivate_vacancy is False
    assert effects.error_type == "layout_drift"
    assert "кнопка отклика не найдена" in (effects.error_text or "")
