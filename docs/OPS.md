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

- Легаси-статус: старые записи остаются терминальными и не мигрируются.
- Терминален **для конкретного аккаунта**: повторно этому аккаунту вакансия
  не предлагается (`response_status` входит в терминальные статусы).
- Увеличивает `done_count` (дневная квота потрачена — действие, скорее всего,
  совершено), но **не увеличивает `used_count`**: вакансия остаётся доступной
  другим аккаунтам.
- В статистике и метриках считается отдельно (`unknown_today`,
  `hhparser_responses_today{outcome="unknown"}`) и **не входит в «ошибки»**.
- Отдельного ручного разбора не требует; при желании можно сверить отклик по
  `logs/responses/responses_<дата>.txt` на hh.ru.

## Статус unconfirmed

- Неподтверждённый отклик: после клика hh.ru не показал ни явного успеха, ни
  явной ошибки.
- Терминален для аккаунта **и глобально блокирует вакансию для всех аккаунтов
  до ручного разбора** (запись `response_status='unconfirmed'` исключает
  вакансию из выбора).
- Увеличивает `done_count` (дневной лимит списан консервативно), но **не
  увеличивает `used_count`**.
- Записывается в `response_errors` с `error_type='unconfirmed'` и отдельным
  debug-дампом.
- Не входит в алерт доли ошибок и в `hhparser_response_errors_last_hour`;
  считается отдельными метриками `unconfirmed_today` (API/ops_report) и
  `hhparser_unconfirmed_today` (Prometheus), а также отдельным алертом
  `unconfirmed_today` (см. «Алерты»).
- Ручной разбор: `logs/responses/responses_<дата>.txt` + проверка отклика на
  hh.ru. Полный UI ручного разбора — в #7.

## Типы ошибок и легаси-статусы

- Канонический enum `ResponseErrorType` — `app/hh_client/error_types.py`:
  `network`, `auth_required`, `layout_drift`, `response_failed`, `unconfirmed`,
  `exception`.
- `network` зарезервирован в enum, но в рамках #5 сетевые сбои Playwright не
  выделяются в отдельный тип: транзиентные сбои исполнения пишутся как
  `exception` и повторяются через `pending` до `MAX_RESPONSE_ATTEMPTS`. Так все
  транзиентные сбои имеют единую политику повторов; выделение сетевых ошибок
  отложено.
- `layout_drift` в отклике — не попытка аккаунта: пишется отдельной записью в
  `response_errors` с `error_type='layout_drift'` и debug-дампом, не списывает
  `done_count`/`used_count`, не сливается с `failed`/`outcome_unknown` и не
  входит в общую долю ошибок. Вакансия остаётся в пуле и возвращается в выбор
  после исправления селектора. Полноценный предохранитель дрейфа (ADR-0002) —
  отдельная задача #8; до него действует отдельный алерт `response_layout_drift`.
- `wo_soprovod` ставится только при явном подтверждении hh.ru, что отклик ушёл
  без сопроводительного письма; помечается отдельно от `success` с письмом в
  статусе и метриках (`success_with_letter_today` / `wo_soprovod_today`).
  Провал прикладывания письма (нет кнопки/поля, ошибка клика/заполнения/
  отправки) — `failed` или `unconfirmed`, не успех и не `wo_soprovod`.
- Легаси-типы `auth_unknown`, `unknown_status`, `outcome_unknown` остаются в
  старых записях и не мигрируются; миграция `0007_auth_required` переводит
  только `auth` → `auth_required`. Серия из 3 `auth_unknown` по-прежнему
  останавливает аккаунт на паузу авторизации; канонический `auth_required`
  ставит паузу сразу.
- Старые `wo_soprovod` не переклассифицируются и считаются успешными; старые
  `outcome_unknown` остаются терминальным легаси без ручного разбора.

## Пауза авторизации

- Канонический `auth_required` **сразу** переводит аккаунт в состояние
  `paused` без срока (`pause_until=None`, `manual_override=False`).
- Пауза сохраняется через полночь (`pending`/отсутствующий state нового дня) и
  рестарт worker; аккаунт на паузе не выбирает вакансии и не отправляет отклики.
- Снятие паузы — только после обновления файла cookies и успешной проверки
  фактической авторизации, либо после ручного возобновления из UI с такой же
  проверкой; при неудачной проверке аккаунт остаётся/возвращается на паузе.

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
| `hhparser_responses_today{outcome="success"}` | все подтверждённые успехи за МСК-день (`success` + `wo_soprovod`) |
| `hhparser_responses_today{outcome="unknown"}` | исходы `outcome_unknown` |
| `hhparser_success_with_letter_today` | подтверждённые отклики с письмом (`success`) за МСК-день |
| `hhparser_wo_soprovod_today` | подтверждённые отклики без письма (`wo_soprovod`) за МСК-день |
| `hhparser_response_errors_last_hour` | ошибки за час (без `outcome_unknown`, `unconfirmed` и `layout_drift` отклика) |
| `hhparser_auth_errors_last_hour` | `auth_required` за час (только канонический тип, без легаси `auth_unknown`) |
| `hhparser_unconfirmed_today` | `unconfirmed` отклики за МСК-день (без `outcome_unknown`) |
| `hhparser_last_parsing_age_seconds` | сколько секунд назад завершался парсинг (`-1` — не было) |
| `hhparser_parsing_layout_drift_today` | failed-записи парсинга с `error_type=layout_drift` за МСК-день |
| `hhparser_response_layout_drift_today` | ошибки отклика с `error_type=layout_drift` за МСК-день |
| `hhparser_selector_breaker_open` | количество открытых предохранителей дрейфа (parsing/response) |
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
| `ALERT_AUTH_STREAK` | `3` | N последних ошибок подряд — `auth_required` или легаси `auth_unknown` (ops-уведомление; сама пауза авторизации ставится сразу по первому `auth_required`) |
| `ALERT_UNCONFIRMED_TODAY` | `1` | число `unconfirmed` за МСК-день ≥ N (отдельный алерт `unconfirmed_today`; `0` отключает) |
| `ALERT_ZERO_RESPONSES_BY_HOUR` | `12` | после N:00 МСК 0 успешных откликов |
| `ALERT_UNKNOWN_RATE` | `0.25` | доля `outcome_unknown` ≥ N при выборке не меньше `ALERT_UNKNOWN_MIN_TOTAL` |
| `ALERT_UNKNOWN_MIN_TOTAL` | `5` | минимум успешных + `outcome_unknown` для алерта доли |
| `ALERT_LAYOUT_DRIFT_HOURS` | `24` | failed-записи парсинга с `error_type=layout_drift` за последние N часов |
| `ALERT_RESPONSE_LAYOUT_DRIFT_HOURS` | `24` | ошибки отклика с `error_type=layout_drift` за последние N часов (алерт `response_layout_drift`) |
| (нет порога) | `selector_breaker_open` | любой открытый предохранитель дрейфа (ручной сброс) |

Сброс предохранителя (ручной, с аудитом): `python -m scripts.reset_selector_breaker --subsystem <parsing|response> [--selector <name>|--all] --note "..." --confirm YES` или кнопка в веб-UI (подтверждение + причина). Автосброса нет.

Алерт `auth_required_streak` срабатывает по серии ошибок авторизации и не
является триггером паузы: пауза авторизации ставится немедленно по первому
каноническому `auth_required`. Легаси `auth_unknown` включается в ту же серию,
чтобы старые записи не мешали обнаружению канонических ошибок.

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
| `auth_required` | обновить файл cookies основного/проблемного аккаунта (worker подхватит его автоматически и проверит авторизацию), проверить логин на hh.ru |
| `auth_unknown` подряд | легаси-ошибка неопределённой авторизации; после серии из 3 аккаунт уходит на паузу авторизации — обновить cookies и проверить логин |
| `outcome_unknown` много | легаси-статус без обязательного ручного разбора; открыть `logs/responses/responses_YYYY-MM-DD.txt`, при желании проверить отклики на hh.ru |
| `unconfirmed` есть | открыть `logs/responses/responses_YYYY-MM-DD.txt`, проверить отклики на hh.ru; вакансия заблокирована для всех аккаунтов до ручного разбора, дневная квота списана (UI разбора в #7) |
| Логи не чистятся | `LOG_LEVEL`/`LOGS_DIR` в контейнере, права на volume `LOGS_HOST_DIR` |
