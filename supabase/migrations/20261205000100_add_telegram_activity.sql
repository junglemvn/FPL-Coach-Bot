BEGIN;

CREATE SCHEMA fpl_telegram_activity;
REVOKE ALL ON SCHEMA fpl_telegram_activity FROM PUBLIC, anon, authenticated, service_role;

CREATE TABLE fpl_telegram_activity.users (
    telegram_user_id bigint PRIMARY KEY CHECK (telegram_user_id > 0),
    first_seen_at timestamptz NOT NULL,
    last_seen_at timestamptz NOT NULL,
    first_advice_at timestamptz
);

ALTER TABLE fpl_telegram_activity.users ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE fpl_telegram_activity.users FROM PUBLIC, anon, authenticated, service_role;

CREATE FUNCTION fpl_telegram_activity.record_activity(
    p_telegram_user_id bigint,
    p_advice_received boolean
)
RETURNS void
LANGUAGE sql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog
AS $function$
    WITH activity AS MATERIALIZED (
        SELECT pg_catalog.clock_timestamp() AS seen_at
    )
    INSERT INTO fpl_telegram_activity.users AS existing
        (telegram_user_id, first_seen_at, last_seen_at, first_advice_at)
    SELECT p_telegram_user_id, seen_at, seen_at,
           CASE WHEN p_advice_received THEN seen_at END
    FROM activity
    ON CONFLICT (telegram_user_id) DO UPDATE
    SET first_seen_at = LEAST(existing.first_seen_at, EXCLUDED.first_seen_at),
        last_seen_at = GREATEST(existing.last_seen_at, EXCLUDED.last_seen_at),
        first_advice_at = LEAST(existing.first_advice_at, EXCLUDED.first_advice_at);
$function$;

REVOKE ALL ON FUNCTION fpl_telegram_activity.record_activity(bigint, boolean)
    FROM PUBLIC, anon, authenticated, service_role;

COMMIT;
