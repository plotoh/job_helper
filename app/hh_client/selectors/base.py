# app/hh_client/selectors/base.py
"""Базовые типы и помощники для декларативного реестра селекторов hh.ru."""
from typing import TypeAlias

Selector: TypeAlias = str
SelectorList: TypeAlias = list[Selector]


def text_pattern_selector(pattern: str) -> str:
    """Playwright-селектор видимого текста по регулярному выражению."""
    return f"text=/{pattern}/i"
