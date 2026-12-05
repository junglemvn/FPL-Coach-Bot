"""Export the published Premier League standings for a season."""

import argparse
import json
import unicodedata

import requests


STANDINGS_URL = (
    "https://sdp-prem-prod.premier-league-prod.pulselive.com"
    "/api/v5/competitions/8/seasons/{season_start}/standings?live=false"
)
PUBLIC_TABLE_URL = "https://www.premierleague.com/en/tables/premier-league/{season}"
MAX_RESPONSE_BYTES = 512 * 1024
CLUB_COUNT = 20
MAX_MATCHES = 38


def _season_labels(season_start: int) -> tuple[str, str]:
    if type(season_start) is not int or not 1992 <= season_start <= 9998:
        raise ValueError("Invalid Premier League season start year.")
    season = f"{season_start}/{(season_start + 1) % 100:02d}"
    return season, season.replace("/", "-")


def _club_name(team: dict) -> str:
    for field in ("name", "shortName"):
        value = team.get(field)
        if not isinstance(value, str):
            continue
        name = value.strip()
        if 0 < len(name) <= 100 and not any(
            unicodedata.category(char).startswith("C") or char in "\u2028\u2029"
            for char in name
        ):
            return name
    raise ValueError("Invalid club name in the Premier League standings.")


def parse_standings(payload, season_start: int) -> dict:
    season, url_season = _season_labels(season_start)
    tables = payload.get("tables") if isinstance(payload, dict) else None
    if not isinstance(tables, list) or len(tables) != 1 or not isinstance(tables[0], dict):
        raise ValueError("Expected one Premier League standings table.")
    entries = tables[0].get("entries")
    if not isinstance(entries, list) or len(entries) != CLUB_COUNT:
        raise ValueError("Expected a complete Premier League standings table.")

    rows = []
    team_ids = set()
    club_names = set()
    positions = set()
    for entry in entries:
        team = entry.get("team") if isinstance(entry, dict) else None
        overall = entry.get("overall") if isinstance(entry, dict) else None
        if not isinstance(team, dict) or not isinstance(overall, dict):
            raise ValueError("Missing club or overall record in the Premier League standings.")

        club = _club_name(team)
        club_key = " ".join(unicodedata.normalize("NFKC", club).casefold().split())
        team_id = team.get("id")
        if type(team_id) is not int or team_id <= 0 or team_id in team_ids or club_key in club_names:
            raise ValueError("Invalid or duplicate club in the Premier League standings.")

        fields = ("position", "played", "won", "drawn", "lost", "goalsFor", "goalsAgainst", "points")
        values = [overall.get(field) for field in fields]
        if any(type(value) is not int for value in values):
            raise ValueError("Invalid numerical record in the Premier League standings.")
        position, played, won, drawn, lost, goals_for, goals_against, points = values
        if not 1 <= position <= CLUB_COUNT or position in positions:
            raise ValueError("Invalid or duplicate position in the Premier League standings.")
        if not 0 <= played <= MAX_MATCHES or min(won, drawn, lost, goals_for, goals_against) < 0:
            raise ValueError("Invalid match totals in the Premier League standings.")
        if played != won + drawn + lost or (played == 0 and (goals_for or goals_against)):
            raise ValueError("Inconsistent match totals in the Premier League standings.")

        team_ids.add(team_id)
        club_names.add(club_key)
        positions.add(position)
        rows.append({
            "position": position,
            "club": club,
            "played": played,
            "goal_difference": goals_for - goals_against,
            "points": points,
        })

    return {
        "season": season,
        "rows": sorted(rows, key=lambda row: row["position"]),
        "source_url": PUBLIC_TABLE_URL.format(season=url_season),
    }


def fetch_table(season_start: int) -> dict:
    _season_labels(season_start)
    try:
        with requests.get(
            STANDINGS_URL.format(season_start=season_start),
            headers={"Origin": "https://www.premierleague.com", "Accept": "application/json"},
            timeout=(3, 8),
            allow_redirects=False,
            stream=True,
        ) as response:
            if response.status_code != 200:
                raise RuntimeError("The Premier League standings request failed.")
            body = bytearray()
            for chunk in response.iter_content(chunk_size=16 * 1024):
                body.extend(chunk)
                if len(body) > MAX_RESPONSE_BYTES:
                    raise RuntimeError("The Premier League standings response exceeded its size limit.")
    except requests.RequestException as exc:
        raise RuntimeError("The Premier League standings request failed.") from exc
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError) as exc:
        raise ValueError("Invalid JSON in the Premier League standings response.") from exc
    return parse_standings(payload, season_start)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("season_start", type=int)
    args = parser.parse_args()
    try:
        standings = fetch_table(args.season_start)
    except (RuntimeError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(standings, allow_nan=False))


if __name__ == "__main__":
    main()
