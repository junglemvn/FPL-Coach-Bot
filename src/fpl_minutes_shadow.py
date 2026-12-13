"""Offline, target-gameweek evaluation of the frozen GW14 minutes challenger."""

import json
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
from scipy.special import softmax
from sklearn.metrics import log_loss

from .data_preparation import MATCH_KEY, require_keys
from .pipeline import file_digest, verify_run
from .pipeline_inputs import FIXTURE_KEY, history_fixture_scope, timestamp

DELAY = pd.Timedelta(hours=24)
FEATURES = [
    *[f"minutes_lag_{i}" for i in range(1, 6)],
    "start_rate_5", "prior_records", "starts_known_records_5",
    "minutes_mean_10", "minutes_weighted_10", "history_records_10",
    *[f"position_{p}" for p in ("DEF", "FWD", "GK", "MID")],
    *[f"fpl_status_{s}" for s in (
        "available", "doubtful", "injured", "suspended", "unavailable", "ineligible"
    )],
    "fpl_chance_of_playing",
]
HISTORY_FIELDS = [*MATCH_KEY, "GW", "position", "kickoff_time", "minutes"]
SIDES = ["fpl_team_id", "opponent_fpl_team_id"]
STATES = ["p0", "p1_59", "p60"]


def minute_states(minutes):
    if not minutes.isin(range(91)).all():
        raise ValueError("Expected known integer minutes between 0 and 90")
    values = minutes.to_numpy(dtype=int)
    return np.where(values == 0, 0, np.where(values < 60, 1, 2))


def empirical(rows, history, season):
    """Reproduce the study's last-ten estimate with ten positional prior records."""
    h = history.sort_values(["kickoff_time", "fpl_fixture_id"], kind="stable").copy()
    h["state"] = minute_states(h.minutes)
    out = pd.DataFrame(index=rows.index, columns=[*STATES, "minutes"], dtype=float)
    for position, group in rows.groupby("position", observed=True):
        prior = h.loc[h.position.eq(position)]
        last = prior.loc[prior.season.eq(season)].groupby("fpl_player_id", sort=False).tail(10)
        counts = pd.crosstab(last.fpl_player_id, last.state).reindex(
            index=group.fpl_player_id, columns=range(3), fill_value=0,
        ).to_numpy(dtype=float)
        denominator = counts.sum(axis=1) + 10
        state_prior = (
            np.bincount(prior.state, minlength=3) / len(prior)
            if len(prior) else np.array([3 / 8, 1 / 8, 4 / 8])
        )
        minute_prior = prior.minutes.mean() if len(prior) else 47.5
        minute_sums = last.groupby("fpl_player_id").minutes.sum().reindex(
            group.fpl_player_id, fill_value=0,
        ).to_numpy(dtype=float)
        out.loc[group.index, STATES] = (counts + 10 * state_prior) / denominator[:, None]
        out.loc[group.index, "minutes"] = (minute_sums + 10 * minute_prior) / denominator
    return out


def _run_inputs(run_dir):
    manifest, recommendation, _, _ = verify_run(run_dir)
    source = manifest["source"]
    origin = timestamp(recommendation["origin_utc"])
    deadline = timestamp(recommendation["deadline_utc"])
    week, season = recommendation["target_GW"], recommendation["season"]
    if source["retrospective_publication_assumption"] or origin >= deadline:
        raise ValueError("Minutes shadow requires dated inputs captured before the deadline")

    keys = pd.read_csv(run_dir / "features/player_fixture_keys.csv")
    matrix = pd.read_pickle(run_dir / "features/predictors_v4.pkl")
    if not matrix.index.equals(keys.index):
        raise ValueError("Saved features and fixture keys have different row indexes")
    rows = keys.loc[keys.GW.eq(week)].copy()
    rows["kickoff_time"] = pd.to_datetime(rows.kickoff_time, utc=True)
    if (rows.empty or not rows.kickoff_time.gt(origin).all()
            or not pd.to_datetime(rows.origin_utc, utc=True).eq(origin).all()
            or not rows.position.isin(["GK", "DEF", "MID", "FWD"]).all()):
        raise ValueError("Missing or invalid target-gameweek fixture rows")

    tables = pd.read_pickle(run_dir / "inputs/runtime_tables.pkl")
    settled = source["history"].get("scope") == "settled"
    prior, ready = history_fixture_scope(
        tables["fixtures"], week, origin, tables["events"] if settled else None,
    )
    player_history = tables["player_matches"].merge(
        prior.loc[ready, FIXTURE_KEY], on=FIXTURE_KEY, validate="many_to_one",
    )
    if not (
        player_history.season.eq(season) & player_history.GW.lt(week)
        & player_history.fixture_finished.eq(True)
        & (player_history.kickoff_time + DELAY).lt(origin)
        & player_history.retrieved_at_utc.le(origin)
    ).fillna(False).all():
        raise ValueError("Current-season predictor history crosses the recorded forecast origin")
    return manifest, rows, matrix.loc[rows.index, FEATURES], player_history[HISTORY_FIELDS], deadline


def _frozen_inputs(model_path, receipt_path, history_path, origin, season):
    receipt = json.loads(receipt_path.read_text())
    model_hash, history_hash = file_digest(model_path), file_digest(history_path)
    if model_hash != receipt["model_sha256"]:
        raise ValueError("Minutes model checksum differs from the development receipt")
    if history_hash != receipt["input_sha256"]["data/processed/fpl_eda_tables.pkl"]:
        raise ValueError("Prior-season history checksum differs from the development receipt")
    if receipt["features"] != FEATURES or not timestamp(receipt["final_result_available_through"]) < origin:
        raise ValueError("Incompatible minutes feature contract or overlapping training and score windows")
    temperature = float(receipt["selected"]["temperature"])
    means = np.asarray(receipt["final_state_mean_minutes"], dtype=float)
    if (not np.isfinite(temperature) or temperature <= 0 or means.shape != (3,)
            or means[0] != 0 or not 1 <= means[1] <= 59 or not 60 <= means[2] <= 90):
        raise ValueError("Invalid calibration parameters in minutes development receipt")

    model = joblib.load(model_path)
    if list(model.feature_names_in_) != FEATURES or not np.array_equal(model.classes_, [0, 1, 2]):
        raise ValueError("Minutes model feature names or state order differ from the study")
    prior = pd.read_pickle(history_path)["player_matches"]
    prior = prior.loc[prior.season.lt(season), HISTORY_FIELDS]
    prior = prior.loc[(pd.to_datetime(prior.kickoff_time, utc=True) + DELAY).lt(origin)]
    return model, temperature, means, prior, model_hash, history_hash


def _score(rows, forecasts, settled_path, origin):
    actual = pd.read_pickle(settled_path)
    actual = actual.loc[actual.fixture_finished.eq(True), [*HISTORY_FIELDS, *SIDES]]
    actual = actual.merge(rows[MATCH_KEY], on=MATCH_KEY, how="inner", validate="many_to_one")
    require_keys(actual, MATCH_KEY, "settled minutes labels")
    actual = actual.set_index(MATCH_KEY).reindex(pd.MultiIndex.from_frame(rows[MATCH_KEY]))
    actual.index = rows.index
    matched = actual.minutes.notna()
    for field in ["GW", "position", *SIDES]:
        if not actual.loc[matched, field].eq(rows.loc[matched, field]).fillna(False).all():
            raise ValueError(f"Settled minutes labels disagree on {field}")
    if not pd.to_datetime(actual.loc[matched, "kickoff_time"], utc=True).gt(origin).all():
        raise ValueError("Settled minutes labels include a fixture before the forecast origin")

    minutes = actual.loc[matched, "minutes"]
    y = minute_states(minutes)
    metrics = {"scored_rows": len(y), "unscored_rows": int((~matched).sum())}
    if len(y):
        for arm in ("empirical", "challenger"):
            p = forecasts.loc[matched, [f"{arm}_{state}" for state in STATES]].to_numpy()
            observed = y == 2
            error = forecasts.loc[matched, f"{arm}_minutes"].to_numpy() - minutes.to_numpy(dtype=float)
            metrics[arm] = {
                "minutes_mae": float(np.abs(error).mean()),
                "minutes_bias": float(error.mean()),
                "p60_brier": float(((p[:, 2] - observed) ** 2).mean()),
                "multiclass_brier_sum": float(((p - np.eye(3)[y]) ** 2).sum(axis=1).mean()),
                "multiclass_log_loss": float(log_loss(y, p, labels=[0, 1, 2])),
            }
    return metrics


def minutes_shadow(run_dir: Path, model_path: Path, receipt_path: Path, history_path: Path,
                   settled_path: Path | None = None):
    manifest, rows, matrix, dated, deadline = _run_inputs(run_dir)
    season = rows.season.iloc[0]
    origin = timestamp(manifest["source"]["origin_utc"])
    model, temperature, means, prior, model_hash, history_hash = _frozen_inputs(
        model_path, receipt_path, history_path, origin, season,
    )
    history = pd.concat([prior, dated], ignore_index=True)
    require_keys(history, MATCH_KEY, "minutes comparator history")
    p = softmax(model.decision_function(matrix) / temperature, axis=1)
    if p.shape != (len(rows), 3) or not np.isfinite(p).all():
        raise ValueError("Minutes challenger returned invalid probabilities")
    baseline = empirical(rows, history, season)
    if not np.isfinite(baseline.to_numpy()).all():
        raise ValueError("Minutes comparator returned invalid forecasts")
    forecasts = rows[[*MATCH_KEY, "GW", "position", "kickoff_time"]].copy()
    forecasts["kickoff_time"] = forecasts.kickoff_time.map(lambda value: value.isoformat())
    forecasts[[f"challenger_{state}" for state in STATES]] = p
    forecasts["challenger_minutes"] = p @ means
    forecasts[baseline.add_prefix("empirical_").columns] = baseline
    report = {
        "mode": "minutes_shadow",
        "run_id": manifest["run_id"],
        "origin_utc": origin.isoformat(),
        "deadline_utc": deadline.isoformat(),
        "capture_lead_hours": (deadline - origin).total_seconds() / 3600,
        "target_GW": int(rows.GW.iloc[0]),
        "forecast_rows": len(rows),
        "dated_history_rows": len(dated),
        "prior_season_history_rows": len(prior),
        "input_sha256": {
            "saved_predictors": manifest["output_sha256"]["features/predictors_v4.pkl"],
            "saved_fixture_keys": manifest["output_sha256"]["features/player_fixture_keys.csv"],
            "saved_runtime_tables": manifest["output_sha256"]["inputs/runtime_tables.pkl"],
            "model": model_hash,
            "receipt": file_digest(receipt_path),
            "prior_season_history": history_hash,
        },
        "predictions": forecasts.to_dict(orient="records"),
    }
    if settled_path is not None:
        report["input_sha256"]["settled_matches"] = file_digest(settled_path)
        report["observed_metrics"] = _score(rows, forecasts, settled_path, origin)
    return report
