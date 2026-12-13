"""Run the private, local FPL recommendation pipeline."""

import argparse
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parent
sys.dont_write_bytecode = True


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("check", "run"):
        entry = commands.add_parser(command)
        entry.add_argument("--mode", choices=("offline", "live", "postgres"), default="offline")
        entry.add_argument("--season")
        entry.add_argument("--gameweek", type=int)
        entry.add_argument("--horizon", type=int)
        entry.add_argument("--snapshot", type=Path)
        entry.add_argument("--history", type=Path)
        entry.add_argument("--capture-id", help="Use a saved capture in offline or PostgreSQL mode")
        entry.add_argument("--selection", choices=("fresh", "manage"))
        entry.add_argument("--state", type=Path, help="Saved manager state for the file backend")
        entry.add_argument("--manager-backend", choices=("file", "postgres"), default="file")
        entry.add_argument("--manager-id")
        entry.add_argument("--policy", choices=("max_expected", "defender_diversified"))
        entry.add_argument("--banked-free-transfers", action="store_true",
                           help="In manage mode, search bundles using all available free transfers")
        entry.add_argument("--require-history-through", type=int)
        scope = entry.add_mutually_exclusive_group()
        scope.add_argument("--preview", action="store_true")
        scope.add_argument("--replay", action="store_true")
        entry.add_argument("--dry-run", action="store_true")
        entry.add_argument("--allow-incumbent", action="store_true")
        entry.add_argument("--solver-time-limit", type=float)
    commands.add_parser("verify").add_argument("--run-dir", type=Path, required=True)
    apply = commands.add_parser("apply")
    apply.add_argument("--run-dir", type=Path, required=True)
    apply.add_argument("--manager-id", required=True)
    apply.add_argument("--expected-state-version", type=int, required=True)
    apply.add_argument("--gameweek", type=int, required=True)
    apply.add_argument("--decision-id", required=True)
    apply.add_argument("--manager-backend", choices=("file", "postgres"),
                       help="Require this backend to match the verified recommendation")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    # Find missing runtime modules before importing the forecasting pipeline.
    from src.pipeline_checks import PipelineError, dependency_versions

    try:
        if args.command in {"check", "run"}:
            args.runtime = dependency_versions(ROOT / "requirements-runtime.lock")
        from src.pipeline import dispatch

        return dispatch(ROOT, args)
    except PipelineError as error:
        print(f"{error.stage}: {error}", file=sys.stderr)
        return error.code
    except (OSError, ImportError) as error:
        print(f"Startup: {error}", file=sys.stderr)
        return 5


if __name__ == "__main__":
    sys.exit(main())
