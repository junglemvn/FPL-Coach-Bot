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
from telegram.ext import (
    Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, TypeHandler, filters,
)

from src.telegram_activity import record_activity
from src.telegram_advice import latest_advice
from src.telegram_fixtures import fixtures
from src.telegram_prompts import ask_for_value, consume_value_reply
from src.telegram_saved_squad import (
    SavedSquadUnavailable, delete_squad, load_squad, restore_saved_players, save_squad, saved_player_ids,
)
from src.telegram_screenshot import (
    POSITIONS, SCREENSHOT_HINT, match_card_slots, name_key, read_screenshot, tenths, updates, validate_squad,
)
from src.telegram_squad_entry import (
    blank_players, candidate_players, parse_price, parse_transfer_terms, price_counts, unresolved_slots,
)
from src.telegram_stats import player, rank
from src.telegram_table import table


ROOT = Path(__file__).resolve().parent
LOGGER = logging.getLogger(__name__)
MAX_SCREENSHOT_BYTES = 8 * 1024 * 1024
TABLE_CACHE_SECONDS = 60
DRAFT = "screenshot_squad"
SAVED_MENU = "saved_squad_menu"
SAVED_BUTTON_SECONDS = 15 * 60
SAVED_RETRY = "Saved squads are temporarily unavailable. Try again in a moment."
SCREENSHOT_EXAMPLE = "budget: 1m; free transfers: 2"
FINANCIAL_COMMANDS = ("budget", "free_transfers", "sell")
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
    activity_database_url: str | None = field(default=None, repr=False)

    saved_squad_database_url: str | None = field(default=None, repr=False)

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
        activity_database_url = os.environ.get("FPL_TELEGRAM_ACTIVITY_DATABASE_URL", "").strip() or None
        saved_squad_database_url = os.environ.get("FPL_TELEGRAM_SQUAD_DATABASE_URL", "").strip() or None
        return cls(token=token, allowed_user_id=allowed_user_id, run_dir=run_dir,
                   manager_season=manager_season, advice_dir=advice_dir, activity_database_url=activity_database_url,
                   saved_squad_database_url=saved_squad_database_url)


def is_allowed(update: Update, allowed_user_id: int) -> bool:
    chat = update.effective_chat
    user = update.effective_user
    return (
        chat is not None
        and chat.type == ChatType.PRIVATE
        and user is not None
        and user.id == allowed_user_id
    )


async def track_activity(update: Update, _context: ContextTypes.DEFAULT_TYPE, *, database_url: str) -> None:
    if update.message is None and update.callback_query is None:
        return
    chat = update.effective_chat
    user = update.effective_user
    if chat is not None and chat.type == ChatType.PRIVATE and user is not None and not user.is_bot:
        await record_activity(database_url, user.id)


async def start(
    update: Update, _context: ContextTypes.DEFAULT_TYPE, *, allowed_user_id: int, saved_squads_enabled: bool = False
) -> None:
    message = private_message(update)
    if message is None:
        return
    text = (
        "Your squad\n"
        f"{SCREENSHOT_HINT}\n"
        "Or use /select to enter your squad manually.\n"
        "Review the squad and tap Get lineup advice when all 15 players are correct.\n"
        f"If the screenshot omits your bank or free transfers, add a caption like {SCREENSHOT_EXAMPLE}.\n\n"
        "Players and fixtures\n"
        "Tap /player or /fixtures and reply to the prompt, or type /player Salah or /fixtures ARS in one message.\n"
        "Use /rank for points leaders or /table for the Premier League standings."
    )
    if saved_squads_enabled:
        text += "\n\nUse /saved to load or delete your saved squad. You can save your current squad after getting advice."
    if is_allowed(update, allowed_user_id):
        text += "\n\nUse /recommendation to see the verified saved FPL run."
    await message.reply_text(text)


def run_helper(module: str, *args: str, payload=None):
    environment = os.environ.copy()
    environment.pop("TELEGRAM_BOT_TOKEN", None)
    environment.pop("FPL_TELEGRAM_ACTIVITY_DATABASE_URL", None)
    environment.pop("FPL_TELEGRAM_SQUAD_DATABASE_URL", None)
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
    positions = {player["fpl_player_id"]: player["position"] for player in result["squad"]}
    starting = {position: [] for position, _ in POSITIONS}
    for player_id in result["starting_XI"]:
        player_name = name(player_id)
        if player_id == result["captain"]:
            player_name += " (C)"
        elif player_id == result["vice"]:
            player_name += " (VC)"
        starting[positions[player_id]].append(player_name)

    bench_order = sorted(result["bench"], key=lambda player_id: positions[player_id] != "GK")
    bench = ", ".join(f"{name(player_id)} ({positions[player_id]})" for player_id in bench_order)
    lines = [
        f"GW{result['target_GW']} · {status}",
        f"History through GW{result['history_through_GW']}",
        "",
        "Starting XI",
        *(f"{position}: {', '.join(players)}" for position, players in starting.items()),
        "",
        f"Bench: {bench}",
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


def screenshot_player_label(row, *, manual=False):
    if row["fpl_player_id"] is None:
        label = " ".join(row.get("ocr_label", "").split())[:40]
        return "Empty" if manual else f"Unresolved ({label or 'blank'})"
    return row["web_name"][:40]


def screenshot_preview(draft, *, show_finances=True, show_finance_hint=True):
    players = draft["players"]
    source = draft.get("source_GW")
    view = draft.get("view")
    is_points = view == "iphone_points"
    forecast = f"Forecast GW{draft['target_GW']}"

    def labels(rows):
        parts = []
        for row in rows:
            label = screenshot_player_label(row, manual=view == "manual")
            if row["selling_price"] is not None:
                label += f" (£{row['selling_price'] / 10:.1f}m)"
            parts.append(label)
        return ", ".join(parts)

    heading = squad_source(view, source)
    lines = [f"{heading} · {forecast}", f"{15 - len(unresolved_slots(players))}/15 players selected"]
    if is_points:
        lines.extend(["Screenshot starters: " + labels(players[:11]),
                      "Screenshot bench: " + labels(players[11:])])
    else:
        for pos, _ in POSITIONS:
            lines.append(f"{pos}: " + labels(row for row in players if row["position"] == pos))
    if show_finances:
        lines.extend(["", transfer_details_summary(draft)])
        if show_finance_hint and not transfer_details_complete(draft):
            lines.append("Add transfer details to compare a transfer.")
    return "\n".join(lines)


def squad_source(view, source_GW):
    if view == "manual":
        return "Manual squad"
    if view == "saved":
        return "Saved squad"
    return "Screenshot squad" if source_GW is None else f"Screenshot GW{source_GW}"


def transfer_details_summary(draft):
    bank, free = draft.get("bank_tenths"), draft.get("free_transfers")
    priced, _ = price_counts(draft["players"])
    bank_label = "unknown" if bank is None else f"£{bank / 10:.1f}m"
    free_label = "unknown" if free is None else free
    return f"Bank: {bank_label} · Free transfers: {free_label} · Selling prices: {priced}/15"


def transfer_details_complete(draft):
    priced, _ = price_counts(draft["players"])
    return priced == 15 and draft.get("bank_tenths") is not None and draft.get("free_transfers") is not None


def screenshot_button(draft, label, action):
    return InlineKeyboardButton(label, callback_data=f"ss:{draft['draft_id']}:{draft['revision']}:{action}")


def screenshot_preview_buttons(draft, *, allow_restart=False):
    pending = unresolved_slots(draft["players"])
    if pending:
        label = "Choose next player" if draft.get("view") == "manual" else (
            f"Fix {len(pending)} {'player' if len(pending) == 1 else 'players'}"
        )
        primary = screenshot_button(draft, label, "fix")
    else:
        primary = screenshot_button(draft, "Get lineup advice", "confirm")
    buttons = [
        [primary],
        [screenshot_button(draft, "Edit player", "edit"),
         screenshot_button(draft, "Transfer details", "finance")],
    ]
    if allow_restart:
        buttons.append([screenshot_button(draft, "Start new squad", "restart")])
    return buttons


async def reply_screenshot_preview(message, draft, *, allow_restart=False):
    buttons = screenshot_preview_buttons(draft, allow_restart=allow_restart)
    await message.reply_text(screenshot_preview(draft), reply_markup=InlineKeyboardMarkup(buttons))


def next_missing_price(draft):
    return next(
        (index for index, row in enumerate(draft["players"])
         if row["fpl_player_id"] is not None and row["selling_price"] is None),
        None,
    )


async def show_transfer_details(message, draft):
    close_screenshot_editor(draft)
    draft["revision"] += 1
    buttons = [[screenshot_button(draft, "Set bank / free transfers", "terms")]]
    if next_missing_price(draft) is not None:
        buttons.append([screenshot_button(draft, "Add next missing price", "next_price")])
    for index, row in enumerate(draft["players"]):
        if row["fpl_player_id"] is None:
            continue
        price = row["selling_price"]
        label = "add selling price" if price is None else f"£{price / 10:.1f}m"
        buttons.append([screenshot_button(draft, f"{screenshot_player_label(row)} · {label}", f"price:{index}")])
    buttons.append([screenshot_button(draft, "Back to squad", "cancel")])
    await message.reply_text(
        f"Transfer details\n{transfer_details_summary(draft)}\n"
        "Tap a player to enter their FPL selling price.",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


def screenshot_advice_text(saved, *, source_GW=None, view=None):
    result = saved["recommendation"]
    advice = format_recommendation(saved, include_transfer_advice=saved["compared"])
    if len(saved["prices_missing"]) == 15:
        advice += "\n\nLineup only. Add all 15 selling prices in Transfer details for transfer advice."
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
    source = squad_source(view, source_GW)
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
        await message.reply_text("Send a screenshot under 8 MB or enter your squad with /select.")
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
        await message.reply_text(f"{error} You can enter your squad with /select.")
        return
    except (ImportError, RuntimeError, NameError, OSError, subprocess.SubprocessError, TelegramError) as error:
        LOGGER.error("Screenshot processing unavailable (%s)", type(error).__name__)
        await message.reply_text(f"I couldn't read that image. {SCREENSHOT_HINT} Or use /select.")
        return
    draft = make_squad_draft(update, market, players, view=pitch.view, source_GW=pitch.source_GW)
    draft.update({"bank_tenths": pitch.bank_tenths, "free_transfers": pitch.free_transfers, **terms})
    context.user_data[DRAFT] = draft
    await reply_screenshot_preview(message, draft)


def make_squad_draft(update, market, players, *, view, source_GW=None):
    return {
        "players": players, "view": view, "source_GW": source_GW, "target_GW": market["target_GW"],
        "bank_tenths": None, "free_transfers": None, "confirmed": False,
        "roster": market["players"], "season": market.get("season"), "draft_id": token_hex(8), "revision": 0,
        "owner_id": update.effective_user.id, "chat_id": update.effective_chat.id,
    }


async def select_squad(update, context, *, run_dir):
    message = private_message(update)
    if message is None:
        return
    draft = own_screenshot_draft(update, context)
    resuming = draft is not None
    if draft is None:
        try:
            market = await asyncio.to_thread(run_helper, "scripts.telegram_screenshot", "roster", str(run_dir))
        except (OSError, subprocess.SubprocessError, ValueError) as error:
            LOGGER.error("Squad roster unavailable (%s)", type(error).__name__)
            await message.reply_text("Player selection is temporarily unavailable. Try /select again in a moment.")
            return
        draft = make_squad_draft(update, market, blank_players(), view="manual")
        context.user_data[DRAFT] = draft
    else:
        close_screenshot_editor(draft)
        draft["revision"] += 1
    await reply_screenshot_preview(message, draft, allow_restart=resuming)


def own_screenshot_draft(update, context):
    draft = context.user_data.get(DRAFT)
    if (draft and draft["owner_id"] == update.effective_user.id
            and draft["chat_id"] == update.effective_chat.id):
        return draft
    return None


def valid_saved_season(season):
    match = re.fullmatch(r"([0-9]{4})_([0-9]{4})", season) if isinstance(season, str) else None
    return bool(match and 0 < int(match[1]) == int(match[2]) - 1)


async def current_saved_market(run_dir):
    market = await asyncio.to_thread(run_helper, "scripts.telegram_screenshot", "roster", str(run_dir))
    if not valid_saved_season(market["season"]):
        raise ValueError("The forecast run has an invalid season")
    return market


def saved_menu_button(menu, label, action):
    return InlineKeyboardButton(label, callback_data=f"saved:{menu['token']}:{action}")


def draft_identity(draft):
    return (draft["draft_id"], draft["revision"]) if draft else None


def saved_working_draft(update, market, player_ids):
    players = restore_saved_players(player_ids, market["players"])
    market = {**market, "players": [row for row in market["players"] if row.get("removed") is not True]}
    return make_squad_draft(update, market, players, view="saved")


def matches_saved_draft(draft, saved_draft):
    if (draft["season"] != saved_draft["season"] or draft["target_GW"] != saved_draft["target_GW"]
            or unresolved_slots(saved_draft["players"])):
        return False
    players = draft["players"]
    verified_positions = {row["fpl_player_id"]: row["position"] for row in saved_draft["players"]}
    return len(players) == 15 and {row["fpl_player_id"]: row["position"] for row in players} == verified_positions


def saved_card_display(draft, menu):
    text = screenshot_preview(draft, show_finance_hint=False)
    if unresolved_slots(draft["players"]):
        if draft.get("view") == "saved":
            text += "\n\nSome saved players no longer fit the current roster. Choose replacements before getting advice."
    elif not transfer_details_complete(draft):
        text += "\n\nYou can get lineup advice now. Add current transfer details to compare moves."
    buttons = screenshot_preview_buttons(draft)
    buttons.append([saved_menu_button(menu, "Delete saved squad", "delete")])
    return text, InlineKeyboardMarkup(buttons)


async def show_saved_squad(update, context, *, run_dir, database_url):
    message = private_message(update)
    user = update.effective_user
    if message is None or getattr(user, "is_bot", False):
        return
    context.user_data.pop(SAVED_MENU, None)
    try:
        market = await current_saved_market(run_dir)
        player_ids = await load_squad(database_url, user.id, market["season"])
        saved_draft = saved_working_draft(update, market, player_ids) if player_ids is not None else None
    except (SavedSquadUnavailable, OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        await message.reply_text(SAVED_RETRY)
        return
    if saved_draft is None:
        await message.reply_text(
            "You have no saved squad for this season. Send a screenshot or use /select, then get advice and tap Save squad."
        )
        return
    menu = {
        "token": token_hex(8), "expires_at": monotonic() + SAVED_BUTTON_SECONDS,
        "user_id": user.id, "chat_id": update.effective_chat.id, "season": market["season"], "player_ids": player_ids,
    }
    draft = own_screenshot_draft(update, context)
    if draft is not None and not matches_saved_draft(draft, saved_draft):
        menu.update(stage="replace", draft=draft_identity(draft))
        text = screenshot_preview(saved_draft, show_finances=False) + "\n\nReplace your current draft?"
        markup = InlineKeyboardMarkup([[
            saved_menu_button(menu, "Replace draft", "replace"),
            saved_menu_button(menu, "Keep draft", "keep"),
        ]])
    else:
        if draft is None:
            draft = saved_draft
        menu["stage"] = "card"
        text, markup = saved_card_display(draft, menu)
    await message.reply_text(text, reply_markup=markup)
    if draft is saved_draft:
        context.user_data[DRAFT] = draft
    context.user_data[SAVED_MENU] = menu


async def saved_squad_callback(update, context, *, run_dir, database_url):
    query = update.callback_query
    if query is None:
        return
    user = update.effective_user
    chat = update.effective_chat
    message = query.message
    if not (chat and chat.type == ChatType.PRIVATE and user and not getattr(user, "is_bot", False)
            and message and hasattr(message, "reply_text")):
        await query.answer()
        return
    menu = context.user_data.get(SAVED_MENU)
    prefix = f"saved:{menu['token']}:" if menu else None
    if (not prefix or menu["user_id"] != user.id or menu["chat_id"] != chat.id
            or monotonic() >= menu["expires_at"]
            or not isinstance(query.data, str) or not query.data.startswith(prefix)):
        await query.answer("This menu has expired. Use /saved to open it again.")
        return
    action = query.data[len(prefix):]
    allowed_actions = {"replace": {"replace", "keep"}, "card": {"delete"}, "delete": {"delete_confirm", "cancel"}}
    if action not in allowed_actions[menu["stage"]]:
        await query.answer()
        return
    context.user_data.pop(SAVED_MENU, None)
    await query.answer()
    if action == "delete":
        menu.update(token=token_hex(8), stage="delete")
        await query.edit_message_text(
            "Delete your saved squad for this season?",
            reply_markup=InlineKeyboardMarkup([[
                saved_menu_button(menu, "Delete", "delete_confirm"),
                saved_menu_button(menu, "Cancel", "cancel"),
            ]]),
        )
        context.user_data[SAVED_MENU] = menu
        return

    draft = own_screenshot_draft(update, context)
    if action in {"keep", "cancel"}:
        if draft is None:
            await query.edit_message_text(
                "Deletion cancelled." if action == "cancel" else "There is no active draft. Use /saved to open your saved squad."
            )
            return
    else:
        if action == "replace" and menu["draft"] != draft_identity(draft):
            await query.edit_message_text("Your draft changed. Use /saved to start again.")
            return
        try:
            market = await current_saved_market(run_dir)
            if market["season"] != menu["season"]:
                await query.edit_message_text("The forecast season changed. Use /saved to start again.")
                return
            ids = await load_squad(database_url, user.id, menu["season"])
            if ids != menu["player_ids"]:
                await query.edit_message_text("Your saved squad changed. Use /saved to see the current squad.")
                return
            if action == "delete_confirm":
                deleted = await delete_squad(database_url, user.id, menu["season"])
                await query.edit_message_text("Saved squad deleted." if deleted else "You have no saved squad for this season.")
                return
            if menu["draft"] != draft_identity(own_screenshot_draft(update, context)):
                await query.edit_message_text("Your draft changed. Use /saved to start again.")
                return
            draft = saved_working_draft(update, market, ids)
        except (SavedSquadUnavailable, OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
            await query.edit_message_text(SAVED_RETRY)
            return

    menu.update(token=token_hex(8), stage="card")
    text, markup = saved_card_display(draft, menu)
    await query.edit_message_text(text, reply_markup=markup)
    if action == "replace":
        context.user_data[DRAFT] = draft
    context.user_data[SAVED_MENU] = menu


async def save_confirmed_squad(query, message, draft, *, database_url):
    offer = draft.get("save_offer")
    if not offer or offer[0] != draft["revision"] or offer[1] <= monotonic() or not draft["confirmed"]:
        await query.answer("This save button has expired. Use /confirm to get advice again.")
        return
    draft.pop("save_offer", None)
    try:
        await query.answer()
        ids = saved_player_ids(draft["players"])
        await save_squad(database_url, draft["owner_id"], draft["season"], ids)
    except (SavedSquadUnavailable, ValueError, TelegramError):
        if draft["revision"] == offer[0]:
            draft["save_offer"] = offer
        await message.reply_text(f"{SAVED_RETRY} Tap Save squad again to retry.")
        return
    await message.reply_text("Squad saved for this season. Use /saved to load or delete it.")


def close_screenshot_editor(draft):
    draft.pop("edit_slot", None)
    draft.pop("edit_candidates", None)
    draft.pop("fixing", None)
    draft.pop("price_slot", None)
    draft.pop("restart_pending", None)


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
        player = screenshot_player_label(row, manual=draft.get("view") == "manual")
        label = f"{index + 1}. {row['position']} · {player}"
        buttons.append([screenshot_button(draft, label, f"slot:{index}")])
    buttons.append([screenshot_button(draft, "Cancel", "cancel")])
    await message.reply_text("Choose a slot to edit.", reply_markup=InlineKeyboardMarkup(buttons))


async def prompt_screenshot_slot(message, draft, index, *, fixing=False):
    close_screenshot_editor(draft)
    row = draft["players"][index]
    draft["revision"] += 1
    draft["edit_slot"] = index
    draft["fixing"] = fixing
    player = screenshot_player_label(row, manual=draft.get("view") == "manual")
    label = f"{row['position']} · {player}"
    await message.reply_text(
        f"Type a name or prefix for slot {index + 1} ({label}).",
        reply_markup=InlineKeyboardMarkup([[screenshot_button(draft, "Cancel", "cancel")]]),
    )


async def search_screenshot_players(message, draft, text):
    if not name_key(text):
        await message.reply_text("Type a player name or prefix.")
        return
    slot = draft["edit_slot"]
    current = draft["players"][slot]
    candidates = candidate_players(draft["players"], draft["roster"], slot, text)
    draft["revision"] += 1
    draft["edit_candidates"] = {row["fpl_player_id"]: row for row in candidates[:8]}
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


async def confirm_screenshot(message, draft, *, run_dir, record_advice=None, saved_squads_enabled=False):
    players = draft["players"]
    try:
        if unresolved_slots(players):
            raise ValueError("Choose a player for each unresolved slot before getting advice.")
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
    draft.pop("save_offer", None)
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
        view = draft.get("view")
        if view in {"manual", "saved"}:
            text = screenshot_advice_text(saved, view=view)
        else:
            text = screenshot_advice_text(saved, source_GW=draft.get("source_GW"))
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as error:
        LOGGER.error("Screenshot advice unavailable (%s)", type(error).__name__)
        text = "Advice is temporarily unavailable for this squad. Send /confirm to retry."
        advice_available = False
    else:
        advice_available = True
    buttons = [[
        screenshot_button(draft, "Edit player", "edit"),
        screenshot_button(draft, "Transfer details", "finance"),
    ]]
    offer_save = advice_available and saved_squads_enabled and valid_saved_season(draft.get("season"))
    if offer_save:
        buttons.append([screenshot_button(draft, "Save squad", "save")])
    revision = draft["revision"]
    await message.reply_text(text, reply_markup=InlineKeyboardMarkup(buttons))
    if offer_save:
        draft["save_offer"] = (revision, monotonic() + SAVED_BUTTON_SECONDS)
    if advice_available and record_advice is not None and draft.get("view") not in {"manual", "saved"}:
        await record_advice(draft["owner_id"])


async def screenshot_callback(update, context, *, run_dir, record_advice=None, saved_squad_database_url=None):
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
        await query.answer("That preview has expired. Use /select to reopen your squad.")
        return
    action = query.data[len(prefix):]
    if action == "save":
        if saved_squad_database_url and not getattr(update.effective_user, "is_bot", False):
            await save_confirmed_squad(query, message, draft, database_url=saved_squad_database_url)
        else:
            await query.answer()
        return
    await query.answer()
    if action == "edit":
        await show_screenshot_slots(message, draft)
    elif action == "fix":
        if pending := unresolved_slots(draft["players"]):
            await prompt_screenshot_slot(message, draft, pending[0], fixing=True)
    elif action == "restart":
        close_screenshot_editor(draft)
        draft["revision"] += 1
        draft["restart_pending"] = True
        await message.reply_text(
            "Replace this draft with a new manual squad?",
            reply_markup=InlineKeyboardMarkup([[
                screenshot_button(draft, "Replace draft", "restart_confirm"),
                screenshot_button(draft, "Keep draft", "cancel"),
            ]]),
        )
    elif action == "restart_confirm" and draft.get("restart_pending"):
        market = {"target_GW": draft["target_GW"], "players": draft["roster"], "season": draft.get("season")}
        draft = make_squad_draft(update, market, blank_players(), view="manual")
        context.user_data[DRAFT] = draft
        await reply_screenshot_preview(message, draft)
    elif action == "finance":
        await show_transfer_details(message, draft)
    elif action == "terms":
        await prompt_transfer_details(message, context, draft, "transfer_terms")
    elif action == "next_price":
        if (slot := next_missing_price(draft)) is not None:
            await prompt_transfer_details(message, context, draft, "selling_price", slot=slot)
    elif match := re.fullmatch(r"price:([0-9]{1,2})", action):
        slot = int(match[1])
        if slot < len(draft["players"]) and draft["players"][slot]["fpl_player_id"] is not None:
            await prompt_transfer_details(message, context, draft, "selling_price", slot=slot)
    elif action == "cancel":
        close_screenshot_editor(draft)
        draft["revision"] += 1
        await reply_screenshot_preview(message, draft)
    elif action == "confirm":
        recorder = None if getattr(update.effective_user, "is_bot", False) else record_advice
        await confirm_screenshot(
            message, draft, run_dir=run_dir, record_advice=recorder,
            saved_squads_enabled=bool(saved_squad_database_url) and not getattr(update.effective_user, "is_bot", False),
        )
    elif match := re.fullmatch(r"slot:([0-9]{1,2})", action):
        index = int(match[1])
        if index < len(draft["players"]):
            await prompt_screenshot_slot(message, draft, index)
    elif match := re.fullmatch(r"pick:([0-9]+)", action):
        player_id = int(match[1])
        candidate = draft.get("edit_candidates", {}).get(player_id)
        if candidate is not None:
            index = draft["edit_slot"]
            fixing = draft.get("fixing")
            if draft["players"][index]["fpl_player_id"] != player_id:
                draft["players"][index] = {**candidate, "selling_price": None}
                invalidate_screenshot(draft)
            else:
                close_screenshot_editor(draft)
                draft["revision"] += 1
            pending = unresolved_slots(draft["players"])
            if fixing and pending:
                await prompt_screenshot_slot(message, draft, pending[0], fixing=True)
            else:
                await reply_screenshot_preview(message, draft)


async def prompt_transfer_details(message, context, draft, command, *, slot=None, error=None):
    close_screenshot_editor(draft)
    # Keep the finance buttons usable while the reply is pending, including Back to squad.
    details = error
    if slot is not None:
        draft["price_slot"] = slot
        player = screenshot_player_label(draft["players"][slot])
        details = f"Player: {player}" if error is None else f"Player: {player}\n{error}"
    await ask_for_value(
        message, context, command, draft_key=(draft["draft_id"], draft["revision"]), extra_text=details,
    )


async def apply_transfer_details(message, context, draft, command):
    slot = draft.get("price_slot")
    value = message.text or ""
    try:
        if command == "selling_price":
            draft["players"][slot]["selling_price"] = parse_price(value)
        else:
            draft.update(parse_transfer_terms(value))
    except ValueError as error:
        await prompt_transfer_details(message, context, draft, command, slot=slot, error=str(error))
        return
    draft["confirmed"] = False
    await show_transfer_details(message, draft)


async def revise_screenshot(update, context, *, run_dir, field=None, record_advice=None,
                             saved_squad_database_url=None):
    message = private_message(update)
    if message is None:
        return
    draft = own_screenshot_draft(update, context)
    if draft is None:
        if field:
            await message.reply_text("Send your FPL pitch screenshot or use /select first.")
        return
    if field == "confirm":
        recorder = None if getattr(update.effective_user, "is_bot", False) else record_advice
        await confirm_screenshot(
            message, draft, run_dir=run_dir, record_advice=recorder,
            saved_squads_enabled=bool(saved_squad_database_url) and not getattr(update.effective_user, "is_bot", False),
        )
        return
    if field == "edit":
        await show_screenshot_slots(message, draft)
        return
    if field in FINANCIAL_COMMANDS and not any(context.args or []):
        await ask_for_value(message, context, field, draft_key=(draft["draft_id"], draft["revision"]))
        return
    try:
        if field == "sell":
            name, _, price = " ".join(context.args).rpartition(" ")
            matches = [
                row for row in draft["players"]
                if row["fpl_player_id"] is not None and name_key(row["web_name"]) == name_key(name)
            ]
            if len(matches) != 1 or not price:
                raise ValueError("Use /sell Player 5.5 with the name in your squad preview.")
            matches[0]["selling_price"] = parse_price(price)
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


async def handle_text(update, context, *, run_dir, commands):
    message = private_message(update)
    if message is None:
        return
    draft = own_screenshot_draft(update, context)
    draft_key = draft_identity(draft)
    command = consume_value_reply(message, context, draft_key=draft_key)
    if command is None:
        await revise_screenshot(update, context, run_dir=run_dir)
        return
    if not command:
        await message.reply_text("This prompt is no longer active. Open the command again and reply to its latest message.")
        return

    if command in ("transfer_terms", "selling_price"):
        await apply_transfer_details(message, context, draft, command)
        return

    previous_args = context.args
    context.args = (message.text or "").split()
    try:
        if command in commands:
            await commands[command](update, context)
        else:
            await revise_screenshot(update, context, run_dir=run_dir, field=command)
    finally:
        context.args = previous_args


async def report_connection(application: Application, *, config: BotConfig) -> None:
    commands = [
        BotCommand("start", "Help and squad entry instructions"),
        BotCommand("select", "Enter your squad manually or resume your draft"),
        BotCommand("player", "Look up stats by player name or ID"),
        BotCommand("rank", "Rank players by season, gameweek or expected points"),
        BotCommand("fixtures", "Look up a club's next three gameweeks"),
        BotCommand("table", "See the Premier League standings"),
        BotCommand("edit", "Edit a player in your squad draft"),
        BotCommand("confirm", "Confirm your squad and get advice"),
        BotCommand("budget", "Set your available bank in millions"),
        BotCommand("free_transfers", "Set your number of free transfers"),
        BotCommand("sell", "Correct a player's selling price"),
    ]
    if config.saved_squad_database_url:
        commands.append(BotCommand("saved", "Load or delete your saved squad"))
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
    record_advice = None
    if database_url := config.activity_database_url:
        application.add_handler(
            TypeHandler(Update, partial(track_activity, database_url=database_url), block=False), group=-1,
        )

        async def record_advice(user_id: int) -> None:
            application.create_task(record_activity(database_url, user_id, advice_received=True))

    squad_database_url = config.saved_squad_database_url
    start_handler = partial(start, allowed_user_id=config.allowed_user_id, saved_squads_enabled=bool(squad_database_url))
    lookup_commands = {
        "player": partial(player, load_stats=load_stats),
        "fixtures": partial(fixtures, load_fixtures=load_fixtures),
    }
    application.add_handler(CommandHandler("start", start_handler))
    application.add_handler(CommandHandler("select", partial(select_squad, run_dir=config.run_dir)))
    if squad_database_url:
        application.add_handler(CommandHandler(
            "saved", partial(show_saved_squad, run_dir=config.run_dir, database_url=squad_database_url),
        ))
        application.add_handler(CallbackQueryHandler(
            partial(saved_squad_callback, run_dir=config.run_dir, database_url=squad_database_url), pattern=r"^saved:",
        ))
    for command, callback in lookup_commands.items():
        application.add_handler(CommandHandler(command, callback))
    application.add_handler(CommandHandler("rank", partial(rank, load_stats=load_stats)))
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
    for command in ("confirm", "edit", *FINANCIAL_COMMANDS):
        callback = partial(
            revise_screenshot, run_dir=config.run_dir, field=command, record_advice=record_advice,
            saved_squad_database_url=squad_database_url,
        )
        application.add_handler(CommandHandler(command, callback))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND,
                                           partial(handle_text, run_dir=config.run_dir, commands=lookup_commands)))
    application.add_handler(CallbackQueryHandler(
        partial(screenshot_callback, run_dir=config.run_dir, record_advice=record_advice,
                saved_squad_database_url=squad_database_url), pattern=r"^ss:",
    ))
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
