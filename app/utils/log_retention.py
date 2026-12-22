"""Очистка каталога логов: по возрасту, по размеру и архив responses."""
import logging
import os
import re
import shutil
import time
from pathlib import Path

logger = logging.getLogger(__name__)

MAX_AGE_DAYS = 21
MAX_TOTAL_BYTES = 1024 ** 3  # 1 ГБ

# файлы, в которые пишут прямо сейчас — удалять нельзя
# heartbeat обновляется каждые 30 секунд и тоже не должен попасть под ретеншен
_ACTIVE_NAMES = {"worker.log", "heartbeat"}
_RESPONSES_RE = re.compile(r"^responses_(\d{4}-\d{2}-\d{2})\.txt$")
_KNOWN_CATEGORIES = {"debug", "responses", "tests", "rejected"}


def _is_active(path: Path, root: Path) -> bool:
    rel = path.relative_to(root).as_posix()
    if rel in _ACTIVE_NAMES:
        return True
    # accounts/1.log — активный, accounts/1.log.1 — уже ротация
    if rel.startswith("accounts/") and path.suffix == ".log":
        return True
    return False


def _snapshot(root: Path) -> list[tuple[Path, os.stat_result]]:
    """Один stat на файл; активные и исчезнувшие файлы исключены."""
    out: list[tuple[Path, os.stat_result]] = []
    for p in root.rglob("*"):
        if not p.is_file() or _is_active(p, root):
            continue
        try:
            out.append((p, p.stat()))
        except OSError:
            continue
    return out


def _unlink(path: Path, st: os.stat_result) -> int:
    """Удалить файл. Возвращает размер или -1 при ошибке."""
    try:
        path.unlink()
        return st.st_size
    except OSError:
        logger.warning("Не удалось удалить %s", path, exc_info=True)
        return -1


def archive_responses(
    responses_dir: str | Path,
    archive_root: str | Path,
    max_age_days: int = MAX_AGE_DAYS,
) -> dict[str, int]:
    """Перенести responses_*.txt старше TTL в <archive>/<YYYY-MM-DD>/."""
    src = Path(responses_dir)
    if not src.exists():
        return {"moved": 0}

    dst_root = Path(archive_root)
    cutoff = time.time() - max_age_days * 86400
    moved = 0

    for p in src.glob("responses_*.txt"):
        try:
            st = p.stat()
        except OSError:
            continue
        if st.st_mtime >= cutoff:
            continue

        match = _RESPONSES_RE.match(p.name)
        day = match.group(1) if match else time.strftime(
            "%Y-%m-%d", time.localtime(st.st_mtime)
        )
        target_dir = dst_root / day
        target = target_dir / p.name

        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            if target.exists():
                # повторный прогон/частичный перенос — дописываем
                with open(target, "a", encoding="utf-8") as out, \
                        open(p, "r", encoding="utf-8") as inp:
                    out.write(inp.read())
                p.unlink()
            else:
                shutil.move(str(p), str(target))
            moved += 1
        except OSError:
            logger.warning("Не удалось архивировать %s", p, exc_info=True)

    if moved:
        logger.info("responses: архивировано %d файлов в %s", moved, dst_root)
    return {"moved": moved}


def _trim_priority(item: tuple[Path, os.stat_result]) -> tuple[int, float]:
    path, st = item
    # 0 — debug-дампы (удаляем первыми), 1 — бизнес-логи
    return (0 if "debug" in path.parts else 1, st.st_mtime)


def _category(path: Path, root: Path) -> str:
    """Категория по первому сегменту: debug/responses/tests/rejected."""
    rel = path.relative_to(root).as_posix()
    first = rel.split("/", 1)[0]
    return first if first in _KNOWN_CATEGORIES else "default"


def prune_logs(
    logs_dir: str | Path = "logs",
    archive_responses_dir: str | Path | None = None,
    max_age_days: int = MAX_AGE_DAYS,
    max_total_bytes: int = MAX_TOTAL_BYTES,
    category_max_age_days: dict[str, int] | None = None,
    protected_paths: set[str] | None = None,
) -> dict[str, int]:
    root = Path(logs_dir)
    result = {"removed": 0, "freed": 0, "archived": 0}
    if not root.exists():
        return result

    ttl_by_category = category_max_age_days or {}

    protected = {str(Path(x)) for x in (protected_paths or set())}
    protected_resolved = set()
    for x in (protected_paths or set()):
        try:
            protected_resolved.add(str(Path(x).resolve()))
        except Exception:
            pass

    def _is_protected(path: Path) -> bool:
        if not protected_paths:
            return False
        s_path = str(path)
        if s_path in protected:
            return True
        try:
            return str(path.resolve()) in protected_resolved
        except Exception:
            return False

    def _cutoff(path: Path) -> float:
        ttl = ttl_by_category.get(_category(path, root), max_age_days)
        return time.time() - ttl * 86400

    if archive_responses_dir:
        responses_ttl = ttl_by_category.get("responses", max_age_days)
        result["archived"] = archive_responses(
            root / "responses", archive_responses_dir, responses_ttl
        )["moved"]

    for path, st in _snapshot(root):
        if _is_protected(path):
            continue
        # responses/ не удаляем никогда: либо архивируем, либо оставляем как есть.
        if path.parent.name == "responses":
            continue
        if st.st_mtime < _cutoff(path):
            freed = _unlink(path, st)
            if freed >= 0:
                result["removed"] += 1
                result["freed"] += freed

    # добираем по размеру: сначала debug, затем остальное
    remaining = [
        item for item in _snapshot(root)
        if item[0].parent.name != "responses" and not _is_protected(item[0])
    ]
    total = sum(st.st_size for _, st in remaining)
    for path, st in sorted(remaining, key=_trim_priority):
        if total <= max_total_bytes:
            break
        freed = _unlink(path, st)
        if freed >= 0:
            total -= freed
            result["removed"] += 1
            result["freed"] += freed

    for d in sorted(
        (x for x in root.rglob("*") if x.is_dir()),
        key=lambda x: len(x.parts),
        reverse=True,
    ):
        try:
            d.rmdir()
        except OSError:
            pass

    if result["removed"] or result["archived"]:
        logger.info(
            "Очистка логов: удалено %d, архивировано %d, освобождено %.1f МБ",
            result["removed"], result["archived"], result["freed"] / 1024 ** 2,
        )
    return result
