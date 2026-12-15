# HH Parser — автоматический парсинг вакансий и отклики на hh.ru

Сервис сам собирает вакансии hh.ru, оценивает их по вашему профилю и отправляет
отклики по расписанию с паузами и дневными лимитами. Управление — через
локальный веб-интерфейс, запуск — целиком в Docker Compose.

## Возможности

- **Парсинг вакансий** по выбранному поисковому фильтру: список, детали,
  зарплата, опыт, формат работы, навыки и описание.
- **Скоринг 0–100** по заголовку, уровню (Junior/Regular/Senior), опыту и
  формату работы; пересчёт скора для новых или всех вакансий из UI.
- **Автоотклики** с рабочим расписанием, случайными паузами, дневным лимитом
  и защитой от повторного отклика на одну вакансию.
- **Один файл cookies на аккаунт.** Основной файл
  `cookies/<username>.txt` (для текущей установки — `cookies/peyego1one.txt`)
  используется и для парсинга, и для откликов. Дополнительные аккаунты — по
  своему файлу — работают только на отклики.
- **Горячее обновление cookies.** Замена файла в `./cookies` подхватывается
  работающим worker автоматически (по умолчанию в течение 15 секунд), без
  перезапуска контейнера.
- **Веб-интерфейс:** дашборд, статистика, аккаунты, прокси, паузы, быстрый
  режим, фильтры парсинга, принудительный парсинг, логи откликов и воркера.
- **Наблюдаемость:** `worker.log` с ротацией, отдельный лог на аккаунт,
  ежедневные логи откликов/тестов, healthcheck, `/healthz`, `/metrics`
  (Prometheus) и скрипты алертов.
- **Хранение времени:** в БД — naive UTC, в UI и логах — московское время;
  схема БД обновляется только миграциями Alembic.

## Стек

Python 3.11 · FastAPI + Jinja2 · SQLAlchemy 2 (async) + asyncpg · Playwright
(Chromium) · PostgreSQL 17 · Docker Compose · Alembic · pytest · ruff · mypy

## Быстрый старт

Нужны Docker Desktop/Engine с плагином `docker compose` и Git.

```bash
git clone https://github.com/plotoh/job_helper.git
cd job_helper
cp .env.example .env
```

Заполните в `.env` минимум `DB_USER`, `DB_PASSWORD`, `TG_USERNAME`
(например, `peyego1one`), `RESUME_ID`. Затем экспортируйте cookies hh.ru
в формате Netscape в файл `cookies/peyego1one.txt` (расширение
«Get cookies.txt LOCALLY» или аналог) и запустите:

```bash
mkdir -p cookies
docker compose up -d --build
```

Откройте <http://127.0.0.1:8000>, добавьте основной аккаунт в UI (ID,
`tg_username = peyego1one`, resume ID из URL резюме) и один раз перезапустите
worker, чтобы он подхватил новую запись аккаунта:

```bash
docker compose restart worker
```

Дальше файл `cookies/peyego1one.txt` можно заменять прямо на хосте — worker
сам перечитает его и обновит cookies в браузере. Перезапуск нужен только при
изменении `.env`, добавлении/удалении аккаунтов, смене прокси или обновлении
кода/образов.

> Полная пошаговая инструкция для новичка и повседневная эксплуатация:
> **[docs/USER_GUIDE.md](docs/USER_GUIDE.md)**.

## Документация

| Документ | О чём |
|---|---|
| [docs/USER_GUIDE.md](docs/USER_GUIDE.md) | Установка с нуля, первые аккаунт и cookies, интерфейс, ежедневная работа, обновление cookies, диагностика, безопасность, шпаргалка команд |
| [docs/DEPLOY.md](docs/DEPLOY.md) | Деплой, миграции Alembic, проверка UTC, ротация пароля БД, откат |
| [docs/OPS.md](docs/OPS.md) | Логи и ретеншен, метрики, алерты, статус `outcome_unknown` |

## Сервисы Docker Compose

| Сервис | Назначение |
|---|---|
| `postgres` | PostgreSQL 17, внутренняя сеть compose, наружу не публикуется |
| `migrate` | Одноразовый запуск Alembic-миграций; worker и web ждут его успешного завершения |
| `worker` | Парсинг, скоринг, планировщик и воркеры откликов по аккаунтам |
| `web` | FastAPI/Jinja2-интерфейс, доступен только на `127.0.0.1:8000` |
| `ops` (профиль) | Ручной запуск `scripts.check_alerts` / `scripts.ops_report` внутри образа worker |

## Структура проекта

```text
app/
├── db/            модели, репозитории, миграции, статистика
├── hh_client/     Playwright-клиент, cookies, скоринг-фильтры, отклики
├── scheduler/     worker, планировщик парсинга, политика дня, healthcheck
├── scoring/       оценка вакансий
├── utils/         время (UTC/MSK), настройки, прокси, логи, ретеншен
├── web/           FastAPI-роуты, шаблоны, схемы API
└── config.py      настройки из .env (pydantic-settings)
cookies/           файлы cookies аккаунтов (в git не попадают)
docs/              USER_GUIDE.md, DEPLOY.md, OPS.md
migrations/        Alembic-миграции
tests/             pytest-тесты (SQLite; PG-тесты по флагу)
docker-compose.yaml, Dockerfile.worker, Dockerfile.web
```

## Разработка

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.venv\Scripts\pre-commit install
.venv\Scripts\python.exe -m ruff check .
.venv\Scripts\python.exe -m mypy app
.venv\Scripts\python.exe -m pytest -q
```

`pytest` по умолчанию гоняет тесты на SQLite. Тесты с маркером `pg` требуют
PostgreSQL и запускаются при заданном `HH_TEST_PG_URL`. Проверка compose без
запуска контейнеров: `docker compose config -q`.

## Важное о данных и безопасности

- `.env` и файлы `cookies/` не коммитятся и содержат секреты — не передавайте
  их третьим лицам и не публикуйте.
- Веб-интерфейс не имеет встроенной аутентификации, поэтому порт привязан
  только к `127.0.0.1`. Для удалённого доступа используйте SSH-туннель, а не
  публикацию порта наружу.
- Все даты в БД — naive UTC; PostgreSQL запускается с `TZ=UTC`. В МСК время
  переводится только на границах (UI, логи, границы бизнес-дня).
- Cookies hh.ru живут ограниченное время: worker пишет в лог срок действия
  ключевых cookies и предупреждает заранее. Порядок обновления без простоя —
  в [docs/USER_GUIDE.md](docs/USER_GUIDE.md#обновление-cookies).
