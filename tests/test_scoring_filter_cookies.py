# tests/test_scoring_filter_cookies.py
"""Прямые тесты скорера, фильтра заголовков и загрузчика cookies."""
import pytest

from app.hh_client.cookie_loader import (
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
