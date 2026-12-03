"""Verified, dated sources and canonical current-season tables."""

import json
import os

import pandas as pd

from . import collect_fpl
from .data_preparation import MATCH_KEY, PLAYER_KEY, prepare_collected_batch, require_keys
from .data_preparation import validate_fpl_relations
from .fpl_final_pipeline import file_digest, load_upcoming_snapshot
from .pipeline_checks import PipelineError, snapshot_manifest
from .pipeline_store import safe_name, utc_now


SEASON = "2026_2027"
CLUB_KEY = ["season", "fpl_team_id"]
FIXTURE_KEY = ["season", "fpl_fixture_id"]
SNAPSHOT_NAMES = ("players", "events", "fixtures", "teams")
COUNT_FIELDS = (
    "GW", "round", "starts", "minutes", "P_off", "goals_scored", "assists", "clean_sheets",
    "goals_conceded", "own_goals", "penalties_saved", "penalties_missed", "yellow_cards",
    "red_cards", "saves", "bonus", "bps", "clearances_blocks_interceptions", "recoveries",
    "tackles", "defensive_contribution", "value", "selected", "transfers_balance", "transfers_in",
    "transfers_out", "team_a_score", "team_h_score", *MATCH_KEY[1:], "fpl_team_id",
    "opponent_fpl_team_id",
)
# Pin the complete prepared reference. New raw batches are verified through their receipts.
PREPARED_HISTORY_SHA256 = "481d16b37d0dc95156b30eff0181d15e91054092beb7698cdfd7c2f87c2eb8b6"


def timestamp(value):
    stamp = pd.Timestamp(value)
    if pd.isna(stamp) or stamp.tzinfo is None:
        raise ValueError(f"Expected a timezone-aware source timestamp: {value}")
    return stamp.tz_convert("UTC")


def source_preflight(options):
    if options.capture_id:
        safe_name(options.capture_id)
    if options.mode == "postgres":
        if not os.environ.get("DATABASE_URL"):
            raise ValueError("Set DATABASE_URL for the PostgreSQL reader")
    elif options.mode == "offline" and options.capture_id:
        batch = collect_fpl.capture_directory(options.root, options.season, options.capture_id)
        if not (batch / "manifest.json").is_file():
            raise FileNotFoundError(batch / "manifest.json")
    elif options.mode == "offline":
        snapshot = snapshot_manifest(options.snapshot)
        if snapshot["season"] != options.season:
            raise ValueError("Offline snapshot season differs from the requested season")
        timestamp(snapshot["captured_at"])
        if options.history.is_dir():
            manifest = collector_manifest(options.history, options.season)
            for receipt in manifest["requests"]:
                route = receipt["url"].removeprefix(collect_fpl.API + "/").rstrip("/")
                if route not in {"bootstrap-static", "fixtures"}:
                    prefix, separator, player = route.partition("/")
                    if prefix != "element-summary" or not separator or not player.isdecimal():
                        raise ValueError(f"Unknown collection receipt route: {route}")
                if not (options.history / f"{route}.json").is_file():
                    raise FileNotFoundError(f"Missing collection response: {route}")
        elif file_digest(options.history) != PREPARED_HISTORY_SHA256:
            raise ValueError("Prepared history differs from the pinned reference; supply a complete raw batch")
    if options.state is not None:
        with options.state.open("rb") as source:
            json.load(source)


def collector_manifest(batch, season):
    manifest_file = batch / "manifest.json"
    manifest = json.loads(manifest_file.read_text())
    if (manifest["season"] != season or manifest["status"] != "completed"
            or not manifest["all_current_histories_complete"]
            or manifest["history_scope"] != "all_current_players"
            or manifest["histories_validated"] != manifest["discovered_players"]):
        raise ValueError(f"Incomplete collection batch: {manifest_file}")
    requests = manifest["requests"]
    if (len(requests) != manifest["discovered_players"] + 2
            or len({item["url"] for item in requests}) != len(requests)
            or any(item["status"] != "received_json" for item in requests)):
        raise ValueError(f"Collection receipts are incomplete or duplicated: {manifest_file}")
    started, finished = (timestamp(manifest[name]) for name in ("started_at_utc", "finished_at_utc"))
    for receipt in requests:
        if not (started <= timestamp(receipt["started_at_utc"])
                <= timestamp(receipt["retrieved_at_utc"])
                <= timestamp(receipt["completed_at_utc"]) <= finished):
            raise ValueError(f"Invalid collection timing for {receipt['url']}")
    return manifest


def verified_batch(batch, season):
    manifest = collector_manifest(batch, season)
    prepared = prepare_collected_batch(batch, season)
    return prepared["tables"], {
        "path": str(batch), "manifest_sha256": file_digest(batch / "manifest.json"),
        "completed_at_utc": manifest["finished_at_utc"],
        "players_checked": manifest["histories_validated"],
        "responses": prepared["requests"][[
            "url", "path", "retrieved_at_utc", "completed_at_utc", "bytes", "sha256",
        ]].to_dict("records"),
    }


def acquire(options, run_id):
    """Read explicit offline inputs or capture one complete new collection batch."""
    if options.mode == "postgres":
        from .postgres_pipeline_inputs import read_capture

        return read_capture(options)
    if options.mode == "offline" and options.capture_id:
        from .postgres_pipeline_inputs import archived_capture

        batch = collect_fpl.capture_directory(options.root, options.season, options.capture_id)
        raw, history, source, _, _, _ = archived_capture(batch, options.season)
        return raw, history, source
    if options.mode == "live":
        batch = collect_fpl.capture_directory(options.root, SEASON, run_id)
        result = collect_fpl.run(SEASON, batch=batch)
        if result:
            raise PipelineError("B", f"Collection returned {result}; see {batch / 'manifest.json'}", 2)
        prepared, receipts = verified_batch(batch, SEASON)
        raw = {name: prepared[f"current_{name}"] for name in SNAPSHOT_NAMES}
        # The response was already validated. Keep its actual capture separate from the origin.
        roster_at = timestamp(raw["players"].retrieved_at_utc.iloc[0])
        schedule_at = timestamp(raw["fixtures"].retrieved_at_utc.iloc[0])
        origin = max(timestamp(item["completed_at_utc"]) for item in receipts["responses"])
        history = prepared["current_player_matches"]
        snapshot = {"path": str(batch), "manifest_sha256": receipts["manifest_sha256"], "capture_id": batch.name}
    else:
        manifest = snapshot_manifest(options.snapshot)
        players, events, fixtures, teams, next_week = load_upcoming_snapshot(options.snapshot)
        if next_week != options.gameweek:
            raise PipelineError("D", f"Snapshot next deadline is GW{next_week}, requested GW{options.gameweek}")
        raw = dict(zip(SNAPSHOT_NAMES, (players, events, fixtures, teams), strict=True))
        roster_at = schedule_at = origin = timestamp(manifest["captured_at"])
        for name, frame in raw.items():
            filename = "fixtures.json" if name == "fixtures" else "bootstrap-static.json"
            frame["source_file"] = str(options.snapshot / filename)
            frame["retrieved_at_utc"] = schedule_at if name == "fixtures" else roster_at
        if options.history.is_dir():
            prepared, receipts = verified_batch(options.history, SEASON)
            history = prepared["current_player_matches"]
        else:
            digest = file_digest(options.history)
            if digest != PREPARED_HISTORY_SHA256:
                raise ValueError("Prepared history checksum changed during acquisition")
            history = pd.read_pickle(options.history)["player_matches"]
            receipts = {"path": str(options.history), "artifact_sha256": digest,
                        "reference_raw_batch": str(options.raw_history_batch)}
        snapshot = {"path": str(options.snapshot),
                    "manifest_sha256": file_digest(options.snapshot / "manifest.json"),
                    "responses_sha256": manifest["sha256"]}
    updated = {
        "snapshot": snapshot, "history": receipts, "origin_utc": origin.isoformat(),
        "roster_captured_at_utc": roster_at.isoformat(), "schedule_captured_at_utc": schedule_at.isoformat(),
        "roster_age_seconds": (origin - roster_at).total_seconds(),
        "schedule_age_seconds": (origin - schedule_at).total_seconds(),
        "retrospective_publication_assumption": (
            "Later-collected historical rows use the strict kickoff + 24h proxy; "
            "original publication and revisions cannot be established." if options.replay else None
        ),
    }
    return raw, history, updated


def normalize_matches(history):
    rows = history.loc[history.season.eq(SEASON)].drop(columns="round", errors="ignore").copy()
    require_keys(rows, MATCH_KEY, "current-season player history")
    for name in COUNT_FIELDS:
        if name in rows:
            rows[name] = pd.to_numeric(rows[name], errors="raise").astype("Int64")
    for name in rows.filter(regex="^expected_"):
        rows[name] = pd.to_numeric(rows[name], errors="raise").astype("Float64")
    rows["starts_eda"] = rows["starts_eda"] if "starts_eda" in rows else rows["starts"]
    rows["starts_eda"] = rows.starts_eda.astype("Int64")
    rows["P_adj"] = pd.Series(pd.NA, index=rows.index, dtype="Float64")
    for name in ("kickoff_time", "retrieved_at_utc"):
        rows[name] = pd.to_datetime(rows[name], utc=True, errors="raise")
    mandatory = MATCH_KEY + ["GW", "kickoff_time", "P_off", "minutes", "name", "position",
                             "team", "source_file", "retrieved_at_utc", "was_home"]
    if rows.empty or rows[mandatory].isna().any().any() or rows.minutes.lt(0).any():
        raise ValueError("Incomplete current history, missing provenance or negative minutes")
    return rows.reset_index(drop=True)


def normalize_snapshot(raw):
    for name, columns in {
        "players": ["fpl_player_id", "fpl_team_id", "now_cost", "chance_of_playing_this_round",
                    "chance_of_playing_next_round"],
        "fixtures": ["fpl_fixture_id", "event", "home_fpl_team_id", "away_fpl_team_id",
                     "team_h_score", "team_a_score"],
        "teams": ["fpl_team_id"], "events": ["id"],
    }.items():
        raw[name][columns] = raw[name][columns].astype("Int64")
    players, events, fixtures, teams = (raw[name] for name in SNAPSHOT_NAMES)
    players["name"] = players.first_name.str.cat(players.second_name, sep=" ").str.strip()
    for frame, keys in ((players, PLAYER_KEY), (teams, CLUB_KEY), (fixtures, FIXTURE_KEY),
                        (events, ["season", "id"])):
        require_keys(frame, keys)
        if not frame.season.eq(SEASON).all():
            raise ValueError("Unexpected season in canonical tables")
    references = fixtures[["season", "home_fpl_team_id", "away_fpl_team_id"]]
    require_keys(references, list(references), "season schedule pairs")
    invalid_players = players.loc[
        ~players.position.isin(["GK", "DEF", "MID", "FWD"])
        | ~players.fpl_team_id.isin(teams.fpl_team_id), "fpl_player_id",
    ]
    team_columns = ["home_fpl_team_id", "away_fpl_team_id"]
    invalid_fixtures = fixtures.loc[
        ~fixtures[team_columns].isin(teams.fpl_team_id.to_numpy()).all(axis=1)
        | fixtures.home_fpl_team_id.eq(fixtures.away_fpl_team_id)
        | (fixtures.event.notna() & ~fixtures.event.isin(events.id)), "fpl_fixture_id",
    ]
    if (players.empty or len(teams) != 20 or len(fixtures) != len(teams) * (len(teams) - 1)
            or not invalid_players.empty or not invalid_fixtures.empty):
        raise ValueError(f"Invalid snapshot with {len(players)} players, {len(teams)} teams, "
                         f"{len(fixtures)} fixtures; invalid player IDs {invalid_players.tolist()}; "
                         f"invalid fixture IDs {invalid_fixtures.tolist()}")
    if (players[["can_select", "can_transact", "removed", "web_name"]].isna().any().any()
            or fixtures.finished.isna().any() or events.deadline_time.isna().any()):
        raise ValueError("Missing selection eligibility, fixture finality or deadlines")
    invalid_market = players.loc[players.now_cost.isna() | players.now_cost.le(0), "fpl_player_id"]
    if not invalid_market.empty:
        raise ValueError(f"Missing or invalid market price for player IDs {invalid_market.tolist()}")
    return raw


def history_fixture_scope(fixtures, target, origin, settled_events=None):
    prior = fixtures.loc[fixtures.event.lt(target)]
    ready = prior.finished & (prior.kickoff_time + pd.Timedelta(hours=24)).lt(origin)
    if settled_events is not None:
        checked = settled_events.loc[
            settled_events.finished & settled_events.data_checked & settled_events.released, "id",
        ]
        ready &= prior.event.isin(checked)
    return prior, ready


def history_at_origin(tables, history, source, options, audit):
    fixtures, events = tables["fixtures"], tables["events"]
    origin = timestamp(source["origin_utc"])
    next_games = events.loc[events.deadline_time.gt(origin)].sort_values("deadline_time")
    target = options.gameweek
    deadline = events.loc[events.id.eq(target), "deadline_time"].item()
    audit.require("D", "target timing",
                  not next_games.empty and next_games.id.iloc[0] == target and origin < deadline
                  and (not options.checks_current_deadline or timestamp(utc_now()) < deadline),
                  f"GW{target} is the next deadline after capture",
                  {"origin": origin, "deadline": deadline}, "Target deadline unavailable or passed")
    reference_valid = all(timestamp(source[k]) <= origin for k in (
        "roster_captured_at_utc", "schedule_captured_at_utc",
    ))
    audit.require("D", "reference captures", reference_valid, f"at or before {origin}",
                  [source["roster_captured_at_utc"], source["schedule_captured_at_utc"]],
                  "Roster/schedule capture later than the origin")
    delay = pd.Timedelta(hours=24)
    settled_events = events if source["history"].get("scope") == "settled" else None
    prior, ready = history_fixture_scope(fixtures, target, origin, settled_events)
    eligible_fixtures = prior.loc[ready]
    scoped = history.merge(eligible_fixtures[FIXTURE_KEY], on=FIXTURE_KEY, validate="many_to_one")
    late = scoped.retrieved_at_utc.gt(origin)
    audit.require("D", "historical source times", options.replay or not late.any(),
                  "No source substitutions from after the origin",
                  {"later_rows": int(late.sum()), "latest_retrieved_at_utc": scoped.retrieved_at_utc.max(),
                   "publication_proxy": options.replay},
                  "History includes later-collected observations; use dated sources or explicit replay")
    review = validate_fpl_relations(scoped, eligible_fixtures, tables["teams"])
    expected_sides = set(eligible_fixtures.fpl_fixture_id)
    sizes = scoped.groupby("fpl_fixture_id").fpl_team_id.nunique()
    missing = sorted(expected_sides - set(sizes.index[sizes.eq(2)]))
    contradictory = scoped.loc[~scoped.fixture_finished.eq(True).fillna(False), MATCH_KEY]
    audit.require("D", "eligible fixture history", not missing and review.empty and contradictory.empty,
                  "Both clubs and matching historical fixture context for every eligible result",
                  {"missing_fixture_ids": missing, "context_differences": review.head(25).to_dict("records"),
                   "unfinished_history_keys": contradictory.head(25).to_dict("records"),
                   "rows": len(scoped), "fixtures": len(eligible_fixtures),
                   "latest_kickoff_utc": eligible_fixtures.kickoff_time.max(),
                   "latest_delayed_result_utc": (eligible_fixtures.kickoff_time + delay).max()},
                  "History is incomplete or disagrees with the dated fixture references", 2)
    settled = set(events.loc[events.finished & events.data_checked & events.released, "id"])
    outstanding = set(prior.loc[~ready, "event"])
    watermark = 0
    for week in range(1, target):
        if week not in settled or week in outstanding:
            break
        watermark = week
    required = options.require_history_through
    audit.require("D", "settled history watermark", watermark >= (required or 0),
                  required, watermark, "Required event is unsettled, incomplete or inside the 24-hour delay", 2)
    return scoped, eligible_fixtures, origin, deadline, watermark
