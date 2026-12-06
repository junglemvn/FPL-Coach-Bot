"""Collect single-use replies to Telegram command prompts."""

from time import monotonic

from telegram import ForceReply


_PROMPT_KEY = "telegram_value_prompt"
_PROMPT_LIFETIME = 300
_PROMPTS = {
    "player": ("Enter a player name or FPL player ID.", "Haaland"),
    "fixtures": ("Enter a club name or three-letter code.", "ARS"),
    "budget": ("How much money is in your bank, in millions?", "1.5"),
    "free_transfers": ("How many free transfers do you have? Enter 0 to 5.", "2"),
    "sell": (
        "Which player's selling price should I update? Use the name in your screenshot preview and the price in millions.",
        "Haaland 14.0",
    ),
    "transfer_terms": ("Enter your bank in millions, free transfers, or both.", "bank 1.5; free transfers 2"),
    "selling_price": ("Enter the player's selling price in millions.", "5.5"),
}
_PROMPT_QUESTIONS = {question for question, _ in _PROMPTS.values()}
_REPLY_ONLY = {"transfer_terms", "selling_price"}


async def ask_for_value(message, context, command, *, draft_key=None, extra_text=None):
    question, example = _PROMPTS[command]
    text = f"{question}\nFor example, reply with {example}"
    if command not in _REPLY_ONLY:
        text += f" or type /{command} {example}"
    text += "."
    if extra_text:
        text = f"{text}\n{extra_text}"
    prompt = await message.reply_text(text, reply_markup=ForceReply())
    message_id = getattr(prompt, "message_id", None)
    if type(message_id) is int:
        context.user_data[_PROMPT_KEY] = {
            "message_id": message_id,
            "command": command,
            "expires_at": monotonic() + _PROMPT_LIFETIME,
            "draft_key": draft_key,
        }


def consume_value_reply(message, context, *, draft_key=None) -> str | None:
    """Return the command for a live reply or an empty string for an old prompt."""
    reply = getattr(message, "reply_to_message", None)
    message_id = getattr(reply, "message_id", None)
    if type(message_id) is not int:
        return None

    user_data = getattr(context, "user_data", None)
    pending = user_data.get(_PROMPT_KEY) if user_data is not None else None
    if pending and pending["message_id"] == message_id:
        user_data.pop(_PROMPT_KEY)
        if monotonic() >= pending["expires_at"]:
            return ""
        if pending["draft_key"] is not None and pending["draft_key"] != draft_key:
            return ""
        return pending["command"]

    reply_text = getattr(reply, "text", None)
    if isinstance(reply_text, str) and reply_text.partition("\n")[0] in _PROMPT_QUESTIONS:
        author_id = getattr(getattr(reply, "from_user", None), "id", None)
        bot_id = getattr(getattr(context, "bot", None), "id", None)
        if type(bot_id) is int and author_id == bot_id:
            return ""
    return None
