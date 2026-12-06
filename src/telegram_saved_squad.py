"""Store confirmed Telegram squads and restore their slots against a fresh roster."""

import asyncio
import logging
import re
from collections import Counter

from .telegram_screenshot import POSITIONS, validate_squad
from .telegram_squad_entry import blank_players

logger = logging.getLogger(__name__)


class SavedSquadUnavailable(RuntimeError):
    """The saved-squad database could not complete an operation."""


def _validate_key(user_id, season):
    if type(user_id) is not int or not 0 < user_id <= 2**63 - 1:
        raise ValueError("Invalid Telegram user ID.")
    years = re.fullmatch(r"([0-9]{4})_([0-9]{4})", season) if isinstance(season, str) else None
    if years is None or not 0 < int(years[1]) == int(years[2]) - 1:
        raise ValueError("Invalid FPL season.")


def _validate_player_ids(player_ids):
    if (
        not isinstance(player_ids, (list, tuple))
        or len(player_ids) != 15
        or any(type(player_id) is not int or not 0 < player_id <= 2**31 - 1 for player_id in player_ids)
        or len(set(player_ids)) != 15
    ):
        raise ValueError("A saved squad must contain 15 distinct valid FPL player IDs.")


def saved_player_ids(players):
    """Extract the confirmed players in pitch order, preserving order within each position."""
    validate_squad(players)
    player_ids = [row["fpl_player_id"] for position, _ in POSITIONS for row in players
                  if row["position"] == position]
    _validate_player_ids(player_ids)
    return player_ids


def restore_saved_players(player_ids, roster):
    """Resolve saved slots using current positions and clubs, with no selling prices."""
    _validate_player_ids(player_ids)
    roster_by_id = {row["fpl_player_id"]: row for row in roster}
    players = blank_players()
    clubs = Counter()
    for index, (player_id, slot) in enumerate(zip(player_ids, players, strict=True)):
        row = roster_by_id.get(player_id, {})
        club = row.get("fpl_team_id")
        if (
            row.get("removed") is True
            or row.get("position") != slot["position"]
            or (club is not None and clubs[club] >= 3)
        ):
            slot["ocr_label"] = row.get("web_name") or f"#{player_id}"
            continue
        players[index] = {**row, "selling_price": None}
        if club is not None:
            clubs[club] += 1
    return players


def _query(database_url, statement, params, *, fetch):
    import psycopg

    with psycopg.connect(database_url, connect_timeout=3) as connection:
        connection.execute("SET LOCAL statement_timeout = '3s'")
        cursor = connection.execute(statement, params)
        if fetch:
            return cursor.fetchone()[0]


async def _run(database_url, statement, params, *, fetch):
    if database_url:
        try:
            return await asyncio.to_thread(_query, database_url, statement, params, fetch=fetch)
        except Exception as error:
            logger.warning("Telegram saved squad database operation failed (%s)", type(error).__name__)
    raise SavedSquadUnavailable("Saved squads are temporarily unavailable.")


async def save_squad(database_url: str | None, user_id: int, season: str, player_ids: list[int]) -> None:
    """Insert or replace the saved squad for a Telegram user and FPL season."""
    _validate_key(user_id, season)
    _validate_player_ids(player_ids)
    await _run(
        database_url,
        "SELECT fpl_telegram_squads.save_squad(%s::bigint, %s::text, %s::integer[])",
        (user_id, season, list(player_ids)),
        fetch=False,
    )


async def load_squad(database_url: str | None, user_id: int, season: str) -> list[int] | None:
    """Load the saved player IDs for a Telegram user and FPL season, if present."""
    _validate_key(user_id, season)
    player_ids = await _run(
        database_url,
        "SELECT fpl_telegram_squads.load_squad(%s::bigint, %s::text)",
        (user_id, season),
        fetch=True,
    )
    if player_ids is None:
        return None
    try:
        _validate_player_ids(player_ids)
    except ValueError:
        logger.warning("Telegram saved squad database returned invalid player IDs")
    else:
        return list(player_ids)
    raise SavedSquadUnavailable("Saved squads are temporarily unavailable.")


async def delete_squad(database_url: str | None, user_id: int, season: str) -> bool:
    """Delete a saved squad and report whether a row was deleted."""
    _validate_key(user_id, season)
    deleted = await _run(
        database_url,
        "SELECT fpl_telegram_squads.delete_squad(%s::bigint, %s::text)",
        (user_id, season),
        fetch=True,
    )
    if type(deleted) is not bool:
        raise SavedSquadUnavailable("Saved squads are temporarily unavailable.")
    return deleted
