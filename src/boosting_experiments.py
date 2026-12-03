"""Additional cutoff-aware player histories for Notebook 4 experiments."""

import numpy as np
import pandas as pd

from .boosting_features import FIXTURE_KEY, PLAYER_WINDOW, _eligible, _ordered_history
from .data_preparation import MATCH_KEY, require_keys
from .defensive_contributions import THRESHOLDS, dc_points


HISTORY_WINDOW = 10
HISTORY_HALF_LIFE = 3
SNAPSHOT_KEY = ["season", "GW", "prediction_cutoff", "fpl_player_id"]
HISTORY_FEATURES = [
    "points_mean_10", "minutes_mean_10", "xg_per90_10", "xa_per90_10",
    "points_weighted_10", "minutes_weighted_10", "xg_per90_weighted_10",
    "xa_per90_weighted_10", "history_records_10", "history_weight_10",
    "xg_records_10", "xg_minutes_10", "xg_minutes_weighted_10",
    "xa_records_10", "xa_minutes_10", "xa_minutes_weighted_10",
]
SAVE_FIELDS = ["saves_per90_5", "save_award_rate_5", "save_minutes_5", "save_appearances_5"]
DEFENSE_FIELDS = ["defensive_award_rate_5", "defensive_appearances_5"]
ACTIVITY_FEATURES = [*SAVE_FIELDS, *DEFENSE_FIELDS, "bonus_mean_5", "bonus_records_5"]


def _development_history(rows, matches, coverage, delay):
    source_fields = [
        "expected_goals", "expected_assists", "saves", "defensive_contribution", "bonus",
    ]
    source = rows[[*MATCH_KEY, "GW", "kickoff_time", "position", "minutes", "points"]].merge(
        matches[[*MATCH_KEY, *source_fields]], on=MATCH_KEY, how="left",
        validate="one_to_one", indicator=True,
    )
    if not source.pop("_merge").eq("both").all():
        raise ValueError("A development row lacks a player-fixture source")
    source = source.merge(
        coverage[[*FIXTURE_KEY, "suspect_zero_block"]], on=FIXTURE_KEY,
        how="left", validate="many_to_one",
    )
    masked = source.pop("suspect_zero_block")
    if masked.isna().any():
        raise ValueError("A development fixture lacks expected-stat coverage")
    expected = ["expected_goals", "expected_assists"]
    source[expected] = source[expected].mask(masked, axis=0)
    source["defensive_award"] = dc_points(source.defensive_contribution, source.position).eq(2)
    return _ordered_history(source, delay)


def _history_group(window, index):
    player = "fpl_player_id"
    group = window.groupby(player, sort=False)
    result = group.agg(
        points_mean_10=("points", "mean"), minutes_mean_10=("minutes", "mean"),
        history_records_10=("points", "size"), history_weight_10=("weight", "sum"),
    ).reindex(index)
    result[["history_records_10", "history_weight_10"]] = result[
        ["history_records_10", "history_weight_10"]
    ].fillna(0)
    for label, field in [("points", "points"), ("minutes", "minutes")]:
        weighted = (window[field] * window.weight).groupby(window[player]).sum()
        result[f"{label}_weighted_10"] = weighted / result.history_weight_10.replace(0, np.nan)

    for metric, field in [("xg", "expected_goals"), ("xa", "expected_assists")]:
        known = window.loc[window[field].notna() & window.minutes.gt(0)]
        known = known.assign(weighted_goals=known[field] * known.weight,
                             weighted_minutes=known.minutes * known.weight)
        totals = known.groupby(player).agg(
            quality=(field, "sum"), minutes=("minutes", "sum"), records=(field, "size"),
            weighted_quality=("weighted_goals", "sum"),
            weighted_minutes=("weighted_minutes", "sum"),
        ).reindex(index)
        result[f"{metric}_per90_10"] = 90 * totals.quality / totals.minutes
        result[f"{metric}_per90_weighted_10"] = (
            90 * totals.weighted_quality / totals.weighted_minutes
        )
        result[f"{metric}_records_10"] = totals.records.fillna(0)
        result[f"{metric}_minutes_10"] = totals.minutes.fillna(0)
        result[f"{metric}_minutes_weighted_10"] = totals.weighted_minutes.fillna(0)
    return result[HISTORY_FEATURES]


def _activity_group(window, index):
    player = "fpl_player_id"
    played = window.loc[window.minutes.gt(0)]
    saves = played.loc[played.position.eq("GK") & played.saves.notna()]
    saves = saves.assign(earned_save_point=saves.saves.ge(3)).groupby(player).agg(
        total=("saves", "sum"), save_minutes_5=("minutes", "sum"),
        save_appearances_5=("saves", "size"), save_award_rate_5=("earned_save_point", "mean"),
    )
    saves["saves_per90_5"] = 90 * saves.pop("total") / saves.save_minutes_5
    defense = played.loc[
        played.position.isin(THRESHOLDS) & played.defensive_award.notna()
    ].groupby(player).agg(
        defensive_award_rate_5=("defensive_award", "mean"),
        defensive_appearances_5=("defensive_award", "size"),
    )
    bonus = window.groupby(player).agg(
        bonus_mean_5=("bonus", "mean"), bonus_records_5=("bonus", "count"),
    )
    result = pd.concat([saves, defense, bonus], axis=1).reindex(index)
    coverage = [
        "save_minutes_5", "save_appearances_5", "defensive_appearances_5", "bonus_records_5",
    ]
    result[coverage] = result[coverage].fillna(0)
    return result[ACTIVITY_FEATURES]


def _extension_snapshot(history, player_ids):
    player = "fpl_player_id"
    index = pd.Index(player_ids, name=player)
    window = history.loc[history[player].isin(player_ids)].groupby(
        player, sort=False,
    ).head(HISTORY_WINDOW).copy()
    window["rank"] = window.groupby(player, sort=False).cumcount() + 1
    window["weight"] = np.exp2(-(window["rank"] - 1) / HISTORY_HALF_LIFE)
    recent = window.loc[window["rank"].le(PLAYER_WINDOW)]
    audit = window.groupby(player).agg(
        history_fixture_ids=("fpl_fixture_id", tuple),
        source_gameweeks=("GW", tuple),
        source_latest=("available_at", "max"),
    ).reindex(index)
    recent_latest = recent.groupby(player).available_at.max().rename("activity_source_latest")
    return pd.concat([
        _history_group(window, index), _activity_group(recent, index), audit, recent_latest,
    ], axis=1).reset_index()


def build_feature_extensions(rows, matches, coverage, result_delay_hours):
    """Build Groups A/B on the same player-fixture keys using only development seasons."""
    require_keys(rows, MATCH_KEY, "feature extension target rows")
    if rows.empty or not rows.split.isin(["train", "validation"]).all():
        raise ValueError("Feature experiments accept only training and validation rows")
    if rows[["GW", "prediction_cutoff"]].isna().any().any():
        raise ValueError("Every extension row needs a gameweek and prediction cutoff")
    if not rows.groupby(["season", "GW"]).prediction_cutoff.nunique().eq(1).all():
        raise ValueError("Each gameweek must share a single cutoff")
    if result_delay_hours < 3:
        raise ValueError("Result delay must allow fixtures to finish")
    delay = pd.Timedelta(hours=result_delay_hours)
    source = _development_history(rows, matches, coverage, delay)
    snapshots = []
    for (season, gameweek, cutoff), targets in rows.groupby(SNAPSHOT_KEY[:-1], sort=False):
        snapshot = _extension_snapshot(
            _eligible(source[season], gameweek, cutoff), targets.fpl_player_id.unique(),
        )
        snapshots.append(snapshot.assign(season=season, GW=gameweek, prediction_cutoff=cutoff))
    audit = pd.concat(snapshots, ignore_index=True)
    require_keys(audit, SNAPSHOT_KEY, "feature extension audit")
    for column in ("source_latest", "activity_source_latest"):
        used = audit.loc[audit[column].notna()]
        if not used[column].lt(used.prediction_cutoff).all():
            raise ValueError("An extension source crosses its availability cutoff")
    used = audit.loc[audit.source_gameweeks.notna()]
    if any(gw in source for gw, source in zip(used.GW, used.source_gameweeks)):
        raise ValueError("An extension uses results from its target gameweek")

    added = rows[SNAPSHOT_KEY + ["position"]].merge(
        audit[SNAPSHOT_KEY + HISTORY_FEATURES + ACTIVITY_FEATURES],
        on=SNAPSHOT_KEY, how="left", validate="many_to_one",
    )
    pd.testing.assert_frame_equal(added[SNAPSHOT_KEY], rows[SNAPSHOT_KEY].reset_index(drop=True))
    added.index = rows.index
    expected_count = rows.prior_records.clip(upper=HISTORY_WINDOW)
    if not added.history_records_10.eq(expected_count).fillna(False).all():
        raise ValueError("Extension window disagrees with the verified history count")
    added.loc[added.position.ne("GK"), SAVE_FIELDS] = np.nan
    added.loc[~added.position.isin(THRESHOLDS), DEFENSE_FIELDS] = np.nan
    return added[HISTORY_FEATURES + ACTIVITY_FEATURES], audit
