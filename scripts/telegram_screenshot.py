"""Read verified forecast inputs and solve a Telegram screenshot draft."""

import argparse
import json
import sys
from pathlib import Path

import pandas as pd

from src.fpl_manager import POINT_TOLERANCE, ManagerState, solve_origin
from src.pipeline import describe_decision, solver_optimal, verify_run
from src.pipeline_features import make_origin
from src.pipeline_inputs import timestamp
from src.telegram_screenshot import validate_squad


def screenshot_roster(tables, *, include_removed=False):
    keys = ["season", "fpl_team_id"]
    player_columns = [*keys, "fpl_player_id", "position", "web_name", "name"]
    if include_removed and "removed" in tables["players"]:
        player_columns.append("removed")
    players = tables["players"][player_columns]
    teams = tables["teams"][[*keys, "short_name"]].rename(columns={"short_name": "team"})
    return players.merge(teams, on=keys, how="left", validate="many_to_one").drop(
        columns="season"
    ).to_dict("records")


def screenshot_advice(run_dir, manifest, saved, draft):
    week = saved["target_GW"]
    if draft["target_GW"] != week:
        raise ValueError("The forecast gameweek changed after the screenshot preview")
    players = draft["players"]
    validate_squad(players)
    tables = pd.read_pickle(run_dir / "inputs/runtime_tables.pkl")
    origin = make_origin(tables, manifest["source"], week, timestamp(saved["origin_utc"]),
                         timestamp(saved["deadline_utc"]))
    positions = origin.roster.set_index("fpl_player_id")["position"].to_dict()
    if any(positions.get(row["fpl_player_id"]) != row["position"] for row in players):
        raise ValueError("A screenshot player ID or position differs from the saved forecast roster")
    forecast = pd.read_csv(run_dir / "forecasts/gameweek_forecasts.csv", float_precision="round_trip")
    bank = draft.get("bank_tenths")
    transfers = draft.get("free_transfers")
    if bank is not None and (type(bank) is not int or bank < 0):
        raise ValueError("The bank must be a nonnegative amount in tenths of a million")
    if transfers is not None and (type(transfers) is not int or not 0 <= transfers <= 5):
        raise ValueError("Free transfers must be between 0 and 5")
    sale = {row["fpl_player_id"]: row["selling_price"] for row in players}
    if any(price is not None and (type(price) is not int or price <= 0) for price in sale.values()):
        raise ValueError("Selling prices must be positive amounts in tenths of a million")
    state = ManagerState(tuple((player, None) for player in sale), bank or 0, transfers or 0)
    args = (origin.roster, forecast, "expected_points", week, saved["policy"], state)
    held, hold_stages = solve_origin(*args, hold_only=True, time_limit=5)
    if held is None:
        raise ValueError("The screenshot squad has no legal lineup in the saved forecast roster")

    prices_missing = [row["web_name"] for row in players if row["selling_price"] is None]
    terms_missing = [label for label, value in (("the bank balance", bank), ("free transfers", transfers))
                     if value is None and transfers != 0]
    chosen, stages = held, hold_stages
    compared = transfers != 0 and not prices_missing and not terms_missing
    if compared:
        candidate, stages = solve_origin(*args, time_limit=5, selling_prices=sale)
        if candidate is not None and candidate.expected_points > held.expected_points + POINT_TOLERANCE:
            chosen = candidate

    result = describe_decision(chosen, week)
    result["squad"] = [
        {"fpl_player_id": player["fpl_player_id"], "position": player["position"]}
        for player in result["squad"]
    ]
    result.update(
        target_GW=week, recommendation_type=saved["recommendation_type"],
        history_through_GW=saved["history_through_GW"], selection_mode="manage",
        bank_tenths=result["bank_tenths"] if bank is not None else None,
        expected_horizon_gain_over_hold=chosen.expected_points - held.expected_points if compared else None,
    )
    return {
        "recommendation": result,
        "player_names": {str(row.fpl_player_id): row.web_name for row in origin.roster.itertuples()},
        "prices_missing": prices_missing,
        "terms_missing": terms_missing,
        "compared": compared,
        "optimal": solver_optimal(stages) and solver_optimal(hold_stages),
        "roster_captured_at_utc": saved["roster_captured_at_utc"],
        "horizon_GWs": saved["horizon_GWs"],
        "bank_known": bank is not None,
        "free_transfers": transfers,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("roster", "advice"))
    parser.add_argument("run_dir", type=Path)
    args = parser.parse_args()
    manifest, saved, _, _ = verify_run(args.run_dir)
    if args.action == "roster":
        tables = pd.read_pickle(args.run_dir / "inputs/runtime_tables.pkl")
        season = saved["season"]
        roster_tables = {
            name: tables[name].loc[tables[name].season.eq(season)] for name in ("players", "teams")
        }
        result = {"players": screenshot_roster(roster_tables, include_removed=True),
                  "season": season, "target_GW": saved["target_GW"]}
    else:
        result = screenshot_advice(args.run_dir, manifest, saved, json.load(sys.stdin))
    print(json.dumps(result, allow_nan=False))


if __name__ == "__main__":
    main()
