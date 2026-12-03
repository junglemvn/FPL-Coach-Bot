"""Generate selected-model features and forecasts at one explicit deadline origin."""

import numpy as np
import pandas as pd

from .boosting_experiments import HISTORY_FEATURES, HISTORY_WINDOW
from .boosting_features import _attach_snapshots, _check_lags
from .data_preparation import MATCH_KEY, PLAYER_KEY, require_keys
from .fpl_availability import STATUS_FEATURES, attach_availability
from .fpl_final_pipeline import FEATURE_FIELDS, _ordered_matrix
from .fpl_forecast_context import CHANCE_FEATURES, _round_chances
from .fpl_forecast_exports import aggregate_gameweek_expectations
from .fpl_rolling_forecasts import Origin, _horizon_fixtures, _origin_history, _sides
from .pipeline_inputs import CLUB_KEY, FIXTURE_KEY, timestamp


def make_origin(tables, source, week, origin, deadline):
    players, events = tables["players"], tables["events"]
    captured = timestamp(source["roster_captured_at_utc"])
    status = players.status.where(
        players.status.isin(STATUS_FEATURES) & (players.news_added.isna() | players.news_added.le(captured))
    )
    chance = _round_chances(players, events.to_dict("records"), week).where(status.notna())
    roster = players[[*PLAYER_KEY, "fpl_team_id", "position", "web_name", "now_cost",
                      "can_select", "can_transact", "removed"]].rename(columns={"now_cost": "price_tenths"})
    # The solver indexes NumPy arrays with masks derived from these validated, non-null IDs.
    integers = ["fpl_player_id", "fpl_team_id", "price_tenths"]
    roster[integers] = roster[integers].astype("int64")
    roster = roster.assign(
        fpl_status=status, published_chance_pct=chance,
        selection_allowed=roster.can_select & roster.can_transact & ~roster.removed
        & ~status.isin(["u", "n"]) & ~chance.eq(0),
    )
    return Origin(week, origin, deadline, roster, events, tables["teams"], tables["fixtures"],
                  timestamp(source["schedule_captured_at_utc"]),
                  players.source_file.iloc[0], tables["fixtures"].source_file.iloc[0])


def features_at_origin(origin, history, results, encoder, audit):
    schedule = _horizon_fixtures(origin)
    sides = _sides(schedule)
    registry = origin.roster[[*PLAYER_KEY, "fpl_team_id", "position"]]
    targets = registry.merge(sides.loc[sides.kickoff_time.notna()], on=CLUB_KEY).assign(
        GW=origin.week, prediction_cutoff=origin.captured, prior_records=0,
    )
    require_keys(targets, MATCH_KEY, "horizon player-fixture targets")
    player, team, extension = _origin_history(origin, registry, history, results)
    raw = _attach_snapshots(targets, player, team)
    _check_lags(raw, player, team)
    long = extension.reindex(raw.fpl_player_id).set_axis(raw.index)
    used = long.source_latest.notna()
    audit.require("E", "frozen player history",
                  long.loc[used, "source_latest"].lt(origin.captured).all()
                  and long.history_records_10.eq(raw.prior_records.clip(upper=HISTORY_WINDOW)).all(),
                  "Consistent five/ten-fixture histories before origin",
                  {"latest": long.source_latest.max(), "fixture_rows": len(raw)},
                  "Player history crossed the origin or disagrees with base history")
    registered = origin.roster[[*PLAYER_KEY, "fpl_team_id", "fpl_status"]].rename(columns={
        "fpl_team_id": "snapshot_team_id", "fpl_status": "availability_status",
    }).assign(GW=origin.week, prediction_cutoff=origin.captured)
    availability, _ = attach_availability(raw, registered)
    chances = origin.roster.set_index("fpl_player_id").published_chance_pct
    chance = raw.fpl_player_id.map(chances).where(raw.event.eq(origin.week))
    matrix = _ordered_matrix(
        raw, long[HISTORY_FEATURES].astype(float), availability,
        chance.to_frame(CHANCE_FEATURES[0]), encoder,
    )
    audit.require("E", "ordered model predictors",
                  list(matrix) == FEATURE_FIELDS and not np.isinf(matrix.to_numpy()).any()
                  and chance.loc[raw.event.ne(origin.week)].isna().all(),
                  {"feature_count": 53, "later_round_chances": 0},
                  {"feature_count": len(matrix.columns), "rows": len(matrix),
                   "later_round_chances": int(chance.loc[raw.event.ne(origin.week)].notna().sum())},
                  "Invalid feature names, numeric values or round chance")
    keep = [*MATCH_KEY, "fpl_team_id", "opponent_fpl_team_id", "position", "was_home",
            "kickoff_time", "event", "prediction_cutoff", "prior_records"]
    keys = raw[keep].rename(columns={"event": "GW", "prediction_cutoff": "origin_utc"})
    history_audit = player.merge(
        extension.reset_index(), on="fpl_player_id", validate="one_to_one",
    )
    return keys, matrix, history_audit, team, sides


def aggregate_horizon(origin, fixture, sides, audit):
    weeks = list(origin.weeks)
    audit.require("F", "horizon event keys", set(weeks).issubset(origin.events.id),
                  weeks, origin.events.id.tolist(), "Missing horizon event metadata")
    unassigned = _sides(origin.schedule.loc[origin.schedule.event.isna()])
    totals = []
    deadlines = origin.events.set_index("id").deadline_time
    for week in weeks:
        scheduled = sides.loc[sides.event.eq(week)]
        # An undated postponed fixture leaves its clubs' schedule unresolved.
        maybe_in_week = unassigned.kickoff_time.isna() | (
            unassigned.kickoff_time.gt(deadlines.at[week])
            & unassigned.kickoff_time.lt(deadlines.get(week + 1, pd.Timestamp.max.tz_localize("UTC")))
        )
        uncertain = pd.concat([
            unassigned.loc[maybe_in_week, CLUB_KEY],
            scheduled.loc[scheduled.kickoff_time.isna(), CLUB_KEY],
        ]).drop_duplicates()
        if not origin.events.loc[origin.events.id.eq(week), "released"].item():
            uncertain = origin.teams[CLUB_KEY]
        totals.append(aggregate_gameweek_expectations(
            origin.roster[[*PLAYER_KEY, "fpl_team_id"]], scheduled[[*FIXTURE_KEY, "fpl_team_id"]],
            fixture.loc[fixture.GW.eq(week), [*MATCH_KEY, "expected_points"]],
            origin.teams, uncertain, week,
        ))
    return pd.concat(totals, ignore_index=True)


def validate_aggregation(audit, fixture, weekly, roster, schedule, weeks):
    require_keys(fixture, MATCH_KEY, "saved fixture forecasts")
    require_keys(weekly, [*PLAYER_KEY, "GW"], "saved weekly forecasts")
    counts = _sides(schedule).groupby(["season", "fpl_team_id", "event"]).size()
    expected = roster[[*PLAYER_KEY, "fpl_team_id"]].merge(
        pd.DataFrame({"GW": weeks}), how="cross",
    )
    expected["scheduled"] = [
        counts.get((row.season, row.fpl_team_id, row.GW), 0) for row in expected.itertuples()
    ]
    summed = fixture.groupby([*PLAYER_KEY, "GW"]).expected_points.agg(
        predicted="size", total="sum",
    ).reset_index()
    combined = expected.merge(weekly, on=[*PLAYER_KEY, "GW", "fpl_team_id"], how="outer",
                              indicator=True, validate="one_to_one")
    combined = combined.merge(summed, on=[*PLAYER_KEY, "GW"], how="outer", validate="one_to_one")
    blanks = combined.scheduled.eq(0)
    coverage = np.where(blanks, "verified_blank", "complete")
    valid = (combined._merge.eq("both") & combined.scheduled_fixtures.eq(combined.scheduled)
             & combined.forecast_fixtures.eq(combined.predicted.fillna(0))
             & combined.forecast_fixtures.eq(combined.scheduled)
             & combined.coverage.eq(coverage)
             & np.isclose(combined.expected_points, combined.total.fillna(0), rtol=0, atol=1e-8))
    audit.require("F", "fixture aggregation and grid", valid.all(), len(expected),
                  {"weekly_rows": len(weekly), "fixture_rows": len(fixture),
                   "coverage_counts": weekly.coverage.value_counts().to_dict(),
                   "failing_keys": combined.loc[~valid, [*PLAYER_KEY, "GW", "coverage"]]
                   .head(25).to_dict("records")},
                  "Unresolved schedule, missing prediction or incorrect gameweek total")


def forecast_origin(origin, keys, matrix, sides, model, audit):
    points = model.predict(matrix).astype(float) if len(matrix) else np.empty(0)
    audit.require("F", "finite fixture predictions", np.isfinite(points).all(), len(keys),
                  int(np.isfinite(points).sum()), "Non-finite model prediction")
    fixture = keys.assign(
        expected_points=points, published_chance_pct=matrix[CHANCE_FEATURES[0]].to_numpy(),
    )
    weekly = aggregate_horizon(origin, fixture, sides, audit)
    return fixture, weekly
