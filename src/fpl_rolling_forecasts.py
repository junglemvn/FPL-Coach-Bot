"""Prepare dated inputs and forecast horizons for the local FPL manager replay."""

from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from importlib.metadata import version
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import pandas as pd
from sklearn.preprocessing import OneHotEncoder

from .boosting_experiments import (
    HISTORY_FEATURES, HISTORY_WINDOW, _development_history, _extension_snapshot,
)
from .boosting_features import (
    FIXTURE_KEY, POINTS_LAGS, _attach_snapshots, _check_lags, _model_activity,
    _ordered_history, _player_snapshot, _team_snapshot,
)
from .data_preparation import MATCH_KEY, PLAYER_KEY, require_keys
from .fpl_availability import (
    ARCHIVE_REVISION, STATUS_FEATURES, _read_bootstrap, attach_availability, snapshot_time_bound,
)
from .fpl_final_pipeline import FEATURE_FIELDS, RESULT_DELAY_HOURS, _ordered_matrix, file_digest
from .fpl_forecast_context import CHANCE_FEATURES, _round_chances
from .fpl_forecast_exports import aggregate_gameweek_expectations
from .model_preparation import modelling_rows, predict_benchmarks, prediction_calendar
from .player_analysis import expected_coverage
from .team_analysis import team_results


SEASON = "2026_2027"
ORIGIN_WEEKS = tuple(range(1, 12))
HORIZON = 4
FINAL_WEEK = 19
DELAY = pd.Timedelta(hours=RESULT_DELAY_HOURS)
SOURCES = ("xgboost", "recent_five")
CLUB_KEY = ["season", "fpl_team_id"]
SIDES = {
    "team_h": "home_fpl_team_id", "team_a": "away_fpl_team_id",
}
SCHEDULE_FIELDS = ["id", "event", "kickoff_time", *SIDES, "started", "finished"]


@dataclass(frozen=True)
class Origin:
    week: int
    captured: pd.Timestamp
    deadline: pd.Timestamp
    roster: pd.DataFrame
    events: pd.DataFrame
    teams: pd.DataFrame
    schedule: pd.DataFrame
    schedule_at: pd.Timestamp
    bootstrap_file: Path
    schedule_file: Path

    @property
    def weeks(self):
        return range(self.week, min(self.week + HORIZON - 1, FINAL_WEEK) + 1)


def load_origins(folder):
    """Read the pinned pre-deadline roster and fixture revision for every origin."""
    folder = Path(folder)
    archive = json.loads((folder / "manifest.json").read_text())
    entries = archive["snapshots"]
    if archive["revision"] != ARCHIVE_REVISION or sorted(r["GW"] for r in entries) != list(
        ORIGIN_WEEKS
    ):
        raise ValueError("Rolling origins differ from the registered archive")

    origins = []
    for row in sorted(entries, key=lambda entry: entry["GW"]):
        week = row["GW"]
        captured = snapshot_time_bound(row["path"])
        deadline = pd.Timestamp(row["cutoff"])
        schedule_at = pd.Timestamp(row["fixtures_committed_at"])
        if not schedule_at <= captured < deadline or captured != pd.Timestamp(row["captured_at"]):
            raise ValueError(f"Invalid archive timing for GW{week}")

        bootstrap_file = folder / f"{row['git_blob']}.json.xz"
        payload = _read_bootstrap(bootstrap_file, row["git_blob"])
        events = pd.DataFrame(payload["events"])[["id", "deadline_time", "released"]]
        events = events.assign(season=SEASON)
        events["deadline_time"] = pd.to_datetime(events.deadline_time, utc=True)
        require_keys(events, ["season", "id"], "archived events")
        if (events.loc[events.id.eq(1), "deadline_time"].iloc[0].year != int(SEASON[:4])
                or events.loc[events.id.eq(week), "deadline_time"].item() != deadline):
            raise ValueError(f"Archive season or deadline differs for GW{week}")

        roster = _roster(payload, week, captured)
        teams = pd.DataFrame(payload["teams"])[["id", "name", "short_name"]].rename(
            columns={"id": "fpl_team_id"},
        ).assign(season=SEASON)
        require_keys(teams, CLUB_KEY, "archived teams")
        schedule_file = folder / f"fixtures_{row['fixtures_revision']}.csv"
        schedule = pd.read_csv(schedule_file, usecols=SCHEDULE_FIELDS).rename(
            columns={"id": "fpl_fixture_id", **SIDES},
        ).assign(season=SEASON)
        schedule["kickoff_time"] = pd.to_datetime(schedule.kickoff_time, utc=True)
        require_keys(schedule, FIXTURE_KEY, "archived schedule")
        require_keys(schedule, ["season", *SIDES.values()], "archived home/away schedule")
        if not roster.fpl_team_id.isin(teams.fpl_team_id).all() or any(
            not schedule[club].isin(teams.fpl_team_id).all() for club in SIDES.values()
        ) or schedule.home_fpl_team_id.eq(schedule.away_fpl_team_id).any() or (
            len(schedule) != len(teams) * (len(teams) - 1)
            or not schedule.event.dropna().isin(events.id).all()
        ):
            raise ValueError(f"Invalid club references for GW{week}")

        origins.append(Origin(
            week, captured, deadline, roster, events, teams, schedule, schedule_at,
            bootstrap_file, schedule_file,
        ))
    return origins


def _roster(payload, week, captured):
    elements = pd.DataFrame(payload["elements"])
    positions = {row["id"]: row["singular_name_short"].replace("GKP", "GK")
                 for row in payload["element_types"]}
    news_at = pd.to_datetime(elements.news_added, utc=True, format="ISO8601")
    status = elements.status.where(
        elements.status.isin(STATUS_FEATURES) & (news_at.isna() | news_at.le(captured)),
    )
    roster = elements[[
        "id", "code", "web_name", "team", "now_cost", "cost_change_start",
        "cost_change_event", "total_points", "minutes", "can_select", "can_transact", "removed",
    ]].rename(columns={
        "id": "fpl_player_id", "team": "fpl_team_id", "now_cost": "price_tenths",
    }).assign(
        season=SEASON, position=elements.element_type.map(positions), fpl_status=status,
        published_chance_pct=_round_chances(elements, payload["events"], week).where(
            status.notna(),
        ),
    )
    require_keys(roster, PLAYER_KEY, "archived roster")
    if (not roster.position.isin(["GK", "DEF", "MID", "FWD"]).all()
            or not roster.price_tenths.gt(0).all()
            or not roster.price_tenths.eq(np.floor(roster.price_tenths)).all()):
        raise ValueError(f"Invalid price or position in GW{week}")
    roster["opening_price_tenths"] = roster.price_tenths - roster.cost_change_start
    return roster


def eligible_history(origin, matches, result_fixtures):
    """Admit only completed earlier rounds, strictly beyond the 24-hour proxy."""
    fixtures = result_fixtures.loc[
        result_fixtures.season.eq(SEASON) & result_fixtures.finished
        & result_fixtures.event.lt(origin.week)
        & (result_fixtures.kickoff_time + DELAY).lt(origin.captured),
    ]
    history = matches.merge(fixtures[FIXTURE_KEY], on=FIXTURE_KEY, validate="many_to_one")
    if not history.GW.lt(origin.week).all() or not (
        history.kickoff_time.add(DELAY).lt(origin.captured).all()
    ):
        raise ValueError(f"History crosses the GW{origin.week} origin")
    return history, fixtures


def audit_origins(origins, matches, result_fixtures):
    """Check price timing and cumulative official totals against dated roster rows."""
    records = []
    for origin in origins:
        history, fixtures = eligible_history(origin, matches, result_fixtures)
        totals = history.groupby(PLAYER_KEY, as_index=False).agg(
            points=("P_off", "sum"), minutes_seen=("minutes", "sum"),
        )
        linked = origin.roster.merge(totals, on=PLAYER_KEY, validate="one_to_one")
        agreed = linked.total_points.eq(linked.points) & linked.minutes.eq(linked.minutes_seen)
        if origin.week < ORIGIN_WEEKS[-1]:
            target = matches.loc[matches.GW.eq(origin.week), [*PLAYER_KEY, "value"]]
            prices = target.merge(
                origin.roster[[*PLAYER_KEY, "price_tenths"]], on=PLAYER_KEY,
                validate="many_to_one",
            )
            price_pairs = len(prices)
            price_differences = prices.value.ne(prices.price_tenths).sum()
        else:
            price_pairs = price_differences = pd.NA
        records.append({
            "GW": origin.week, "Captured (UTC)": origin.captured, "Deadline (UTC)": origin.deadline,
            "Schedule revision (UTC)": origin.schedule_at, "Roster": len(origin.roster),
            "Known chances": origin.roster.published_chance_pct.count(),
            "Scheduled in horizon": origin.schedule.event.isin(origin.weeks).sum(),
            "Historical fixtures": len(fixtures), "Historical records": len(history),
            "Matched cumulative totals": f"{agreed.sum()}/{len(linked)}" if len(linked) else "—",
            "Match price pairs": price_pairs, "Price differences": price_differences,
        })
    return pd.DataFrame(records).set_index("GW")


def audit_preseason(folder, gw1, last_season_matches):
    """Check prior-season totals using the official person code across season-local IDs."""
    folder = Path(folder)
    plan = json.loads((folder / "manifest.json").read_text())
    last = max(plan["captures"], key=lambda row: row["gameweek"])
    capture = snapshot_time_bound(last["path"])
    if not capture < gw1.captured or last["season"] != "2025_2026":
        raise ValueError("The prior-season identity snapshot must precede GW1")
    old = pd.DataFrame(_read_bootstrap(
        folder / f"{last['git_blob']}.json.xz", last["git_blob"],
    )["elements"])[["id", "code"]]
    links = gw1.roster.merge(old, on="code", validate="one_to_one").rename(
        columns={"id": "prior_fpl_player_id"},
    )
    totals = last_season_matches.groupby("fpl_player_id").agg(
        prior_points=("P_off", "sum"), prior_minutes=("minutes", "sum"),
    )
    linked = links.merge(
        totals, left_on="prior_fpl_player_id", right_index=True, validate="one_to_one",
    )
    linked["totals_agree"] = (
        linked.total_points.eq(linked.prior_points) & linked.minutes.eq(linked.prior_minutes)
    )
    return linked, capture


def _horizon_fixtures(origin):
    schedule = origin.schedule.loc[origin.schedule.event.isin(origin.weeks)].copy()
    deadlines = origin.events.set_index("id").deadline_time
    ready = schedule.kickoff_time.notna()
    has_started = schedule.started.fillna(False) | schedule.finished.fillna(False)
    if has_started.any() or not schedule.loc[ready, "kickoff_time"].gt(
        schedule.loc[ready, "event"].map(deadlines)
    ).all():
        raise ValueError(f"Scheduled horizon fixture crosses the GW{origin.week} boundary")
    return schedule


def _sides(schedule):
    fields = [*FIXTURE_KEY, "kickoff_time", "event", *SIDES.values()]
    parts = []
    for venue, own, opponent in (
        ("home", "home_fpl_team_id", "away_fpl_team_id"),
        ("away", "away_fpl_team_id", "home_fpl_team_id"),
    ):
        parts.append(schedule[fields].rename(columns={
            own: "fpl_team_id", opponent: "opponent_fpl_team_id",
        }).assign(was_home=venue == "home"))
    return pd.concat(parts, ignore_index=True)


def _origin_history(origin, targets, history, fixtures):
    if history.empty:
        player_history = pd.DataFrame(columns=[
            "fpl_player_id", "points", "minutes", "fpl_fixture_id", "GW", "available_at",
            "expected_goals", "expected_assists", "starts_eda", "saves", "position",
            "defensive_award", "bonus",
        ])
        for field in ("points", "minutes", "expected_goals", "expected_assists", "saves", "bonus"):
            player_history[field] = player_history[field].astype(float)
        player_history["available_at"] = pd.Series(dtype="datetime64[ns, UTC]")
        club_history = pd.DataFrame({
            "fpl_team_id": pd.Series(dtype=int), "fpl_fixture_id": pd.Series(dtype=int),
            "available_at": pd.Series(dtype="datetime64[ns, UTC]"),
            "xg": pd.Series(dtype=float), "xga": pd.Series(dtype=float),
        })
        extension_history = player_history
    else:
        calendar = prediction_calendar(fixtures, origin.events)
        observed = modelling_rows(history, fixtures, calendar)
        coverage = expected_coverage(history)
        clubs = team_results(history, fixtures, origin.teams, coverage)
        activity = _model_activity(observed, history, clubs, coverage)
        player_history = _ordered_history(activity, DELAY)[SEASON]
        club_history = _ordered_history(clubs, DELAY)[SEASON]
        extension_history = _development_history(observed, history, coverage, DELAY)[SEASON]

    labels = {"season": SEASON, "GW": origin.week, "prediction_cutoff": origin.captured}
    ids = targets.fpl_player_id.unique()
    players = _player_snapshot(player_history, ids).assign(**labels)
    teams = _team_snapshot(club_history, origin.teams.fpl_team_id).assign(**labels)
    for field in ("team_history_latest", "league_xg_latest", "league_xga_latest"):
        teams[field] = pd.to_datetime(teams[field], utc=True)
    extension = _extension_snapshot(extension_history, ids).set_index("fpl_player_id")
    return players, teams, extension


def _forecast_origin(origin, history, result_fixtures, model, encoder, fallback):
    schedule = _horizon_fixtures(origin)
    sides = _sides(schedule)
    players = origin.roster[[*PLAYER_KEY, "fpl_team_id", "position"]]
    targets = players.merge(sides.loc[sides.kickoff_time.notna()], on=CLUB_KEY).assign(
        GW=origin.week, prediction_cutoff=origin.captured, prior_records=0,
    )
    require_keys(targets, MATCH_KEY, "rolling horizon player-fixture targets")
    players, teams, extension = _origin_history(origin, targets, history, result_fixtures)
    raw = _attach_snapshots(targets, players, teams)
    _check_lags(raw, players, teams)

    group_a = extension.reindex(raw.fpl_player_id).set_axis(raw.index)
    used = group_a.source_latest.notna()
    if not group_a.loc[used, "source_latest"].lt(origin.captured).all() or not (
        group_a.history_records_10.eq(raw.prior_records.clip(upper=HISTORY_WINDOW)).all()
    ):
        raise ValueError("Long player history crosses the origin or disagrees with base history")
    roster = origin.roster[[*PLAYER_KEY, "fpl_team_id", "fpl_status"]].rename(columns={
        "fpl_team_id": "snapshot_team_id", "fpl_status": "availability_status",
    }).assign(GW=origin.week, prediction_cutoff=origin.captured)
    availability, _ = attach_availability(raw, roster)
    chances = origin.roster.set_index("fpl_player_id").published_chance_pct
    chance = raw.fpl_player_id.map(chances).where(raw.event.eq(origin.week))
    predictors = _ordered_matrix(
        raw, group_a[HISTORY_FEATURES].astype(float), availability,
        chance.to_frame(CHANCE_FEATURES[0]), encoder,
    )
    recent = pd.DataFrame({
        "position": raw.position, "recent_points_5": raw[POINTS_LAGS].mean(axis=1),
    })
    keep = [
        *MATCH_KEY, "fpl_team_id", "opponent_fpl_team_id", "position", "was_home",
        "kickoff_time", "event", "prediction_cutoff", "prior_records",
    ]
    fixture = raw[keep].rename(columns={"event": "GW", "prediction_cutoff": "origin_utc"})
    fixture = fixture.assign(
        origin_GW=origin.week, published_chance_pct=chance,
        xgboost=model.predict(predictors).astype(float),
        recent_five=predict_benchmarks(recent, fallback).recent_five,
    )
    if not np.isfinite(fixture[list(SOURCES)].to_numpy()).all():
        raise ValueError("A horizon fixture forecast is non-finite")
    return fixture, sides


def _gameweek_forecasts(origin, roster, fixture, sides):
    totals = []
    eligible = roster[[*PLAYER_KEY, "fpl_team_id"]]
    unassigned = _sides(origin.schedule.loc[origin.schedule.event.isna()])
    if not set(origin.weeks).issubset(set(origin.events.id)):
        raise ValueError(f"Missing event metadata for the GW{origin.week} horizon")
    for week in origin.weeks:
        week_sides = sides.loc[sides.event.eq(week)]
        schedule = week_sides[[*FIXTURE_KEY, "fpl_team_id"]]
        undecided = pd.concat([
            unassigned[CLUB_KEY], week_sides.loc[week_sides.kickoff_time.isna(), CLUB_KEY],
        ]).drop_duplicates()
        if not origin.events.loc[origin.events.id.eq(week), "released"].item():
            undecided = origin.teams[CLUB_KEY]
        per_source = []
        for source in SOURCES:
            points = fixture.loc[fixture.GW.eq(week), [*MATCH_KEY, source]].rename(
                columns={source: "expected_points"},
            )
            weekly = aggregate_gameweek_expectations(
                eligible, schedule, points, origin.teams, undecided, week,
            )
            per_source.append(weekly.rename(columns={"expected_points": source}))
        index = [*PLAYER_KEY, "fpl_team_id", "GW", "scheduled_fixtures", "forecast_fixtures",
                 "coverage"]
        totals.append(per_source[0].merge(per_source[1], on=index, validate="one_to_one"))
    result = pd.concat(totals, ignore_index=True).assign(
        origin_GW=origin.week, origin_utc=origin.captured,
    )
    require_keys(result, [*PLAYER_KEY, "origin_GW", "GW"], "rolling horizon gameweek forecasts")
    if len(result) != len(roster) * len(origin.weeks):
        raise ValueError("Incomplete candidate-by-week forecast grid")
    return result


def load_frozen_model(directory):
    """Check the weights and model contract before loading frozen XGBoost."""
    from xgboost import XGBRegressor

    directory = Path(directory)
    weights = directory / "fpl_frozen_availability_chance_v4.json"
    manifest = directory / "fpl_frozen_availability_chance_v4_manifest.json"
    registered = json.loads(manifest.read_text())
    if (file_digest(weights) != registered["output_sha256"][weights.name]
            or registered["encoded_predictors"] != FEATURE_FIELDS
            or registered["result_delay_hours"] != RESULT_DELAY_HOURS
            or registered["seasons_fit"] != ["2022_2023", "2023_2024", "2024_2025"]):
        raise ValueError("Frozen model or feature contract differs from the registration")
    model = XGBRegressor(n_jobs=1)
    model.load_model(weights)
    if model.get_booster().feature_names != FEATURE_FIELDS:
        raise ValueError("Frozen booster feature names differ")
    categories = registered["position_categories"]
    encoder = OneHotEncoder(categories=[categories], handle_unknown="error", sparse_output=False)
    encoder.fit(pd.DataFrame({"position": categories}))
    return model, encoder, registered


def forecast_horizons(origins, matches, result_fixtures, model, encoder, fallback):
    """Return the dated candidate, fixture and gameweek tables for both forecast sources."""
    rosters, fixtures, weeks = [], [], []
    for origin in origins:
        history, known_fixtures = eligible_history(origin, matches, result_fixtures)
        roster = origin.roster.drop(columns=["total_points", "minutes", "code"]).assign(
            origin_GW=origin.week, origin_utc=origin.captured, deadline_utc=origin.deadline,
        )
        roster["selection_allowed"] = (
            roster.can_select & roster.can_transact & ~roster.removed
            & ~roster.fpl_status.isin(["u", "n"]) & ~roster.published_chance_pct.eq(0)
        )
        fixture, schedule = _forecast_origin(
            origin, history, known_fixtures, model, encoder, fallback,
        )
        week = _gameweek_forecasts(origin, roster, fixture, schedule)
        rosters.append(roster)
        fixtures.append(fixture)
        weeks.append(week)
    return tuple(pd.concat(parts, ignore_index=True) for parts in (rosters, fixtures, weeks))


def save_forecast_handoff(root, directory, origins, tables, model_version):
    """Save an immutable handoff keyed by the input hashes and forecast configuration."""
    root, directory = Path(root), Path(directory)
    archive = origins[0].bootstrap_file.parent
    prepared = root / "data/processed"
    model = prepared / "modelling/fpl_frozen_availability_chance_v4"
    paths = {
        archive / "manifest.json", prepared / "fpl_eda_tables.pkl", prepared / "fpl_tables.pkl",
        model.with_suffix(".json"), model.with_name(f"{model.name}_manifest.json"),
        *(origin.bootstrap_file for origin in origins), *(origin.schedule_file for origin in origins),
    }
    module_names = [
        "fpl_rolling_forecasts.py", "fpl_final_pipeline.py", "fpl_forecast_exports.py",
        "boosting_experiments.py", "boosting_features.py", "fpl_availability.py",
        "fpl_forecast_context.py", "model_preparation.py", "player_analysis.py", "team_analysis.py",
    ]
    paths.update(root / "src" / name for name in module_names)
    registration = {
        "season": SEASON,
        "archive_revision": ARCHIVE_REVISION,
        "origins": [origin.week for origin in origins],
        "horizon_gameweeks": HORIZON,
        "horizon_cap": FINAL_WEEK,
        "result_delay_hours": RESULT_DELAY_HOURS,
        "forecast_sources": list(SOURCES),
        "model_version": model_version,
        "cold_start": "same-season only; recent-five uses frozen training position means",
        "eligibility": "can select and transact; exclude removed, u/n, and matching chance 0%",
        "input_sha256": {str(path.relative_to(root)): file_digest(path) for path in sorted(paths)},
        "dependencies": {
            name: version(name) for name in ("pandas", "numpy", "scikit-learn", "xgboost")
        },
    }
    run_id = sha256(json.dumps(registration, sort_keys=True).encode()).hexdigest()[:16]
    destination = directory / f"{SEASON}_GW01-GW11_{run_id}"
    names = ["candidates.csv", "fixture_forecasts.csv", "gameweek_forecasts.csv"]
    directory.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=directory) as temp:
        staging = Path(temp) / "forecast_handoff"
        staging.mkdir()
        for name, table in zip(names, tables, strict=True):
            table.to_csv(staging / name, index=False)
        digests = {name: file_digest(staging / name) for name in names}
        if destination.exists():
            existing = json.loads((destination / "forecast_receipt.json").read_text())
            if existing["output_sha256"] != digests or any(
                file_digest(destination / name) != digest for name, digest in digests.items()
            ):
                raise ValueError(f"Forecasts differ from the saved handoff at {destination}")
        else:
            receipt = {
                **registration,
                "generated_at_utc": datetime.now(timezone.utc).isoformat(),
                "rows": {name: len(table) for name, table in zip(names, tables, strict=True)},
                "output_sha256": digests,
            }
            (staging / "forecast_receipt.json").write_text(json.dumps(receipt, indent=2) + "\n")
            staging.rename(destination)
    return destination
