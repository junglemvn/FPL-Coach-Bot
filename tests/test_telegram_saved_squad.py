import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

from telegram.constants import ChatType
from telegram.error import NetworkError
from telegram.ext import CallbackQueryHandler

import telegram_bot as bot
from src.telegram_saved_squad import (
    SavedSquadUnavailable,
    delete_squad,
    load_squad,
    restore_saved_players,
    save_squad,
    saved_player_ids,
)
from tests.test_telegram_editable_drafts import OWNER, RUN_DIR, buttons, fixtures, make_update


DSN = "postgresql://example.invalid/saved-squads"
SEASON = "2026_2027"
PLAYER_IDS = list(range(1, 16))


class SavedSquadStoreTests(unittest.IsolatedAsyncioTestCase):
    def test_saved_ids_follow_pitch_order_and_preserve_order_within_each_position(self):
        roster, cards = fixtures()
        players = bot.match_card_slots(cards, roster)
        reordered = [*players[12:], players[1], *players[2:12], players[0]]
        self.assertEqual(saved_player_ids(reordered), [2, 1, *range(3, 16)])

    def test_restore_keeps_each_slot_and_uses_current_positions_and_clubs(self):
        roster, _ = fixtures()
        roster = [row for row in roster if row["fpl_player_id"] != 1]
        by_id = {row["fpl_player_id"]: row for row in roster}
        by_id[3]["removed"] = True
        by_id[4]["position"] = "MID"
        by_id[6]["web_name"] = "Current name"
        for player_id in (2, 5, 6, 7):
            by_id[player_id]["fpl_team_id"] = 99
        for row in roster:
            row["selling_price"] = 64

        restored = restore_saved_players(PLAYER_IDS, roster)

        self.assertEqual([row["fpl_player_id"] for row in restored],
                         [None, 2, None, None, 5, 6, None, *range(8, 16)])
        self.assertEqual([row["position"] for row in restored],
                         [position for position, count in bot.POSITIONS for _ in range(count)])
        self.assertEqual(restored[5]["web_name"], "Current name")
        self.assertTrue(all(row["selling_price"] is None for row in restored))
        self.assertEqual(by_id[6]["selling_price"], 64)

    async def test_database_calls_use_bound_owner_season_and_ids(self):
        driver = MagicMock()
        connection = driver.connect.return_value
        execute = connection.__enter__.return_value.execute
        execute.return_value.fetchone.side_effect = [(PLAYER_IDS,), (None,), (True,), (False,)]
        with patch.dict(sys.modules, {"psycopg": driver}):
            await save_squad(DSN, OWNER, SEASON, PLAYER_IDS)
            self.assertEqual(await load_squad(DSN, OWNER, SEASON), PLAYER_IDS)
            self.assertIsNone(await load_squad(DSN, OWNER, SEASON))
            self.assertTrue(await delete_squad(DSN, OWNER, SEASON))
            self.assertFalse(await delete_squad(DSN, OWNER, SEASON))

        self.assertEqual(driver.connect.call_args_list, [call(DSN, connect_timeout=3)] * 5)
        self.assertEqual(connection.__exit__.call_args_list, [call(None, None, None)] * 5)
        timeout = call("SET LOCAL statement_timeout = '3s'")
        load = call("SELECT fpl_telegram_squads.load_squad(%s::bigint, %s::text)", (OWNER, SEASON))
        delete = call("SELECT fpl_telegram_squads.delete_squad(%s::bigint, %s::text)", (OWNER, SEASON))
        self.assertEqual(execute.call_args_list, [
            timeout,
            call("SELECT fpl_telegram_squads.save_squad(%s::bigint, %s::text, %s::integer[])",
                 (OWNER, SEASON, PLAYER_IDS)),
            timeout, load,
            timeout, load,
            timeout, delete,
            timeout, delete,
        ])

    async def test_invalid_values_and_disabled_storage_do_not_connect(self):
        driver = MagicMock()
        with patch.dict(sys.modules, {"psycopg": driver}):
            for ids in (PLAYER_IDS[:-1], [1, *PLAYER_IDS[:-1]], [0, *PLAYER_IDS[1:]],
                        [True, *PLAYER_IDS[1:]], [None, *PLAYER_IDS[1:]]):
                with self.subTest(ids=ids), self.assertRaises(ValueError):
                    await save_squad(DSN, OWNER, SEASON, ids)
            for owner, season in ((True, SEASON), (0, SEASON), (OWNER, "2026_2028"), (OWNER, "invalid")):
                with self.subTest(owner=owner, season=season), self.assertRaises(ValueError):
                    await load_squad(DSN, owner, season)
            with self.assertRaises(SavedSquadUnavailable):
                await load_squad(None, OWNER, SEASON)
        driver.connect.assert_not_called()

    def test_helper_process_does_not_receive_squad_store_credentials(self):
        key = "FPL_TELEGRAM_SQUAD_DATABASE_URL"
        with (patch.dict(os.environ, {key: DSN}),
              patch.object(bot.subprocess, "run", return_value=SimpleNamespace(stdout="{}")) as run):
            bot.run_helper("scripts.telegram_screenshot", "roster", str(RUN_DIR))
        self.assertNotIn(key, run.call_args.kwargs["env"])

    async def test_database_failure_exposes_only_error_type_to_logs(self):
        driver = MagicMock()
        driver.connect.side_effect = OSError(f"{DSN} {OWNER} {PLAYER_IDS}")
        with patch.dict(sys.modules, {"psycopg": driver}):
            with self.assertLogs("src.telegram_saved_squad", level="WARNING") as logs:
                with self.assertRaisesRegex(SavedSquadUnavailable, "^Saved squads are temporarily unavailable[.]$"):
                    await save_squad(DSN, OWNER, SEASON, PLAYER_IDS)
        self.assertEqual(logs.output, [
            "WARNING:src.telegram_saved_squad:Telegram saved squad database operation failed (OSError)",
        ])


class SavedSquadHandlerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.roster, self.cards = fixtures()
        self.market = {"target_GW": 16, "season": SEASON, "players": self.roster}
        self.context = SimpleNamespace(user_data={}, args=[])
        self.load = self.enterContext(patch.object(bot, "load_squad", new_callable=AsyncMock))
        self.load.return_value = PLAYER_IDS
        self.save = self.enterContext(patch.object(bot, "save_squad", new_callable=AsyncMock))
        self.delete = self.enterContext(patch.object(bot, "delete_squad", new_callable=AsyncMock))
        self.delete.return_value = True
        self.helper = self.enterContext(patch.object(bot, "run_helper", side_effect=self.run_helper))
        self.enterContext(patch.object(bot, "screenshot_advice_text", return_value="Advice generated"))
        self.handlers = self.application_handlers(DSN)

    def application_handlers(self, database_url):
        config = bot.BotConfig("0:fake", OWNER, RUN_DIR, saved_squad_database_url=database_url)
        app = bot.build_application(config)
        return [handler for group in app.handlers.values() for handler in group]

    def run_helper(self, module, action, run_dir, *, payload=None):
        self.assertEqual((module, run_dir), ("scripts.telegram_screenshot", str(RUN_DIR)))
        if action == "roster":
            return self.market
        self.assertEqual(action, "advice")
        return {"players": [{"fpl_player_id": 999}], "bank_tenths": 99, "free_transfers": 5}

    def current_draft(self):
        draft = bot.make_squad_draft(make_update(), self.market, bot.match_card_slots(self.cards, self.roster),
                                     view="manual")
        draft.update(bank_tenths=0, free_transfers=0)
        self.context.user_data[bot.DRAFT] = draft
        return draft

    async def command(self, name, *, update=None, handlers=None):
        handlers = self.handlers if handlers is None else handlers
        handler = next(h for h in handlers if name in getattr(h, "commands", ()))
        update = update or make_update(text=f"/{name}")
        await handler.callback(update, self.context)
        return update.effective_message.reply_text

    async def press(self, data, *, user_id=OWNER, chat_type=ChatType.PRIVATE):
        update = make_update(user_id=user_id)
        update.effective_chat.type = chat_type
        update.callback_query = SimpleNamespace(message=update.message, data=data, answer=AsyncMock())
        update.message = None
        handler = next(h for h in self.handlers if isinstance(h, CallbackQueryHandler) and h.pattern.match(data))
        await handler.callback(update, self.context)
        return update.effective_message.reply_text

    def button(self, response, label):
        matches = [button.callback_data for button in buttons(response) if button.text == label]
        self.assertEqual(len(matches), 1, f"Expected {label!r} among {buttons(response)}")
        return matches[0]

    async def test_saved_feature_is_opt_in_and_private(self):
        disabled = self.application_handlers(None)
        self.assertFalse(any("saved" in getattr(h, "commands", ()) for h in disabled))
        start = await self.command("start", handlers=disabled)
        self.assertNotIn("/saved", start.await_args.args[0])
        self.current_draft()
        advice = await self.command("confirm", handlers=disabled)
        self.assertNotIn("Save squad", [button.text for button in buttons(advice)])

        for chat_type, is_bot in ((ChatType.GROUP, False), (ChatType.PRIVATE, True)):
            update = make_update(text="/saved")
            update.effective_chat.type = chat_type
            update.effective_user.is_bot = is_bot
            response = await self.command("saved", update=update)
            response.assert_not_awaited()
        self.load.assert_not_awaited()
        self.save.assert_not_awaited()

    async def test_explicit_save_uses_the_confirmed_draft_ids_and_no_finances(self):
        draft = self.current_draft()
        forged = bot.screenshot_button(draft, "Save squad", "save").callback_data
        await self.press(forged)
        self.save.assert_not_awaited()

        advice = await self.command("confirm")
        payload = self.helper.call_args.kwargs["payload"]
        self.assertEqual((payload["bank_tenths"], payload["free_transfers"]), (0, 0))
        self.assertEqual([player["selling_price"] for player in payload["players"]], [50] * 15)
        self.save.assert_not_awaited()
        save = self.button(advice, "Save squad")
        await self.press(save, user_id=OWNER + 1)
        await self.press(save, chat_type=ChatType.GROUP)
        self.save.assert_not_awaited()

        await self.press(save)
        await self.press(save)
        self.save.assert_awaited_once_with(DSN, OWNER, SEASON, PLAYER_IDS)

    async def test_failed_advice_does_not_enable_save(self):
        draft = self.current_draft()
        with patch.object(bot, "run_helper", side_effect=ValueError):
            with self.assertLogs("telegram_bot", level="ERROR"):
                advice = await self.command("confirm")
        self.assertNotIn("Save squad", [button.text for button in buttons(advice)])
        await self.press(bot.screenshot_button(draft, "Save squad", "save").callback_data)
        self.save.assert_not_awaited()

    async def test_undelivered_advice_does_not_enable_save(self):
        draft = self.current_draft()
        update = make_update(text="/confirm")
        update.message.reply_text.side_effect = NetworkError("synthetic Telegram outage")
        with self.assertRaises(NetworkError):
            await self.command("confirm", update=update)
        await self.press(bot.screenshot_button(draft, "Save squad", "save").callback_data)
        self.save.assert_not_awaited()

    async def test_restore_replaces_only_after_approval_and_requires_fresh_advice_confirmation(self):
        prior = self.current_draft()
        prior_confirmation = bot.screenshot_button(prior, "Get lineup advice", "confirm").callback_data
        menu = await self.command("saved")
        use = self.button(menu, "Use saved squad")
        replacement = await self.press(use)
        self.assertIs(self.context.user_data[bot.DRAFT], prior)
        self.market["target_GW"] = 17
        preview = await self.press(self.button(replacement, "Replace draft"))
        restored = self.context.user_data[bot.DRAFT]

        self.assertNotEqual(restored["draft_id"], prior["draft_id"])
        self.assertFalse(restored["confirmed"])
        self.assertEqual(restored["target_GW"], 17)
        self.assertIsNone(restored["bank_tenths"])
        self.assertIsNone(restored["free_transfers"])
        self.assertEqual([player["selling_price"] for player in restored["players"]], [None] * 15)
        self.assertEqual(self.load.await_args_list, [call(DSN, OWNER, SEASON)] * 2)
        await self.press(prior_confirmation)
        self.assertEqual([invocation.args[1] for invocation in self.helper.call_args_list], ["roster", "roster"])

        await self.press(self.button(preview, "Get lineup advice"))
        self.assertTrue(restored["confirmed"])
        self.assertEqual(self.helper.call_args.args[1], "advice")
        self.save.assert_not_awaited()

    async def test_delete_requires_own_private_confirmation(self):
        menu = await self.command("saved")
        confirmation = await self.press(self.button(menu, "Delete saved squad"))
        delete = self.button(confirmation, "Confirm deletion")
        self.delete.assert_not_awaited()
        await self.press(delete, user_id=OWNER + 1)
        await self.press(delete, chat_type=ChatType.GROUP)
        self.delete.assert_not_awaited()
        await self.press(delete)
        await self.press(delete)
        self.delete.assert_awaited_once_with(DSN, OWNER, SEASON)

    async def test_season_change_invalidates_pending_use(self):
        menu = await self.command("saved")
        self.market["season"] = "2027_2028"
        response = await self.press(self.button(menu, "Use saved squad"))
        self.assertIn("season changed", response.await_args.args[0])
        self.assertNotIn(bot.DRAFT, self.context.user_data)
        self.load.assert_awaited_once_with(DSN, OWNER, SEASON)
