-- scripts/check_tz_mix.sql
-- Диагностика "смешанного времени" после перехода на naive UTC.
-- Запуск:
--   docker exec -i hhparser_db psql -U user -d hhparser -f /dev/stdin < scripts/check_tz_mix.sql
--
-- Ожидаемое: timezone = UTC, median_skew_hours ≈ 0, future_rows = 0.

SHOW timezone;

-- 1. Отклики: response_date должен быть близок к created_at (оба UTC).
--    Исторические MSK-значения дали бы медиану ≈ +3 ч.
SELECT
    count(*)                                              AS responses_total,
    round(percentile_cont(0.5) WITHIN GROUP (
        ORDER BY EXTRACT(EPOCH FROM (response_date - created_at)) / 3600.0
    )::numeric, 2)                                        AS median_skew_hours,
    round(max(EXTRACT(EPOCH FROM (response_date - created_at)) / 3600.0)::numeric, 2)
                                                          AS max_skew_hours
FROM account_vacancy
WHERE response_date IS NOT NULL;

-- 2. Записи "из будущего" — самый явный признак MSK-naive.
SELECT 'account_vacancy.response_date' AS column_name, count(*) AS future_rows
FROM account_vacancy
WHERE response_date > (now() AT TIME ZONE 'UTC') + INTERVAL '1 hour'
UNION ALL
SELECT 'account_daily_state.pause_until', count(*)
FROM account_daily_state
WHERE pause_until > (now() AT TIME ZONE 'UTC') + INTERVAL '1 hour'
UNION ALL
SELECT 'parsing_log.started_at', count(*)
FROM parsing_log
WHERE started_at > (now() AT TIME ZONE 'UTC') + INTERVAL '1 hour'
UNION ALL
SELECT 'parsing_log.finished_at', count(*)
FROM parsing_log
WHERE finished_at > (now() AT TIME ZONE 'UTC') + INTERVAL '1 hour';

-- 3. Версия миграций.
SELECT version_num FROM alembic_version;
