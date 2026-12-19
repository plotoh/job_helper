# Деплой и миграции

## Порядок обновления

1. Сделайте дамп БД **до** обновления:

   ```bash
   docker exec hhparser_db pg_dump -U user -d hhparser > backup_before_stage2.sql
   ```

2. Проверьте timezone PostgreSQL (должен быть `UTC`):

   ```bash
   docker exec -it hhparser_db psql -U user -d hhparser -c "SHOW timezone;"
   ```

3. Соберите образы и поднимите сервисы:

   ```bash
   docker compose build
   docker compose up -d
   ```

   `migrate` — one-shot сервис: он накатывает Alembic и завершается.
   `worker` и `web` стартуют только после `service_completed_successfully`.

4. Проверьте, что ревизия применена:

   ```bash
   docker exec -it hhparser_db psql -U user -d hhparser -c "SELECT version_num FROM alembic_version;"
   ```

   Ожидается `0007_migrate_auth_to_auth_required`.

## Что делает миграция `0007_migrate_auth_to_auth_required`

Мигрирует старые значения `error_type='auth'` в `error_type='auth_required'`
в таблице `response_errors` для единого канонического enum `error_type`:
`network`, `auth_required`, `layout_drift`, `response_failed`, `unconfirmed`, `exception`.
Старые записи с `auth` обновляются; новые записи используют `auth_required`.
`downgrade` выполняет обратное преобразование `auth_required` → `auth`.

## Что делает миграция `0006_parsing_log_drift`

Добавляет nullable-колонки `parsing_log.error_type` и `parsing_log.selector`
для классификации сбоев парсинга в метриках и алертах (дрейф вёрстки,
captcha/429, исключения). Текст `error` не парсится. Существующие записи
получают `NULL`; колонки доступны для агрегаций и не ломают старые данные.
`downgrade` удаляет обе колонки.

## Что делает миграция `0005_browser_profiles`

Добавляет `accounts.profile_version` и `accounts.profile_fingerprint` —
замороженный отпечаток persistent-профиля аккаунта (UA, Client Hints,
platform, locale, timezone, WebGL, fonts). Каталоги профилей хранятся в
`PROFILES_DIR` (`/app/profiles` в Docker, volume `profiles`). При смене
версии Chromium или схемы отпечатка воркер пересоздаёт отпечаток целиком и
обновляет колонки: `context(user_agent=...)` не меняет Client Hints, поэтому
старый UA рядом с новыми `Sec-CH-UA`/`navigator.userAgentData` недопустим.
Volume `profiles` содержит cookies/localStorage — не копируйте его в git/образ.

## Что делает миграция `0004_utc_defaults`

1. **Счётчики вакансий.** `vacancies.used_count` и `vacancies.score` раньше
   были nullable без server_default: строка, вставленная в обход ORM (raw SQL,
   старый `create_all`), получала `NULL`, а условие `used_count < MAX_USES`
   для `NULL` даёт `UNKNOWN` — вакансия навсегда выпадала из откликов.
   Миграция: NULL и отрицательные значения → `0`, `NOT NULL`,
   `server_default='0'`, `CHECK (... >= 0)`. Перед backfill в лог пишется
   количество NULL/отрицательных строк — если оно не 0, найдите путь записи
   в обход моделей.

2. **UTC-дефолты.** Все `server_default=func.now()` заменены на
   `timezone('UTC', now())`: `func.now()` пишет время сессионного GUC
   `timezone`, а не UTC. Дополнительно приложение выставляет
   `timezone=UTC` на каждом соединении asyncpg (`app/db/database.py`),
   поэтому и `onupdate`/`func.now()` в коде пишут naive-UTC.

Проверка после миграции:

```sql
-- 1. Нет NULL и отрицательных
SELECT count(*) FILTER (WHERE used_count IS NULL OR used_count < 0) AS bad
FROM vacancies;

-- 2. Дефолты теперь UTC-нормализованные
SELECT column_name, column_default
FROM information_schema.columns
WHERE table_name = 'vacancies' AND column_name IN ('used_count', 'score', 'created_at');

-- 3. Дефолт пишет UTC даже в МСК-сессии
SET TIME ZONE 'Europe/Moscow';
INSERT INTO vacancies (hh_id, title, url) VALUES ('tz-check', 't', 'u');
SELECT created_at, now() AT TIME ZONE 'UTC' FROM vacancies WHERE hh_id = 'tz-check';
-- created_at должен совпасть с UTC-now (±минута), а не +3 ч
ROLLBACK;
```

### Dev-БД, созданная `create_all` до `0004`

`app/db/migrate.py` штампует `head`, если схема совпадает по колонкам и
индексам. Dev-БД, созданная старым `create_all`, получит штамп `0004` и
пропустит `0004` (её изменения — nullable/дефолты/CHECK — классификатор не
видит). На проде БД версионная (`alembic_version` есть), миграция применится
штатно. Dev-БД проще сбросить и пересоздать из миграций:

```bash
docker compose down -v          # УДАЛИТ данные dev-БД
docker compose up -d            # migrate создаст схему с нуля
```

## Что делает миграция `0002_msk_to_utc`

До этапа 1 четыре колонки писались московским временем без tzinfo:

- `account_vacancy.response_date`
- `account_daily_state.pause_until`
- `parsing_log.started_at`
- `parsing_log.finished_at`

Остальные `DateTime`-колонки писались через `func.now()` и уже были в UTC.
Миграция сдвигает только эти четыре колонки на `-3 hours`.

Защита: перед конверсией проверяется медианный сдвиг
`response_date - created_at`. Если данные уже UTC (сдвиг ≈ 0), конверсия
пропускается. Приложение на время миграции должно быть остановлено.

Проверка после миграции:

```sql
SELECT percentile_cont(0.5) WITHIN GROUP (
    ORDER BY EXTRACT(EPOCH FROM (response_date - created_at)) / 3600.0
)
FROM account_vacancy WHERE response_date IS NOT NULL;
```

Значение должно быть близко к 0 (а не к +3).

> `downgrade` миграции `0002` делает `+3 hours`, но использовать его после
> запуска приложения в UTC-режиме нельзя: новые строки уже UTC. Откат —
> только из дампа.

## Как migrate классифицирует существующую схему

`app/db/migrate.py` перед миграциями осматривает таблицы, колонки и индексы
и выбирает сценарий (проверяются не только таблицы):

| Ситуация | Действие |
|---|---|
| БД пустая | `upgrade head` с нуля |
| Есть `alembic_version` | `upgrade head` |
| Схема в снимке `0001_baseline` (нет `accounts.updated_at`, полей `0006`, нет индексов 0003) | штамп `0001_baseline`, затем `upgrade head` (включая конверсию 0002) |
| Схема соответствует актуальным моделям (есть `updated_at`, `profile_version`/`profile_fingerprint`, `parsing_log.error_type`/`selector` и все 5 индексов 0003) | штамп head, `upgrade head` — no-op |
| Частичная/неизвестная комбинация | `RuntimeError` с деталями — ручная проверка, мигратор ничего не применяет |

Перед первым запуском на существующей БД проверьте на копии:
`alembic_version`, наличие `accounts.updated_at`,
`parsing_log.error_type`/`selector` и индексов
`ix_vacancies_actual_created`, `ix_account_vacancy_account_date`,
`ix_account_vacancy_hh_status`, `ix_response_errors_account_created`,
`ix_parsing_log_window_started`.

## Ротация пароля БД

Порядок важен: сначала меняем пароль в PostgreSQL, сразу же обновляем `.env`
и перезапускаем сервисы.

```bash
# 1. Новый пароль в БД
docker exec -it hhparser_db psql -U user -d hhparser \
  -c "ALTER USER user WITH PASSWORD 'NEW_PASSWORD';"

# 2. Новый пароль в .env
#    DB_PASSWORD=NEW_PASSWORD

# 3. Перезапуск (migrate тоже)
docker compose up -d
```

Если между шагами 1 и 3 пройдёт заметное время, контейнеры будут падать с
`password authentication failed` — это ожидаемо, просто завершите шаг 3.

## Секреты

Единственный источник креденшалов — `.env` (шаблон: `.env.example`).
`docker-compose.yaml` подставляет их в `postgres` через
`${DB_USER}` / `${DB_PASSWORD}` с обязательной проверкой: если переменная не
задана, compose завершится с ошибкой, а не поднимется с пустым паролем.

```yaml
POSTGRES_USER: ${DB_USER:?DB_USER не задан в .env}
POSTGRES_PASSWORD: ${DB_PASSWORD:?DB_PASSWORD не задан в .env}
```

Контейнеры worker/web/migrate по-прежнему получают `.env` через `env_file`
(приложению нужны и другие переменные, а `Settings` читает тот же файл),
но креды нигде в compose не дублируются и не хардкодятся: единственное
место значений `DB_USER`/`DB_PASSWORD` — файл `.env`. В `app/config.py`
остались dev-fallback'и `user`/`pass` для запуска без `.env` вне Docker;
в compose окружение всегда задано явно.

Если том `pgdata` был создан другим пользователем (например, старым
`POSTGRES_USER=postgres`), новый `POSTGRES_USER` не пересоздаст роль.
Варианты:

```bash
# A. Создать роль вручную
docker compose exec postgres psql -U postgres \
  -c "CREATE ROLE user LOGIN PASSWORD 'pass';"
docker compose exec postgres psql -U postgres \
  -c "GRANT ALL PRIVILEGES ON DATABASE hhparser TO user;"

# B. Пересоздать том (УДАЛИТ все данные — только если дамп не нужен)
docker compose down -v
```

## Ограничения миграции `0002`

- В offline-режиме (`alembic upgrade head --sql`) проверить данные нельзя:
  `UPDATE ... - INTERVAL '3 hours'` выполняется безусловно. Не применяйте
  сгенерированный SQL руками к БД, где время уже UTC.
- Fallback-детект «MSK по `parsing_log`» срабатывает, только если в
  `parsing_log` есть запись из будущего (> now()+1 ч). Если откликов нет,
  а парсинг давно не запускался, старые MSK-времена могут остаться +3 ч.
  Проверяйте `scripts/check_tz_mix.sql` перед и после миграции.
- `downgrade` (`+3 hours`) допустим только сразу после `upgrade`, пока
  приложение не писало новые UTC-строки.

Диагностика смешанного времени:

```bash
docker compose exec -T postgres psql -U user -d hhparser \
  -f /dev/stdin < scripts/check_tz_mix.sql
```

## Откат

1. Остановить worker/web.
2. Восстановить дамп.
3. `docker compose up -d` (migrate увидит `alembic_version` из дампа).
