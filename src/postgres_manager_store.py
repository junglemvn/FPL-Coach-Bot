"""Read and confirm versioned manager state through the restricted PostgreSQL API."""

from contextlib import contextmanager
import os

from .pipeline_checks import PipelineError
from .pipeline_store import StateRecord, safe_name


@contextmanager
def manager_connection(*, read_only=False, dsn_variable="MANAGER_DATABASE_URL"):
    import psycopg

    dsn = os.environ.get(dsn_variable)
    if not dsn:
        raise PipelineError("Manager state", f"Set {dsn_variable} for the manager database connection.", 2)
    try:
        with psycopg.connect(dsn) as connection:
            connection.read_only = read_only
            yield connection
    except psycopg.Error as error:
        detail = {
            "23503": "Import the recommendation's capture and its player snapshots before applying it.",
            "23505": "This decision ID or recommendation was already used. Reuse the original confirmation to retry.",
            "40001": "The manager state changed. Read the latest version and generate a new recommendation.",
            "22023": "The manager confirmation or roster no longer matches the saved capture.",
        }.get(error.sqlstate, "Check the manager connection, migration and role grants.")
        code = error.sqlstate or type(error).__name__
        raise PipelineError("Manager state", f"PostgreSQL manager operation failed ({code}). {detail}", 2) from error


def read_version(connection, manager_id, season, version=None):
    row = connection.execute(
        "SELECT * FROM fpl_manager_api.read_state(%s, %s, %s)", (manager_id, season, version),
    ).fetchone()
    if row:
        saved_version, week, bank, transfers, purchases = row
        return StateRecord(manager_id, season, saved_version, week,
                           tuple(tuple(pair) for pair in purchases), bank, transfers)


def load_state(manager_id, season, target):
    with manager_connection(read_only=True) as connection:
        state = read_version(connection, manager_id, season)
    if state is None:
        raise ValueError(f"No confirmed squad for manager {manager_id} in season {season}. Confirm one in pgAdmin first.")
    if state.next_GW != target:
        raise ValueError(f"Manager {manager_id} is ready for GW{state.next_GW}, requested GW{target}")
    return state


def read_telegram_state(telegram_user_id, season):
    with manager_connection(read_only=True, dsn_variable="FPL_TELEGRAM_DATABASE_URL") as connection:
        row = connection.execute(
            "SELECT * FROM fpl_manager_api.read_telegram_state(%s, %s)", (telegram_user_id, season),
        ).fetchone()
    if row is None:
        return None
    manager_id, version, week, bank, transfers, purchases, names = row
    state = StateRecord(manager_id, season, version, week, tuple(map(tuple, purchases)), bank, transfers)
    if not isinstance(names, dict) or set(names) != {str(player) for player, _ in state.purchases}:
        raise ValueError("The confirmed squad is missing player names")
    return {"state": state.serialize(), "player_names": names}


def apply_recommendation(args, before, proposed, recommendation, source):
    from psycopg.types.json import Jsonb

    safe_name(args.decision_id)
    if recommendation["recommendation_type"] != "final_pre_deadline":
        raise ValueError("PostgreSQL apply requires a final pre-deadline recommendation")
    if (before is None or before.manager_id != args.manager_id or before.next_GW != args.gameweek
            or before.state_version != args.expected_state_version):
        raise ValueError("Manager, target gameweek or expected version differs from the verified recommendation")
    capture_id = source["snapshot"].get("capture_id")
    if not capture_id:
        raise ValueError("The verified recommendation must identify a committed capture")
    run_id = safe_name(recommendation["run_id"])
    positions = {entry["fpl_player_id"]: entry["position"] for entry in recommendation["squad"]}
    holdings = [{"player_id": player, "purchase_price_tenths": price, "position": positions[player]}
                for player, price in proposed.purchases]
    with manager_connection() as connection:
        if read_version(connection, before.manager_id, before.season, before.state_version) != before:
            raise ValueError("The confirmed PostgreSQL baseline differs from the verified recommendation")
        version, applied = connection.execute(
            "SELECT * FROM fpl_manager_api.apply_decision(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (before.manager_id, before.season, before.state_version, capture_id, proposed.next_GW,
             proposed.bank_tenths, proposed.free_transfers, Jsonb(holdings), args.decision_id,
             run_id, args.gameweek, f"{run_id}/recommendation.json"),
        ).fetchone()
        if version != proposed.state_version:
            raise ValueError("PostgreSQL returned an unexpected manager state version")
    return applied
