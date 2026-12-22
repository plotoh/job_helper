# Runbook: диагностика и обновление селекторов hh.ru

Этот runbook покрывает диагностику дрейфа селекторов, обновление реестра `app/hh_client/selectors/`, прогон фикстур и ручной сброс предохранителя.

## Принципы безопасности

- Диагностический скрипт `scripts/check_selectors.py` работает в **read-only** режиме:
  - не нажимает «Откликнуться»;
  - не отправляет формы;
  - не пишет в БД;
  - не меняет cookies.
- Реальные автоотклики в диагностике **не отправляются**.
- Не коммитьте cookies, HTML-дампы, отчёты с ПД, значения токенов.
- При дрейфе скрипт сохраняет **санитизированный** HTML-дамп в `logs/debug/` (маскируются email/телефоны/токеноподобные строки/cookie-поля; script/style и значения полей ввода редактируются). Перед передачей дампа всё равно проверьте содержимое.

## Когда запускать диагностику

Запускайте проверку при симптомах дрейфа:

- рост `layout_drift` / ошибок парсинга;
- открытый selector breaker (`selector_breaker` / блокировка парсинга или откликов);
- `hh.ru search blocked (captcha/rate_limit/access_denied)` или неожиданные пустые результаты;
- на живой странице кнопка отклика/поле письма/статус не находятся, хотя вручную элементы видны.

## Запуск диагностики

Требования: установлен Playwright Chromium, есть актуальные cookies в `cookies/` (или путь через `--cookies-file`).

Примеры (PowerShell):

```powershell
# Проверка страницы поиска (по умолчанию HH_SEARCH_URL из .env/config)
.\.venv\Scripts\python.exe -m scripts.check_selectors --limit 5 --pause-ms 500

# Проверка конкретной страницы поиска и одной вакансии
.\.venv\Scripts\python.exe -m scripts.check_selectors `
  --search-url "https://hh.ru/search/vacancy?text=Python&area=1" `
  --vacancy-url "https://hh.ru/vacancy/123456789" `
  --limit 5 --pause-ms 750

# Проверка только нужных состояний
.\.venv\Scripts\python.exe -m scripts.check_selectors --states list,detail,respond_button,guest --limit 3

# Сохранить JSON-отчёт в файл (stdout тоже содержит JSON)
.\.venv\Scripts\python.exe -m scripts.check_selectors --limit 5 --output logs/debug/selector-report.json
```

Полезные флаги:

- `--limit N` — максимум карточек/вакансий для проверки (по умолчанию `5`).
- `--pause-ms N` — пауза после загрузки страницы (по умолчанию `500`), снижает риск rate-limit.
- `--states ...` — CSV состояний: `list,empty,captcha,detail,respond_button,letter_field,success,already_responded,test_modal,error,archived,guest`.
- `--dry-run/--no-dry-run` — по умолчанию `true`; режим диагностики всегда read-only (даже при `--no-dry-run` действий записи/отклика нет).
- `--json` — явный флаг JSON-вывода (JSON и так печатается в stdout).
- `--cookies-file PATH` — явный путь к Netscape cookies.
- `--dump-dir PATH` — каталог sanitized дампов (по умолчанию `logs/debug`).
- `--headless/--no-headless` — по умолчанию headless.

Ограничения:

- Не увеличивайте `--limit` без необходимости; диагностика ходит по живому hh.ru.
- Не запускайте скрипт параллельно с массовым парсингом/откликами на том же аккаунте.
- Скрипт не подтверждает, что отклик «можно отправить» — он только проверяет наличие селекторов/маркеров в DOM.

## Как читать JSON-отчёт

Скрипт печатает JSON в stdout (и при `--output` пишет в файл). Верхний уровень:

```json
{
  "ok": true,
  "mode": "read_only",
  "dry_run": true,
  "timestamp": "2026-12-22T12:00:00+00:00",
  "visited_urls": ["https://hh.ru/search/vacancy?..."],
  "states": ["list", "detail", "..."],
  "summary": {
    "total_checks": 42,
    "found": 30,
    "missing": 12,
    "by_state": {
      "list": {"found": 3, "missing": 1, "total": 4}
    },
    "by_subsystem": {
      "parsing": {"found": 10, "missing": 2, "total": 12},
      "response": {"found": 20, "missing": 10, "total": 30}
    }
  },
  "missing": [
    {"state": "list", "subsystem": "parsing", "selector_key": "list.card", "url": "...", "kind": "selector"}
  ],
  "checks": [
    {
      "state": "list",
      "subsystem": "parsing",
      "selector_key": "list.card",
      "kind": "selector",
      "found": true,
      "url": "https://hh.ru/search/vacancy?...",
      "timestamp": "2026-12-22T12:00:00+00:00",
      "detail": "[data-qa=\"vacancy-serp__vacancy\"]"
    }
  ]
}
```

Как интерпретировать:

- `found=true` — селектор/маркер обнаружен на странице.
- `found=false` — не обнаружен в текущем DOM/состоянии страницы. Это **не всегда дрейф**: некоторые состояния взаимоисключающие (например, `success`/`test_modal`/`guest` на обычной детальной странице).
- Сначала смотрите на `missing` по состояниям, которые реально ожидались на посещённой странице: `list`/`empty`/`captcha` на поиске, `detail`/`respond_button`/`guest`/`archived` на детальной.
- Если отсутствует критический селектор ожидаемого состояния (например, `list.card` на поиске или `detail.primary_title` на детальной) — это кандидат на дрейф.

## Обновление селекторов после дрейфа

1. Воспроизведите проблему диагностикой (`check_selectors.py`) и сохраните JSON-отчёт.
2. Посмотрите sanitized дамп в `logs/debug/*selector*` и `*.qa.json` (только `data-qa`/tag, без текстов ПД).
3. Найдите актуальный `data-qa`/структуру в дампе/браузере.
4. Обновите **только** нужные константы в реестре:
   - `app/hh_client/selectors/list.py` — поиск/карточки/captcha/empty.
   - `app/hh_client/selectors/detail.py` — детальная вакансия.
   - `app/hh_client/selectors/response.py` — отклик/модалки/успех/ошибки/гость.
   - `app/hh_client/selectors/common.py` — общие оверлеи/архив/диалоги.
5. Не хардкодьте пользовательские данные, не добавляйте cookies/токены в тесты.
6. Добавьте/обновите **санитизированную** HTML-фикстуру в `tests/fixtures/hh/` при изменении контракта.
7. Прогоните фикстуры и тесты (см. ниже), затем повторите read-only диагностику.

## Прогон фикстур и тестов

Точечно:

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_fixtures_chromium.py -q
.\.venv\Scripts\python.exe -m pytest tests/test_check_selectors.py -q
```

Перед PR/после фикса:

```powershell
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m mypy app
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m pytest -q tests/test_fixtures_chromium.py
```

CI должен быть зелёным и без skipped (ожидание проекта: `0 skipped`).

## Сброс предохранителя (breaker)

Сброс делать только после подтверждения, что селекторы/вёрстка исправлены или ложное срабатывание разобрано. Сброс закрывает open-запись и пишет аудит (`reset_at/reset_by/reset_note`).

### CLI (существующий скрипт)

```powershell
.\.venv\Scripts\python.exe -m scripts.reset_selector_breaker `
  --subsystem parsing `
  --selector "list.card" `
  --note "селектор обновлён, фикстуры пройдены" `
  --confirm YES
```

Для всех open-записей подсистемы:

```powershell
.\.venv\Scripts\python.exe -m scripts.reset_selector_breaker `
  --subsystem response --all --note "ручной разбор завершён" --confirm YES
```

### CLI через check_selectors.py (делегирует в тот же breaker reset)

`--reset-breaker` требует явного `--confirm-reset YES` (без него сброс не выполняется):

```powershell
.\.venv\Scripts\python.exe -m scripts.check_selectors `
  --reset-breaker `
  --subsystem parsing `
  --all `
  --note "после обновления селекторов и зелёных фикстур" `
  --confirm-reset YES
```

### UI / API

В веб-интерфейсе/через API используется endpoint `POST /api/selector-breaker/reset` с телом:

```json
{
  "subsystem": "parsing",
  "selector": "list.card",
  "note": "после фикса селектора",
  "confirm": true,
  "reset_by": "web-ui"
}
```

Требования API: `confirm=true`, непустой `note`, `subsystem` = `parsing|response`. Без `confirm=true` сброс отклоняется.

## Что приложить в issue/PR при дрейфе

- команду запуска (без cookies/секретов);
- JSON-отчёт или его `summary` + `missing`;
- какой селектор/состояние сломался;
- какой коммит/PR обновил реестр;
- результат `pytest -q tests/test_fixtures_chromium.py`;
- подтверждение, что диагностика/фикстуры не содержат ПД и реальных cookies.
