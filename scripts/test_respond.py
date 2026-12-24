#!/usr/bin/env python3
"""
Ручной dry-run тест механики отклика (account-aware, без записей в БД).

Скрипт повторяет ключевой путь worker-а (_do_response outcome path):
- берет контекст аккаунта (cookies/proxy/resume/profile/fingerprint) как worker;
- выполняет реальный HHResponseService.respond_to_vacancy();
- прогоняет те же ветки классификации результата (outcome_effects, is_attempt_fact_status,
  cooldown calculators, terminal/success/non-attempt semantics);
- печатает все статусы и "would-do" действия воркера в консоль.

ВАЖНО: dry-run — никаких записей в БД не делается (нет mark_responded/record_attempt/
apply_* /increment_done/insert error). Браузерный профиль на диске может создаваться так же,
как в BrowserManager (не DB side effect).

Опции запуска (CLI):
  --account-id ID          (обязательно) tg_id аккаунта из БД
  --url URL                URL вакансии (https://hh.ru/vacancy/...)
  --hh-id ID               HH ID вакансии (альтернатива --url)
  --gui                    показать браузер (не headless)
  --headless               запустить headless (по умолчанию)
  --no-proxy               отключить proxy аккаунта/глобальный proxy
  --message TEXT           отправить готовый текст вместо шаблона
  --template PATH          путь к шаблону сообщения (по умолчанию MESSAGE_TEMPLATE_FILE)
  --vacancy-name NAME      имя вакансии для подстановки в шаблон
  --help                   показать help

Примеры:
  python -m scripts.test_respond --account-id 123456789 --url "https://hh.ru/vacancy/136005918" --gui
  python -m scripts.test_respond --account-id 123456789 --hh-id 136005918 --gui
  python -m scripts.test_respond --account-id 123456789 --url "https://hh.ru/vacancy/136005918" --gui --no-proxy
  python -m scripts.test_respond --account-id 123456789 --hh-id 136005918 --message "Тест" --gui
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import re
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import select

# Ensure project root is importable when run as script.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.config import settings  # noqa: E402
from app.db import AsyncSessionLocal  # noqa: E402
from app.db.models import Account, AccountVacancy, Vacancy, VacancyLease  # noqa: E402
from app.hh_client.browser_manager import BrowserManager  # noqa: E402
from app.hh_client.hh_response import HHResponseService  # noqa: E402
from app.hh_client.message_generator import generate_message  # noqa: E402
from app.hh_client.response_status import (  # noqa: E402
    SUCCESS_STATUSES,
    TERMINAL_STATUSES,
    ResponseStatus,
)
from app.scheduler.response_outcome import outcome_effects  # noqa: E402
from app.utils.proxy_utils import build_proxy_dict  # noqa: E402
from app.vacancy_claim import (  # noqa: E402
    failure_cooldown_until,
    is_attempt_fact_status,
    success_followup_cooldown_until,
)

logger = logging.getLogger("test_respond")


@dataclass
class AccountContext:
    account: Account
    cookie_file: Path
    proxy: Optional[dict]
    profile_key: str
    fingerprint: Any
    resume_id: str
    tg_username: str


@dataclass
class TargetVacancy:
    hh_id: str
    url: str
    title: str
    source: str


def parse_args() -> argparse.Namespace:
    """Parse CLI args. All supported options are listed in module docstring."""
    parser = argparse.ArgumentParser(
        description="Manual dry-run test for worker response mechanics (no DB writes).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--account-id", type=int, required=True, help="Account tg_id from DB")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--url", help="Vacancy URL (https://hh.ru/vacancy/<id>)")
    target.add_argument("--hh-id", help="Vacancy hh_id")
    parser.add_argument("--gui", action="store_true", help="Run browser with GUI")
    parser.add_argument("--headless", action="store_true", help="Force headless mode")
    parser.add_argument("--no-proxy", action="store_true", help="Disable account/global proxy")
    parser.add_argument("--message", default=None, help="Explicit message text (skip template rendering)")
    parser.add_argument("--template", default=None, help="Path to message template file")
    parser.add_argument("--vacancy-name", default=None, help="Override vacancy name for template")
    return parser.parse_args()


def _extract_hh_id(url: str) -> str:
    match = re.search(r"/vacancy/(\d+)", url)
    if not match:
        raise ValueError(f"Cannot extract hh_id from URL: {url!r}")
    return match.group(1)


def _validate_url(url: str) -> str:
    url = url.strip()
    if not url.startswith(("http://", "https://")):
        raise ValueError(f"--url must be full http(s) URL, got: {url!r}")
    if "/vacancy/" not in url:
        raise ValueError(f"--url does not look like hh vacancy URL: {url!r}")
    return url


def _normalize_tg_username(value: Optional[str]) -> str:
    tg = (value or settings.TG_USERNAME or "").strip()
    if tg and not tg.startswith("@"):
        tg = f"@{tg}"
    return tg


async def load_account_context(account_id: int, *, no_proxy: bool) -> AccountContext:
    """Read-only account load + worker-like browser context inputs."""
    async with AsyncSessionLocal() as session:
        account = (
            await session.execute(select(Account).where(Account.id == account_id))
        ).scalar_one_or_none()
    if account is None:
        raise RuntimeError(f"Account {account_id} not found in DB")
    if not account.is_enabled:
        logger.warning("Account %s is disabled in DB; continuing because this is a manual dry-run test", account_id)

    tg_username = _normalize_tg_username(account.tg_username)
    cookie_name = (account.tg_username or "").lstrip("@").strip()
    if not cookie_name:
        raise RuntimeError(f"Account {account_id} has empty tg_username; cannot resolve cookies file")
    cookie_file = Path(settings.COOKIES_DIR) / f"{cookie_name}.txt"
    if not cookie_file.exists():
        raise RuntimeError(f"Cookies file not found: {cookie_file}")

    # Same proxy source as worker: per-account proxy or global fallback via build_proxy_dict().
    proxy = None if no_proxy else build_proxy_dict(account)

    # Same fingerprint inputs as worker, but NO DB write (dry-run).
    # Worker reference: app/scheduler/worker.py Worker._prepare_account_profile().
    profile_key = f"account-{account.id}"
    browser_manager = BrowserManager(headless=True)
    fingerprint, refrozen = browser_manager.resolve_profile_fingerprint(
        profile_key,
        seed=f"account:{account.id}",
        stored_version=account.profile_version,
        stored_fingerprint=account.profile_fingerprint,
    )

    return AccountContext(
        account=account,
        cookie_file=cookie_file,
        proxy=proxy,
        profile_key=profile_key,
        fingerprint=fingerprint,
        resume_id=account.resume_id,
        tg_username=tg_username,
    )


async def resolve_target(*, url: Optional[str], hh_id: Optional[str], vacancy_name: Optional[str]) -> TargetVacancy:
    """Resolve target vacancy URL/id/title. DB read-only lookup by hh_id when possible."""
    if url:
        clean_url = _validate_url(url)
        resolved_hh_id = _extract_hh_id(clean_url)
    else:
        resolved_hh_id = str(hh_id).strip()
        if not resolved_hh_id.isdigit():
            raise ValueError(f"--hh-id must be numeric, got: {hh_id!r}")
        clean_url = f"https://hh.ru/vacancy/{resolved_hh_id}"

    title = vacancy_name
    source = "cli"
    async with AsyncSessionLocal() as session:
        vacancy = (
            await session.execute(select(Vacancy).where(Vacancy.hh_id == resolved_hh_id))
        ).scalar_one_or_none()
    if vacancy is not None:
        source = "db"
        if not title:
            title = vacancy.title or title
        # Keep explicit URL from CLI if provided; otherwise use DB URL.
        if not url and vacancy.url:
            clean_url = vacancy.url
    if not title:
        title = f"Вакансия {resolved_hh_id}"
    return TargetVacancy(hh_id=resolved_hh_id, url=clean_url, title=title, source=source)


def build_message(*, template_path: Optional[str], explicit_message: Optional[str], vacancy_name: str, tg_username: str) -> str:
    """Build message like worker: generate_message(template, context)."""
    if explicit_message:
        logger.info("Using explicit --message (template rendering skipped)")
        return explicit_message

    path = Path(template_path) if template_path else Path(settings.MESSAGE_TEMPLATE_FILE)
    if not path.exists():
        raise RuntimeError(f"Message template not found: {path}")
    template = path.read_text(encoding="utf-8")
    context = {"vacancy_name": vacancy_name, "tg_username": tg_username}
    message = generate_message(template, context)
    logger.info("Message rendered from template: %s", path)
    return message


async def read_only_preflight(account_id: int, hh_id: str) -> dict[str, Any]:
    """Read-only DB snapshot for dry-run explanation (no writes)."""
    async with AsyncSessionLocal() as session:
        lease = (
            await session.execute(select(VacancyLease).where(VacancyLease.hh_id == hh_id))
        ).scalar_one_or_none()
        av = (
            await session.execute(
                select(AccountVacancy).where(
                    AccountVacancy.account_id == account_id,
                    AccountVacancy.hh_id == hh_id,
                )
            )
        ).scalar_one_or_none()
    return {
        "lease_exists": lease is not None,
        "lease": None
        if lease is None
        else {
            "allocation_bucket": lease.allocation_bucket,
            "bucket_date_msk": str(lease.bucket_date_msk) if lease.bucket_date_msk else None,
            "reserved_until": _fmt_dt(lease.reserved_until),
            "claim_lease_until": _fmt_dt(lease.claim_lease_until),
            "claimed_by_account_id": lease.claimed_by_account_id,
            "next_attempt_at": _fmt_dt(lease.next_attempt_at),
            "attempt_count": lease.attempt_count,
            "confirmed_success_count": lease.confirmed_success_count,
            "manual_review": lease.manual_review,
        },
        "account_vacancy": None
        if av is None
        else {
            "responded": av.responded,
            "response_status": av.response_status,
            "response_date": _fmt_dt(av.response_date),
            "cooldown_until": _fmt_dt(av.cooldown_until),
            "manual_confirmed": av.manual_confirmed,
        },
    }


def _fmt_dt(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    return str(value)


def print_known_statuses() -> None:
    """Print all known ResponseStatus values so coverage is explicit."""
    logger.info("Known ResponseStatus values (%s): %s", len(list(ResponseStatus)), [s.value for s in ResponseStatus])


def _status_from_result(result: Any) -> tuple[Optional[ResponseStatus], str]:
    """Extract normalized status and raw status string from ResponseResult."""
    raw = getattr(result, "raw_status", None)
    status = getattr(result, "status", None)
    if isinstance(status, ResponseStatus):
        status_value = status.value
    else:
        status_value = str(status)
    if raw is None:
        raw = status_value
    return (status if isinstance(status, ResponseStatus) else None), str(raw)


def simulate_worker_outcome(*, account_id: int, hh_id: str, result: Any, now_utc: datetime) -> dict[str, Any]:
    """Mirror AccountWorker._do_response outcome decisions without DB writes.

    Reference: app/scheduler/account_worker.py lines ~812-970.
    """
    status_enum, raw_status = _status_from_result(result)
    status_value = status_enum.value if status_enum is not None else str(getattr(result, "status", "unknown"))
    known = status_value in {s.value for s in ResponseStatus}

    effects = outcome_effects(status_value, raw_status=raw_status, details=getattr(result, "details", ""))
    is_attempt = is_attempt_fact_status(status_value)

    would_do: list[str] = []
    # Worker pre-step (before real response) in _do_response.
    would_do.append("BEFORE APPLY (worker): claim_specific_vacancy(commit=False) + mark_responded(status='pending', commit=True)")
    would_do.append(
        f"CLAIM/AUDIT: {'record_attempt()' if is_attempt else 'release_claim()'} (dry-run: not called)"
    )

    if effects.increment_used:
        would_do.append("SUCCESS: apply_confirmed_success() -> increment lease.confirmed_success_count, set next_attempt_at=+72h, mirror Vacancy.used_count")
        would_do.append("SUCCESS: if apply_confirmed_success() returned False (no lease row) -> vacancy_repo.increment_used_count() fallback")
        would_do.append("SUCCESS: ensure_account_vacancy_cooldown(success_followup_cooldown_until)")
    if effects.increment_done:
        would_do.append("QUOTA: increment AccountDailyState.done_count")
    if status_value in {ResponseStatus.FAILED.value, ResponseStatus.ALREADY_RESPONDED.value}:
        would_do.append("FAILURE COOLDOWN: apply_failure_cooldown() (24h + end of MSK day)")
        would_do.append("FAILURE COOLDOWN: ensure_account_vacancy_cooldown(failure_cooldown_until)")
    if effects.error_type is not None:
        would_do.append(f"ERROR: response_error_repo.add(error_type={effects.error_type!r})")
        if effects.error_type == "unconfirmed" and getattr(result, "artifacts", None):
            would_do.append("ERROR: attach_artifacts(...) for unconfirmed")
    if effects.deactivate_vacancy:
        would_do.append("VACANCY: set Vacancy.is_actual=False (deactivate)")
    would_do.append(f"FINAL: mark_responded(status={status_value!r}) + commit()")

    cooldowns: dict[str, Optional[str]] = {}
    if effects.increment_used:
        cooldowns["success_next_attempt_at_would_be"] = _fmt_dt(success_followup_cooldown_until(now_utc))
        cooldowns["account_vacancy_success_cooldown_until_would_be"] = _fmt_dt(success_followup_cooldown_until(now_utc))
    if status_value in {ResponseStatus.FAILED.value, ResponseStatus.ALREADY_RESPONDED.value}:
        cooldowns["failure_next_attempt_at_would_be"] = _fmt_dt(failure_cooldown_until(now_utc))
        cooldowns["account_vacancy_failure_cooldown_until_would_be"] = _fmt_dt(failure_cooldown_until(now_utc))

    return {
        "account_id": account_id,
        "hh_id": hh_id,
        "status": status_value,
        "status_is_known_enum": known,
        "status_in_success_statuses": status_value in SUCCESS_STATUSES,
        "status_in_terminal_statuses": status_value in TERMINAL_STATUSES,
        "raw_status": raw_status,
        "transient": bool(getattr(result, "transient", False)),
        "error_type": getattr(result, "error_type", None),
        "details": getattr(result, "details", ""),
        "screenshot": getattr(result, "screenshot", None),
        "artifacts": getattr(result, "artifacts", None),
        "is_attempt_fact_status": is_attempt,
        "outcome_effects": asdict(effects),
        "cooldowns_would_be": cooldowns,
        "worker_would_do": would_do,
    }


def print_report(*, account_ctx: AccountContext, target: TargetVacancy, message: str, preflight: dict[str, Any], result: Any, plan: dict[str, Any]) -> None:
    """Print a full console report. This is the main artifact of the dry-run test."""
    sep = "=" * 80
    print(sep)
    print("HH WORKER RESPONSE DRY-RUN TEST")
    print(sep)
    print("mode: DRY RUN (no DB writes)")
    print(f"account_id: {account_ctx.account.id}")
    print(f"tg_username: {account_ctx.tg_username}")
    print(f"resume_id: {account_ctx.resume_id}")
    print(f"cookie_file: {account_ctx.cookie_file}")
    print(f"proxy: {account_ctx.proxy or {'direct': True}}")
    print(f"profile_key: {account_ctx.profile_key}")
    print(f"fingerprint_version: {getattr(account_ctx.fingerprint, 'version', None)}")
    print(f"target_hh_id: {target.hh_id}")
    print(f"target_url: {target.url}")
    print(f"target_title: {target.title}")
    print(f"target_source: {target.source}")
    print(sep)
    print("MESSAGE")
    print(sep)
    print(message)
    print(sep)
    print("DB PREFLIGHT (read-only)")
    print(sep)
    for k, v in preflight.items():
        print(f"{k}: {v}")
    print(sep)
    print("REAL RESPONSE RESULT")
    print(sep)
    print(f"status: {getattr(result, 'status', None)}")
    print(f"status_value: {getattr(getattr(result, 'status', None), 'value', getattr(result, 'status', None))}")
    print(f"raw_status: {getattr(result, 'raw_status', None)}")
    print(f"error_type: {getattr(result, 'error_type', None)}")
    print(f"details: {getattr(result, 'details', '')}")
    print(f"transient: {getattr(result, 'transient', False)}")
    print(f"screenshot: {getattr(result, 'screenshot', None)}")
    print(f"artifacts: {getattr(result, 'artifacts', None)}")
    print(sep)
    print("WORKER OUTCOME SIMULATION (no DB writes)")
    print(sep)
    for k in [
        "status",
        "status_is_known_enum",
        "status_in_success_statuses",
        "status_in_terminal_statuses",
        "raw_status",
        "transient",
        "error_type",
        "is_attempt_fact_status",
    ]:
        print(f"{k}: {plan.get(k)}")
    print("details:")
    print(plan.get("details") or "")
    print("outcome_effects:")
    for k, v in (plan.get("outcome_effects") or {}).items():
        print(f"  - {k}: {v}")
    print("cooldowns_would_be:")
    for k, v in (plan.get("cooldowns_would_be") or {}).items():
        print(f"  - {k}: {v}")
    print("worker_would_do:")
    for item in plan.get("worker_would_do") or []:
        print(f"  - {item}")
    print(sep)
    print("KNOWN STATUSES")
    print(sep)
    print(", ".join(s.value for s in ResponseStatus))
    print(sep)


async def run(args: argparse.Namespace) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(name)s - %(message)s")
    print_known_statuses()

    account_ctx = await load_account_context(args.account_id, no_proxy=args.no_proxy)
    target = await resolve_target(url=args.url, hh_id=args.hh_id, vacancy_name=args.vacancy_name)
    message = build_message(
        template_path=args.template,
        explicit_message=args.message,
        vacancy_name=target.title,
        tg_username=account_ctx.tg_username,
    )
    preflight = await read_only_preflight(account_ctx.account.id, target.hh_id)

    headless = not args.gui
    if args.headless:
        headless = True

    browser_manager = BrowserManager(headless=headless)
    result: Any = None
    try:
        await browser_manager.start()
        # Same context shape as worker (profile_key/fingerprint/proxy/cookies). No DB writes.
        context = await browser_manager.create_context(
            cookies_source=str(account_ctx.cookie_file),
            proxy=account_ctx.proxy,
            profile_key=account_ctx.profile_key,
            fingerprint=account_ctx.fingerprint,
        )
        service = HHResponseService()

        logger.info("Calling real HHResponseService.respond_to_vacancy() (no DB writes around it)")
        try:
            result = await service.respond_to_vacancy(
                vacancy_url=target.url,
                resume_id=account_ctx.resume_id,
                message=message,
                context=context,
            )
        except Exception as e:
            # Mirror worker exception -> transient failure handling decision (dry-run only).
            logger.exception("Exception during respond_to_vacancy (worker would treat as transient failure)")
            result = type(
                "SyntheticResult",
                (),
                {
                    "status": ResponseStatus.FAILED,
                    "raw_status": "exception",
                    "error_type": "exception",
                    "details": str(e),
                    "transient": True,
                    "screenshot": None,
                    "artifacts": None,
                },
            )()
    finally:
        await browser_manager.stop()

    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    plan = simulate_worker_outcome(account_id=account_ctx.account.id, hh_id=target.hh_id, result=result, now_utc=now_utc)
    print_report(account_ctx=account_ctx, target=target, message=message, preflight=preflight, result=result, plan=plan)

    # Explicit non-zero on unknown status contract to make manual test noticeable.
    if not plan["status_is_known_enum"]:
        logger.error("Unknown status value received: %r", plan["status"])
        return 2
    return 0


def main() -> None:
    args = parse_args()
    try:
        raise SystemExit(asyncio.run(run(args)))
    except KeyboardInterrupt:
        logger.warning("Interrupted by user")
        raise SystemExit(130)


if __name__ == "__main__":
    main()
