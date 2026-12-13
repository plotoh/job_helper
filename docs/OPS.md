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

## Логи

- `LOG_LEVEL=INFO` в проде (по умолчанию в `Settings` тоже `INFO`).
- `LOG_JSON=true` — структурные JSON-строки (`ts`, `level`, `logger`,
  `message`, `exc_info`). Удобно для `jq`/сборщиков; по умолчанию выключено.
- Ротация: `worker.log` — 10 МБ × 5 файлов; аккаунтные логи — по одному
  файлу на аккаунт в `accounts/`.

## Метрики

`GET http://127.0.0.1:8000/metrics` — plain text в формате Prometheus:

| Метрика | Смысл |
|---|---|
| `hhparser_accounts_total` | всего аккаунтов |
| `hhparser_vacancies_actual` | актуальных вакансий |
| `hhparser_responses_today{outcome="success"}` | успешные отклики за МСК-день |
| `hhparser_responses_today{outcome="unknown"}` | исходы `outcome_unknown` |
| `hhparser_response_errors_last_hour` | ошибки за час (без `outcome_unknown`) |
| `hhparser_auth_errors_last_hour` | `auth_required` за час |
| `hhparser_last_parsing_age_seconds` | сколько секунд назад завершался парсинг (`-1` — не было) |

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

Пороги (env):

| Переменная | По умолчанию | Условие |
|---|---|---|
| `ALERT_MAX_PARSING_AGE_HOURS` | `6` | парсинг не запускался дольше N часов |
| `ALERT_AUTH_STREAK` | `3` | N последних ошибок подряд — `auth` |
| `ALERT_ZERO_RESPONSES_BY_HOUR` | `12` | после N:00 МСК 0 успешных откликов |

### Как доставлять

1. **Task Scheduler (Windows)**: раз в 15–30 минут запускать
   `python -m scripts.check_alerts`; при `exit 1` — любое действие
   (уведомление, запись в файл, `curl` на healthchecks.io).
2. **healthchecks.io / uptime-робот**: пинговать `/metrics` и проверять
   `hhparser_last_parsing_age_seconds`; отдельный чек — `/healthz`.
3. **Telegram-бот (легаси)**: включить `BOT_ENABLED=true`, раскомментировать
   сервис `bot` в `docker-compose.yaml`, собрать `Dockerfile.bot`.
   Бот уже умеет считать `unknown`/ошибки раздельно.

## Типовые проблемы

| Симптом | Что проверить |
|---|---|
| `hhparser_last_parsing_age_seconds` растёт | `logs/worker.log`, cookies парсинга, `parsing_log.status` |
| `auth_required` подряд | обновить `cookies/parsing.txt`, перезапустить worker |
| `outcome_unknown` много | открыть `logs/responses/responses_YYYY-MM-DD.txt`, проверить отклики вручную на hh.ru |
| Логи не чистятся | `LOG_LEVEL`/`LOGS_DIR` в контейнере, права на volume `LOGS_HOST_DIR` |
