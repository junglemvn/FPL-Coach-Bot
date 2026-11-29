CREATE TABLE public.fpl_incremental_runs (
    season text NOT NULL,
    capture_id text NOT NULL,
    base_capture_id text NOT NULL,
    bulk_requests integer NOT NULL CHECK (bulk_requests >= 0),
    player_history_requests integer NOT NULL CHECK (player_history_requests >= 0),
    changed_rows integer NOT NULL CHECK (changed_rows >= 0),
    checked_fixtures jsonb NOT NULL,
    bootstrap_reconciled boolean NOT NULL,
    elapsed_seconds numeric NOT NULL CHECK (elapsed_seconds >= 0),
    PRIMARY KEY (season, capture_id),
    FOREIGN KEY (season, capture_id) REFERENCES public.collection_runs (season, capture_id),
    FOREIGN KEY (season, base_capture_id) REFERENCES public.collection_runs (season, capture_id)
);

CREATE TABLE public.fixture_result_coverage (
    season text NOT NULL,
    fixture_id integer NOT NULL,
    capture_id text NOT NULL,
    player_rows integer NOT NULL CHECK (player_rows > 0),
    PRIMARY KEY (season, fixture_id),
    FOREIGN KEY (season, fixture_id) REFERENCES public.fixtures (season, fixture_id),
    FOREIGN KEY (season, capture_id) REFERENCES public.collection_runs (season, capture_id)
);

CREATE TABLE public.player_performance_revisions (
    season text NOT NULL,
    player_id integer NOT NULL,
    fixture_id integer NOT NULL,
    capture_id text NOT NULL,
    previous_observation jsonb,
    observation jsonb NOT NULL,
    PRIMARY KEY (season, player_id, fixture_id, capture_id),
    FOREIGN KEY (season, player_id, fixture_id)
        REFERENCES public.player_performances (season, player_id, fixture_id),
    FOREIGN KEY (season, capture_id) REFERENCES public.collection_runs (season, capture_id)
);
