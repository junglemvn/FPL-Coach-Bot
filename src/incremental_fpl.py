"""Reconcile settled fixture results from bulk gameweeks and individual history."""

from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation

from .collect_fpl import validate_references


INTEGER_STATS = ("minutes", "total_points", "starts", "saves", "bonus", "bps",
                 "goals_scored", "assists", "own_goals", "defensive_contribution")
DECIMAL_STATS = ("expected_goals", "expected_assists")
STATS = (*INTEGER_STATS, *DECIMAL_STATS)
RECONCILE_STATS = ("minutes", "total_points", "starts", "goals_scored", "assists", "own_goals",
                   "defensive_contribution", *DECIMAL_STATS)


def settled_fixtures(bootstrap, fixtures):
    checked = {event["id"] for event in bootstrap["events"]
               if event["released"] and event["finished"] and event["data_checked"]}
    return {fixture["id"]: fixture for fixture in fixtures
            if fixture["finished"] and fixture["event"] in checked}


def fixture_signature(fixture):
    return [fixture.get(field) for field in (
        "event", "team_h", "team_a", "kickoff_time", "team_h_score", "team_a_score", "stats",
    )]


def select_fixtures(settled, coverage, repair_keys, recent_weeks):
    weeks = set(sorted({f["event"] for f in settled.values()}, reverse=True)[:recent_weeks])
    gaps = {fixture_id for _, fixture_id in repair_keys}
    reasons = {}
    for fixture_id, fixture in settled.items():
        if fixture_id not in coverage:
            reasons[fixture_id] = "newly settled"
        elif fixture_id in gaps:
            reasons[fixture_id] = "coverage gap"
        elif fixture_signature(fixture) != coverage[fixture_id]["signature"]:
            reasons[fixture_id] = "fixture changed"
        elif fixture["event"] in weeks:
            reasons[fixture_id] = "recent correction check"
    return reasons


def normalize_stats(values):
    stats = {}
    for field in STATS:
        try:
            number = Decimal(str(values[field]))
        except (InvalidOperation, KeyError) as error:
            raise ValueError(f"Missing or invalid value for {field}") from error
        if not number.is_finite() or (field == "minutes" and number < 0):
            raise ValueError(f"Invalid {field}")
        if field in INTEGER_STATS:
            if number != number.to_integral_value():
                raise ValueError(f"Expected a whole number for {field}")
            stats[field] = int(number)
        else:
            stats[field] = str(number.normalize())
    return stats


def make_observation(player_id, fixture, club_id, stats, receipt):
    home, away = fixture["team_h"], fixture["team_a"]
    if club_id not in (home, away):
        raise ValueError(f"Player {player_id} has no valid club in fixture {fixture['id']}")
    return {
        "player_id": player_id,
        "fixture_id": fixture["id"],
        "club_id": club_id,
        "opponent_id": away if club_id == home else home,
        "was_home": club_id == home,
        "gw": fixture["event"],
        "kickoff_at": fixture["kickoff_time"],
        "stats": normalize_stats(stats),
        "retrieved_at_utc": receipt["retrieved_at_utc"],
        "source_file": receipt["path"],
    }


def history_observations(payload, player_id, settled, receipt):
    rows = {}
    for row in payload["history"]:
        fixture = settled.get(row["fixture"])
        if fixture is None:
            continue
        key = (player_id, fixture["id"])
        if key in rows or row.get("element", player_id) != player_id or type(row["was_home"]) is not bool:
            raise ValueError(f"Invalid or duplicate history row {key}")
        home, away = fixture["team_h"], fixture["team_a"]
        club, opponent = (home, away) if row["was_home"] else (away, home)
        if (row["opponent_team"] != opponent or row["round"] != fixture["event"]
                or row.get("kickoff_time") != fixture["kickoff_time"]
                or row.get("team_h_score") != fixture.get("team_h_score")
                or row.get("team_a_score") != fixture.get("team_a_score")):
            raise ValueError(f"History conflicts with fixture context for {key}")
        rows[key] = make_observation(player_id, fixture, club, row, receipt)
    return rows


def totals_match(rows, totals, fields):
    for field in fields:
        observed = sum((Decimal(str(row["stats"][field])) for row in rows), Decimal(0))
        reported = Decimal(str(totals[field]))
        tolerance = Decimal("0.005") * (len(rows) + 1) if field in DECIMAL_STATS else Decimal(0)
        if not reported.is_finite() or abs(observed - reported) > tolerance:
            return False
    return True


def same_observation(a, b):
    fields = ("club_id", "opponent_id", "was_home", "gw", "kickoff_at", "stats")
    return all(a[field] == b[field] for field in fields)


def explain_matches(explanation, stats):
    breakdown = explanation["stats"]
    minutes = [entry["value"] for entry in breakdown if entry["identifier"] == "minutes"]
    return (len(minutes) == 1 and minutes[0] == stats["minutes"]
            and not any(entry.get("points_modification", 0) for entry in breakdown)
            and sum(entry["points"] for entry in breakdown) == stats["total_points"])


def coverage_for(settled, rows, capture_id):
    counts = Counter(fixture_id for _, fixture_id in rows)
    result = {}
    for fixture_id, fixture in settled.items():
        if not counts[fixture_id]:
            continue
        result[fixture_id] = {
            "player_rows": counts[fixture_id],
            "capture_id": capture_id,
            "signature": fixture_signature(fixture),
        }
    return result


def collect_delta(bootstrap, fixtures, season, base_rows, base_coverage, fetch_week, fetch_player,
                  *, capture_id, previous_teams, repair_keys=(), recent_weeks=0, audit_recent=False):
    players, _ = validate_references(bootstrap, fixtures, season)
    settled = settled_fixtures(bootstrap, fixtures)
    if set(base_coverage) - settled.keys():
        raise ValueError("A previously settled fixture is no longer settled. Inspect the FPL source.")

    checked = select_fixtures(settled, base_coverage, repair_keys, recent_weeks)
    rows = base_rows.copy()
    expected = defaultdict(set)
    bulk_keys = set()
    target_weeks = {settled[f]["event"] for f in checked}
    for week in sorted(target_weeks):
        payload, receipt = fetch_week(week)
        elements = payload["elements"]
        if not elements or len({element["id"] for element in elements}) != len(elements):
            raise ValueError(f"Empty or duplicate bulk response for GW{week}")
        week_fixtures = {f["id"] for f in fixtures if f["event"] == week}
        for element in elements:
            player_id = element["id"]
            explanations = element["explain"]
            fixture_ids = [item["fixture"] for item in explanations]
            if len(set(fixture_ids)) != len(fixture_ids) or set(fixture_ids) - week_fixtures:
                raise ValueError(f"Invalid fixture explanations for player {player_id} in GW{week}")
            relevant = {(player_id, f) for f in fixture_ids if f in checked}
            if not relevant:
                continue
            bulk_keys.update(relevant)
            if len(explanations) != 1:
                existing = [rows.get((player_id, f)) for f in fixture_ids]
                correction_check = all(checked[f] == "recent correction check" for _, f in relevant)
                if (audit_recent or not correction_check or not all(existing)
                        or any(field not in element["stats"] for field in STATS)
                        or not all(explain_matches(item, row["stats"]) for item, row in zip(explanations, existing))
                        or not totals_match(existing, element["stats"], STATS)):
                    expected[player_id].update(relevant)
                continue
            key = next(iter(relevant))
            fixture = settled[key[1]]
            club = players.get(player_id, {}).get("team")
            stats = element["stats"]
            if (audit_recent or club not in (fixture["team_h"], fixture["team_a"])
                    or previous_teams.get(player_id) != club
                    or (key in rows and rows[key]["club_id"] != club)
                    or any(stats.get(field) is None for field in STATS)
                    or not explain_matches(explanations[0], stats)):
                expected[player_id].add(key)
            else:
                rows[key] = make_observation(player_id, fixture, club, stats, receipt)

    for key in base_rows.keys() - bulk_keys:
        if key[1] in checked:
            expected[key[0]].add(key)

    # A player eligible for a reviewed fixture may have a missing bulk explanation.
    # Individual history determines whether a row exists, including registration changes.
    checked_by_club = defaultdict(set)
    for fixture_id in checked:
        for side in ("team_h", "team_a"):
            checked_by_club[settled[fixture_id][side]].add(fixture_id)
    for player_id, player in players.items():
        if any((player_id, f) not in bulk_keys for f in checked_by_club[player["team"]]):
            expected.setdefault(player_id, set())

    fetched = set()

    def replace_from_history(player_id, required):
        payload, receipt = fetch_player(player_id)
        observations = history_observations(payload, player_id, settled, receipt)
        # A missing historical row would require a separately reconciled removal.
        known = known_by_player[player_id]
        if (required | known) - observations.keys():
            raise ValueError(f"Individual history is missing an expected fixture for player {player_id}")
        for key, row in observations.items():
            rows[key] = row
        fetched.add(player_id)

    known_by_player = defaultdict(set)
    for key in base_rows:
        known_by_player[key[0]].add(key)
    for player_id, required in sorted(expected.items()):
        replace_from_history(player_id, required)

    # When a live round is underway, bootstrap counts include provisional results.
    comparable = not any(f["id"] not in settled and f["started"] for f in fixtures)
    if comparable:
        histories = defaultdict(list)
        for row in rows.values():
            histories[row["player_id"]].append(row)
        for player_id, player in players.items():
            if not totals_match(histories[player_id], player, RECONCILE_STATS):
                if player_id not in fetched:
                    replace_from_history(player_id, set())
        histories.clear()
        for row in rows.values():
            histories[row["player_id"]].append(row)
        if any(not totals_match(histories[pid], player, RECONCILE_STATS) for pid, player in players.items()):
            raise ValueError("Merged settled history differs from the compatible bootstrap totals.")

    included_clubs = defaultdict(set)
    scores = Counter()
    changes = []
    for key, row in sorted(rows.items()):
        included_clubs[key[1]].add(row["club_id"])
        scores[key[1], row["club_id"]] += row["stats"]["goals_scored"]
        scores[key[1], row["opponent_id"]] += row["stats"]["own_goals"]
        previous = base_rows.get(key)
        if previous is None or not same_observation(previous, row) or key in repair_keys:
            changes.append((previous, row))
        else:
            rows[key] = previous
    for fixture_id, fixture in settled.items():
        if included_clubs[fixture_id] != {fixture["team_h"], fixture["team_a"]}:
            raise ValueError(f"Fixture {fixture_id} does not have results for both clubs.")
        if any(scores[fixture_id, fixture[f"team_{side}"]] != fixture[f"team_{side}_score"]
               for side in ("h", "a")):
            raise ValueError(f"Player goals do not reconcile to the score of fixture {fixture_id}.")
    coverage = coverage_for(settled, rows, capture_id)
    revised = {row["fixture_id"] for _, row in changes}
    for fixture_id, old in base_coverage.items():
        if fixture_id not in checked and fixture_id not in revised:
            coverage[fixture_id] = old
    return {
        "rows": rows,
        "changes": changes,
        "coverage": coverage,
        "checked_fixtures": checked,
        "bulk_requests": len(target_weeks),
        "player_history_requests": len(fetched),
        "bootstrap_reconciled": comparable,
    }
