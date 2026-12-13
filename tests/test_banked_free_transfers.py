"""Verify opt-in transfer bundles through selection and independent funding checks."""

from dataclasses import replace
from types import SimpleNamespace

import pandas as pd
import pytest

from main import parse_args
from src.pipeline import select
from src.pipeline_checks import PipelineError, Validation, validate_selection
from src.pipeline_store import StateRecord


@pytest.fixture
def bundle():
    players = range(1, 18)
    positions = ["GK"] * 2 + ["DEF"] * 5 + ["MID"] * 5 + ["FWD"] * 3 + ["DEF", "MID"]
    roster = pd.DataFrame({
        "fpl_player_id": players, "position": positions, "web_name": [f"P{p}" for p in players],
        "fpl_team_id": [(p - 1) // 3 + 1 for p in players], "price_tenths": [50] * 15 + [30, 75],
        "selection_allowed": True,
    })
    roster.loc[roster.fpl_player_id.eq(8), "price_tenths"] = 60
    weeks = range(2, 6)
    forecast = pd.MultiIndex.from_product([players, weeks], names=["fpl_player_id", "GW"])
    forecast = forecast.to_frame(index=False).assign(coverage="complete", expected_points=2.)
    forecast.loc[forecast.fpl_player_id.eq(17), "expected_points"] = 5.
    origin = SimpleNamespace(roster=roster, week=2, weeks=weeks)
    state = StateRecord("test", "2026_2027", 1, 2, tuple((p, 50) for p in range(1, 16)), 0, 2)
    return origin, forecast, state


def choose(bundle, *flags):
    origin, forecast, state = bundle
    options = parse_args(["run", "--selection", "manage", "--policy", "max_expected",
                          "--season", state.season, "--solver-time-limit", "10", *flags])
    return select(options, origin, forecast, state, Validation())


def test_bundle_funding_purchase_prices_and_transfer_carry(bundle):
    origin, forecast, state = bundle
    default, held, *_ = choose(bundle)
    result, proposed, lineups, _ = choose(bundle, "--banked-free-transfers")
    assert not default["banked_free_transfers"]
    assert default["transfer_count"] == 0
    assert held.free_transfers == 3
    assert result["banked_free_transfers"]
    assert result["solver_status"] == "optimal"
    assert result["transfers_in"] == [16, 17]
    assert len(result["transfers_out"]) == result["transfer_count"] == 2
    assert 8 in result["transfers_out"]  # Half the 10-tenth rise funds the 105-tenth bundle.
    assert result["bought_tenths"] == result["sold_tenths"] == 105
    assert proposed.bank_tenths == result["bank_tenths"] == result["transfer_hits"] == 0
    assert proposed.free_transfers == result["free_transfers_next"] == 1
    assert result["hold_alternative"]["free_transfers_next"] == 3
    assert result["expected_horizon_gain_over_hold"] > 0
    assert dict(proposed.purchases) == {
        **{p: v for p, v in state.purchases if p not in result["transfers_out"]}, 16: 30, 17: 75,
    }
    assert lineups.groupby(["GW", "fpl_team_id"]).size().max() == 3
    with pytest.raises(PipelineError, match="Illegal purchases"):
        validate_selection(Validation(), lineups, origin.roster, forecast, state.holdings,
                           proposed.holdings, result)


@pytest.mark.parametrize("free", [0, 1])
def test_unchanged_when_at_most_one_transfer_is_available(bundle, free):
    origin, forecast, state = bundle
    inputs = origin, forecast, replace(state, bank_tenths=25, free_transfers=free)
    default, default_state, default_lineups, _ = choose(inputs)
    banked, banked_state, banked_lineups, _ = choose(inputs, "--banked-free-transfers")
    assert default == {**banked, "banked_free_transfers": False}
    assert banked["transfer_count"] == free
    assert default_state == banked_state
    pd.testing.assert_frame_equal(default_lineups, banked_lineups)


def test_club_cap_and_five_transfer_carry(bundle):
    origin, forecast, state = bundle
    # Club 1 has both required goalkeepers and one defender. The only affordable
    # defender downgrade moves into club 1. Club 1 also contains the midfield upgrade.
    roster = origin.roster.copy()
    roster.loc[roster.fpl_player_id.isin([16, 17]), "fpl_team_id"] = 1
    origin.roster = roster
    result, held, *_ = choose((origin, forecast, replace(state, free_transfers=5)),
                              "--banked-free-transfers")
    assert result["transfer_count"] == 0
    assert held.free_transfers == 5
