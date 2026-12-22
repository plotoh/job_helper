# app/hh_client/response_status.py
"""Единый набор статусов отклика на вакансию.

`str`-наследование сохранено намеренно: статусы пишутся в
`account_vacancy.response_status` и сравниваются со строками в SQL.
"""
from enum import Enum


class ResponseStatus(str, Enum):
    SUCCESS = "success"
    WO_SOPROVOD = "wo_soprovod"
    TEST_REQUIRED = "test_required"
    ALREADY_RESPONDED = "already_responded"
    OTHER_COUNTRY = "other_country_skipped"
    ARCHIVED = "vacancy_archived"
    AUTH_REQUIRED = "auth_required"
    # Дрейф вёрстки в пайплайне отклика: не попытка аккаунта, лимит не
    # списывается, вакансия остаётся в пуле.
    LAYOUT_DRIFT = "layout_drift"
    FAILED = "failed"
    # Отклик отправлен, но маркер успеха не найден и явной ошибки нет.
    # Вакансия не должна предлагаться повторно, но и успехом это не считается.
    OUTCOME_UNKNOWN = "outcome_unknown"
    # Неподтверждённый отклик: после клика нет маркера успеха/ошибки,
    # терминален для аккаунта, глобальная блокировка вакансии для всех,
    # консервативно списывает дневной лимит, записывается в response_errors.
    UNCONFIRMED = "unconfirmed"

    def __str__(self) -> str:  # чтобы f-строки давали "success", а не "ResponseStatus.SUCCESS"
        return self.value


# Терминальные статусы: вакансия больше не предлагается этому аккаунту.
# auth_required сюда не входит: по issue #5 это пауза аккаунта, а вакансия
# остаётся в пуле (и для этого аккаунта после возобновления, и для других).
# layout_drift сюда не входит: это не попытка, вакансия возвращается в пул.
TERMINAL_STATUSES = frozenset({
    ResponseStatus.SUCCESS.value,
    ResponseStatus.WO_SOPROVOD.value,
    ResponseStatus.TEST_REQUIRED.value,
    ResponseStatus.ALREADY_RESPONDED.value,
    ResponseStatus.OTHER_COUNTRY.value,
    ResponseStatus.ARCHIVED.value,
    ResponseStatus.FAILED.value,
    ResponseStatus.OUTCOME_UNKNOWN.value,
    ResponseStatus.UNCONFIRMED.value,
})

# Статусы, которые считаются состоявшимся откликом (идут в статистику).
SUCCESS_STATUSES = frozenset({
    ResponseStatus.SUCCESS.value,
    ResponseStatus.WO_SOPROVOD.value,
})

# Исходы, которые не являются попыткой аккаунта (GLOSSARY «Попытка отклика»).
NON_ATTEMPT_STATUSES = frozenset({
    ResponseStatus.AUTH_REQUIRED.value,
    ResponseStatus.LAYOUT_DRIFT.value,
    ResponseStatus.TEST_REQUIRED.value,
    ResponseStatus.OTHER_COUNTRY.value,
    ResponseStatus.ARCHIVED.value,
})

# «В полёте»: отклик начат, но результат ещё не записан.
PENDING_STATUS = "pending"
