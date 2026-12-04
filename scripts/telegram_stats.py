"""Export player stats and target-gameweek forecasts from a verified saved run."""

import argparse
import json
from pathlib import Path

import pandas as pd

from scripts.telegram_screenshot import screenshot_roster
from src.data_preparation import PLAYER_KEY
from src.pipeline import verify_run
from src.pipeline_inputs import FIXTURE_KEY, history_fixture_scope, timestamp


HISTORY_FIELDS = {"goals_scored": "goals", "assists": "assists", "P_off": "points"}


def official_history(tables, saved):
    season = saved["season"]
    fixtures = tables["fixtures"]
    events = tables["events"]
    prior, ready = history_fixture_scope(
        fixtures.loc[fixtures.season.eq(season)], saved["target_GW"],
        timestamp(saved["origin_utc"]), events.loc[events.season.eq(season)],
    )
    settled = prior.loc[ready & prior.event.le(saved["history_through_GW"]), FIXTURE_KEY]
    fields = [*FIXTURE_KEY, "fpl_player_id", "GW", *HISTORY_FIELDS]
    history = tables["player_matches"].reindex(columns=fields).merge(
        settled, on=FIXTURE_KEY, how="inner", validate="many_to_one",
    )
    return history.rename(columns=HISTORY_FIELDS)


def stat_totals(history, keys):
    fields = list(HISTORY_FIELDS.values())
    grouped = history.groupby(keys)
    counts = grouped[fields].count()
    totals = grouped[fields].sum().where(counts.eq(grouped.size(), axis="index"))
    return {
        key: {field: None if pd.isna(value) else int(value) for field, value in row.items()}
        for key, row in totals.to_dict("index").items()
    }


def read_player_stats(run_dir: Path) -> dict:
    _, saved, _, _ = verify_run(run_dir)
    season, target = saved["season"], saved["target_GW"]
    tables = pd.read_pickle(run_dir / "inputs/runtime_tables.pkl")
    roster = screenshot_roster({
        name: tables[name].loc[tables[name].season.eq(season)] for name in ("players", "teams")
    })
    history = official_history(tables, saved)
    season_totals = stat_totals(history, PLAYER_KEY)
    gameweeks = {}
    for (row_season, player_id, week), totals in stat_totals(history, [*PLAYER_KEY, "GW"]).items():
        gameweeks.setdefault((row_season, player_id), {})[str(int(week))] = totals

    forecast = pd.read_csv(run_dir / "forecasts/gameweek_forecasts.csv", float_precision="round_trip")
    target_forecast = forecast.loc[forecast.season.eq(season) & forecast.GW.eq(target)].set_index(PLAYER_KEY)
    forecasts = target_forecast[["expected_points", "coverage"]].to_dict("index")
    for row in roster:
        del row["fpl_team_id"]
        key = season, row["fpl_player_id"]
        prediction = forecasts.get(key, {})
        points = prediction.get("expected_points")
        coverage = prediction.get("coverage")
        row.update(
            season=season_totals.get(key),
            weeks=gameweeks.get(key, {}),
            expected_points=None if pd.isna(points) else float(points),
            forecast_coverage=None if pd.isna(coverage) else coverage,
        )

    return {
        **{key: saved[key] for key in (
            "target_GW", "history_through_GW", "roster_captured_at_utc", "deadline_utc",
        )},
        "players": roster,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path)
    args = parser.parse_args()
    print(json.dumps(read_player_stats(args.run_dir.resolve()), allow_nan=False))


if __name__ == "__main__":
    main()
