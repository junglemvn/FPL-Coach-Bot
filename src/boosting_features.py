"""Cutoff-aware predictors for observed FPL player-fixture records."""

import numpy as np
import pandas as pd
from sklearn.preprocessing import OneHotEncoder

from .data_preparation import MATCH_KEY, require_keys
from .player_analysis import expected_coverage
from .team_analysis import team_results


FIXTURE_KEY = ["season", "fpl_fixture_id"]
PLAYER_WINDOW = 5
TEAM_WINDOW = 10
TEAM_PRIOR = 5
POSITIONS = {"DEF", "FWD", "GK", "MID"}

POINTS_LAGS = [f"points_lag_{k}" for k in range(1, PLAYER_WINDOW + 1)]
MINUTES_LAGS = [f"minutes_lag_{k}" for k in range(1, PLAYER_WINDOW + 1)]
PLAYER_RATES = ["xg_per90_5", "xa_per90_5", "start_rate_5"]
PLAYER_COVERAGE = ["xg_minutes_5", "xa_minutes_5", "starts_known_records_5"]
RATING_FIELDS = ["attack", "defensive_weakness", "xg_fixtures_10", "xga_fixtures_10"]
TEAM_FIELDS = [f"{side}_{field}" for side in ("own", "opp") for field in RATING_FIELDS]
PLAYER_FEATURES = [
    *POINTS_LAGS, *MINUTES_LAGS, *PLAYER_RATES, "prior_records", *PLAYER_COVERAGE,
]
RAW_FEATURES = [*PLAYER_FEATURES, "was_home", "position", *TEAM_FIELDS]


def _model_activity(rows, matches, club_fixtures, coverage):
    """Check source alignment and attach observed venue and opponent by native key."""
    fields = [
        "GW", "kickoff_time", "fpl_team_id", "opponent_fpl_team_id", "position", "was_home",
        "minutes", "P_adj", "P_off", "expected_goals", "expected_assists", "starts_eda",
    ]
    activity = rows.merge(
        matches[MATCH_KEY + fields], on=MATCH_KEY, how="outer", validate="one_to_one",
        suffixes=("", "_source"), indicator=True,
    )
    if not activity._merge.eq("both").all():
        raise ValueError("EDA and modelling player-fixture keys disagree")
    for field in ("GW", "kickoff_time", "fpl_team_id", "position", "minutes"):
        if not activity[field].equals(activity[f"{field}_source"].astype(activity[field].dtype)):
            raise ValueError(f"EDA and modelling values disagree for {field}")
    expected_points = activity.P_adj.where(activity.target_basis.eq("P_adj"), activity.P_off)
    if not activity.points.equals(expected_points.astype(activity.points.dtype)):
        raise ValueError("EDA and modelling points disagree")

    sides = ["season", "fpl_fixture_id", "fpl_team_id", "opponent_fpl_team_id", "was_home"]
    activity = activity.merge(club_fixtures[sides], on=sides, how="left",
                              validate="many_to_one", indicator="club_join")
    if not activity.club_join.eq("both").all():
        raise ValueError("Player club, opponent or venue disagrees with the fixture")
    activity = activity.merge(coverage[[*FIXTURE_KEY, "suspect_zero_block"]], on=FIXTURE_KEY,
                              how="left", validate="many_to_one")
    masked = activity.suspect_zero_block
    if masked.isna().any():
        raise ValueError("Player fixtures lack expected-stat coverage")
    activity[["expected_goals", "expected_assists"]] = activity[
        ["expected_goals", "expected_assists"]
    ].mask(masked, axis=0)
    return activity


def _eligible(source, gameweek, cutoff):
    return source.loc[source.available_at.lt(cutoff) & source.GW.ne(gameweek)]


def _player_snapshot(eligible, player_ids):
    """Compute a single frozen player history per player and cutoff."""
    player = "fpl_player_id"
    grouped = eligible.groupby(player, sort=False)
    ranked = eligible.assign(lag=grouped.cumcount() + 1)
    recent = ranked.loc[ranked.lag.le(PLAYER_WINDOW)]
    index = pd.Index(player_ids, name=player)
    snapshot = pd.DataFrame(index=index)
    snapshot["prior_records"] = grouped.size().reindex(index, fill_value=0)
    lag_fields = {
        "points": "points", "minutes": "minutes", "fpl_fixture_id": "fixture",
        "GW": "gameweek", "available_at": "available_at",
    }
    for k in range(1, PLAYER_WINDOW + 1):
        lag = recent.loc[recent.lag.eq(k)].set_index(player)
        for source, name in lag_fields.items():
            snapshot[f"{name}_lag_{k}"] = lag[source]

    for metric, source_field in [("xg", "expected_goals"), ("xa", "expected_assists")]:
        measured = recent.loc[recent[source_field].notna() & recent.minutes.gt(0)]
        totals = measured.groupby(player).agg(total=(source_field, "sum"),
                                              minutes=("minutes", "sum"))
        snapshot[f"{metric}_minutes_5"] = totals.minutes.reindex(index, fill_value=0)
        snapshot[f"{metric}_per90_5"] = 90 * totals.total / totals.minutes
    starts = recent.groupby(player).starts_eda
    snapshot["start_rate_5"] = starts.mean()
    snapshot["starts_known_records_5"] = starts.count().reindex(index, fill_value=0)
    return snapshot.reset_index()


def _team_snapshot(eligible, club_ids):
    """Shrink fixed-window club history toward the league at the same cutoff."""
    club = "fpl_team_id"
    recent = eligible.groupby(club, sort=False).head(TEAM_WINDOW)
    grouped = recent.groupby(club)
    index = pd.Index(club_ids, name=club)
    snapshot = pd.DataFrame(index=index)
    snapshot["available_fixtures_10"] = grouped.size().reindex(index, fill_value=0)
    snapshot["team_history_latest"] = grouped.available_at.max()
    snapshot["team_history_fixture_ids"] = grouped.fpl_fixture_id.agg(tuple)
    for metric, rating in [("xg", "attack"), ("xga", "defensive_weakness")]:
        measured = eligible.loc[eligible[metric].notna()]
        baseline = float(measured[metric].astype(float).mean())
        counts = grouped[metric].count().reindex(index, fill_value=0)
        totals = grouped[metric].sum().reindex(index, fill_value=0)
        snapshot[f"{metric}_fixtures_10"] = counts
        snapshot[f"league_{metric}"] = baseline
        snapshot[f"league_{metric}_fixtures"] = len(measured)
        snapshot[f"league_{metric}_latest"] = measured.available_at.max()
        snapshot[rating] = np.nan
        if baseline > 0:
            snapshot[rating] = (totals + TEAM_PRIOR * baseline) / (
                (counts + TEAM_PRIOR) * baseline
            )
    return snapshot.reset_index()


def build_boosting_features(rows, matches, fixtures, teams, result_delay_hours):
    """Preserve modelling rows and return raw predictors with cutoff and coverage audits."""
    require_keys(rows, MATCH_KEY, "boosting target rows")
    if result_delay_hours < 3:
        raise ValueError("Result delay must allow fixtures to finish")
    if rows[["GW", "prediction_cutoff"]].isna().any().any():
        raise ValueError("Every target row needs a gameweek and prediction cutoff")
    if not rows.prediction_cutoff.lt(rows.kickoff_time).all():
        raise ValueError("Every observed fixture must follow its cutoff")

    coverage = expected_coverage(matches)
    club_fixtures = team_results(matches, fixtures, teams, coverage)
    activity = _model_activity(rows, matches, club_fixtures, coverage)
    delay = pd.Timedelta(hours=result_delay_hours)
    player_history = _ordered_history(activity, delay)
    team_history = _ordered_history(club_fixtures, delay)
    context = activity[MATCH_KEY + ["was_home", "opponent_fpl_team_id"]]
    target_rows = rows.merge(context, on=MATCH_KEY, how="left", validate="one_to_one")

    player_parts = []
    team_parts = []
    for (season, gameweek), targets in target_rows.groupby(["season", "GW"], sort=False):
        cutoffs = targets.prediction_cutoff.unique()
        if len(cutoffs) != 1:
            raise ValueError("Each gameweek must share a single cutoff")
        cutoff = cutoffs[0]
        player = _player_snapshot(
            _eligible(player_history[season], gameweek, cutoff), targets.fpl_player_id.unique(),
        )
        club_ids = teams.loc[teams.season.eq(season), "fpl_team_id"]
        club = _team_snapshot(_eligible(team_history[season], gameweek, cutoff), club_ids)
        labels = {"season": season, "GW": gameweek, "prediction_cutoff": cutoff}
        player_parts.append(player.assign(**labels))
        team_parts.append(club.assign(**labels))

    player_audit = pd.concat(player_parts, ignore_index=True)
    team_audit = pd.concat(team_parts, ignore_index=True)
    result = _attach_snapshots(target_rows, player_audit, team_audit)
    _check_lags(result, player_audit, team_audit)
    pd.testing.assert_frame_equal(result[rows.columns], rows.reset_index(drop=True))
    source_columns = [
        f"{field}_lag_{k}"
        for field in ("fixture", "gameweek", "available_at")
        for k in range(1, PLAYER_WINDOW + 1)
    ]
    return result.drop(columns=source_columns), {
        "player_history": player_audit, "team_history": team_audit, "expected_coverage": coverage,
    }


def _ordered_history(records, delay):
    ordered = records.assign(available_at=records.kickoff_time + delay).sort_values(
        ["available_at", "fpl_fixture_id"], ascending=False,
    )
    return dict(tuple(ordered.groupby("season", sort=False)))


def _attach_snapshots(targets, player_audit, team_audit):
    cutoff_keys = ["season", "GW", "prediction_cutoff"]
    result = targets.drop(columns="prior_records").merge(
        player_audit, on=[*cutoff_keys, "fpl_player_id"], how="left", validate="many_to_one",
    )
    for prefix, team_key in [("own", "fpl_team_id"), ("opp", "opponent_fpl_team_id")]:
        lookup = team_audit[[*cutoff_keys, "fpl_team_id", *RATING_FIELDS]].rename(
            columns={"fpl_team_id": team_key,
                     **{field: f"{prefix}_{field}" for field in RATING_FIELDS}},
        )
        result = result.merge(lookup, on=[*cutoff_keys, team_key], how="left",
                              validate="many_to_one")
    required = ["prior_records", "was_home", "position", *PLAYER_COVERAGE]
    required += [field for field in TEAM_FIELDS if "fixtures" in field]
    if result[required].isna().any().any():
        raise ValueError("Some target rows lack player history, club context or metadata")
    result["prior_records"] = result.prior_records.astype("Int64")
    return result


def _check_lags(rows, player_audit, team_audit):
    for k in range(1, PLAYER_WINDOW + 1):
        found = rows[f"fixture_lag_{k}"].notna()
        available = rows.loc[found]
        if not found.eq(rows.prior_records.ge(k)).all():
            raise ValueError("Lag count disagrees with the available player history")
        if (not available[f"available_at_lag_{k}"].lt(available.prediction_cutoff).all()
                or available[f"gameweek_lag_{k}"].eq(available.GW).any()
                or available[f"fixture_lag_{k}"].eq(available.fpl_fixture_id).any()):
            raise ValueError("A player lag crosses its information boundary")
    for column in ("team_history_latest", "league_xg_latest", "league_xga_latest"):
        measured = team_audit.loc[team_audit[column].notna()]
        if not measured[column].lt(measured.prediction_cutoff).all():
            raise ValueError("A team rating crosses its information boundary")
    require_keys(player_audit, ["season", "GW", "fpl_player_id"], "player history audit")
    require_keys(team_audit, ["season", "GW", "fpl_team_id"], "club history audit")


def encode_boosting_features(rows):
    """Fit position categories on train and return an ordered numeric predictor view."""
    train = rows.loc[rows.split.eq("train"), ["position"]]
    encoder = OneHotEncoder(handle_unknown="ignore", sparse_output=False)
    encoder.fit(train)
    if set(encoder.categories_[0]) != POSITIONS:
        raise ValueError("Training rows must cover all four FPL positions")
    names = encoder.get_feature_names_out().tolist()
    positions = pd.DataFrame(encoder.transform(rows[["position"]]), index=rows.index,
                             columns=names)
    numeric = rows[[name for name in RAW_FEATURES if name != "position"]].astype(float)
    features = pd.concat([numeric, positions], axis=1)
    if np.isinf(features.to_numpy()).any():
        raise ValueError("Boosting features contain infinite values")
    return features, encoder
