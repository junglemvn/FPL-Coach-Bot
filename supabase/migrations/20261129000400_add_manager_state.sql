CREATE TABLE public.managers (
    manager_id text PRIMARY KEY CHECK (manager_id ~ '^[A-Za-z0-9_-]{1,100}$'),
    telegram_user_id bigint UNIQUE,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE public.manager_roster_positions (
    season text NOT NULL,
    capture_id text NOT NULL,
    player_id integer NOT NULL,
    position text NOT NULL CHECK (position IN ('GK', 'DEF', 'MID', 'FWD')),
    PRIMARY KEY (season, capture_id, player_id),
    FOREIGN KEY (season, player_id, capture_id)
        REFERENCES public.player_snapshots (season, player_id, capture_id)
);

CREATE TABLE public.manager_states (
    manager_id text NOT NULL REFERENCES public.managers (manager_id),
    season text NOT NULL,
    state_version integer NOT NULL CHECK (state_version > 0),
    capture_id text NOT NULL,
    next_gw integer NOT NULL CHECK (next_gw BETWEEN 1 AND 39),
    bank_tenths integer NOT NULL CHECK (bank_tenths >= 0),
    free_transfers integer NOT NULL CHECK (free_transfers BETWEEN 0 AND 5),
    confirmed_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (manager_id, season, state_version),
    FOREIGN KEY (season, capture_id) REFERENCES public.collection_runs (season, capture_id)
);

CREATE TABLE public.manager_holdings (
    manager_id text NOT NULL,
    season text NOT NULL,
    state_version integer NOT NULL,
    player_id integer NOT NULL,
    purchase_price_tenths integer NOT NULL CHECK (purchase_price_tenths > 0),
    PRIMARY KEY (manager_id, season, state_version, player_id),
    FOREIGN KEY (manager_id, season, state_version)
        REFERENCES public.manager_states (manager_id, season, state_version),
    FOREIGN KEY (season, player_id) REFERENCES public.players (season, player_id)
);

CREATE TABLE public.applied_decisions (
    manager_id text NOT NULL,
    season text NOT NULL,
    decision_id text NOT NULL CHECK (decision_id ~ '^[A-Za-z0-9_-]{1,100}$'),
    recommendation_run_id text,
    target_gw integer CHECK (target_gw BETWEEN 1 AND 38),
    prior_state_version integer CHECK (prior_state_version > 0),
    resulting_state_version integer NOT NULL,
    confirmed_at timestamptz NOT NULL DEFAULT now(),
    receipt_reference text,
    confirmed_payload jsonb NOT NULL,
    PRIMARY KEY (manager_id, season, decision_id),
    UNIQUE (manager_id, season, recommendation_run_id),
    UNIQUE (manager_id, season, resulting_state_version),
    CHECK (resulting_state_version = coalesce(prior_state_version, 0) + 1),
    CHECK ((recommendation_run_id IS NULL) = (target_gw IS NULL)),
    FOREIGN KEY (manager_id, season, prior_state_version)
        REFERENCES public.manager_states (manager_id, season, state_version),
    FOREIGN KEY (manager_id, season, resulting_state_version)
        REFERENCES public.manager_states (manager_id, season, state_version)
);

ALTER TABLE public.managers ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.manager_roster_positions ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.manager_states ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.manager_holdings ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.applied_decisions ENABLE ROW LEVEL SECURITY;

CREATE FUNCTION public.confirm_manager_state(
    p_manager_id text, p_season text, p_expected_version integer, p_capture_id text,
    p_next_gw integer, p_bank_tenths integer, p_free_transfers integer,
    p_holdings jsonb, p_decision_id text, p_recommendation_run_id text DEFAULT NULL,
    p_target_gw integer DEFAULT NULL, p_receipt_reference text DEFAULT NULL
) RETURNS integer
LANGUAGE plpgsql
SET search_path = pg_catalog, public
AS $function$
DECLARE
    v_latest integer;
    v_current_next_gw integer;
    v_holdings jsonb;
    v_payload jsonb;
    v_saved public.applied_decisions%ROWTYPE;
    v_positions jsonb;
BEGIN
    IF p_manager_id IS NULL OR p_manager_id !~ '^[A-Za-z0-9_-]{1,100}$'
       OR p_decision_id IS NULL OR p_decision_id !~ '^[A-Za-z0-9_-]{1,100}$'
       OR p_season IS NULL OR p_capture_id IS NULL
       OR p_expected_version IS NULL OR p_expected_version < 0
       OR p_bank_tenths IS NULL OR p_bank_tenths < 0
       OR p_free_transfers IS NULL OR p_free_transfers NOT BETWEEN 0 AND 5
       OR p_next_gw IS NULL OR p_next_gw NOT BETWEEN 1 AND 39
       OR (p_recommendation_run_id IS NULL) <> (p_target_gw IS NULL)
       OR (p_target_gw IS NOT NULL AND
           (p_target_gw NOT BETWEEN 1 AND 38 OR p_next_gw <> p_target_gw + 1
            OR p_receipt_reference IS NULL OR btrim(p_receipt_reference) = '')) THEN
        RAISE EXCEPTION 'Invalid or incomplete manager confirmation' USING ERRCODE = '22023';
    END IF;

    IF jsonb_typeof(p_holdings) IS DISTINCT FROM 'array' THEN
        RAISE EXCEPTION 'Holdings must be an array' USING ERRCODE = '22023';
    END IF;
    IF jsonb_array_length(p_holdings) <> 15 THEN
        RAISE EXCEPTION 'Confirm exactly 15 players with purchase prices' USING ERRCODE = '22023';
    END IF;
    IF EXISTS (
        SELECT 1 FROM jsonb_to_recordset(p_holdings) AS h(player_id integer, purchase_price_tenths integer)
        GROUP BY h.player_id
        HAVING count(*) <> 1 OR h.player_id IS NULL OR h.player_id <= 0
            OR min(h.purchase_price_tenths) IS NULL OR min(h.purchase_price_tenths) <= 0
    ) THEN
        RAISE EXCEPTION 'Player IDs must be distinct and purchase prices positive' USING ERRCODE = '22023';
    END IF;
    SELECT jsonb_agg(to_jsonb(h) ORDER BY h.player_id) INTO v_holdings
    FROM jsonb_to_recordset(p_holdings) AS h(player_id integer, purchase_price_tenths integer);

    v_payload := jsonb_build_object(
        'expected_version', p_expected_version, 'capture_id', p_capture_id,
        'next_gw', p_next_gw, 'bank_tenths', p_bank_tenths, 'free_transfers', p_free_transfers,
        'recommendation_run_id', p_recommendation_run_id, 'target_gw', p_target_gw,
        'receipt_reference', p_receipt_reference, 'holdings', v_holdings
    );

    PERFORM pg_advisory_xact_lock(hashtext('manager_state:' || p_manager_id), hashtext(p_season));
    SELECT * INTO v_saved FROM public.applied_decisions
    WHERE manager_id = p_manager_id AND season = p_season AND decision_id = p_decision_id;
    IF FOUND THEN
        IF v_saved.confirmed_payload <> v_payload THEN
            RAISE EXCEPTION 'Decision ID was already used with a different confirmation' USING ERRCODE = '23505';
        END IF;
        RETURN v_saved.resulting_state_version;
    END IF;
    IF p_recommendation_run_id IS NOT NULL AND EXISTS (
        SELECT 1 FROM public.applied_decisions
        WHERE manager_id = p_manager_id AND season = p_season
          AND recommendation_run_id = p_recommendation_run_id
    ) THEN
        RAISE EXCEPTION 'Recommendation was already applied' USING ERRCODE = '23505';
    END IF;
    SELECT max(state_version) INTO v_latest FROM public.manager_states
    WHERE manager_id = p_manager_id AND season = p_season;
    IF coalesce(v_latest, 0) <> p_expected_version THEN
        RAISE EXCEPTION 'Stale manager state version: expected %, found %',
            p_expected_version, coalesce(v_latest, 0) USING ERRCODE = '40001';
    END IF;
    IF p_target_gw IS NOT NULL THEN
        SELECT next_gw INTO v_current_next_gw FROM public.manager_states
        WHERE manager_id = p_manager_id AND season = p_season AND state_version = v_latest;
        IF v_current_next_gw IS DISTINCT FROM p_target_gw THEN
            RAISE EXCEPTION 'Recommendation target gameweek differs from the confirmed state'
                USING ERRCODE = '22023';
        END IF;
    END IF;

    WITH positions AS (
        SELECT r.position, count(*) AS n
        FROM jsonb_to_recordset(v_holdings) AS h(player_id integer, purchase_price_tenths integer)
        JOIN public.manager_roster_positions AS r
          ON (r.season, r.capture_id, r.player_id) = (p_season, p_capture_id, h.player_id)
        GROUP BY r.position
    )
    SELECT jsonb_object_agg(position, n) INTO v_positions FROM positions;
    IF v_positions IS DISTINCT FROM '{"GK":2,"DEF":5,"MID":5,"FWD":3}'::jsonb THEN
        RAISE EXCEPTION 'Roster requires verified positions: 2 GK, 5 DEF, 5 MID and 3 FWD'
            USING ERRCODE = '22023';
    END IF;
    IF EXISTS (
        SELECT 1 FROM jsonb_to_recordset(v_holdings) AS h(player_id integer, purchase_price_tenths integer)
        JOIN public.player_snapshots AS p
          ON (p.season, p.capture_id, p.player_id) = (p_season, p_capture_id, h.player_id)
        GROUP BY p.club_id HAVING count(*) > 3
    ) THEN
        RAISE EXCEPTION 'Roster exceeds three players from a club' USING ERRCODE = '22023';
    END IF;

    INSERT INTO public.managers (manager_id) VALUES (p_manager_id) ON CONFLICT DO NOTHING;
    INSERT INTO public.manager_states
        (manager_id, season, state_version, capture_id, next_gw, bank_tenths, free_transfers)
    VALUES (p_manager_id, p_season, p_expected_version + 1, p_capture_id,
            p_next_gw, p_bank_tenths, p_free_transfers);
    INSERT INTO public.manager_holdings (manager_id, season, state_version, player_id, purchase_price_tenths)
    SELECT p_manager_id, p_season, p_expected_version + 1, player_id, purchase_price_tenths
    FROM jsonb_to_recordset(v_holdings) AS h(player_id integer, purchase_price_tenths integer);
    INSERT INTO public.applied_decisions
        (manager_id, season, decision_id, recommendation_run_id, target_gw, prior_state_version,
         resulting_state_version, receipt_reference, confirmed_payload)
    VALUES (p_manager_id, p_season, p_decision_id, p_recommendation_run_id, p_target_gw, v_latest,
            p_expected_version + 1, p_receipt_reference, v_payload);
    RETURN p_expected_version + 1;
END;
$function$;

REVOKE EXECUTE ON FUNCTION public.confirm_manager_state(
    text, text, integer, text, integer, integer, integer, jsonb, text, text, integer, text
) FROM PUBLIC;
