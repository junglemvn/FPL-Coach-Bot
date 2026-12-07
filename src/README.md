# Python source map

`src/` contains the reusable Python modules. The groups below describe what the
modules do. Keep the existing `src.<module>` imports and command paths when
adding code. The operator commands live in `scripts/`, and `main.py` and
`telegram_bot.py` are the two root entry points.

| Area | Modules |
| --- | --- |
| Collection and preparation | `collect_fpl.py`, `collect_players.py`, `collect_teams.py`, `download_dataset.py`, `data_preparation.py`, `defensive_contributions.py`, `fotmob_identity.py`, `import_fpl.py`, `incremental_fpl.py`, `refresh_fpl.py`, `refresh_fpl_incremental.py` |
| Forecasting and verification | `boosting_experiments.py`, `boosting_features.py`, `fpl_availability.py`, `fpl_final_pipeline.py`, `fpl_forecast_context.py`, `fpl_forecast_exports.py`, `fpl_rolling_forecasts.py`, `model_preparation.py`, `pipeline.py`, `pipeline_checks.py`, `pipeline_features.py`, `pipeline_inputs.py` |
| Storage and cloud | `cloud_refresh.py`, `cloud_restore_capture.py`, `fpl_postgres.py`, `pipeline_store.py`, `postgres_manager_store.py`, `postgres_pipeline_inputs.py` |
| Squad selection and replay | `fpl_manager.py`, `fpl_manager_replay.py`, `fpl_preseason.py`, `fpl_preseason_handoff.py`, `fpl_replay_audit.py`, `fpl_replay_review.py`, `fpl_squad_trials.py`, `public_squad_report.py`, `squad_assessment.py`, `squad_selection.py` |
| Research and analysis | `analysis_synthesis.py`, `current_player_analysis.py`, `current_team_analysis.py`, `eda_preparation.py`, `fpl_followup_diagnostics.py`, `player_analysis.py`, `plot_annotations.py`, `ranking_uncertainty.py`, `team_analysis.py` |
| Telegram support | `telegram_advice.py`, `telegram_fixtures.py`, `telegram_prompts.py`, `telegram_screenshot.py`, `telegram_stats.py`, `telegram_table.py` |

This map reflects the modules in this local directory. Check the GitHub branch
before using this list to reconcile deployed bot modules and migrations.

## Keep the repository root tidy

- Keep `main.py` and `telegram_bot.py` at the root. Docker and Compose use
  these entry points.
- Keep command-line utilities in `scripts/` and active workflows in
  `.github/workflows/`.
- Archive `README_public.md`, `gitignore_public.txt`, old patches, and draft
  YAML outside the repository once you have confirmed you no longer need them.
