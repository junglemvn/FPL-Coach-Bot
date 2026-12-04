import copy
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch


def stats(goals, assists, points):
    return {"goals": goals, "assists": assists, "points": points}


def make_player(player_id, web_name, name, team, season, weeks, expected, coverage="complete"):
    return {
        "fpl_player_id": player_id,
        "position": "MID",
        "team": team,
        "web_name": web_name,
        "name": name,
        "season": season,
        "weeks": weeks,
        "expected_points": expected,
        "forecast_coverage": coverage,
    }


def make_snapshot():
    return {
        "target_GW": 13,
        "history_through_GW": 12,
        "roster_captured_at_utc": "2026-12-01T12:00:00Z",
        "deadline_utc": "2099-12-07T12:00:00Z",
        "players": [
            make_player(10, "S. Ødegård", "Sofie Ødegård", "SYN", stats(0, None, 48),
                        {"2": stats(0, None, 2), "12": stats(0, 0, 7), "10": stats(0, 0, 1)}, 3.4),
            make_player(20, "Casey", "Morgan Casey", "SIM", stats(4, 2, 43),
                        {"12": stats(1, 0, 11)}, 7.2),
            make_player(21, "Casey", "Riley Casey", "MOCK", stats(3, 2, 42),
                        {"12": stats(0, 0, 4)}, None, None),
            make_player(30, "Drew Vale", "Drew Vale", "EXM", None, {}, 4.0),
            make_player(40, "Taylor Quill", "Taylor Quill", "EXM", stats(0, 0, 0),
                        {"12": stats(0, 0, 0)}, 0.0, "verified_blank"),
        ],
    }


def update_for(chat_type="private"):
    reply = AsyncMock()
    message = SimpleNamespace(reply_text=reply)
    return SimpleNamespace(
        message=message,
        effective_message=message,
        effective_chat=SimpleNamespace(id=100, type=chat_type),
        effective_user=SimpleNamespace(id=100),
    ), reply


class TelegramStatsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from src.telegram_stats import player, rank

        self.player = player
        self.rank = rank
        self.snapshot = make_snapshot()
        self.load_stats = Mock(side_effect=lambda: copy.deepcopy(self.snapshot))

    async def execute(self, handler, *args, chat_type="private"):
        update, reply = update_for(chat_type)
        await handler(update, SimpleNamespace(args=args), load_stats=self.load_stats)
        if reply.await_count:
            return "\n".join(call.args[0] for call in reply.await_args_list)
        return ""

    def assert_in_order(self, text, *labels):
        offsets = [text.index(label) for label in labels]
        self.assertEqual(offsets, sorted(offsets))

    async def test_player_normalizes_names_and_distinguishes_zero_from_missing(self):
        response = await self.execute(self.player, "SOFIE", "ODEGARD")

        self.assertIn("Sofie Ødegård", response)
        self.assertIn("Season through GW12", response)
        self.assertRegex(response, r"(?im)^Goals\s*:\s*0\s*$")
        self.assertIn("FPL assists: unavailable", response)
        self.assertRegex(response, r"(?im)^Actual points\s*:\s*48\s*$")
        self.assertIn("GW12 actual points: 7", response)
        self.assertIn("GW13 expected points: 3.40", response)
        self.assertNotRegex(response.lower(), r"snapshot|captur")

    async def test_ambiguous_player_search_requires_a_player_id(self):
        response = await self.execute(self.player, "Casey")

        self.assertIn("/player 20", response)
        self.assertIn("/player 21", response)
        self.assertIn("SIM", response)
        self.assertIn("MOCK", response)

        selected = await self.execute(self.player, "21")
        self.assertIn("Riley Casey", selected)
        self.assertNotIn("Morgan Casey", selected)

    async def test_default_rank_sorts_actual_season_points_and_keeps_zero(self):
        response = await self.execute(self.rank)

        self.assertIn("Season points", response)
        self.assertNotRegex(response.lower(), r"snapshot|captur")
        self.assert_in_order(response, "Ødegård", "Casey", "Taylor Quill")
        self.assertNotIn("Drew Vale", response)
        self.assertNotIn("expected points", response.lower())

    async def test_gameweek_rank_uses_actual_points_for_requested_week(self):
        response = await self.execute(self.rank, "gw", "12")

        self.assertIn("GW12 points", response)
        self.assert_in_order(response, "Casey", "Ødegård", "Taylor Quill")
        self.assertNotIn("Drew Vale", response)
        self.assertEqual(await self.execute(self.rank, "gw"), response)

        week_two = await self.execute(self.rank, "gw", "GW2")
        self.assertIn("GW2 points", week_two)
        self.assertIn("Ødegård", week_two)
        self.assertNotIn("Casey", week_two)

        future_week = await self.execute(self.rank, "gw", "13")
        self.assertIn("settled gameweek", future_week)
        self.assertNotIn("Casey", future_week)

    async def test_expected_rank_orders_available_forecasts_and_refuses_expired_run(self):
        response = await self.execute(self.rank, "expected")

        self.assertIn("GW13 expected points", response)
        self.assert_in_order(response, "Casey", "Drew Vale", "Ødegård", "Taylor Quill")
        self.assertEqual(response.count("Casey"), 1)
        self.assertIn("0.00 (verified blank)", response)

        self.snapshot["deadline_utc"] = "2000-12-07T12:00:00Z"
        expired = await self.execute(self.rank, "expected")
        self.assertRegex(expired.lower(), r"unavailable|expired|deadline|no current")
        self.assertNotIn("Drew Vale", expired)

        player_response = await self.execute(self.player, "20")
        self.assertIn("GW12", player_response)
        self.assertNotIn("7.20", player_response)

    async def test_group_commands_do_not_read_stats_or_reply(self):
        for handler, args in ((self.player, ("Casey",)), (self.rank, ())):
            with self.subTest(handler=handler.__name__):
                self.assertEqual(await self.execute(handler, *args, chat_type="group"), "")
        self.load_stats.assert_not_called()


class CommandMenuTests(unittest.IsolatedAsyncioTestCase):
    async def test_startup_registers_private_commands_and_owner_recommendation(self):
        from telegram import BotCommandScopeAllPrivateChats, BotCommandScopeChat
        from telegram_bot import BotConfig, build_application

        config = BotConfig(token="0:fake", allowed_user_id=100, run_dir=Path("test-run"))
        app = build_application(config)
        bot = SimpleNamespace(username="TestBot", set_my_commands=AsyncMock(return_value=True))
        await app.post_init(SimpleNamespace(bot=bot))

        common, owner = bot.set_my_commands.await_args_list
        self.assertEqual(common.kwargs["scope"], BotCommandScopeAllPrivateChats())
        self.assertEqual(owner.kwargs["scope"], BotCommandScopeChat(chat_id=100))
        common_commands = {command.command for command in common.args[0]}
        self.assertTrue({"player", "rank", "edit", "confirm"} <= common_commands)
        self.assertNotIn("recommendation", common_commands)
        self.assertIn("recommendation", {command.command for command in owner.args[0]})
        handlers = {command for group in app.handlers.values() for handler in group
                    for command in getattr(handler, "commands", ())}
        self.assertTrue(common_commands <= handlers)


class PlayerStatsReaderTests(unittest.TestCase):
    def test_verified_history_sums_double_gameweek_and_excludes_unsettled_fixtures(self):
        try:
            import pandas as pd
        except ImportError:
            self.skipTest("The stats reader requires the pipeline environment.")
        from scripts.telegram_stats import read_player_stats

        season = "2026-2027"
        saved = {key: value for key, value in make_snapshot().items() if key != "players"}
        saved.update(season=season, origin_utc="2026-12-01T12:00:00Z")
        fixtures = pd.DataFrame({
            "season": season,
            "fpl_fixture_id": [100, 101, 102, 103, 104],
            "event": [2, 12, 12, 12, 13],
            "finished": [True, True, True, False, True],
            "kickoff_time": pd.to_datetime(["2026-11-25T12:00:00Z"] * 5),
        })
        events = pd.DataFrame({
            "season": season,
            "id": [2, 12, 13],
            "finished": True,
            "data_checked": True,
            "released": True,
        })
        tables = {
            "fixtures": fixtures,
            "events": events,
            "player_matches": pd.DataFrame({
                "season": season,
                "fpl_player_id": 10,
                "fpl_fixture_id": [101, 104, 100, 103, 102],
                "GW": [12, 13, 2, 12, 12],
                "goals_scored": [1, 99, 0, 99, 0],
                "assists": [None, 0, 0, 0, 0],
                "P_off": [5, 99, 0, 99, 7],
            }),
            "players": pd.DataFrame({
                "season": season,
                "fpl_player_id": [10, 20],
                "fpl_team_id": [1, 1],
                "position": ["MID", "DEF"],
                "web_name": ["Stats", "Missing"],
                "name": ["Pat Stats", "Lee Missing"],
            }),
            "teams": pd.DataFrame({"season": [season], "fpl_team_id": [1], "short_name": ["SYN"]}),
        }
        forecast = pd.DataFrame({
            "season": season,
            "GW": [12, 13],
            "fpl_player_id": 10,
            "expected_points": [99.0, 4.5],
            "coverage": "complete",
        })
        with TemporaryDirectory() as directory:
            run_dir = Path(directory)
            (run_dir / "inputs").mkdir()
            (run_dir / "forecasts").mkdir()
            pd.to_pickle(tables, run_dir / "inputs/runtime_tables.pkl")
            forecast.to_csv(run_dir / "forecasts/gameweek_forecasts.csv", index=False)
            with patch("scripts.telegram_stats.verify_run", return_value=({}, saved, None, None)) as verify:
                result = read_player_stats(run_dir)
            verify.assert_called_once_with(run_dir)

        player, missing = result["players"]
        self.assertEqual(list(player["weeks"]), ["2", "12"])
        self.assertEqual(player["weeks"]["2"], stats(0, 0, 0))
        self.assertEqual(player["weeks"]["12"], stats(1, None, 12))
        self.assertEqual(player["season"], stats(1, None, 12))
        self.assertEqual(player["expected_points"], 4.5)
        self.assertEqual(player["team"], "SYN")
        self.assertIsNone(missing["season"])
        self.assertEqual(missing["weeks"], {})
        self.assertIsNone(missing["expected_points"])


if __name__ == "__main__":
    unittest.main()
