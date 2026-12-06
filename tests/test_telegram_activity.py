import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

from telegram import Update
from telegram.constants import ChatType
from telegram.error import NetworkError
from telegram.ext import Application, CallbackQueryHandler, TypeHandler

import telegram_bot as bot
from src.telegram_activity import record_activity
from tests.test_telegram_editable_drafts import OWNER, RUN_DIR, fixtures, make_update


DSN = "postgresql://example.invalid/example"


def make_draft():
    roster, cards = fixtures()
    return {
        "players": bot.match_card_slots(cards, roster), "roster": roster,
        "target_GW": 16, "bank_tenths": None, "free_transfers": None,
        "confirmed": False, "revision": 0, "draft_id": "synthetic",
        "owner_id": OWNER, "chat_id": OWNER,
    }


class ActivityStoreTests(unittest.IsolatedAsyncioTestCase):
    async def test_passes_only_id_and_advice_flag_in_transaction(self):
        driver = MagicMock()
        with patch.dict(sys.modules, {"psycopg": driver}):
            await record_activity(DSN, OWNER, advice_received=True)

        driver.connect.assert_called_once_with(DSN, connect_timeout=3)
        transaction = driver.connect.return_value
        self.assertEqual(transaction.__enter__.return_value.execute.call_args_list, [
            call("SET LOCAL statement_timeout = '3s'"),
            call("SELECT fpl_telegram_activity.record_activity(%s, %s)", (OWNER, True)),
        ])
        transaction.__exit__.assert_called_once_with(None, None, None)

    async def test_disabled_or_invalid_user_does_not_write(self):
        with patch("src.telegram_activity._write_activity") as write:
            await record_activity(None, OWNER)
            for invalid in (0, -5, True, "100"):
                await record_activity(DSN, invalid)
        write.assert_not_called()

    async def test_database_failure_logs_only_error_type(self):
        with patch("src.telegram_activity._write_activity", side_effect=OSError(f"{DSN} {OWNER}")):
            with self.assertLogs("src.telegram_activity", level="WARNING") as logs:
                await record_activity(DSN, OWNER)
        self.assertEqual(logs.output, ["WARNING:src.telegram_activity:Telegram activity write failed (OSError)"])


class ActivityHandlerTests(unittest.IsolatedAsyncioTestCase):
    async def test_counts_private_start_photo_and_callback_only_for_people(self):
        start = make_update(text="/start")
        photo = make_update()
        callback = make_update()
        callback.message = None
        callback.callback_query = object()
        group = make_update()
        group.effective_chat.type = ChatType.GROUP
        automated = make_update()
        no_message = make_update()
        no_message.message = None
        for update in (start, photo, callback, group, automated, no_message):
            update.effective_user.is_bot = update is automated

        with patch.object(bot, "record_activity", new_callable=AsyncMock) as record:
            for update in (start, photo, callback, group, automated, no_message):
                await bot.track_activity(update, None, database_url=DSN)

        self.assertEqual(record.await_args_list, [call(DSN, OWNER)] * 3)

    async def test_both_confirmation_entry_points_count_after_reply(self):
        app = bot.build_application(bot.BotConfig("0:fake", OWNER, RUN_DIR, activity_database_url=DSN))
        self.assertIsInstance(app.handlers[-1][0], TypeHandler)
        self.assertIs(app.handlers[-1][0].type, Update)
        self.assertFalse(app.handlers[-1][0].block)
        confirm_command = next(h.callback for h in app.handlers[0] if "confirm" in getattr(h, "commands", ()))
        confirm_button = next(h.callback for h in app.handlers[0] if isinstance(h, CallbackQueryHandler))

        for handler in (confirm_command, confirm_button):
            with self.subTest(handler=handler.func.__name__):
                update = make_update()
                message = update.message
                if handler is confirm_button:
                    update.callback_query = SimpleNamespace(
                        message=message, data="ss:synthetic:0:confirm", answer=AsyncMock(),
                    )
                    update.message = None
                context = SimpleNamespace(user_data={bot.DRAFT: make_draft()})
                tasks = []

                def enqueue(_application, awaitable):
                    message.reply_text.assert_awaited_once()
                    tasks.append(awaitable)

                with (patch.object(bot, "run_helper", return_value={}),
                      patch.object(bot, "screenshot_advice_text", return_value="Sample advice"),
                      patch.object(bot, "record_activity", new_callable=AsyncMock) as record,
                      patch.object(Application, "create_task", new=enqueue)):
                    await handler(update, context)
                    self.assertEqual(len(tasks), 1)
                    await tasks[0]
                    record.assert_awaited_once_with(DSN, OWNER, advice_received=True)

    async def test_bot_sender_does_not_count_as_advice_recipient(self):
        update = make_update()
        update.effective_user.is_bot = True
        context = SimpleNamespace(user_data={bot.DRAFT: make_draft()})
        record = AsyncMock()
        with (patch.object(bot, "run_helper", return_value={}),
              patch.object(bot, "screenshot_advice_text", return_value="Sample advice")):
            await bot.revise_screenshot(update, context, run_dir=RUN_DIR, field="confirm", record_advice=record)
        record.assert_not_called()

    async def test_solver_failure_unresolved_draft_and_failed_reply_do_not_count_advice(self):
        record = AsyncMock()
        message = make_update().message
        with patch.object(bot, "run_helper", side_effect=ValueError):
            with self.assertLogs("telegram_bot", level="ERROR"):
                await bot.confirm_screenshot(message, make_draft(), run_dir=RUN_DIR, record_advice=record)
            self.assertIn("temporarily unavailable", message.reply_text.await_args.args[0])

        unresolved = make_draft()
        unresolved["players"][0]["fpl_player_id"] = None
        await bot.confirm_screenshot(message, unresolved, run_dir=RUN_DIR, record_advice=record)
        self.assertIn("unresolved slot", message.reply_text.await_args.args[0])

        message.reply_text.side_effect = NetworkError("synthetic Telegram outage")
        with (patch.object(bot, "run_helper", return_value={}),
              patch.object(bot, "screenshot_advice_text", return_value="Sample advice")):
            with self.assertRaises(NetworkError):
                await bot.confirm_screenshot(message, make_draft(), run_dir=RUN_DIR, record_advice=record)
        record.assert_not_called()

    def test_tracking_is_opt_in_and_credentials_are_not_passed_to_helpers(self):
        config = bot.BotConfig("0:fake", OWNER, Path("example"))
        self.assertNotIn(-1, bot.build_application(config).handlers)
        with (patch.dict(os.environ, {"FPL_TELEGRAM_ACTIVITY_DATABASE_URL": DSN}),
              patch.object(bot.subprocess, "run", return_value=SimpleNamespace(stdout="{}")) as invoke):
            bot.run_helper("scripts.telegram_screenshot", "roster", str(RUN_DIR))
        self.assertNotIn("FPL_TELEGRAM_ACTIVITY_DATABASE_URL", invoke.call_args.kwargs["env"])
