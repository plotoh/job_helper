# app/hh_client/layout_drift.py
"""Класс сбоя «дрейф вёрстки» и проверка необязательных полей детальной."""
from typing import Iterable, List

from app.hh_client.error_types import ResponseErrorType

LAYOUT_DRIFT_ERROR_TYPE = ResponseErrorType.LAYOUT_DRIFT.value
RESPONSE_LAYOUT_DRIFT_DEFAULT_DETAILS = (
    "дрейф вёрстки в отклике: селектор не найден"
)

# Необязательные поля детальной страницы: их отсутствие не ломает парсинг,
# но учитывается отдельным счётчиком и warning-логом по каждому полю.
OPTIONAL_DETAIL_FIELDS: tuple[str, ...] = (
    "salary",
    "experience",
    "work_format",
    "skills",
    "description",
)


class LayoutDriftError(RuntimeError):
    """Вёрстка hh.ru изменилась: обязательный элемент/состояние не найден.

    `selector` — ожидаемый селектор из реестра, `reason` — что именно не
    распознано. Используется парсерами и планировщиком для `ParsingLog`.
    """

    error_type = LAYOUT_DRIFT_ERROR_TYPE

    def __init__(self, selector: str, reason: str):
        self.selector = selector
        self.reason = reason
        super().__init__(
            f"дрейф вёрстки: {reason} "
            f"[error_type={LAYOUT_DRIFT_ERROR_TYPE}, selector={selector}]"
        )


def missing_optional_fields(
    details: dict[str, object],
    fields: Iterable[str] = OPTIONAL_DETAIL_FIELDS,
) -> List[str]:
    """Список отсутствующих необязательных полей в собранных `details`."""
    return [field for field in fields if not details.get(field)]
