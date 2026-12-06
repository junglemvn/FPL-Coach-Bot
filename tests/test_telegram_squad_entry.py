import copy
import unittest
from collections import Counter
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telegram import ForceReply
from telegram.ext import CallbackQueryHandler, MessageHandler, filters

import telegram_bot as bot
from src.telegram_screenshot import POSITIONS, PitchScreenshot
from src.telegram_squad_entry import (
    blank_players,
    candidate_players,
    parse_price,
    price_counts,
    unresolved_slots,
)
from tests.test_telegram_editable_drafts import OWNER, RUN_DIR, buttons, fixtures, make_update


class SquadEntryTests(unittest.TestCase):
    def test_blank_players_have_independent_slots_and_unknown_prices(self):
        players = blank_players()
        self.assertEqual([row["position"] for row in players], [
            position for position, count in POSITIONS for _ in range(count)
        ])
        self.assertEqual([row["fpl_player_id"] for row in players], [None] * 15)
        self.assertEqual([row["selling_price"] for row in players], [None] * 15)
        self.assertEqual(unresolved_slots(players), list(range(15)))

        players[1]["fpl_player_id"] = 2
        players[1]["selling_price"] = 53
        players[2]["fpl_player_id"] = 3
        players[0]["selling_price"] = 99
        self.assertEqual(unresolved_slots(players), [0, *range(3, 15)])
        self.assertEqual(price_counts(players), (1, 2))
        self.assertIsNone(blank_players()[1]["fpl_player_id"])

    def test_candidates_match_aliases_and_enforce_position_uniqueness_and_club_cap(self):
        roster, _ = fixtures()
        players = blank_players()
        players[1].update(roster[1])
        for slot in (2, 3, 4):
            roster[slot]["fpl_team_id"] = 99
            players[slot].update(roster[slot])
        roster[0]["fpl_team_id"] = 99
        roster[-3].update(web_name="Sá", name="José Sá")
        roster[-2].update(web_name="Saa", name="Saa")

        def ids(query, *, slot=0):
            return [row["fpl_player_id"] for row in candidate_players(players, roster, slot, query)]

        self.assertEqual(ids("Sa"), [21, 22])
        self.assertEqual(ids("jose"), [21])
        self.assertEqual(ids(" #0021 "), [21])
        self.assertEqual(ids("2"), [])
        self.assertEqual(ids("2", slot=1), [2])
        self.assertEqual(ids("1"), [])
        self.assertEqual(ids("31"), [])
        self.assertEqual(ids(""), [])

    def test_parse_price_accepts_currency_and_rejects_invalid_values(self):
        for text, expected in (("5", 50), (" £5.5m ", 55), ("0.1", 1)):
            with self.subTest(text=text):
                self.assertEqual(parse_price(text), expected)
        for text in ("", "free", "0", "-5.5", "5.55", "5e1"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_price(text)


class SquadEntryFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.roster, self.cards = fixtures()
        self.context = SimpleNamespace(
            user_data={}, args=[], bot=SimpleNamespace(id=42, is_bot=True),
        )
        self.next_id = 1000
        self.helper_calls = []
        self.advice_payloads = []

        def run_helper(module, action, run_dir, *, payload=None):
            self.assertEqual((module, run_dir), ("scripts.telegram_screenshot", str(RUN_DIR)))
            self.helper_calls.append(action)
            if action == "roster":
                return {"target_GW": 16, "players": self.roster}
            self.assertEqual(action, "advice")
            self.advice_payloads.append(copy.deepcopy(payload))
            return {"synthetic_advice": True}

        self.read_image = self.enterContext(patch.object(bot, "read_image"))
        self.enterContext(patch.object(bot, "run_helper", side_effect=run_helper))
        self.enterContext(patch.object(bot, "screenshot_advice_text", return_value="Advice generated"))
        app = bot.build_application(bot.BotConfig(token="0:fake", allowed_user_id=OWNER, run_dir=RUN_DIR))
        handlers = [handler for group in app.handlers.values() for handler in group]
        self.commands = {
            name: handler.callback for handler in handlers for name in getattr(handler, "commands", ())
        }
        self.callback = next(handler.callback for handler in handlers if isinstance(handler, CallbackQueryHandler))
        self.text_handler = next(
            handler.callback for handler in handlers
            if isinstance(handler, MessageHandler) and str(handler.filters) == str(filters.TEXT & ~filters.COMMAND)
        )

    @property
    def draft(self):
        return self.context.user_data[bot.DRAFT]

    def update(self, *, text=None, reply_to=None, user_id=OWNER, chat_id=OWNER):
        update = make_update(text=text, user_id=user_id)
        update.effective_chat.id = chat_id
        self.next_id += 2
        message = update.message
        message.message_id = self.next_id
        message.chat = update.effective_chat
        message.chat_id = chat_id
        message.reply_to_message = reply_to
        message.reply_text.return_value = SimpleNamespace(
            message_id=self.next_id + 1, chat=message.chat, chat_id=chat_id, from_user=self.context.bot,
        )
        return update

    async def command(self, name, *args, **sender):
        self.context.args = list(args)
        update = self.update(text=" ".join((f"/{name}", *args)), **sender)
        await self.commands[name](update, self.context)
        return update.effective_message.reply_text

    async def upload(self, cards=None):
        self.read_image.return_value = PitchScreenshot(
            self.cards if cards is None else cards, source_GW=15, view="iphone_transfers",
        )
        update = self.update()
        await bot.screenshot(update, self.context, run_dir=RUN_DIR)
        return update.effective_message.reply_text

    async def press(self, callback_data, *, user_id=OWNER, chat_id=OWNER):
        update = self.update(user_id=user_id, chat_id=chat_id)
        update.callback_query = SimpleNamespace(
            data=callback_data,
            answer=AsyncMock(),
            message=update.message,
            from_user=update.effective_user,
        )
        update.message = None
        await self.callback(update, self.context)
        update.callback_query.answer.assert_awaited_once()
        return update.effective_message.reply_text

    async def reply(self, text, *, to=None, **sender):
        update = self.update(text=text, reply_to=to, **sender)
        await self.text_handler(update, self.context)
        return update.effective_message.reply_text

    def button(self, response, action):
        matching = [
            button for button in buttons(response) if button.callback_data.split(":", 3)[3] == action
        ]
        self.assertEqual(len(matching), 1, f"Expected {action} among {buttons(response)}")
        return matching[0]

    def prompt_message(self, response):
        self.assertIsInstance(response.await_args.kwargs.get("reply_markup"), ForceReply)
        message = response.return_value
        message.text = response.await_args.args[0]
        return message

    async def pick(self, player):
        candidates = await self.reply(player["web_name"])
        action = f"pick:{player['fpl_player_id']}"
        return await self.press(self.button(candidates, action).callback_data)

    async def test_manual_select_builds_and_confirms_squad_with_unknown_finances(self):
        initial = await self.command("select")
        self.assertEqual(self.helper_calls, ["roster"])
        self.read_image.assert_not_called()
        self.assertEqual(unresolved_slots(self.draft["players"]), list(range(15)))

        await self.command("confirm")
        self.assertEqual(self.advice_payloads, [])
        await self.press(self.button(initial, "fix").callback_data)
        for player in self.roster[:15]:
            preview = await self.pick(player)

        self.assertEqual(self.helper_calls, ["roster"])
        await self.press(self.button(preview, "confirm").callback_data)

        self.assertEqual(len(self.advice_payloads), 1)
        payload = self.advice_payloads[0]
        self.assertEqual(payload["target_GW"], 16)
        self.assertIsNone(payload["bank_tenths"])
        self.assertIsNone(payload["free_transfers"])
        self.assertEqual(Counter(row["position"] for row in payload["players"]), dict(POSITIONS))
        self.assertEqual([row["fpl_player_id"] for row in payload["players"]], list(range(1, 16)))
        self.assertEqual([row["selling_price"] for row in payload["players"]], [None] * 15)

    async def test_manual_search_cannot_offer_a_fourth_player_from_one_club(self):
        for player in self.roster[:4]:
            player["fpl_team_id"] = 99
        initial = await self.command("select")
        await self.press(self.button(initial, "fix").callback_data)
        for player in self.roster[:3]:
            await self.pick(player)

        candidates = await self.reply("DEF Example 2")
        self.assertFalse(any(button.callback_data.endswith(":pick:4") for button in buttons(candidates)))
        self.assertEqual(unresolved_slots(self.draft["players"]), list(range(3, 15)))
        await self.pick(self.roster[-1])
        self.assertEqual(self.draft["players"][3]["fpl_player_id"], 31)

    async def test_transfer_terms_reject_partial_update_and_preserve_zero(self):
        preview = await self.upload()
        finance = await self.press(self.button(preview, "finance").callback_data)
        prompt = await self.press(self.button(finance, "terms").callback_data)
        retry = await self.reply("bank 1.5; free transfers -1", to=self.prompt_message(prompt))
        self.assertIsNone(self.draft["bank_tenths"])
        self.assertIsNone(self.draft["free_transfers"])

        updated = await self.reply("bank 0; free transfers 0", to=self.prompt_message(retry))
        self.assertEqual(self.draft["bank_tenths"], 0)
        self.assertEqual(self.draft["free_transfers"], 0)
        self.assertIn("Free transfers: 0", updated.await_args.args[0])

    async def test_starting_new_squad_requires_current_owned_confirmation(self):
        prior_preview = await self.upload()
        original_id = self.draft["draft_id"]
        original_players = copy.deepcopy(self.draft["players"])
        resume = await self.command("select")
        self.assertEqual(self.helper_calls, ["roster"])
        queued_reset = await self.press(self.button(resume, "restart").callback_data)
        stale_reset = self.button(queued_reset, "restart_confirm").callback_data
        await self.press(self.button(queued_reset, "cancel").callback_data)
        await self.press(stale_reset)
        self.assertEqual(self.draft["players"], original_players)

        resume = await self.command("select")
        queued_reset = await self.press(self.button(resume, "restart").callback_data)
        reset = self.button(queued_reset, "restart_confirm").callback_data
        await self.press(reset, user_id=OWNER + 1)
        self.assertEqual(self.draft["draft_id"], original_id)
        self.assertEqual(self.draft["players"], original_players)

        await self.press(reset)
        self.assertNotEqual(self.draft["draft_id"], original_id)
        self.assertEqual(self.draft["players"], blank_players())
        await self.press(self.button(prior_preview, "confirm").callback_data)
        self.assertEqual(self.advice_payloads, [])

    async def test_ocr_fix_preserves_readable_slots_and_rejects_stale_confirmation(self):
        original = await self.upload()
        old_confirmation = self.button(original, "confirm").callback_data
        cards = self.cards.copy()
        cards[0] = ("GK", "", 50)
        cards[2] = ("DEF", "", 50)
        preview = await self.upload(cards)
        fix = self.button(preview, "fix")
        self.assertRegex(fix.text, r"^Fix 2\b")
        self.assertFalse(any(button.callback_data.endswith(":confirm") for button in buttons(preview)))
        self.assertIn("GK Example 2", preview.await_args.args[0])
        readable = {index: copy.deepcopy(self.draft["players"][index]) for index in [1, *range(3, 15)]}

        await self.press(fix.callback_data)
        candidates = await self.reply("GK Example 1")
        pick = self.button(candidates, "pick:1").callback_data
        await self.press(pick)
        self.assertEqual(unresolved_slots(self.draft["players"]), [2])
        revision = self.draft["revision"]
        await self.press(pick)
        await self.press(old_confirmation)
        self.assertEqual(self.draft["revision"], revision)
        await self.command("confirm")
        self.assertEqual(self.advice_payloads, [])

        revised = await self.pick(self.roster[2])
        self.assertEqual({index: self.draft["players"][index] for index in readable}, readable)
        await self.press(old_confirmation)
        self.assertEqual(self.advice_payloads, [])
        await self.press(self.button(revised, "confirm").callback_data)
        self.assertEqual(len(self.advice_payloads), 1)

    async def test_price_prompt_updates_one_slot_and_requires_current_owned_draft(self):
        preview = await self.upload()
        advice = await self.press(self.button(preview, "confirm").callback_data)

        async def open_price(current):
            menu = await self.press(self.button(current, "finance").callback_data)
            price = self.button(menu, "price:1").callback_data
            rejected = await self.press(price, user_id=OWNER + 1)
            rejected.assert_not_awaited()
            return self.prompt_message(await self.press(price))

        stale_prompt = await open_price(advice)
        preview = await self.upload()
        await self.reply("9.9", to=stale_prompt)
        self.assertEqual([row["selling_price"] for row in self.draft["players"]], [50] * 15)

        old_confirmation = self.button(preview, "confirm").callback_data
        advice = await self.press(old_confirmation)
        price_prompt = await open_price(advice)
        await self.reply("9.9", to=price_prompt, chat_id=OWNER + 1)
        self.assertEqual([row["selling_price"] for row in self.draft["players"]], [50] * 15)
        price_prompt = await open_price(await self.command("select"))
        response = await self.reply("5.7", to=price_prompt)
        self.assertEqual([row["selling_price"] for row in self.draft["players"]], [50, 57, *([50] * 13)])
        self.assertFalse(self.draft["confirmed"])
        await self.press(old_confirmation)
        self.assertEqual(len(self.advice_payloads), 2)
        revised = await self.press(self.button(response, "cancel").callback_data)
        await self.press(self.button(revised, "confirm").callback_data)
        self.assertEqual(len(self.advice_payloads), 3)
        self.assertEqual(self.advice_payloads[-1]["players"][1]["selling_price"], 57)
