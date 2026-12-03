"""Frozen predictor matrices for final evaluation and pre-deadline inference."""

from hashlib import sha256
import json
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.preprocessing import OneHotEncoder

from .boosting_experiments import (
    HISTORY_FEATURES,
    HISTORY_HALF_LIFE,
    HISTORY_WINDOW,
    _development_history,
    _extension_snapshot,
)
from .boosting_features import (
    POSITIONS,
    RAW_FEATURES,
    PLAYER_WINDOW,
    TEAM_WINDOW,
    TEAM_PRIOR,
    _attach_snapshots,
    _check_lags,
    _eligible,
    _model_activity,
    _ordered_history,
    _player_snapshot,
    _team_snapshot,
)
from .data_preparation import MATCH_KEY, require_keys
from .fpl_availability import (
    AVAILABILITY_FEATURES,
    STATUS_FEATURES,
    SNAPSHOT_KEY,
    attach_availability,
    read_archived_availability,
)
from .fpl_forecast_context import CHANCE_FEATURES, _round_chances, archived_playing_chances
from .model_preparation import SEASON_SPLITS, modelling_rows, prediction_calendar
from .player_analysis import expected_coverage
from .team_analysis import team_results


RESULT_DELAY_HOURS = 24
FROZEN_MODEL = "status_chance"
SCOPE_FIELDS = [*MATCH_KEY, "position", "GW", "prediction_cutoff", "kickoff_time"]
EXPECTED_BASE_POSITIONS = ["DEF", "FWD", "GK", "MID"]
FEATURE_FIELDS = [
    *(name for name in RAW_FEATURES if name != "position"),
    *(f"position_{name}" for name in EXPECTED_BASE_POSITIONS),
    *HISTORY_FEATURES,
    *AVAILABILITY_FEATURES,
    *CHANCE_FEATURES,
]


def file_digest(path):
    with Path(path).open("rb") as source:
        return sha256(source.read()).hexdigest()


def check_partition(rows, splits):
    require_keys(rows, MATCH_KEY, "frozen feature target rows")
    expected = rows.season.map(SEASON_SPLITS)
    if (
        rows.empty
        or set(rows.split.unique()) != set(splits)
        or not rows.split.eq(expected).all()
    ):
        raise ValueError(f"Expected original partitions {sorted(splits)}")


def fit_final_position_encoder(development):
    """Fit final preprocessing on the two training seasons and validation season."""
    check_partition(development, {"train", "validation"})
    encoder = OneHotEncoder(handle_unknown="ignore", sparse_output=False)
    encoder.fit(development[["position"]])
    if set(encoder.categories_[0]) != POSITIONS:
        raise ValueError("The final fit requires all four established positions")
    return encoder


def _scoped_history_a(targets, observed, source_matches, coverage):
    """Share Group A snapshot calculations with development, using explicit observed history."""
    keys = [*SNAPSHOT_KEY, "fpl_player_id"]
    source = _development_history(
        observed,
        source_matches,
        coverage,
        pd.Timedelta(hours=RESULT_DELAY_HOURS),
    )
    snapshots = []
    for (season, gw, cutoff), group in targets.groupby(SNAPSHOT_KEY, sort=False):
        eligible = _eligible(source[season], gw, cutoff)
        snapshot = _extension_snapshot(eligible, group.fpl_player_id.unique())
        dated = snapshot.assign(season=season, GW=gw, prediction_cutoff=cutoff)
        snapshots.append(
            dated[[*keys, *HISTORY_FEATURES, "source_latest", "source_gameweeks"]]
        )
    audit = pd.concat(snapshots, ignore_index=True)
    require_keys(audit, keys, "scoped Group A history")
    used = audit.loc[audit.source_latest.notna()]
    if not used.source_latest.lt(used.prediction_cutoff).all() or any(
        gw in source_gws for gw, source_gws in zip(used.GW, used.source_gameweeks)
    ):
        raise ValueError("A Group A history source crossed its prediction boundary")
    joined = targets[keys].merge(
        audit[keys + HISTORY_FEATURES],
        on=keys,
        how="left",
        validate="many_to_one",
    )
    pd.testing.assert_frame_equal(joined[keys], targets[keys].reset_index(drop=True))
    result = joined[HISTORY_FEATURES].set_axis(targets.index).astype(float)
    if not result.history_records_10.eq(
        targets.prior_records.clip(upper=HISTORY_WINDOW)
    ).all():
        raise ValueError("Scoped Group A length disagrees with verified prior records")
    return result, audit


def _ordered_matrix(rows, group_a, availability, chance, encoder):
    numeric = [name for name in RAW_FEATURES if name != "position"]
    positions = pd.DataFrame(
        encoder.transform(rows[["position"]]),
        index=rows.index,
        columns=encoder.get_feature_names_out(),
    )
    parts = [rows[numeric].astype(float), positions, group_a, availability, chance]
    if not all(part.index.equals(rows.index) for part in parts):
        raise ValueError("Frozen matrix components differ in row ordering")
    matrix = pd.concat(parts, axis=1)
    if list(matrix.columns) != FEATURE_FIELDS or np.isinf(matrix.to_numpy()).any():
        raise ValueError("Frozen predictor contract mismatch")
    return matrix


def _load_archive(targets, archive_dir, verified_capture_audit=None):
    archive_dir = Path(archive_dir)
    if verified_capture_audit is None:
        plan = json.loads((archive_dir / "manifest.json").read_text())
        calendar = targets[SNAPSHOT_KEY].drop_duplicates()
        roster, captures = read_archived_availability(archive_dir, plan, calendar)
        if not captures.source_state.eq("eligible").all():
            raise ValueError("Each reserved gameweek needs a verified archived snapshot")
        availability, roster_audit = attach_availability(targets, roster)
        status = roster_audit.availability_status
    else:
        captures = verified_capture_audit["capture_audit"]
        statuses = verified_capture_audit["rows"]
        pd.testing.assert_frame_equal(statuses[MATCH_KEY], targets[MATCH_KEY])
        availability, status = statuses[AVAILABILITY_FEATURES], statuses.availability_status
    chance = archived_playing_chances(targets, status, captures, archive_dir)
    return availability, status, chance, captures


def build_frozen_development(model_dir, archive_dir, encoder):
    model_dir = Path(model_dir)
    model_data = pd.read_pickle(model_dir / "fpl_model_data.pkl")
    development = model_data["development"]
    check_partition(development, {"train", "validation"})
    base = pd.read_pickle(model_dir / "fpl_boosting_features.pkl")["rows"].loc[
        development.index
    ]
    hist = pd.read_pickle(model_dir / "fpl_boosting_history_a_v2.pkl")["rows"]
    statuses = pd.read_pickle(model_dir / "fpl_boosting_availability_v3.pkl")
    for source in (base, hist, statuses["rows"]):
        pd.testing.assert_frame_equal(source[MATCH_KEY], development[MATCH_KEY])
    availability, _, chance, _ = _load_archive(development, archive_dir, statuses)
    return _ordered_matrix(
        base, hist[HISTORY_FEATURES].astype(float), availability, chance, encoder
    )


def build_reserved_evaluation_features(root, frozen, encoder):
    """Build 2025/26 predictors in original test scope, without scoring or fitting on test."""
    if frozen["model"] != FROZEN_MODEL or frozen["encoded_predictors"] != FEATURE_FIELDS:
        raise ValueError("Reserved preparation needs the frozen availability contract")
    root = Path(root)
    folder = root / "data/processed/modelling"
    data = pd.read_pickle(folder / "fpl_model_data.pkl")
    test = data["reserved_test"]
    check_partition(test, {"test"})
    delay = pd.Timedelta(hours=RESULT_DELAY_HOURS)
    if (data["development"].kickoff_time + delay).max() >= test.prediction_cutoff.min():
        raise ValueError("Final fitting and reserved scoring periods overlap")
    saved = pd.read_pickle(folder / "fpl_boosting_features.pkl")
    base = saved["rows"].loc[saved["rows"].split.eq("test")]
    pd.testing.assert_frame_equal(base[test.columns], test)
    season = test.season.unique().item()
    eda = pd.read_pickle(root / "data/processed/fpl_eda_tables.pkl")
    source = eda["player_matches"].loc[eda["player_matches"].season.eq(season)]
    group_a, audit = _scoped_history_a(
        base, test, source, saved["audits"]["expected_coverage"]
    )
    availability, status, chance, captures = _load_archive(
        base,
        root / "data/raw/fpl_availability_2025_2026",
    )
    return {
        "keys": base[SCOPE_FIELDS],
        "predictors": _ordered_matrix(
            base,
            group_a,
            availability,
            chance,
            encoder,
        ),
        "status": status,
        "capture_audit": captures,
        "history_audit": audit,
        "recent_five_history": base.recent_points_5,
    }


def _upcoming_targets(players, fixtures, event, captured_at):
    cutoff = pd.Timestamp(event.deadline_time)
    if captured_at >= cutoff:
        raise ValueError(
            "The roster snapshot must be captured before its gameweek deadline"
        )
    slate = fixtures.loc[fixtures.event.eq(event.id)].copy()
    if slate.empty or slate.started.fillna(False).any() or slate.finished.any():
        raise ValueError("Upcoming slate must contain only scheduled, unstarted fixtures")
    if not slate.kickoff_time.gt(cutoff).all():
        raise ValueError("Upcoming fixture kickoff must follow the deadline")
    sides = []
    for side, opponent in [("home", "away"), ("away", "home")]:
        own = f"{side}_fpl_team_id"
        facing = f"{opponent}_fpl_team_id"
        sides.append(
            slate[["season", "fpl_fixture_id", "kickoff_time", own, facing]]
            .rename(
                columns={own: "fpl_team_id", facing: "opponent_fpl_team_id"},
            )
            .assign(was_home=side == "home")
        )
    registry = players[["season", "fpl_player_id", "fpl_team_id", "position"]]
    require_keys(registry, ["season", "fpl_player_id"], "upcoming roster")
    targets = registry.merge(pd.concat(sides), on=["season", "fpl_team_id"], how="inner")
    require_keys(targets, MATCH_KEY, "upcoming player-fixtures")
    return targets.assign(GW=event.id, prediction_cutoff=cutoff, prior_records=0)


def build_upcoming_inference_features(
    players, events, fixtures, matches, teams, event_id, encoder
):
    """Build a slate from known fixtures and a dated roster, with no future outcomes."""
    captured = players.retrieved_at_utc.drop_duplicates()
    if len(captured) != 1 or pd.isna(captured.iloc[0]):
        raise ValueError("Use one dated roster snapshot")
    stamp = captured.iloc[0]
    event = events.loc[events.id.eq(event_id)].iloc[0]
    targets = _upcoming_targets(players, fixtures, event, stamp)
    cutoff = targets.prediction_cutoff.iloc[0]
    limit = min(stamp, cutoff)
    # The source batch may contain current or future results beyond the dated roster.
    delay = pd.Timedelta(hours=RESULT_DELAY_HOURS)
    known_results = (fixtures.kickoff_time + delay).lt(limit)
    prior_fixtures = fixtures.loc[
        fixtures.finished & known_results & fixtures.event.ne(event_id)
    ]
    prior_matches = matches.merge(
        prior_fixtures[["season", "fpl_fixture_id"]],
        on=["season", "fpl_fixture_id"],
        validate="many_to_one",
    )
    calendar = prediction_calendar(prior_fixtures, events)
    observed = modelling_rows(prior_matches, prior_fixtures, calendar)
    coverage = expected_coverage(prior_matches)
    club_fixtures = team_results(prior_matches, prior_fixtures, teams, coverage)
    activity = _model_activity(observed, prior_matches, club_fixtures, coverage)
    player_source = _ordered_history(activity, delay)
    club_source = _ordered_history(club_fixtures, delay)
    season = targets.season.unique().item()
    labels = {"season": season, "GW": event_id, "prediction_cutoff": cutoff}
    player_audit = _player_snapshot(
        _eligible(player_source[season], event_id, cutoff),
        targets.fpl_player_id.unique(),
    ).assign(**labels)
    club_audit = _team_snapshot(
        _eligible(club_source[season], event_id, cutoff),
        teams.fpl_team_id,
    ).assign(**labels)
    raw = _attach_snapshots(targets, player_audit, club_audit)
    _check_lags(raw, player_audit, club_audit)
    group_a, group_a_audit = _scoped_history_a(raw, observed, prior_matches, coverage)

    published = players.loc[
        players.status.isin(STATUS_FEATURES)
        & (players.news_added.isna() | players.news_added.le(stamp))
    ].copy()
    roster = (
        published[["season", "fpl_player_id", "fpl_team_id", "status"]]
        .rename(
            columns={"fpl_team_id": "snapshot_team_id", "status": "availability_status"},
        )
        .assign(GW=event_id, prediction_cutoff=cutoff)
    )
    availability, roster_audit = attach_availability(raw, roster)
    per_player = _round_chances(published, events.to_dict("records"), event_id)
    by_id = pd.Series(per_player.to_numpy(), index=published.fpl_player_id)
    chance = raw.fpl_player_id.map(by_id).where(roster_audit.availability_status.notna())
    return {
        "keys": raw[SCOPE_FIELDS],
        "predictors": _ordered_matrix(
            raw,
            group_a,
            availability,
            chance.to_frame(CHANCE_FEATURES[0]),
            encoder,
        ),
        "status": roster_audit.availability_status,
        "roster_captured_at": stamp,
        "history_audit": group_a_audit,
        "team_audit": club_audit,
    }


def load_upcoming_snapshot(folder):
    """Normalize the fields needed by inference from a recorded official API batch."""
    folder = Path(folder)
    manifest = json.loads((folder / "manifest.json").read_text())
    for name, digest in manifest["sha256"].items():
        if file_digest(folder / name) != digest:
            raise ValueError(f"Upcoming snapshot source hash mismatch: {name}")
    bootstrap = json.loads((folder / "bootstrap-static.json").read_text())
    season = manifest["season"]
    capture = pd.Timestamp(manifest["captured_at"])
    events = pd.DataFrame(bootstrap["events"]).assign(season=season)
    events["deadline_time"] = pd.to_datetime(events.deadline_time, utc=True)
    if events.loc[events.id.eq(1), "deadline_time"].iloc[0].year != int(season[:4]):
        raise ValueError("Upcoming snapshot season disagrees with the calendar")
    positions = {
        row["id"]: row["singular_name_short"].replace("GKP", "GK")
        for row in bootstrap["element_types"]
    }
    players = (
        pd.DataFrame(bootstrap["elements"])
        .rename(
            columns={"id": "fpl_player_id", "team": "fpl_team_id"},
        )
        .assign(season=season, retrieved_at_utc=capture)
    )
    players["position"] = players.element_type.map(positions)
    players["news_added"] = pd.to_datetime(players.news_added, utc=True, format="ISO8601")
    if players.position.isna().any():
        raise ValueError("Unofficial or unknown player position in the upcoming roster")
    teams = pd.DataFrame(bootstrap["teams"]).rename(columns={"id": "fpl_team_id"})
    teams["season"] = season
    fixtures = (
        pd.DataFrame(json.loads((folder / "fixtures.json").read_text()))
        .rename(
            columns={
                "id": "fpl_fixture_id",
                "team_h": "home_fpl_team_id",
                "team_a": "away_fpl_team_id",
            }
        )
        .assign(season=season)
    )
    fixtures["kickoff_time"] = pd.to_datetime(fixtures.kickoff_time, utc=True)
    future = events.loc[events.deadline_time.gt(capture)].sort_values("deadline_time")
    return players, events, fixtures, teams, int(future.iloc[0].id)


def prepare_frozen_followup(root, snapshot_dir):
    """Fit on development, prepare untouched test predictors and prepare a dated upcoming slate."""
    from importlib.metadata import version

    from xgboost import XGBRegressor

    root, snapshot_dir = Path(root), Path(snapshot_dir)
    folder = root / "data/processed/modelling"
    diagnostics = pd.read_pickle(folder / "fpl_availability_diagnostics.pkl")
    if diagnostics["selected"] != FROZEN_MODEL:
        raise ValueError("Diagnostics no longer support the recorded frozen variant")
    data = pd.read_pickle(folder / "fpl_model_data.pkl")
    development = data["development"]
    encoder = fit_final_position_encoder(development)

    fits = [
        "fpl_model_data.pkl",
        "fpl_boosting_features.pkl",
        "fpl_boosting_history_a_v2.pkl",
        "fpl_boosting_availability_v3.pkl",
        "fpl_availability_diagnostics.pkl",
    ]
    source_files = [
        "src/fpl_final_pipeline.py",
        "src/fpl_forecast_context.py",
        "src/fpl_followup_diagnostics.py",
        "src/fpl_availability.py",
        "src/boosting_experiments.py",
        "src/boosting_features.py",
        "src/team_analysis.py",
        "src/player_analysis.py",
        "src/model_preparation.py",
        "data/processed/fpl_eda_tables.pkl",
        "data/raw/fpl_availability/manifest.json",
        "data/raw/fpl_availability_2025_2026/manifest.json",
    ]
    frozen = {
        "schema_version": "fpl_availability_chance_v4",
        "model": FROZEN_MODEL,
        "parameters": diagnostics["parameters"],
        "encoded_predictors": FEATURE_FIELDS,
        "position_categories": encoder.categories_[0].tolist(),
        "unknown_position": "all-zero indicators for an unseen position",
        "missing_numeric_values": "leave NaN, including unpublished or unmatched round chance",
        "source_policy": "own FPL club required; use archived pre-cutoff status and matching round",
        "cutoff_policy": "historical model cutoff; official FPL deadline for upcoming rows",
        "result_delay_hours": RESULT_DELAY_HOURS,
        "history_window": HISTORY_WINDOW,
        "history_half_life": HISTORY_HALF_LIFE,
        "base_player_window": PLAYER_WINDOW,
        "team_window": TEAM_WINDOW,
        "team_prior": TEAM_PRIOR,
        "seasons_fit": development.season.unique().tolist(),
        "rows_fit": len(development),
        "base_score": float(development.points.mean()),
        "reserved_test_scored": False,
        "dependency_versions": {
            name: version(name) for name in ("pandas", "numpy", "scikit-learn", "xgboost")
        },
        "input_sha256": {
            **{
                str((folder / name).relative_to(root)): file_digest(folder / name)
                for name in fits
            },
            **{name: file_digest(root / name) for name in source_files},
        },
        "recent_five_fallback": {
            "mean": float(development.points.mean()),
            "position_mean": development.groupby("position").points.mean().to_dict(),
        },
    }
    train_x = build_frozen_development(folder, root / "data/raw/fpl_availability", encoder)
    test = build_reserved_evaluation_features(root, frozen, encoder)
    players, events, fixtures, teams, gw = load_upcoming_snapshot(snapshot_dir)
    eda = pd.read_pickle(root / "data/processed/fpl_eda_tables.pkl")
    matches = eda["player_matches"].loc[
        eda["player_matches"].season.isin(players.season.unique())
    ]
    upcoming = build_upcoming_inference_features(
        players, events, fixtures, matches, teams, gw, encoder
    )
    frozen["upcoming_snapshot"] = str(snapshot_dir.relative_to(root))
    frozen["upcoming_snapshot_sha256"] = file_digest(snapshot_dir / "manifest.json")
    frozen["reserved_status_known"] = int(test["status"].notna().sum())
    frozen["reserved_chance_known"] = int(
        test["predictors"][CHANCE_FEATURES[0]].notna().sum()
    )
    frozen["reserved_captures"] = len(test["capture_audit"])
    frozen["upcoming_rows"] = len(upcoming["keys"])
    frozen["upcoming_gameweek"] = gw

    fitted = XGBRegressor(**frozen["parameters"], base_score=frozen["base_score"])
    fitted.fit(train_x, development.points)
    model_path = folder / "fpl_frozen_availability_chance_v4.json"
    fitted.save_model(model_path)
    reloaded = XGBRegressor()
    reloaded.load_model(model_path)
    sample = train_x.iloc[:100]
    np.testing.assert_array_equal(fitted.predict(sample), reloaded.predict(sample))
    if fitted.get_booster().feature_names != FEATURE_FIELDS:
        raise ValueError("Stored model feature names disagree with the frozen contract")

    test_path = folder / "fpl_frozen_reserved_predictors_v4.pkl"
    upcoming_path = folder / "fpl_frozen_upcoming_predictors_v4.pkl"
    pd.to_pickle(test, test_path)
    pd.to_pickle(upcoming, upcoming_path)
    frozen["output_sha256"] = {
        out.name: file_digest(out) for out in (test_path, upcoming_path, model_path)
    }
    output = folder / "fpl_frozen_availability_chance_v4_manifest.json"
    output.write_text(json.dumps(frozen, indent=2) + "\n")
    return frozen


def evaluate_frozen_reserved(root):
    """Explicit scoring entry point for the original reserved season."""
    from xgboost import XGBRegressor

    root = Path(root)
    folder = root / "data/processed/modelling"
    frozen = json.loads(
        (folder / "fpl_frozen_availability_chance_v4_manifest.json").read_text()
    )
    if frozen["model"] != FROZEN_MODEL or frozen["encoded_predictors"] != FEATURE_FIELDS:
        raise ValueError("Reserved scoring requires the frozen feature contract")
    hashes = {
        **{root / name: digest for name, digest in frozen["input_sha256"].items()},
        **{folder / name: digest for name, digest in frozen["output_sha256"].items()},
    }
    for path, digest in hashes.items():
        if file_digest(path) != digest:
            raise ValueError(f"Frozen input or output changed: {path.name}")

    test = pd.read_pickle(folder / "fpl_model_data.pkl")["reserved_test"]
    check_partition(test, {"test"})
    prepared = pd.read_pickle(folder / "fpl_frozen_reserved_predictors_v4.pkl")
    pd.testing.assert_frame_equal(prepared["keys"], test[SCOPE_FIELDS])
    predictors = prepared["predictors"]
    if list(predictors.columns) != FEATURE_FIELDS or not predictors.index.equals(
        test.index
    ):
        raise ValueError("Reserved scoring feature order or row alignment changed")

    model = XGBRegressor()
    model.load_model(folder / "fpl_frozen_availability_chance_v4.json")
    fallback = frozen["recent_five_fallback"]
    position = test.position.map(fallback["position_mean"]).fillna(fallback["mean"])
    recent = prepared["recent_five_history"].fillna(position)
    forecasts = pd.DataFrame(
        {
            "frozen_xgboost": model.predict(predictors),
            "recent_five": recent,
        },
        index=test.index,
    )
    errors = forecasts.sub(test.points, axis=0)
    return {
        "metrics": pd.DataFrame(
            {
                "rows": len(test),
                "RMSE": np.sqrt(errors.pow(2).mean()),
                "MAE": errors.abs().mean(),
                "bias": errors.mean(),
            }
        ),
        "predictions": prepared["keys"].join(forecasts),
    }
