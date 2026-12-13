import json

import numpy as np
import pandas as pd
import pytest

from src import fpl_minutes_shadow as shadow


def test_empirical_smooths_same_season_player_history_with_position_prior():
    rows = pd.DataFrame({"fpl_player_id": [1, 2, 3], "position": ["DEF", "DEF", "MID"]})
    history = pd.DataFrame({
        "fpl_player_id": [1, 1, 2, 1],
        "fpl_fixture_id": [1, 2, 3, 4],
        "kickoff_time": pd.date_range("2026-01-01", periods=4),
        "position": ["DEF", "DEF", "DEF", "FWD"],
        "minutes": [0, 90, 30, 90],
        "season": ["2025_2026", "2026_2027", "2025_2026", "2026_2027"],
    })
    result = shadow.empirical(rows, history, "2026_2027")
    np.testing.assert_allclose(result.loc[0, shadow.STATES], [10/33, 10/33, 13/33])
    assert result.loc[0, "minutes"] == pytest.approx(490/11)
    np.testing.assert_allclose(result.loc[1, shadow.STATES], [1/3, 1/3, 1/3])
    assert result.loc[1, "minutes"] == 40
    np.testing.assert_allclose(result.loc[2, shadow.STATES], [3/8, 1/8, 4/8])
    assert result.loc[2, "minutes"] == 47.5


def test_score_keeps_missing_and_unfinished_unscored(tmp_path):
    rows = pd.DataFrame({
        "season": ["2026_2027"] * 3,
        "fpl_player_id": [1, 2, 3],
        "fpl_fixture_id": [5] * 3,
        "GW": [3] * 3,
        "position": ["DEF"] * 3,
        "fpl_team_id": [4] * 3,
        "opponent_fpl_team_id": [2] * 3,
        "kickoff_time": [pd.Timestamp("2026-10-10T16:00:00Z")] * 3,
    })
    settled = rows.iloc[:2].assign(minutes=[0, 90], fixture_finished=[True, False])
    labels = tmp_path / "trusted_labels.pkl"
    settled.to_pickle(labels)
    forecasts = pd.DataFrame(index=rows.index)
    for arm in ("empirical", "challenger"):
        for state, probability in zip(shadow.STATES, [.5, .25, .25]):
            forecasts[f"{arm}_{state}"] = probability
        forecasts[f"{arm}_minutes"] = 23
    origin = pd.Timestamp("2026-10-10T12:00:00Z")
    metrics = shadow._score(rows, forecasts, labels, origin)
    assert metrics["scored_rows"] == 1
    assert metrics["unscored_rows"] == 2
    assert metrics["challenger"]["p60_brier"] == .25 ** 2
    assert metrics["challenger"]["minutes_mae"] == 23
    settled.loc[0, "position"] = "FWD"
    settled.to_pickle(labels)
    with pytest.raises(ValueError, match="disagree on position"):
        shadow._score(rows, forecasts, labels, origin)


def test_model_checksum_validated_before_load(tmp_path, monkeypatch):
    model = tmp_path / "model.joblib"
    model.write_bytes(b"untrusted placeholder")
    history = tmp_path / "history.pkl"
    history.touch()
    receipt = tmp_path / "receipt.json"
    receipt.write_text(json.dumps({"model_sha256": "different"}))

    def forbidden_load(path):
        pytest.fail("Unmatched model was loaded")

    monkeypatch.setattr(shadow.joblib, "load", forbidden_load)
    with pytest.raises(ValueError, match="model checksum"):
        shadow._frozen_inputs(model, receipt, history, pd.Timestamp("2026-01-01T12:00:00Z"), "2026_2027")


def test_retroactively_substituted_inputs_rejected(tmp_path, monkeypatch):
    manifest = {"source": {"retrospective_publication_assumption": "publication proxy"}}
    recommendation = {
        "origin_utc": "2026-10-10T12:00:00Z",
        "deadline_utc": "2026-10-10T13:00:00Z",
        "target_GW": 3,
        "season": "2026_2027",
    }
    monkeypatch.setattr(shadow, "verify_run", lambda _: (manifest, recommendation, None, None))
    with pytest.raises(ValueError, match="requires dated inputs"):
        shadow._run_inputs(tmp_path)
