BEGIN;

CREATE FUNCTION fpl_manager_api.read_telegram_state(p_telegram_user_id bigint, p_season text)
RETURNS TABLE (manager_id text, state_version integer, next_gw integer, bank_tenths integer,
               free_transfers integer, purchases jsonb, player_names jsonb)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog
AS $function$
    SELECT m.manager_id, s.state_version, s.next_gw, s.bank_tenths, s.free_transfers,
           s.purchases, names.player_names
    FROM public.managers AS m
    CROSS JOIN LATERAL fpl_manager_api.read_state(m.manager_id, p_season, NULL) AS s
    CROSS JOIN LATERAL (
        SELECT jsonb_object_agg(p.player_id, p.name) AS player_names
        FROM jsonb_array_elements(s.purchases) AS h(purchase)
        JOIN public.players AS p
          ON p.season = p_season AND p.player_id = (h.purchase ->> 0)::integer
    ) AS names
    WHERE m.telegram_user_id = p_telegram_user_id;
$function$;

REVOKE ALL ON FUNCTION fpl_manager_api.read_telegram_state(bigint, text) FROM PUBLIC;

COMMIT;
