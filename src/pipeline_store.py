"""Atomic file receipts, versioned observations, and local manager state."""

from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import fcntl
import json
import math
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def json_value(value):
    if hasattr(value, "item"):
        return json_value(value.item())
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, datetime):
        return None if str(value) == "NaT" else value.isoformat()
    if type(value).__name__ in {"NAType", "NaTType"}:
        return None
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(key): json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_value(item) for item in value]
    return value


def atomic_write(path, writer):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as file:
        temp = Path(file.name)
        try:
            writer(file)
            file.flush()
            os.fsync(file.fileno())
            file.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def write_json(path, payload):
    data = (json.dumps(json_value(payload), indent=2, allow_nan=False) + "\n").encode()
    atomic_write(path, lambda file: file.write(data))


def read_json(path):
    return json.loads(path.read_text())


@contextmanager
def locked(directory):
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".lock").open("a") as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        yield


def safe_name(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", value):
        raise ValueError(f"Invalid local identifier: {value!r}")
    return value


@dataclass(frozen=True)
class StateRecord:
    manager_id: str
    season: str
    state_version: int
    next_GW: int
    purchases: tuple
    bank_tenths: int
    free_transfers: int

    def __post_init__(self):
        safe_name(self.manager_id)
        safe_name(self.season)
        for value, minimum in ((self.state_version, 0), (self.next_GW, 1),
                               (self.bank_tenths, 0), (self.free_transfers, 0)):
            if type(value) is not int or value < minimum:
                raise ValueError("Invalid state version, gameweek, bank or transfer balance")
        if self.next_GW > 39 or self.free_transfers > 5:
            raise ValueError("Invalid gameweek or free-transfer balance")
        if (len(self.purchases) != 15 or len({p for p, _ in self.purchases}) != 15
                or any(type(p) is not int or type(price) is not int or min(p, price) <= 0
                       for p, price in self.purchases)):
            raise ValueError("Manager state requires 15 distinct IDs and integer purchase prices")

    @property
    def holdings(self):
        from .fpl_manager import ManagerState

        return ManagerState(self.purchases, self.bank_tenths, self.free_transfers)

    def serialize(self):
        return {"schema_version": 1, **asdict(self)}


def state_record(payload):
    fields = StateRecord.__dataclass_fields__
    if payload.get("schema_version") != 1:
        raise ValueError("Unknown manager-state schema")
    data = {key: payload[key] for key in fields}
    data["purchases"] = tuple(sorted(tuple(pair) for pair in data["purchases"]))
    return StateRecord(**data)


def parse_state(payload, manager_id, season, target):
    if "state" in payload:
        frozen = payload["state"]
        if payload["GW"] != target - 1:
            raise ValueError("Frozen decision is from the wrong previous gameweek")
        state = StateRecord(
            manager_id or "local", season, 0, target,
            tuple(sorted(tuple(pair) for pair in frozen["purchases"])),
            frozen["bank"], frozen["free_transfers"],
        )
    else:
        state = state_record(payload)
    if ((manager_id is not None and state.manager_id != manager_id)
            or state.season != season or state.next_GW != target):
        raise ValueError("Manager state belongs to a different manager, season or gameweek")
    return state


def read_state(path, manager_id, season, target):
    return parse_state(read_json(path), manager_id, season, target)

def merge_history(previous, incoming):
    """Compare official values by native key and retain retrieval evidence separately."""
    from .data_preparation import MATCH_KEY, require_keys
    from .pipeline_inputs import COUNT_FIELDS
    import pandas as pd

    require_keys(incoming, MATCH_KEY, "history batch")
    old, new = previous.set_index(MATCH_KEY), incoming.set_index(MATCH_KEY)
    common = new.index.intersection(old.index)
    columns = (set(COUNT_FIELDS) - {"round"}).union(
        column for column in new.columns if column.startswith("expected_")
    ).union({"was_home", "kickoff_time", "influence", "creativity", "threat", "ict_index"})
    values = sorted(columns.intersection(set(old.columns) | set(new.columns)))
    left = old.reindex(index=common, columns=values)
    right = new.reindex(index=common, columns=values)
    equal = left.eq(right).fillna(False) | (left.isna() & right.isna())
    revised = common[~equal.all(axis=1)]
    inserted = new.index.difference(old.index)
    unchanged = common.difference(revised)
    current = pd.concat([old.loc[~old.index.isin(new.index)], new]).reset_index()
    changes = {
        "inserted": new.loc[inserted].reset_index(), "officially_revised_before": old.loc[revised].reset_index(),
        "officially_revised_after": new.loc[revised].reset_index(),
        "unchanged": new.loc[unchanged].reset_index()[MATCH_KEY],
    }
    return current, changes


def read_history_version(directory, receipt):
    import pandas as pd

    from .fpl_final_pipeline import file_digest

    path = directory / f"{safe_name(receipt['run_id'])}.pkl"
    if file_digest(path) != receipt["sha256"]:
        raise OSError(f"History snapshot checksum differs: {path}")
    return pd.read_pickle(path)


def known_history_omissions(directory, snapshot, old, incoming_keys, eligible_fixtures, origin):
    """Find missing eligible keys using the latest observation known by the origin."""
    import pandas as pd

    from .data_preparation import MATCH_KEY
    from .pipeline_inputs import FIXTURE_KEY

    missing = old.loc[~old.index.isin(incoming_keys)].reset_index().merge(
        eligible_fixtures[FIXTURE_KEY], on=FIXTURE_KEY, validate="many_to_one",
    )
    known = missing.retrieved_at_utc.le(origin) & missing.fixture_finished.eq(True).fillna(False)
    unresolved = pd.MultiIndex.from_frame(missing.loc[~known, MATCH_KEY])
    observations = [missing.loc[known]]
    # The canonical view may hold a later revision. Recover any earlier dated version from its receipts.
    while len(unresolved) and snapshot:
        received = snapshot["received"]
        dated = received.retrieved_at_utc.le(origin) & received.fixture_finished.eq(True).fillna(False)
        observations.append(received.loc[dated & pd.MultiIndex.from_frame(received[MATCH_KEY]).isin(unresolved)])
        parent = snapshot["previous"]
        snapshot = read_history_version(directory, parent) if parent else None
    return (pd.concat(observations, ignore_index=True)
            .sort_values("retrieved_at_utc", ascending=False, kind="stable")
            .drop_duplicates(MATCH_KEY))


@contextmanager
def stage_history(directory, incoming, source, run_id, eligible_fixtures, origin):
    """Hold the history lock through acceptance and publish a version at successful exit."""
    import pandas as pd

    from .data_preparation import MATCH_KEY
    from .fpl_final_pipeline import file_digest

    with locked(directory):
        pointer = directory / "current.json"
        head = read_json(pointer) if pointer.exists() else None
        previous = read_history_version(directory, head) if head else None
        canonical = previous["canonical"] if previous else incoming.iloc[:0]
        current, changes = merge_history(canonical, incoming)
        # Receiving an older batch again must not roll the canonical view back.
        prior = canonical.set_index(MATCH_KEY)
        merged = current.set_index(MATCH_KEY)
        shared = prior.index.intersection(merged.index)
        keep = shared[prior.loc[shared].retrieved_at_utc.gt(merged.loc[shared].retrieved_at_utc)]
        if len(keep):
            merged = pd.concat([merged.drop(keep), prior.loc[keep]])
        counts = {"inserted": len(changes["inserted"]), "unchanged": len(changes["unchanged"]),
                  "officially_revised": len(changes["officially_revised_after"]),
                  "older_observations_preserved": len(keep)}
        details = {"previous_run_id": head["run_id"] if head else None, "change_counts": counts}
        omissions = known_history_omissions(
            directory, previous, prior, pd.MultiIndex.from_frame(incoming[MATCH_KEY]), eligible_fixtures, origin,
        )
        yield omissions, details
        version = directory / f"{safe_name(run_id)}.pkl"
        snapshot = {"canonical": merged.reset_index(), "received": incoming, "changes": changes,
                    "source": source, "previous": head}
        atomic_write(version, lambda file: pd.to_pickle(snapshot, file))
        write_json(pointer, {"run_id": run_id, "sha256": file_digest(version)})


def current_state_file(runtime_dir, manager_id, season):
    return runtime_dir / "state" / safe_name(manager_id) / safe_name(season) / "current.json"


def apply_state(runtime_dir, before, proposed, *, run_id, decision_id, manager_id, expected, target):
    """Commit state with one atomic pointer update, retaining immutable decision receipts."""
    safe_name(decision_id)
    if proposed.manager_id != manager_id or proposed.next_GW != target + 1:
        raise ValueError("Recommendation manager or target gameweek differs from apply request")
    prior_version = before.state_version if before else 0
    if expected != prior_version or proposed.state_version != prior_version + 1:
        raise ValueError("Expected prior version differs from the recommendation")
    path = current_state_file(runtime_dir, manager_id, proposed.season)
    with locked(path.parent):
        current = read_json(path) if path.exists() else None
        if current:
            version = state_record(current).state_version
            for index in range(version, 0, -1):
                saved_path = path.parent / f"state_{index}.json"
                if not saved_path.exists():
                    continue
                saved = read_json(saved_path)
                if saved.get("run_id") == run_id or saved.get("decision_id") == decision_id:
                    if saved.get("run_id") == run_id and saved.get("decision_id") == decision_id:
                        return False
                    raise ValueError("Decision ID or recommendation was already committed")
            if state_record(current) != before:
                raise ValueError("Committed manager state changed since this recommendation")
        elif before:
            baseline = path.parent / f"state_{before.state_version}.json"
            if baseline.exists() and state_record(read_json(baseline)) != before:
                raise ValueError("An existing manager baseline conflicts with this recommendation")
            write_json(baseline, before.serialize())
        version_file = path.parent / f"state_{proposed.state_version}.json"
        payload = {**proposed.serialize(), "run_id": run_id, "decision_id": decision_id,
                   "applied_at_utc": utc_now()}
        write_json(version_file, payload)
        write_json(path, payload)
        return True
