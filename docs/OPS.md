# Эксплуатация: логи, ретеншен, метрики, алерты

## Ретеншен логов

Категория определяется по первому сегменту пути внутри `LOGS_DIR`:

| Категория | Путь | TTL по умолчанию |
|---|---|---|
| `debug` | `logs/debug/` | `LOG_DEBUG_MAX_AGE_DAYS=7` |
| `responses` | `logs/responses/` | `LOG_RESPONSES_MAX_AGE_DAYS=90` (архив) |
| `tests` | `logs/tests/` | `LOG_MAX_AGE_DAYS=21` |
| `rejected` | `logs/rejected/` | `LOG_MAX_AGE_DAYS=21` |
| прочее | корень `logs/` | `LOG_MAX_AGE_DAYS=21` |

`responses_*.txt` не удаляются: по истечении TTL они переносятся в
`RESPONSES_ARCHIVE_DIR/<YYYY-MM-DD>/`.

Общий лимит `LOG_MAX_TOTAL_BYTES` (1 ГБ) добирается удалением в первую
очередь `debug/`, затем остальных категорий. `worker.log` и `accounts/*.log`
не удаляются — это активные файлы.

Настройка в `.env`:

```env
LOG_MAX_AGE_DAYS=21
LOG_DEBUG_MAX_AGE_DAYS=7
LOG_RESPONSES_MAX_AGE_DAYS=90
LOG_MAX_TOTAL_BYTES=1073741824
```

## Статус outcome_unknown

- Терминален **для конкретного аккаунта**: повторно этому аккаунту вакансия
  не предлагается (`response_status` входит в терминальные статусы).
- Увеличивает `done_count` (дневная квота потрачена — действие, скорее всего,
  совершено), но **не увеличивает `used_count`**: вакансия остаётся доступной
  другим аккаунтам.
- В статистике и метриках считается отдельно (`unknown_today`,
  `hhparser_responses_today{outcome="unknown"}`) и **не входит в «ошибки»**.
- Разбор: `logs/responses/responses_<дата>.txt` + ручная проверка отклика на hh.ru.

## Логи

- `LOG_LEVEL=INFO` в проде (по умолчанию в `Settings` тоже `INFO`).
- `LOG_JSON=true` — структурные JSON-строки (`ts`, `level`, `logger`,
  `message`, `exc_info`). Удобно для `jq`/сборщиков; по умолчанию выключено.
- Ротация: `worker.log` — 10 МБ × 5 файлов; аккаунтные логи — по одному
  файлу на аккаунт в `accounts/`.
- Дрейф вёрстки: ошибки `🚨 Дрейф вёрстки` / `🚨 ALERT дрейф вёрстки`
  сопровождаются дампом в `logs/debug/`; отсутствие необязательных полей
  детальной пишется warning по каждому полю (`счётчик=N`), а в конце окна
  или принудительного парсинга — сводка счётчиков.

## Метрики

`GET http://127.0.0.1:8000/metrics` — plain text в формате Prometheus:

| Метрика | Смысл |
|---|---|
| `hhparser_accounts_total` | всего аккаунтов |
| `hhparser_vacancies_actual` | актуальных вакансий |
| `hhparser_responses_today{outcome="success"}` | успешные отклики за МСК-день |
| `hhparser_responses_today{outcome="unknown"}` | исходы `outcome_unknown` |
| `hhparser_response_errors_last_hour` | ошибки за час (без `outcome_unknown` и `unconfirmed`) |
| `hhparser_auth_errors_last_hour` | `auth_required` за час |
| `hhparser_unconfirmed_today` | `unconfirmed` отклики за МСК-день |
| `hhparser_last_parsing_age_seconds` | сколько секунд назад завершался парсинг (`-1` — не было) |
| `hhparser_parsing_layout_drift_today` | failed-записи парсинга с `error_type=layout_drift` за МСК-день |
| `hhparser_parsing_failures_today{error_type,selector}` | failed-записи парсинга за МСК-день в разрезе типа и селектора |

Снимок в JSON (включая размер `LOGS_DIR`):

```bash
python -m scripts.ops_report
```

## Алерты

`scripts/check_alerts.py` не привязан к транспорту: печатает JSON и
возвращает `exit 1`, если есть проблема.

```bash
python -m scripts.check_alerts
```

В Docker скрипты лежат внутри worker-образа, запуск — через профиль `ops`
(БД доступна по сети compose, хостовый запуск с `DB_HOST=postgres` не работает):

```bash
docker compose --profile ops run --rm ops
docker compose --profile ops run --rm ops python -m scripts.ops_report
```

`docker compose run` пробрасывает exit code контейнера, поэтому связка
годится и для планировщиков.

Пороги (env):

| Переменная | По умолчанию | Условие |
|---|---|---|
| `ALERT_MAX_PARSING_AGE_HOURS` | `6` | парсинг не запускался дольше N часов |
| `ALERT_AUTH_STREAK` | `3` | N последних ошибок подряд — `auth_required` |
| `ALERT_ZERO_RESPONSES_BY_HOUR` | `12` | после N:00 МСК 0 успешных откликов |
| `ALERT_LAYOUT_DRIFT_HOURS` | `24` | failed-записи парсинга с `error_type=layout_drift` за последние N часов |

### Как доставлять

1. **Task Scheduler (Windows)**: раз в 15–30 минут запускать
   `docker compose --profile ops run --rm ops`; при `exit 1` — любое действие
   (уведомление, запись в файл, `curl` на healthchecks.io).
2. **healthchecks.io / uptime-робот**: пинговать `/metrics` и проверять
   `hhparser_last_parsing_age_seconds`; отдельный чек — `/healthz`.

## Типовые проблемы

| Симптом | Что проверить |
|---|---|
| `hhparser_last_parsing_age_seconds` растёт | `logs/worker.log`, cookies основного аккаунта (`cookies/<username>.txt`), `parsing_log.status` |
| `auth_required` подряд | обновить файл cookies основного/проблемного аккаунта (worker подхватит его автоматически), проверить логин на hh.ru |
| `outcome_unknown` много | открыть `logs/responses/responses_YYYY-MM-DD.txt`, проверить отклики вручную на hh.ru |
| `unconfirmed` есть | открыть `logs/responses/responses_YYYY-MM-DD.txt`, проверить отклики на hh.ru, решить вручную (UI разбора в #7) |
| Логи не чистятся | `LOG_LEVEL`/`LOGS_DIR` в контейнере, права на volume `LOGS_HOST_DIR` |
