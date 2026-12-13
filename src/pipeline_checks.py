"""Preflight and independent pipeline validation."""

from importlib import import_module, metadata
import json
import math
import os
from pathlib import Path
import sys


MODEL_VERSION = "fpl_availability_chance_v4"
MODEL_SHA256 = "1526532d24f656ecd321c2b3440cde84b204ac798724def708b0e12e51f8fa77"
STEM = "fpl_frozen_availability_chance_v4"
REFERENCE_FILES = {"bootstrap-static.json", "fixtures.json"}


class PipelineError(Exception):
    def __init__(self, stage, message, code=3):
        super().__init__(message)
        self.stage = stage
        self.code = code


class Validation:
    def __init__(self):
        self.checks = []

    def require(self, stage, name, passed, expected, observed, reason, code=3):
        self.checks.append({
            "stage": stage, "name": name, "passed": bool(passed),
            "expected": expected, "observed": observed,
            "reason": None if passed else reason,
        })
        if not passed:
            raise PipelineError(stage, f"{name}: {reason}; observed {observed}", code)


def dependency_versions(lock):
    from packaging.requirements import Requirement

    locked = {}
    for line in lock.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        requirement = Requirement(line)
        if requirement.marker and not requirement.marker.evaluate():
            continue
        specs = list(requirement.specifier)
        if len(specs) != 1 or specs[0].operator != "==" or "*" in specs[0].version:
            raise PipelineError("A", f"Runtime package {requirement.name} requires an exact pin", 2)
        locked[requirement.name] = specs[0].version
    actual = {"python": ".".join(map(str, sys.version_info[:3]))}
    if actual["python"] != "3.11.4":
        raise PipelineError("A", f"Python 3.11.4 required; found {actual['python']}", 2)
    for package, expected in locked.items():
        try:
            actual[package] = metadata.version(package)
        except metadata.PackageNotFoundError as error:
            raise PipelineError("A", f"Missing locked dependency {package}", 2) from error
        if actual[package] != expected:
            raise PipelineError("A", f"{package} must be {expected}; found {actual[package]}", 2)
    for module in ("numpy", "pandas", "scipy.optimize", "sklearn", "requests", "joblib", "xgboost"):
        try:
            import_module(module)
        except (ImportError, OSError, RuntimeError) as error:
            raise PipelineError("A", f"Cannot import {module}: {error}", 2) from error
    return actual


def worker_runtime(root):
    actual = dependency_versions(root / "requirements-runtime.lock")
    from psycopg import pq

    if pq.__impl__ != "binary":
        raise PipelineError("A", "Psycopg must use the binary implementation", 2)
    return actual


def snapshot_manifest(folder):
    from .fpl_final_pipeline import file_digest

    manifest = json.loads((folder / "manifest.json").read_text())
    if set(manifest["sha256"]) != REFERENCE_FILES:
        raise ValueError("Snapshot manifest must pin bootstrap-static.json and fixtures.json")
    for name, digest in manifest["sha256"].items():
        if file_digest(folder / name) != digest:
            raise ValueError(f"Invalid snapshot checksum: {name}")
    return manifest


def model_preflight(root, model_dir, runtime, audit):
    from .fpl_final_pipeline import FEATURE_FIELDS, file_digest
    from .fpl_rolling_forecasts import load_frozen_model

    weights = model_dir / f"{STEM}.json"
    manifest_path = model_dir / f"{STEM}_manifest.json"
    manifest = json.loads(manifest_path.read_text())
    digest = file_digest(weights)
    audit.require("A", "frozen weights", digest == MODEL_SHA256, MODEL_SHA256, digest,
                  "Weights differ from the registered release")
    contract = {
        "schema_version": MODEL_VERSION, "model": "status_chance", "rows_fit": 83513,
        "encoded_predictors": FEATURE_FIELDS, "position_categories": ["DEF", "FWD", "GK", "MID"],
    }
    audit.require("A", "manifest contract",
                  len(FEATURE_FIELDS) == 53 and all(manifest.get(k) == v for k, v in contract.items())
                  and all(runtime.get(k) == v for k, v in manifest["dependency_versions"].items()),
                  contract, {k: manifest.get(k) for k in contract}, "Unexpected frozen model contract")
    source_hashes = {name: digest for name, digest in manifest["input_sha256"].items()
                     if name.startswith("src/") and Path(name).suffix == ".py"}
    required = {
        "src/fpl_final_pipeline.py", "src/boosting_experiments.py", "src/boosting_features.py",
        "src/fpl_availability.py", "src/fpl_forecast_context.py", "src/team_analysis.py",
        "src/player_analysis.py", "src/model_preparation.py",
    }
    actual = {name: file_digest(root / name) for name in source_hashes}
    audit.require("A", "immutable feature code", required.issubset(actual) and actual == source_hashes,
                  source_hashes, actual, "A frozen feature source is missing or changed")
    model, encoder, _ = load_frozen_model(model_dir)
    pipeline_code = [
        "main.py", "src/pipeline.py", "src/pipeline_checks.py", "src/pipeline_inputs.py",
        "src/pipeline_features.py", "src/pipeline_store.py", "src/fpl_rolling_forecasts.py",
        "src/fpl_manager.py", "src/fpl_forecast_exports.py", "src/squad_selection.py",
        "src/collect_fpl.py", "src/data_preparation.py", "src/eda_preparation.py",
        "src/defensive_contributions.py",
    ]
    registration = {
        "model_version": MODEL_VERSION, "model_sha256": digest,
        "model_manifest_sha256": file_digest(manifest_path),
        "code_sha256": {**actual, **{name: file_digest(root / name) for name in pipeline_code}},
    }
    audit.require("A", "booster features", model.get_booster().feature_names == FEATURE_FIELDS,
                  FEATURE_FIELDS, model.get_booster().feature_names, "Unexpected feature order")
    return model, encoder, registration


def writable_destination(path):
    candidate = next(parent for parent in (path, *path.parents) if parent.exists())
    if not candidate.is_dir() or not os.access(candidate, os.W_OK | os.X_OK):
        raise PipelineError("A", f"Cannot write run artifacts under {path}", 5)


def validate_selection(audit, lineups, roster, forecast, before, proposed, recommendation, *,
                       hold=False, banked_free_transfers=False):
    """Verify exported lineups, forecasts and funding using the dated inputs."""
    import numpy as np

    from .fpl_manager import FORMATION, INITIAL_BUDGET, selling_price
    from .squad_selection import POSITION_COUNTS, VARIANTS

    check_name = "hold" if hold else "selected"
    lineup_gws = list(recommendation["horizon_GWs"])
    target = recommendation["target_GW"]
    market = roster.set_index("fpl_player_id")
    old = dict(before.purchases) if before else {}
    new = dict(proposed.purchases)
    picked = set(new)
    incoming, outgoing = sorted(picked - old.keys()), sorted(old.keys() - picked)
    bought = sum(int(market.at[p, "price_tenths"]) for p in incoming)
    sold = sum(selling_price(old[p], int(market.at[p, "price_tenths"])) for p in outgoing)
    bank = (before.bank if before else INITIAL_BUDGET) + sold - bought
    moves = len(incoming) if before else 0
    free = min(5, before.free_transfers - moves + 1) if before else 1
    expected_purchases = {
        p: old[p] if p in old else int(market.at[p, "price_tenths"]) for p in picked
    }
    funding = {
        "bank_tenths": bank, "bought_tenths": bought, "sold_tenths": sold, "transfers_in": incoming,
        "transfers_out": outgoing, "transfer_count": moves, "free_transfers_next": free,
        "transfer_hits": 0,
    }
    observed = {key: recommendation[key] for key in funding}
    limit = 0
    if before is not None and not hold:
        limit = before.free_transfers if banked_free_transfers else min(1, before.free_transfers)
    legal = (len(picked) == len(proposed.purchases) == 15 and bank >= 0
             and bank == proposed.bank and free == proposed.free_transfers
             and expected_purchases == new and bool(market.loc[incoming, "selection_allowed"].all())
             and (before is None or moves == len(outgoing) <= limit)
             and (not hold or (before is not None and moves == 0)))
    audit.require("G", f"{check_name} funding and transfers", legal and funding == observed,
                  funding, observed, "Illegal purchases, funding or transfer-state transition", 4)
    audit.require("G", f"{check_name} horizon", sorted(lineups.GW.unique()) == lineup_gws,
                  lineup_gws, sorted(lineups.GW.unique()), "Lineup weeks differ from horizon", 4)
    points = {}
    variant_cap = VARIANTS[recommendation["policy"]]
    weekly = forecast.set_index(["GW", "fpl_player_id"]).expected_points
    for week, rows in lineups.groupby("GW"):
        ids = rows.fpl_player_id.tolist()
        xi = rows.loc[rows.is_starter]
        captain = rows.loc[rows.is_captain, "fpl_player_id"].tolist()
        vice = rows.loc[rows.is_vice_captain, "fpl_player_id"].tolist()
        bench = rows.loc[~rows.is_starter]
        ordered_bench = bench.sort_values("bench_order").fpl_player_id.tolist()
        rank = lambda p: (-float(weekly.at[(week, p)]), int(p))
        outfield = sorted(bench.loc[bench.position.ne("GK"), "fpl_player_id"], key=rank)
        bench_gk = bench.loc[bench.position.eq("GK"), "fpl_player_id"].tolist()
        formation = xi.position.value_counts()
        refs = market.loc[ids].reset_index(drop=True)
        columns = ["position", "fpl_team_id", "price_tenths", "web_name"]
        forecast_values = [float(weekly.at[(week, p)]) for p in ids]
        legal = (len(ids) == 15 and set(ids) == picked
                 and rows.position.value_counts().to_dict() == POSITION_COUNTS
                 and rows.groupby("fpl_team_id").size().max() <= 3
                 and rows[columns].reset_index(drop=True).eq(refs[columns]).all().all()
                 and rows.purchase_price_tenths.tolist() == [new[p] for p in ids]
                 and len(xi) == 11
                 and all(lo <= formation.get(pos, 0) <= hi for pos, (lo, hi) in FORMATION.items())
                 and len(captain) == len(vice) == 1
                 and captain[0] != vice[0]
                 and captain[0] in set(xi.fpl_player_id)
                 and vice == sorted(set(xi.fpl_player_id) - set(captain), key=rank)[:1]
                 and sorted(bench.bench_order) == [0, 1, 2, 3]
                 and len(bench_gk) == 1 and ordered_bench == bench_gk + outfield
                 and xi.bench_order.eq(0).all()
                 and np.allclose(rows.expected_points, forecast_values, rtol=0, atol=1e-8))
        if variant_cap is not None:
            legal &= bool(xi.loc[xi.position.eq("DEF")].groupby("fpl_team_id").size().le(variant_cap).all())
        audit.require("G", f"{check_name} GW{week} lineup", legal, "legal lineup and dated inputs",
                      {"squad": ids, "xi": xi.fpl_player_id.tolist(), "captain": captain,
                       "vice": vice, "bench": ordered_bench}, "Lineup constraints violated", 4)
        weights = rows.is_starter.astype(int) + rows.is_captain.astype(int)
        weighted = np.array(forecast_values) * weights.to_numpy()
        audit.require("G", f"{check_name} GW{week} captain points",
                      np.allclose(rows.points_with_captain, weighted, rtol=0, atol=1e-8),
                      weighted.tolist(), rows.points_with_captain.tolist(), "Lineup scoring differs", 4)
        points[int(week)] = math.fsum(weighted)
        if week == target:
            published = [recommendation[key] for key in ("starting_XI", "captain", "vice", "bench")]
            calculated = [xi.fpl_player_id.tolist(), captain[0], vice[0],
                          outfield + bench_gk]
            audit.require("G", f"{check_name} recommendation lineup", published == calculated,
                          calculated, published, "Recommendation and lineup differ", 4)
    expected = [points[target], math.fsum(points.values())]
    observed = [recommendation["expected_GW_points"], recommendation["expected_horizon_points"]]
    audit.require("G", f"{check_name} objective", np.allclose(expected, observed, rtol=0, atol=1e-7),
                  expected, observed, "Published objective differs from keyed forecasts", 4)
