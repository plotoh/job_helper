import hashlib
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Union

from app.config import settings

logger = logging.getLogger(__name__)

KEY_COOKIE_NAMES = ("hhul", "hhtoken")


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


def normalize_account_username(value: Optional[str]) -> str:
    """Username аккаунта без ведущего @ (совпадает с именем файла cookies)."""
    return (value or "").strip().lstrip("@").strip()


def resolve_parsing_cookie_file(
    accounts: Iterable[Any], settings_obj: Any = settings
) -> Path:
    """Файл cookies основного аккаунта для парсинга и откликов.

    Приоритет:
      1. Явный PARSING_COOKIES_FILE (непустой).
      2. PRIMARY_ACCOUNT_USERNAME (если задан).
      3. TG_USERNAME без @ (исторический fallback).
      4. Первый включённый аккаунт из БД.
    """
    explicit = (getattr(settings_obj, "PARSING_COOKIES_FILE", "") or "").strip()
    if explicit:
        return Path(explicit)

    primary = normalize_account_username(
        getattr(settings_obj, "PRIMARY_ACCOUNT_USERNAME", None)
    )
    if not primary:
        primary = normalize_account_username(
            getattr(settings_obj, "TG_USERNAME", None)
        )
    if not primary:
        for acc in accounts:
            username = normalize_account_username(
                getattr(acc, "tg_username", None)
            )
            if username and getattr(acc, "is_enabled", True):
                primary = username
                break
    if not primary:
        raise RuntimeError(
            "Не задан основной аккаунт для cookies: укажите "
            "PRIMARY_ACCOUNT_USERNAME (или TG_USERNAME) в .env "
            "либо добавьте включённый аккаунт в БД"
        )
    return Path(settings_obj.COOKIES_DIR) / f"{primary}.txt"


def cookie_file_digest(file_path: Union[str, Path]) -> Optional[str]:
    """SHA-256 содержимого файла cookies; None, если файла нет."""
    path = Path(file_path)
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return None
    return hashlib.sha256(data).hexdigest()


def _parse_netscape_cookie_rows(file_path: Union[str, Path]) -> List[tuple[str, int]]:
    """Вернуть (name, expiry) из Netscape-файла. Значения cookies не читаются в лог."""
    rows: List[tuple[str, int]] = []
    with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) < 7:
                continue
            try:
                expiry = int(parts[4])
            except ValueError:
                expiry = 0
            rows.append((parts[5], expiry))
    return rows


def log_cookie_file_health(
    file_path: Union[str, Path],
    label: str = "",
    *,
    log: Optional[logging.Logger] = None,
    warn_days: Optional[int] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Логирует состояние файла cookies без значений: количество и сроки hhul/hhtoken.

    Возвращает сводку (для тестов/диагностики). Ключевые cookies:
    просрочены → error, истекают менее чем через warn_days → warning.
    """
    log = log or logger
    path = Path(file_path)
    title = f"{label}: {path}" if label else str(path)
    try:
        rows = _parse_netscape_cookie_rows(path)
    except FileNotFoundError:
        log.error("Cookies не найден (%s)", title)
        return {"path": str(path), "exists": False, "cookies": 0, "keys": {}}
    except OSError as e:
        log.error("Не удалось прочитать cookies (%s): %s", title, e)
        return {"path": str(path), "exists": False, "cookies": 0, "keys": {}}

    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    warn_days = (
        settings.COOKIE_EXPIRY_WARN_DAYS if warn_days is None else warn_days
    )

    key_rows: Dict[str, List[int]] = {}
    for name, expiry in rows:
        if name.lower() in KEY_COOKIE_NAMES:
            key_rows.setdefault(name.lower(), []).append(expiry)

    summary: Dict[str, Any] = {
        "path": str(path),
        "exists": True,
        "cookies": len(rows),
        "keys": {},
    }
    messages = []
    has_expired = False
    has_warning = False
    for key in KEY_COOKIE_NAMES:
        expiries = key_rows.get(key)
        if not expiries:
            has_warning = True
            messages.append(f"{key}=нет")
            summary["keys"][key] = None
            continue
        session = any(e <= 0 for e in expiries)
        positive = [e for e in expiries if e > 0]
        if session or not positive:
            messages.append(f"{key}=сессионная")
            summary["keys"][key] = {"session": True, "days_left": None}
            continue
        expiry = max(positive)
        expiry_dt = datetime.fromtimestamp(expiry, timezone.utc)
        days_left = (expiry_dt - now).total_seconds() / 86400
        summary["keys"][key] = {
            "session": False,
            "expires": expiry_dt.date().isoformat(),
            "days_left": round(days_left, 1),
        }
        if days_left < 0:
            has_expired = True
            messages.append(
                f"{key} просрочен ({expiry_dt.date().isoformat()}, "
                f"{abs(days_left):.0f} дн. назад)"
            )
        elif days_left < warn_days:
            has_warning = True
            messages.append(
                f"{key} истекает через {days_left:.0f} дн. "
                f"({expiry_dt.date().isoformat()})"
            )
        else:
            messages.append(
                f"{key} до {expiry_dt.date().isoformat()} ({days_left:.0f} дн.)"
            )

    detail = ", ".join(messages)
    if has_expired:
        log.error(
            "Cookies %s: %d шт.; %s. Обновите файл cookies!", title, len(rows), detail
        )
    elif has_warning:
        log.warning(
            "Cookies %s: %d шт.; %s.", title, len(rows), detail
        )
    else:
        log.info("Cookies %s: %d шт.; %s.", title, len(rows), detail)
    return summary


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
