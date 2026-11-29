"""Constrained one-gameweek squad selection from dated player forecasts."""

import numpy as np
import pandas as pd
from scipy.optimize import Bounds, LinearConstraint, milp
from scipy.sparse import csr_matrix, vstack


POSITION_COUNTS = {"GK": 2, "DEF": 5, "MID": 5, "FWD": 3}
VARIANTS = {"max_expected": None, "defender_diversified": 2}


def prepare_candidates(frame):
    """Validate forecasts and record explicit selection exclusions without repricing."""
    rows = frame.sort_values("fpl_player_id").reset_index(drop=True).copy()
    required = ["season", "GW", "fpl_player_id", "fpl_team_id", "position",
                "price_tenths", "expected_points", "coverage"]
    if rows[required].isna().any().any() or rows.fpl_player_id.duplicated().any():
        raise ValueError("Candidate keys, forecasts and metadata must be complete and unique")
    if rows.season.nunique() != 1 or rows.GW.nunique() != 1:
        raise ValueError("Select one season and gameweek")
    if not rows.position.isin(POSITION_COUNTS).all():
        raise ValueError("Unknown FPL position")
    if not rows.coverage.isin(["complete", "verified_blank"]).all():
        raise ValueError("Incomplete forecast coverage")
    numeric = rows[["price_tenths", "expected_points"]].to_numpy(dtype=float)
    if not np.isfinite(numeric).all() or not rows.price_tenths.gt(0).all():
        raise ValueError("Prices must be positive and forecasts finite")
    if not rows.price_tenths.eq(np.floor(rows.price_tenths)).all():
        raise ValueError("Prices must be integer FPL tenths")
    status = rows.get("fpl_status", pd.Series(index=rows.index, dtype="string"))
    chance = rows.get("published_chance_pct", pd.Series(np.nan, index=rows.index))
    rows["exclusion_reason"] = np.select(
        [status.isin(["u", "n"]), chance.eq(0)],
        ["FPL unavailable/ineligible", "round-matched FPL chance is 0%"], default="",
    )
    rows["selection_allowed"] = rows.exclusion_reason.eq("")
    return rows


def validate_selection(selected, summary, budget, variant, tolerance=1e-5):
    """Recompute legality and objective independently from selected output rows."""
    xi = selected.loc[selected.is_starter]
    captain = selected.loc[selected.is_captain]
    assert len(selected) == 15 and selected.fpl_player_id.is_unique
    assert selected.selection_allowed.all() and selected.price_tenths.sum() <= budget
    assert selected.position.value_counts().to_dict() == POSITION_COUNTS
    assert selected.groupby("fpl_team_id").size().max() <= 3
    assert len(xi) == 11 and len(captain) == 1 and captain.is_starter.all()
    counts = xi.position.value_counts()
    assert counts.get("GK", 0) == 1 and 3 <= counts.get("DEF", 0) <= 5
    assert 2 <= counts.get("MID", 0) <= 5 and 1 <= counts.get("FWD", 0) <= 3
    assert selected.is_vice_captain.sum() == 1
    assert selected.loc[selected.is_vice_captain, "is_starter"].all()
    assert not (selected.is_captain & selected.is_vice_captain).any()
    bench = selected.loc[~selected.is_starter]
    assert len(bench) == 4 and bench.position.eq("GK").sum() == 1
    assert set(bench.loc[bench.position.ne("GK"), "bench_order"]) == {1, 2, 3}
    if VARIANTS[variant] is not None:
        assert xi.loc[xi.position.eq("DEF")].groupby("fpl_team_id").size().max() <= 2
    objective = xi.expected_points.sum() + captain.expected_points.sum()
    assert abs(objective - summary["expected_xi_captain_points"]) <= tolerance
    assert abs(bench.expected_points.sum() - summary["expected_bench_points"]) <= tolerance


def solve_squad(candidates, variant="max_expected", budget=1000, time_limit=60):
    """Solve XI/captain, bench and cost priorities using binary MILP decisions."""
    if variant not in VARIANTS:
        raise ValueError("Unknown selection variant")
    rows = candidates.reset_index(drop=True)
    n = len(rows)
    mu = rows.expected_points.to_numpy(dtype=float)
    prices = rows.price_tenths.to_numpy(dtype=float)
    constraints, lower, upper = [], [], []

    def add(parts, low, high):
        constraints.append(np.concatenate(parts))
        lower.append(low)
        upper.append(high)

    zeros, ones = np.zeros(n), np.ones(n)
    add([ones, zeros, zeros], 15, 15)
    add([prices, zeros, zeros], -np.inf, budget)
    add([zeros, ones, zeros], 11, 11)
    add([zeros, zeros, ones], 1, 1)
    for position, count in POSITION_COUNTS.items():
        mask = rows.position.eq(position).to_numpy(dtype=float)
        add([mask, zeros, zeros], count, count)
        limits = {"GK": (1, 1), "DEF": (3, 5), "MID": (2, 5), "FWD": (1, 3)}
        add([zeros, mask, zeros], *limits[position])
    for club in rows.fpl_team_id.unique():
        mask = rows.fpl_team_id.eq(club).to_numpy(dtype=float)
        add([mask, zeros, zeros], -np.inf, 3)
        if VARIANTS[variant] is not None:
            defenders = mask * rows.position.eq("DEF").to_numpy(dtype=float)
            add([zeros, defenders, zeros], -np.inf, VARIANTS[variant])
    for i in range(n):
        unit = np.zeros(n)
        unit[i] = 1
        add([-unit, unit, zeros], -np.inf, 0)
        add([zeros, -unit, unit], -np.inf, 0)

    matrix = csr_matrix(np.vstack(constraints))
    ceiling = np.concatenate([rows.selection_allowed.to_numpy(dtype=float), ones, ones])
    primary = np.concatenate([zeros, mu, mu])
    bench = np.concatenate([mu, -mu, zeros])
    cost = np.concatenate([prices, zeros, zeros])
    stages, solution = [], None
    for label, objective in [("xi_captain", -primary), ("bench", -bench), ("cost", cost)]:
        result = milp(
            objective, integrality=np.ones(3 * n), bounds=Bounds(0, ceiling),
            constraints=LinearConstraint(matrix, lower, upper),
            options={"time_limit": time_limit, "mip_rel_gap": 0},
        )
        stages.append({"stage": label, "status": int(result.status),
                       "message": result.message, "gap": getattr(result, "mip_gap", None)})
        if result.status != 0:
            return None, {"variant": variant, "status": "infeasible" if result.status == 2
                          else "not_proven_optimal", "stages": stages}
        if not np.allclose(result.x, np.rint(result.x), atol=1e-5, rtol=0):
            raise ValueError("Solver returned non-binary decisions")
        solution = np.rint(result.x).astype(int)
        if label != "cost":
            priority = primary if label == "xi_captain" else bench
            matrix = vstack([matrix, csr_matrix(priority.reshape(1, -1))], format="csr")
            lower.append(float(priority @ solution) - 1e-6)
            upper.append(np.inf)

    selected = rows.loc[solution[:n].astype(bool)].copy()
    selected["is_starter"] = solution[n:2*n][solution[:n].astype(bool)].astype(bool)
    selected["is_captain"] = solution[2*n:][solution[:n].astype(bool)].astype(bool)
    selected["is_vice_captain"] = False
    vice = selected.loc[selected.is_starter & ~selected.is_captain].sort_values(
        ["expected_points", "fpl_player_id"], ascending=[False, True],
    ).index[0]
    selected.loc[vice, "is_vice_captain"] = True
    selected["bench_order"] = 0
    outfield = selected.loc[~selected.is_starter & selected.position.ne("GK")].sort_values(
        ["expected_points", "fpl_player_id"], ascending=[False, True],
    )
    selected.loc[outfield.index, "bench_order"] = range(1, 4)
    summary = {
        "variant": variant, "status": "optimal", "budget_tenths": budget,
        "cost_tenths": int(selected.price_tenths.sum()),
        "bank_tenths": int(budget - selected.price_tenths.sum()),
        "expected_xi_captain_points": float(primary @ solution),
        "expected_bench_points": float(bench @ solution), "stages": stages,
        "captain": int(selected.loc[selected.is_captain, "fpl_player_id"].iloc[0]),
        "vice_captain": int(selected.loc[selected.is_vice_captain, "fpl_player_id"].iloc[0]),
    }
    validate_selection(selected, summary, budget, variant)
    return selected.reset_index(drop=True), summary
