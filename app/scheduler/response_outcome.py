# app/scheduler/response_outcome.py
"""Чистое отображение статуса отклика в побочные эффекты транзакции записи.

Выделено из AccountWorker._do_response, чтобы политику (квоты, used_count,
типы ошибок) можно было тестировать без Playwright и БД.
"""
from dataclasses import dataclass
from typing import Optional

from app.hh_client.error_types import ResponseErrorType
from app.hh_client.layout_drift import RESPONSE_LAYOUT_DRIFT_DEFAULT_DETAILS
from app.hh_client.response_status import (
    SUCCESS_STATUSES,
    ResponseStatus,
)


@dataclass(frozen=True)
class OutcomeEffects:
    increment_used: bool = False
    increment_done: bool = False
    error_type: Optional[str] = None
    error_text: Optional[str] = None
    deactivate_vacancy: bool = False


def outcome_effects(
    status_value: str,
    raw_status: Optional[str] = None,
    *,
    details: Optional[str] = None,
) -> OutcomeEffects:
    """Какие записи сделать в транзакции результата отклика.

    outcome_unknown: дневная квота расходуется (done_count++), но вакансия
    для других аккаунтов не закрывается (used_count не трогаем) — это
    осознанное решение, см. docs/OPS.md.

    unconfirmed: консервативно списываем дневной лимит (increment_done=True),
    но НЕ увеличиваем used_count, error_type="unconfirmed". Глобальная
    блокировка вакансии для всех аккаунтов до ручного разбора реализуется
    через mark_responded(status='unconfirmed') и NOT EXISTS по любому
    аккаунту с response_status='unconfirmed' в
    VacancyRepository.get_random_unresponded.

    layout_drift: не попытка аккаунта — не трогаем used_count и дневной
    лимит, пишем отдельную ошибку с error_type="layout_drift"; статус
    не терминальный, поэтому вакансия остаётся доступной в пуле.
    """
    if status_value in SUCCESS_STATUSES:
        return OutcomeEffects(increment_used=True, increment_done=True)

    if status_value == ResponseStatus.LAYOUT_DRIFT.value:
        return OutcomeEffects(
            error_type=ResponseErrorType.LAYOUT_DRIFT.value,
            error_text=details or RESPONSE_LAYOUT_DRIFT_DEFAULT_DETAILS,
        )

    if status_value == ResponseStatus.OUTCOME_UNKNOWN.value:
        return OutcomeEffects(
            increment_done=True,
            error_type=ResponseErrorType.OUTCOME_UNKNOWN.value,
            error_text="нет маркера успеха: результат отклика неизвестен",
        )

    if status_value == ResponseStatus.FAILED.value:
        if raw_status and raw_status != ResponseStatus.FAILED.value:
            return OutcomeEffects(
                error_type=ResponseErrorType.UNKNOWN_STATUS.value,
                error_text=f"unknown status: {raw_status!r}",
            )
        return OutcomeEffects(
            error_type=ResponseErrorType.RESPONSE_FAILED.value,
            error_text="response_failed",
        )

    if status_value == ResponseStatus.AUTH_REQUIRED.value:
        return OutcomeEffects(
            error_type=ResponseErrorType.AUTH_REQUIRED.value,
            error_text="auth_required: cookies expired",
        )

    if status_value == ResponseStatus.ARCHIVED.value:
        return OutcomeEffects(deactivate_vacancy=True)

    if status_value == ResponseStatus.UNCONFIRMED.value:
        return OutcomeEffects(
            increment_done=True,
            error_type=ResponseErrorType.UNCONFIRMED.value,
            error_text="unconfirmed: отклик не подтверждён, требуется ручной разбор",
        )

    return OutcomeEffects()
