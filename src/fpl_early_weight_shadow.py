"""Compare isolated early-weight and baseline managers on trusted local saved runs."""

import argparse
from datetime import timedelta
import math
from pathlib import Path

import pandas as pd

from .fpl_final_pipeline import file_digest
from .fpl_manager import POINT_TOLERANCE, solve_origin
from .pipeline import describe_decision, solver_optimal, verify_run
from .pipeline_checks import PipelineError
from .pipeline_features import make_origin
from .pipeline_inputs import timestamp
from .pipeline_store import StateRecord, locked, read_json, safe_name, state_record, write_json


EARLY_WEIGHTS = (1.0, 0.8, 0.64, 0.512)
SHADOW_ROOT = Path(__file__).resolve().parents[1] / "data" / "shadow" / "early_weight"


def _decision_record(decision, origin, weights):
    record = describe_decision(decision, origin.week)
    points = decision.lineup.groupby("GW").points_with_captain.sum()
    record.update(
        expected_points_by_GW={int(week): float(value) for week, value in points.items()},
        expected_horizon_points=float(points.sum()),
        weighted_horizon_objective=math.fsum(
            points.loc[week] * weight for week, weight in zip(origin.weeks, weights, strict=True)
        ),
    )
    return record


def _step(origin, forecast, policy, state, weights, time_limit):
    if state.next_GW != origin.week:
        raise ValueError("Shadow holdings belong to a different gameweek")
    inputs = (origin.roster, forecast, "expected_points", origin.week, policy, state.holdings)
    options = {"event_weights": None if state.manager_id == "baseline" else weights,
               "time_limit": time_limit}
    hold, hold_stages = solve_origin(*inputs, hold_only=True, **options)
    chosen, stages = solve_origin(*inputs, **options)
    if hold is None or chosen is None or not all(map(solver_optimal, (hold_stages, stages))):
        raise ValueError("Both shadow solves must complete all optimization stages before advancing")
    if chosen.expected_points + POINT_TOLERANCE < hold.expected_points:
        raise ValueError("Shadow optimum lost to a feasible hold")
    proposed = StateRecord(
        state.manager_id, state.season, state.state_version + 1, origin.week + 1,
        tuple((int(player), int(price)) for player, price in chosen.state.purchases),
        chosen.state.bank, chosen.state.free_transfers,
    )
    return {
        "state_before": state.serialize(),
        "state_after": proposed.serialize(),
        "objective_weights": list(weights),
        "decision": _decision_record(chosen, origin, weights),
        "hold": _decision_record(hold, origin, weights),
        "solver_stages": stages,
        "hold_solver_stages": hold_stages,
    }


def _source(run_dir):
    manifest, saved, before, _ = verify_run(run_dir)
    origin_time, deadline = timestamp(saved["origin_utc"]), timestamp(saved["deadline_utc"])
    if origin_time >= deadline:
        raise ValueError("Shadow requires a capture strictly before the target deadline")
    origin = make_origin(
        pd.read_pickle(run_dir / "inputs/runtime_tables.pkl"),
        manifest["source"], saved["target_GW"], origin_time, deadline,
    )
    forecast = pd.read_csv(run_dir / "forecasts/gameweek_forecasts.csv", float_precision="round_trip")
    return saved, before, origin, forecast


def run_shadow(series, run_dirs, time_limit=30):
    """Advance both managers on consecutive captures and persist one local receipt."""
    if not run_dirs or not math.isfinite(time_limit) or time_limit <= 0:
        raise ValueError("At least one saved run and a positive finite solver time limit are required")
    root = SHADOW_ROOT.resolve()
    directory = (root / safe_name(series)).resolve()
    if directory.parent != root:
        raise ValueError("Shadow series must be inside the local shadow directory")
    path = directory / "receipt.json"
    with locked(directory):
        receipt = read_json(path) if path.exists() else {"schema_version": 1, "rounds": []}
        if receipt["schema_version"] != 1:
            raise ValueError("Unsupported shadow receipt schema")
        rounds = receipt["rounds"]
        for run_dir in run_dirs:
            canonical = Path(run_dir).resolve(strict=True)
            saved, before, origin, forecast = _source(canonical)
            season, policy = saved["season"], saved["policy"]
            origin_time, deadline = timestamp(saved["origin_utc"]), timestamp(saved["deadline_utc"])
            if rounds and (season, policy, origin.week) != (
                rounds[-1]["season"], rounds[-1]["formation_policy"], rounds[-1]["GW"] + 1,
            ):
                raise ValueError("Shadow series requires consecutive gameweeks with one season and formation policy")
            if rounds and origin_time <= timestamp(rounds[-1]["source_origin_utc"]):
                raise ValueError("Shadow captures must be strictly increasing in time")
            if not rounds and before is None:
                raise ValueError("The first run must have verified managed holdings to seed both shadow arms")
            arms = {}
            for arm, weights in (
                ("baseline", (1.0,) * len(origin.weeks)),
                ("early_weight", EARLY_WEIGHTS[:len(origin.weeks)]),
            ):
                state = (
                    state_record(rounds[-1]["arms"][arm]["state_after"]) if rounds else
                    StateRecord(arm, season, 0, origin.week, before.purchases,
                                before.bank_tenths, before.free_transfers)
                )
                arms[arm] = _step(origin, forecast, policy, state, weights, time_limit)
            lead = (deadline - origin_time) / timedelta(hours=1)
            rounds.append({
                "source_run_id": saved["run_id"],
                "source_run_manifest_sha256": file_digest(canonical / "run_manifest.json"),
                "source_recommendation_type": saved["recommendation_type"],
                "source_origin_utc": saved["origin_utc"],
                "source_deadline_utc": saved["deadline_utc"],
                "source_lead_hours": lead,
                "source_history_through_GW": saved["history_through_GW"],
                "formation_policy": policy,
                "season": season,
                "GW": origin.week,
                "horizon_GWs": list(origin.weeks),
                "solver_time_limit_seconds": time_limit,
                "arms": arms,
            })
        write_json(path, receipt)
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--series", required=True, help="Local shadow series name")
    parser.add_argument("--time-limit", type=float, default=30, help="Solver time limit per stage in seconds")
    parser.add_argument("runs", type=Path, nargs="+", help="Trusted local completed run directories, in GW order")
    args = parser.parse_args()
    try:
        path = run_shadow(args.series, args.runs, args.time_limit)
    except PipelineError as error:
        parser.exit(1, f"Saved run validation failed at {error.stage}.\n")
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    print(f"Local early-weight shadow receipt written to {path}")


if __name__ == "__main__":
    main()
