"""Best-effort activity metrics for the Telegram bot."""

import asyncio
import logging

logger = logging.getLogger(__name__)


async def record_activity(
    database_url: str | None,
    telegram_user_id: int,
    *,
    advice_received: bool = False,
) -> None:
    """Record activity without blocking the event loop or requiring a database."""
    if not database_url or type(telegram_user_id) is not int or telegram_user_id <= 0:
        return

    try:
        await asyncio.to_thread(_write_activity, database_url, telegram_user_id, advice_received)
    except Exception as error:
        logger.warning("Telegram activity write failed (%s)", type(error).__name__)


def _write_activity(database_url: str, telegram_user_id: int, advice_received: bool) -> None:
    import psycopg

    with psycopg.connect(database_url, connect_timeout=3) as connection:
        connection.execute("SET LOCAL statement_timeout = '3s'")
        connection.execute(
            "SELECT fpl_telegram_activity.record_activity(%s, %s)",
            (telegram_user_id, advice_received),
        )
