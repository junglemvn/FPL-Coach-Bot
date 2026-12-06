BEGIN;

CREATE SCHEMA fpl_telegram_squads;
REVOKE ALL ON SCHEMA fpl_telegram_squads FROM PUBLIC, anon, authenticated, service_role;

CREATE FUNCTION fpl_telegram_squads.valid_player_ids(p_player_ids integer[])
RETURNS boolean
LANGUAGE sql IMMUTABLE STRICT
SET search_path = pg_catalog
AS $function$
    SELECT pg_catalog.array_ndims(p_player_ids) = 1
       AND pg_catalog.array_lower(p_player_ids, 1) = 1
       AND pg_catalog.cardinality(p_player_ids) = 15
       AND (
           SELECT pg_catalog.count(DISTINCT player_id) = 15
           FROM pg_catalog.unnest(p_player_ids) AS players(player_id)
           WHERE player_id > 0
       );
$function$;

REVOKE ALL ON FUNCTION fpl_telegram_squads.valid_player_ids(integer[])
    FROM PUBLIC, anon, authenticated, service_role;

CREATE TABLE fpl_telegram_squads.squads (
    telegram_user_id bigint NOT NULL CHECK (telegram_user_id > 0),
    season text NOT NULL CHECK (
        CASE WHEN season ~ '^[0-9]{4}_[0-9]{4}$' THEN
            pg_catalog.substr(season, 1, 4)::integer > 0 AND
            pg_catalog.substr(season, 6, 4)::integer =
                pg_catalog.substr(season, 1, 4)::integer + 1
        ELSE false END
    ),
    -- The bot supplies the canonical goalkeeper, defender, midfielder, and forward slots.
    player_ids integer[] NOT NULL CHECK (fpl_telegram_squads.valid_player_ids(player_ids)),
    updated_at timestamptz NOT NULL,
    PRIMARY KEY (telegram_user_id, season)
);

ALTER TABLE fpl_telegram_squads.squads ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE fpl_telegram_squads.squads FROM PUBLIC, anon, authenticated, service_role;

CREATE FUNCTION fpl_telegram_squads.save_squad(
    p_telegram_user_id bigint,
    p_season text,
    p_player_ids integer[]
)
RETURNS void
LANGUAGE sql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog
AS $function$
    INSERT INTO fpl_telegram_squads.squads
        (telegram_user_id, season, player_ids, updated_at)
    VALUES (p_telegram_user_id, p_season, p_player_ids, pg_catalog.clock_timestamp())
    ON CONFLICT (telegram_user_id, season) DO UPDATE
    SET player_ids = EXCLUDED.player_ids,
        updated_at = pg_catalog.clock_timestamp();
$function$;

CREATE FUNCTION fpl_telegram_squads.load_squad(
    p_telegram_user_id bigint,
    p_season text
)
RETURNS integer[]
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog
AS $function$
    SELECT squad.player_ids
    FROM fpl_telegram_squads.squads AS squad
    WHERE squad.telegram_user_id = p_telegram_user_id AND squad.season = p_season;
$function$;

CREATE FUNCTION fpl_telegram_squads.delete_squad(
    p_telegram_user_id bigint,
    p_season text
)
RETURNS boolean
LANGUAGE sql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog
AS $function$
    WITH deleted AS (
        DELETE FROM fpl_telegram_squads.squads AS squad
        WHERE squad.telegram_user_id = p_telegram_user_id AND squad.season = p_season
        RETURNING 1
    )
    SELECT EXISTS (SELECT 1 FROM deleted);
$function$;

REVOKE ALL ON FUNCTION fpl_telegram_squads.save_squad(bigint, text, integer[]),
    fpl_telegram_squads.load_squad(bigint, text),
    fpl_telegram_squads.delete_squad(bigint, text)
    FROM PUBLIC, anon, authenticated, service_role;

COMMIT;
