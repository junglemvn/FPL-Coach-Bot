-- Run as the owner of the activity table.
SELECT COUNT(*) AS total_unique_users,
       COUNT(*) FILTER (
           WHERE last_seen_at >= pg_catalog.statement_timestamp() - INTERVAL '168 hours'
       ) AS active_users_last_7_days,
       COUNT(first_advice_at) AS unique_users_received_advice
FROM fpl_telegram_activity.users;
