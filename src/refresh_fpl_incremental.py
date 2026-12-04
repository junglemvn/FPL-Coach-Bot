"""Capture snapshots and refresh only settled or corrected FPL fixture results."""

import argparse
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import re
from time import monotonic, sleep

import pandas as pd

from .collect_fpl import API, DEFAULT_SEASON, ROOT, capture_directory, create_session, fetch_json, source_path, utc_now
from .data_preparation import prepare_current_snapshot
from .fpl_postgres import capture_rows, connect, latest_capture, write_capture
from .incremental_fpl import collect_delta, coverage_for, history_observations, settled_fixtures
from .pipeline_store import atomic_write, write_json


INCREMENTAL_ROUTE = re.compile(r"(?:event/[1-9][0-9]*/live|element-summary/[1-9][0-9]*|bootstrap-static|fixtures)")


def read_manifest(batch):
    return json.loads((batch / "manifest.json").read_text(encoding="utf-8"))


def verified_response(batch, receipts, route):
    receipt = receipts[f"{API}/{route}/"]
    path = batch / f"{route}.json"
    raw = path.read_bytes()
    if len(raw) != receipt["bytes"] or hashlib.sha256(raw).hexdigest() != receipt["sha256"]:
        raise ValueError(f"Saved response failed checksum validation: {path}")
    return json.loads(raw), {**receipt, "path": source_path(path)}


def successful_receipts(manifest):
    return {entry["url"]: entry for entry in manifest["requests"] if entry["status"] == "received_json"}


def verified_incremental_responses(batch, manifest):
    """Verify the source files before committing a capture or reading it for inference."""
    receipts = successful_receipts(manifest)
    if len(manifest["requests"]) != len(receipts):
        raise ValueError("Archived incremental request receipts are incomplete or duplicated")
    started = datetime.fromisoformat(manifest["started_at_utc"])
    finished = datetime.fromisoformat(manifest["finished_at_utc"])
    prefix = f"{API}/"
    snapshots = {}
    for url, receipt in receipts.items():
        route = url.removeprefix(prefix).rstrip("/")
        if not url.startswith(prefix) or not INCREMENTAL_ROUTE.fullmatch(route):
            raise ValueError(f"Unexpected archived incremental response URL: {url}")
        times = [started, *(datetime.fromisoformat(receipt[field]) for field in (
            "started_at_utc", "retrieved_at_utc", "completed_at_utc",
        )), finished]
        if any(t.utcoffset() is None for t in times) or times != sorted(times):
            raise ValueError(f"Invalid archived response timing for {route}")
        verified = verified_response(batch, receipts, route)
        if route in {"bootstrap-static", "fixtures"}:
            snapshots[route] = verified
    return snapshots["bootstrap-static"], snapshots["fixtures"]


def load_staged(batch, manifest):
    if (manifest.get("mode") != "incremental" or manifest["status"] != "completed"
            or manifest["season"] != batch.parent.name):
        raise ValueError(f"Expected a validated incremental capture: {batch}")
    raw = (batch / "settled-results.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != manifest["settled_results_sha256"]:
        raise ValueError(f"Saved incremental result failed checksum validation: {batch}")
    staged = json.loads(raw)
    staged["coverage"] = {int(key): value for key, value in staged["coverage"].items()}
    return staged


def read_base(batch, season):
    manifest = read_manifest(batch)
    if manifest.get("mode") == "incremental":
        staged = load_staged(batch, manifest)
        return {(r["player_id"], r["fixture_id"]): r for r in staged["rows"]}, staged["coverage"]
    if manifest["season"] != season or manifest["status"] != "completed" or not manifest.get("all_current_histories_complete"):
        raise ValueError(f"Expected a complete full capture for the baseline: {batch}")
    receipts = successful_receipts(manifest)
    bootstrap, _ = verified_response(batch, receipts, "bootstrap-static")
    fixtures, _ = verified_response(batch, receipts, "fixtures")
    settled = settled_fixtures(bootstrap, fixtures)
    rows = {}
    for player in bootstrap["elements"]:
        player_id = player["id"]
        history, receipt = verified_response(batch, receipts, f"element-summary/{player_id}")
        rows.update(history_observations(history, player_id, settled, receipt))
    return rows, coverage_for(settled, rows, batch.name)


def canonical_values(row):
    stats = row["stats"]
    return row["club_id"], stats["minutes"], stats["total_points"], Decimal(stats["expected_goals"]), Decimal(stats["expected_assists"])


def read_database_baseline(season):
    with connect(unattended=True) as connection, connection.cursor() as cursor:
        base = latest_capture(cursor, season)
        if base is None:
            raise ValueError("Import a complete full capture before using incremental refresh.")
        existing = cursor.execute(
            """SELECT player_id, fixture_id, club_id, mins, p_off, xg, xa
               FROM public.player_performances WHERE season = %s""",
            (season,),
        ).fetchall()
    return base[0], {(player_id, fixture_id): tuple(values) for player_id, fixture_id, *values in existing}


def collect(season, *, audit_recent=False, restore_base=None):
    started = monotonic()
    base_capture_id, stored_rows = read_database_baseline(season)
    base_batch = capture_directory(ROOT, season, base_capture_id)
    if restore_base is not None:
        restore_base(base_batch)
    base, coverage = read_base(base_batch, season)
    previous_bootstrap, _ = verified_response(
        base_batch, successful_receipts(read_manifest(base_batch)), "bootstrap-static",
    )
    previous_teams = {player["id"]: player["team"] for player in previous_bootstrap["elements"]}
    repair_keys = {key for key, row in base.items() if stored_rows.get(key) != canonical_values(row)}
    capture_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    batch = capture_directory(ROOT, season, capture_id)
    batch.mkdir(parents=True)
    manifest = {"mode": "incremental", "season": season, "base_capture_id": base_capture_id,
                "started_at_utc": utc_now(), "status": "failed", "requests": []}
    try:
        with create_session() as session:
            def fetch(route):
                return fetch_json(session, route, batch / f"{route}.json", manifest["requests"])

            def fetch_player(player_id):
                try:
                    return fetch(f"element-summary/{player_id}")
                finally:
                    sleep(1)

            bootstrap, _ = fetch("bootstrap-static")
            fixtures, _ = fetch("fixtures")
            staged = collect_delta(
                bootstrap, fixtures, season, base, coverage, lambda week: fetch(f"event/{week}/live"),
                fetch_player, capture_id=batch.name, previous_teams=previous_teams,
                repair_keys=repair_keys, recent_weeks=2 if audit_recent else 0, audit_recent=audit_recent,
            )
        staged["rows"] = list(staged["rows"].values())
        staged["base_capture_id"] = base_capture_id
        staged["elapsed_seconds"] = round(monotonic() - started, 3)
        raw = json.dumps(staged, allow_nan=False, separators=(",", ":")).encode()
        atomic_write(batch / "settled-results.json", lambda file: file.write(raw))
        manifest["settled_results_sha256"] = hashlib.sha256(raw).hexdigest()
        manifest["status"] = "completed"
    except Exception as error:
        manifest["error"] = f"{type(error).__name__}: {error}"
        raise
    finally:
        manifest["finished_at_utc"] = utc_now()
        write_json(batch / "manifest.json", manifest)
        print(f"Manifest: {batch / 'manifest.json'}", flush=True)
    return batch


def import_staged(batch):
    manifest = read_manifest(batch)
    staged = load_staged(batch, manifest)
    (_, bootstrap_receipt), (_, fixture_receipt) = verified_incremental_responses(batch, manifest)
    tables = prepare_current_snapshot(batch, manifest["season"], ("bootstrap-static.json", "fixtures.json"))
    tables["current_players"]["retrieved_at_utc"] = pd.Timestamp(bootstrap_receipt["retrieved_at_utc"])
    tables["current_fixtures"]["retrieved_at_utc"] = pd.Timestamp(fixture_receipt["retrieved_at_utc"])
    rows = capture_rows(tables, batch.name)
    rows["player_performances"] = []
    for _, observation in staged["changes"]:
        club, minutes, points, xg, xa = canonical_values(observation)
        rows["player_performances"].append((
            manifest["season"], observation["player_id"], club, observation["fixture_id"], minutes, points, xg, xa,
        ))
    with connect(unattended=True) as connection:
        inserted = write_capture(connection, manifest, batch.name, rows, incremental=staged)
    if inserted:
        print(f"Batch {batch.name} imported successfully. {staged['bulk_requests']} bulk requests, "
              f"{staged['player_history_requests']} player histories, {len(staged['changes'])} changed rows.")
    else:
        print(f"Batch {batch.name} is already imported.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--season", default=DEFAULT_SEASON)
    parser.add_argument("--from-batch", type=Path, help="Retry an already validated incremental capture")
    parser.add_argument("--audit-recent", action="store_true",
                        help="Audit the last two settled gameweeks using individual player histories")
    parser.add_argument("--verify-runtime", action="store_true", help="Verify the pinned worker environment before refreshing")
    parser.add_argument("--check-runtime", action="store_true", help="Check the environment without connecting or collecting")
    args = parser.parse_args()
    if args.verify_runtime or args.check_runtime:
        import sys

        from .pipeline_checks import worker_runtime

        versions = worker_runtime(ROOT)
        print(f"Worker runtime {sys.executable} | Python {versions['python']} | "
              f"Psycopg {versions['psycopg']} (binary {versions['psycopg-binary']})", flush=True)
    if args.check_runtime:
        return
    batch = args.from_batch.resolve() if args.from_batch else collect(args.season, audit_recent=args.audit_recent)
    import_staged(batch)


if __name__ == "__main__":
    main()
