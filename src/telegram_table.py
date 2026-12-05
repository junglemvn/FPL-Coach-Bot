"""Present the official Premier League table in a private Telegram chat."""

import asyncio
from subprocess import SubprocessError

from src.telegram_stats import _private_message


USAGE = "Use /table to see the Premier League standings."
UNAVAILABLE = (
    "The Premier League table is temporarily unavailable.\n"
    "Official table: https://www.premierleague.com/en/tables/premier-league"
)
TABLE_ERRORS = (OSError, SubprocessError, RuntimeError, ValueError, TypeError, KeyError)


def _table_text(standings):
    lines = [f"Premier League table · {standings['season']}", ""]
    for row in sorted(standings["rows"], key=lambda row: row["position"]):
        lines.append(
            f"{row['position']}. {row['club']} · P {row['played']} · "
            f"GD {row['goal_difference']:+d} · {row['points']} pts"
        )
    lines.extend(["", f"Official source: {standings['source_url']}"])
    return "\n".join(lines)


async def table(update, context, *, load_table):
    message = _private_message(update)
    if message is None:
        return
    if context.args:
        await message.reply_text(USAGE)
        return

    try:
        standings = await asyncio.to_thread(load_table)
        text = _table_text(standings)
    except TABLE_ERRORS:
        text = UNAVAILABLE
    await message.reply_text(text)
