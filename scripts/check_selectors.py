"""Read-only диагностика селекторов hh.ru.

Проверяет наличие селекторов/маркеров из app/hh_client/selectors/ на живых
страницах hh.ru с существующими cookies. По умолчанию ничего не кликает,
не отправляет формы, не пишет в БД и не меняет cookies.

Примеры:
  python -m scripts.check_selectors --search-url "https://hh.ru/search/vacancy?text=Python"
  python -m scripts.check_selectors --vacancy-url https://hh.ru/vacancy/123456 --states detail,respond_button,letter_field
  python -m scripts.check_selectors --reset-breaker --subsystem parsing --all --note "..." --confirm-reset YES

Флаг --reset-breaker требует явного --confirm-reset YES.
"""
from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import logging
import re
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from app.config import settings
from app.hh_client.cookie_loader import load_cookies_full, resolve_parsing_cookie_file
from app.hh_client.selectors.common import (
    ARCHIVED_SELECTORS,
    DIALOG_DISMISS_SELECTORS,
    OVERLAY_HIDE_SELECTORS,
)
from app.hh_client.selectors.detail import (
    DESCRIPTION_SELECTOR,
    EXPERIENCE_SELECTOR,
    PRIMARY_TITLE_SELECTOR,
    SALARY_SELECTOR,
    SKILL_FALLBACK_SELECTORS,
    SKILL_ITEM_SELECTORS,
    TITLE_SELECTORS,
    WORK_FORMAT_FALLBACK_MARKERS,
    WORK_FORMAT_RAW_INFO_SELECTOR,
    WORK_FORMAT_SELECTORS,
)
from app.hh_client.selectors.list import (
    BLOCKED_SELECTORS,
    BLOCKED_TITLE_MARKERS,
    CARD_FALLBACK_LINK_SELECTOR,
    CARD_SELECTOR,
    CARD_TITLE_LINK_SELECTOR,
    CARD_TITLE_TEXT_SELECTORS,
    EMPTY_RESULTS_SELECTOR,
)
from app.hh_client.selectors.response import (
    ALREADY_RESPONDED_SELECTORS,
    ALREADY_RESPONDED_TEXT_PATTERNS,
    ARCHIVED_TEXT_PATTERNS,
    ATTACH_LETTER_SELECTORS,
    ERROR_CODE_SELECTOR,
    ERROR_NOTIFICATION_SELECTORS,
    GUEST_FORM_FALLBACK_MARKERS,
    GUEST_MARKERS,
    LETTER_FIELD_SELECTORS,
    LOGGED_IN_DOM_FALLBACK_MARKERS,
    LOGGED_IN_MARKERS,
    LOGIN_FORM_SELECTORS,
    OTHER_COUNTRY_MODAL_SELECTORS,
    RESPOND_BUTTON_SELECTORS,
    RESPONSE_WITHOUT_LETTER_SELECTORS,
    RESPONSE_WITHOUT_LETTER_TEXT_PATTERNS,
    SUBMIT_POPUP_SELECTORS,
    SUCCESS_SELECTORS,
    SUCCESS_TEXT_PATTERNS,
    TEST_INDICATORS,
)

logger = logging.getLogger("check_selectors")

ALL_STATES = {
    "list",
    "empty",
    "captcha",
    "detail",
    "respond_button",
    "letter_field",
    "success",
    "already_responded",
    "test_modal",
    "error",
    "archived",
    "guest",
}

# Наборы селекторов, которые считаем критическими для read-only отчёта.
STATE_CHECKS: dict[str, list[tuple[str, str, Any]]] = {
    "list": [
        ("selector", "list.card", CARD_SELECTOR),
        ("selector", "list.card_title_link", CARD_TITLE_LINK_SELECTOR),
        ("selector", "list.card_fallback_link", CARD_FALLBACK_LINK_SELECTOR),
        ("selector_any", "list.card_title_text_any", CARD_TITLE_TEXT_SELECTORS),
    ],
    "empty": [
        ("selector", "list.empty_results", EMPTY_RESULTS_SELECTOR),
    ],
    "captcha": [
        ("selector_any", "list.blocked_any", BLOCKED_SELECTORS),
        ("title_markers", "list.blocked_title_markers", BLOCKED_TITLE_MARKERS),
    ],
    "detail": [
        ("selector", "detail.primary_title", PRIMARY_TITLE_SELECTOR),
        ("selector_any", "detail.title_any", TITLE_SELECTORS),
        ("selector_any", "detail.work_format_any", WORK_FORMAT_SELECTORS),
        ("selector", "detail.work_format_raw_info", WORK_FORMAT_RAW_INFO_SELECTOR),
        ("text_markers", "detail.work_format_fallback_markers", WORK_FORMAT_FALLBACK_MARKERS),
        ("selector_any", "detail.skill_item_any", SKILL_ITEM_SELECTORS),
        ("selector_any", "detail.skill_fallback_any", SKILL_FALLBACK_SELECTORS),
        ("selector", "detail.salary", SALARY_SELECTOR),
        ("selector", "detail.experience", EXPERIENCE_SELECTOR),
        ("selector", "detail.description", DESCRIPTION_SELECTOR),
    ],
    "respond_button": [
        ("selector_any", "response.respond_button_any", RESPOND_BUTTON_SELECTORS),
    ],
    "letter_field": [
        ("selector_any", "response.letter_field_any", LETTER_FIELD_SELECTORS),
        ("selector_any", "response.attach_letter_any", ATTACH_LETTER_SELECTORS),
        ("selector_any", "response.submit_popup_any", SUBMIT_POPUP_SELECTORS),
    ],
    "success": [
        ("selector_any", "response.success_any", SUCCESS_SELECTORS),
        ("text_patterns", "response.success_text_patterns", SUCCESS_TEXT_PATTERNS),
        ("selector_any", "response.success_without_letter_any", RESPONSE_WITHOUT_LETTER_SELECTORS),
        ("text_patterns", "response.success_without_letter_text_patterns", RESPONSE_WITHOUT_LETTER_TEXT_PATTERNS),
    ],
    "already_responded": [
        ("selector_any", "response.already_responded_any", ALREADY_RESPONDED_SELECTORS),
        ("text_patterns", "response.already_responded_text_patterns", ALREADY_RESPONDED_TEXT_PATTERNS),
    ],
    "test_modal": [
        ("selector_any", "response.test_indicators_any", TEST_INDICATORS),
        ("selector", "response.error_code", ERROR_CODE_SELECTOR),
    ],
    "error": [
        ("selector_any", "response.error_notification_any", ERROR_NOTIFICATION_SELECTORS),
        ("selector", "response.error_code", ERROR_CODE_SELECTOR),
    ],
    "archived": [
        ("selector_any", "common.archived_any", ARCHIVED_SELECTORS),
        ("text_patterns", "response.archived_text_patterns", ARCHIVED_TEXT_PATTERNS),
    ],
    "guest": [
        ("selector_any", "response.guest_markers_any", GUEST_MARKERS),
        ("selector_any", "response.guest_form_fallback_any", GUEST_FORM_FALLBACK_MARKERS),
        ("selector_any", "response.login_form_any", LOGIN_FORM_SELECTORS),
        ("selector_any", "response.logged_in_markers_any", LOGGED_IN_MARKERS),
        ("selector_any", "response.logged_in_dom_fallback_any", LOGGED_IN_DOM_FALLBACK_MARKERS),
    ],
}

COMMON_CHECKS: list[tuple[str, str, Any]] = [
    ("selector_any", "common.dialog_dismiss_any", DIALOG_DISMISS_SELECTORS),
    ("selector_any", "common.overlay_hide_any", OVERLAY_HIDE_SELECTORS),
    ("selector_any", "response.other_country_modal_any", OTHER_COUNTRY_MODAL_SELECTORS),
]


STATE_SUBSYSTEM = {
    "list": "parsing",
    "empty": "parsing",
    "captcha": "parsing",
    "detail": "parsing",
    "respond_button": "response",
    "letter_field": "response",
    "success": "response",
    "already_responded": "response",
    "test_modal": "response",
    "error": "response",
    "archived": "response",
    "guest": "response",
    "common": "common",
}


@dataclass
class CheckResult:
    state: str
    selector_key: str
    kind: str
    found: bool
    url: str
    timestamp: str
    detail: str = ""
    subsystem: str = ""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sanitize_text(text: str) -> str:
    """Маскирует PII/секреты в тексте дампа."""
    if not text:
        return text
    # email
    text = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "[REDACTED_EMAIL]", text)
    # телефоны (простая эвристика: +7/8, скобки, пробелы, дефисы)
    text = re.sub(r"(?<!\w)(?:\+?\d[\d\s().-]{5,}\d)(?!\w)", "[REDACTED_PHONE]", text)
    # длинные токеноподобные строки
    text = re.sub(r"\b[A-Za-z0-9_-]{32,}\b", "[REDACTED_TOKEN]", text)
    # cookie-like pairs
    text = re.sub(r"(?i)(cookie|set-cookie|authorization|token|hhul|hhtoken)\s*[:=]\s*[^\s\"';<>]+", r"\1=[REDACTED]", text)
    return text


def _sanitize_html(html: str) -> str:
    html = _sanitize_text(html)
    # Убираем значения input/textarea/content, которые могут содержать ПД.
    html = re.sub(r'(?is)(<input\b[^>]*\bvalue\s*=\s*)(["\']).*?\2', r'\1\2[REDACTED]\2', html)
    html = re.sub(r'(?is)(<textarea\b[^>]*>).*?(</textarea>)', r'\1[REDACTED]\2', html)
    # Удаляем inline script/style (шум + возможные токены).
    html = re.sub(r"(?is)<script\b[^>]*>.*?</script>", "<script>[REDACTED]</script>", html)
    html = re.sub(r"(?is)<style\b[^>]*>.*?</style>", "<style>[REDACTED]</style>", html)
    return html


async def _safe_dump(page, dump_dir: Path, tag: str) -> str | None:
    try:
        dump_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        html = await asyncio.wait_for(page.content(), timeout=5.0)
        safe = _sanitize_html(html)
        path = dump_dir / f"{ts}_{tag}.sanitized.html"
        path.write_text(safe, encoding="utf-8")
        # Сохраняем только QA-инвентарь без текстов, чтобы не утащить ПД.
        qa_items = await asyncio.wait_for(
            page.evaluate(
                """() => Array.from(document.querySelectorAll('[data-qa]'))
                    .slice(0, 500)
                    .map((el) => ({qa: el.getAttribute('data-qa'), tag: el.tagName.toLowerCase()}))"""
            ),
            timeout=5.0,
        )
        (dump_dir / f"{ts}_{tag}.qa.json").write_text(
            json.dumps({"url": getattr(page, "url", None), "visible_data_qa": qa_items}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return str(path)
    except Exception as e:
        logger.warning("Не удалось сохранить sanitized dump: %s", e)
        return None


async def _selector_present(page, selector: str) -> bool:
    try:
        return await page.locator(selector).count() > 0
    except Exception:
        return False


async def _any_selector_present(page, selectors: Iterable[str]) -> tuple[bool, str]:
    for sel in selectors:
        if await _selector_present(page, sel):
            return True, sel
    return False, ""


async def _title_has_markers(page, markers: Iterable[str]) -> tuple[bool, str]:
    try:
        title = (await page.title() or "").lower()
    except Exception:
        title = ""
    for marker in markers:
        if marker.lower() in title:
            return True, marker
    return False, ""


async def _body_has_text_patterns(page, patterns: Iterable[str]) -> tuple[bool, str]:
    # Используем text= локатор Playwright (read-only проверка DOM/рендера).
    for pattern in patterns:
        try:
            loc = page.locator(f"text=/{pattern}/i")
            if await loc.count() > 0:
                return True, pattern
        except Exception:
            continue
    return False, ""


async def _body_has_text_markers(page, markers: Iterable[str]) -> tuple[bool, str]:
    for marker in markers:
        try:
            loc = page.get_by_text(marker, exact=False)
            if await loc.count() > 0:
                return True, marker
        except Exception:
            continue
    return False, ""


async def run_checks_for_page(page, url: str, states: list[str]) -> list[CheckResult]:
    results: list[CheckResult] = []
    ts = _now_iso()
    for kind, key, value in COMMON_CHECKS:
        found, detail = await _evaluate_check(page, kind, value)
        results.append(CheckResult(state="common", selector_key=key, kind=kind, found=found, url=url, timestamp=ts, detail=detail, subsystem=STATE_SUBSYSTEM.get("common", "common")))

    for state in states:
        for kind, key, value in STATE_CHECKS.get(state, []):
            found, detail = await _evaluate_check(page, kind, value)
            results.append(CheckResult(state=state, selector_key=key, kind=kind, found=found, url=url, timestamp=ts, detail=detail, subsystem=STATE_SUBSYSTEM.get(state, "")))
    return results


async def _evaluate_check(page, kind: str, value: Any) -> tuple[bool, str]:
    if kind == "selector":
        found = await _selector_present(page, str(value))
        return found, str(value) if found else ""
    if kind == "selector_any":
        return await _any_selector_present(page, list(value))
    if kind == "title_markers":
        return await _title_has_markers(page, list(value))
    if kind == "text_patterns":
        return await _body_has_text_patterns(page, list(value))
    if kind == "text_markers":
        return await _body_has_text_markers(page, list(value))
    return False, f"unknown_kind:{kind}"


def _select_states(raw: str | None) -> list[str]:
    if not raw:
        return sorted(ALL_STATES)
    requested = [s.strip() for s in raw.split(",") if s.strip()]
    unknown = [s for s in requested if s not in ALL_STATES]
    if unknown:
        raise SystemExit(f"Неизвестные states: {', '.join(unknown)}. Допустимые: {', '.join(sorted(ALL_STATES))}")
    # сохраняем порядок, убираем дубли
    seen: set[str] = set()
    out: list[str] = []
    for s in requested:
        if s not in seen:
            out.append(s)
            seen.add(s)
    return out


def _states_for_search(states: list[str]) -> list[str]:
    allowed = {"list", "empty", "captcha", "guest", "archived"}
    return [s for s in states if s in allowed]


def _states_for_detail(states: list[str]) -> list[str]:
    allowed = {
        "detail", "respond_button", "letter_field", "success", "already_responded",
        "test_modal", "error", "archived", "guest",
    }
    return [s for s in states if s in allowed]


def _build_summary(results: list[CheckResult]) -> dict[str, Any]:
    by_state: dict[str, dict[str, int]] = {}
    by_subsystem: dict[str, dict[str, int]] = {}
    for r in results:
        item = by_state.setdefault(r.state, {"found": 0, "missing": 0, "total": 0})
        item["total"] += 1
        item["found" if r.found else "missing"] += 1
        subsystem = r.subsystem or "unknown"
        sub = by_subsystem.setdefault(subsystem, {"found": 0, "missing": 0, "total": 0})
        sub["total"] += 1
        sub["found" if r.found else "missing"] += 1
    return {
        "total_checks": len(results),
        "found": sum(1 for r in results if r.found),
        "missing": sum(1 for r in results if not r.found),
        "by_state": by_state,
        "by_subsystem": by_subsystem,
    }


def _collect_missing(results: list[CheckResult]) -> list[dict[str, Any]]:
    missing = []
    for r in results:
        if not r.found:
            missing.append({"state": r.state, "subsystem": r.subsystem, "selector_key": r.selector_key, "url": r.url, "kind": r.kind})
    return missing


async def _goto(page, url: str, pause_ms: int) -> None:
    await page.goto(url, wait_until="domcontentloaded", timeout=45000)
    if pause_ms > 0:
        await page.wait_for_timeout(pause_ms)


async def _collect_search_page_results(page, search_url: str, states: list[str], limit: int, pause_ms: int, dump_dir: Path) -> tuple[list[CheckResult], list[str]]:
    await _goto(page, search_url, pause_ms)
    page_states = _states_for_search(states)
    results = await run_checks_for_page(page, search_url, page_states)
    missing = [r for r in results if not r.found and r.state in {"list", "captcha", "empty", "guest", "archived"}]
    if missing:
        await _safe_dump(page, dump_dir, "search_drift")

    # Собираем ссылки на вакансии только для read-only перехода на детальные страницы.
    links: list[str] = []
    try:
        cards = page.locator(CARD_SELECTOR)
        count = min(await cards.count(), max(0, limit))
        for i in range(count):
            card = cards.nth(i)
            href = None
            for sel in (CARD_TITLE_LINK_SELECTOR, CARD_FALLBACK_LINK_SELECTOR):
                try:
                    loc = card.locator(sel).first
                    if await loc.count() > 0:
                        href = await loc.get_attribute("href")
                        if href:
                            break
                except Exception:
                    continue
            if href:
                if href.startswith("/"):
                    href = "https://hh.ru" + href
                links.append(href.split("?")[0])
    except Exception as e:
        logger.warning("Не удалось собрать ссылки с поиска: %s", e)
    # уникальные, с сохранением порядка
    uniq: list[str] = []
    seen: set[str] = set()
    for link in links:
        if link not in seen:
            uniq.append(link)
            seen.add(link)
    return results, uniq[: max(0, limit)]


async def _collect_detail_results(page, url: str, states: list[str], pause_ms: int, dump_dir: Path) -> list[CheckResult]:
    await _goto(page, url, pause_ms)
    page_states = _states_for_detail(states)
    results = await run_checks_for_page(page, url, page_states)
    missing = [r for r in results if not r.found and r.state in {"detail", "respond_button", "guest", "archived", "letter_field", "error"}]
    if missing:
        await _safe_dump(page, dump_dir, "detail_drift")
    return results


async def _run_browser_checks(args: argparse.Namespace) -> dict[str, Any]:
    from playwright.async_api import async_playwright

    states = _select_states(args.states)
    dump_dir = Path(args.dump_dir)
    cookies_file = Path(args.cookies_file) if args.cookies_file else resolve_parsing_cookie_file([], settings)
    if not cookies_file.exists():
        raise FileNotFoundError(f"Файл cookies не найден: {cookies_file}")

    cookies = load_cookies_full(str(cookies_file))
    results: list[CheckResult] = []
    visited: list[str] = []

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=args.headless)
        context = await browser.new_context()
        await context.add_cookies(cookies)
        page = await context.new_page()
        try:
            search_url = args.search_url or settings.HH_SEARCH_URL
            if args.search_url or not args.vacancy_url:
                search_results, discovered = await _collect_search_page_results(
                    page, search_url, states, args.limit, args.pause_ms, dump_dir
                )
                results.extend(search_results)
                visited.append(search_url)
                vacancy_urls = list(args.vacancy_url or [])
                if not vacancy_urls:
                    vacancy_urls = discovered
            else:
                vacancy_urls = list(args.vacancy_url or [])

            for url in vacancy_urls[: max(0, args.limit)]:
                try:
                    results.extend(await _collect_detail_results(page, url, states, args.pause_ms, dump_dir))
                    visited.append(url)
                except Exception as e:
                    ts = _now_iso()
                    results.append(CheckResult(state="detail", selector_key="navigation.error", kind="navigation", found=False, url=url, timestamp=ts, detail=type(e).__name__, subsystem=STATE_SUBSYSTEM.get("detail", "parsing")))
                    await _safe_dump(page, dump_dir, "navigation_error")
        finally:
            await context.close()
            await browser.close()

    report = {
        "ok": True,
        "mode": "read_only",
        "dry_run": True,  # диагностический режим всегда read-only
        "timestamp": _now_iso(),
        "visited_urls": visited,
        "states": states,
        "summary": _build_summary(results),
        "missing": _collect_missing(results),
        "checks": [asdict(r) for r in results],
    }
    return report


def _print_json(payload: dict[str, Any], output: str | None) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    print(text)
    if output:
        out = Path(output)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text + "\n", encoding="utf-8")


async def _handle_reset_breaker(args: argparse.Namespace) -> int:
    # Требование issue #15: флаг --reset-breaker требует явного --confirm-reset.
    if args.confirm_reset != "YES":
        print("Отменено: для --reset-breaker требуется --confirm-reset YES", file=sys.stderr)
        return 2
    if not args.note:
        print("Отменено: требуется --note", file=sys.stderr)
        return 2
    if not args.subsystem:
        print("Отменено: требуется --subsystem", file=sys.stderr)
        return 2
    if not args.all and not args.selector:
        print("Отменено: укажите --selector или --all", file=sys.stderr)
        return 2

    # Делегируем в существующий репозиторий (тот же путь, что и reset_selector_breaker.py).
    from app.db.database import AsyncSessionLocal
    from app.db.repositories.selector_breaker_repo import SelectorBreakerRepository

    reset_by = args.by or getpass.getuser()
    async with AsyncSessionLocal() as session:
        repo = SelectorBreakerRepository(session)
        rows = await repo.reset_open(
            subsystem=args.subsystem,
            selector=args.selector,
            reset_by=reset_by,
            reset_note=args.note,
        )
    payload = {
        "ok": bool(rows),
        "mode": "reset_breaker",
        "timestamp": _now_iso(),
        "subsystem": args.subsystem,
        "selector": args.selector,
        "all": bool(args.all),
        "reset_by": reset_by,
        "reset_count": len(rows),
        "reset_ids": [row.id for row in rows],
    }
    _print_json(payload, args.output)
    if not rows:
        print("Открытых предохранителей не найдено", file=sys.stderr)
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Read-only диагностика селекторов hh.ru")
    parser.add_argument("--search-url", default=None, help="URL страницы поиска hh.ru (по умолчанию HH_SEARCH_URL)")
    parser.add_argument("--vacancy-url", action="append", default=[], help="URL вакансии для проверки детальной/отклика (можно повторять)")
    parser.add_argument("--cookies-file", default=None, help="Путь к Netscape cookies файлу (по умолчанию cookies основного аккаунта)")
    parser.add_argument("--limit", type=int, default=5, help="Максимум карточек/вакансий для проверки (по умолчанию 5)")
    parser.add_argument("--states", default=None, help="Список состояний через запятую")
    parser.add_argument("--pause-ms", type=int, default=500, help="Пауза после загрузки страницы, мс")
    parser.add_argument("--dump-dir", default=str(Path(settings.LOGS_DIR) / "debug"), help="Каталог для sanitized HTML-дампов")
    parser.add_argument("--output", default=None, help="Путь для сохранения JSON-отчёта")
    parser.add_argument("--json", action="store_true", help="Вывести JSON-отчёт (по умолчанию и так выводится JSON)")
    parser.add_argument("--headless", action=argparse.BooleanOptionalAction, default=True, help="Запуск браузера headless")
    parser.add_argument("--dry-run", action=argparse.BooleanOptionalAction, default=True, help="Read-only режим (по умолчанию true; режим всегда read-only)")

    # Reset mode (issue #15): явное подтверждение обязательно.
    parser.add_argument("--reset-breaker", action="store_true", help="Сбросить open-записи предохранителя (требует --confirm-reset YES)")
    parser.add_argument("--confirm-reset", default=None, help="Явное подтверждение сброса: YES")
    parser.add_argument("--subsystem", choices=["parsing", "response"], default=None)
    parser.add_argument("--selector", default=None, help="Селектор для сброса")
    parser.add_argument("--all", action="store_true", help="Сбросить все open для подсистемы")
    parser.add_argument("--note", default=None, help="Причина сброса (для аудита)")
    parser.add_argument("--by", default=None, help="Кто сбрасывает (по умолчанию текущий пользователь)")
    return parser


async def _amain() -> int:
    parser = build_parser()
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s", stream=sys.stderr)

    if args.reset_breaker:
        return await _handle_reset_breaker(args)

    # Диагностика всегда read-only: никаких кликов/форм/БД/cookies writes.
    report = await _run_browser_checks(args)
    _print_json(report, args.output)
    return 0


def main() -> None:
    try:
        raise SystemExit(asyncio.run(_amain()))
    except KeyboardInterrupt:
        raise SystemExit(130)


if __name__ == "__main__":
    main()
