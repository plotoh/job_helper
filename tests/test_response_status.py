# tests/test_response_status.py
"""Статусы отклика и их совместимость со строковыми значениями в БД."""
import pytest

from app.hh_client.response_status import (
    PENDING_STATUS,
    SUCCESS_STATUSES,
    TERMINAL_STATUSES,
    ResponseStatus,
)


def test_status_compares_with_plain_strings():
    assert ResponseStatus.SUCCESS == "success"
    assert ResponseStatus.AUTH_REQUIRED == "auth_required"
    assert str(ResponseStatus.FAILED) == "failed"


def test_status_can_be_created_from_db_value():
    assert ResponseStatus("test_required") is ResponseStatus.TEST_REQUIRED
    assert ResponseStatus("other_country_skipped") is ResponseStatus.OTHER_COUNTRY


def test_unknown_status_is_rejected():
    with pytest.raises(ValueError):
        ResponseStatus("definitely_not_a_status")


def test_terminal_statuses_cover_every_status():
    # Терминальные статусы — уже не весь enum: pending, auth_required и
    # layout_drift не закрывают вакансию для аккаунта.
    assert TERMINAL_STATUSES == {
        status.value for status in ResponseStatus
    } - {
        ResponseStatus.AUTH_REQUIRED.value,
        ResponseStatus.LAYOUT_DRIFT.value,
    }
    assert PENDING_STATUS not in TERMINAL_STATUSES
    assert ResponseStatus.AUTH_REQUIRED.value not in TERMINAL_STATUSES
    assert ResponseStatus.LAYOUT_DRIFT.value not in TERMINAL_STATUSES


def test_success_statuses_are_subset_of_terminal():
    assert SUCCESS_STATUSES <= TERMINAL_STATUSES
    assert ResponseStatus.OUTCOME_UNKNOWN.value not in SUCCESS_STATUSES
    assert ResponseStatus.FAILED.value not in SUCCESS_STATUSES
