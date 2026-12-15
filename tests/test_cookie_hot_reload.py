# tests/test_cookie_hot_reload.py
"""Модель cookies: основной файл, health-лог, hot-reload без рестарта."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.hh_client.browser_manager import BrowserManager
from app.hh_client.cookie_loader import (
    log_cookie_file_health,
    resolve_parsing_cookie_file,
)
from app.hh_client.cookie_watcher import CookieWatcher


def _settings(**overrides):
    base = dict(
        PARSING_COOKIES_FILE="",
        PRIMARY_ACCOUNT_USERNAME=None,
        TG_USERNAME="",
        COOKIES_DIR="cookies",
        COOKIE_EXPIRY_WARN_DAYS=14,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_resolve_primary_uses_tg_username_and_one_file():
    path = resolve_parsing_cookie_file(
        [],
        _settings(TG_USERNAME="@peyego1one"),
    )
    assert str(path).replace("\\", "/") == "cookies/peyego1one.txt"


def test_resolve_primary_prefers_explicit_primary_over_tg():
    path = resolve_parsing_cookie_file(
        [],
        _settings(PRIMARY_ACCOUNT_USERNAME="main", TG_USERNAME="other"),
    )
    assert str(path).replace("\\", "/") == "cookies/main.txt"


def test_resolve_primary_explicit_file_wins():
    path = resolve_parsing_cookie_file(
        [],
        _settings(PARSING_COOKIES_FILE="custom/cookies.txt"),
    )
    assert str(path).replace("\\", "/") == "custom/cookies.txt"


def test_resolve_primary_falls_back_to_first_enabled_account():
    accounts = [
        SimpleNamespace(tg_username="disabled", is_enabled=False),
        SimpleNamespace(tg_username="@first", is_enabled=True),
        SimpleNamespace(tg_username="second", is_enabled=True),
    ]
    path = resolve_parsing_cookie_file(accounts, _settings())
    assert str(path).replace("\\", "/") == "cookies/first.txt"


def test_resolve_primary_without_any_account_raises():
    with pytest.raises(RuntimeError, match="PRIMARY_ACCOUNT_USERNAME"):
        resolve_parsing_cookie_file([], _settings())


NETSCAPE = (
    "# Netscape HTTP Cookie File\n"
    ".hh.ru\tTRUE\t/\tFALSE\t{hhul_exp}\thhul\tvalue-hhul\n"
    ".hh.ru\tTRUE\t/\tTRUE\t{hhtoken_exp}\thhtoken\tvalue-token\n"
)


def _write_cookie_file(tmp_path, hhul_exp, hhtoken_exp=1893456000):
    path = tmp_path / "peyego1one.txt"
    path.write_text(
        NETSCAPE.format(hhul_exp=hhul_exp, hhtoken_exp=hhtoken_exp),
        encoding="utf-8",
    )
    return path


def _record_logger():
    log = Mock()
    log.info = Mock()
    log.warning = Mock()
    log.error = Mock()
    return log


def test_health_logs_future_expiry_as_info(tmp_path):
    from datetime import datetime, timezone

    path = _write_cookie_file(tmp_path, 1893456000)
    log = _record_logger()
    summary = log_cookie_file_health(
        path,
        "основной",
        log=log,
        now=datetime(2026, 12, 15, tzinfo=timezone.utc),
    )
    assert summary["cookies"] == 2
    assert summary["keys"]["hhul"]["expires"] == "2030-01-01"
    log.info.assert_called_once()
    log.warning.assert_not_called()
    log.error.assert_not_called()


def test_health_warns_when_key_cookie_expires_soon(tmp_path):
    from datetime import datetime, timezone

    now = datetime(2026, 12, 15, tzinfo=timezone.utc)
    soon = int(datetime(2026, 12, 20, tzinfo=timezone.utc).timestamp())
    path = _write_cookie_file(tmp_path, soon)
    log = _record_logger()
    log_cookie_file_health(path, log=log, now=now)
    log.warning.assert_called_once()
    assert "hhul истекает" in log.warning.call_args.args[3]


def test_health_errors_when_key_cookie_expired(tmp_path):
    from datetime import datetime, timezone

    now = datetime(2026, 12, 15, tzinfo=timezone.utc)
    past = int(datetime(2026, 12, 1, tzinfo=timezone.utc).timestamp())
    path = _write_cookie_file(tmp_path, past)
    log = _record_logger()
    log_cookie_file_health(path, log=log, now=now)
    log.error.assert_called_once()
    assert "просрочен" in log.error.call_args.args[3]


def test_health_missing_file_logs_error(tmp_path):
    log = _record_logger()
    summary = log_cookie_file_health(tmp_path / "absent.txt", log=log)
    assert summary["exists"] is False
    log.error.assert_called_once()


async def test_watcher_skips_unchanged_and_reloads_changed_file(tmp_path):
    path = _write_cookie_file(tmp_path, 1893456000)
    manager = Mock()
    manager.reload_cookies = AsyncMock()
    context = object()
    watcher = CookieWatcher(manager)
    watcher.register(path, "парсинг", lambda: context)

    assert await watcher.poll() == 0
    manager.reload_cookies.assert_not_awaited()

    _write_cookie_file(tmp_path, 1893556000)
    assert await watcher.poll() == 1
    manager.reload_cookies.assert_awaited_once()
    reloaded_context, cookies = manager.reload_cookies.await_args.args
    assert reloaded_context is context
    assert {c["name"] for c in cookies} == {"hhul", "hhtoken"}

    manager.reload_cookies.reset_mock()
    assert await watcher.poll() == 0
    manager.reload_cookies.assert_not_awaited()


async def test_watcher_keeps_old_cookies_when_file_missing_then_recovers(tmp_path):
    path = _write_cookie_file(tmp_path, 1893456000)
    manager = Mock()
    manager.reload_cookies = AsyncMock()
    watcher = CookieWatcher(manager)
    watcher.register(path, "аккаунт 1", lambda: object())

    path.unlink()
    assert await watcher.poll() == 0
    manager.reload_cookies.assert_not_awaited()

    _write_cookie_file(tmp_path, 1893556000)
    assert await watcher.poll() == 1
    manager.reload_cookies.assert_awaited_once()


async def test_watcher_retries_after_loader_error(tmp_path):
    path = _write_cookie_file(tmp_path, 1893456000)
    manager = Mock()
    manager.reload_cookies = AsyncMock()
    calls = {"n": 0}

    def loader(file_path):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("temporary read error")
        return [{"name": "hhul", "value": "ok"}]

    watcher = CookieWatcher(manager, loader=loader)
    watcher.register(path, "парсинг", lambda: object())
    _write_cookie_file(tmp_path, 1893556000)

    assert await watcher.poll() == 0
    manager.reload_cookies.assert_not_awaited()
    assert await watcher.poll() == 1
    manager.reload_cookies.assert_awaited_once()


async def test_browser_manager_reload_cookies_replaces_all():
    manager = BrowserManager()
    context = AsyncMock()
    cookies = [{"name": "hhul", "value": "new"}]

    await manager.reload_cookies(context, cookies)

    context.clear_cookies.assert_awaited_once()
    context.add_cookies.assert_awaited_once_with(cookies)


async def test_browser_manager_reload_cookies_can_clear_only():
    manager = BrowserManager()
    context = AsyncMock()

    await manager.reload_cookies(context, [])

    context.clear_cookies.assert_awaited_once()
    context.add_cookies.assert_not_awaited()
