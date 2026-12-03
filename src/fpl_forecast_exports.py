"""Export fixture expectations and roster-preserving gameweek totals."""

from datetime import datetime, timezone
import json
from pathlib import Path

import numpy as np
import pandas as pd

from .data_preparation import MATCH_KEY, PLAYER_KEY, require_keys
from .fpl_final_pipeline import (
    FEATURE_FIELDS,
    build_upcoming_inference_features,
    file_digest,
)
from .fpl_final_pipeline import load_upcoming_snapshot


def aggregate_gameweek_expectations(roster, scheduled, forecasts, teams, uncertain, gw):
    """Preserve blanks and withhold totals for incomplete schedules or predictions."""
    team_key = ["season", "fpl_team_id"]
    require_keys(roster, PLAYER_KEY, "forecast roster")
    require_keys(
        scheduled, ["season", "fpl_fixture_id", "fpl_team_id"], "gameweek fixtures"
    )
    require_keys(forecasts, MATCH_KEY, "fixture expectations")
    expected = roster[PLAYER_KEY + ["fpl_team_id"]].merge(
        scheduled,
        on=team_key,
        how="inner",
        validate="many_to_many",
    )
    require_keys(expected, MATCH_KEY, "expected player-fixtures")
    aligned = expected.merge(
        forecasts[MATCH_KEY + ["expected_points"]],
        on=MATCH_KEY,
        how="outer",
        validate="one_to_one",
        indicator=True,
    )
    if aligned._merge.eq("right_only").any():
        raise ValueError("A forecast has no compatible roster and fixture entry")
    totals = aligned.groupby(PLAYER_KEY).expected_points.agg(
        scheduled_fixtures="size",
        forecast_fixtures="count",
        expected_points=lambda points: points.sum(min_count=1),
    )
    gameweek = roster.merge(
        totals.reset_index(), on=PLAYER_KEY, how="left", validate="one_to_one"
    ).assign(GW=gw)
    counts = ["scheduled_fixtures", "forecast_fixtures"]
    gameweek[counts] = gameweek[counts].fillna(0).astype(int)
    clubs = pd.MultiIndex.from_frame(gameweek[team_key])
    known_club = clubs.isin(pd.MultiIndex.from_frame(teams[team_key]))
    uncertain_schedule = clubs.isin(pd.MultiIndex.from_frame(uncertain[team_key]))
    missing_schedule = ~known_club | uncertain_schedule
    blank = ~missing_schedule & gameweek.scheduled_fixtures.eq(0)
    missing_prediction = (
        ~missing_schedule
        & ~blank
        & gameweek.forecast_fixtures.ne(
            gameweek.scheduled_fixtures,
        )
    )
    gameweek.loc[blank, "expected_points"] = 0.0
    gameweek.loc[missing_schedule | missing_prediction, "expected_points"] = np.nan
    gameweek["coverage"] = np.select(
        [missing_schedule, blank, missing_prediction],
        ["missing_schedule", "verified_blank", "missing_prediction"],
        default="complete",
    )
    return gameweek


def export_frozen_upcoming(root, snapshot_dir):
    """Score a fresh official FPL batch with the frozen model."""
    from xgboost import XGBRegressor

    root, snapshot_dir = Path(root), Path(snapshot_dir)
    directory = root / "data/processed/modelling"
    manifest_path = directory / "fpl_frozen_availability_chance_v4_manifest.json"
    frozen = json.loads(manifest_path.read_text())
    model_path = directory / "fpl_frozen_availability_chance_v4.json"
    if file_digest(model_path) != frozen["output_sha256"][model_path.name]:
        raise ValueError("Saved model differs from the frozen model")
    for name, digest in frozen["input_sha256"].items():
        if file_digest(root / name) != digest:
            raise ValueError(f"Frozen input changed: {name}")

    players, events, fixtures, teams, gw = load_upcoming_snapshot(snapshot_dir)
    stamp = players.retrieved_at_utc.iloc[0]
    season = players.season.unique().item()
    positions = pd.DataFrame({"position": frozen["position_categories"]})
    from sklearn.preprocessing import OneHotEncoder

    encoder = OneHotEncoder(handle_unknown="ignore", sparse_output=False)
    encoder.fit(positions)
    if encoder.categories_[0].tolist() != frozen["position_categories"]:
        raise ValueError("Position encoding differs from the frozen contract")

    eda_path = root / "data/processed/fpl_eda_tables.pkl"
    eda = pd.read_pickle(eda_path)
    matches = eda["player_matches"].loc[eda["player_matches"].season.eq(season)]
    matrix = build_upcoming_inference_features(
        players,
        events,
        fixtures,
        matches,
        teams,
        gw,
        encoder,
    )
    if matrix["predictors"].columns.tolist() != FEATURE_FIELDS:
        raise ValueError("Upcoming model features differ from the frozen contract")
    model = XGBRegressor()
    model.load_model(model_path)
    if model.get_booster().feature_names != FEATURE_FIELDS:
        raise ValueError("Saved booster feature order differs from the frozen contract")
    values = model.predict(matrix["predictors"])
    if not np.isfinite(values).all():
        raise ValueError("Frozen booster returned non-finite predictions")

    roster = players[
        [
            *PLAYER_KEY,
            "fpl_team_id",
            "web_name",
            "position",
            "now_cost",
            "status",
        ]
    ].copy()
    roster = roster.rename(columns={"now_cost": "price_tenths", "status": "fpl_status"})
    roster["price_m"] = roster.price_tenths / 10
    roster = roster.merge(
        teams[["season", "fpl_team_id", "short_name"]].rename(
            columns={"short_name": "club"}
        ),
        on=["season", "fpl_team_id"],
        how="left",
        validate="many_to_one",
    )
    forecast = (
        matrix["keys"]
        .drop(columns="position")
        .assign(
            expected_points=values,
            availability_status_used=matrix["status"],
            published_chance_pct=matrix["predictors"].fpl_chance_of_playing,
        )
        .merge(roster, on=PLAYER_KEY, how="left", validate="many_to_one")
    )
    require_keys(forecast, MATCH_KEY, "upcoming fixture expectations")
    assert len(forecast) == len(matrix["keys"])

    schedule = fixtures.loc[fixtures.event.eq(gw)]
    later = events.loc[events.deadline_time.gt(matrix["keys"].prediction_cutoff.iloc[0])]
    upper = later.deadline_time.min()
    lower = matrix["keys"].prediction_cutoff.iloc[0]
    within_window = fixtures.kickoff_time.ge(lower) & (
        pd.isna(upper) | fixtures.kickoff_time.lt(upper)
    )
    unsettled = fixtures.loc[
        fixtures.event.isna()
        & ~fixtures.started.fillna(False)
        & (fixtures.kickoff_time.isna() | within_window)
    ]
    side_fields = ["home_fpl_team_id", "away_fpl_team_id"]
    team_key = ["season", "fpl_team_id"]
    scheduled = schedule.melt(
        id_vars=["season", "fpl_fixture_id"],
        value_vars=side_fields,
        value_name="fpl_team_id",
    ).drop(columns="variable")
    uncertain = unsettled.melt(
        id_vars=["season"],
        value_vars=side_fields,
        value_name="fpl_team_id",
    )[team_key].drop_duplicates()
    gameweek = aggregate_gameweek_expectations(
        roster, scheduled, forecast, teams, uncertain, gw
    )
    assert len(gameweek) == len(roster)
    for frame in (forecast, gameweek):
        frame["captured_at_utc"] = stamp
        frame["model_version"] = frozen["schema_version"]
    gameweek["prediction_cutoff"] = matrix["keys"].prediction_cutoff.iloc[0]

    output = root / "data/processed/forecasts" / f"{season}_GW{gw:02d}_{snapshot_dir.name}"
    output.mkdir(parents=True, exist_ok=True)
    files = {
        "fixture_expectations_v4.csv": forecast,
        "gameweek_expectations_v4.csv": gameweek,
    }
    for name, frame in files.items():
        frame.to_csv(output / name, index=False)
    prepared_path = output / "upcoming_predictors_v4.pkl"
    pd.to_pickle(matrix, prepared_path)
    latest_matches = fixtures.loc[
        fixtures.finished
        & fixtures.kickoff_time.add(
            pd.Timedelta(hours=frozen["result_delay_hours"]),
        ).lt(stamp),
    ]
    receipt = {
        "schema_version": "fpl_upcoming_forecast_receipt_v4",
        "model_version": frozen["schema_version"],
        "model_sha256": file_digest(model_path),
        "snapshot_manifest_sha256": file_digest(snapshot_dir / "manifest.json"),
        "feature_history_sha256": file_digest(eda_path),
        "captured_at_utc": stamp.isoformat(),
        "forecasted_at_utc": datetime.now(timezone.utc).isoformat(),
        "season": season,
        "gameweek": gw,
        "deadline_utc": lower.isoformat(),
        "latest_eligible_fixture_kickoff_utc": latest_matches.kickoff_time.max().isoformat(),
        "history_through_gameweek": int(latest_matches.event.max()),
        "fixture_rows": len(forecast),
        "roster_rows": len(gameweek),
        "coverage": gameweek.coverage.value_counts().to_dict(),
        "output_sha256": {
            name: file_digest(output / name) for name in [*files, prepared_path.name]
        },
    }
    (output / "forecast_receipt_v4.json").write_text(json.dumps(receipt, indent=2) + "\n")
    return output, receipt
