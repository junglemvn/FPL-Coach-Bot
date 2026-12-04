"""Present FPL player stats and rankings from a verified saved run."""

import asyncio
import logging
import re
from datetime import datetime, timezone
from subprocess import SubprocessError

from telegram.constants import ChatType

from src.telegram_screenshot import name_key


LOGGER = logging.getLogger(__name__)
PLAYER_USAGE = "Use /player <name or FPL player ID>. For example, /player Salah."
RANK_USAGE = "Use /rank, /rank season, /rank gw [number], or /rank expected."
UNAVAILABLE = "The saved player stats are temporarily unavailable."
STATS_ERRORS = (OSError, SubprocessError, RuntimeError, ValueError, TypeError, KeyError)


def _private_message(update):
    chat = update.effective_chat
    if chat is not None and chat.type == ChatType.PRIVATE and update.effective_user is not None:
        return update.message
    return None


def _find_players(players, query):
    if re.fullmatch(r"[0-9]{1,10}", query):
        return [row for row in players if row["fpl_player_id"] == int(query)]

    key = name_key(query)
    if not key:
        return []
    exact, prefixes = [], []
    for row in players:
        names = [row["web_name"], row["name"]]
        aliases = {name_key(name) for name in names}
        if key in aliases:
            exact.append(row)
        elif any(alias.startswith(key) for alias in aliases | {name_key(part) for part in row["name"].split()}):
            prefixes.append(row)
    return exact or prefixes


def _player_label(row):
    name = row["name"] or row["web_name"]
    return f"{name} · {row['team']} · {row['position']}"


def _available(value):
    return "unavailable" if value is None else str(value)


def _snapshot(stats):
    return f"Roster snapshot: {stats['roster_captured_at_utc']}"


def _forecast_upcoming(stats):
    return datetime.now(timezone.utc) < datetime.fromisoformat(stats["deadline_utc"])


def _expected_points(row):
    value = row["expected_points"]
    if value is None:
        return "unavailable"
    suffix = " (verified blank)" if row["forecast_coverage"] == "verified_blank" else ""
    return f"{value:.2f}{suffix}"


def _player_text(stats, query):
    matches = _find_players(stats["players"], query)
    if not matches:
        return "No current-roster player found. Try a name prefix or FPL player ID."
    if len(matches) > 1:
        ordered = sorted(matches, key=lambda row: (name_key(row["name"]), row["team"], row["fpl_player_id"]))
        lines = ["Multiple players match. Choose the /player ID for the club and position you want."]
        lines.extend(f"{_player_label(row)} · /player {row['fpl_player_id']}" for row in ordered[:10])
        if len(ordered) > 10:
            lines.append("Type more of the name to narrow the matches.")
        return "\n".join(lines)

    row = matches[0]
    history = stats["history_through_GW"]
    season = row["season"] or {}
    lines = [
        f"{_player_label(row)} · FPL ID {row['fpl_player_id']}",
        "",
        f"Season through GW{history}" if history else "Season · no settled gameweeks",
        f"Goals: {_available(season.get('goals'))}",
        f"FPL assists: {_available(season.get('assists'))}",
        f"Actual points: {_available(season.get('points'))}",
    ]
    if history:
        week = row["weeks"].get(str(history), {})
        lines.append(f"GW{history} actual points: {_available(week.get('points'))}")

    target = stats["target_GW"]
    lines.append("")
    if _forecast_upcoming(stats):
        lines.append(f"GW{target} expected points: {_expected_points(row)} · verified forecast")
    else:
        lines.append(f"GW{target} expected points unavailable. The saved forecast deadline has passed.")
    lines.append(_snapshot(stats))
    return "\n".join(lines)


def _rank_args(args):
    mode, *rest = [arg.lower() for arg in args] or ["season"]
    if mode in ("season", "expected") and not rest:
        return mode, None
    if mode == "gw":
        if not rest:
            return mode, None
        if len(rest) == 1 and (week := re.fullmatch(r"(?:gw)?([0-9]{1,2})", rest[0])):
            return mode, int(week[1])
    return None


def _rank_text(stats, mode, week):
    history = stats["history_through_GW"]
    if mode == "expected":
        target = stats["target_GW"]
        if not _forecast_upcoming(stats):
            return f"GW{target} expected points unavailable. The saved forecast deadline has passed."
        heading = f"GW{target} expected points · verified forecast"
        scores = [(row["expected_points"], row) for row in stats["players"]]
    elif mode == "gw":
        if history < 1:
            return "The saved run has no settled gameweeks."
        week = history if week is None else week
        if not 1 <= week <= min(38, history):
            return f"Choose a settled gameweek from GW1 to GW{history}."
        heading = f"GW{week} points"
        scores = [(row["weeks"].get(str(week), {}).get("points"), row) for row in stats["players"]]
    else:
        heading = f"Season points · through GW{history}" if history else "Season points"
        scores = [((row["season"] or {}).get("points"), row) for row in stats["players"]]

    eligible = [(score, row) for score, row in scores if score is not None]
    eligible.sort(key=lambda item: (-item[0], name_key(item[1]["name"]), item[1]["fpl_player_id"]))
    lines = [heading, _snapshot(stats), ""]
    if not eligible:
        lines.append("No current-roster players have points available for this ranking.")
    for index, (score, row) in enumerate(eligible[:10], 1):
        points = _expected_points(row) if mode == "expected" else str(score)
        lines.append(f"{index}. {_player_label(row)} · {points} pts")
    return "\n".join(lines)


async def player(update, context, *, load_stats):
    message = _private_message(update)
    if message is None:
        return
    query = " ".join(context.args or []).strip()
    if not query:
        await message.reply_text(PLAYER_USAGE)
        return
    try:
        stats = await asyncio.to_thread(load_stats)
        text = _player_text(stats, query)
    except STATS_ERRORS as error:
        LOGGER.warning("Could not read saved player stats (%s)", type(error).__name__)
        text = UNAVAILABLE
    await message.reply_text(text)


async def rank(update, context, *, load_stats):
    message = _private_message(update)
    if message is None:
        return
    args = _rank_args(context.args or [])
    if args is None:
        await message.reply_text(RANK_USAGE)
        return
    try:
        stats = await asyncio.to_thread(load_stats)
        text = _rank_text(stats, *args)
    except STATS_ERRORS as error:
        LOGGER.warning("Could not read saved player rankings (%s)", type(error).__name__)
        text = UNAVAILABLE
    await message.reply_text(text)
