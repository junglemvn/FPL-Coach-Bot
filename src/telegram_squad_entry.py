"""Build and search squad draft slots independently of the Telegram UI."""

import re
from collections import Counter

from .telegram_screenshot import POSITIONS, name_key, tenths


def blank_players():
    """Return 15 independent empty slots in pitch order."""
    return [
        {"position": position, "ocr_label": "", "fpl_player_id": None, "selling_price": None}
        for position, count in POSITIONS
        for _ in range(count)
    ]


def unresolved_slots(players):
    """Return the indices of slots that still need a player."""
    return [index for index, row in enumerate(players) if row["fpl_player_id"] is None]


def price_counts(players):
    """Return the priced and total counts for selected players."""
    selected = [row for row in players if row["fpl_player_id"] is not None]
    return sum(row.get("selling_price") is not None for row in selected), len(selected)


def candidate_players(players, roster, slot, query):
    """Find eligible players by display name, full name, name part, or exact ID."""
    query = query.strip()
    key = name_key(query)
    if not key:
        return []
    numeric = re.fullmatch(r"#?([0-9]+)", query)
    query_id = (numeric[1].lstrip("0") or "0") if numeric else None
    position = players[slot]["position"]
    selected = [
        row
        for index, row in enumerate(players)
        if index != slot and row["fpl_player_id"] is not None
    ]
    selected_ids = {row["fpl_player_id"] for row in selected}
    roster_by_id = {row["fpl_player_id"]: row for row in roster}
    clubs = Counter(
        roster_by_id.get(row["fpl_player_id"], row).get("fpl_team_id")
        for row in selected
    )

    candidates = []
    for row in roster_by_id.values():
        player_id = row["fpl_player_id"]
        club = row.get("fpl_team_id")
        if row["position"] != position or player_id in selected_ids:
            continue
        if club is not None and clubs[club] >= 3:
            continue
        web_key = name_key(row["web_name"])
        full_name = row.get("name") or ""
        aliases = {web_key, name_key(full_name), *(name_key(part) for part in full_name.split())}
        exact = query_id == str(player_id) if numeric else key in aliases
        if exact or (not numeric and any(alias.startswith(key) for alias in aliases)):
            candidates.append((not exact, web_key, player_id, row))
    candidates.sort(key=lambda item: item[:3])
    return [row for _, _, _, row in candidates]


def parse_price(text):
    """Parse a positive selling price in tenths of a million."""
    price = tenths(text)
    if price <= 0:
        raise ValueError("Enter a positive selling price.")
    return price


def parse_transfer_terms(text):
    """Parse one or two labeled fields without applying a partial update."""
    terms = {}
    for part in re.split(r"[;\n]+", text.strip()):
        field = re.fullmatch(r"(bank|free transfers?)\s*[:=]?\s*(.+)", part.strip(), re.I)
        if not field:
            raise ValueError("Use bank 1.5, free transfers 2, or both separated by a semicolon.")
        label, value = field.groups()
        if label.lower() == "bank":
            key, amount = "bank_tenths", tenths(value)
        else:
            if not re.fullmatch(r"[0-5]", value):
                raise ValueError("Enter between 0 and 5 free transfers.")
            key, amount = "free_transfers", int(value)
        if key in terms:
            raise ValueError("Enter each detail once.")
        terms[key] = amount
    return terms
