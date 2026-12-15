# app/hh_client/cookie_watcher.py
"""Горячая перезагрузка cookies при изменении файлов на хосте/в volume."""
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from app.hh_client.cookie_loader import (
    cookie_file_digest,
    load_cookies_full,
    log_cookie_file_health,
)

logger = logging.getLogger(__name__)


@dataclass
class CookieTarget:
    path: Path
    label: str
    get_context: Callable[[], Any]


class CookieWatcher:
    """Следит за файлами cookies и обновляет cookies в активных контекстах.

    Файл читается только при изменении SHA-256 содержимого. Если файл
    записан не полностью/временно отсутствует, старые cookies остаются
    в браузере, а чтение повторяется на следующем опросе.
    """

    def __init__(
        self,
        browser_manager: Any,
        *,
        digest_func: Callable[[Path], Optional[str]] = cookie_file_digest,
        loader: Callable[[str], list[dict]] = load_cookies_full,
        log: Optional[logging.Logger] = None,
    ):
        self.browser_manager = browser_manager
        self._digest = digest_func
        self._loader = loader
        self._log = log or logger
        self._targets: list[CookieTarget] = []
        self._digests: dict[Path, Optional[str]] = {}
        self._missing_logged: set[Path] = set()

    def register(
        self, path: Path | str, label: str, get_context: Callable[[], Any]
    ) -> None:
        """Зарегистрировать контекст, использующий файл cookies.

        Текущее содержимое считается уже загруженным в контекст при старте;
        перезагрузка произойдёт только при последующем изменении файла.
        """
        normalized = Path(path)
        self._targets.append(
            CookieTarget(path=normalized, label=label, get_context=get_context)
        )
        if normalized not in self._digests:
            try:
                self._digests[normalized] = self._digest(normalized)
            except OSError as e:
                self._log.warning(
                    "Не удалось прочитать cookies %s: %s", normalized, e
                )
                self._digests[normalized] = None
            if self._digests[normalized] is None:
                self._log.warning("Файл cookies пока не найден: %s", normalized)
                self._missing_logged.add(normalized)

    async def poll(self) -> int:
        """Проверить изменения и перезагрузить cookies. Возвращает число контекстов."""
        reloaded = 0
        paths = sorted({target.path for target in self._targets}, key=str)
        for path in paths:
            try:
                digest = self._digest(path)
            except OSError as e:
                self._log.warning(
                    "Не удалось проверить изменения cookies %s: %s", path, e
                )
                continue

            if digest is None:
                if path not in self._missing_logged:
                    self._log.warning(
                        "Файл cookies не найден: %s — старые cookies оставлены", path
                    )
                    self._missing_logged.add(path)
                self._digests[path] = None
                continue
            self._missing_logged.discard(path)

            if self._digests.get(path) == digest:
                continue

            targets = [t for t in self._targets if t.path == path]
            try:
                cookies = self._loader(str(path))
                updated_contexts: set[int] = set()
                for target in targets:
                    context = target.get_context()
                    if context is None:
                        continue
                    # Один контекст может быть привязан к файлу один раз;
                    # защищаемся от случайного дубля регистрации.
                    if id(context) in updated_contexts:
                        continue
                    await self.browser_manager.reload_cookies(context, cookies)
                    updated_contexts.add(id(context))
            except Exception:
                self._log.exception(
                    "Не удалось обновить cookies из %s — повтор на следующем опросе",
                    path,
                )
                continue

            self._digests[path] = digest
            reloaded += len(updated_contexts)
            labels = ", ".join(target.label for target in targets)
            self._log.info(
                "Cookies обновлены из %s (%d шт.): %s",
                path,
                len(cookies),
                labels,
            )
            log_cookie_file_health(path, labels, log=self._log)
        return reloaded
