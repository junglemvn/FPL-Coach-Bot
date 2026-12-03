"""Shared PostgreSQL transaction for full and incremental FPL captures."""

import os
from datetime import datetime
from getpass import getpass

LOCAL_CONNINFO = "host=127.0.0.1 port=5432 dbname=fpl_dev user=postgres connect_timeout=5"


def connect(*, unattended=False):
    import psycopg

    conninfo = os.environ.get("DATABASE_URL")
    if conninfo:
        return psycopg.connect(conninfo)
    if unattended:
        raise ValueError("Set DATABASE_URL and configure PGPASSFILE before running unattended.")
    return psycopg.connect(LOCAL_CONNINFO, password=getpass("PostgreSQL password for postgres: "))


def latest_capture(cursor, season):
    return cursor.execute(
        "SELECT capture_id, started_at FROM public.collection_runs "
        "WHERE season = %s ORDER BY started_at DESC, capture_id DESC LIMIT 1",
        (season,),
    ).fetchone()


def rows_with_nulls(frame, columns):
    selected = frame[columns]
    return list(selected.astype(object).where(selected.notna(), None).itertuples(index=False, name=None))


def capture_rows(tables, capture_id):
    players = tables["current_players"]
    fixtures = tables["current_fixtures"]
    snapshots = players.assign(capture_id=capture_id)
    chance = "chance_of_playing_next_round"
    snapshots[chance] = snapshots[chance].astype("Int64")
    return {
        "clubs": rows_with_nulls(tables["current_teams"], ["season", "fpl_team_id", "name"]),
        "players": rows_with_nulls(players, ["season", "fpl_player_id", "web_name"]),
        "gameweeks": rows_with_nulls(tables["current_events"], ["season", "id", "deadline_time"]),
        "fixtures": rows_with_nulls(fixtures, [
            "season", "fpl_fixture_id", "home_fpl_team_id", "away_fpl_team_id", "event", "kickoff_time",
        ]),
        "fixture_snapshots": rows_with_nulls(fixtures.assign(capture_id=capture_id), [
            "season", "fpl_fixture_id", "capture_id", "retrieved_at_utc", "event", "kickoff_time",
        ]),
        "player_snapshots": rows_with_nulls(snapshots, [
            "season", "fpl_player_id", "fpl_team_id", "capture_id", "retrieved_at_utc", "now_cost", "status", chance,
        ]),
    }


STATEMENTS = {
    "clubs": """INSERT INTO public.clubs (season, club_id, name) VALUES (%s, %s, %s)
        ON CONFLICT (season, club_id) DO UPDATE SET name = EXCLUDED.name""",
    "players": """INSERT INTO public.players (season, player_id, name) VALUES (%s, %s, %s)
        ON CONFLICT (season, player_id) DO UPDATE SET name = EXCLUDED.name""",
    "gameweeks": """INSERT INTO public.gameweeks (season, gw, deadline_at) VALUES (%s, %s, %s)
        ON CONFLICT (season, gw) DO UPDATE SET deadline_at = EXCLUDED.deadline_at""",
    "fixtures": """INSERT INTO public.fixtures
        (season, fixture_id, home_club_id, away_club_id, gw, kickoff_at) VALUES (%s, %s, %s, %s, %s, %s)
        ON CONFLICT (season, fixture_id) DO UPDATE SET home_club_id = EXCLUDED.home_club_id,
        away_club_id = EXCLUDED.away_club_id, gw = EXCLUDED.gw, kickoff_at = EXCLUDED.kickoff_at""",
    "fixture_snapshots": """INSERT INTO public.fixture_snapshots
        (season, fixture_id, capture_id, captured_at, gw, kickoff_at) VALUES (%s, %s, %s, %s, %s, %s)""",
    "player_snapshots": """INSERT INTO public.player_snapshots
        (season, player_id, club_id, capture_id, captured_at, price_tenths, status, chance_of_playing_next_round)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
    "player_performances": """INSERT INTO public.player_performances AS stored
        (season, player_id, club_id, fixture_id, mins, p_off, xg, xa)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (season, player_id, fixture_id) DO UPDATE SET
        club_id = EXCLUDED.club_id, mins = EXCLUDED.mins, p_off = EXCLUDED.p_off, xg = EXCLUDED.xg, xa = EXCLUDED.xa
        WHERE (stored.club_id, stored.mins, stored.p_off, stored.xg, stored.xa)
        IS DISTINCT FROM (EXCLUDED.club_id, EXCLUDED.mins, EXCLUDED.p_off, EXCLUDED.xg, EXCLUDED.xa)""",
}


def write_capture(connection, manifest, capture_id, rows, *, incremental=None):
    season = manifest["season"]
    started = datetime.fromisoformat(manifest["started_at_utc"])
    completed = datetime.fromisoformat(manifest["finished_at_utc"])
    with connection.transaction(), connection.cursor() as cur:
        # Both writers use the same lock so a staged delta cannot overwrite a newer capture.
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('fpl_refresh'), hashtext(%s))", (season,))
        latest = latest_capture(cur, season)
        inserted = cur.execute(
            """INSERT INTO public.collection_runs (season, capture_id, started_at, completed_at)
               VALUES (%s, %s, %s, %s) ON CONFLICT (season, capture_id) DO NOTHING RETURNING capture_id""",
            (season, capture_id, started, completed),
        ).fetchone()
        if inserted is None:
            return False
        if latest and (started, capture_id) <= (latest[1], latest[0]):
            raise ValueError("This capture is older than the latest committed capture.")
        if incremental and (latest is None or latest[0] != incremental["base_capture_id"]):
            raise ValueError("The baseline changed while collecting. Start a new incremental capture.")
        for table, statement in STATEMENTS.items():
            records = rows[table]
            if records:
                cur.executemany(statement, records)
        if incremental:
            write_incremental_receipt(cur, season, capture_id, incremental)
    return True


def write_incremental_receipt(cur, season, capture_id, run):
    from psycopg.types.json import Jsonb

    covered = run["coverage"]
    counts = dict(cur.execute(
        """SELECT fixture_id, count(*) FROM public.player_performances
           WHERE season = %s AND fixture_id = ANY(%s) GROUP BY fixture_id""",
        (season, list(covered)),
    ).fetchall())
    if counts != {fixture_id: row["player_rows"] for fixture_id, row in covered.items()}:
        raise ValueError("Stored counts disagree with validated coverage. The capture was rolled back.")
    if covered:
        cur.executemany(
            """INSERT INTO public.fixture_result_coverage AS stored (season, fixture_id, capture_id, player_rows)
               VALUES (%s, %s, %s, %s) ON CONFLICT (season, fixture_id) DO UPDATE SET
               capture_id = EXCLUDED.capture_id, player_rows = EXCLUDED.player_rows
               WHERE (stored.capture_id, stored.player_rows)
               IS DISTINCT FROM (EXCLUDED.capture_id, EXCLUDED.player_rows)""",
            [(season, fixture_id, value["capture_id"], value["player_rows"])
             for fixture_id, value in covered.items()],
        )
    if run["changes"]:
        cur.executemany(
            """INSERT INTO public.player_performance_revisions
               (season, player_id, fixture_id, capture_id, previous_observation, observation)
               VALUES (%s, %s, %s, %s, %s, %s)""",
            [(season, row["player_id"], row["fixture_id"], capture_id,
              Jsonb(previous) if previous is not None else None, Jsonb(row))
             for previous, row in run["changes"]],
        )
    cur.execute(
        """INSERT INTO public.fpl_incremental_runs (season, capture_id, base_capture_id, bulk_requests,
               player_history_requests, changed_rows, checked_fixtures, bootstrap_reconciled, elapsed_seconds)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
        (season, capture_id, run["base_capture_id"], run["bulk_requests"], run["player_history_requests"],
         len(run["changes"]), Jsonb(run["checked_fixtures"]), run["bootstrap_reconciled"], run["elapsed_seconds"]),
    )
