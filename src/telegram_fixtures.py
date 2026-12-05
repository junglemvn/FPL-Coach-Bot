"""Present upcoming official FPL fixtures by club."""

import asyncio
import logging
from difflib import get_close_matches
from subprocess import SubprocessError

from src.telegram_prompts import ask_for_value
from src.telegram_screenshot import name_key
from src.telegram_stats import _private_message


LOGGER = logging.getLogger(__name__)
USAGE = "Use /fixtures <club>. For example, /fixtures ARS."
UNAVAILABLE = "Upcoming fixtures are temporarily unavailable."
FIXTURE_ERRORS = (OSError, SubprocessError, RuntimeError, ValueError, TypeError, KeyError)


def _club_results(clubs, query):
    key = name_key(query)
    aliases = [(club, {name_key(club["name"]), name_key(club["short_name"])}) for club in clubs]
    exact = [club for club, names in aliases if key in names]
    if exact:
        return exact, []
    prefixes = [club for club, names in aliases if key and any(name.startswith(key) for name in names)]
    if prefixes:
        return prefixes, []

    by_alias = {name: club["short_name"] for club, names in aliases for name in names}
    suggestions = get_close_matches(key, sorted(by_alias), n=6, cutoff=0.55)
    return [], list(dict.fromkeys(by_alias[name] for name in suggestions))[:3]


def _club_codes(clubs):
    codes = ", ".join(sorted(club["short_name"] for club in clubs))
    return f"Club codes: {codes}" if codes else "No club codes are available."


def _fixture_text(schedule, query):
    clubs = sorted(schedule["clubs"], key=lambda club: club["short_name"])
    matches, suggestions = _club_results(clubs, query)
    if not matches:
        if suggestions:
            commands = ", ".join(f"/fixtures {code}" for code in suggestions)
            return f"No club found. Try {commands}."
        return f"No club found. {USAGE}\n{_club_codes(clubs)}"
    if len(matches) > 1:
        lines = ["Multiple clubs match. Choose a club code."]
        lines.extend(f"{club['name']} · /fixtures {club['short_name']}" for club in matches)
        return "\n".join(lines)

    club = matches[0]
    weeks = {week: [] for week in schedule["gameweeks"]}
    if not weeks:
        return f"{club['name']} has no upcoming gameweeks."

    code = club["short_name"]
    names = {entry["short_name"]: entry["name"] for entry in clubs}
    show_fdr_key = False
    for fixture in schedule["fixtures"]:
        week = fixture["gameweek"]
        if week not in weeks:
            continue
        if fixture["home"] == code:
            opponent, venue, fdr = fixture["away"], "H", fixture.get("home_difficulty")
        elif fixture["away"] == code:
            opponent, venue, fdr = fixture["home"], "A", fixture.get("away_difficulty")
        else:
            continue
        label = f"{names.get(opponent, opponent)} ({venue})"
        if type(fdr) is int and 1 <= fdr <= 5:
            label += f" · FDR {fdr}"
            show_fdr_key = True
        weeks[week].append(label)

    lines = [f"{club['name']} ({code}) · Upcoming fixtures", ""]
    for week, fixtures in weeks.items():
        count = len(fixtures)
        summary = " / ".join(fixtures)
        if count == 0:
            summary = "Blank gameweek"
        elif count == 2:
            summary = f"Double gameweek · {summary}"
        elif count == 3:
            summary = f"Triple gameweek · {summary}"
        elif count > 3:
            summary = f"{count} fixtures · {summary}"
        lines.append(f"GW{week}: {summary}")

    if show_fdr_key:
        lines.extend(["", "Official FPL Fixture Difficulty Rating (FDR): 1 easiest, 5 hardest."])
    return "\n".join(lines)


async def fixtures(update, context, *, load_fixtures):
    message = _private_message(update)
    if message is None:
        return
    query = " ".join(context.args or []).strip()
    try:
        schedule = await asyncio.to_thread(load_fixtures)
        text = _fixture_text(schedule, query) if query else _club_codes(schedule["clubs"])
    except FIXTURE_ERRORS as error:
        LOGGER.warning("Could not read upcoming fixtures (%s)", type(error).__name__)
        text = UNAVAILABLE
    if query:
        await message.reply_text(text)
    else:
        await ask_for_value(message, context, "fixtures", extra_text=text)
