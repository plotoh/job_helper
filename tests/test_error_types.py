# tests/test_error_types.py
"""Канонический enum error_type и легаси-значения зафиксированы."""
from app.hh_client.error_types import (
    CANONICAL_ERROR_TYPES,
    LEGACY_ERROR_TYPES,
    ResponseErrorType,
)


def test_canonical_and_legacy_error_types_are_fixed():
    assert CANONICAL_ERROR_TYPES == {
        "network",
        "auth_required",
        "layout_drift",
        "response_failed",
        "unconfirmed",
        "exception",
    }
    assert LEGACY_ERROR_TYPES == {
        "outcome_unknown",
        "auth_unknown",
        "unknown_status",
    }
    assert {t.value for t in ResponseErrorType} == (
        CANONICAL_ERROR_TYPES | LEGACY_ERROR_TYPES
    )


def test_error_type_compares_with_plain_strings():
    assert ResponseErrorType.AUTH_REQUIRED == "auth_required"
    assert ResponseErrorType.AUTH_REQUIRED.value == "auth_required"
    assert str(ResponseErrorType.EXCEPTION) == "exception"
