# tests/test_scoring_filter_cookies.py
"""Прямые тесты скорера, фильтра заголовков и загрузчика cookies."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.hh_client.cookie_loader import (
    check_cookies_unique,
    load_cookies_from_netscape,
    load_cookies_full,
)
from app.hh_client.vacancy_filter import VacancyFilter
from app.scoring.scorer import VacancyScorer

# --- VacancyFilter.categorize ---

@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Python Developer", "regular"),
        ("Junior Python Developer", "junior"),
        ("Senior Python Developer", "senior"),
        ("Java Developer", "reject"),
        ("QA Python Engineer", "reject"),
        ("Стажёр Python разработчик", "junior"),
        ("Ведущий Python backend разработчик", "senior"),
    ],
)
def test_categorize(title, expected):
    assert VacancyFilter().categorize(title) == expected


# --- VacancyScorer.compute ---

def test_scorer_python_remote_with_experience():
    score = VacancyScorer().compute(
        {
            "title": "Python Developer",
            "experience": (3, 5),
            "work_format": "remote",
        }
    )
    # python 30 + developer 10 + опыт 10 + remote 3
    assert score == 53


def test_scorer_negative_keywords_clamped_to_zero():
    score = VacancyScorer().compute({"title": "QA Analyst", "experience": None})
    assert score == 0


def test_scorer_experience_out_of_range_no_bonus():
    score = VacancyScorer().compute(
        {"title": "Python", "experience": (10, 12), "work_format": ""}
    )
    assert score == 30


def test_scorer_empty_title():
    assert VacancyScorer().compute({"title": ""}) == 0


# --- cookie_loader ---

NETSCAPE = (
    "# Netscape HTTP Cookie File\n"
    ".hh.ru\tTRUE\t/\tFALSE\t1893456000\thhtoken\tabc123\n"
    ".hh.ru\tTRUE\t/\tTRUE\t1893456000\thhul\txyz789\n"
    "# comment line\n"
    "badline-without-tabs\n"
)


def test_load_cookies_full(tmp_path):
    path = tmp_path / "cookies.txt"
    path.write_text(NETSCAPE, encoding="utf-8")

    cookies = load_cookies_full(str(path))

    assert len(cookies) == 2
    by_name = {c["name"]: c for c in cookies}
    assert by_name["hhtoken"]["value"] == "abc123"
    assert by_name["hhtoken"]["domain"] == ".hh.ru"
    assert by_name["hhtoken"]["secure"] is False
    assert by_name["hhul"]["secure"] is True
    assert all(c["sameSite"] == "Lax" for c in cookies)


def test_load_cookies_from_netscape(tmp_path):
    path = tmp_path / "cookies.txt"
    path.write_text(NETSCAPE, encoding="utf-8")

    assert load_cookies_from_netscape(str(path)) == {
        "hhtoken": "abc123",
        "hhul": "xyz789",
    }


def test_load_cookies_missing_file_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_cookies_full(str(tmp_path / "absent.txt"))


# --- check_cookies_unique ---

def _write_hhul(tmp_path, name: str, hhul: str) -> None:
    (tmp_path / f"{name}.txt").write_text(
        f".hh.ru\tTRUE\t/\tFALSE\t0\thhul\t{hhul}\n", encoding="utf-8"
    )


def _two_accounts():
    return [
        SimpleNamespace(id=1, tg_username="a"),
        SimpleNamespace(id=2, tg_username="b"),
    ]


def test_duplicate_cookies_warn_by_default(tmp_path):
    _write_hhul(tmp_path, "a", "same-hhul")
    _write_hhul(tmp_path, "b", "same-hhul")
    log = Mock()

    check_cookies_unique(_two_accounts(), tmp_path, log=log, policy="warn")

    messages = [str(call) for call in log.warning.call_args_list]
    assert any("КРИТИЧНО" in message for message in messages)


def test_duplicate_cookies_fail_policy_raises(tmp_path):
    _write_hhul(tmp_path, "a", "same-hhul")
    _write_hhul(tmp_path, "b", "same-hhul")

    with pytest.raises(ValueError, match="Одинаковые cookies"):
        check_cookies_unique(
            _two_accounts(), tmp_path, log=Mock(), policy="fail"
        )


def test_unique_cookies_do_not_warn(tmp_path):
    _write_hhul(tmp_path, "a", "hhul-a")
    _write_hhul(tmp_path, "b", "hhul-b")
    log = Mock()

    check_cookies_unique(_two_accounts(), tmp_path, log=log, policy="fail")

    assert not any(
        "КРИТИЧНО" in str(call) for call in log.warning.call_args_list
    )
