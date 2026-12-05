import copy
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telegram import ForceReply
from telegram.constants import ChatType
from telegram.ext import MessageHandler, filters

import telegram_bot as bot


RUN_DIR = Path("synthetic-forecast")
OWNER = 100


class RecommendationFormattingTests(unittest.TestCase):
    def test_saved_and_screenshot_advice_share_position_ordered_lineup(self):
        squad_by_position = {
            "GK": ["Alder", "Birch"],
            "DEF": ["Cedar", "Dogwood", "Elm", "Fir", "Grove"],
            "MID": ["Hazel", "Ivy", "Juniper", "Koa", "Larch"],
            "FWD": ["Maple", "Nutmeg", "Oak"],
        }
        squad = []
        names = {}
        for position, players in squad_by_position.items():
            for name in players:
                player_id = len(squad) + 1
                squad.append({"fpl_player_id": player_id, "position": position})
                names[str(player_id)] = name
        names["16"] = "Pine"
        saved = {
            "player_names": names,
            "recommendation": {
                "squad": list(reversed(squad)),
                "recommendation_type": "final_pre_deadline",
                "selection_mode": "manage",
                "target_GW": 16,
                "history_through_GW": 15,
                "starting_XI": [8, 1, 3, 13, 4, 9, 14, 5, 10, 11, 6],
                "captain": 13,
                "vice": 8,
                "bench": [15, 7, 12, 2],
                "expected_GW_points": 60.25,
                "expected_horizon_points": 173.5,
                "bank_tenths": 10,
                "transfers_out": [16],
                "transfers_in": [13],
                "expected_horizon_gain_over_hold": 4.55,
                "sold_tenths": 55,
                "bought_tenths": 60,
            },
            "compared": True,
            "prices_missing": [],
            "terms_missing": [],
            "optimal": True,
            "horizon_GWs": [16, 17, 18],
            "roster_captured_at_utc": "2026-12-01T12:00:00Z",
            "free_transfers": 1,
        }

        for format_advice in (bot.format_recommendation, bot.screenshot_advice_text):
            with self.subTest(formatter=format_advice.__name__):
                response = format_advice(saved)
                lines = response.splitlines()
                row_indexes = []
                for position, expected in (
                    ("GK", "Alder"),
                    ("DEF", "Cedar, Dogwood, Elm, Fir"),
                    ("MID", "Hazel (VC), Ivy, Juniper, Koa"),
                    ("FWD", "Maple (C), Nutmeg"),
                ):
                    row_indexes.append(lines.index(f"{position}: {expected}"))
                self.assertEqual(row_indexes, sorted(row_indexes))
                bench = response[response.index("Bench"):]
                bench_indexes = [bench.index(name) for name in ("Birch", "Oak", "Grove", "Larch")]
                self.assertEqual(bench_indexes, sorted(bench_indexes))
                for label, name in (("GK", "Birch"), ("FWD", "Oak"), ("DEF", "Grove"), ("MID", "Larch")):
                    self.assertIn(f"{name} ({label})", bench)
                self.assertIn("Pine → Maple", response)
                for points in ("60.25", "173.50", "+4.55"):
                    self.assertIn(points, response)
                self.assertNotRegex(response.lower(), r"snapshot|captur")


class CommandPromptTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        app = bot.build_application(bot.BotConfig(token="0:fake", allowed_user_id=OWNER, run_dir=RUN_DIR))
        handlers = [handler for group in app.handlers.values() for handler in group]
        self.commands = {
            name: handler.callback for handler in handlers for name in getattr(handler, "commands", ())
        }
        self.text_handler = next(
            handler.callback for handler in handlers
            if isinstance(handler, MessageHandler) and str(handler.filters) == str(filters.TEXT & ~filters.COMMAND)
        )
        self.next_id = 1000
        self.user = SimpleNamespace(id=OWNER, is_bot=False)
        self.bot_user = SimpleNamespace(id=42, is_bot=True)
        self.chat = SimpleNamespace(id=OWNER, type=ChatType.PRIVATE)
        self.context = SimpleNamespace(args=[], user_data={}, bot=self.bot_user)

    def make_update(self, text, *, reply_to=None):
        self.next_id += 2
        sent = SimpleNamespace(message_id=self.next_id + 1, chat=self.chat, chat_id=OWNER, from_user=self.bot_user)
        message = SimpleNamespace(
            message_id=self.next_id, text=text, chat=self.chat, chat_id=OWNER,
            from_user=self.user, reply_to_message=reply_to, reply_text=AsyncMock(return_value=sent),
        )
        return SimpleNamespace(
            message=message, effective_message=message, effective_chat=self.chat, effective_user=self.user,
        )

    async def command(self, command, *args):
        self.context.args = list(args)
        update = self.make_update(" ".join((f"/{command}", *args)))
        await self.commands[command](update, self.context)
        return update.message.reply_text

    async def prompt(self, command):
        response = await self.command(command)
        response.assert_awaited_once()
        prompt = response.await_args
        self.assertIsInstance(prompt.kwargs.get("reply_markup"), ForceReply)
        response.return_value.text = prompt.args[0]
        return response.return_value

    async def reply(self, text, *, to=None):
        update = self.make_update(text, reply_to=to)
        await self.text_handler(update, self.context)
        return update.message.reply_text

    async def test_player_and_fixtures_prompt_replies_match_direct_commands(self):
        with (
            patch.object(bot, "run_helper", return_value={"clubs": []}),
            patch("src.telegram_stats._player_text", side_effect=lambda stats, query: f"Player {query}"),
            patch("src.telegram_fixtures._fixture_text", side_effect=lambda schedule, query: f"Fixtures {query}"),
        ):
            for command, words, expected in (
                ("player", ("Example", "Player"), "Player Example Player"),
                ("fixtures", ("Example", "Club"), "Fixtures Example Club"),
            ):
                with self.subTest(command=command):
                    direct = await self.command(command, *words)
                    prompt = await self.prompt(command)
                    prompted = await self.reply(" ".join(words), to=prompt)
                    direct.assert_awaited_once()
                    prompted.assert_awaited_once()
                    self.assertEqual(direct.await_args.args[0], expected)
                    self.assertEqual(prompted.await_args.args[0], expected)

    async def test_unrelated_and_stale_replies_do_not_execute_prompted_commands(self):
        with patch.object(bot, "run_helper", return_value={"clubs": []}) as helper:
            old_prompt = await self.prompt("player")
            active_prompt = await self.prompt("fixtures")
            unrelated_message = copy.copy(active_prompt)
            unrelated_message.message_id += 100

            unrelated_message.text = "Some other bot message"
            helper.reset_mock()

            stale = await self.reply("Example Player", to=old_prompt)
            self.assertIn("no longer active", stale.await_args.args[0])
            unrelated = await self.reply("Example Club", to=unrelated_message)
            unrelated.assert_not_awaited()
            helper.assert_not_called()

            with patch("src.telegram_fixtures._fixture_text", return_value="Fixtures found"):
                selected = await self.reply("Example Club", to=active_prompt)
                selected.assert_awaited_once_with("Fixtures found")
            helper.assert_called_once()

    async def test_command_prompt_and_screenshot_editor_route_text_separately(self):
        self.context.user_data[bot.DRAFT] = {
            "draft_id": "draft-1", "revision": 0, "owner_id": OWNER, "chat_id": OWNER, "edit_slot": 0,
        }
        with (
            patch.object(bot, "run_helper", return_value={"clubs": []}),
            patch("src.telegram_stats._player_text", return_value="Player found"),
            patch.object(bot, "search_screenshot_players", new_callable=AsyncMock) as search,
        ):
            prompt = await self.prompt("player")
            await self.reply("Unquoted editor input")
            search.assert_awaited_once()
            self.assertEqual(search.await_args.args[-1], "Unquoted editor input")
            search.reset_mock()

            result = await self.reply("Example Player", to=prompt)
            result.assert_awaited_once_with("Player found")
            search.assert_not_awaited()

    async def test_budget_direct_and_prompted_values_update_the_draft(self):
        draft = {
            "draft_id": "draft-1", "revision": 0, "owner_id": OWNER, "chat_id": OWNER, "bank_tenths": None,
        }
        self.context.user_data[bot.DRAFT] = draft
        with patch.object(bot, "reply_screenshot_preview", new_callable=AsyncMock) as preview:
            await self.command("budget", "1.2")
            self.assertEqual(draft["bank_tenths"], 12)
            prompt = await self.prompt("budget")
            await self.reply("2.3", to=prompt)
            self.assertEqual(draft["bank_tenths"], 23)
            self.assertEqual(preview.await_count, 2)

            stale_prompt = await self.prompt("budget")
            await self.command("budget", "3.4")
            stale = await self.reply("4.5", to=stale_prompt)
            self.assertIn("no longer active", stale.await_args.args[0])
            self.assertEqual(draft["bank_tenths"], 34)
            self.assertEqual(preview.await_count, 3)


if __name__ == "__main__":
    unittest.main()
