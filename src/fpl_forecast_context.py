"""Point-in-time playing chance and Premier League schedule context."""

from pathlib import Path

import numpy as np
import pandas as pd

from .boosting_features import FIXTURE_KEY, _eligible, _ordered_history
from .data_preparation import MATCH_KEY, require_keys
from .fpl_availability import SNAPSHOT_KEY, _read_bootstrap


CHANCE_FEATURES = ["fpl_chance_of_playing"]
REST_FEATURES = ["club_days_since_match", "club_matches_last_14_days"]
CHANCE_VALUES = {0, 25, 50, 75, 100}


def _round_chances(elements, events, gameweek):
    target = next(event for event in events if event["id"] == gameweek)
    if target.get("is_next") is True:
        field = "chance_of_playing_next_round"
    elif target.get("is_current") is True:
        field = "chance_of_playing_this_round"
    else:
        return pd.Series(np.nan, index=elements.index)
    chance = pd.to_numeric(elements[field], errors="raise")
    if not chance.dropna().isin(CHANCE_VALUES).all():
        raise ValueError("Unexpected published FPL playing chance")
    return chance.astype(float)


def archived_playing_chances(rows, availability_status, capture_audit, snapshot_dir):
    """Read the matching round's chance from already verified roster snapshots."""
    if not availability_status.index.equals(rows.index):
        raise ValueError("Availability status and target rows have different indices")
    keys = [*SNAPSHOT_KEY, "fpl_player_id"]
    parts = []
    for stamp in capture_audit.loc[capture_audit.source_state.eq("eligible")].itertuples():
        payload = _read_bootstrap(
            Path(snapshot_dir) / f"{stamp.git_blob}.json.xz", stamp.git_blob
        )
        elements = pd.DataFrame.from_records(payload["elements"])
        part = pd.DataFrame(
            {
                "fpl_player_id": elements.id,
                "fpl_chance_of_playing": _round_chances(
                    elements, payload["events"], stamp.GW
                ),
            }
        ).assign(
            season=stamp.season, GW=stamp.GW, prediction_cutoff=stamp.prediction_cutoff
        )
        parts.append(part)
    if not parts:
        return pd.DataFrame(np.nan, index=rows.index, columns=CHANCE_FEATURES)
    rates = pd.concat(parts, ignore_index=True)
    require_keys(rates, keys, "round-matched FPL playing chances")
    joined = rows[keys].merge(rates, on=keys, how="left", validate="many_to_one")
    pd.testing.assert_frame_equal(joined[keys], rows[keys].reset_index(drop=True))
    return (
        joined[CHANCE_FEATURES]
        .set_axis(rows.index)
        .where(availability_status.notna(), axis=0)
    )


def club_rest_features(rows, fixtures, result_delay_hours):
    """Use same-season completed EPL fixtures available before each gameweek cutoff."""
    require_keys(rows, MATCH_KEY, "schedule feature targets")
    require_keys(fixtures, FIXTURE_KEY, "schedule fixture source")
    completed = fixtures.loc[fixtures.finished]
    cols = [*FIXTURE_KEY, "kickoff_time"]
    sources = pd.concat(
        [
            completed[[*cols, "event", f"{side}_fpl_team_id"]].rename(
                columns={"event": "GW", f"{side}_fpl_team_id": "fpl_team_id"},
            )
            for side in ("home", "away")
        ],
        ignore_index=True,
    )
    sources = _ordered_history(sources, pd.Timedelta(hours=result_delay_hours))
    output = []
    for (season, gw, cutoff), group in rows.groupby(SNAPSHOT_KEY, sort=False):
        matches = _eligible(sources[season], gw, cutoff)
        latest = matches.groupby("fpl_team_id").kickoff_time.max()
        fortnight = matches.loc[matches.kickoff_time.ge(cutoff - pd.Timedelta(days=14))]
        count = fortnight.groupby("fpl_team_id").size()
        output.append(
            pd.DataFrame(
                {
                    "club_days_since_match": (
                        cutoff - group.fpl_team_id.map(latest)
                    ).dt.total_seconds()
                    / 86400,
                    "club_matches_last_14_days": group.fpl_team_id.map(count)
                    .fillna(0)
                    .astype(float),
                },
                index=group.index,
            )
        )
    return pd.concat(output).reindex(rows.index)
