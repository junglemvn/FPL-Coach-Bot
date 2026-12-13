"""Exercise the early-weight shadow with independent rolling holdings."""

from types import SimpleNamespace

import pandas as pd
import pytest

from src import fpl_early_weight_shadow as shadow
from src.pipeline_store import StateRecord, read_json


def test_shadow_arms_diverge_and_advance_independently(tmp_path, monkeypatch):
    roster = pd.DataFrame({
        "fpl_player_id": range(1, 18),
        "web_name": [str(player) for player in range(1, 18)],
        "position": ["GK"] * 2 + ["DEF"] * 5 + ["MID"] * 5 + ["FWD"] * 5,
        "fpl_team_id": range(1, 18), "price_tenths": 50, "selection_allowed": True,
    })
    before = StateRecord("original", "season", 3, 16, tuple((p, 50) for p in range(1, 16)), 5, 1)

    def source(run_dir):
        week = int(run_dir.name)
        weeks = list(range(week, 20))
        prospects = {16: (12, 1, 1, 1), 17: (1, 1, 1, 15)}
        forecast = pd.DataFrame([
            (player, gw, prospects.get(player, (2, 2, 2, 2))[offset])
            for player in range(1, 18)
            for offset, gw in enumerate(weeks)
        ], columns=["fpl_player_id", "GW", "expected_points"]).assign(coverage="complete")
        saved = {
            "season": "season", "policy": "max_expected", "history_through_GW": week - 1,
            "run_id": run_dir.name, "recommendation_type": "offline_reproduction",
            "origin_utc": f"2026-12-{week}T12:00:00Z", "deadline_utc": f"2026-12-{week}T18:00:00Z",
        }
        return saved, before if week == 16 else None, SimpleNamespace(
            roster=roster, week=week, weeks=weeks,
        ), forecast

    run_dirs = [tmp_path / str(week) for week in (16, 17, 19)]
    for directory in run_dirs:
        directory.mkdir()
        (directory / "run_manifest.json").write_text("{}")
    monkeypatch.setattr(shadow, "SHADOW_ROOT", tmp_path / "shadow")
    monkeypatch.setattr(shadow, "_source", source)

    path = shadow.run_shadow("test", run_dirs[:1])
    first = read_json(path)["rounds"][0]["arms"]
    assert first["baseline"]["decision"]["transfers_in"] == [17]
    assert first["early_weight"]["decision"]["transfers_in"] == [16]
    weighted = first["early_weight"]["decision"]
    assert weighted["expected_GW_points"] == weighted["expected_points_by_GW"]["16"]
    assert weighted["weighted_horizon_objective"] == pytest.approx(sum(
        value * weight for value, weight in zip(
            weighted["expected_points_by_GW"].values(), shadow.EARLY_WEIGHTS, strict=True,
        )
    ))

    original_bytes = path.read_bytes()
    with pytest.raises(ValueError, match="consecutive gameweeks"):
        shadow.run_shadow("test", run_dirs[1:])
    assert path.read_bytes() == original_bytes

    assert shadow.run_shadow("test", run_dirs[1:2]) == path
    second = read_json(path)["rounds"][1]
    assert second["source_lead_hours"] == 6
    for arm in first:
        assert second["arms"][arm]["state_before"] == first[arm]["state_after"]
    assert second["arms"]["early_weight"]["objective_weights"] == [1.0, 0.8, 0.64]
    assert before.state_version == 3 and before.purchases[-1] == (15, 50)
