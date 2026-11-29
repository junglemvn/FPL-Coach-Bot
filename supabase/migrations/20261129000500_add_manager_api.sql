BEGIN;

CREATE SCHEMA fpl_manager_api;
REVOKE ALL ON SCHEMA fpl_manager_api FROM PUBLIC;

CREATE FUNCTION fpl_manager_api.read_state(p_manager_id text, p_season text, p_version integer)
RETURNS TABLE (state_version integer, next_gw integer, bank_tenths integer,
               free_transfers integer, purchases jsonb)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog
AS $function$
    SELECT s.state_version, s.next_gw, s.bank_tenths, s.free_transfers,
           coalesce(h.purchases, '[]'::jsonb)
    FROM (
        SELECT * FROM public.manager_states AS s
        WHERE s.manager_id = p_manager_id AND s.season = p_season
          AND (p_version IS NULL OR s.state_version = p_version)
        ORDER BY s.state_version DESC
        LIMIT 1
    ) AS s
    CROSS JOIN LATERAL (
        SELECT jsonb_agg(jsonb_build_array(h.player_id, h.purchase_price_tenths)
                         ORDER BY h.player_id) AS purchases
        FROM public.manager_holdings AS h
        WHERE (h.manager_id, h.season, h.state_version) = (s.manager_id, s.season, s.state_version)
    ) AS h;
$function$;

CREATE FUNCTION fpl_manager_api.apply_decision(
    p_manager_id text, p_season text, p_expected_version integer, p_capture_id text,
    p_next_gw integer, p_bank_tenths integer, p_free_transfers integer,
    p_holdings jsonb, p_decision_id text, p_run_id text, p_target_gw integer, p_receipt_reference text
) RETURNS TABLE (state_version integer, applied boolean)
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog
AS $function$
DECLARE
    v_already_applied boolean;
BEGIN
    IF p_expected_version IS NULL OR p_expected_version < 1 OR nullif(btrim(p_run_id), '') IS NULL
       OR p_target_gw IS NULL OR jsonb_typeof(p_holdings) IS DISTINCT FROM 'array' THEN
        RAISE EXCEPTION 'Applying a recommendation requires a confirmed squad and a run' USING ERRCODE = '22023';
    END IF;
    IF jsonb_array_length(p_holdings) <> 15 THEN
        RAISE EXCEPTION 'Applying a recommendation requires exactly 15 holdings' USING ERRCODE = '22023';
    END IF;

    -- Use the same lock as confirm_manager_state, including for direct SQL confirmations.
    PERFORM pg_advisory_xact_lock(hashtext('manager_state:' || p_manager_id), hashtext(p_season));
    SELECT EXISTS (
        SELECT 1 FROM public.applied_decisions AS d
        WHERE (d.manager_id, d.season, d.decision_id) = (p_manager_id, p_season, p_decision_id)
    ) INTO v_already_applied;

    -- A trusted caller supplies positions from independently verified, dated run evidence.
    INSERT INTO public.manager_roster_positions (season, capture_id, player_id, position)
    SELECT p_season, p_capture_id, h.player_id, h.position
    FROM jsonb_to_recordset(p_holdings) AS h(player_id integer, position text)
    ORDER BY h.player_id
    ON CONFLICT (season, capture_id, player_id) DO NOTHING;

    IF EXISTS (
        SELECT 1 FROM jsonb_to_recordset(p_holdings) AS h(player_id integer, position text)
        JOIN public.manager_roster_positions AS r
          ON (r.season, r.capture_id, r.player_id) = (p_season, p_capture_id, h.player_id)
        WHERE r.position IS DISTINCT FROM h.position
    ) THEN
        RAISE EXCEPTION 'Roster positions differ from the committed capture' USING ERRCODE = '22023';
    END IF;

    RETURN QUERY SELECT public.confirm_manager_state(
        p_manager_id, p_season, p_expected_version, p_capture_id, p_next_gw, p_bank_tenths,
        p_free_transfers, p_holdings, p_decision_id, p_run_id, p_target_gw, p_receipt_reference
    ), NOT v_already_applied;
END;
$function$;

REVOKE ALL ON ALL FUNCTIONS IN SCHEMA fpl_manager_api FROM PUBLIC;

COMMIT;
