import logging
from pathlib import Path
from typing import Dict, List, Optional

from app.config import settings

logger = logging.getLogger(__name__)


def load_cookies_from_netscape(file_path: str) -> Dict[str, str]:
    """
    Загружает cookies из файла в формате Netscape (только имя и значение).
    Возвращает словарь {имя: значение}.
    """
    cookies = {}
    try:
        with open(file_path, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                parts = line.split('\t')
                if len(parts) >= 7:
                    name = parts[5]
                    value = parts[6]
                    cookies[name] = value
        logger.info(f"Загружено {len(cookies)} cookies из {file_path}")
    except Exception as e:
        logger.error(f"Ошибка загрузки cookies из {file_path}: {e}")
        raise
    return cookies


def load_cookies_full(file_path: str) -> List[dict]:
    """
    Загружает cookies из файла в формате Netscape и возвращает список словарей
    с полными атрибутами, необходимыми для Playwright (name, value, domain, path, secure, httpOnly, sameSite).
    """
    cookies_list = []
    try:
        with open(file_path, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                parts = line.split('\t')
                if len(parts) >= 7:
                    domain = parts[0]
                    path = parts[2]
                    secure = parts[3].upper() == 'TRUE'
                    name = parts[5]
                    value = parts[6]
                    cookie = {
                        "name": name,
                        "value": value,
                        "domain": domain,
                        "path": path,
                        "secure": secure,
                        "httpOnly": False,  # из файла не определить, ставим False
                        "sameSite": "Lax",
                    }
                    cookies_list.append(cookie)
        logger.info(f"Загружено {len(cookies_list)} cookies из {file_path}")
    except Exception as e:
        logger.error(f"Ошибка загрузки cookies из {file_path}: {e}")
        raise
    return cookies_list


def check_cookies_unique(
    accounts, cookies_dir, log=None, policy: Optional[str] = None
) -> None:
    """
    Sanity check: не загружены ли одинаковые cookies под разные аккаунты.
    Читает hhul из каждого файла cookies и логирует коллизии.

    policy: "warn" (по умолчанию) — только предупреждение,
    "fail" — ValueError, чтобы не запускать аккаунты с общими cookies.
    """
    log = log or logger
    policy = policy or settings.COOKIES_DUPLICATE_POLICY
    hhul_map: Dict[str, str] = {}  # hhul → "account_id (tg_username)"
    duplicates: List[str] = []

    for acc in accounts:
        cookies_file = Path(cookies_dir) / f"{acc.tg_username}.txt"
        if not cookies_file.exists():
            continue
        try:
            with open(cookies_file, encoding="utf-8") as f:
                for line in f:
                    parts = line.strip().split("\t")
                    if len(parts) >= 7 and parts[5] == "hhul":
                        hhul = parts[6].strip()
                        if not hhul:
                            continue
                        label = f"{acc.id} ({acc.tg_username})"
                        if hhul in hhul_map:
                            duplicates.append(
                                f"cookies {label} и {hhul_map[hhul]} "
                                f"имеют одинаковый hhul={hhul[:8]}..."
                            )
                        else:
                            hhul_map[hhul] = label
                        break
        except Exception as e:
            log.warning(f"Не удалось прочитать cookies {cookies_file}: {e}")

    for message in duplicates:
        log.warning(f"⚠️ КРИТИЧНО: {message}")
    if duplicates and policy == "fail":
        raise ValueError(
            "Одинаковые cookies у разных аккаунтов: " + "; ".join(duplicates)
        )

    if hhul_map and len(hhul_map) < len(accounts):
        log.warning(
            f"⚠️ Найдено {len(hhul_map)} уникальных hhul для {len(accounts)} аккаунтов. "
            "Проверьте файлы cookies!"
        )
    else:
        log.info(f"✅ Cookies проверены: {len(hhul_map)} уникальных hhul")
