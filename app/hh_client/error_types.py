# app/hh_client/error_types.py
"""Единый перечень error_type для ResponseError и ParsingLog.

Канонические типы — новые записи; легаси-типы остаются в старых строках БД
и не мигрируются (кроме отдельной миграции старого 'auth' → 'auth_required').

network зарезервирован в enum, но в рамках #5 сетевые сбои Playwright не
выделяются в отдельный тип: транзиентные сбои исполнения пишутся как
exception (см. docs/OPS.md). layout_drift пишется в ParsingLog (парсинг)
и в response_errors (отклик) отдельно от failed/outcome_unknown.
"""
from enum import Enum


class ResponseErrorType(str, Enum):
    NETWORK = "network"
    AUTH_REQUIRED = "auth_required"
    LAYOUT_DRIFT = "layout_drift"
    RESPONSE_FAILED = "response_failed"
    UNCONFIRMED = "unconfirmed"
    EXCEPTION = "exception"

    # Легаси: встречаются только в старых записях, не производятся новым кодом.
    OUTCOME_UNKNOWN = "outcome_unknown"
    AUTH_UNKNOWN = "auth_unknown"
    UNKNOWN_STATUS = "unknown_status"

    def __str__(self) -> str:  # f-строки дают значение, а не ResponseErrorType.X
        return self.value


CANONICAL_ERROR_TYPES = frozenset({
    ResponseErrorType.NETWORK.value,
    ResponseErrorType.AUTH_REQUIRED.value,
    ResponseErrorType.LAYOUT_DRIFT.value,
    ResponseErrorType.RESPONSE_FAILED.value,
    ResponseErrorType.UNCONFIRMED.value,
    ResponseErrorType.EXCEPTION.value,
})

LEGACY_ERROR_TYPES = frozenset({
    ResponseErrorType.OUTCOME_UNKNOWN.value,
    ResponseErrorType.AUTH_UNKNOWN.value,
    ResponseErrorType.UNKNOWN_STATUS.value,
})
