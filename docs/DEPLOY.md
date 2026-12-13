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

   Ожидается `0003_indexes`.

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

Сервисы читают `.env` через `env_file`. В `docker-compose.yaml` остаются
только явные переопределения (`DB_HOST=postgres`, `DB_USER=user`), потому что
`.env` может использоваться и локально, вне compose.

## Откат

1. Остановить worker/web.
2. Восстановить дамп.
3. `docker compose up -d` (migrate увидит `alembic_version` из дампа).
