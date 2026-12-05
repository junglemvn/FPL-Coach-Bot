import json
import unittest
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch


SOURCE_URL = "https://www.premierleague.com/en/tables/premier-league"


def make_update(chat_type="private"):
    message = SimpleNamespace(reply_text=AsyncMock())
    return SimpleNamespace(
        message=message,
        effective_message=message,
        effective_chat=SimpleNamespace(id=100, type=chat_type),
        effective_user=SimpleNamespace(id=100),
    )


class TelegramTableTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from src.telegram_table import table

        self.table = table
        self.rows = [
            {
                "position": position,
                "club": f"Club {chr(64 + position)}",
                "played": 11,
                "goal_difference": 10 - position,
                "points": {1: 23, 2: 25, 20: -3}.get(position, 24 - position),
            }
            for position in range(1, 21)
        ]
        self.load_table = Mock(return_value={
            "season": "2026/27",
            "rows": self.rows,
            "source_url": SOURCE_URL,
        })

    async def execute(self, *args, chat_type="private"):
        update = make_update(chat_type)
        await self.table(update, SimpleNamespace(args=args), load_table=self.load_table)
        return "\n".join(call.args[0] for call in update.message.reply_text.await_args_list)

    async def test_no_arguments_returns_full_table_in_published_order(self):
        response = await self.execute()

        self.load_table.assert_called_once()
        self.assertIn("2026/27", response)
        self.assertIn(SOURCE_URL, response)
        club_lines = [line for line in response.splitlines() if "Club " in line]
        self.assertEqual(len(club_lines), 20)
        for row, line in zip(self.rows, club_lines):
            with self.subTest(position=row["position"]):
                self.assertRegex(
                    line,
                    rf"^{row['position']}\. {row['club']}.*\bP 11\b"
                    rf".*\bGD \+?{row['goal_difference']}\b"
                    rf".*?(?<![\d-]){row['points']} pts\b",
                )

    async def test_arguments_return_usage_without_loading(self):
        response = await self.execute("2025")

        self.assertIn("/table", response)
        self.load_table.assert_not_called()

    async def test_group_commands_do_not_load_or_reply(self):
        for chat_type in ("group", "supergroup"):
            with self.subTest(chat_type=chat_type):
                self.assertEqual(await self.execute(chat_type=chat_type), "")
        self.load_table.assert_not_called()

    async def test_load_error_returns_safe_message(self):
        self.load_table.side_effect = RuntimeError("private diagnostic detail")

        response = await self.execute()

        self.assertRegex(response, r"(?i)unavailable|could not|couldn't|unable|try again")
        self.assertNotIn("private diagnostic detail", response)


class TableCommandMenuTests(unittest.IsolatedAsyncioTestCase):
    async def test_startup_registers_table_command_for_private_chats(self):
        from telegram import BotCommandScopeAllPrivateChats
        from telegram_bot import BotConfig, build_application

        app = build_application(BotConfig(token="0:fake", allowed_user_id=100, run_dir=Path("test-run")))
        bot = SimpleNamespace(username="TestBot", set_my_commands=AsyncMock(return_value=True))
        await app.post_init(SimpleNamespace(bot=bot))

        private_commands = next(
            call.args[0]
            for call in bot.set_my_commands.await_args_list
            if call.kwargs["scope"] == BotCommandScopeAllPrivateChats()
        )
        self.assertIn("table", {command.command for command in private_commands})
        registered_commands = {
            command
            for group in app.handlers.values()
            for handler in group
            for command in getattr(handler, "commands", ())
        }
        self.assertIn("table", registered_commands)

    async def test_handler_uses_run_season_and_reuses_cached_table(self):
        from telegram_bot import BotConfig, build_application

        standings = {"season": "2026/27", "rows": [], "source_url": SOURCE_URL}
        with TemporaryDirectory() as directory:
            run_dir = Path(directory)
            (run_dir / "run_manifest.json").write_text(
                json.dumps({"configuration": {"season": "2026_2027"}}),
                encoding="utf-8",
            )
            app = build_application(BotConfig(token="0:fake", allowed_user_id=100, run_dir=run_dir))
            callback = next(
                handler.callback
                for group in app.handlers.values()
                for handler in group
                if "table" in getattr(handler, "commands", ())
            )
            update = make_update()
            context = SimpleNamespace(args=[])
            with (
                patch("telegram_bot.run_helper", return_value=standings) as run_helper,
                patch("telegram_bot.monotonic", return_value=100.0),
            ):
                await callback(update, context)
                await callback(update, context)

        run_helper.assert_called_once_with("scripts.telegram_table", "2026")
        self.assertEqual(update.message.reply_text.await_count, 2)
        for call in update.message.reply_text.await_args_list:
            self.assertIn("2026/27", call.args[0])


class StandingsParserTests(unittest.TestCase):
    def setUp(self):
        if find_spec("requests") is None:
            self.skipTest("The table reader requires the pipeline environment.")
        from scripts import telegram_table

        self.parse_standings = telegram_table.parse_standings
        self.fetch_table = telegram_table.fetch_table
        self.entries = [
            {
                "team": {"id": position + 100, "name": f"Club {position}", "shortName": f"C{position}"},
                "overall": {
                    "position": position,
                    "played": 11,
                    "won": 7,
                    "drawn": 2,
                    "lost": 2,
                    "goalsFor": 19,
                    "goalsAgainst": 9 + position,
                    "points": {1: 21, 2: 23, 20: -3}.get(position, 22 - position),
                },
            }
            for position in range(20, 0, -1)
        ]
        self.payload = {"matchweek": 11, "tables": [{"entries": self.entries}]}

    def test_reads_all_clubs_in_published_position_order_with_reported_points(self):
        result = self.parse_standings(self.payload, 2026)

        self.assertEqual(result["season"], "2026/27")
        self.assertEqual(result["source_url"], f"{SOURCE_URL}/2026-27")
        self.assertEqual(
            result["rows"],
            [
                {
                    "position": position,
                    "club": f"Club {position}",
                    "played": 11,
                    "goal_difference": 10 - position,
                    "points": {1: 21, 2: 23, 20: -3}.get(position, 22 - position),
                }
                for position in range(1, 21)
            ],
        )

    def test_rejects_missing_required_field(self):
        del self.entries[0]["overall"]["points"]

        with self.assertRaises(ValueError):
            self.parse_standings(self.payload, 2026)

    def test_rejects_duplicate_position(self):
        self.entries[0]["overall"]["position"] = self.entries[1]["overall"]["position"]

        with self.assertRaises(ValueError):
            self.parse_standings(self.payload, 2026)

    def test_rejects_duplicate_club(self):
        self.entries[0]["team"] = self.entries[1]["team"]

        with self.assertRaises(ValueError):
            self.parse_standings(self.payload, 2026)

    def test_rejects_incomplete_table(self):
        self.entries.pop()

        with self.assertRaises(ValueError):
            self.parse_standings(self.payload, 2026)

    def test_fetches_published_standings_with_bounded_request(self):
        with patch("scripts.telegram_table.requests.get") as get:
            response = get.return_value.__enter__.return_value
            response.status_code = 200
            response.iter_content.return_value = [json.dumps(self.payload).encode()]

            result = self.fetch_table(2026)

        get.assert_called_once()
        self.assertTrue(get.call_args.args[0].endswith("/seasons/2026/standings?live=false"))
        options = get.call_args.kwargs
        self.assertEqual(options["headers"]["Origin"], "https://www.premierleague.com")
        self.assertFalse(options["allow_redirects"])
        self.assertTrue(options["stream"])
        self.assertTrue(all(0 < duration <= 10 for duration in options["timeout"]))
        self.assertEqual(result, self.parse_standings(self.payload, 2026))

    def test_rejects_unsuccessful_response_before_reading_body(self):
        with patch("scripts.telegram_table.requests.get") as get:
            response = get.return_value.__enter__.return_value
            response.status_code = 503
            with self.assertRaises(RuntimeError):
                self.fetch_table(2026)

        response.iter_content.assert_not_called()


if __name__ == "__main__":
    unittest.main()
