"""Publish and read advice scoped to one confirmed manager state."""

import hashlib
import json
from pathlib import Path

from .pipeline_store import read_json, safe_name, state_record, write_json


def _scope(root: Path, state: dict) -> Path:
    return (root / safe_name(state["season"]) / safe_name(state["manager_id"])
            / f"GW{state['next_GW']}" / f"v{state['state_version']}")


def _baseline_digest(state: dict) -> str:
    canonical = json.dumps(state_record(state).serialize(), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def publish_advice(root: Path, baseline: dict, recommendation: dict, names: dict) -> Path:
    """Write a compact summary of a recommendation already verified by the worker."""
    identity = {
        "manager_id": recommendation["manager_id"], "season": recommendation["season"],
        "target_GW": recommendation["target_GW"], "state_version": recommendation["prior_state_version"],
        "run_id": safe_name(recommendation["run_id"]),
    }
    if (identity["manager_id"], identity["season"], identity["target_GW"], identity["state_version"]) != (
        baseline["manager_id"], baseline["season"], baseline["next_GW"], baseline["state_version"],
    ):
        raise ValueError("Verified recommendation and manager baseline disagree")

    hold = recommendation["hold_alternative"]
    summary = {
        "schema_version": 1, **identity, "baseline_sha256": _baseline_digest(baseline),
        "captured_at_utc": recommendation["roster_captured_at_utc"],
        "history_through_GW": recommendation["history_through_GW"],
        "recommendation_type": recommendation["recommendation_type"],
        "horizon_GWs": recommendation["horizon_GWs"],
        "moves": [
            [names[outgoing], names[incoming]]
            for outgoing, incoming in zip(recommendation["transfers_out"], recommendation["transfers_in"], strict=True)
        ],
        "expected_GW_points": recommendation["expected_GW_points"],
        "expected_horizon_points": recommendation["expected_horizon_points"],
        "hold_GW_points": hold["expected_GW_points"],
        "hold_horizon_points": hold["expected_horizon_points"],
        "expected_horizon_gain_over_hold": recommendation["expected_horizon_gain_over_hold"],
    }
    path = _scope(root, baseline) / f"{identity['run_id']}.json"
    write_json(path, summary)
    return path


def latest_advice(root: Path, state: dict) -> dict | None:
    """Return the newest published run for this exact squad, if present."""
    path = max(_scope(root, state).glob("*.json"), default=None)
    if path is None:
        return None
    summary = read_json(path)
    observed = tuple(summary[key] for key in (
        "schema_version", "manager_id", "season", "target_GW", "state_version", "run_id",
    ))
    if observed != (1, state["manager_id"], state["season"], state["next_GW"], state["state_version"], path.stem):
        raise ValueError("Published advice identity disagrees with its path")
    if summary["baseline_sha256"] != _baseline_digest(state):
        return None
    return summary
