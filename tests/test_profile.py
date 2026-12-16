# tests/test_profile.py
"""Тесты замороженного отпечатка persistent-профилей (фаза D)."""
import json
from types import SimpleNamespace

from app.hh_client.browser_manager import BrowserManager
from app.hh_client.profile import (
    ProfileFingerprint,
    build_init_script,
    generate_profile_fingerprint,
    load_profile_metadata,
    resolve_fingerprint,
    safe_profile_key,
    save_profile_metadata,
)
from app.scheduler.worker import Worker


def test_fingerprint_is_frozen_for_same_seed_and_version():
    first = generate_profile_fingerprint("account:1", "145.0.7632.6")
    second = generate_profile_fingerprint("account:1", "145.0.7632.6")

    assert first == second
    assert first.version == "v1:145.0.7632.6"
    assert "Chrome/145.0.0.0" in first.user_agent
    assert 'v="145"' in first.sec_ch_ua
    assert "Google Chrome" in first.sec_ch_ua
    assert first.platform == "Win32"
    assert first.locale == "ru-RU"
    assert first.timezone == "Europe/Moscow"
    assert first.fonts
    assert first.webgl_renderer.startswith("ANGLE")


def test_fingerprint_refreezes_on_browser_version_change():
    old, refrozen = resolve_fingerprint(
        "account:1", "145.0.7632.6", stored_version=None,
        stored_fingerprint=None,
    )
    assert refrozen is True

    kept, refrozen = resolve_fingerprint(
        "account:1", "145.0.7632.6", old.version, old.to_dict()
    )
    assert refrozen is False
    assert kept == old

    fresh, refrozen = resolve_fingerprint(
        "account:1", "146.0.1.0", old.version, old.to_dict()
    )
    assert refrozen is True
    assert fresh.version == "v1:146.0.1.0"
    assert "Chrome/146.0.0.0" in fresh.user_agent
    assert fresh.sec_ch_ua != old.sec_ch_ua

    repaired, refrozen = resolve_fingerprint(
        "account:1", "145.0.7632.6", old.version, {"broken": True}
    )
    assert refrozen is True
    assert isinstance(repaired, ProfileFingerprint)


def test_init_script_contains_frozen_navigator_and_webgl():
    fp = generate_profile_fingerprint("account:1", "145.0.7632.6")
    script = build_init_script(fp)

    assert "navigator" in script
    assert "webdriver" in script
    assert "userAgentData" in script
    assert "getHighEntropyValues" in script
    assert fp.webgl_vendor in script
    assert fp.webgl_renderer in script
    assert fp.platform in script


def test_safe_profile_key_blocks_path_traversal():
    assert safe_profile_key("account-1") == "account-1"
    key = safe_profile_key("../evil/profile")
    assert "/" not in key
    assert "\\" not in key
    assert ".." not in key
    assert key != safe_profile_key("..evil/profile")


def test_profile_metadata_roundtrip(tmp_path):
    fp = generate_profile_fingerprint("account:1", "145.0.7632.6")
    save_profile_metadata(tmp_path, fp)

    version, data = load_profile_metadata(tmp_path)
    assert version == fp.version
    assert ProfileFingerprint.from_dict(data) == fp


async def test_browser_manager_persistent_profile_uses_frozen_fingerprint(
    mocker, tmp_path
):
    mocker.patch(
        "app.hh_client.browser_manager.settings.PROFILES_DIR", str(tmp_path)
    )
    manager = BrowserManager()
    manager.browser = mocker.Mock(version="145.0.7632.6")
    context = mocker.MagicMock()
    context.add_init_script = mocker.AsyncMock()
    context.add_cookies = mocker.AsyncMock()
    manager.playwright = mocker.Mock()
    launch = mocker.AsyncMock(return_value=context)
    manager.playwright.chromium.launch_persistent_context = launch

    result = await manager.create_context(
        proxy={},
        profile_key="account-1",
        seed="account:1",
    )

    assert result is context
    assert launch.await_args.args[0] == str(tmp_path / "account-1")
    options = launch.await_args.kwargs
    assert "Chrome/145.0.0.0" in options["user_agent"]
    assert options["timezone_id"] == "Europe/Moscow"
    assert options["locale"] == "ru-RU"
    assert options["extra_http_headers"]["sec-ch-ua"]
    assert options["extra_http_headers"]["sec-ch-ua-platform"] == '"Windows"'
    context.add_init_script.assert_awaited_once()

    metadata = json.loads(
        (tmp_path / "account-1" / "hh_profile.json").read_text(encoding="utf-8")
    )
    assert metadata["version"] == "v1:145.0.7632.6"

    manager.browser = mocker.Mock(version="146.0.1.0")
    fp, refrozen = manager.resolve_profile_fingerprint(
        "account-1", seed="account:1"
    )
    assert refrozen is True
    assert fp.version == "v1:146.0.1.0"


class _FakeSession:
    def __init__(self, mock):
        self.mock = mock

    async def __aenter__(self):
        return self.mock

    async def __aexit__(self, *exc_info):
        return False


async def test_worker_persists_refrozen_account_profile(mocker):
    worker = Worker()
    fp = generate_profile_fingerprint("account:1", "146.0.1.0")
    browser_manager = mocker.Mock()
    browser_manager.resolve_profile_fingerprint.return_value = (fp, True)
    worker.browser_manager = browser_manager

    repo = mocker.AsyncMock()
    mocker.patch(
        "app.scheduler.worker.AccountRepository", return_value=repo
    )
    session = mocker.AsyncMock()
    mocker.patch(
        "app.scheduler.worker.AsyncSessionLocal",
        side_effect=lambda: _FakeSession(session),
    )
    account = SimpleNamespace(
        id=1,
        profile_version="v1:145.0.7632.6",
        profile_fingerprint={"old": True},
    )

    result = await worker._prepare_account_profile(account)

    assert result == fp
    browser_manager.resolve_profile_fingerprint.assert_called_once_with(
        "account-1",
        seed="account:1",
        stored_version="v1:145.0.7632.6",
        stored_fingerprint={"old": True},
    )
    repo.update_profile.assert_awaited_once_with(1, fp.version, fp.to_dict())
    assert account.profile_version == fp.version
    assert account.profile_fingerprint == fp.to_dict()
