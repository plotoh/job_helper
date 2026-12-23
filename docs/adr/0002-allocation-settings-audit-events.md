# #13: Настройки распределения, аудит и события allocation (pre-spec hardening)

## Статус
Принято (реализация issue #13), 2026-12-23.

## Контекст
Issue #12/#28/#30 реализовали runtime-распределение (daily buckets, reserve TTL, atomic claim). Для #14 нужны управляемые настройки и история изменений/распределения. Pre-spec hardening #13 зафиксировал границы, чтобы не менять инварианты #11/#12.

## Решение
- `account_allocation_settings` (per-account): `account_id` PK/FK, `daily_limit` nullable int, `created_at/updated_at` naive UTC, `updated_by`. `daily_limit` применяется только при создании `AccountDailyState` на новый MSK-день; текущий день не меняется.
- `global_allocation_settings` (singleton id=1): `secondary_allocation_percent`, `tertiary_allocation_percent`, `reserve_ttl_days`, timestamps, `updated_by`. Используется `ensure_daily_buckets()` со следующего прохода; fallback — config/env. Существующие `existing_assigned`/active reserve не пересчитываются.
- `account_allocation_audit` append-only: old/new JSON, actor, account_id nullable, entity, comment, created_at. Пишется на каждое сохранение настроек; не пишется при невалидном запросе.
- `allocation_events` append-only: события `bucket_assign`, `bucket_release`, `reserve_expire` (и резервные типы для #14) с hh_id/bucket/date/payload. История до #13 не backfill-ится.
- Валидация: secondary 30..40, tertiary 30..40, reserve=100-sec-ter 20..40, TTL 7..14, daily_limit целое 0..100000 или null.
- Preview/UI: read-only расчёт на текущий MSK-день (effective limit, done_count, remaining, bucket counts/targets/share); сохранение отдельной кнопкой.
- Несоответствие issue #13 body (per-account percent/enabled/guardrails 83-176/35-74) vs pre-spec hardening: реализация следует pre-spec hardening комментарию (источник истины перед стартом). Guardrails из body не навязываются как per-account percent-схема.

## Инварианты (не менять)
- Кулдауны #11, MAX_USES_PER_VACANCY, confirmed_success_count source of truth, legacy used_count mirror, unconfirmed/manual_review блокировки.
- Claim атомарный `UPDATE ... WHERE ... RETURNING`.
- Reserve formation-day guard и TTL semantics #12.

## Последствия
- #14 может строить метрики по `allocation_events`/audit с даты внедрения.
- UI/API позволяют управлять лимитами и глобальными процентами/TTL без ручного SQL.

## ????????? (????? #13 / pre-spec #14)
- ???????? `actor` ??? audit: `payload.actor or "web-ui"` (web API); ???????? ??????????? ? settings row ? audit row.
- ??? `account_allocation_audit`/`allocation_events` ? app-???? ??? update/delete ????? (append-only).
- `reserve_taken` ?? ????????? ???????? ?? `allocation_events` (claim ?? ????? ???????); ??????? approximation ????????????? ? ADR-0003.
- ensure_daily_buckets() сериализуется per MSK day через PostgreSQL advisory xact lock (pg_advisory_xact_lock(day)) для защиты от конкурентного over-assignment (#31). В SQLite блокировка не применяется (ограничение: однописцовая модель; конкурентные in-process writers не поддерживаются). Lock берётся до snapshot/mutations и держится до конца транзакции, поэтому покрывает и claim-выбор (select_and_claim, commit=False) в том же проходе.
