"""Export the forecast target from the capture just committed by this job."""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path

from src.collect_fpl import DEFAULT_SEASON, ROOT, capture_directory
from src.refresh_fpl_incremental import read_manifest


def main():
    root = capture_directory(ROOT, DEFAULT_SEASON, "capture").parent
    captures = sorted(path for path in root.iterdir() if path.is_dir())
    capture = captures[-1]
    manifest = read_manifest(capture)
    origin = datetime.fromisoformat(manifest["finished_at_utc"])
    bootstrap = json.loads((capture / "bootstrap-static.json").read_text())
    future = sorted(
        (datetime.fromisoformat(event["deadline_time"]), event["id"])
        for event in bootstrap["events"] if datetime.fromisoformat(event["deadline_time"]) > origin
    )
    if not future:
        print("No upcoming deadline in this season.")
        return
    deadline, target = future[0]
    if target < 2 or deadline <= datetime.now(timezone.utc):
        print("No eligible forecast target for this capture.")
        return
    checked = {row["id"] for row in bootstrap["events"]
               if row["released"] and row["finished"] and row["data_checked"]}
    fixtures = json.loads((capture / "fixtures.json").read_text())
    if any(
        fixture["event"] is not None and fixture["event"] < target
        and (fixture["event"] not in checked or not fixture["finished"] or not fixture["kickoff_time"]
             or datetime.fromisoformat(fixture["kickoff_time"]) + timedelta(hours=24) >= origin)
        for fixture in fixtures
    ) or not set(range(1, target)) <= checked:
        print(f"GW{target} forecast is waiting for settled history and the 24-hour cutoff.")
        return
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as outputs:
        outputs.write(f"capture_id={capture.name}\ngameweek={target}\n")
    print(f"Selected capture {capture.name} for GW{target}.")


if __name__ == "__main__":
    main()
