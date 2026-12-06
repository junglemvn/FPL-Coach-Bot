import copy
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telegram.constants import ChatType

import telegram_bot as bot
from src.telegram_screenshot import POSITIONS, PitchScreenshot, match_card_slots, match_cards


RUN_DIR = Path("synthetic-forecast")
OWNER = 100


def fixtures():
    roster = []
    for position, count in POSITIONS:
        for index in range(1, count + 1):
            roster.append({
                "fpl_player_id": len(roster) + 1,
                "position": position,
                "web_name": f"{position} Example {index}",
            })
    cards = [(row["position"], row["web_name"], 50) for row in roster]
    roster.extend([
        {"fpl_player_id": 21, "position": "GK", "web_name": "Reserve Keeper"},
        {"fpl_player_id": 22, "position": "GK", "web_name": "Reserve Goalkeeper"},
        {"fpl_player_id": 31, "position": "DEF", "web_name": "Reserve Defender"},
    ])
    for row in roster:
        row.update(
            name=f"Synthetic {row['web_name']}",
            team=f"T{row['fpl_player_id'] % 8}",
            fpl_team_id=row["fpl_player_id"] % 8 + 1,
        )
    return roster, cards


def make_update(*, user_id=OWNER, text=None):
    message = SimpleNamespace(
        reply_text=AsyncMock(),
        text=text,
        caption=None,
        document=None,
        photo=[SimpleNamespace(file_size=8, get_file=AsyncMock(return_value=SimpleNamespace(
            download_as_bytearray=AsyncMock(return_value=bytearray(b"test img")),
        )))],
        from_user=SimpleNamespace(id=user_id),
    )
    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=user_id, type=ChatType.PRIVATE),
        effective_user=message.from_user,
        effective_message=message,
        message=message,
        callback_query=None,
    )


def buttons(response):
    for call in reversed(response.await_args_list):
        if markup := call.kwargs.get("reply_markup"):
            return [button for row in markup.inline_keyboard for button in row]
    return []


class ScreenshotSlotTests(unittest.TestCase):
    def test_duplicate_identity_leaves_both_slots_open_and_discards_both_prices(self):
        roster, cards = fixtures()
        duplicated = [cards[0], cards[0], *cards[2:]]
        slots = match_card_slots(duplicated, roster)

        self.assertEqual(len(slots), 15)
        for slot in slots[:2]:
            self.assertEqual(slot["position"], "GK")
            self.assertIsNone(slot["fpl_player_id"])
            self.assertIsNone(slot["selling_price"])
        self.assertEqual(slots[2]["fpl_player_id"], 3)
        with self.assertRaisesRegex(ValueError, "15 distinct players"):
            match_cards(duplicated, roster)


class ScreenshotAdviceFormattingTests(unittest.TestCase):
    def test_confirm_reply_omits_market_snapshot(self):
        saved = {
            "recommendation": {"transfers_in": [], "sold_tenths": 0, "bought_tenths": 0},
            "compared": False,
            "prices_missing": [],
            "terms_missing": [],
            "optimal": True,
            "horizon_GWs": [16],
            "roster_captured_at_utc": "2026-12-01T12:00:00Z",
            "free_transfers": 1,
        }
        with patch.object(bot, "format_recommendation", return_value="Advice generated"):
            response = bot.screenshot_advice_text(saved, source_GW=15)

        self.assertIn("Screenshot GW15 · Forecast GW16", response)
        self.assertNotRegex(response.lower(), r"snapshot|captur")


class ScreenshotDraftTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.roster, self.cards = fixtures()
        self.context = SimpleNamespace(user_data={}, args=[])
        self.advice_payloads = []

        def run_helper(module, action, run_dir, *, payload=None):
            self.assertEqual((module, run_dir), ("scripts.telegram_screenshot", str(RUN_DIR)))
            if action == "roster":
                return {"target_GW": 16, "players": self.roster}
            self.assertEqual(action, "advice")
            self.advice_payloads.append(copy.deepcopy(payload))
            return {"synthetic_advice": True}

        self.read_image = self.enterContext(patch.object(bot, "read_image"))
        self.enterContext(patch.object(bot, "run_helper", side_effect=run_helper))
        self.render_advice = self.enterContext(
            patch.object(bot, "screenshot_advice_text", return_value="Advice generated")
        )

    async def upload(self, cards=None):
        self.read_image.return_value = PitchScreenshot(
            self.cards if cards is None else cards, source_GW=15, view="iphone_transfers",
        )
        update = make_update()
        await bot.screenshot(update, self.context, run_dir=RUN_DIR)
        return update.message.reply_text

    async def command(self, field, *args, text=None):
        self.context.args = list(args)
        update = make_update(text=text)
        await bot.revise_screenshot(update, self.context, run_dir=RUN_DIR, field=field)
        return update.message.reply_text

    async def press(self, callback_data, *, user_id=OWNER, chat_id=None):
        update = make_update(user_id=user_id)
        if chat_id is not None:
            update.effective_chat.id = chat_id
        update.callback_query = SimpleNamespace(
            data=callback_data,
            answer=AsyncMock(),
            message=update.message,
            from_user=update.effective_user,
        )
        update.message = None
        await bot.screenshot_callback(update, self.context, run_dir=RUN_DIR)
        update.callback_query.answer.assert_awaited_once()
        return update.effective_message.reply_text

    def button(self, response, action, value=None):
        suffix = f":{action}" if value is None else f":{action}:{value}"
        options = [button.callback_data for button in buttons(response) if button.callback_data.endswith(suffix)]
        self.assertEqual(len(options), 1, f"Expected {suffix} among {buttons(response)}")
        return options[0]

    @property
    def draft(self):
        return self.context.user_data[bot.DRAFT]

    async def edit_player(self, preview, slot, name, player_id):
        slots = await self.press(self.button(preview, "edit"))
        await self.press(self.button(slots, "slot", slot))
        candidates = await self.command(None, text=name)
        pick = self.button(candidates, "pick", player_id)
        return await self.press(pick), pick

    async def test_valid_screenshot_confirms_identical_squad_with_unknown_finances(self):
        preview = await self.upload()
        self.assertIn("GK Example 1", preview.await_args.args[0])
        self.assertEqual(self.advice_payloads, [])

        await self.command("confirm")

        self.assertEqual(len(self.advice_payloads), 1)
        payload = self.advice_payloads[0]
        self.assertEqual([row["fpl_player_id"] for row in payload["players"]], list(range(1, 16)))
        self.assertEqual([row["selling_price"] for row in payload["players"]], [50] * 15)
        self.assertIsNone(payload["bank_tenths"])
        self.assertIsNone(payload["free_transfers"])
        self.render_advice.assert_called_once_with({"synthetic_advice": True}, source_GW=15)

    async def test_missing_or_ambiguous_player_previews_and_blocks_confirmation(self):
        for label in ("", "Reserve..."):
            with self.subTest(label=label):
                preview = await self.upload([("GK", label, 50), *self.cards[1:]])
                self.assertIn("GK Example 2", preview.await_args.args[0])
                self.assertIn("Unresolved", preview.await_args.args[0])
                self.assertEqual(len(self.draft["players"]), 15)
                self.assertIsNone(self.draft["players"][0]["fpl_player_id"])
                self.assertFalse(any(item.callback_data.endswith(":confirm") for item in buttons(preview)))
                await self.command("confirm")
                await self.press(bot.screenshot_button(self.draft, "Confirm", "confirm").callback_data)
                self.assertEqual(self.advice_payloads, [])

                revised, _ = await self.edit_player(preview, 0, "Reserve", 21)
                self.assertIn("Reserve Keeper", revised.await_args.args[0])
                self.assertFalse(self.draft["confirmed"])
                await self.press(self.button(revised, "confirm"))
                self.assertEqual(self.advice_payloads[-1]["players"][0]["fpl_player_id"], 21)
                self.advice_payloads.clear()

    async def test_replacing_valid_player_clears_price_and_requires_fresh_confirmation(self):
        preview = await self.upload()
        confirmation = self.button(preview, "confirm")
        advice = await self.press(confirmation)
        self.assertEqual(len(self.advice_payloads), 1)

        revised, pick = await self.edit_player(advice, 0, "Reserve Keeper", 21)
        self.assertFalse(self.draft["confirmed"])
        self.assertIsNone(self.draft["players"][0]["selling_price"])
        self.assertEqual(self.draft["players"][1]["selling_price"], 50)

        await self.press(pick)
        await self.press(confirmation)
        self.assertEqual(len(self.advice_payloads), 1)

        await self.press(self.button(revised, "confirm"))
        self.assertEqual(len(self.advice_payloads), 2)
        self.assertEqual(
            [row["fpl_player_id"] for row in self.advice_payloads[-1]["players"]],
            [21, *range(2, 16)],
        )

    async def test_foreign_and_stale_callbacks_cannot_confirm(self):
        preview = await self.upload()
        old_confirmation = self.button(preview, "confirm")
        await self.press(old_confirmation, user_id=200, chat_id=OWNER)
        await self.press(old_confirmation, chat_id=200)
        self.assertFalse(self.draft["confirmed"])

        current = await self.upload()
        await self.press(old_confirmation)
        self.assertEqual(self.advice_payloads, [])
        confirmation = self.button(current, "confirm")
        await self.press(confirmation)
        await self.press(confirmation)
        self.assertEqual(len(self.advice_payloads), 1)

    async def test_financial_edits_require_fresh_confirmation(self):
        preview = await self.upload()
        old_confirmation = self.button(preview, "confirm")
        await self.press(old_confirmation)

        sale_preview = await self.command("sell", "GK", "Example", "1", "5.5")
        self.assertIn("£5.5m", sale_preview.await_args.args[0])
        self.assertFalse(self.draft["confirmed"])
        budget_preview = await self.command("budget", "1.2")
        self.assertIn("£1.2m", budget_preview.await_args.args[0])
        free_preview = await self.command("free_transfers", "0")
        self.assertIn("Free transfers: 0", free_preview.await_args.args[0])
        await self.press(old_confirmation)
        await self.press(self.button(sale_preview, "confirm"))
        await self.press(self.button(budget_preview, "confirm"))
        self.assertEqual(len(self.advice_payloads), 1)

        await self.press(self.button(free_preview, "confirm"))

        self.assertEqual(len(self.advice_payloads), 2)
        self.assertEqual(self.advice_payloads[1]["players"][0]["selling_price"], 55)
        self.assertEqual(self.advice_payloads[1]["bank_tenths"], 12)
        self.assertEqual(self.advice_payloads[1]["free_transfers"], 0)

    async def test_confirmation_rejects_four_players_from_one_club(self):
        for player in self.roster[:4]:
            player.update(team="SYN", fpl_team_id=99)
        await self.upload()

        response = await self.command("confirm")

        self.assertFalse(self.draft["confirmed"])
        self.assertEqual(self.advice_payloads, [])
        self.assertIn("three", response.await_args.args[0].lower())

    async def test_unusable_pitches_preserve_existing_draft(self):
        preview = await self.upload()
        original = copy.deepcopy(self.draft)

        for cards in (self.cards[:-1], [(position, "", price) for position, _, price in self.cards]):
            response = await self.upload(cards)
            self.assertEqual(buttons(response), [])
            self.assertEqual(self.draft, original)

        await self.press(self.button(preview, "confirm"))
        self.assertEqual(len(self.advice_payloads), 1)

    async def test_rejected_image_preserves_existing_draft(self):
        preview = await self.upload()
        original = copy.deepcopy(self.draft)
        self.read_image.side_effect = ValueError("Unsupported screenshot")
        response = await self.upload()
        self.assertIn("Unsupported screenshot", response.await_args.args[0])
        self.assertEqual(self.draft, original)

        await self.press(self.button(preview, "confirm"))
        self.assertEqual(len(self.advice_payloads), 1)


if __name__ == "__main__":
    unittest.main()
