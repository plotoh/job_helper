# app/hh_client/response_result.py
"""Результат попытки отклика: статус + контекст для политики воркера.

Раньше сервис возвращал только ResponseStatus: неизвестный статус терял
исходное значение, а исключение Playwright превращалось в терминальный
failed внутри сервиса — ветки retry в AccountWorker были недостижимы.
"""
from dataclasses import dataclass
from typing import Optional

from app.hh_client.response_status import ResponseStatus


@dataclass(frozen=True)
class ResponseResult:
    status: ResponseStatus
    # Исходная строка статуса, если сервис вернул значение вне enum
    # (status тогда FAILED, сюда попадает оригинал для диагностики).
    raw_status: Optional[str] = None
    # Тип ошибки для response_errors: канонические типы (network,
    # auth_required, layout_drift, response_failed, unconfirmed, exception)
    # и легаси (outcome_unknown, auth_unknown, unknown_status); старый 'auth'
    # не используется.
    error_type: Optional[str] = None
    details: str = ""
    # Transient = сбой исполнения (браузер/страница), а не терминальный исход:
    # воркер решает по MAX_RESPONSE_ATTEMPTS, повторять ли (pending) или failed.
    transient: bool = False
    # Путь к PNG из debug-дампа, если он был сделан на этой попытке.
    screenshot: Optional[str] = None
    # ???? ?????????? debug-????? (html/png/qa.json), ???? ??? ?????????.
    artifacts: list[str] | None = None

    @property
    def status_value(self) -> str:
        return self.status.value
