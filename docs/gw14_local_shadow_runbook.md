# GW14 research follow-up

Frozen v4 and the existing one-transfer cap remain the defaults. Run these
checks locally with Python 3.11 and the existing requirements-runtime.lock.
Use trusted run directories and local artifacts. Pickle and joblib inputs can
execute code when loaded. Keep captures, models, receipts that describe private
inputs, manager states and all shadow results outside Git and hosted logs.

## Minutes shadow

Use a completed run with a dated pre-deadline capture. Set RUN_DIR to the
verified run directory. The following uses the existing study artifacts.

```sh
python main.py verify --run-dir "$RUN_DIR"
mkdir -p data/shadow/minutes
python -m scripts.shadow_minutes "$RUN_DIR" \
  --model reports/gw14_decision_study/minutes_challenger.joblib \
  --receipt reports/gw14_decision_study/minutes_development.json \
  --history data/processed/fpl_eda_tables.pkl \
  --output "data/shadow/minutes/$(basename "$RUN_DIR").json"
```

After the gameweek settles, rerun to a new filename and append
`--settled-matches /private/path/to/settled-player-matches.pkl`. Use the official
player-fixture table in the same format as the study. Compare scored and
unscored counts, expected-minutes MAE and P(60+) Brier. The report covers the
target gameweek and uses the study's empirical minutes baseline. Keep it out
of points forecasts and selection while the downstream experiment is pending.

## Early-weight shadow

Set FIRST_RUN to a verified managed run and NEXT_RUN to a verified run for
the immediately following gameweek. Start with a new local series name.

```sh
python -m src.fpl_early_weight_shadow --series local-pilot "$FIRST_RUN" "$NEXT_RUN"
```

Inspect `data/shadow/early_weight/local-pilot/receipt.json`. Check the source
capture, deadline lead, solver status and carried holdings for each arm.
Append one new consecutive verified run at a time using the same series name.
Each arm optimizes its own holdings and uses the existing free-transfer cap.
Evaluate on settled results with official autosubs and captaincy before using
the weighting for advice.

## Banked free transfers

Use a local copy of a managed state for the target gameweek. Set STATE_JSON to
its path, CAPTURE_ID to a locally available dated capture, and TARGET_GW to its
gameweek number.

```sh
python main.py run --mode offline --season 2026_2027 \
  --gameweek "$TARGET_GW" --capture-id "$CAPTURE_ID" \
  --selection manage --state "$STATE_JSON" \
  --require-history-through "$((TARGET_GW - 1))" \
  --banked-free-transfers --dry-run
python main.py verify --run-dir "$BANKED_RUN_DIR"
```

Set BANKED_RUN_DIR to the output directory printed by the run. Repeat without
the flag on the original state for the baseline. Verify the flag in the
manifest and report, balance the purchases against bank and sale proceeds, and
check the selected moves, carryover and zero point hits. Use the synthetic
bundle test to verify that the solver can choose two moves when neither move
alone improves the objective within budget. A real state with two available
moves may still yield zero or one recommended move.

## Hosted staging and rollback

No Supabase migration, Railway deploy, new environment variable, new secret
or challenger upload is needed for this local pilot. Use the local smoke
checks above. For an optional baseline regression after a future authorized
merge, open GitHub Actions, choose **Staging forecast replay**, select
`main`, enter an existing staging `capture_id` and its eligible `gameweek`,
and choose **Run workflow**. The existing `fpl-staging` configuration restores
the existing frozen v4 files and verifies a fresh replay. It provides baseline
coverage only. No Railway action is needed to interpret that result.

Rollback locally by omitting the banked flag and stopping the two shadow
commands. Start any restarted shadow pilot under a new series name. Keep
completed receipts private for comparison. Hosted state requires no rollback
for a local pilot.
