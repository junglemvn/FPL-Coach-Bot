"""Export upcoming fixtures from a verified saved run."""

import argparse
import json
from numbers import Real
from pathlib import Path

import pandas as pd

from src.pipeline import verify_run
from src.pipeline_inputs import timestamp


def fixture_difficulty(value) -> int | None:
    if isinstance(value, Real) and not isinstance(value, bool) and value in {1, 2, 3, 4, 5}:
        return int(value)
    return None


def read_fixtures(run_dir: Path, *, now=None) -> dict:
    _, saved, _, _ = verify_run(run_dir)
    tables = pd.read_pickle(run_dir / "inputs/runtime_tables.pkl")
    season = saved["season"]
    events, teams, fixtures = (
        tables[name].loc[tables[name].season.eq(season)]
        for name in ("events", "teams", "fixtures")
    )
    cutoff = pd.Timestamp.now(tz="UTC") if now is None else timestamp(now)
    upcoming = events.loc[events.deadline_time.gt(cutoff)].sort_values(["deadline_time", "id"])
    gameweeks = [int(event_id) for event_id in upcoming.id.head(3)]

    teams = teams.set_index("fpl_team_id")
    schedule = []
    # Use FPL's rating for each side of the fixture. Older runs may lack these columns.
    for gameweek in gameweeks:
        slate = fixtures.loc[fixtures.event.eq(gameweek)].sort_values(["kickoff_time", "fpl_fixture_id"])
        schedule.extend({
            "gameweek": gameweek,
            "home": teams.at[fixture.home_fpl_team_id, "short_name"],
            "away": teams.at[fixture.away_fpl_team_id, "short_name"],
            "home_difficulty": fixture_difficulty(getattr(fixture, "team_h_difficulty", None)),
            "away_difficulty": fixture_difficulty(getattr(fixture, "team_a_difficulty", None)),
        } for fixture in slate.itertuples(index=False))

    return {
        "gameweeks": gameweeks,
        "clubs": teams[["name", "short_name"]].to_dict("records"),
        "fixtures": schedule,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path)
    args = parser.parse_args()
    print(json.dumps(read_fixtures(args.run_dir.resolve()), allow_nan=False))


if __name__ == "__main__":
    main()
