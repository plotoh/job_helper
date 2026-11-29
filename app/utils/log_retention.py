"""Очистка каталога логов: по возрасту и по суммарному размеру."""
import logging
import time
from pathlib import Path

logger = logging.getLogger(__name__)

MAX_AGE_DAYS = 21
MAX_TOTAL_BYTES = 1024 ** 3  # 1 ГБ

# файлы, в которые пишут прямо сейчас — удалять нельзя
_ACTIVE_NAMES = {"worker.log"}


def _is_active(path: Path, root: Path) -> bool:
    rel = path.relative_to(root).as_posix()
    if rel in _ACTIVE_NAMES:
        return True
    # accounts/1.log — активный, accounts/1.log.1 — уже ротация
    if rel.startswith("accounts/") and path.suffix == ".log":
        return True
    return False


def _files(root: Path) -> list[Path]:
    return [p for p in root.rglob("*") if p.is_file() and not _is_active(p, root)]


def prune_logs(
    logs_dir: str | Path = "logs",
    max_age_days: int = MAX_AGE_DAYS,
    max_total_bytes: int = MAX_TOTAL_BYTES,
) -> dict:
    root = Path(logs_dir)
    if not root.exists():
        return {"removed": 0, "freed": 0}

    removed = 0
    freed = 0
    cutoff = time.time() - max_age_days * 86400

    for p in _files(root):
        try:
            st = p.stat()
            if st.st_mtime < cutoff:
                p.unlink()
                removed += 1
                freed += st.st_size
        except OSError:
            logger.warning("Не удалось удалить %s", p, exc_info=True)

    # добираем по размеру, начиная с самого старого
    remaining = sorted(_files(root), key=lambda p: p.stat().st_mtime)
    total = sum(p.stat().st_size for p in remaining)
    for p in remaining:
        if total <= max_total_bytes:
            break
        try:
            st = p.stat()
            p.unlink()
            total -= st.st_size
            removed += 1
            freed += st.st_size
        except OSError:
            logger.warning("Не удалось удалить %s", p, exc_info=True)

    for d in sorted(
        (x for x in root.rglob("*") if x.is_dir()),
        key=lambda x: len(x.parts),
        reverse=True,
    ):
        try:
            d.rmdir()
        except OSError:
            pass

    if removed:
        logger.info(
            "Очистка логов: удалено %d файлов, освобождено %.1f МБ",
            removed,
            freed / 1024 ** 2,
        )
    return {"removed": removed, "freed": freed}
