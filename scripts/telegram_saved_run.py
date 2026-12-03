"""Export a verified saved run as JSON using the FPL pipeline environment."""

import argparse
import csv
import json
from pathlib import Path

from src.pipeline import verify_run
from src.telegram_advice import publish_advice


def player_names_for_run(run_dir: Path, recommendation: dict) -> dict:
    player_names = {player["fpl_player_id"]: player["web_name"] for player in recommendation["squad"]}

    # A sold player is absent from the recommended squad but present in the verified hold lineup.
    outgoing = set(recommendation["transfers_out"])
    if outgoing:
        with (run_dir / "selection/hold_lineups.csv").open(encoding="utf-8", newline="") as source:
            for row in csv.DictReader(source):
                player_id = int(row["fpl_player_id"])
                if player_id in outgoing:
                    player_names[player_id] = row["web_name"]
        if not outgoing.issubset(player_names):
            raise ValueError("Saved hold lineup is missing a transferred player's name")

    return player_names


def read_saved_run(run_dir: Path) -> dict:
    _, recommendation, _, _ = verify_run(run_dir)
    return {"recommendation": recommendation, "player_names": player_names_for_run(run_dir, recommendation)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("--publish-dir", type=Path, help="Publish a compact summary to this private advice directory")
    args = parser.parse_args()
    run_dir = args.run_dir.resolve()
    if args.publish_dir is None:
        print(json.dumps(read_saved_run(run_dir)))
        return

    destination = args.publish_dir.resolve()
    if destination == run_dir or run_dir in destination.parents:
        parser.error("The publication directory must be outside the verified run directory")
    manifest, recommendation, before, _ = verify_run(run_dir)
    if before is None or manifest["configuration"].get("manager_backend") != "postgres":
        parser.error("Publishing requires a verified managed run with the PostgreSQL manager backend")
    names = player_names_for_run(run_dir, recommendation)
    print(publish_advice(destination, before.serialize(), recommendation, names))


if __name__ == "__main__":
    main()
