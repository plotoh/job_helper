#!/usr/bin/env python3
"""
Ручной dry-run тест механики отклика (account-aware, без записей в БД).

Скрипт повторяет ключевой путь worker-а (_do_response outcome path):
- берет контекст аккаунта (cookies/proxy/resume/profile/fingerprint) как worker;
- выполняет реальный HHResponseService.respond_to_vacancy();
- прогоняет те же ветки классификации результата:
  - transient/exception ветка отдельно (как _handle_transient_failure),
  - normal outcome ветка (outcome_effects, is_attempt_fact_status, cooldown calculators);
- печатает все статусы и "would-do" действия воркера в консоль.

ВАЖНО: dry-run — никаких записей в БД не делается (нет mark_responded/record_attempt/
apply_* /increment_done/insert error/commit). Читаются только read-only данные из БД.
Браузерный профиль на диске может создаваться так же, как в BrowserManager (не DB side effect).

Опции запуска (CLI):
  --account-id ID          (обязательно) tg_id аккаунта из БД
  --url URL                URL вакансии (https://hh.ru/vacancy/...)
  --hh-id ID               HH ID вакансии (альтернатива --url)
  --gui                    показать браузер (не headless)
  --headless               запустить headless (явно; по умолчанию и так headless)
  --no-proxy               отключить proxy аккаунта/глобальный proxy
  --allow-disabled         разрешить запуск для отключённого аккаунта (по умолчанию ошибка)
  --message TEXT           отправить готовый текст вместо шаблона
  --template PATH          путь к шаблону сообщения (по умолчанию MESSAGE_TEMPLATE_FILE)
  --vacancy-name NAME      имя вакансии для подстановки в шаблон
  --help                   показать help

Примечания по CLI:
  - --gui и --headless взаимоисключающие.
  - --url и --hh-id взаимоисключающие (нужно указать ровно один).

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

from sqlalchemy import func, select

# Ensure project root is importable when run as script.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.config import settings  # noqa: E402
from app.db import AsyncSessionLocal  # noqa: E402
from app.db.models import (  # noqa: E402
    Account,
    AccountDailyState,
    AccountVacancy,
    ResponseError,
    Vacancy,
    VacancyLease,
)
from app.hh_client.browser_manager import BrowserManager  # noqa: E402
from app.hh_client.hh_response import HHResponseService  # noqa: E402
from app.hh_client.message_generator import generate_message  # noqa: E402
from app.hh_client.response_status import (  # noqa: E402
    PENDING_STATUS,
    SUCCESS_STATUSES,
    TERMINAL_STATUSES,
    ResponseStatus,
)
from app.scheduler.response_outcome import outcome_effects  # noqa: E402
from app.utils.proxy_utils import build_proxy_dict  # noqa: E402
from app.utils.time_utils import msk_today  # noqa: E402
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
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--gui", action="store_true", help="Run browser with GUI")
    mode.add_argument("--headless", action="store_true", help="Force headless mode (default)")
    parser.add_argument("--no-proxy", action="store_true", help="Disable account/global proxy")
    parser.add_argument("--allow-disabled", action="store_true", help="Allow disabled account (default: error)")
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
    """Normalize account tg_username like worker (_do_response).

    Worker reference: app/scheduler/account_worker.py:803-806
    (uses account.tg_username or settings.TG_USERNAME; we intentionally do NOT
    fallback to settings in account-aware mode, see load_account_context).
    """
    tg = (value or "").strip()
    if tg and not tg.startswith("@"):
        tg = f"@{tg}"
    return tg


async def load_account_context(account_id: int, *, no_proxy: bool, allow_disabled: bool) -> AccountContext:
    """Read-only account load + worker-like browser context inputs."""
    async with AsyncSessionLocal() as session:
        account = (
            await session.execute(select(Account).where(Account.id == account_id))
        ).scalar_one_or_none()
    if account is None:
        raise RuntimeError(f"Account {account_id} not found in DB")
    if not account.is_enabled and not allow_disabled:
        raise RuntimeError(
            f"Account {account_id} is disabled (is_enabled=False). "
            "Use --allow-disabled only if you intentionally want a manual dry-run."
        )
    if not account.resume_id:
        raise RuntimeError(f"Account {account_id} has empty resume_id; cannot run response test")

    cookie_name = (account.tg_username or "").lstrip("@").strip()
    if not cookie_name:
        raise RuntimeError(
            f"Account {account_id} has empty tg_username; cannot resolve cookies file. "
            "Account-aware mode does not fallback to settings.TG_USERNAME."
        )

    # Cookie path convention matches worker:
    # app/scheduler/worker.py:196-198, 223-225 -> COOKIES_DIR / f"{acc.tg_username}.txt"
    cookie_file = Path(settings.COOKIES_DIR) / f"{account.tg_username}.txt"
    if not cookie_file.exists():
        raise RuntimeError(f"Cookies file not found: {cookie_file}")

    # Same proxy source as worker: per-account proxy or global fallback via build_proxy_dict().
    # Worker reference: app/scheduler/worker.py:231-239.
    proxy = None if no_proxy else build_proxy_dict(account)

    # Same fingerprint inputs as worker, but NO DB write (dry-run).
    # Worker reference: app/scheduler/worker.py:128-176 (_prepare_account_profile).
    profile_key = f"account-{account.id}"
    browser_manager = BrowserManager(headless=True)
    fingerprint, refrozen = browser_manager.resolve_profile_fingerprint(
        profile_key,
        seed=f"account:{account.id}",
        stored_version=account.profile_version,
        stored_fingerprint=account.profile_fingerprint,
    )

    tg_username = _normalize_tg_username(account.tg_username)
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
    """Build message like worker: generate_message(template, context).

    Worker reference: app/scheduler/account_worker.py:803-808.
    """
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
    today = msk_today()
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
        daily = (
            await session.execute(
                select(AccountDailyState).where(
                    AccountDailyState.account_id == account_id,
                    AccountDailyState.date == today,
                )
            )
        ).scalar_one_or_none()
        error_count = (
            await session.execute(
                select(func.count()).select_from(ResponseError).where(
                    ResponseError.account_id == account_id,
                    ResponseError.vacancy_id == hh_id,
                )
            )
        ).scalar_one()

    return {
        "today_msk": str(today),
        "daily_state": None
        if daily is None
        else {
            "daily_limit": daily.daily_limit,
            "done_count": daily.done_count,
            "remaining": (None if daily.daily_limit is None else max(0, int(daily.daily_limit) - int(daily.done_count or 0))),
            "status": daily.status,
            "pause_until": _fmt_dt(daily.pause_until),
            "manual_override": bool(getattr(daily, "manual_override", False)),
        },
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
        "response_error_count_for_account_vacancy": int(error_count or 0),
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


def _status_from_result(result: Any) -> tuple[Optional[ResponseStatus], str, Optional[str]]:
    """Extract normalized status, raw status, and mismatch warning."""
    raw = getattr(result, "raw_status", None)
    status = getattr(result, "status", None)
    if isinstance(status, ResponseStatus):
        status_value = status.value
    else:
        status_value = str(status)
    raw_status = status_value if raw is None else str(raw)
    warning = None
    if raw is not None and str(raw) != status_value:
        warning = f"raw_status != normalized status: raw={raw!r} normalized={status_value!r}"
    if status_value not in {s.value for s in ResponseStatus}:
        warning = (warning + "; " if warning else "") + f"status not in ResponseStatus enum: {status_value!r}"
    return (status if isinstance(status, ResponseStatus) else None), raw_status, warning
def simulate_transient_outcome(
    *,
    account_id: int,
    hh_id: str,
    result: Any,
    now_utc: datetime,
    previous_error_count: int,
    source: str,
) -> dict[str, Any]:
    """Mirror worker transient/exception handling (dry-run, no DB writes).

    Worker references:
    - app/scheduler/account_worker.py:828-857 (exception + transient branches in _do_response)
    - app/scheduler/account_worker.py:493-567 (_handle_transient_failure)
    - app/scheduler/account_worker.py:569-605 (_stop_for_auth_review decision)
    """
    status_enum, raw_status, mismatch_warning = _status_from_result(result)
    status_value = status_enum.value if status_enum is not None else str(getattr(result, "status", "unknown"))
    known = status_value in {s.value for s in ResponseStatus}
    error_type = getattr(result, "error_type", None) or "exception"
    details = getattr(result, "details", "") or ""

    # Mirror _handle_transient_failure decision.
    max_attempts = 2 if error_type == "auth_unknown" else int(settings.MAX_RESPONSE_ATTEMPTS)
    attempts_after = int(previous_error_count) + 1
    exhausted = attempts_after >= max_attempts
    if error_type == "auth_unknown":
        retry_status = PENDING_STATUS
    elif not exhausted:
        retry_status = PENDING_STATUS
    else:
        retry_status = ResponseStatus.FAILED.value

    would_do = [
        f"TRANSIENT PATH ({source}): worker does NOT run normal outcome_effects/apply_success/apply_failure cooldown path; it returns early after _handle_transient_failure().",
        "TRANSIENT: response_error_repo.add(error_type, details) (dry-run: not called)",
        f"TRANSIENT: count previous errors for same (account,vacancy,error_type) = {previous_error_count}; attempts_after_this = {attempts_after}/{max_attempts}; exhausted={exhausted}",
        f"TRANSIENT: mark_responded(status={retry_status!r}) (dry-run: not called)",
    ]
    if is_attempt_fact_status(retry_status):
        would_do.append("TRANSIENT: record_attempt() because retry_status is attempt-fact (FAILED) (dry-run: not called)")
    else:
        would_do.append("TRANSIENT: release_claim() because retry_status is pending/non-attempt (dry-run: not called)")
    would_do.append("TRANSIENT: commit() (dry-run: not called)")
    would_do.append("TRANSIENT: log response with retry_status/details (dry-run: not called)")

    if source == "result.transient":
        if error_type == "auth_unknown":
            would_do.append("TRANSIENT: auth_failures += 1 (in-memory worker state)")
            would_do.append("TRANSIENT: if exhausted or auth_failures >= 3 -> _stop_for_auth_review() (pause account, manual override reset) (dry-run: not called)")
        else:
            would_do.append("TRANSIENT: no auth pause branch (only auth_unknown branch in worker)")
    else:
        would_do.append("EXCEPTION: worker catches exception, calls _handle_transient_failure(error_type='exception') and returns (no auth_unknown pause branch)")

    return {
        "account_id": account_id,
        "hh_id": hh_id,
        "branch": "transient_exception",
        "transient_source": source,
        "status": status_value,
        "status_is_known_enum": known,
        "status_in_success_statuses": status_value in SUCCESS_STATUSES,
        "status_in_terminal_statuses": status_value in TERMINAL_STATUSES,
        "raw_status": raw_status,
        "raw_status_warning": mismatch_warning,
        "transient": True,
        "error_type": error_type,
        "details": details,
        "screenshot": getattr(result, "screenshot", None),
        "artifacts": getattr(result, "artifacts", None),
        "is_attempt_fact_status": False,
        "outcome_effects": None,
        "cooldowns_would_be": {},
        "transient_decision": {
            "previous_error_count_read_only": previous_error_count,
            "max_attempts": max_attempts,
            "attempts_after_this": attempts_after,
            "exhausted": exhausted,
            "retry_status": retry_status,
            "retry_status_is_attempt_fact": is_attempt_fact_status(retry_status),
        },
        "worker_would_do": would_do,
    }


def simulate_normal_outcome(*, account_id: int, hh_id: str, result: Any, now_utc: datetime) -> dict[str, Any]:
    """Mirror AccountWorker._do_response normal (non-transient) outcome decisions without DB writes.

    Worker reference: app/scheduler/account_worker.py:858-976 (normal path after transient return).
    """
    status_enum, raw_status, mismatch_warning = _status_from_result(result)
    status_value = status_enum.value if status_enum is not None else str(getattr(result, "status", "unknown"))
    known = status_value in {s.value for s in ResponseStatus}

    effects = outcome_effects(status_value, raw_status=raw_status, details=getattr(result, "details", ""))
    is_attempt = is_attempt_fact_status(status_value)

    would_do: list[str] = []
    # Worker pre-step (before real response) in _do_response.
    would_do.append("BEFORE APPLY (worker): claim_specific_vacancy(commit=False) + mark_responded(status='pending', commit=True)")
    would_do.append("BEFORE APPLY (worker): heartbeat_claim() loop while response is in progress")
    would_do.append("NORMAL PATH: result.transient is false -> worker continues to outcome handling")
    if status_value != ResponseStatus.AUTH_REQUIRED.value:
        would_do.append("NORMAL PATH: auth_failures = 0 (in-memory worker state; no DB write)")
    else:
        would_do.append("NORMAL PATH: status is auth_required -> auth_failures is NOT reset here")
    if mismatch_warning:
        would_do.append(f"WARNING: {mismatch_warning}")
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
        "branch": "normal_outcome",
        "transient_source": None,
        "status": status_value,
        "status_is_known_enum": known,
        "status_in_success_statuses": status_value in SUCCESS_STATUSES,
        "status_in_terminal_statuses": status_value in TERMINAL_STATUSES,
        "raw_status": raw_status,
        "raw_status_warning": mismatch_warning,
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
        "branch",
        "transient_source",
        "status",
        "status_is_known_enum",
        "status_in_success_statuses",
        "status_in_terminal_statuses",
        "raw_status",
        "raw_status_warning",
        "transient",
        "error_type",
        "is_attempt_fact_status",
    ]:
        print(f"{k}: {plan.get(k)}")
    print("details:")
    print(plan.get("details") or "")
    print("outcome_effects:")
    outcome = plan.get("outcome_effects")
    if outcome is None:
        print("  - <none: transient/exception branch; worker returns early>")
    else:
        for k, v in outcome.items():
            print(f"  - {k}: {v}")
    print("transient_decision:")
    transient_decision = plan.get("transient_decision")
    if transient_decision is None:
        print("  - <none: normal outcome branch>")
    else:
        for k, v in transient_decision.items():
            print(f"  - {k}: {v}")
    print("cooldowns_would_be:")
    cooldowns = plan.get("cooldowns_would_be") or {}
    if not cooldowns:
        print("  - <none>")
    else:
        for k, v in cooldowns.items():
            print(f"  - {k}: {v}")
    print("worker_would_do:")
    for item in plan.get("worker_would_do") or []:
        print(f"  - {item}")
    print(sep)
    print("KNOWN STATUSES")
    print(sep)
    print(", ".join(s.value for s in ResponseStatus))
    print(sep)


async def _read_only_transient_error_count(account_id: int, hh_id: str, error_type: str) -> int:
    """Read-only count used to explain _handle_transient_failure retry decision."""
    async with AsyncSessionLocal() as session:
        count = (
            await session.execute(
                select(func.count()).select_from(ResponseError).where(
                    ResponseError.account_id == account_id,
                    ResponseError.vacancy_id == hh_id,
                    ResponseError.error_type == error_type,
                )
            )
        ).scalar_one()
    return int(count or 0)


async def run(args: argparse.Namespace) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(name)s - %(message)s")
    print_known_statuses()

    account_ctx = await load_account_context(
        args.account_id,
        no_proxy=args.no_proxy,
        allow_disabled=args.allow_disabled,
    )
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
    exception_source: Optional[str] = None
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
            # Mirror worker exception path: _handle_transient_failure(error_type='exception') then return.
            # Worker reference: app/scheduler/account_worker.py:828-839.
            logger.exception("Exception during respond_to_vacancy (worker would treat as transient failure)")
            exception_source = "exception"
            result = type(
                "SyntheticResult",
                (),
                {
                    "status": ResponseStatus.FAILED,  # placeholder; worker does not use normal outcome path here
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
    if bool(getattr(result, "transient", False)):
        source = exception_source or "result.transient"
        error_type = getattr(result, "error_type", None) or "exception"
        previous_error_count = await _read_only_transient_error_count(account_ctx.account.id, target.hh_id, str(error_type))
        plan = simulate_transient_outcome(
            account_id=account_ctx.account.id,
            hh_id=target.hh_id,
            result=result,
            now_utc=now_utc,
            previous_error_count=previous_error_count,
            source=source,
        )
    else:
        plan = simulate_normal_outcome(
            account_id=account_ctx.account.id,
            hh_id=target.hh_id,
            result=result,
            now_utc=now_utc,
        )

    # Explicit warning for raw_status mismatch / unknown status.
    if plan.get("raw_status_warning"):
        logger.warning("%s", plan["raw_status_warning"])
        print(f"WARNING: {plan['raw_status_warning']}")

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
