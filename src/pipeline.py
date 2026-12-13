"""Coordinate local FPL runs and independently verify saved recommendations."""

from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
import math
from pathlib import Path
import sys
from uuid import uuid4

import numpy as np
import pandas as pd

from .data_preparation import MATCH_KEY, require_keys
from .fpl_final_pipeline import FEATURE_FIELDS, file_digest
from .fpl_manager import POINT_TOLERANCE, solve_origin
from .fpl_rolling_forecasts import FINAL_WEEK, HORIZON, _horizon_fixtures, _sides
from .pipeline_checks import (
    MODEL_SHA256, MODEL_VERSION, PipelineError, Validation, model_preflight, validate_selection,
    writable_destination,
)
from .pipeline_features import (
    aggregate_horizon, features_at_origin, forecast_origin, make_origin, validate_aggregation,
)
from .pipeline_inputs import (
    SEASON, acquire, history_at_origin, history_fixture_scope, normalize_matches, normalize_snapshot,
    source_preflight, timestamp,
)
from .pipeline_store import (
    StateRecord, apply_state, current_state_file, parse_state, read_json, safe_name, stage_history,
    state_record, utc_now, write_json,
)


@dataclass(frozen=True)
class Options:
    root: Path
    runtime_dir: Path
    model_dir: Path
    raw_history_batch: Path
    mode: str
    season: str
    gameweek: int
    horizon: int
    selection: str
    policy: str
    snapshot: Path
    history: Path
    state: Path | None
    manager_id: str | None
    require_history_through: int | None
    preview: bool
    replay: bool
    dry_run: bool
    allow_incumbent: bool
    solver_time_limit: float
    capture_id: str | None = None
    manager_backend: str = "file"
    banked_free_transfers: bool = False

    @property
    def checks_current_deadline(self):
        return self.mode in {"live", "postgres"} and not self.replay

    def record(self):
        return {name: value for name, value in vars(self).items() if name != "root"}


def options_for(root, args, defaults):
    def choose(key):
        value = getattr(args, key)
        return defaults[key] if value is None else value

    mode, season, week, selection = args.mode, choose("season"), choose("gameweek"), choose("selection")
    required = args.require_history_through
    if required is None and mode in {"live", "postgres"} and not (args.preview or args.replay):
        required = week - 1
    state = root / args.state if args.state else None
    if args.manager_backend == "file" and selection == "manage" and state is None and args.manager_id:
        state = current_state_file(root / defaults["runtime_dir"], args.manager_id, season)
    return Options(
        root=root, runtime_dir=root / defaults["runtime_dir"], model_dir=root / defaults["model_dir"],
        raw_history_batch=root / defaults["raw_history_batch"], mode=mode, season=season, gameweek=week,
        horizon=choose("horizon"), selection=selection, policy=choose("policy"),
        snapshot=root / choose("snapshot"), history=root / choose("history"), state=state,
        manager_id=args.manager_id, require_history_through=required, preview=args.preview,
        replay=args.replay, dry_run=args.dry_run, allow_incumbent=args.allow_incumbent,
        solver_time_limit=choose("solver_time_limit"), capture_id=args.capture_id,
        manager_backend=args.manager_backend, banked_free_transfers=args.banked_free_transfers,
    )


def preflight(options, args, audit):
    from .squad_selection import VARIANTS

    week = options.gameweek
    stage = "A"
    audit.require(stage, "run scope",
                  options.season == SEASON and 2 <= week <= FINAL_WEEK and options.horizon == HORIZON
                  and options.selection in {"fresh", "manage"} and options.mode in {"offline", "live", "postgres"}
                  and (not options.banked_free_transfers or options.selection == "manage")
                  and options.policy in VARIANTS and math.isfinite(options.solver_time_limit)
                  and options.solver_time_limit > 0,
                  {"season": SEASON, "target_week_min": 2, "target_week_max": FINAL_WEEK, "horizon": HORIZON},
                  options.record(), "Unsupported season, gameweek, horizon, selection or solver setting", 2)
    required = options.require_history_through
    archive_flags = args.snapshot is not None or args.history is not None
    valid = ((required is None or 0 <= required < week)
             and (not options.capture_id or not archive_flags)
             and (options.mode == "offline" or not archive_flags)
             and (options.mode != "live" or (not options.capture_id and not options.replay))
             and (not options.checks_current_deadline or options.preview or required == week - 1))
    audit.require(stage, "source mode and watermark", valid,
                  "Final runs require settled prior weeks; select one input source",
                  {"required_history": required, "mode": options.mode, "preview": options.preview,
                   "replay": options.replay}, "Conflicting mode, inputs or history watermark", 2)
    if options.manager_id is not None:
        try:
            safe_name(options.manager_id)
        except ValueError as error:
            raise PipelineError(stage, str(error), 2) from error
    postgres_manager = options.manager_backend == "postgres"
    valid_manager = (options.selection == "manage" and options.manager_id is not None and options.state is None
                     if postgres_manager else (options.selection == "manage") == (options.state is not None))
    audit.require(stage, "manager inputs", valid_manager,
                  "PostgreSQL requires manage mode and a manager ID. File mode uses a saved state.",
                  {"selection": options.selection, "backend": options.manager_backend, "state": options.state},
                  "Selection mode and manager-state input disagree", 2)
    writable_destination(options.runtime_dir / "runs")
    state, state_digest = None, None
    try:
        source_preflight(options)
        if postgres_manager:
            from .postgres_manager_store import load_state

            state = load_state(options.manager_id, options.season, week)
        elif options.state is not None:
            state_bytes = options.state.read_bytes()
            state = parse_state(json.loads(state_bytes), options.manager_id, options.season, week)
            state_digest = sha256(state_bytes).hexdigest()
    except (OSError, ValueError, KeyError, TypeError) as error:
        audit.require(stage, "required sources", False, "Available and verified source files",
                      str(error), "Source preflight failed", 2)
    audit.require(stage, "required sources", True, "Available and verified source files",
                  {"mode": options.mode, "snapshot": options.snapshot if options.mode == "offline" else None,
                   "history": options.history if options.mode == "offline" else None,
                   "state": options.state}, "")
    model, encoder, identity = model_preflight(options.root, options.model_dir, args.runtime, audit)
    return model, encoder, identity, state, state_digest


def describe_decision(decision, week):
    rows = decision.lineup.loc[decision.lineup.GW.eq(week)]
    xi = rows.loc[rows.is_starter]
    bench = rows.loc[~rows.is_starter]
    ordered = bench.loc[bench.position.ne("GK")].sort_values("bench_order").fpl_player_id.tolist()
    ordered += bench.loc[bench.position.eq("GK"), "fpl_player_id"].tolist()
    return {
        "expected_GW_points": decision.current_points,
        "expected_horizon_points": decision.expected_points,
        "bank_tenths": decision.state.bank,
        "bought_tenths": decision.bought,
        "sold_tenths": decision.sold,
        "transfers_in": list(decision.incoming),
        "transfers_out": list(decision.outgoing),
        "transfer_count": len(decision.incoming) if len(decision.incoming) != 15 else 0,
        "transfer_hits": decision.hits,
        "free_transfers_next": decision.state.free_transfers,
        "squad": rows[["fpl_player_id", "web_name", "fpl_team_id", "position", "price_tenths",
                       "purchase_price_tenths"]].to_dict("records"),
        "starting_XI": xi.fpl_player_id.tolist(),
        "captain": xi.loc[xi.is_captain, "fpl_player_id"].item(),
        "vice": xi.loc[xi.is_vice_captain, "fpl_player_id"].item(),
        "bench": ordered,
    }


def solver_optimal(stages):
    return bool(stages and stages[-1]["stage"] == "spend" and all(s["status"] == 0 for s in stages))


def select(options, origin, forecast, state, audit):
    before = state.holdings if state else None
    solver_input = (origin.roster, forecast, "expected_points", origin.week, options.policy, before)
    held, hold_stages = None, []
    if before is not None:
        held, hold_stages = solve_origin(*solver_input, hold_only=True, time_limit=options.solver_time_limit)
        audit.require("G", "hold solve", held is not None and all(s["status"] in {0, 1} for s in hold_stages),
                      "Feasible hold alternative", hold_stages, "No acceptable hold alternative", 4)
    chosen, stages = solve_origin(*solver_input, time_limit=options.solver_time_limit,
                                  banked_free_transfers=options.banked_free_transfers)
    audit.require("G", "policy solve", chosen is not None and all(s["status"] in {0, 1} for s in stages),
                  "Feasible policy selection", stages, "No acceptable selection for the candidate pool", 4)
    if held is not None and chosen.expected_points + POINT_TOLERANCE < held.expected_points:
        if solver_optimal(stages):
            raise PipelineError("G", "Policy solver claimed optimality below the feasible hold", 4)
        chosen = held
    solved = solver_optimal(stages) and (held is None or solver_optimal(hold_stages))
    result = {
        "horizon_GWs": list(origin.weeks), "target_GW": origin.week, "policy": options.policy,
        "banked_free_transfers": options.banked_free_transfers,
        "solver_status": "optimal" if solved else "feasible incumbent",
        "solver_gap": stages[0]["gap"], "solver_bound": stages[0]["bound"],
        "solver_stages": stages, "hold_solver_stages": hold_stages,
        "action": "initial squad" if before is None else ("transfer" if chosen.incoming else "hold"),
        **describe_decision(chosen, origin.week),
    }
    validate_selection(audit, chosen.lineup, origin.roster, forecast, before, chosen.state, result,
                       banked_free_transfers=options.banked_free_transfers)
    if held is not None:
        alternative = {**describe_decision(held, origin.week), "policy": options.policy,
                       "target_GW": origin.week, "horizon_GWs": list(origin.weeks)}
        validate_selection(audit, held.lineup, origin.roster, forecast, before,
                           held.state, alternative, hold=True)
        result["hold_alternative"] = alternative
        result["expected_horizon_gain_over_hold"] = chosen.expected_points - held.expected_points
    proposed = StateRecord(
        state.manager_id if state else options.manager_id or "local", options.season,
        state.state_version + 1 if state else 1, origin.week + 1,
        tuple((int(player), int(price)) for player, price in chosen.state.purchases),
        int(chosen.state.bank), int(chosen.state.free_transfers),
    )
    return result, proposed, chosen.lineup, held.lineup if held else None


def output_hashes(run_dir):
    return {
        str(path.relative_to(run_dir)): file_digest(path) for path in sorted(run_dir.rglob("*"))
        if path.is_file() and path.name != "run_manifest.json"
    }


def run_pipeline(options, args):
    started = datetime.now(timezone.utc)
    run_id = f"{started:%Y%m%dT%H%M%S%fZ}_{uuid4().hex[:8]}"
    run_dir = options.runtime_dir / "runs" / run_id
    run_dir.mkdir(parents=True)
    log_path = run_dir / "run.log"
    audit = Validation()
    stage, code, error, result = "A", 0, None, None
    manifest = {
        "schema_version": 1, "run_id": run_id, "mode": options.mode,
        "started_at_utc": started, "python_executable": sys.executable,
        "dependency_versions": args.runtime, "configuration": options.record(),
    }
    input_dir = run_dir / "inputs"
    try:
        with log_path.open("w", buffering=1) as log:
            log.write(f"{started.isoformat()} {run_id} {sys.executable} {args.runtime}\n")
            model, encoder, identity, state, state_digest = preflight(options, args, audit)
            manifest.update(identity)
            stage = "B"
            log.write("B Acquiring roster, fixtures and player histories\n")
            raw, history, source = acquire(options, run_id)
            manifest["source"] = source
            write_json(input_dir / "source_manifest.json", source)
            stage = "C"
            log.write("C Normalizing dated inputs\n")
            tables = normalize_snapshot(raw)
            rows = normalize_matches(history)
            if state:
                write_json(input_dir / "manager_state_before.json", state.serialize())
                if state_digest:
                    manifest["original_state_sha256"] = state_digest
            audit.require("C", "normalized native keys", True, "Unique canonical keys",
                          {**{name: len(table) for name, table in tables.items()},
                           "player_matches": len(rows)}, "")
            if state:
                missing = sorted(set(dict(state.purchases)) - set(tables["players"].fpl_player_id))
                audit.require("C", "owned market metadata", not missing, [],
                              missing, "Owned player IDs missing from the dated market", 2)
            settled_only = source["history"].get("scope") == "settled"
            history_store = "settled_history" if settled_only else "history"
            history_dir = options.runtime_dir / history_store / options.season
            captured = timestamp(source["origin_utc"])
            events = tables["events"] if settled_only else None
            prior, ready = history_fixture_scope(tables["fixtures"], options.gameweek, captured, events)
            with stage_history(history_dir, rows, source, run_id, prior.loc[ready], captured) as (omitted, revisions):
                source["history_store"] = revisions
                continuing = omitted.fpl_player_id.isin(tables["players"].fpl_player_id)
                missing = omitted.loc[continuing, MATCH_KEY]
                audit.require("C", "continuing player history coverage", missing.empty,
                              "All previously observed eligible player-fixture keys",
                              {"missing_count": len(missing), "missing_keys": missing.head(25).to_dict("records"),
                               "retained_departed_rows": int((~continuing).sum())},
                              "Incoming history omits a known observation for a continuing player", 2)
                combined = pd.concat([rows, omitted], ignore_index=True) if not omitted.empty else rows
                stage = "D"
                log.write("D Validating the origin, publication timing and settled history\n")
                eligible, fixtures, origin_time, deadline, watermark = history_at_origin(
                    tables, combined, source, options, audit,
                )
            source["history_through_GW"] = watermark
            source["history_rows_used"] = len(eligible)
            source["history_fixtures_used"] = len(fixtures)
            tables.update(
                player_matches=combined,
                snapshot_metadata=pd.DataFrame([{"run_id": run_id, "season": options.season, **source}]),
                manager_state=state.serialize() if state else None,
            )
            write_json(input_dir / "source_manifest.json", source)
            pd.to_pickle(tables, input_dir / "runtime_tables.pkl")
            manifest["runtime_input_sha256"] = {
                str(path.relative_to(run_dir)): file_digest(path) for path in sorted(input_dir.iterdir())
            }
            origin = make_origin(tables, source, options.gameweek, origin_time, deadline)
            stage = "E"
            log.write("E Building the ordered, fixed-origin predictors\n")
            keys, matrix, history_audit, team_audit, sides = features_at_origin(
                origin, eligible, fixtures, encoder, audit,
            )
            feature_dir = run_dir / "features"
            feature_dir.mkdir()
            matrix.to_pickle(feature_dir / "predictors_v4.pkl")
            keys.to_csv(feature_dir / "player_fixture_keys.csv", index=False)
            history_audit.to_csv(feature_dir / "history_audit.csv", index=False)
            team_audit.to_csv(feature_dir / "team_history_audit.csv", index=False)
            stage = "F"
            log.write("F Scoring fixtures and aggregating gameweeks\n")
            fixture, forecast = forecast_origin(origin, keys, matrix, sides, model, audit)
            forecast_dir = run_dir / "forecasts"
            forecast_dir.mkdir()
            fixture.to_csv(forecast_dir / "fixture_forecasts.csv", index=False)
            forecast.to_csv(forecast_dir / "gameweek_forecasts.csv", index=False)
            forecast.to_csv(feature_dir / "coverage_audit.csv", index=False)
            validate_aggregation(audit, fixture, forecast, origin.roster, _horizon_fixtures(origin),
                                 list(origin.weeks))
            stage = "G"
            log.write("G Solving and validating selection and funding\n")
            result, proposed, lineup, hold_lineup = select(options, origin, forecast, state, audit)
            stage = "H"
            if options.checks_current_deadline and timestamp(utc_now()) >= deadline:
                raise PipelineError(stage, "The target deadline passed before export")
            incumbent_preview = result["solver_status"] != "optimal" and not options.allow_incumbent
            recommendation_type = (
                "early_preview" if options.preview or incumbent_preview
                else "offline_reproduction" if options.mode == "offline" or options.replay
                else "final_pre_deadline"
            )
            result.update(
                schema_version=1, run_id=run_id, model_version=MODEL_VERSION, model_sha256=MODEL_SHA256,
                season=options.season, selection_mode=options.selection, mode=options.mode,
                manager_id=proposed.manager_id, origin_utc=origin_time, deadline_utc=deadline,
                history_through_GW=watermark, recommendation_type=recommendation_type,
                generated_at_utc=utc_now(), source_batch=source["snapshot"],
                roster_captured_at_utc=source["roster_captured_at_utc"],
                schedule_captured_at_utc=source["schedule_captured_at_utc"],
                history_source={k: v for k, v in source["history"].items() if k != "responses"},
                retrospective_publication_assumption=source["retrospective_publication_assumption"],
                prior_state_version=state.state_version if state else 0,
                proposed_state_version=proposed.state_version,
            )
            selection_dir = run_dir / "selection"
            selection_dir.mkdir()
            lineup.to_csv(selection_dir / "horizon_lineups.csv", index=False)
            lineup.loc[lineup.GW.eq(options.gameweek)].to_csv(selection_dir / "squad.csv", index=False)
            if hold_lineup is not None:
                hold_lineup.to_csv(selection_dir / "hold_lineups.csv", index=False)
            write_json(selection_dir / "proposed_manager_state.json", proposed.serialize())
            write_json(run_dir / "recommendation.json", result)
            manifest.update(
                origin_utc=origin_time, deadline_utc=deadline, history_through_GW=watermark,
                manager_state_before_version=state.state_version if state else None,
                manager_state_proposed_version=proposed.state_version,
                recommendation_type=recommendation_type,
            )
            log.write(f"H Saved validated {recommendation_type} artifacts\n")
    except PipelineError as exc:
        stage, code, error = exc.stage, exc.code, str(exc)
    except (ValueError, KeyError, TypeError, IndexError, AssertionError) as exc:
        code = 2 if stage in {"B", "C"} else 4 if stage == "G" else 3
        error = f"{type(exc).__name__}: {exc}"
    except OSError as exc:
        code = 2 if stage in {"A", "B"} and isinstance(exc, FileNotFoundError) else 5
        error = str(exc)
    except Exception as exc:
        code, error = 5, f"{type(exc).__name__}: {exc}"

    if error is not None:
        with log_path.open("a") as log:
            log.write(f"{stage} FAILED ({code}) {error}\n")
        if not audit.checks or audit.checks[-1]["passed"]:
            audit.checks.append({"stage": stage, "name": "stage completion", "passed": False,
                                 "expected": "Stage completes", "observed": error, "reason": error})
    write_json(run_dir / "validation.json", {"schema_version": 1, "checks": audit.checks})
    manifest.update(
        status="failed" if error else "completed", exit_code=code, ended_at_utc=utc_now(),
        failed_stage=stage if error else None, error=error, output_sha256=output_hashes(run_dir),
    )
    write_json(run_dir / "run_manifest.json", manifest)
    if error:
        print(f"{stage}: {error}\nRun evidence: {run_dir}", file=sys.stderr)
    else:
        print_summary(result, run_dir)
    return code


def print_summary(result, run_dir):
    names = {player["fpl_player_id"]: player["web_name"] for player in result["squad"]}
    print(f"GW{result['target_GW']} {result['recommendation_type'].replace('_', ' ')}")
    label = "" if result["recommendation_type"] == "final_pre_deadline" else " (preview evidence)"
    print(f"History through GW{result['history_through_GW']}{label}")
    print(f"Roster {result['roster_captured_at_utc']} | schedule {result['schedule_captured_at_utc']}")
    print(f"Origin {result['origin_utc']} | deadline {result['deadline_utc']}")
    print(f"History source {result['history_source']['path']}")
    print("XI  " + ", ".join(names[p] for p in result["starting_XI"]))
    print(f"Captain {names[result['captain']]} | vice {names[result['vice']]}")
    print("Bench  " + ", ".join(names[p] for p in result["bench"]) + " (reserve GK last)")
    print(f"Bank £{result['bank_tenths'] / 10:.1f}m | solver {result['solver_status']}")
    print(f"Expected points {result['expected_GW_points']:.2f} this GW and "
          f"{result['expected_horizon_points']:.2f} across the horizon")
    if "hold_alternative" in result:
        print(f"Expected horizon gain over hold {result['expected_horizon_gain_over_hold']:+.2f}")
    print(f"Output  {run_dir}")


REQUIRED_ARTIFACTS = {
    "inputs/runtime_tables.pkl", "inputs/source_manifest.json", "features/predictors_v4.pkl",
    "features/player_fixture_keys.csv", "features/history_audit.csv", "features/team_history_audit.csv",
    "features/coverage_audit.csv", "forecasts/fixture_forecasts.csv",
    "forecasts/gameweek_forecasts.csv", "selection/horizon_lineups.csv", "selection/squad.csv",
    "selection/proposed_manager_state.json", "recommendation.json", "validation.json", "run.log",
}


def verify_run(run_dir):
    """Check completed evidence, then recompute schedule, lineup and funding constraints."""
    stage = "Verify"
    audit = Validation()
    manifest = read_json(run_dir / "run_manifest.json")
    audit.require(stage, "completion receipt",
                  manifest.get("schema_version") == 1 and manifest.get("status") == "completed"
                  and manifest.get("exit_code") == 0 and manifest.get("run_id") == run_dir.name,
                  "Completed run with exit code 0", manifest.get("status"), "Run is not completed", 2)
    recommended = read_json(run_dir / "recommendation.json")
    required = REQUIRED_ARTIFACTS
    if recommended["selection_mode"] == "manage":
        required = required | {"inputs/manager_state_before.json", "selection/hold_lineups.csv"}
    hashes = manifest["output_sha256"]
    audit.require(stage, "artifact hashes",
                  required.issubset(hashes) and hashes == output_hashes(run_dir)
                  and manifest["runtime_input_sha256"] == {
                      name: digest for name, digest in hashes.items() if name.startswith("inputs/")
                  },
                  sorted(required), sorted(hashes), "Missing or modified run evidence")
    audit.require(stage, "run/model identity",
                  recommended["run_id"] == manifest["run_id"]
                  and recommended["model_sha256"] == manifest["model_sha256"] == MODEL_SHA256
                  and recommended["model_version"] == manifest["model_version"] == MODEL_VERSION,
                  MODEL_SHA256, recommended["model_sha256"], "Inconsistent frozen model or run identity")
    validations = read_json(run_dir / "validation.json")["checks"]
    audit.require(stage, "saved validation", bool(validations) and all(c["passed"] is True for c in validations),
                  "All recorded checks passed", len(validations), "Run validation recorded a failure")

    tables = pd.read_pickle(run_dir / "inputs/runtime_tables.pkl")
    source = read_json(run_dir / "inputs/source_manifest.json")
    cfg = manifest["configuration"]
    options = Options(root=run_dir, **{**cfg, "gameweek": recommended["target_GW"]})
    # Verify the historical timing of a saved live run even after its deadline.
    options_as_of = Options(**{**vars(options), "mode": "offline"})
    eligible, results, stamp, deadline, watermark = history_at_origin(
        tables, tables["player_matches"], source, options_as_of, audit,
    )
    origin = make_origin(tables, source, options.gameweek, stamp, deadline)
    policy_stages = recommended["solver_stages"]
    hold_stages = recommended["hold_solver_stages"]
    is_optimal = solver_optimal(policy_stages) and (not hold_stages or solver_optimal(hold_stages))
    incumbent = not is_optimal and not options.allow_incumbent
    expected_type = (
        "early_preview" if options.preview or incumbent
        else "offline_reproduction" if options.mode == "offline" or options.replay
        else "final_pre_deadline"
    )
    claimed_final = expected_type == "final_pre_deadline"
    audit.require(stage, "solver receipt",
                  bool(policy_stages) and all(item["status"] in {0, 1} for item in policy_stages + hold_stages)
                  and bool(hold_stages) == (options.selection == "manage")
                  and recommended["solver_status"] == ("optimal" if is_optimal else "feasible incumbent")
                  and recommended["solver_gap"] == policy_stages[0]["gap"]
                  and recommended["solver_bound"] == policy_stages[0]["bound"],
                  "Solver status, stages, gap and bound agree",
                  recommended["solver_status"], "Inconsistent solver termination evidence")
    audit.require(stage, "run scope and temporal receipt",
                  recommended["season"] == cfg["season"] == SEASON
                  and recommended["mode"] == cfg["mode"] == manifest["mode"]
                  and recommended["target_GW"] == cfg["gameweek"]
                  and recommended["selection_mode"] == cfg["selection"]
                  and recommended["policy"] == cfg["policy"]
                  and type(options.banked_free_transfers) is bool
                  and recommended.get("banked_free_transfers", False) is options.banked_free_transfers
                  and (not options.banked_free_transfers or options.selection == "manage")
                  and recommended["horizon_GWs"] == list(origin.weeks)
                  and recommended["recommendation_type"] == manifest["recommendation_type"] == expected_type
                  and recommended["retrospective_publication_assumption"]
                      == source["retrospective_publication_assumption"]
                  and timestamp(recommended["deadline_utc"]) == deadline
                  and timestamp(recommended["origin_utc"]) == stamp
                  and recommended["history_through_GW"] == watermark == manifest["history_through_GW"]
                  and source == manifest["source"] and recommended["source_batch"] == source["snapshot"]
                  and source["history_rows_used"] == len(eligible) and source["history_fixtures_used"] == len(results)
                  and (not claimed_final or (options.checks_current_deadline and watermark == origin.week - 1
                       and timestamp(recommended["generated_at_utc"]) < deadline)),
                  "Consistent scope, source identity, deadline and watermark",
                  {"GW": origin.week, "watermark": watermark, "type": recommended["recommendation_type"]},
                  "Recommendation disagrees with its saved sources")

    def csv(name):
        return pd.read_csv(run_dir / name, float_precision="round_trip")

    feature_keys = csv("features/player_fixture_keys.csv")
    fixture = csv("forecasts/fixture_forecasts.csv")
    forecast = csv("forecasts/gameweek_forecasts.csv")
    matrix = pd.read_pickle(run_dir / "features/predictors_v4.pkl")
    schedule = _horizon_fixtures(origin)
    sides = _sides(schedule)
    target_keys = [*MATCH_KEY, "GW", "fpl_team_id", "opponent_fpl_team_id", "position",
                   "was_home", "kickoff_time"]
    roster_ids = origin.roster[["season", "fpl_player_id", "fpl_team_id", "position"]]
    expected_keys = roster_ids.merge(sides.loc[sides.kickoff_time.notna()], on=["season", "fpl_team_id"])
    expected_keys = expected_keys.rename(columns={"event": "GW"})
    for frame in (feature_keys, fixture):
        require_keys(frame, MATCH_KEY, "saved fixture evidence")
        frame["kickoff_time"] = pd.to_datetime(frame.kickoff_time, utc=True)
    keyed = expected_keys[target_keys].merge(fixture[target_keys], how="outer", indicator=True)
    audit.require(stage, "fixture and feature identity",
                  len(matrix) == len(feature_keys) == len(fixture)
                  and list(matrix) == FEATURE_FIELDS and not np.isinf(matrix.to_numpy()).any()
                  and np.isfinite(fixture.expected_points).all()
                  and len(keyed) == len(fixture) and keyed._merge.eq("both").all()
                  and fixture[list(feature_keys)].equals(feature_keys)
                  and np.allclose(fixture.published_chance_pct, matrix.fpl_chance_of_playing,
                                  rtol=0, atol=0, equal_nan=True),
                  {"fixture_rows": len(expected_keys), "features": len(FEATURE_FIELDS)},
                  {"fixture_rows": len(fixture), "feature_rows": len(matrix)},
                  "Feature or forecast rows differ from native schedule keys")
    recalculated = aggregate_horizon(origin, fixture, sides, audit)
    pd.testing.assert_frame_equal(
        recalculated.sort_values(["GW", "fpl_player_id"]).reset_index(drop=True),
        forecast.sort_values(["GW", "fpl_player_id"]).reset_index(drop=True),
        check_dtype=False, atol=1e-8, rtol=0,
    )
    validate_aggregation(audit, fixture, forecast, origin.roster, schedule, list(origin.weeks))

    state_dir = run_dir / "selection"
    proposed = state_record(read_json(state_dir / "proposed_manager_state.json"))
    before = None
    if recommended["selection_mode"] == "manage":
        before = state_record(read_json(run_dir / "inputs/manager_state_before.json"))
    prior_version = before.state_version if before else 0
    audit.require(stage, "manager version transition",
                  proposed.manager_id == recommended["manager_id"] and proposed.season == recommended["season"]
                  and proposed.next_GW == origin.week + 1
                  and proposed.state_version == recommended["proposed_state_version"] == prior_version + 1
                  and manifest["manager_state_proposed_version"] == proposed.state_version
                  and recommended["prior_state_version"] == prior_version
                  and (before is None or (before.manager_id == proposed.manager_id
                       and before.season == proposed.season and before.next_GW == origin.week))
                  and (before.serialize() if before else None) == tables["manager_state"],
                  {"before": prior_version, "proposed": prior_version + 1},
                  recommended["proposed_state_version"], "Inconsistent manager-state records")
    lineups = csv("selection/horizon_lineups.csv")
    squad = csv("selection/squad.csv")
    pd.testing.assert_frame_equal(squad, lineups.loc[lineups.GW.eq(origin.week)].reset_index(drop=True))
    cols = ["fpl_player_id", "web_name", "fpl_team_id", "position", "price_tenths", "purchase_price_tenths"]
    audit.require(stage, "published squad", squad[cols].to_dict("records") == recommended["squad"],
                  squad.fpl_player_id.tolist(), [p["fpl_player_id"] for p in recommended["squad"]],
                  "Published squad differs from its CSV")
    validate_selection(audit, lineups, origin.roster, forecast, before.holdings if before else None,
                       proposed.holdings, recommended, banked_free_transfers=options.banked_free_transfers)
    if before:
        from .fpl_manager import ManagerState

        hold = recommended["hold_alternative"]
        hold_lineups = csv("selection/hold_lineups.csv")
        hold_state = ManagerState(before.purchases, hold["bank_tenths"], hold["free_transfers_next"])
        validate_selection(audit, hold_lineups, origin.roster, forecast, before.holdings,
                           hold_state, hold, hold=True)
        gain = recommended["expected_horizon_points"] - hold["expected_horizon_points"]
        audit.require(stage, "hold comparison", gain >= -POINT_TOLERANCE and math.isclose(
            gain, recommended["expected_horizon_gain_over_hold"], rel_tol=0, abs_tol=1e-7,
        ), gain, recommended["expected_horizon_gain_over_hold"], "Incorrect hold comparison")
    return manifest, recommended, before, proposed


def dispatch(root, args):
    try:
        if args.command != "verify":
            config = root / "config/pipeline.local.json"
            try:
                defaults = read_json(config)
            except (OSError, ValueError) as exc:
                raise PipelineError(args.command, f"Cannot read configuration {config}: {exc}", 2) from exc
        if args.command in {"check", "run"}:
            options = options_for(root, args, defaults)
            if args.command == "run":
                return run_pipeline(options, args)
            _, _, identity, state, _ = preflight(options, args, Validation())
            if options.mode == "postgres" or options.capture_id:
                raw, history, source = acquire(options, "check")
                normalized = normalize_snapshot(raw)
                _, _, _, _, watermark = history_at_origin(
                    normalized, normalize_matches(history), source, options, Validation(),
                )
                print(f"Capture {source['snapshot']['capture_id']} | settled history through GW{watermark}")
            print(f"Interpreter {sys.executable}")
            print(f"Dependencies {args.runtime}")
            print(f"{identity['model_version']} | 53 ordered features | {identity['model_sha256']}")
            if state:
                print(f"Manager {state.manager_id} | {options.manager_backend} state version {state.state_version}")
            print(f"Preflight passed for {options.mode} GW{options.gameweek} {options.selection}")
            return 0
        run_dir = (root / args.run_dir).resolve()
        manifest, recommendation, before, proposed = verify_run(run_dir)
        if args.command == "verify":
            print(f"Verified {manifest['run_id']} | GW{recommendation['target_GW']} | "
                  f"{recommendation['recommendation_type']}")
            return 0
        backend = manifest["configuration"].get("manager_backend", "file")
        if backend not in {"file", "postgres"}:
            raise ValueError("Verified recommendation names an unsupported manager backend")
        if args.manager_backend is not None and args.manager_backend != backend:
            raise ValueError(f"Recommendation uses the {backend} manager backend")
        if backend == "postgres":
            from .postgres_manager_store import apply_recommendation

            if manifest["configuration"]["dry_run"]:
                raise ValueError("Run the final recommendation without --dry-run before applying it")
            source = read_json(run_dir / "inputs/source_manifest.json")
            applied = apply_recommendation(args, before, proposed, recommendation, source)
        else:
            applied = apply_state(
                root / defaults["runtime_dir"], before, proposed, run_id=manifest["run_id"],
                manager_id=args.manager_id, expected=args.expected_state_version, target=args.gameweek,
                decision_id=args.decision_id,
            )
        print(f"{'Applied' if applied else 'Already applied'} {args.decision_id} | "
              f"manager {args.manager_id} | state version {proposed.state_version}")
        return 0
    except FileNotFoundError as exc:
        raise PipelineError(args.command, str(exc), 2) from exc
    except (ValueError, KeyError, TypeError, AssertionError) as exc:
        code = 3 if args.command == "verify" else 2
        raise PipelineError(args.command, str(exc), code) from exc
