import os
import time
from pathlib import Path

from app.utils.log_retention import archive_responses, prune_logs


def _make_file(path: Path, *, age_days: float = 0, size: int = 10) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    ts = time.time() - age_days * 86400
    os.utime(path, (ts, ts))
    return path


def test_removes_old_files(tmp_path):
    root = tmp_path / "logs"
    old = _make_file(root / "rejected_2020-01-01.txt", age_days=30)
    fresh = _make_file(root / "rejected_2020-01-02.txt", age_days=1)

    result = prune_logs(root, max_age_days=21)

    assert not old.exists()
    assert fresh.exists()
    assert result["removed"] == 1
    assert result["freed"] == 10


def test_active_files_survive(tmp_path):
    root = tmp_path / "logs"
    worker = _make_file(root / "worker.log", age_days=100)
    account = _make_file(root / "accounts" / "1.log", age_days=100)
    backup = _make_file(root / "accounts" / "1.log.1", age_days=100)

    prune_logs(root, max_age_days=21)

    assert worker.exists()
    assert account.exists()
    assert not backup.exists()


def test_size_cap_removes_debug_first(tmp_path):
    root = tmp_path / "logs"
    debug_old = _make_file(root / "debug" / "old.html", age_days=10, size=600)
    debug_new = _make_file(root / "debug" / "new.html", age_days=1, size=600)
    other = _make_file(
        root / "responses" / "responses_2026-01-01.txt", age_days=5, size=600
    )

    prune_logs(root, max_age_days=365, max_total_bytes=500)

    assert not debug_old.exists()
    assert not debug_new.exists()
    assert other.exists()


def test_archive_moves_expired_responses(tmp_path):
    root = tmp_path / "logs"
    archive = tmp_path / "archive"
    src = _make_file(root / "responses" / "responses_2026-01-05.txt", age_days=30)

    result = prune_logs(root, archive_responses_dir=archive, max_age_days=21)

    target = archive / "2026-01-05" / "responses_2026-01-05.txt"
    assert not src.exists()
    assert target.exists()
    assert result["archived"] == 1
    assert result["removed"] == 0


def test_archive_appends_on_collision(tmp_path):
    src_dir = tmp_path / "responses"
    archive = tmp_path / "archive"
    src = _make_file(src_dir / "responses_2026-01-05.txt", age_days=1)
    src.write_text("new\n", encoding="utf-8")
    old_ts = time.time() - 86400
    os.utime(src, (old_ts, old_ts))

    target = archive / "2026-01-05" / "responses_2026-01-05.txt"
    target.parent.mkdir(parents=True)
    target.write_text("old\n", encoding="utf-8")

    result = archive_responses(src_dir, archive, max_age_days=0)

    assert result["moved"] == 1
    assert not src.exists()
    assert target.read_text(encoding="utf-8") == "old\nnew\n"


def test_responses_survive_without_archive(tmp_path):
    """responses/ не удаляется: без архива данные остаются на месте."""
    root = tmp_path / "logs"
    src = _make_file(root / "responses" / "responses_2026-01-05.txt", age_days=30)

    prune_logs(root, max_age_days=21)

    assert src.exists()


def test_heartbeat_is_active(tmp_path):
    root = tmp_path / "logs"
    heartbeat = _make_file(root / "heartbeat", age_days=100)

    prune_logs(root, max_age_days=21, max_total_bytes=0)

    assert heartbeat.exists()


def test_missing_dir_is_noop(tmp_path):
    result = prune_logs(tmp_path / "nope")

    assert result == {"removed": 0, "freed": 0, "archived": 0}


def test_category_ttl_applies_per_directory(tmp_path):
    root = tmp_path / "logs"
    debug_old = _make_file(root / "debug" / "old.html", age_days=10)
    debug_fresh = _make_file(root / "debug" / "fresh.html", age_days=1)
    other_old = _make_file(root / "worker.log.1", age_days=10)

    prune_logs(
        root,
        max_age_days=21,
        category_max_age_days={"debug": 7},
    )

    assert not debug_old.exists()      # 10 > 7
    assert debug_fresh.exists()        # 1 < 7
    assert other_old.exists()          # 10 < 21 (default)


def test_responses_category_ttl_controls_archive(tmp_path):
    root = tmp_path / "logs"
    archive = tmp_path / "archive"
    src = _make_file(
        root / "responses" / "responses_2026-01-05.txt", age_days=30
    )

    result = prune_logs(
        root,
        archive_responses_dir=archive,
        max_age_days=21,
        category_max_age_days={"responses": 90},
    )

    assert src.exists()
    assert result["archived"] == 0
