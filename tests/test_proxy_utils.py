# tests/test_proxy_utils.py
"""Ветки build_proxy_dict: None / явно без прокси / сервер с кредами."""
from types import SimpleNamespace

from app.utils.proxy_utils import build_proxy_dict, normalize_proxy_server


def _account(server, username=None, password=None):
    return SimpleNamespace(
        proxy_server=server,
        proxy_username=username,
        proxy_password=password,
    )


def test_proxy_none_means_use_global_setting():
    assert build_proxy_dict(_account(None)) is None


def test_empty_server_means_explicitly_no_proxy():
    assert build_proxy_dict(_account("")) == {}


def test_server_without_scheme_gets_http_and_credentials():
    assert build_proxy_dict(
        _account("188.130.220.60:3000", "user", "pass")
    ) == {
        "server": "http://188.130.220.60:3000",
        "username": "user",
        "password": "pass",
    }


def test_server_with_scheme_and_partial_credentials():
    assert build_proxy_dict(
        _account("socks5://127.0.0.1:1080", username="user")
    ) == {
        "server": "socks5://127.0.0.1:1080",
        "username": "user",
    }


def test_normalize_keeps_https_and_blank():
    assert normalize_proxy_server("https://proxy:8443") == "https://proxy:8443"
    assert normalize_proxy_server("   ") == ""
