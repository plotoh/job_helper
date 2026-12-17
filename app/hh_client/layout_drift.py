# app/hh_client/layout_drift.py
"""Отдельный класс сбоя `layout_drift` и счётчики необязательных полей."""
from collections import Counter
from typing import Dict, Iterable, List

LAYOUT_DRIFT_ERROR_TYPE = "layout_drift"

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
        super().__init__(f"{LAYOUT_DRIFT_ERROR_TYPE}: {reason} [selector={selector}]")


def missing_optional_fields(
    details: Dict[str, object],
    fields: Iterable[str] = OPTIONAL_DETAIL_FIELDS,
) -> List[str]:
    """Список отсутствующих необязательных полей в собранных `details`."""
    missing: List[str] = []
    for field in fields:
        value = details.get(field)
        if field == "skills":
            is_missing = not value
        else:
            is_missing = value is None or value == ""
        if is_missing:
            missing.append(field)
    return missing


class OptionalFieldCounter:
    """Счётчик отсутствующих необязательных полей (по одному на поле)."""

    def __init__(self) -> None:
        self._counts: Counter[str] = Counter()

    def record(self, field: str) -> int:
        self._counts[field] += 1
        return self._counts[field]

    def snapshot(self) -> Dict[str, int]:
        return dict(self._counts)
