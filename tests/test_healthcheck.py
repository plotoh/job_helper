# tests/test_healthcheck.py
"""Healthcheck worker-а по heartbeat-файлу."""
import os
import time

from app.scheduler.healthcheck import is_alive


def test_missing_heartbeat_is_not_alive(tmp_path):
    assert is_alive(tmp_path / "heartbeat", max_age=120) is False


def test_fresh_heartbeat_is_alive(tmp_path):
    hb = tmp_path / "heartbeat"
    hb.write_text("1", encoding="utf-8")
    assert is_alive(hb, max_age=120) is True


def test_stale_heartbeat_is_not_alive(tmp_path):
    hb = tmp_path / "heartbeat"
    hb.write_text("1", encoding="utf-8")
    old = time.time() - 3600
    os.utime(hb, (old, old))
    assert is_alive(hb, max_age=120) is False


def test_is_alive_accepts_explicit_now(tmp_path):
    hb = tmp_path / "heartbeat"
    hb.write_text("1", encoding="utf-8")
    mtime = hb.stat().st_mtime
    assert is_alive(hb, max_age=10, now=mtime + 5) is True
    assert is_alive(hb, max_age=10, now=mtime + 15) is False
