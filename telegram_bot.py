"""Start the local FPL Telegram bot with polling."""

import asyncio
import json
import logging
import os
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import lru_cache, partial
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory
from time import monotonic

from telegram import (
    BotCommand, BotCommandScopeAllPrivateChats, BotCommandScopeChat, InlineKeyboardButton,
    InlineKeyboardMarkup, Update,
)
from telegram.constants import ChatType
from telegram.error import InvalidToken, TelegramError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

from src.telegram_advice import latest_advice
from src.telegram_fixtures import fixtures
from src.telegram_screenshot import (
    POSITIONS, SCREENSHOT_HINT, match_card_slots, name_key, read_screenshot, tenths, updates, validate_squad,
)
from src.telegram_stats import player, rank
from src.telegram_table import table


ROOT = Path(__file__).resolve().parent
LOGGER = logging.getLogger(__name__)
MAX_SCREENSHOT_BYTES = 8 * 1024 * 1024
TABLE_CACHE_SECONDS = 60
DRAFT = "screenshot_squad"
SCREENSHOT_EXAMPLE = "budget: 1m; free transfers: 2"
STATUS_LABELS = {
    "early_preview": "Early preview",
    "offline_reproduction": "Offline reproduction (preview evidence)",
    "final_pre_deadline": "Final pre-deadline recommendation",
}


@dataclass(frozen=True)
class BotConfig:
    token: str = field(repr=False)
    allowed_user_id: int
    run_dir: Path
    manager_season: str | None = None
    advice_dir: Path = ROOT / "data/pipeline/telegram_advice"

    @classmethod
    def from_environment(cls) -> "BotConfig":
        token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        if not token:
            raise ValueError("Set TELEGRAM_BOT_TOKEN to the token from BotFather.")

        user_id = os.environ.get("TELEGRAM_ALLOWED_USER_ID", "").strip()
        try:
            if not user_id.isascii() or not user_id.isdecimal():
                raise ValueError
            allowed_user_id = int(user_id)
            if allowed_user_id < 1:
                raise ValueError
        except ValueError:
            raise ValueError(
                "Set TELEGRAM_ALLOWED_USER_ID to a positive numeric Telegram user ID."
            ) from None

        run_dir_value = os.environ.get("FPL_BOT_RUN_DIR", "").strip()
        if not run_dir_value:
            raise ValueError("Set FPL_BOT_RUN_DIR to the directory of a saved FPL run.")
        try:
            run_dir = Path(run_dir_value).expanduser().resolve(strict=True)
            if not run_dir.is_dir():
                raise ValueError
        except (OSError, RuntimeError, ValueError):
            raise ValueError("FPL_BOT_RUN_DIR must point to an existing directory.") from None

        manager_season = os.environ.get("FPL_TELEGRAM_SEASON", "").strip() or None
        if manager_season is not None and not os.environ.get("FPL_TELEGRAM_DATABASE_URL", "").strip():
            raise ValueError("Set FPL_TELEGRAM_DATABASE_URL for the Telegram reader role.")
        advice_dir_value = os.environ.get("FPL_TELEGRAM_ADVICE_DIR", "").strip()
        advice_dir = Path(advice_dir_value).expanduser().resolve() if advice_dir_value else cls.advice_dir
        return cls(token=token, allowed_user_id=allowed_user_id, run_dir=run_dir,
                   manager_season=manager_season, advice_dir=advice_dir)


def is_allowed(update: Update, allowed_user_id: int) -> bool:
    chat = update.effective_chat
    user = update.effective_user
    return (
        chat is not None
        and chat.type == ChatType.PRIVATE
        and user is not None
        and user.id == allowed_user_id
    )


async def start(
    update: Update, _context: ContextTypes.DEFAULT_TYPE, *, allowed_user_id: int
) -> None:
    message = private_message(update)
    if message is None:
        return
    text = (f"{SCREENSHOT_HINT} Review the preview, edit any player, then confirm to get advice. "
            f"You can include \"{SCREENSHOT_EXAMPLE}\" in the caption.\n\n"
            "Use /player followed by a name for stats, or /rank to see the points leaders.\n"
            "Use /fixtures followed by a club name or code to see its next three gameweeks.\n"
            "Use /table to see the Premier League standings.")
    if is_allowed(update, allowed_user_id):
        text += "\n\nUse /recommendation to see the verified saved FPL run."
    await message.reply_text(text)


def run_helper(module: str, *args: str, payload=None):
    environment = os.environ.copy()
    environment.pop("TELEGRAM_BOT_TOKEN", None)
    environment.pop("MANAGER_DATABASE_URL", None)
    if module != "scripts.telegram_manager":
        environment.pop("FPL_TELEGRAM_DATABASE_URL", None)
    if module in {
        "scripts.telegram_screenshot", "scripts.telegram_stats", "scripts.telegram_fixtures", "scripts.telegram_table",
    }:
        environment.pop("DATABASE_URL", None)
    interpreter = environment.get("FPL_BOT_HELPER_PYTHON") or str(ROOT / ".venv/bin/python")
    result = subprocess.run(
        [interpreter, "-B", "-m", module, *args],
        cwd=ROOT, env=environment, capture_output=True, text=True, encoding="utf-8", check=True,
        input=json.dumps(payload) if payload is not None else None, timeout=40,
    )
    return json.loads(result.stdout)


def load_saved_run(run_dir: Path) -> dict:
    return run_helper("scripts.telegram_saved_run", str(run_dir))


def format_recommendation(saved: dict, *, include_transfer_advice=True) -> str:
    result = saved["recommendation"]
    names = saved["player_names"]

    def name(player_id: int) -> str:
        return names[str(player_id)]

    status = STATUS_LABELS[result["recommendation_type"]]
    starting = ", ".join(map(name, result["starting_XI"]))
    bench = ", ".join(map(name, result["bench"]))
    lines = [
        f"GW{result['target_GW']} · {status}",
        f"History through GW{result['history_through_GW']}",
        "",
        f"Starting XI: {starting}",
        f"Captain: {name(result['captain'])}",
        f"Vice-captain: {name(result['vice'])}",
        f"Bench: {bench} (reserve GK last)",
        "",
        f"Expected points: {result['expected_GW_points']:.2f} this GW, "
        f"{result['expected_horizon_points']:.2f} over the saved horizon",
    ]
    if result["bank_tenths"] is not None:
        lines.insert(-1, f"Bank: £{result['bank_tenths'] / 10:.1f}m")
    if include_transfer_advice and result["selection_mode"] == "manage":
        moves = [
            f"{name(outgoing)} → {name(incoming)}"
            for outgoing, incoming in zip(result["transfers_out"], result["transfers_in"], strict=True)
        ]
        lines.extend(["", "Advice: " + ("Transfer " + ", ".join(moves) if moves else "Hold")])
        gain = result.get("expected_horizon_gain_over_hold")
        if gain is not None:
            lines.append(f"Expected gain over holding: {gain:+.2f} points over the saved horizon")
    return "\n".join(lines)


async def recommendation(
    update: Update, _context: ContextTypes.DEFAULT_TYPE, *, allowed_user_id: int, run_dir: Path
) -> None:
    if update.message is None or not is_allowed(update, allowed_user_id):
        return

    try:
        saved = await asyncio.to_thread(load_saved_run, run_dir)
        message = format_recommendation(saved)
    except subprocess.CalledProcessError as error:
        LOGGER.error("Saved run verification failed for %s:\n%s", run_dir, error.stderr.strip())
        message = "The saved recommendation is unavailable."
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
        LOGGER.exception("Could not load the saved recommendation from %s", run_dir)
        message = "The saved recommendation is unavailable."
    await update.message.reply_text(message)


def format_squad(saved: dict) -> str:
    state = saved["state"]
    names = saved["player_names"]
    lines = [
        f"Confirmed squad · GW{state['next_GW']} · version {state['state_version']}",
        f"Bank: £{state['bank_tenths'] / 10:.1f}m · Free transfers: {state['free_transfers']}",
        "",
        "Players and purchase prices",
    ]
    lines.extend(f"{names[str(player)]} · £{price / 10:.1f}m" for player, price in state["purchases"])
    return "\n".join(lines)


def transfer_reply(saved: dict, *, advice_dir: Path) -> str:
    state = saved["state"]
    advice = latest_advice(advice_dir, state)
    if advice is None:
        return f"Fresh transfer advice is pending for GW{state['next_GW']} and your current squad."

    status = STATUS_LABELS[advice["recommendation_type"]]
    move = ", ".join(f"{outgoing} → {incoming}" for outgoing, incoming in advice["moves"])
    action = f"Transfer {move}" if move else "Hold"
    weeks = advice["horizon_GWs"]
    horizon = "–".join(f"GW{week}" for week in (weeks[0], weeks[-1])) if len(weeks) > 1 else f"GW{weeks[0]}"
    return "\n".join([
        f"GW{advice['target_GW']} · {status} · squad version {advice['state_version']}",
        f"History through GW{advice['history_through_GW']}",
        "",
        f"Advice: {action}",
        f"Recommended: {advice['expected_GW_points']:.2f} pts this GW, "
        f"{advice['expected_horizon_points']:.2f} pts over {horizon}",
        f"Hold: {advice['hold_GW_points']:.2f} pts this GW, {advice['hold_horizon_points']:.2f} pts over {horizon}",
        f"Projected gain over holding: {advice['expected_horizon_gain_over_hold']:+.2f} pts over {horizon}",
    ])


async def personalized(
    update: Update, _context: ContextTypes.DEFAULT_TYPE, *, season: str, formatter: Callable[[dict], str]
) -> None:
    chat = update.effective_chat
    sender = update.effective_user
    if update.message is None or chat is None or chat.type != ChatType.PRIVATE or sender is None:
        return

    try:
        saved = await asyncio.to_thread(run_helper, "scripts.telegram_manager", str(sender.id), season)
        if saved is None:
            message = "No confirmed squad is linked to this Telegram account."
        else:
            message = await asyncio.to_thread(formatter, saved)
    except subprocess.CalledProcessError as error:
        LOGGER.error("Telegram manager read failed:\n%s", error.stderr.strip())
        message = "Your squad information is temporarily unavailable."
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
        LOGGER.exception("Could not read personalized Telegram data")
        message = "Your squad information is temporarily unavailable."
    await update.message.reply_text(message)


def private_message(update):
    chat = update.effective_chat
    return update.message if chat and chat.type == ChatType.PRIVATE and update.effective_user else None


def screenshot_player_label(row):
    if row["fpl_player_id"] is None:
        label = " ".join(row["ocr_label"].split())[:40]
        return f"Unresolved ({label or 'blank'})"
    return row["web_name"][:40]


def screenshot_preview(draft):
    players = draft["players"]
    source = draft.get("source_GW")
    is_points = draft["view"] == "iphone_points"
    forecast = f"Forecast GW{draft['target_GW']}"

    def labels(rows):
        parts = []
        for row in rows:
            label = screenshot_player_label(row)
            if row["selling_price"] is not None:
                label += f" (£{row['selling_price'] / 10:.1f}m)"
            elif row["fpl_player_id"] is not None and not is_points:
                label += " (price unreadable)"
            parts.append(label)
        return ", ".join(parts)

    heading = f"Screenshot GW{source}" if source is not None else "Screenshot squad"
    lines = [f"{heading} · {forecast}"]
    prices_missing = any(row["selling_price"] is None for row in players)
    if is_points:
        lines.extend(["Screenshot starters: " + labels(players[:11]),
                      "Screenshot bench: " + labels(players[11:])])
        if prices_missing:
            lines.append("Points screenshots give lineup advice until you supply the selling prices.")
    else:
        for pos, _ in POSITIONS:
            lines.append(f"{pos}: " + labels(row for row in players if row["position"] == pos))
    bank, free = draft.get("bank_tenths"), draft.get("free_transfers")
    lines.extend([
        "",
        f"Bank: {'not shown' if bank is None else f'£{bank / 10:.1f}m'}"
        f" · Free transfers: {'not shown' if free is None else free}",
        "Use Edit player or /edit to fix any slot. Confirm with the button or /confirm only if all 15 players are "
        "still in your current squad. Check selling prices, bank and free transfers first. "
        f"Add \"{SCREENSHOT_EXAMPLE}\" if the bank or free transfers are missing. "
        "Set an individual selling price with /sell Player 5.5.",
    ])
    if any(row["fpl_player_id"] is None for row in players):
        lines.append("Choose a player for each unresolved slot before confirming.")
    if (not is_points or not prices_missing) and (bank is None or free is None or prices_missing):
        lines.append("Missing financial details mean lineup advice only.")
    return "\n".join(lines)


def screenshot_button(draft, label, action):
    return InlineKeyboardButton(label, callback_data=f"ss:{draft['draft_id']}:{draft['revision']}:{action}")


async def reply_screenshot_preview(message, draft):
    await message.reply_text(
        screenshot_preview(draft),
        reply_markup=InlineKeyboardMarkup([[
            screenshot_button(draft, "Edit player", "edit"),
            screenshot_button(draft, "Confirm", "confirm"),
        ]]),
    )


def screenshot_advice_text(saved, *, source_GW=None):
    result = saved["recommendation"]
    advice = format_recommendation(saved, include_transfer_advice=saved["compared"])
    if len(saved["prices_missing"]) == 15:
        advice += "\n\nLineup only. Upload a Transfers pitch with all 15 selling prices for transfer advice."
    elif saved["prices_missing"]:
        advice += "\n\nLineup only. Add the selling prices for " + ", ".join(saved["prices_missing"]) + "."
    if terms_missing := saved.get("terms_missing"):
        advice += "\n\n" + ("Lineup only. " if not saved["prices_missing"] else "")
        advice += "Add " + " and ".join(terms_missing) + " for a transfer comparison."
    elif not saved["prices_missing"] and saved["free_transfers"] == 0:
        advice += "\n\nHold · 0 free transfers."
    if not saved["optimal"]:
        advice += "\n\nThe optimizer reached its limit. This is the best option it found."
    if result["transfers_in"]:
        advice += f"\nSell for £{result['sold_tenths'] / 10:.1f}m · Buy for £{result['bought_tenths'] / 10:.1f}m"
    weeks = saved["horizon_GWs"]
    horizon = f"GW{weeks[0]}–GW{weeks[-1]}" if len(weeks) > 1 else f"GW{weeks[0]}"
    source = "Screenshot squad" if source_GW is None else f"Screenshot GW{source_GW}"
    return (
        f"{source} · Forecast {horizon}\n\n{advice}"
        + ("\n\nCompared holding with up to one free transfer." if saved["compared"] else "")
    )


def read_image(data):
    tessdata = Path(os.environ.get("FPL_TESSDATA_DIR", ROOT / "data/ocr"))
    with TemporaryDirectory() as directory:
        image = Path(directory) / "screenshot"
        image.write_bytes(data)
        return read_screenshot(image, tessdata)


async def screenshot(update, context, *, run_dir):
    message = private_message(update)
    if message is None:
        return
    attachment = message.photo[-1] if message.photo else message.document
    if (attachment.file_size or 0) > MAX_SCREENSHOT_BYTES:
        await message.reply_text("Send a screenshot under 8 MB.")
        return
    try:
        terms = updates(message.caption or "")
        file = await attachment.get_file()
        data = await file.download_as_bytearray()
        if len(data) > MAX_SCREENSHOT_BYTES:
            raise ValueError("Send a screenshot under 8 MB.")
        pitch = await asyncio.to_thread(read_image, data)
        if Counter(position for position, _, _ in pitch.cards) != dict(POSITIONS):
            raise ValueError(SCREENSHOT_HINT)
        market = await asyncio.to_thread(run_helper, "scripts.telegram_screenshot", "roster", str(run_dir))
        players = match_card_slots(pitch.cards, market["players"], allow_truncated=pitch.source_GW is not None)
        if not any(row["fpl_player_id"] is not None for row in players):
            raise ValueError(f"I couldn't match any player names. {SCREENSHOT_HINT}")
    except ValueError as error:
        await message.reply_text(str(error))
        return
    except (ImportError, RuntimeError, NameError, OSError, subprocess.SubprocessError, TelegramError) as error:
        LOGGER.error("Screenshot processing unavailable (%s)", type(error).__name__)
        await message.reply_text(f"I couldn't read that image. {SCREENSHOT_HINT}")
        return
    draft = {
        "players": players, "view": pitch.view, "source_GW": pitch.source_GW, "target_GW": market["target_GW"],
        "bank_tenths": pitch.bank_tenths, "free_transfers": pitch.free_transfers, **terms, "confirmed": False,
        "roster": market["players"], "draft_id": token_hex(8), "revision": 0,
        "owner_id": update.effective_user.id, "chat_id": update.effective_chat.id,
    }
    context.user_data[DRAFT] = draft
    await reply_screenshot_preview(message, draft)


def own_screenshot_draft(update, context):
    draft = context.user_data.get(DRAFT)
    if (draft and draft["owner_id"] == update.effective_user.id
            and draft["chat_id"] == update.effective_chat.id):
        return draft
    return None


def close_screenshot_editor(draft):
    draft.pop("edit_slot", None)
    draft.pop("edit_candidates", None)


def invalidate_screenshot(draft):
    close_screenshot_editor(draft)
    draft["revision"] += 1
    draft["confirmed"] = False


async def show_screenshot_slots(message, draft):
    close_screenshot_editor(draft)
    draft["revision"] += 1
    buttons = []
    slots = sorted(enumerate(draft["players"]), key=lambda item: item[1]["fpl_player_id"] is not None)
    for index, row in slots:
        label = f"{index + 1}. {row['position']} · {screenshot_player_label(row)}"
        buttons.append([screenshot_button(draft, label, f"slot:{index}")])
    buttons.append([screenshot_button(draft, "Cancel", "cancel")])
    await message.reply_text("Choose a slot to edit.", reply_markup=InlineKeyboardMarkup(buttons))


async def search_screenshot_players(message, draft, text):
    query = name_key(text)
    if not query:
        await message.reply_text("Type a player name or prefix.")
        return
    slot = draft["edit_slot"]
    current = draft["players"][slot]
    selected = {row["fpl_player_id"] for index, row in enumerate(draft["players"]) if index != slot}
    candidates = []
    for row in draft["roster"]:
        if row["position"] != current["position"] or row["fpl_player_id"] in selected:
            continue
        full_name = row.get("name") or ""
        names = [row["web_name"], full_name, *full_name.split()]
        keys = [name_key(name) for name in names]
        if any(key.startswith(query) for key in keys):
            candidates.append((query in keys, row))
    candidates.sort(key=lambda item: (
        not item[0], name_key(item[1]["web_name"]), item[1]["fpl_player_id"],
    ))
    draft["revision"] += 1
    draft["edit_candidates"] = {row["fpl_player_id"]: row for _, row in candidates[:8]}
    buttons = []
    for player_id, row in draft["edit_candidates"].items():
        parts = [row.get("name") or row["web_name"], row.get("team"), f"#{player_id}"]
        label = " · ".join(part[:40] for part in parts if part)
        buttons.append([screenshot_button(draft, label, f"pick:{player_id}")])
    buttons.append([screenshot_button(draft, "Cancel", "cancel")])
    if not candidates:
        prompt = f"No available {current['position']} matches. Try another name."
    elif len(candidates) > 8:
        prompt = "Choose a player below or type more of the name to narrow the results."
    else:
        prompt = "Choose the correct player."
    await message.reply_text(prompt, reply_markup=InlineKeyboardMarkup(buttons))


async def confirm_screenshot(message, draft, *, run_dir):
    players = draft["players"]
    try:
        if any(row["fpl_player_id"] is None for row in players):
            raise ValueError("Choose a player for each unresolved slot before confirming.")
        validate_squad(players)
        roster = {row["fpl_player_id"]: row for row in draft["roster"]}
        if any(roster.get(row["fpl_player_id"], {}).get("position") != row["position"] for row in players):
            raise ValueError("Use Edit player to correct any players outside their listed positions.")
        clubs = Counter(roster[row["fpl_player_id"]].get("fpl_team_id") for row in players)
        if any(count > 3 for club, count in clubs.items() if club is not None):
            raise ValueError("An FPL squad can have up to three players from each club. Use Edit player to correct the squad.")
    except ValueError as error:
        await message.reply_text(str(error))
        return
    close_screenshot_editor(draft)
    draft["revision"] += 1
    draft["confirmed"] = True
    payload = {
        key: draft[key] for key in ("target_GW", "bank_tenths", "free_transfers")
    }
    payload["players"] = [
        {key: row[key] for key in ("position", "fpl_player_id", "web_name", "selling_price")}
        for row in players
    ]
    try:
        saved = await asyncio.to_thread(run_helper, "scripts.telegram_screenshot", "advice", str(run_dir),
                                        payload=payload)
        text = screenshot_advice_text(saved, source_GW=draft.get("source_GW"))
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as error:
        LOGGER.error("Screenshot advice unavailable (%s)", type(error).__name__)
        text = "Advice is temporarily unavailable for this screenshot squad. Send /confirm to retry."
    await message.reply_text(
        text,
        reply_markup=InlineKeyboardMarkup([[screenshot_button(draft, "Edit player", "edit")]]),
    )


async def screenshot_callback(update, context, *, run_dir):
    query = update.callback_query
    chat = update.effective_chat
    if query is None:
        return
    message = query.message
    if not (chat and chat.type == ChatType.PRIVATE and update.effective_user
            and message and hasattr(message, "reply_text")):
        await query.answer()
        return
    draft = own_screenshot_draft(update, context)
    prefix = f"ss:{draft['draft_id']}:{draft['revision']}:" if draft else None
    if prefix is None or not isinstance(query.data, str) or not query.data.startswith(prefix):
        await query.answer("That preview has expired. Use /edit or upload the screenshot again.")
        return
    await query.answer()
    action = query.data[len(prefix):]
    if action == "edit":
        await show_screenshot_slots(message, draft)
    elif action == "cancel":
        close_screenshot_editor(draft)
        draft["revision"] += 1
        await reply_screenshot_preview(message, draft)
    elif action == "confirm":
        await confirm_screenshot(message, draft, run_dir=run_dir)
    elif match := re.fullmatch(r"slot:([0-9]{1,2})", action):
        index = int(match[1])
        if index < len(draft["players"]):
            row = draft["players"][index]
            draft["revision"] += 1
            draft["edit_slot"] = index
            draft.pop("edit_candidates", None)
            await message.reply_text(
                f"Type a name or prefix for slot {index + 1} ({row['position']} · {screenshot_player_label(row)}).",
                reply_markup=InlineKeyboardMarkup([[screenshot_button(draft, "Cancel", "cancel")]]),
            )
    elif match := re.fullmatch(r"pick:([0-9]+)", action):
        player_id = int(match[1])
        candidate = draft.get("edit_candidates", {}).get(player_id)
        if candidate is not None:
            index = draft["edit_slot"]
            if draft["players"][index]["fpl_player_id"] != player_id:
                draft["players"][index] = {**candidate, "selling_price": None}
                invalidate_screenshot(draft)
            else:
                close_screenshot_editor(draft)
                draft["revision"] += 1
            await reply_screenshot_preview(message, draft)


async def revise_screenshot(update, context, *, run_dir, field=None):
    message = private_message(update)
    if message is None:
        return
    draft = own_screenshot_draft(update, context)
    if draft is None:
        if field:
            await message.reply_text("Send your FPL pitch screenshot first.")
        return
    if field == "confirm":
        await confirm_screenshot(message, draft, run_dir=run_dir)
        return
    if field == "edit":
        await show_screenshot_slots(message, draft)
        return
    try:
        if field == "sell":
            name, _, price = " ".join(context.args).rpartition(" ")
            matches = [
                row for row in draft["players"]
                if row["fpl_player_id"] is not None and name_key(row["web_name"]) == name_key(name)
            ]
            if len(matches) != 1 or not price:
                raise ValueError("Use /sell Player 5.5 with the name in the screenshot preview.")
            value = tenths(price)
            if value <= 0:
                raise ValueError("Enter a positive selling price.")
            matches[0]["selling_price"] = value
        else:
            value = " ".join(context.args) if field else message.text or ""
            if field == "budget":
                draft["bank_tenths"] = tenths(value)
            elif field == "free_transfers":
                if not re.fullmatch("[0-5]", value):
                    raise ValueError("Enter between 0 and 5 free transfers.")
                draft["free_transfers"] = int(value)
            else:
                new_terms = updates(value)
                if not new_terms:
                    if "edit_slot" in draft:
                        await search_screenshot_players(message, draft, value)
                    return
                draft.update(new_terms)
    except ValueError as error:
        await message.reply_text(str(error))
        return
    invalidate_screenshot(draft)
    await reply_screenshot_preview(message, draft)


async def report_connection(application: Application, *, config: BotConfig) -> None:
    commands = [
        BotCommand("start", "Help and screenshot instructions"),
        BotCommand("player", "Find a player and see their FPL stats"),
        BotCommand("rank", "Rank players by season, gameweek or expected points"),
        BotCommand("fixtures", "See a club's next three gameweeks"),
        BotCommand("table", "See the Premier League standings"),
        BotCommand("edit", "Edit a player in your screenshot draft"),
        BotCommand("confirm", "Confirm your squad and get advice"),
        BotCommand("budget", "Set your available bank in millions"),
        BotCommand("free_transfers", "Set your number of free transfers"),
        BotCommand("sell", "Correct a player's selling price"),
    ]
    if config.manager_season is not None:
        commands += [
            BotCommand("squad", "View your linked squad"),
            BotCommand("transfer", "View transfer advice for your linked squad"),
        ]
    owner_commands = [*commands, BotCommand("recommendation", "View the saved forecast recommendation")]
    for menu, scope in (
        (commands, BotCommandScopeAllPrivateChats()),
        (owner_commands, BotCommandScopeChat(config.allowed_user_id)),
    ):
        try:
            if not await application.bot.set_my_commands(menu, scope=scope):
                LOGGER.warning("Telegram did not update the %s command menu", scope.type)
        except TelegramError as error:
            LOGGER.warning("Telegram command menu update failed (%s)", type(error).__name__)
    print(f"Connected to Telegram as @{application.bot.username}. Starting polling.", file=sys.stderr, flush=True)


def build_application(config: BotConfig) -> Application:
    # Railway replaces the polling process when it switches to a new verified run.
    @lru_cache(maxsize=1)
    def load_stats() -> dict:
        return run_helper("scripts.telegram_stats", str(config.run_dir))

    def load_fixtures() -> dict:
        return run_helper("scripts.telegram_fixtures", str(config.run_dir))

    standings = None
    standings_expire_at = 0.0

    def load_table() -> dict:
        nonlocal standings, standings_expire_at
        if standings is None or monotonic() >= standings_expire_at:
            manifest = json.loads((config.run_dir / "run_manifest.json").read_text(encoding="utf-8"))
            season = manifest["configuration"]["season"]
            if not isinstance(season, str) or not re.fullmatch(r"[0-9]{4}_[0-9]{4}", season):
                raise ValueError("The forecast run has an invalid season")
            standings = run_helper("scripts.telegram_table", season[:4])
            standings_expire_at = monotonic() + TABLE_CACHE_SECONDS
        return standings

    application = Application.builder().token(config.token).post_init(
        partial(report_connection, config=config)
    ).build()
    start_handler = partial(start, allowed_user_id=config.allowed_user_id)
    application.add_handler(CommandHandler("start", start_handler))
    application.add_handler(CommandHandler("player", partial(player, load_stats=load_stats)))
    application.add_handler(CommandHandler("rank", partial(rank, load_stats=load_stats)))
    application.add_handler(CommandHandler("fixtures", partial(fixtures, load_fixtures=load_fixtures)))
    application.add_handler(CommandHandler("table", partial(table, load_table=load_table)))
    recommendation_handler = partial(
        recommendation, allowed_user_id=config.allowed_user_id, run_dir=config.run_dir,
    )
    application.add_handler(CommandHandler("recommendation", recommendation_handler))
    if config.manager_season is not None:
        transfer = partial(transfer_reply, advice_dir=config.advice_dir)
        for command, formatter in (("squad", format_squad), ("transfer", transfer)):
            callback = partial(personalized, season=config.manager_season, formatter=formatter)
            application.add_handler(CommandHandler(command, callback))
    application.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE,
                                           partial(screenshot, run_dir=config.run_dir)))
    for command in ("confirm", "edit", "budget", "free_transfers", "sell"):
        application.add_handler(CommandHandler(command, partial(revise_screenshot, run_dir=config.run_dir,
                                                                 field=command)))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND,
                                           partial(revise_screenshot, run_dir=config.run_dir)))
    application.add_handler(CallbackQueryHandler(partial(screenshot_callback, run_dir=config.run_dir),
                                                 pattern=r"^ss:"))
    return application


def main() -> None:
    try:
        config = BotConfig.from_environment()
    except ValueError as error:
        raise SystemExit(str(error)) from None

    try:
        print("Starting the FPL bot. Contacting Telegram…", file=sys.stderr, flush=True)
        build_application(config).run_polling(allowed_updates=[Update.MESSAGE, Update.CALLBACK_QUERY])
    except InvalidToken:
        raise SystemExit("Telegram rejected TELEGRAM_BOT_TOKEN. Check the token from BotFather.") from None


if __name__ == "__main__":
    main()
