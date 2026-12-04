"""Read committed FPL captures, supplementing the database with verified archives."""

from contextlib import contextmanager
from decimal import Decimal
import os

import pandas as pd

from .collect_fpl import capture_directory
from .data_preparation import PLAYER_KEY, join_player_metadata, prepare_current_snapshot, require_keys
from .fpl_final_pipeline import file_digest
from .incremental_fpl import settled_fixtures
from .pipeline_checks import PipelineError
from .pipeline_inputs import SNAPSHOT_NAMES, timestamp, verified_batch
from .pipeline_store import safe_name
from .refresh_fpl_incremental import (
    load_staged, read_manifest, successful_receipts, verified_incremental_responses, verified_response,
)


CAPTURE_SQL = """
    SELECT r.capture_id, r.started_at, r.completed_at, i.base_capture_id
    FROM public.collection_runs AS r
    LEFT JOIN public.fpl_incremental_runs AS i USING (season, capture_id)
    WHERE r.season = %s
"""
PLAYER_COLUMNS = (
    "fpl_team_id", "now_cost", "status", "chance_of_playing_next_round", "retrieved_at_utc",
)
FIXTURE_COLUMNS = ("event", "kickoff_time", "retrieved_at_utc")
RESULT_COLUMNS = ("fpl_team_id", "minutes", "P_off", "expected_goals", "expected_assists")


@contextmanager
def read_connection():
    import psycopg

    conninfo = os.environ.get("DATABASE_URL")
    if not conninfo:
        raise PipelineError("B", "Set DATABASE_URL for the PostgreSQL reader.", 2)
    try:
        with psycopg.connect(conninfo) as connection, connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            yield cursor
    except psycopg.Error as error:
        code = error.sqlstate or type(error).__name__
        raise PipelineError("B", f"PostgreSQL read failed ({code}). Check the reader connection and grants.", 2) from error


def archived_players_for(history, tables, batch, manifest, *, restore_ancestor=None):
    roster = tables["current_players"]
    missing = set(history.fpl_player_id) - set(roster.fpl_player_id)
    ancestors = {batch.name}
    while missing and manifest.get("base_capture_id"):
        capture_id = safe_name(manifest["base_capture_id"])
        if capture_id in ancestors:
            raise ValueError("Cycle in the archived capture ancestry")
        ancestors.add(capture_id)
        ancestor = batch.parent / capture_id
        if restore_ancestor is not None:
            restore_ancestor(ancestor)
        manifest = read_manifest(ancestor)
        if manifest["season"] != batch.parent.name or manifest["status"] != "completed":
            raise ValueError(f"Invalid ancestor capture {capture_id}")
        bootstrap, _ = verified_response(ancestor, successful_receipts(manifest), "bootstrap-static")
        positions = {r["id"]: r["singular_name_short"].replace("GKP", "GK")
                     for r in bootstrap["element_types"]}
        players = [{"season": batch.parent.name, "fpl_player_id": p["id"],
                    "first_name": p["first_name"], "second_name": p["second_name"],
                    "position": positions[p["element_type"]]}
                   for p in bootstrap["elements"] if p["id"] in missing]
        if players:
            roster = pd.concat([roster, pd.DataFrame(players)], ignore_index=True)
            missing.difference_update(p["fpl_player_id"] for p in players)
    if missing:
        raise ValueError(f"No dated roster metadata for {len(missing)} historical players")
    return roster


def incremental_history(batch, manifest, tables, fixtures, bootstrap, origin, *, restore_ancestor=None):
    staged = load_staged(batch, manifest)
    if staged["base_capture_id"] != manifest["base_capture_id"]:
        raise ValueError("Archived incremental receipt has an inconsistent base")
    by_id = settled_fixtures(bootstrap, fixtures)
    if set(staged["coverage"]) != set(by_id):
        raise ValueError("Archived incremental coverage differs from its settled fixtures")
    records = []
    for row in staged["rows"]:
        fixture = by_id[row["fixture_id"]]
        observed = timestamp(row["retrieved_at_utc"])
        if observed > origin or row["gw"] != fixture["event"]:
            raise ValueError("Archived performance has inconsistent fixture or source timing")
        stats = {**row["stats"]}
        stats["P_off"] = stats.pop("total_points")
        records.append({
            **stats, "season": manifest["season"], "GW": row["gw"],
            "fpl_player_id": row["player_id"], "fpl_fixture_id": row["fixture_id"],
            "fpl_team_id": row["club_id"], "opponent_fpl_team_id": row["opponent_id"],
            "was_home": row["was_home"], "kickoff_time": timestamp(row["kickoff_at"]),
            "team_h_score": fixture["team_h_score"], "team_a_score": fixture["team_a_score"],
            "fixture_finished": True, "fixture_finished_provisional": fixture.get("finished_provisional"),
            "retrieved_at_utc": observed, "source_file": row["source_file"],
        })
    history = pd.DataFrame(records)
    if history.empty:
        raise ValueError("The incremental capture has no settled results")
    roster = archived_players_for(history, tables, batch, manifest, restore_ancestor=restore_ancestor)
    return join_player_metadata(history, roster, tables["current_teams"])


def archived_capture(batch, season, *, restore_ancestor=None):
    manifest = read_manifest(batch)
    if manifest["season"] != season or manifest["status"] != "completed":
        raise ValueError(f"Capture {batch.name} is incomplete or belongs to another season")
    is_incremental = manifest.get("mode") == "incremental"
    if is_incremental:
        (bootstrap, roster_receipt), (fixtures, schedule_receipt) = verified_incremental_responses(batch, manifest)
    else:
        receipts = successful_receipts(manifest)
        bootstrap, roster_receipt = verified_response(batch, receipts, "bootstrap-static")
        fixtures, schedule_receipt = verified_response(batch, receipts, "fixtures")
    roster_at = timestamp(roster_receipt["retrieved_at_utc"])
    schedule_at = timestamp(schedule_receipt["retrieved_at_utc"])
    started = timestamp(manifest["started_at_utc"])
    origin = timestamp(manifest["finished_at_utc"])
    if not (started <= min(roster_at, schedule_at) <= max(roster_at, schedule_at) <= origin):
        raise ValueError(f"Invalid source timing for capture {batch.name}")
    if is_incremental:
        tables = prepare_current_snapshot(batch, season, ("bootstrap-static.json", "fixtures.json"))
        for name in SNAPSHOT_NAMES:
            ref = schedule_receipt if name == "fixtures" else roster_receipt
            tables[f"current_{name}"]["retrieved_at_utc"] = timestamp(ref["retrieved_at_utc"])
            tables[f"current_{name}"]["source_file"] = ref["path"]
        history = incremental_history(
            batch, manifest, tables, fixtures, bootstrap, origin, restore_ancestor=restore_ancestor,
        )
        history_source = {"path": str(batch), "artifact_sha256": manifest["settled_results_sha256"],
                          "base_capture_id": manifest["base_capture_id"], "scope": "settled"}
    else:
        tables, history_source = verified_batch(batch, season)
        history = tables["current_player_matches"]
    digest = file_digest(batch / "manifest.json")
    source = {
        "snapshot": {"path": str(batch), "manifest_sha256": digest, "capture_id": batch.name},
        "history": history_source,
        "origin_utc": origin.isoformat(),
        "roster_captured_at_utc": roster_at.isoformat(),
        "schedule_captured_at_utc": schedule_at.isoformat(),
        "roster_age_seconds": (origin - roster_at).total_seconds(),
        "schedule_age_seconds": (origin - schedule_at).total_seconds(),
        "retrospective_publication_assumption": None,
    }
    return ({name: tables[f"current_{name}"] for name in SNAPSHOT_NAMES}, history, source,
            set(settled_fixtures(bootstrap, fixtures)), started, manifest.get("base_capture_id"))


def comparable(value):
    if pd.isna(value):
        return None
    return value


def overlay(frame, keys, columns, database_rows, label):
    require_keys(frame, list(keys), label)
    database = {}
    for row in database_rows:
        key = tuple(row[:len(keys)])
        if key in database:
            raise ValueError(f"Duplicate PostgreSQL {label} key: {key}")
        database[key] = tuple(row[len(keys):])
    identifiers = list(frame[list(keys)].itertuples(index=False, name=None))
    if set(identifiers) != database.keys():
        raise ValueError(f"PostgreSQL and archive {label} keys differ")
    archived = frame[list(columns)].itertuples(index=False, name=None)
    for key, values in zip(identifiers, archived, strict=True):
        actual = database[key]
        for field, expected, observed in zip(columns, values, actual, strict=True):
            expected, observed = comparable(expected), comparable(observed)
            if field in {"expected_goals", "expected_assists"} and expected is not None and observed is not None:
                expected, observed = Decimal(str(expected)), Decimal(str(observed))
            if expected != observed:
                raise ValueError(f"PostgreSQL and archive disagree on {label} {key}, field {field}")
    values = [database[key] for key in identifiers]
    result = frame.copy()
    for index, column in enumerate(columns):
        items = [row[index] for row in values]
        if column in {"expected_goals", "expected_assists"}:
            items = [float(value) if value is not None else None for value in items]
            if not pd.api.types.is_numeric_dtype(frame[column]):
                items = [str(value) if value is not None else None for value in items]
        result[column] = pd.Series(items, index=frame.index, dtype=frame[column].dtype)
    return result


def read_capture(options):
    season = options.season
    with read_connection() as cursor:
        latest = cursor.execute(CAPTURE_SQL + " ORDER BY r.started_at DESC, r.capture_id DESC LIMIT 1",
                                (season,)).fetchone()
        if latest is None:
            raise ValueError(f"No committed PostgreSQL captures for {season}")
        capture = latest
        if options.capture_id and options.capture_id != latest[0]:
            capture = cursor.execute(CAPTURE_SQL + " AND r.capture_id = %s",
                                     (season, options.capture_id)).fetchone()
        if capture is None:
            raise ValueError(f"Capture {options.capture_id} is not committed in PostgreSQL")
        capture_id, started, completed, base = capture
        batch = capture_directory(options.root, season, capture_id)
        try:
            raw, history, source, settled, archive_started, archive_base = archived_capture(batch, season)
        except (OSError, ValueError, KeyError) as error:
            raise PipelineError("B", f"Archive verification failed for capture {capture_id}: {error}", 2) from error
        if (timestamp(started) != archive_started or timestamp(completed) != timestamp(source["origin_utc"])
                or base != archive_base):
            raise ValueError("PostgreSQL capture receipt disagrees with the saved archive")
        players = cursor.execute(
            """SELECT player_id, club_id, price_tenths, status, chance_of_playing_next_round, captured_at
               FROM public.player_snapshots WHERE season = %s AND capture_id = %s""",
            (season, capture_id),
        ).fetchall()
        fixtures = cursor.execute(
            """SELECT fixture_id, gw, kickoff_at, captured_at
               FROM public.fixture_snapshots WHERE season = %s AND capture_id = %s""",
            (season, capture_id),
        ).fetchall()
        raw["players"] = overlay(raw["players"], ("fpl_player_id",), PLAYER_COLUMNS, players, "player snapshots")
        raw["fixtures"] = overlay(raw["fixtures"], ("fpl_fixture_id",), FIXTURE_COLUMNS, fixtures, "fixture snapshots")
        if capture_id == latest[0]:
            rows = cursor.execute(
                """SELECT player_id, fixture_id, club_id, mins, p_off, xg, xa
                   FROM public.player_performances WHERE season = %s AND fixture_id = ANY(%s)""",
                (season, sorted(settled)),
            ).fetchall()
            mask = history.fpl_fixture_id.isin(settled)
            checked = overlay(history.loc[mask], ("fpl_player_id", "fpl_fixture_id"),
                              RESULT_COLUMNS, rows, "settled performances")
            history = pd.concat([checked, history.loc[~mask]]).sort_index()
            result_source = "postgresql_with_archived_fields"
        else:
            result_source = "dated_archive"
    source["snapshot"]["storage"] = "postgresql"
    source["history"]["storage"] = result_source
    return raw, history, source
