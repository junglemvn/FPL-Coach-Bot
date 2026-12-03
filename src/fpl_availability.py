"""Historical FPL status features sourced from dated bootstrap snapshots."""

from datetime import datetime, timedelta, timezone
from hashlib import sha1, sha256
import json
import lzma
from pathlib import Path

import numpy as np
import pandas as pd

from .data_preparation import MATCH_KEY, require_keys


SNAPSHOT_KEY = ["season", "GW", "prediction_cutoff"]
STATUS_FEATURES = {
    "a": "available", "d": "doubtful", "i": "injured",
    "s": "suspended", "u": "unavailable", "n": "ineligible",
}
AVAILABILITY_FEATURES = [f"fpl_status_{label}" for label in STATUS_FEATURES.values()]
ARCHIVE_REVISION = "f1d1fcd6b37d2d23202cbacd7566891156168882"
ARCHIVE_URL = f"https://github.com/Randdalf/fplcache/tree/{ARCHIVE_REVISION}"


def snapshot_time_bound(archive_path):
    """The UTC cache path has minute precision, so use the end of that minute."""
    root, year, month, day, time = archive_path.split("/")
    if root != "cache" or not time.endswith(".json.xz"):
        raise ValueError(f"Unrecognised FPL archive path: {archive_path}")
    hour, minute = time[:2], time[2:4]
    stamp = datetime(
        int(year), int(month), int(day), int(hour), int(minute), tzinfo=timezone.utc,
    )
    return pd.Timestamp(stamp + timedelta(minutes=1))


def _read_bootstrap(path, git_blob):
    compressed = path.read_bytes()
    header = f"blob {len(compressed)}\0".encode("ascii")
    if sha1(header + compressed).hexdigest() != git_blob:
        raise ValueError(f"Source blob digest differs for {path.name}")
    return json.loads(lzma.decompress(compressed))


def read_archived_availability(snapshot_dir, plan, deadlines):
    """Validate a pinned snapshot per development gameweek and return dated player statuses."""
    require_keys(deadlines, SNAPSHOT_KEY, "development cutoff calendar")
    if plan["archive_revision"] != ARCHIVE_REVISION:
        raise ValueError("Historical availability archive revision differs from the pinned source")
    capture_dir = Path(snapshot_dir)
    planned = pd.DataFrame.from_records(plan["captures"]).rename(columns={
        "gameweek": "GW", "cutoff": "prediction_cutoff",
    })
    planned["prediction_cutoff"] = pd.to_datetime(planned.prediction_cutoff, utc=True)
    require_keys(planned, SNAPSHOT_KEY, "availability snapshot plan")
    planned = deadlines.merge(planned, on=SNAPSHOT_KEY, how="outer",
                             validate="one_to_one", indicator=True)
    if not planned.pop("_merge").eq("both").all():
        raise ValueError("Snapshot plan differs from the development cutoff calendar")

    audited, sources = [], []
    for row in planned.itertuples(index=False):
        stamp = snapshot_time_bound(row.path)
        if stamp >= row.prediction_cutoff:
            raise ValueError("Availability capture crosses its prediction cutoff")
        path = capture_dir / f"{row.git_blob}.json.xz"
        if not path.is_file():
            audited.append({**row._asdict(), "captured_before": stamp,
                            "source_state": "payload_missing"})
            continue
        payload = _read_bootstrap(path, row.git_blob)
        event_deadlines = {
            int(event["id"]): pd.Timestamp(event["deadline_time"])
            for event in payload["events"]
        }
        if event_deadlines[1].year != int(row.season[:4]) or row.GW not in event_deadlines:
            raise ValueError(f"Wrong FPL season or gameweek in {row.path}")
        event_deadline = event_deadlines[row.GW]
        safe = stamp < event_deadline
        audited.append({
            **row._asdict(), "captured_before": stamp, "archived_deadline": event_deadline,
            "source_state": "eligible" if safe else "after_archived_deadline",
        })
        if not safe:
            continue

        roster = pd.DataFrame.from_records(payload["elements"])
        fields = ["id", "team", "status", "news_added"]
        roster = roster[fields].rename(columns={
            "id": "fpl_player_id", "team": "snapshot_team_id", "status": "availability_status",
        })
        require_keys(roster, ["fpl_player_id"], f"FPL roster {row.path}")
        news_at = pd.to_datetime(roster.pop("news_added"), utc=True, format="ISO8601")
        valid_code = roster.availability_status.isin(STATUS_FEATURES)
        roster["availability_status"] = roster.availability_status.where(
            valid_code & (news_at.isna() | news_at.le(stamp)),
        ).astype("string")
        sources.append(roster.assign(season=row.season, GW=row.GW,
                                     prediction_cutoff=row.prediction_cutoff))

    if not sources:
        raise ValueError("No eligible FPL bootstrap payloads were found")
    return pd.concat(sources, ignore_index=True), pd.DataFrame(audited)


def attach_availability(rows, roster):
    """Attach the same observed status to each fixture at that player's gameweek cutoff."""
    require_keys(rows, MATCH_KEY, "availability target rows")
    key = [*SNAPSHOT_KEY, "fpl_player_id"]
    require_keys(roster, key, "dated FPL roster")
    joined = rows[[*key, "fpl_team_id"]].merge(
        roster, on=key, how="left", validate="many_to_one",
    )
    pd.testing.assert_frame_equal(joined[key], rows[key].reset_index(drop=True))
    joined.index = rows.index
    same_team = joined.snapshot_team_id.eq(joined.fpl_team_id).fillna(False)
    status = joined.availability_status.where(same_team).astype("string")
    features = pd.DataFrame(index=rows.index)
    for code, name in STATUS_FEATURES.items():
        features[f"fpl_status_{name}"] = status.eq(code).to_numpy(dtype=float, na_value=np.nan)
    audit = pd.DataFrame({
        "availability_status": status,
        "snapshot_player_found": joined.snapshot_team_id.notna(),
        "snapshot_team_matches": same_team,
    }, index=rows.index)
    return features, audit


def prepare_availability_artifact(model_dir, snapshot_dir):
    """Export historical availability separately from the existing feature views."""
    model_dir, snapshot_dir = Path(model_dir), Path(snapshot_dir)
    plan_path = snapshot_dir / "manifest.json"
    plan = json.loads(plan_path.read_text())
    model_path = model_dir / "fpl_model_data.pkl"
    history_manifest = model_dir / "fpl_boosting_feature_experiments_v2_manifest.json"
    history_columns = json.loads(history_manifest.read_text())["encoded_predictors"]["history_a"]
    rows = pd.read_pickle(model_path)["development"]
    calendar = rows[SNAPSHOT_KEY].drop_duplicates()
    source, capture_audit = read_archived_availability(snapshot_dir, plan, calendar)
    features, row_audit = attach_availability(rows, source)
    keyed = rows[MATCH_KEY].join(row_audit[["availability_status"]]).join(features)
    output = model_dir / "fpl_boosting_availability_v3.pkl"
    pd.to_pickle({
        "rows": keyed,
        "row_audit": rows[MATCH_KEY].join(row_audit),
        "capture_audit": capture_audit,
    }, output)
    known = row_audit.availability_status.notna()
    summary = rows.assign(status_known=known).groupby("season").status_known.agg(
        rows="size", status_known="sum",
    )
    summary["unknown"] = summary.rows - summary.status_known
    manifest = {
        "schema_version": "fpl_boosting_availability_v3",
        "archive_url": ARCHIVE_URL,
        "archive_revision": ARCHIVE_REVISION,
        "capture_plan_sha256": sha256(plan_path.read_bytes()).hexdigest(),
        "model_data_sha256": sha256(model_path.read_bytes()).hexdigest(),
        "history_manifest_sha256": sha256(history_manifest.read_bytes()).hexdigest(),
        "feature_code_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
        "artifact_sha256": sha256(output.read_bytes()).hexdigest(),
        "raw_field": "availability_status",
        "encoded_predictors": AVAILABILITY_FEATURES,
        "history_plus_availability_predictors": [*history_columns, *AVAILABILITY_FEATURES],
        "coverage": summary.to_dict(orient="index"),
        "join_policy": "season-scoped element ID and matching FPL team at the gameweek cutoff",
        "timing_rule": "archive minute upper bound strictly before model cutoff and FPL deadline",
    }
    output.with_name(f"{output.stem}_manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n",
    )
    return keyed, capture_audit, summary
