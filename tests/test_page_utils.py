# tests/test_page_utils.py
"""Тесты общих Playwright-примитивов: видимость, клики, polling, debug dump."""
import asyncio
import json
import time
from pathlib import Path
from unittest.mock import AsyncMock

from app.hh_client import page_utils


class _Item:
    def __init__(self, visible: bool, text: str = ""):
        self.visible = visible
        self.text = text

    async def is_visible(self):
        return self.visible

    async def text_content(self):
        return self.text


class _Locator:
    def __init__(self, items):
        self.items = list(items)

    async def count(self):
        return len(self.items)

    @property
    def first(self):
        return self.items[0]

    def nth(self, i):
        return self.items[i]


async def test_first_visible_skips_hidden_matches():
    locator = _Locator([_Item(False), _Item(True, "ok"), _Item(True, "later")])

    found = await page_utils.first_visible(locator)

    assert found is locator.items[1]


async def test_first_visible_returns_none_when_all_hidden():
    locator = _Locator([_Item(False), _Item(False)])

    assert await page_utils.first_visible(locator) is None


async def test_poll_until_returns_first_truthy_result():
    calls = 0

    async def check():
        nonlocal calls
        calls += 1
        return "done" if calls == 3 else None

    result = await page_utils.poll_until(check, timeout=1.0, interval=0.01)

    assert result == "done"
    assert calls == 3


async def test_poll_until_is_bounded_even_if_sleep_is_mocked(monkeypatch):
    calls = 0

    async def check():
        nonlocal calls
        calls += 1
        return None

    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    result = await page_utils.poll_until(check, timeout=1.0, interval=0.25)

    assert result is None
    assert calls == 5


class _ClickLocator:
    def __init__(self, click_error=None, eval_error=None, dispatch_error=None):
        self.click_error = click_error
        self.eval_error = eval_error
        self.dispatch_error = dispatch_error
        self.calls = []

    async def click(self, **kwargs):
        self.calls.append(("click", kwargs))
        if self.click_error:
            raise self.click_error

    async def evaluate(self, script):
        self.calls.append(("evaluate", script))
        if self.eval_error:
            raise self.eval_error

    async def dispatch_event(self, event):
        self.calls.append(("dispatch_event", event))
        if self.dispatch_error:
            raise self.dispatch_error


async def test_safe_click_normal_success():
    locator = _ClickLocator()

    assert await page_utils.safe_click(locator, "button") is True
    assert locator.calls[0][0] == "click"
    assert "force" not in locator.calls[0][1]


async def test_safe_click_uses_js_click_when_overlay_intercepts():
    locator = _ClickLocator(
        click_error=RuntimeError(
            "element intercepts pointer events; retrying click action"
        )
    )

    assert await page_utils.safe_click(locator, "button") is True
    assert [c[0] for c in locator.calls] == ["click", "evaluate"]
    assert locator.calls[1][1] == "(el) => el.click()"


async def test_safe_click_fails_fast_on_dead_page():
    locator = _ClickLocator(click_error=RuntimeError("Target closed"))

    assert await page_utils.safe_click(locator, "button") is False
    assert [c[0] for c in locator.calls] == ["click"]


async def test_safe_click_bounds_js_strategy_timeout(monkeypatch):
    class _SlowEvalLocator(_ClickLocator):
        async def evaluate(self, script):
            self.calls.append(("evaluate", script))
            await asyncio.sleep(10)

    locator = _SlowEvalLocator(
        click_error=RuntimeError("element intercepts pointer events")
    )
    monkeypatch.setattr(page_utils, "JS_ACTION_TIMEOUT_SECONDS", 0.05)

    started = time.monotonic()
    assert await page_utils.safe_click(locator, "button") is True
    elapsed = time.monotonic() - started

    assert [c[0] for c in locator.calls] == ["click", "evaluate", "dispatch_event"]
    assert elapsed < 1.0


async def test_dump_page_debug_saves_html_screenshot_and_qa_inventory(
    mocker, tmp_path, monkeypatch
):
    monkeypatch.setattr(page_utils.settings, "LOGS_DIR", str(tmp_path))

    class _FakePage:
        url = "https://hh.ru/vacancy/1"

        async def screenshot(self, path, full_page, timeout):
            Path(path).write_bytes(b"png")

        async def content(self):
            return "<html><body>ok</body></html>"

        async def evaluate(self, script):
            return [{"qa": "vacancy-title", "tag": "h1", "text": "Python"}]

    page = _FakePage()
    screenshot = await page_utils.dump_page_debug(page, "unit")

    assert screenshot is not None and Path(screenshot).exists()
    files = list((tmp_path / "debug").iterdir())
    assert any(f.suffix == ".html" for f in files)
    qa_files = [f for f in files if f.name.endswith(".qa.json")]
    assert len(qa_files) == 1
    payload = json.loads(qa_files[0].read_text(encoding="utf-8"))
    assert payload["url"] == "https://hh.ru/vacancy/1"
    assert payload["visible_data_qa"][0]["qa"] == "vacancy-title"


async def test_dump_page_debug_saves_navigator_profile(mocker, tmp_path, monkeypatch):
    monkeypatch.setattr(page_utils.settings, "LOGS_DIR", str(tmp_path))
    navigator = {
        "userAgent": "Mozilla/5.0 Test",
        "platform": "Win32",
        "languages": ["ru-RU", "ru"],
    }

    class _FakePage:
        url = "https://hh.ru/vacancy/1"

        async def screenshot(self, path, full_page, timeout):
            Path(path).write_bytes(b"png")

        async def content(self):
            return "<html></html>"

        async def evaluate(self, script):
            if "navigator.userAgent" in script:
                return navigator
            return []

    page = _FakePage()
    await page_utils.dump_page_debug(page, "profile", screenshot=False)

    qa_file = next((tmp_path / "debug").glob("*.qa.json"))
    payload = json.loads(qa_file.read_text(encoding="utf-8"))
    assert payload["navigator"] == navigator
