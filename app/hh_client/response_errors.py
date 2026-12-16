# app/hh_client/response_errors.py
"""Исключения и классификация ошибок сценария отклика hh.ru."""
from app.hh_client.response_status import ResponseStatus
from app.hh_client.selectors.response import (
    ALREADY_RESPONDED_ERROR_CODES,
    TEST_ERROR_CODES,
)


class TransientResponseError(Exception):
    """Сбой исполнения отклика (Playwright/страница), а не терминальный исход.

    Поднимается из _respond_to_vacancy вместо ResponseStatus.FAILED, чтобы
    воркер мог применить политику повторов (pending до MAX_RESPONSE_ATTEMPTS).
    """


class AuthUndeterminedError(TransientResponseError):
    """Ни формы логина, ни маркеров профиля — авторизацию определить нельзя.

    Транзиентный сбой с отдельным error_type: воркер повторяет его один раз,
    а после серии таких событий останавливает аккаунт на ручную проверку
    cookies (иначе отклики уходили бы «в никуда» и становились
    неподтверждёнными).
    """


# Терминальный признак только один: локатор не найден (селектор устарел или
# элемента нет в DOM). Всё остальное — таймауты, target closed, net::ERR,
# strict mode violation — транзиентно: после повтора/перезагрузки страница
# может успеть отрисоваться, а повтор ограничен MAX_RESPONSE_ATTEMPTS.
_TERMINAL_ERROR_MARKERS = (
    "resolved to 0 elements",
    "no element",
    "locator not found",
)


def is_permanent_response_error(error: BaseException) -> bool:
    """True — локатор не найден, повтор не поможет."""
    text = str(error).lower()
    return any(marker in text for marker in _TERMINAL_ERROR_MARKERS)


def status_from_error_code(code: str | None) -> ResponseStatus | None:
    """Сопоставить код ошибки hh.ru терминальному статусу отклика."""
    if not code:
        return None
    normalized = code.strip().lower()
    if normalized in TEST_ERROR_CODES:
        return ResponseStatus.TEST_REQUIRED
    if normalized in ALREADY_RESPONDED_ERROR_CODES:
        return ResponseStatus.ALREADY_RESPONDED
    return ResponseStatus.FAILED
