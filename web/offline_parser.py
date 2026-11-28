"""Offline rule-based inventory parser (fallback when GEMINI_API_KEY is not set)."""

from __future__ import annotations

import re
from typing import Any

from brain_gemini import (
    ActionType,
    ColumnMapping,
    ColumnMappingOutcome,
    Entry,
    ResolveOutcome,
    UtteranceResult,
)

# English and Hinglish/Hindi number words
NUMBER_WORDS: dict[str, int] = {
    "zero": 0, "shunya": 0, "nil": 0,
    "one": 1, "ek": 1,
    "two": 2, "do": 2,
    "three": 3, "teen": 3,
    "four": 4, "char": 4, "chaar": 4,
    "five": 5, "paanch": 5, "panch": 5,
    "six": 6, "chhe": 6, "che": 6, "chhah": 6,
    "seven": 7, "saat": 7, "sat": 7,
    "eight": 8, "aath": 8, "ath": 8,
    "nine": 9, "nau": 9, "no": 9,
    "ten": 10, "das": 10,
    "eleven": 11, "gyarah": 11, "gyaarah": 11,
    "twelve": 12, "barah": 12, "baarah": 12,
    "thirteen": 13, "terah": 13,
    "fourteen": 14, "chaudah": 14, "chodah": 14,
    "fifteen": 15, "pandrah": 15, "pandra": 15,
    "sixteen": 16, "solah": 16,
    "seventeen": 17, "satrah": 17, "satra": 17,
    "eighteen": 18, "atharah": 18, "athara": 18,
    "nineteen": 19, "unnis": 19, "unnees": 19,
    "twenty": 20, "bees": 20,
    "twentyfive": 25, "pachis": 25, "pachchis": 25,
    "thirty": 30, "tees": 30,
    "forty": 40, "chalis": 40, "chaalis": 40,
    "fifty": 50, "pachas": 50, "pachaas": 50,
    "sixty": 60, "saath": 60,
    "seventy": 70, "sattar": 70,
    "eighty": 80, "assi": 80,
    "ninety": 90, "nabbe": 90,
    "hundred": 100, "sau": 100,
}

EXPIRED_KEYWORDS = ("expired", "expire", "damaged", "damage", "kharab", "kharaab", "waste", "spoiled", "broken")
GOOD_KEYWORDS = ("good", "achhe", "acche", "ok", "okay", "fresh", "sahi")
UNDO_PHRASES = ("undo that", "undo last", "undo", "wapas lo", "hatao", "delete last")
HEDGE_WORDS = ("around", "maybe", "i think", "approx", "approximately", "lagbhag", "shayad")
CHATTER_PHRASES = (
    "chai le aao", "hello", "hi", "hey", "thank you", "thanks", "ok", "okay", "haan",
    "good morning", "good evening", "namaste", "kaise ho", "kya haal",
)

SELF_CORRECTION_RE = re.compile(
    r"\b(\d+|" + "|".join(sorted(NUMBER_WORDS.keys(), key=len, reverse=True)) + r")\s+"
    r"(?:no\s+wait|wait\s+no|nahi\s+nahi|nahi|sorry|actually|i\s+mean)\s+"
    r"(\d+|" + "|".join(sorted(NUMBER_WORDS.keys(), key=len, reverse=True)) + r")\b",
    re.IGNORECASE,
)


def _word_to_int(token: str) -> int | None:
    cleaned = token.strip().lower()
    if cleaned.isdigit():
        return int(cleaned)
    return NUMBER_WORDS.get(cleaned)


def _replace_number_words(text: str) -> str:
    """Replace standalone English/Hinglish number words with digits (careful with 'no')."""
    tokens = re.findall(r"\w+|[^\w\s]|\s+", text)
    out: list[str] = []
    for i, tok in enumerate(tokens):
        low = tok.lower()
        if low == "no":
            # Keep 'no' in 'no wait' as negation, only treat as 9 if followed by unit/expired/etc.
            next_tok = tokens[i + 2].lower() if i + 2 < len(tokens) else ""
            if next_tok in ("wait", "more", "problem", "expired", "damaged"):
                out.append(tok)
                continue
        if low in NUMBER_WORDS and not low.isdigit():
            out.append(str(NUMBER_WORDS[low]))
        else:
            out.append(tok)
    return "".join(out)


def _apply_self_corrections(text: str) -> tuple[str, bool]:
    """Resolve 'X no wait Y' -> 'Y' and report whether a self-correction occurred."""
    corrected = False

    def _repl(match: re.Match[str]) -> str:
        nonlocal corrected
        corrected = True
        return match.group(2)

    new_text = SELF_CORRECTION_RE.sub(_repl, text)
    return new_text, corrected


def _clean_item_name(raw: str) -> str | None:
    """Strip filler words, numbers, and unit connectors to extract the item name."""
    cleaned = re.sub(r"\b(ke|ka|ki|of|the|a|an|are|is|and|aur|but)\b", " ", raw, flags=re.IGNORECASE)
    cleaned = re.sub(r"[,.;:!?]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned if cleaned else None


def _extract_update_entry(text: str, recent_items: list[dict[str, Any]], self_corrected: bool) -> Entry | None:
    """Parse UPDATE_PREVIOUS_ROW commands like 'wait go back to bread packets and make expired 5'."""
    low = text.lower().strip()
    is_update = (
        "go back to" in low
        or low.startswith("update ")
        or low.startswith("change ")
        or ("make " in low and any(k in low for k in EXPIRED_KEYWORDS + GOOD_KEYWORDS))
        or (any(k in low for k in EXPIRED_KEYWORDS + GOOD_KEYWORDS) and "kar do" in low)
    )
    if not is_update:
        return None

    normalized = _replace_number_words(low)
    exp_match = re.search(
        r"(?:" + "|".join(EXPIRED_KEYWORDS) + r")\s*(?:to|as|=|:)?\s*(\d+)|(\d+)\s*(?:" + "|".join(EXPIRED_KEYWORDS) + r")",
        normalized,
    )
    good_match = re.search(
        r"(?:" + "|".join(GOOD_KEYWORDS) + r")\s*(?:to|as|=|:)?\s*(\d+)|(\d+)\s*(?:" + "|".join(GOOD_KEYWORDS) + r")",
        normalized,
    )

    exp_qty = int(exp_match.group(1) or exp_match.group(2)) if exp_match else None
    good_qty = int(good_match.group(1) or good_match.group(2)) if good_match else None

    if exp_qty is None and good_qty is None:
        return None

    target_item: str | None = None
    target_match = re.search(r"(?:go back to|update|change)\s+(.+?)(?:\s+and\s+|\s+make\s+|\s+to\s+\d+|$)", low)
    if target_match:
        candidate = _clean_item_name(target_match.group(1))
        if candidate:
            target_item = candidate
    elif recent_items:
        # Match against known recent item names if mentioned in text
        for item in reversed(recent_items):
            name = str(item.get("item_name") or "").strip()
            if name and name.lower() in low:
                target_item = name
                break

    return Entry(
        action=ActionType.UPDATE_PREVIOUS_ROW,
        item_name=None,
        target_item=target_item,
        good_qty=good_qty,
        expired_qty=exp_qty,
        needs_verification=self_corrected,
        flag_note="VERIFY: Self-correction detected" if self_corrected else None,
    )


def _split_multi_item(text: str) -> list[str]:
    """Split multi-item utterances without breaking '15 bread, 3 expired' or '15 good and 3 expired'."""
    parts = [p.strip() for p in re.split(r"\s*,\s*|\s+\band\b\s+|\s+\baur\b\s+", text, flags=re.IGNORECASE) if p.strip()]
    if len(parts) <= 1:
        return [text]

    merged: list[str] = []
    for part in parts:
        norm = _replace_number_words(part.lower())
        is_modifier_only = bool(
            re.fullmatch(
                r"(?:but\s+)?\d+\s*(?:" + "|".join(EXPIRED_KEYWORDS + GOOD_KEYWORDS) + r")(?:\s+(?:are|is|hain|hai))?",
                norm.strip(),
            )
            or re.fullmatch(
                r"(?:" + "|".join(EXPIRED_KEYWORDS + GOOD_KEYWORDS) + r")\s+\d+",
                norm.strip(),
            )
        )
        if is_modifier_only and merged:
            merged[-1] = f"{merged[-1]}, {part}"
        else:
            merged.append(part)
    return merged


def _parse_single_item(segment: str, *, self_corrected: bool, hedged: bool) -> Entry | None:
    """Parse a single inventory item segment into a NEW_ROW Entry."""
    norm = _replace_number_words(segment.lower())
    nums = list(re.finditer(r"\b(\d+)\b", norm))
    if not nums:
        return None

    exp_pattern = r"\b(\d+)\s*(?:" + "|".join(EXPIRED_KEYWORDS) + r")\b|\b(?:" + "|".join(EXPIRED_KEYWORDS) + r")\s*(\d+)\b"
    good_pattern = r"\b(\d+)\s*(?:" + "|".join(GOOD_KEYWORDS) + r")\b|\b(?:" + "|".join(GOOD_KEYWORDS) + r")\s*(\d+)\b"

    exp_match = re.search(exp_pattern, norm)
    good_match = re.search(good_pattern, norm)

    expired_qty = int(exp_match.group(1) or exp_match.group(2)) if exp_match else 0
    explicit_good = int(good_match.group(1) or good_match.group(2)) if good_match else None

    if explicit_good is not None:
        good_qty = explicit_good
    else:
        # Find the primary total quantity (a number not consumed by expired_qty)
        total_qty: int | None = None
        for m in nums:
            if exp_match and m.start() >= exp_match.start() and m.end() <= exp_match.end():
                continue
            total_qty = int(m.group(1))
            break
        if total_qty is None:
            return None
        good_qty = max(0, total_qty - expired_qty)

    # Extract item name by removing numeric/keyword clauses
    item_text = norm
    if exp_match:
        item_text = item_text[:exp_match.start()] + " " + item_text[exp_match.end():]
    if good_match:
        item_text = re.sub(good_pattern, " ", item_text)
    # Strip trailing unit words that follow a quantity (e.g. "bread ke 15 packet")
    item_text = re.sub(r"\b\d+\s*(?:packet|packets|piece|pieces|pcs)?\b", " ", item_text)
    item_name = _clean_item_name(item_text)

    needs_ver = self_corrected or hedged or (item_name is None)
    flag_note: str | None = None
    if self_corrected:
        flag_note = "VERIFY: Self-correction detected"
    elif hedged:
        flag_note = "VERIFY: Uncertain quantity"
    elif item_name is None:
        flag_note = "VERIFY: Missing item name"

    return Entry(
        action=ActionType.NEW_ROW,
        item_name=item_name,
        target_item=None,
        good_qty=good_qty,
        expired_qty=expired_qty,
        needs_verification=needs_ver,
        flag_note=flag_note,
    )


class OfflineResolver:
    """Deterministic English/Hinglish rule-based parser implementing the GeminiResolver interface."""

    def __init__(self, keyterms: list[str] | None = None) -> None:
        self.keyterms = keyterms or []

    def resolve(self, transcript: str, recent_items: list[dict[str, Any]]) -> ResolveOutcome:
        raw = transcript.strip()
        if not raw:
            return ResolveOutcome(result=UtteranceResult(entries=[]))

        low = raw.lower()
        if any(low == p or low.startswith(p + " ") for p in UNDO_PHRASES):
            return ResolveOutcome(
                result=UtteranceResult(
                    entries=[
                        Entry(
                            action=ActionType.UNDO_LAST,
                            item_name=None,
                            target_item=None,
                            good_qty=None,
                            expired_qty=None,
                            needs_verification=False,
                            flag_note=None,
                        )
                    ]
                )
            )

        corrected_text, self_corrected = _apply_self_corrections(raw)
        hedged = any(re.search(r"\b" + re.escape(w) + r"\b", corrected_text.lower()) for w in HEDGE_WORDS)

        update_entry = _extract_update_entry(corrected_text, recent_items, self_corrected)
        if update_entry is not None:
            return ResolveOutcome(result=UtteranceResult(entries=[update_entry]))

        segments = _split_multi_item(corrected_text)
        entries: list[Entry] = []
        for seg in segments:
            entry = _parse_single_item(seg, self_corrected=self_corrected, hedged=hedged)
            if entry is not None:
                entries.append(entry)

        if not entries or any(p == low for p in CHATTER_PHRASES):
            return ResolveOutcome(
                result=UtteranceResult(
                    entries=[
                        Entry(
                            action=ActionType.IGNORE,
                            item_name=None,
                            target_item=None,
                            good_qty=None,
                            expired_qty=None,
                            needs_verification=False,
                            flag_note=None,
                        )
                    ]
                )
            )

        return ResolveOutcome(result=UtteranceResult(entries=entries))

    def map_columns(self, top_rows: list[list[Any]]) -> ColumnMappingOutcome:
        """Deterministic header-row scanner for offline mode."""
        item_words = ("item", "product", "maal", "description", "name")
        good_words = ("good", "qty", "quantity", "stock", "in stock", "count", "available")
        exp_words = ("expired", "damaged", "waste", "kharab", "spoiled")
        flag_words = ("flag", "remarks", "remark", "notes", "note", "comment")

        for r_idx, row in enumerate(top_rows[:5]):
            item_col = good_col = exp_col = flag_col = None
            for c_idx, cell in enumerate(row[:20]):
                val = str(cell or "").strip().lower()
                if not val:
                    continue
                if item_col is None and any(w in val for w in item_words):
                    item_col = c_idx
                elif good_col is None and any(w in val for w in good_words):
                    good_col = c_idx
                elif exp_col is None and any(w in val for w in exp_words):
                    exp_col = c_idx
                elif flag_col is None and any(w in val for w in flag_words):
                    flag_col = c_idx

            if item_col is not None and good_col is not None:
                return ColumnMappingOutcome(
                    mapping=ColumnMapping(
                        has_headers=True,
                        header_row=r_idx + 1,
                        item=item_col,
                        good_qty=good_col,
                        expired_qty=exp_col,
                        flag_note=flag_col,
                        notes="Mapped by offline header scanner",
                    )
                )

        return ColumnMappingOutcome(
            mapping=ColumnMapping(
                has_headers=False,
                header_row=None,
                item=None,
                good_qty=None,
                expired_qty=None,
                flag_note=None,
                notes="No header row detected offline",
            )
        )
