# Архитектура Job Helper (карта проекта)

Одностраничная карта текущей реализации multi-account distribution / allocation. Не дублирует ADR — детали решений см. в ADR-индексе ниже.

## 1. Поток одного цикла

```text
[Worker.start]
  -> init_db() + BrowserManager.start()
  -> parsing context + ParsingScheduler.run() + force-parsing loop
  -> (если RESPONSES_ENABLED) account workers: AccountWorker.run() на аккаунт
  -> daily-planner loop / maintenance loop / heartbeat / cookie-watch / alerts loop

[Daily planner loop] (каждые сутки ~00:05 MSK)
  -> ensure_daily_state(...) для каждого enabled аккаунта
     - берёт daily_limit из account_allocation_settings (issue #13), иначе random из config
     - создаёт AccountDailyState(date=MSK today, status=pending, pauses, done_count=0)
  -> cleanup_old_vacancies()

[AccountWorker.run iteration]
  -> reload account/settings; проверить browser/context/auth pause/work window/pauses
  -> ensure_daily_state(..., status='active') для сегодня (MSK)
  -> claim_specific_vacancy(session, account_id, now_utc, commit=True)
       1. ensure_daily_buckets(now): advisory lock на MSK-день (PG, #31) + release_expired_reserve() + release stale non-reserve buckets прошлых MSK-дней
       2. построить global pool (actual, used_count < MAX_USES_PER_VACANCY, есть lease,
          нет unconfirmed anywhere, нет manual_review, нет next_attempt_at>now,
          нет confirmed_success_count>=MAX_USES_PER_VACANCY, не заблокировано cooldown/terminal для текущего аккаунта)
       3. назначить bucket'ы на today (MSK): primary/secondary/tertiary/reserve по effective % (DB global settings -> config)
          с учётом remaining лимита/уже назначенных today; active reserve не reshuffle
       4. атомарный claim: UPDATE vacancy_lease ... WHERE hh_id IN candidates AND claim свободен
          AND next_attempt_at <= now AND лимиты/гварды ... RETURNING hh_id
  -> record_attempt() (attempt_count++, last_attempt_at/account) + heartbeat_claim во время обработки
  -> Playwright apply (HHResponseService)
  -> outcome:
       confirmed success -> apply_confirmed_success() (confirmed_success_count source of truth, legacy used_count mirror, 72h cooldown)
       failure          -> apply_failure_cooldown() (24h + end of MSK day)
       unconfirmed      -> manual_review flow / no silent success
     finally: release_claim() снимает 30-60 min claim lease

[Alerts loop] (каждые 300s)
  -> dispatch_alerts(session, commit=True)
     - selector_breaker_drift (open response breaker OR layout_drift threshold/window)
     - unconfirmed_share (share + min attempts window)
     - cooldown+dedup через alert_state; TelegramNotifier no-op если не настроен
```

## 2. Таблицы и их роль

| Таблица | Роль |
|---|---|
| `vacancies` | Глобальный пул вакансий (hh_id, score, is_actual, used_count legacy mirror, timestamps). |
| `accounts` | Аккаунты HH (enabled, resume/profile/proxy/auth state). |
| `account_daily_state` | Состояние аккаунта на MSK-день: `daily_limit`, `done_count`, pauses/status/manual_override. Создаётся на новый день. |
| `account_vacancy` | Факт/статус отклика аккаунта по вакансии (`responded`, `response_status`, `response_date`, `response_text`); уникальность `(account_id, hh_id)`. |
| `vacancy_lease` | Координация пула/распределения (#9/#10/#12): bucket+bucket_date_msk+reserved_until, короткий claim (`claimed_by_account_id/claimed_at/claim_lease_until`), `next_attempt_at`, `attempt_count`, `confirmed_success_count` (source of truth), manual review поля. |
| `account_allocation_settings` | Per-account настройки allocation (#13): `daily_limit` (nullable). Применяется при создании `AccountDailyState` нового MSK-дня. |
| `global_allocation_settings` | Singleton (`id=1`) глобальных настроек (#13): проценты secondary/tertiary, `reserve_ttl_days`. Runtime fallback — config/env. |
| `account_allocation_audit` | Append-only аудит изменений allocation settings (#13): actor/entity/old_value/new_value/comment/created_at. |
| `allocation_events` | Append-only события распределения (#13/#14): `bucket_assign`, `bucket_release`, `reserve_expire` (+ payload). Источник для метрик #14. |
| `alert_state` | Состояние анти-спама алертов (#14): `alert_type` PK, `dedup_key`, `last_sent_at`, `cooldown_until`, `last_payload`. |
| `selector_breakers` | Circuit breaker по подсистемам/селекторам (в т.ч. `response`/layout drift), используется в метриках/алертах. |
| `response_errors` | Ошибки откликов (в т.ч. `layout_drift`) для метрик/алертов. |

Миграции: `0010_vacancy_lease.py` (lease + backfill unassigned), `0011_alloc_settings.py` (settings+audit+events), `0012_alert_state.py` (alert_state + индексы метрик).

## 3. Инварианты #11/#12 (список)

- Нет двойного активного claim: claim атомарный через `UPDATE ... WHERE ... RETURNING` с guard на свободный/истёкший lease и ограничения пула.
- `MAX_USES_PER_VACANCY` считается по подтверждённым успехам: source of truth — `VacancyLease.confirmed_success_count`; `Vacancy.used_count` — legacy mirror.
- Cooldown после confirmed success: 72ч (`SUCCESS_FOLLOWUP_COOLDOWN_HOURS`), запись в `AccountVacancy` + `next_attempt_at`.
- Cooldown после failure: `24h + end of MSK day` (`failure_cooldown_until`), применяется к lease/next_attempt_at.
- `unconfirmed` / manual review не считаются silent success и не повышают confirmed success count.
- Reserve: формируется/назначается daily bucket логикой; до конца MSK-дня формирования не выдаётся (formation-day guard); TTL 7..14 дней; expired reserve возвращается в пул как `unassigned` + событие `reserve_expire`.
- Daily buckets по MSK-дню: stale non-reserve buckets прошлого дня сбрасываются; активный reserve не reshuffle-ится.
- Allocation settings/audit/events — append-only на уровне app (нет update/delete путей для audit/events); изменение настроек пишет audit row.

## 4. Где смотреть код (файл → функция)

| Файл | Функция/точка | Назначение |
|---|---|---|
| `app/scheduler/worker.py` | `Worker.start`, `_daily_planner_loop`, `_alerts_loop`, `_maintenance_loop` | Оркестрация процессов, планировщик дня, алерты, maintenance. |
| `app/scheduler/daily_planner.py` | `generate_daily_limit`, `generate_pauses`, `ensure_daily_state` | Генерация/создание `AccountDailyState` на новый MSK-день (учитывает per-account daily_limit). |
| `app/scheduler/account_worker.py` | `AccountWorker.run/_run_iteration`, вызовы `claim_specific_vacancy/record_attempt/heartbeat_claim/apply_* /release_claim` | Цикл аккаунта: claim -> apply -> outcome -> release. |
| `app/vacancy_claim.py` | `ensure_daily_buckets`, `release_expired_reserve`, `claim_specific_vacancy`, `record_attempt`, `heartbeat_claim`, `release_claim`, `apply_confirmed_success`, `apply_failure_cooldown` | Ядро распределения/claim/lease/cooldown/success accounting. |
| `app/allocation_settings.py` | `validate_*`, `get_effective_global_allocation`, `upsert_global_allocation_settings`, `upsert_account_allocation_setting` | Валидация/чтение/запись настроек allocation + audit. |
| `app/allocation_metrics.py` | `compute_allocation_metrics` | Read-only агрегаты метрик за 14 MSK-дней (approximation помечены). |
| `app/allocation_alerts.py` | `evaluate_*`, `dispatch_alerts` | Оценка drift/unconfirmed алертов, cooldown+dedup в `alert_state`. |
| `app/bot/notifier.py` | `TelegramNotifier.send_message/is_configured` | Минимальный Telegram notifier (no-op без конфигурации). |
| `app/web/routes/allocation.py` | settings/preview/audit endpoints | UI/API настроек allocation (#13), preview read-only. |
| `app/web/routes/metrics.py` | `get_allocation_metrics` | API метрик для dashboard. |
| `app/db/models.py` | `VacancyLease`, `AccountDailyState`, `AllocationEvent`, `AlertState`, settings/audit модели | ORM-схема и индексы. |

## 5. ADR-индекс

- `docs/adr/0001-multi-account-vacancy-selection.md` — multi-account selection/claim/lease/cooldowns, source of truth по подтверждённым успехам, follow-up #38 (debt #11 recovery policy).
- `docs/adr/0002-allocation-settings-audit-events.md` — настройки allocation, audit, allocation_events, границы ответственности (#13, pre-spec hardening).
- `docs/adr/0003-allocation-metrics-alerts.md` — формулы метрик, approximation, алерты/cooldown/dedup, границы истории (#14).

## 6. Open tech debt / известные ограничения

- **#31** — закрыт (PR #42): `ensure_daily_buckets()` сериализуется per-MSK-day advisory lock на PostgreSQL; на SQLite остаётся no-op (single-writer).
- **Долг #11 (#38)** — закрыт (PR #44): `apply_confirmed_success()` при битом/manual отсутствии lease-row восстанавливает `vacancy_lease` (`confirmed_success_count=max(legacy used_count,0)+1`, `next_attempt_at=now+72h`, mirror `Vacancy.used_count`); worker пишет per-account `AccountVacancy.cooldown_until` даже если AV-строки ещё нет до `mark_responded()`.
- **Наблюдения аудита #14** (не code-fix в этом PR):
  - `alert_state` upsert не атомарный (`get+insert/update+flush`) — теоретическая гонка при нескольких воркерах; сейчас loop один.
  - Нет cleanup/retention для `alert_state` (не критично: 1 строка на alert_type).
  - Alerts loop без jitter/backoff (фикс. 300s), не ограничен “только prod” (но отправка no-op при disabled/not configured).
  - Нет отдельных тестов на fallback-цепочку underfill target (audit->db_current->config), на `reserve->expire->reassign->take`, на конкурентный dispatch, на unit no-op/один HTTP вызов notifier.
  - Индекс `ix_account_vacancy_account_status_date` не совпадает с текущими aggregate-запросами metrics (фильтр без `account_id`); `AccountDailyState` без отдельного индекса по `date` (есть UNIQUE(account_id,date)).
- **Approximation/оценки метрик #14**:
  - `reserve_taken` — approximation (нет claim-события; корреляция по response после reserve assign без expire/release в интервале; hh_id reuse возможен).
  - `underfill` — оценка (snapshot процентов по audit/db/config; R = фактический sec+ter+reserve assigned day).
  - `coverage` — approximation (actual vacancy с terminal response в окне или bucket_assign в окне).
  - История до внедрения #13 не восстанавливается; backfill не делался.

## 7. Контрольные вопросы (самопроверка)

1. Почему `confirmed_success_count` в `vacancy_lease` считается source of truth, а `vacancies.used_count` нельзя использовать как единственный счётчик лимита?
2. Что произойдёт с reserve-вакансией, если TTL истёк сегодня, и почему она не должна немедленно снова попасть в reserve в том же проходе?
3. Какие метрики/алерты в #14 являются точными, а какие — approximation/оценка, и где зафиксированы формулы/ограничения?
