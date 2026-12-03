-- Run in fpl_dev after applying the incremental-refresh migration.
GRANT INSERT ON public.fpl_incremental_runs, public.player_performance_revisions TO fpl_refresh;
GRANT SELECT, INSERT, UPDATE ON public.fixture_result_coverage TO fpl_refresh;
