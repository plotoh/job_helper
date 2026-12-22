import json

import pytest

from scripts import check_selectors


class _FakeLocator:
    def __init__(self, count=0):
        self._count = count

    @property
    def first(self):
        return self

    async def count(self):
        return self._count

    async def get_attribute(self, name):
        return None

    def locator(self, selector):
        return self

    def nth(self, i):
        return self


class _FakePage:
    def __init__(self, *, present=None, title="hh.ru", html="<html></html>"):
        self.present = set(present or [])
        self._title = title
        self._html = html
        self.url = "https://hh.ru/search/vacancy?text=Python"
        self.forbidden_calls = []

    def _record_forbidden(self, name):
        self.forbidden_calls.append(name)
        raise AssertionError(f"Forbidden action called: {name}")

    def locator(self, selector):
        return _FakeLocator(1 if selector in self.present else 0)

    def get_by_text(self, text, exact=False):
        found = text.lower() in self._html.lower()
        return _FakeLocator(1 if found else 0)

    async def title(self):
        return self._title

    async def content(self):
        return self._html

    async def goto(self, *args, **kwargs):
        self._record_forbidden("goto")  # not used by run_checks_for_page

    async def click(self, *args, **kwargs):
        self._record_forbidden("click")

    async def fill(self, *args, **kwargs):
        self._record_forbidden("fill")

    async def type(self, *args, **kwargs):
        self._record_forbidden("type")

    async def press(self, *args, **kwargs):
        self._record_forbidden("press")

    async def evaluate(self, script, *args, **kwargs):
        if "data-qa" in script:
            return [{"qa": "vacancy-serp__vacancy", "tag": "div"}]
        return None

    async def wait_for_timeout(self, ms):
        return None


def test_build_summary_and_missing():
    results = [
        check_selectors.CheckResult("list", "list.card", "selector", True, "u", "t", subsystem="parsing"),
        check_selectors.CheckResult("list", "list.empty", "selector", False, "u", "t", subsystem="parsing"),
    ]
    summary = check_selectors._build_summary(results)
    assert summary["total_checks"] == 2
    assert summary["found"] == 1
    assert summary["missing"] == 1
    assert summary["by_state"]["list"] == {"found": 1, "missing": 1, "total": 2}
    assert summary["by_subsystem"]["parsing"] == {"found": 1, "missing": 1, "total": 2}
    missing = check_selectors._collect_missing(results)
    assert missing == [{"state": "list", "subsystem": "parsing", "selector_key": "list.empty", "url": "u", "kind": "selector"}]


def test_select_states_validation():
    assert check_selectors._select_states(None)
    assert check_selectors._select_states("list,detail") == ["list", "detail"]
    with pytest.raises(SystemExit):
        check_selectors._select_states("list,nope")


def test_sanitize_html_redacts_pii():
    html = """
    <html><body>
      <div>test@example.com +7 (999) 123-45-67</div>
      <input value="secret-token-value" />
      <textarea>Dear Иван Иванов</textarea>
      <script>var t='hhul=abcd1234abcd1234abcd1234abcd1234';</script>
      Cookie: hhtoken=verysecret
    </body></html>
    """
    safe = check_selectors._sanitize_html(html)
    assert "test@example.com" not in safe
    assert "+7 (999) 123-45-67" not in safe
    assert "secret-token-value" not in safe
    assert "Dear Иван Иванов" not in safe
    assert "verysecret" not in safe
    assert "[REDACTED_EMAIL]" in safe
    assert "[REDACTED_PHONE]" in safe
    assert "[REDACTED]" in safe


def test_run_checks_for_page_read_only_no_click_submit():
    page = _FakePage(
        present={'[data-qa="vacancy-serp__vacancy"]'},
        html='<html><body><div data-qa="vacancy-serp__vacancy">ok</div></body></html>',
    )

    async def _run():
        return await check_selectors.run_checks_for_page(
            page,
            "https://hh.ru/search/vacancy?text=Python",
            ["list", "empty"],
        )

    results = __import__("asyncio").run(_run())
    assert results
    assert page.forbidden_calls == []
    assert {r.selector_key for r in results} >= {"list.card", "list.empty_results"}
    card = next(r for r in results if r.selector_key == "list.card")
    assert card.found is True
    assert card.subsystem == "parsing"
    empty = next(r for r in results if r.selector_key == "list.empty_results")
    assert empty.found is False
    assert empty.subsystem == "parsing"
    # JSON-serializable report shape
    payload = {
        "summary": check_selectors._build_summary(results),
        "checks": [r.__dict__ for r in results],
    }
    json.dumps(payload, ensure_ascii=False)


def test_reset_breaker_requires_confirm_reset(monkeypatch):
    called = {}

    class _FakeRepo:
        async def reset_open(self, **kwargs):
            called["kwargs"] = kwargs
            return []

    class _FakeSessionCtx:
        async def __aenter__(self):
            return object()
        async def __aexit__(self, exc_type, exc, tb):
            return False

    monkeypatch.setattr("app.db.database.AsyncSessionLocal", lambda: _FakeSessionCtx())
    monkeypatch.setattr("app.db.repositories.selector_breaker_repo.SelectorBreakerRepository", lambda session: _FakeRepo())

    args = check_selectors.build_parser().parse_args([
        "--reset-breaker", "--subsystem", "parsing", "--all", "--note", "test", "--confirm-reset", "NO"
    ])
    rc = __import__("asyncio").run(check_selectors._handle_reset_breaker(args))
    assert rc == 2
    assert called == {}


def test_reset_breaker_delegates_with_audit(monkeypatch):
    called = {}

    class _Row:
        id = 42

    class _FakeRepo:
        async def reset_open(self, **kwargs):
            called["kwargs"] = kwargs
            return [_Row()]

    class _FakeSessionCtx:
        async def __aenter__(self):
            return object()
        async def __aexit__(self, exc_type, exc, tb):
            return False

    monkeypatch.setattr("app.db.database.AsyncSessionLocal", lambda: _FakeSessionCtx())
    monkeypatch.setattr("app.db.repositories.selector_breaker_repo.SelectorBreakerRepository", lambda session: _FakeRepo())

    args = check_selectors.build_parser().parse_args([
        "--reset-breaker",
        "--subsystem", "response",
        "--selector", "vacancy_response_submit_popup",
        "--note", "manual check after selector update",
        "--confirm-reset", "YES",
        "--by", "tester",
    ])
    rc = __import__("asyncio").run(check_selectors._handle_reset_breaker(args))
    assert rc == 0
    assert called["kwargs"] == {
        "subsystem": "response",
        "selector": "vacancy_response_submit_popup",
        "reset_by": "tester",
        "reset_note": "manual check after selector update",
    }
