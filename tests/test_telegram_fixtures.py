import copy
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch


class TelegramFixturesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from src.telegram_fixtures import fixtures

        self.fixtures = fixtures
        self.snapshot = {
            "gameweeks": [34, 35, 36],
            "clubs": [
                {"name": "Mossford City", "short_name": "MOS"},
                {"name": "Mossford Rovers", "short_name": "ROV"},
                {"name": "Bracken Athletic", "short_name": "BRA"},
                {"name": "Glenvale Borough", "short_name": "GLN"},
            ],
            "fixtures": [
                {"gameweek": 34, "home": "MOS", "away": "BRA", "home_difficulty": 2, "away_difficulty": 5},
                {"gameweek": 35, "home": "BRA", "away": "GLN", "home_difficulty": 3, "away_difficulty": 3},
                {"gameweek": 36, "home": "ROV", "away": "MOS", "home_difficulty": 5, "away_difficulty": 4},
                {"gameweek": 36, "home": "MOS", "away": "GLN", "home_difficulty": None, "away_difficulty": 1},
            ],
        }
        self.load_fixtures = Mock(side_effect=lambda: copy.deepcopy(self.snapshot))

    async def execute(self, *args, chat_type="private"):
        reply = AsyncMock()
        message = SimpleNamespace(reply_text=reply)
        update = SimpleNamespace(
            message=message,
            effective_message=message,
            effective_chat=SimpleNamespace(id=100, type=chat_type),
            effective_user=SimpleNamespace(id=100),
        )
        await self.fixtures(update, SimpleNamespace(args=args), load_fixtures=self.load_fixtures)
        return "\n".join(call.args[0] for call in reply.await_args_list)

    async def test_private_usage_includes_command(self):
        response = await self.execute()

        self.assertIn("/fixtures", response)
        for code in ("MOS", "ROV", "BRA", "GLN"):
            self.assertIn(code, response)

    async def test_lists_blank_and_double_weeks_and_uses_each_sides_rating(self):
        response = await self.execute("MOSSFORD", "CITY")
        week34 = response.index("GW34")
        week35 = response.index("GW35", week34)
        week36 = response.index("GW36", week35)

        home_match = response[week34:week35]
        self.assertRegex(home_match, r"(?i)\b(?:BRA|Bracken Athletic)\b")
        self.assertRegex(home_match, r"(?i)\b(?:H|home)\b")
        self.assertRegex(home_match, r"(?i)\bFDR\s*2\b")
        self.assertNotRegex(home_match, r"(?i)\bFDR\s*5\b")

        self.assertRegex(response[week35:week36], r"(?i)blank|no (?:scheduled )?fixtures?")
        double_week = response[week36:].split("\n\n", 1)[0]
        self.assertRegex(double_week, r"(?i)double|2 fixtures")
        matches = double_week.split(" / ")
        away_match = next(match for match in matches if "ROV" in match or "Rovers" in match)
        self.assertRegex(away_match, r"(?i)\b(?:A|away)\b")
        self.assertRegex(away_match, r"(?i)\bFDR\s*4\b")
        self.assertNotRegex(away_match, r"(?i)\bFDR\s*5\b")
        unrated_match = next(match for match in matches if "GLN" in match or "Glenvale" in match)
        self.assertRegex(unrated_match, r"(?i)\b(?:H|home)\b")
        self.assertNotRegex(unrated_match, r"(?i)\bFDR\b")

        other_side = await self.execute("BRA")
        first_match = other_side[other_side.index("GW34"):other_side.index("GW35")]
        self.assertRegex(first_match, r"(?i)\bFDR\s*5\b")

    async def test_ambiguous_club_search_returns_short_codes_and_allows_selection(self):
        response = await self.execute("mossford")

        self.assertIn("MOS", response)
        self.assertIn("ROV", response)
        self.assertNotIn("GW34", response)
        selected = await self.execute("rov")
        self.assertIn("GW36", selected)
        self.assertRegex(selected, r"(?i)\b(?:MOS|Mossford City)\b")

    async def test_no_upcoming_gameweeks(self):
        self.snapshot.update(gameweeks=[], fixtures=[])

        response = await self.execute("MOS")

        self.assertRegex(response, r"(?i)no\b.*(?:fixtures|gameweeks)|(?:fixtures|gameweeks).*unavailable")

    async def test_group_commands_do_not_load_fixtures_or_reply(self):
        for chat_type in ("group", "supergroup"):
            with self.subTest(chat_type=chat_type):
                self.assertEqual(await self.execute("MOS", chat_type=chat_type), "")
        self.load_fixtures.assert_not_called()


class FixturesCommandMenuTests(unittest.IsolatedAsyncioTestCase):
    async def test_startup_registers_fixtures_command_for_private_chats(self):
        from telegram import BotCommandScopeAllPrivateChats
        from telegram_bot import BotConfig, build_application

        app = build_application(BotConfig(token="0:fake", allowed_user_id=100, run_dir=Path("test-run")))
        bot = SimpleNamespace(username="TestBot", set_my_commands=AsyncMock(return_value=True))
        await app.post_init(SimpleNamespace(bot=bot))

        private = next(call.args[0] for call in bot.set_my_commands.await_args_list
                       if call.kwargs["scope"] == BotCommandScopeAllPrivateChats())
        self.assertIn("fixtures", {command.command for command in private})
        commands = {command for group in app.handlers.values() for handler in group
                    for command in getattr(handler, "commands", ())}
        self.assertIn("fixtures", commands)


class FixturesReaderTests(unittest.TestCase):
    def setUp(self):
        try:
            import pandas as pd
        except ImportError:
            self.skipTest("The fixtures reader requires the pipeline environment.")
        self.pd = pd
        self.season = "2026-2027"
        self.old_season = "2025-2026"
        self.saved = {"season": self.season, "target_GW": 34}
        self.tables = self.make_tables()

    def make_tables(self):
        pd = self.pd
        events = pd.DataFrame(
            [
                (self.season, 38, "2027-05-23T12:00:00Z"),
                (self.season, 34, "2027-04-24T12:00:00Z"),
                (self.season, 37, "2027-05-15T12:00:00Z"),
                (self.season, 35, "2027-05-01T12:00:00Z"),
                (self.season, 36, "2027-05-08T12:00:00Z"),
                (self.old_season, 33, "2027-04-26T12:00:00Z"),
            ],
            columns=["season", "id", "deadline_time"],
        )
        events["deadline_time"] = pd.to_datetime(events.deadline_time, utc=True)
        events["finished"] = False
        teams = pd.DataFrame(
            [
                (self.season, 1, "Mossford City", "MOS"),
                (self.season, 2, "Bracken Athletic", "BRA"),
                (self.season, 3, "Glenvale Borough", "GLN"),
                (self.old_season, 1, "Historical Club", "HIS"),
            ],
            columns=["season", "fpl_team_id", "name", "short_name"],
        )
        fixtures = pd.DataFrame(
            [
                (self.season, 100, 34, 3, 1, 4, 4),
                (self.season, 101, 35, 1, 2, 1, 5),
                (self.season, 102, 36, 2, 1, 4, None),
                (self.season, 103, 36, 1, 3, 0, 6),
                (self.season, 104, 37, 3, 2, 2.5, 3),
                (self.season, 105, 38, 2, 3, 3, 4),
                (self.season, 106, None, 2, 3, 2, 4),
                (self.old_season, 101, 35, 3, 1, 4, 4),
            ],
            columns=[
                "season", "fpl_fixture_id", "event", "home_fpl_team_id", "away_fpl_team_id",
                "team_h_difficulty", "team_a_difficulty",
            ],
        )
        fixtures["event"] = fixtures.event.astype("Int64")
        fixtures["finished"] = False
        fixtures["kickoff_time"] = pd.to_datetime(
            ["2027-04-25", "2027-05-02", "2027-05-09", "2027-05-10", "2027-05-16",
             "2027-05-24", "2027-05-03", "2027-05-02"],
            utc=True,
        )
        return {"events": events, "teams": teams, "fixtures": fixtures}

    def read_at(self, month, day):
        from scripts.telegram_fixtures import read_fixtures

        now = datetime(2027, month, day, 12, tzinfo=timezone.utc)
        with TemporaryDirectory() as directory:
            run_dir = Path(directory)
            (run_dir / "inputs").mkdir()
            self.pd.to_pickle(self.tables, run_dir / "inputs/runtime_tables.pkl")
            with patch("scripts.telegram_fixtures.verify_run", return_value=({}, self.saved, None, None)) as verify:
                result = read_fixtures(run_dir, now=now)
            verify.assert_called_once_with(run_dir)
        return result

    def test_reads_next_three_gameweeks_and_keeps_only_valid_official_ratings(self):
        result = self.read_at(4, 24)

        self.assertEqual(result["gameweeks"], [35, 36, 37])
        self.assertEqual({club["short_name"] for club in result["clubs"]}, {"MOS", "BRA", "GLN"})
        self.assertCountEqual(
            [(row["gameweek"], row["home"], row["away"], row["home_difficulty"], row["away_difficulty"])
             for row in result["fixtures"]],
            [
                (35, "MOS", "BRA", 1, 5),
                (36, "BRA", "MOS", 4, None),
                (36, "MOS", "GLN", None, None),
                (37, "GLN", "BRA", None, 3),
            ],
        )

    def test_old_runtime_tables_without_rating_columns_return_missing_ratings(self):
        self.tables["fixtures"] = self.tables["fixtures"].drop(columns=["team_h_difficulty", "team_a_difficulty"])

        result = self.read_at(4, 24)

        self.assertEqual(len(result["fixtures"]), 4)
        self.assertEqual(
            [(row["home_difficulty"], row["away_difficulty"]) for row in result["fixtures"]],
            [(None, None)] * 4,
        )

    def test_season_end_returns_short_window_then_no_gameweeks(self):
        short_window = self.read_at(5, 22)
        self.assertEqual(short_window["gameweeks"], [38])
        self.assertEqual([row["gameweek"] for row in short_window["fixtures"]], [38])

        after_last_deadline = self.read_at(5, 23)
        self.assertEqual(after_last_deadline["gameweeks"], [])
        self.assertEqual(after_last_deadline["fixtures"], [])


if __name__ == "__main__":
    unittest.main()
