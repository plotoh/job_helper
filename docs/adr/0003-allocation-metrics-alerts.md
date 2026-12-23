# #14: Метрики распределения, алерты дрейфа/unconfirmed (pre-spec)

## Контекст
Issue #14 (parent #1). После #13 появились `allocation_events` / audit настроек, но не было read-only метрик и алертов. Pre-spec #14 + уточнение по итогам аудита #13 — источник решений.

## Решение

### История и окно
- Окно: 14 календарных MSK-дней включая сегодня (`today_msk-13 .. today_msk`).
- Время в БД: naive UTC. Границы MSK-дней переводятся в UTC naive для фильтрации `AccountVacancy.response_date`.
- История до внедрения #13 не восстанавливается, backfill не делается. UI показывает пометку и время первого события.

### Формулы метрик
- `assigned(bucket, day)` = `count(allocation_events where event_type='bucket_assign' and bucket_date_msk=day and bucket=...)`.
- `reserve_created(day)` = `count(bucket_assign, bucket='reserve', bucket_date_msk=day)`.
- `reserve_expired(day)` = `count(event_type='reserve_expire', bucket_date_msk=day)`.
- `reserve_released(day)` = `count(event_type='bucket_release', bucket='reserve', bucket_date_msk=day)` (для текущего кода обычно 0; TTL-expire фиксируется как `reserve_expire`).
- `reserve_taken(day)` = **approximation**: число reserve-assign событий (`bucket='reserve'`, day) для hh_id, у которых есть последующий терминальный `AccountVacancy.response_status` с `response_date >= assign.created_at` и нет `reserve_expire/bucket_release` для того же hh_id в интервале `[assign.created_at, response_date]`. Ограничение: hh_id может переиспользоваться после release; метрика помечена как approximation в UI/ADR.
- `underfill(bucket, day)` = **оценка**: `max(0, target - assigned)`. `R = assigned_secondary + assigned_tertiary + assigned_reserve` за день. Target sec/ter/reserve считается floor-долями от R по процентам (snapshot: последний `global_allocation_settings` audit до конца MSK-дня, иначе текущие DB settings, иначе config). Остаток округления относится к reserve (`reserve = R - sec_target - ter_target`). Primary underfill не считается (нет исторического снимка доступного пула).
- `usage/remaining` = из `AccountDailyState` по MSK-дню (`daily_limit`, `done_count`, `remaining=max(0,limit-done)`).
- `success/failed/unconfirmed` = по `AccountVacancy.response_date` (MSK-день) и terminal статусам (`success/wo_soprovod/manual_confirmed`, `failed`, `unconfirmed`).
- `coverage` = `covered_actual / actual_total` (approximation), где `actual_total` — текущие `vacancies.is_actual=true`; `covered_actual` — actual вакансии с terminal `AccountVacancy` в окне или `bucket_assign` в окне.

### Алерты
- Канал: Telegram notifier (`app/bot/notifier.py`). Если notifier/токен/chat не настроены, отправка no-op; состояние не спамит.
- `selector_breaker_drift` (отдельный): срабатывает при открытом `SelectorBreaker(subsystem='response', status='open')` ИЛИ при `layout_drift` ошибках в `response_errors` >= `ALERT_DRIFT_LAYOUT_THRESHOLD` за `ALERT_DRIFT_WINDOW_MINUTES` (default 15). Немедленно по факту условия.
- `unconfirmed_share` (отдельный): срабатывает если `unconfirmed / terminal_total > ALERT_UNCONFIRMED_SHARE_THRESHOLD` (default 0.10) при `terminal_total >= ALERT_UNCONFIRMED_MIN_ATTEMPTS` (default 5) за `ALERT_UNCONFIRMED_WINDOW_HOURS` (default 24).
- Анти-спам: cooldown на тип алерта (`ALERT_COOLDOWN_MINUTES`, default 60) + дедупликация по ключу условия в `alert_state`. Повторная отправка не происходит при том же ключе условия (после рестарта тоже, т.к. state в БД) и/или пока активен cooldown.

### Хранение cooldown
- Таблица `alert_state` (PK `alert_type`, `dedup_key`, `last_sent_at`, `cooldown_until`, `last_payload`, `updated_at`), migration `0012_alert_state` (SQLite+PG).

### Аудит #13 (наблюдения)
- `POST /api/allocation-settings/preview` read-only (rollback, без commit/ensure_daily_buckets/create AccountDailyState) — добавлен HTTP регрессионный тест.
- Actor для allocation audit: `payload.actor or "web-ui"` (`app/web/routes/allocation.py`), сохраняется в settings/audit.
- Update/delete путей для `account_allocation_audit`/`allocation_events` в app-коде нет (только append).

### Границы
- Claim-логика #12 не менялась.
- Настройки/валидация #13 не менялись (только чтение).
- Claim-событие не добавлялось.
- Backfill истории не делался.

- Upsert `alert_state` выполняется атомарно (`INSERT ... ON CONFLICT(alert_type) DO UPDATE ... WHERE cooldown/dedup`) для защиты от двойной отправки при конкурентных dispatch-вызовах; при неуспешной отправке claim освобождается (cooldown не расходуется).

- At-least-once: если Telegram принял сообщение, но ответ потерян/клиент упал до фиксации результата, возможен повтор после retry/release claim; cooldown/dedup в lert_state минимизируют дубли, но не дают exactly-once.
- _release_failed_claim выполняет условный UPDATE ... WHERE last_sent_at=claimed_at AND dedup_key=... (атомарный release только своей claim).
- lert_state retention/cleanup не требуется сейчас: 1 строка на lert_type (рост O(1) по числу типов алертов).
- Notifier: no-op при disabled/not configured; rate limit Telegram API отдельно не реализован (достаточны cooldown+dedup+низкая периодичность 5 мин). Unit-тесты покрывают no-op и один HTTP-вызов.
- Alerts loop: фиксированный base interval 300s + небольшой jitter и backoff на ошибках; запуск во всех режимах допустим, т.к. notifier no-op при disabled/not configured.
- Метрики: 
eserve_taken исключает только reserve-related release/expire (
eserve_expire или ucket_release с ucket=reserve) в интервале assign->response; старый expire до reassign не блокирует новый цикл.
- Индексы: ix_alloc_events_type_bucket_day расширен bucket (event_type,bucket,bucket_date_msk,created_at) для reserve-фильтров; ix_account_vacancy_account_status_date метриками не используется напрямую (aggregate по response_date/status), но оставлен для account-сценариев; отдельный индекс AccountDailyState(date) не добавлен (объём мал: accounts*14 дней).
