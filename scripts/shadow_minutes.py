"""Compare the GW14 minutes challenger with the empirical baseline in a verified local run."""

import argparse
import json
import os
from pathlib import Path

from src.fpl_minutes_shadow import minutes_shadow
from src.pipeline import PipelineError


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="Use only trusted local run artifacts, model and pickles. Write results to private storage.",
    )
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("--model", type=Path, required=True, help="Frozen challenger joblib")
    parser.add_argument("--receipt", type=Path, required=True, help="Matching development receipt JSON")
    parser.add_argument("--history", type=Path, required=True, help="Pinned EDA tables pickle")
    parser.add_argument("--settled-matches", type=Path, help="Optional settled player matches pickle for scoring")
    parser.add_argument("--output", type=Path, required=True, help="New local report JSON outside the saved run")
    args = parser.parse_args()

    run_dir, output = args.run_dir.resolve(), args.output.resolve()
    if output.is_relative_to(run_dir) or output.exists():
        parser.error("Choose a new output path outside the saved run")
    try:
        report = minutes_shadow(run_dir, args.model, args.receipt, args.history, args.settled_matches)
        rendered = json.dumps(report, indent=2, allow_nan=False)
        descriptor = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(rendered + "\n")
    except (AssertionError, AttributeError, KeyError, OSError, PipelineError, TypeError, ValueError) as exc:
        parser.exit(2, f"Minutes shadow failed: {exc}\n")
    print(f"Saved {report['forecast_rows']} target-gameweek minutes forecasts to {output}")


if __name__ == "__main__":
    main()
