"""Read FPL pitch screenshots with local Tesseract and resolve their player labels."""

import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal
from functools import partial
from pathlib import Path
from statistics import median
from typing import Literal


POSITIONS = (("GK", 2), ("DEF", 5), ("MID", 5), ("FWD", 3))
PRICE = r"(\d{1,3}(?:\.\d)?)"
BUDGET = re.compile(rf"\b(?:bank|budget)\s*(?:is|[:=])?\s*£?\s*{PRICE}(?:\s*m)?(?!\w|\.\d)", re.I)
BANK_BEFORE = re.compile(rf"(?:£\s*|\b){PRICE}\s*m?\s+(?:(?:left )?in (?:the |my )?)?bank\b", re.I)
TRANSFER_LABEL = r"(?:free[ _-]+transfers?|fts?)"
TRANSFERS = re.compile(rf"\b{TRANSFER_LABEL}\s*(?:is|are|[:=])?\s*(\d+)(?!\w|\.\d)", re.I)
TRANSFERS_BEFORE = re.compile(rf"\b(\d+)\s+{TRANSFER_LABEL}\b", re.I)
OFFICIAL_FPL = "Send a screenshot from official Premier League Fantasy (FPL)."
POINTS_HINT = f"{OFFICIAL_FPL} Include the iPhone Points pitch with the Gameweek heading, 11 starters and 4 bench cards."
TRANSFERS_HINT = f"{OFFICIAL_FPL} Include the iPhone Transfers pitch with the Gameweek heading and all 15 selling prices."
SCREENSHOT_HINT = f"{OFFICIAL_FPL} Use a full Transfers pitch or iPhone Points pitch with all 15 names visible."
GROSS_OCR_LABELS = {"gro", "grob", "grok", "grom"}


@dataclass(frozen=True)
class PitchScreenshot:
    cards: list[tuple[str, str, int | None]]
    source_GW: int | None = None
    view: Literal["desktop_transfers", "iphone_points", "iphone_transfers"] = "desktop_transfers"
    bank_tenths: int | None = None
    free_transfers: int | None = None


def tenths(value):
    if not re.fullmatch(rf"£?\s*{PRICE}\s*m?", value.strip(), re.I):
        raise ValueError("Use a price in millions, such as 5.5.")
    return int(Decimal(re.search(PRICE, value)[0]) * 10)


def updates(text):
    result = {}
    bank = BUDGET.search(text) or BANK_BEFORE.search(text)
    free = TRANSFERS.search(text) or TRANSFERS_BEFORE.search(text)
    if bank:
        result["bank_tenths"] = tenths(bank[1])
    if free:
        result["free_transfers"] = int(free[1])
        if result["free_transfers"] > 5:
            raise ValueError("Enter between 0 and 5 free transfers.")
    return result


def name_key(name):
    value = unicodedata.normalize("NFKD", name.casefold().translate(str.maketrans("ø@", "oo")))
    return "".join(char for char in value if char.isalnum())


def validate_squad(players):
    if len(players) != 15 or len({row["fpl_player_id"] for row in players}) != 15:
        raise ValueError("The screenshot squad must contain 15 distinct players.")
    if Counter(row["position"] for row in players) != dict(POSITIONS):
        raise ValueError("The screenshot squad must contain 2 GK, 5 DEF, 5 MID and 3 FWD.")


def _resolve_cards(cards, roster, *, allow_truncated):
    names = defaultdict(dict)
    for row in roster:
        key = name_key(row["web_name"])
        names[row["position"], key][row["fpl_player_id"]] = row
    for position, label, price in cards:
        key = name_key(label)
        if not key:
            yield None
            continue
        candidates = names.get((position, key), {})
        if allow_truncated and len(key) >= 4 and label.rstrip(" |_'’").endswith(("...", "…")):
            candidates = {
                player_id: player for (pos, name), players in names.items()
                if pos == position and name.startswith(key)
                for player_id, player in players.items()
            }
        elif not candidates and key in GROSS_OCR_LABELS:
            # The short OCR form also has to identify Groß among all same-position prefixes.
            if key != "gro" or not any(
                pos == position and name != "gross" and name.startswith(key) for pos, name in names
            ):
                candidates = names.get((position, "gross"), {})
        if len(candidates) == 1:
            yield {**next(iter(candidates.values())), "selling_price": price}
        else:
            yield None


def _unresolved_slot(position, label):
    return {"position": position, "ocr_label": label, "fpl_player_id": None, "selling_price": None}


def match_card_slots(cards, roster, *, allow_truncated=False):
    """Preserve pitch order and leave unknown or conflicting identities unresolved."""
    cards = list(cards)
    resolved = list(_resolve_cards(cards, roster, allow_truncated=allow_truncated))
    occurrences = Counter(player["fpl_player_id"] for player in resolved if player is not None)
    return [
        player if player is not None and occurrences[player["fpl_player_id"]] == 1
        else _unresolved_slot(position, label)
        for (position, label, _), player in zip(cards, resolved, strict=True)
    ]


def match_cards(cards, roster, *, allow_truncated=False):
    cards = list(cards)
    resolved = _resolve_cards(cards, roster, allow_truncated=allow_truncated)
    picked, issues = [], []
    for (position, label, _), player in zip(cards, resolved, strict=True):
        if player is None:
            issues.append(f"{position} {label or '(blank)'}")
        else:
            picked.append(player)
    if issues or len(picked) != 15:
        detail = ", ".join(issues) or "the number of visible cards"
        raise ValueError(f"I could match {len(picked)} of 15 cards. Check {detail}. {SCREENSHOT_HINT}")
    validate_squad(picked)
    return picked


# Desktop card spacing follows the pitch scale even when the screenshot includes sidebars.
_DESKTOP_STEPS = (1.436, .916, 1.016, 1.224)


def _desktop_pitch(tsv):
    if not tsv:
        raise ValueError(SCREENSHOT_HINT)
    width, height = map(int, tsv.splitlines()[0].split("\t")[8:10])
    prices = sorted(
        (top, x) for label, x, top, _ in _word_boxes(tsv) if re.search(r"£\s*[\dO]", label, re.I)
    )
    rows = []
    for y, x in prices:
        if not rows or y - rows[-1][0][0] > .009 * min(width, height):
            rows.append([])
        rows[-1].append((y, x))

    dense = [row for row in rows if len(row) >= 4]
    layouts = []
    for i, defenders in enumerate(dense):
        for midfielders in dense[i + 1:]:
            defender_y = median(y for y, _ in defenders)
            spacing = median(y for y, _ in midfielders) - defender_y
            if not .14 * min(width, height) < spacing < .35 * min(width, height):
                continue
            for _, x in defenders:
                for slot in range(-2, 3):
                    center = x - slot * _DESKTOP_STEPS[1] * spacing
                    if not 2 * _DESKTOP_STEPS[2] * spacing < center < width - 2 * _DESKTOP_STEPS[2] * spacing:
                        continue
                    strengths = []
                    for row, ratio in zip((defenders, midfielders), _DESKTOP_STEPS[1:3], strict=True):
                        matches = []
                        for offset in range(-2, 3):
                            expected = center + offset * ratio * spacing
                            nearby = [anchor - offset * ratio * spacing for _, anchor in row
                                      if abs(anchor - expected) < .07 * spacing]
                            if nearby:
                                matches.append(min(nearby, key=lambda x: abs(x - center)))
                        strengths.append(matches)
                    if min(map(len, strengths)) >= 4:
                        layouts.append((sum(map(len, strengths)), median(strengths[0] + strengths[1]),
                                        defender_y - spacing, spacing))
    if not layouts:
        raise ValueError(SCREENSHOT_HINT)
    best = max(layouts)
    _, center, top, spacing = best
    if any(score == best[0] and (abs(x - center) > .1 * spacing or abs(y - top) > .1 * spacing)
           for score, x, y, _ in layouts):
        raise ValueError(SCREENSHOT_HINT)
    return width, height, center, top, spacing


def _read_line(api, width, height, x, y, half_width, line_height):
    left, top = max(0, round(x - half_width)), max(0, round(y))
    right = min(width, round(x + half_width))
    bottom = min(height, round(y + line_height))
    if right <= left or bottom <= top:
        return ""
    api.SetRectangle(left, top, right - left, bottom - top)
    return api.GetUTF8Text().strip()


def _desktop_header(tsv, read, api, center, keeper_y, spacing):
    words = [(label, x, y) for label, x, y, _ in _word_boxes(tsv)
             if keeper_y - 2 * spacing < y < keeper_y - .45 * spacing and abs(x - center) < 3 * spacing]
    weeks = {int(value) for label, x, y in words if name_key(label) == "gameweek"
             for value, right, top in words if re.fullmatch(r"[1-9]|[12]\d|3[0-8]", value)
             and abs(y - top) < .03 * spacing and .18 * spacing < right - x < .48 * spacing}
    bank, free = None, None
    for label, x, y in words:
        if name_key(label) == "budget":
            api.SetVariable("tessedit_char_whitelist", "£0123456789.mM")
            prefix = read(x, y - .279 * spacing, .15 * spacing, .126 * spacing)
            suffixes = [read(x + .082 * spacing, y - offset * spacing, .142 * spacing, .132 * spacing)
                        for offset in (.279, .270)]
            api.SetVariable("tessedit_char_whitelist", "")
            left = re.fullmatch(r"£(\d{1,3}\.\d)m?", prefix, re.I)
            right = {match[1] for suffix in suffixes if (match := re.fullmatch(r"(\d{1,3}\.\d)m", suffix, re.I))}
            if left and right == {left[1]}:
                bank = tenths(left[1])
        if name_key(label) == "free" and any(
            name_key(word) == "transfers" and abs(top - y) < .035 * spacing
            and .15 * spacing < right - x < .45 * spacing for word, right, top in words
        ):
            values = [read(x - .065 * spacing, y - d * spacing, .13 * spacing, .14 * spacing)
                      for d in (.29, .27)]
            if values[0] == values[1] and re.fullmatch("[0-5]", values[0]):
                free = int(values[0])
    return next(iter(weeks)) if len(weeks) == 1 else None, bank, free


def _transfers_pitch(api, tsv):
    width, height, center, keeper_y, spacing = _desktop_pitch(tsv)
    read = partial(_read_line, api, width, height)
    branded = all(
        name_key(read(center + side * 1.27 * spacing, keeper_y - .275 * spacing,
                      .54 * spacing, .18 * spacing)).endswith("fantasy")
        for side in (-1, 1)
    )
    if not branded and keeper_y >= .275 * spacing:
        raise ValueError(SCREENSHOT_HINT)

    cards, opponent_labels = [], 0
    for row, ((position, count), ratio) in enumerate(zip(POSITIONS, _DESKTOP_STEPS, strict=True)):
        y = keeper_y + row * spacing
        if y + .68 * spacing > height:
            raise ValueError(f"The pitch cuts off player names. {SCREENSHOT_HINT}")
        for offset in range(count):
            x = center + (offset - (count - 1) / 2) * ratio * spacing
            name = read(x, y + .60 * spacing, .34 * spacing, .12 * spacing)
            if not name or api.MeanTextConf() == 0:
                alternative = read(x, y + .61 * spacing, .29 * spacing, .098 * spacing)
                if alternative and api.MeanTextConf() >= 50:
                    name = alternative
            if not branded:
                opponent = read(x, y + .728 * spacing, .34 * spacing, .12 * spacing)
                opponent_labels += bool(re.fullmatch(r"[A-Z]{3}\s*\([AH]\)", opponent))
            api.SetVariable("tessedit_char_whitelist", "£0123456789.mM")
            price = _read_money(
                (read(x, y + top * spacing, half * spacing, .127 * spacing)
                 for top, half in ((-.025, .215), (-.019, .204))),
                repeated_m=True,
            ) if y >= 0 else None
            api.SetVariable("tessedit_char_whitelist", "")
            cards.append((position, name, price))
    # A crop that cuts off the banner needs the distinct FPL opponent strip pattern as well.
    if not branded and opponent_labels < 12:
        raise ValueError(SCREENSHOT_HINT)
    week, bank, free = _desktop_header(tsv, read, api, center, keeper_y, spacing)
    return PitchScreenshot(cards, source_GW=week, bank_tenths=bank, free_transfers=free)


def _mobile_header(tsv):
    if not tsv:
        return None
    page, *rows = tsv.splitlines()
    width, height = map(int, page.split("\t")[8:10])
    if height <= width:
        return None

    lines = defaultdict(list)
    for row in rows:
        level, page_no, block, para, line, _, left, top, w, h, _, label = row.split("\t", 11)
        if level == "5" and int(top) < .55 * height:
            lines[page_no, block, para, line].append((label, int(left) + int(w) / 2, int(top) + int(h) / 2))
    words = [word for line in lines.values() for word in line]
    tabs = [y for label, x, y in words if label.casefold() == "pitch" and x < .35 * width]
    for y in tabs:
        if any(label.casefold() == "transfers" and .35 * width < x < .65 * width and top < y
               for label, x, top in words):
            view, hint = "iphone_transfers", TRANSFERS_HINT
        elif any(label.casefold() == "points" and x > .65 * width and abs(y - top) < .025 * width
                 for label, x, top in words):
            view, hint = "iphone_points", POINTS_HINT
        else:
            continue
        weeks = [
            int(match[1]) for line in lines.values()
            if max(word[2] for word in line) < y and (
                match := re.search(r"\bGameweek\s+([1-9]|[12]\d|3[0-8])\b",
                                   " ".join(word[0] for word in line), re.I)
            )
        ]
        if len(weeks) != 1:
            raise ValueError(hint)
        return view, weeks[0], width, height, y
    return None


def _read_mobile_line(api, width, height, tab_y, x, offset, half_width=.080, line_height=.033):
    # The iPhone app scales the pitch and bench with the viewport width.
    # Measure from the Pitch control so status bar and title heights can vary.
    return _read_line(api, width, height, x * width, tab_y + offset * width,
                      half_width * width, line_height * width)


def _pitch_centers(count, step=None):
    if step is None:
        step = .194 if count == 5 else .211
    return [.5 + (i - (count - 1) / 2) * step for i in range(count)]


def _word_boxes(tsv):
    for row in tsv.splitlines():
        fields = row.split("\t", 11)
        if fields[0] == "5":
            left, top, width, height = map(int, fields[6:10])
            yield fields[11], left + width / 2, top, height


def _points_cards(api, read, width, height, tab_y):
    bench_xs = [.161, .387, .613, .839]
    bench_positions = {"gkp": "GK", "def": "DEF", "mid": "MID", "fwd": "FWD"}
    for offset in (1.244, 1.262, 1.280, 1.298, 1.316, 1.334, 1.352):
        if name_key(read(bench_xs[0], offset, .068, .034)) != "gkp":
            continue
        bench_heading = next(((top, h) for label, _, top, h in _word_boxes(api.GetTSVText(0))
                              if name_key(label) == "gkp"), None)
        bench = ["GK", *(bench_positions.get(name_key(read(x, offset, .068, .034))) for x in bench_xs[1:])]
        if bench_heading is not None and None not in bench:
            break
    else:
        raise ValueError(POINTS_HINT)

    bench_y, heading_height = bench_heading
    # The narrower cards use smaller labels and a longer pitch. The bench heading identifies that layout.
    compact = heading_height / width < .018
    if bench_y + (.246 if compact else .275) * width > height:
        raise ValueError(POINTS_HINT)
    reserves = Counter(bench)
    formation = [(pos, count - reserves[pos]) for pos, count in POSITIONS]
    _, defenders, midfielders, forwards = (count for _, count in formation)
    if formation[0][1] != 1 or not (3 <= defenders <= 5 and 2 <= midfielders <= 5 and 1 <= forwards <= 3):
        raise ValueError(POINTS_HINT)

    keeper_y = None
    keeper_offsets = (.265, .291) if compact else (.291, .265)
    for alternate, offset in enumerate(keeper_offsets):
        read(.5, offset)
        if alternate and api.MeanTextConf() < 50:
            continue
        keeper_text = [top for label, _, top, h in _word_boxes(api.GetTSVText(0))
                       if h >= .013 * width and sum(c.isalpha() for c in label) >= 2]
        if keeper_text:
            keeper_y = median(keeper_text)
            break
    keeper_name_unreadable = keeper_y is None
    if keeper_name_unreadable:
        # The score strip can locate the keeper card when its name strip is unreadable.
        score_offset = .295 if compact else .320
        for margin in (0, .006):
            read(.5, score_offset + margin, .060, .030)
            scores = [top for label, x, top, h in _word_boxes(api.GetTSVText(0))
                      if re.fullmatch(r"-?\d{1,2}", label) and abs(x / width - .5) < .04
                      and .010 * width < h < .025 * width]
            if len(scores) == 1 and api.MeanTextConf() >= 65:
                keeper_y = scores[0] - (.034 if compact else .039) * width
                break
        if keeper_y is None:
            raise ValueError(POINTS_HINT)
    # The four evenly spaced starter rows run from the keeper toward the bench heading.
    row_step = (bench_y - keeper_y) / ((3.64 if compact else 3.56) * width)
    start_offset = (keeper_y - tab_y) / width - (.004 if compact else .006)
    bench_offset = (bench_y - tab_y) / width + (.188 if compact else .204)
    card_step = .189 if compact else None
    cards = []
    for row, (position, count) in enumerate(formation):
        cards.extend((position, read(x, start_offset + row_step * row, .077, .029 if compact else .031), None)
                     for x in _pitch_centers(count, card_step))
    if keeper_name_unreadable:
        cards[0] = ("GK", "", None)
    cards.extend((position, read(x, bench_offset, .077, .028 if compact else .034), None)
                 for x, position in zip(bench_xs, bench, strict=True))
    return cards


def _price_rows(tsv, width, tab_y):
    anchors = [(center / width, (top - tab_y) / width) for label, center, top, _ in _word_boxes(tsv)
               if re.fullmatch(r"£\d{1,3}(?:[.,]\d)?m[,.]?", label, re.I)]
    defaults = [.135 + .309 * row for row in range(4)]
    measured = {}
    outside_centers = []
    for row, (expected, (_, count)) in enumerate(zip(defaults, POSITIONS, strict=True)):
        nearby = [(x, top) for x, top in anchors if abs(top - expected) < .08]
        if nearby:
            measured[row] = median(top for _, top in nearby)
        if count in (2, 3):
            # The outer price labels identify horizontal card spacing in responsive layouts.
            distances = [abs(x - .5) * 2 / (count - 1) for x, _ in nearby]
            outside_centers.extend(step for step in distances if .17 < step < .24)
    measured_step = median(outside_centers) if outside_centers else None
    if len(measured) < 2:
        return [measured.get(row, offset) for row, offset in enumerate(defaults)], measured_step
    first, last = min(measured), max(measured)
    step = (measured[last] - measured[first]) / (last - first)
    return [measured.get(row, measured[first] + (row - first) * step) for row in range(4)], measured_step


def _read_money(readings, *, allow_zero=False, repeated_m=False):
    amount = None
    for text in readings:
        text = text.lstrip(" '‘’(").rstrip(" ._;")
        pattern = r"£\s*\d{1,3}\.\d\s*m"
        if re.fullmatch(pattern + ("+" if repeated_m else ""), text, re.I):
            value = tenths(text.rstrip("mM"))
            if allow_zero or value > 0:
                if amount is not None:
                    return value if amount == value else None
                amount = value
    return None


def _mobile_transfers(read, width, height, tab_y, week, tsv):
    row_offsets, card_step = _price_rows(tsv, width, tab_y)
    # The compact layout also packs the transfer controls more tightly above the pitch.
    compact = card_step is not None and card_step < .198
    if tab_y + (row_offsets[-1] + .21) * width > height:
        raise ValueError(TRANSFERS_HINT)

    bank, free = None, None
    bank_x, free_x = (.385, .102) if compact else (.432, .115)
    label_y, transfers_y = (-.132, -.100) if compact else (-.147, -.110)
    bank_boxes = ((.385, -.194, .052, .032), (.385, -.190, .052, .032)) if compact else (
        (.432, -.217, .054, .033), (.423, -.211, .045, .031), (.422, -.214, .045, .032),
        (.428, -.217, .054, .033), (.432, -.213, .050, .045),
    )
    free_boxes = ((-.193, .035, .033), (-.200, .048, .040)) if compact else (
        (-.219, .048, .040), (-.215, .035, .050),
    )
    if name_key(read(bank_x, label_y, .066)) == "budget":
        for label, center, top, _ in _word_boxes(tsv):
            x, y = center / width, (top - tab_y) / width
            if name_key(label) == "budget" and abs(x - bank_x) < .035 and abs(y - label_y) < .03:
                # Center extra reads on the detected Budget label to avoid the colored box edges.
                bank_boxes += ((x, y - .072, .042, .033), (x, y - .075, .045, .030))
                break
        bank = _read_money(
            (read(x, y, half, h) for x, y, half, h in bank_boxes), allow_zero=True,
        )
    if (name_key(read(free_x, label_y, .070)), name_key(read(free_x, transfers_y, .070))) == ("free", "transfers"):
        values = [read(free_x, y, half, h) for y, half, h in free_boxes]
        if values[0] == values[1] and re.fullmatch("[0-5]", values[0]):
            free = int(values[0])

    cards = []
    for price_offset, (position, count) in zip(row_offsets, POSITIONS, strict=True):
        for x in _pitch_centers(count, card_step if compact else None):
            name_offset = price_offset + (.133 if compact else .145)
            name = read(x, name_offset, .077, .028 if compact else .031)
            # A rounded label edge can look like a stray lowercase letter in the wider crop.
            if stray := re.fullmatch(r"[a-z]\s+(\S.*)", name):
                inner = [read(x, name_offset + top, half, h) for top, half, h in (
                    (.006, .072, .024), (.009, .075, .022),
                )]
                if name_key(inner[0]) == name_key(inner[1]) == name_key(stray[1]):
                    name = inner[0]
            # Cross-check slightly different crop edges before treating an OCR price as usable.
            price = _read_money(read(x, price_offset + y, half, h) for y, half, h in (
                (-.006, .044, .028), (-.008, .043, .030), (-.002, .045, .027),
            ))
            cards.append((position, name, price))
    return PitchScreenshot(cards, source_GW=week, view="iphone_transfers", bank_tenths=bank, free_transfers=free)


def _mobile_wordmarks(tsv, width, tab_y, read):
    words = [center / width for label, center, top, _ in _word_boxes(tsv)
             if name_key(label) == "fantasy" and .06 < (top - tab_y) / width < .14]
    for x in (.25, .755):
        if any(abs(center - x) < .10 for center in words):
            continue
        if not any(name_key(read(x, y, half, h)).endswith("fantasy")
                   for y, half, h in ((.084, .083, .047), (.084, .100, .065), (.069, .095, .066))):
            return False
    return True


def read_screenshot(image: Path, tessdata: Path):
    from tesserocr import PSM, PyTessBaseAPI

    with PyTessBaseAPI(path=str(tessdata), lang="eng", psm=PSM.SPARSE_TEXT) as api:
        api.SetImageFile(str(image.resolve()))
        tsv = api.GetTSVText(0)
        api.SetPageSegMode(PSM.SINGLE_LINE)
        header = _mobile_header(tsv)
        if header is not None:
            view, week, width, height, tab_y = header
            read = partial(_read_mobile_line, api, width, height, tab_y)
            # The official FPL pitch has two Fantasy wordmarks below the Pitch control.
            if not _mobile_wordmarks(tsv, width, tab_y, read):
                raise ValueError(SCREENSHOT_HINT)
            if view == "iphone_transfers":
                return _mobile_transfers(read, width, height, tab_y, week, tsv)
            return PitchScreenshot(_points_cards(api, read, width, height, tab_y), source_GW=week, view="iphone_points")
        return _transfers_pitch(api, tsv)
