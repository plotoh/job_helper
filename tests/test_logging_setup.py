# tests/test_logging_setup.py
"""Единая настройка логирования: JSON-формат и уровни."""
import json
import logging

from app.utils.logging_setup import JsonFormatter, resolve_level, setup_logging


def test_json_formatter_emits_structured_record():
    record = logging.LogRecord(
        "app.test", logging.WARNING, __file__, 10,
        "hello %s", ("world",), None,
    )
    payload = json.loads(JsonFormatter().format(record))

    assert payload["level"] == "WARNING"
    assert payload["logger"] == "app.test"
    assert payload["message"] == "hello world"
    assert "ts" in payload


def test_json_formatter_includes_exception():
    try:
        raise ValueError("boom")
    except ValueError:
        import sys
        record = logging.LogRecord(
            "app.test", logging.ERROR, __file__, 10,
            "failed", (), sys.exc_info(),
        )

    payload = json.loads(JsonFormatter().format(record))
    assert "ValueError: boom" in payload["exc_info"]


def test_resolve_level_falls_back_to_info():
    assert resolve_level("debug") == logging.DEBUG
    assert resolve_level("nonsense") == logging.INFO


def test_setup_logging_writes_to_file(tmp_path):
    log_file = tmp_path / "nested" / "worker.log"
    setup_logging(log_file, max_bytes=1024, backup_count=1)
    logging.getLogger("app.test").warning("file check")

    assert log_file.exists()
    assert "file check" in log_file.read_text(encoding="utf-8")
