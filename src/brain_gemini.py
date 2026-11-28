"""Stage 2: Gemini semantic resolver for inventory voice transcripts."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any

from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import BaseModel, ValidationError


class ActionType(str, Enum):
    NEW_ROW = "NEW_ROW"
    UPDATE_PREVIOUS_ROW = "UPDATE_PREVIOUS_ROW"
    UNDO_LAST = "UNDO_LAST"
    IGNORE = "IGNORE"


class Entry(BaseModel):
    action: ActionType
    item_name: str | None        # NEW_ROW: canonical name, Latin script
    target_item: str | None      # UPDATE_PREVIOUS_ROW: which logged item; null = most recent
    good_qty: int | None
    expired_qty: int | None
    needs_verification: bool
    flag_note: str | None        # e.g. "VERIFY: Self-correction detected"


class UtteranceResult(BaseModel):
    entries: list[Entry]         # one utterance can contain several items


class ColumnMapping(BaseModel):
    has_headers: bool
    header_row: int | None        # 1-based sheet row that holds the headers
    item: int | None              # 0-based column index from the left
    good_qty: int | None
    expired_qty: int | None
    flag_note: int | None
    notes: str | None             # short reason, shown in the log


COLUMN_MAPPING_SYSTEM_PROMPT = """You inspect the top 5 rows (up to 20 columns) of a spreadsheet and identify which columns correspond to inventory fields.
Rules:
1. Decide whether the sheet has a header row (`has_headers=true` and 1-based `header_row`). Note: there may be title/banner rows above the header row, so `header_row` is not always 1. If the sheet is blank or has only data with no headers, set `has_headers=false` and `header_row=null`.
2. Return 0-based column indices from the left (`0` = first column A, `1` = second column B, etc.) for:
   - `item`: item/product name ("Product", "Item", "Item Name", "Maal", "Description", etc.)
   - `good_qty`: good/available quantity ("Qty", "Quantity", "Stock", "Good", "In Stock", "Count", etc.)
   - `expired_qty`: damaged/expired quantity ("Damaged", "Expired", "Waste", "Kharab", "Spoiled", etc.)
   - `flag_note`: remarks/notes/verification flag ("Remarks", "Notes", "Flag", "Comment", etc.)
3. Match by meaning, not exact text.
4. Ignore unrelated columns (Price, Rate, Date, SKU, Total, etc.) — do not map them.
5. Set any unfound field to null. Put a short reason in `notes`.
"""


SYSTEM_PROMPT = """You are an inventory-counting semantic parser for a hands-free spreadsheet assistant.
Speech may be Hindi, English, or Hinglish. Always output item names in Latin script (transliterated if spoken in Hindi).

Follow these rules strictly:
1. Classify each item or command as NEW_ROW, UPDATE_PREVIOUS_ROW, UNDO_LAST, or IGNORE. Background chatter, talking to other people, and noise are IGNORE. If an utterance has several items ("5 bread, 3 milk"), return several entries.
2. Math. A quantity followed by an expired/damaged count is a TOTAL: "15 bread packets, 3 expired" gives good_qty=12, expired_qty=3. If the user says "good" explicitly ("15 good and 3 expired"), good_qty=15. Expired defaults to 0 if not mentioned.
3. Updates change ONLY the fields the user mentions. Do not recalculate good_qty unless the user states a new total.
4. Set needs_verification=true with a short flag_note when you see: a self-correction ("3 no wait 4"), hedging ("around", "maybe", "I think"), a missing quantity, or an unclear item name. A self-correction means use the FINAL number.
5. Understand Hindi number words and Hinglish (pandrah=15, teen=3, kharab/expire=expired/damaged). Output digits only.
6. Match item names to previously logged items and keyterms when they sound the same (case-insensitive, fuzzy).

Few-shot examples:
- "bread packets 15" -> NEW_ROW, item_name="bread packets", target_item=null, good_qty=15, expired_qty=0, needs_verification=false, flag_note=null
- "15 bread packets but 3 no wait 4 are expired" -> NEW_ROW, item_name="bread packets", target_item=null, good_qty=11, expired_qty=4, needs_verification=true, flag_note="VERIFY: Self-correction detected"
- "5 milk, 3 rice bags" -> two NEW_ROW entries: (item_name="milk", good_qty=5, expired_qty=0, needs_verification=false) and (item_name="rice bags", good_qty=3, expired_qty=0, needs_verification=false)
- "wait go back to bread packets and make expired 5" -> UPDATE_PREVIOUS_ROW, item_name=null, target_item="bread packets", good_qty=null, expired_qty=5, needs_verification=false, flag_note=null
- "undo that" -> UNDO_LAST, item_name=null, target_item=null, good_qty=null, expired_qty=null, needs_verification=false, flag_note=null
- "ramesh chai le aao" -> IGNORE, item_name=null, target_item=null, good_qty=null, expired_qty=null, needs_verification=false, flag_note=null
- "bread ke pandrah packet, teen kharab" -> NEW_ROW, item_name="bread", target_item=null, good_qty=12, expired_qty=3, needs_verification=false, flag_note=null
"""


@dataclass(frozen=True)
class ResolveOutcome:
    """Result of calling the Gemini resolver."""

    result: UtteranceResult | None
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.result is not None


@dataclass(frozen=True)
class ColumnMappingOutcome:
    """Result of calling Gemini to map spreadsheet header columns."""

    mapping: ColumnMapping | None
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.mapping is not None


class GeminiResolver:
    """Resolves raw voice transcripts into structured inventory UtteranceResult."""

    def __init__(
        self,
        api_key: str,
        model: str = "gemini-3.5-flash-lite",
        keyterms: list[str] | None = None,
        timeout_ms: int = 10000,
    ) -> None:
        self._api_key = api_key.strip()
        self.model = model
        self.keyterms = keyterms or []
        self.timeout_ms = timeout_ms
        self._client: genai.Client | None = None

    def _get_client(self) -> genai.Client | None:
        if not self._api_key:
            return None
        if self._client is None:
            self._client = genai.Client(
                api_key=self._api_key,
                http_options=types.HttpOptions(timeout=self.timeout_ms),
            )
        return self._client

    def _build_prompt(
        self,
        transcript: str,
        recent_items: list[dict[str, Any]],
    ) -> str:
        context_payload = {
            "keyterms": self.keyterms,
            "recent_logged_items": recent_items[-15:],
            "transcript": transcript,
        }
        return (
            "Resolve the following transcript into inventory entries using the context.\n"
            f"{json.dumps(context_payload, ensure_ascii=False)}"
        )

    def _thinking_config(self) -> types.ThinkingConfig:
        """Use lowest-latency thinking setting supported by the configured model."""
        if "2.5" in self.model:
            return types.ThinkingConfig(thinking_budget=0)
        return types.ThinkingConfig(thinking_level="low")

    def _call_once(self, client: genai.Client, prompt: str) -> UtteranceResult:
        response = client.models.generate_content(
            model=self.model,
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_PROMPT,
                response_mime_type="application/json",
                response_schema=UtteranceResult,
                temperature=0.0,
                thinking_config=self._thinking_config(),
            ),
        )
        if response.parsed is not None and isinstance(response.parsed, UtteranceResult):
            return response.parsed
        raw_text = response.text or ""
        return UtteranceResult.model_validate_json(raw_text)

    def resolve(
        self,
        transcript: str,
        recent_items: list[dict[str, Any]],
    ) -> ResolveOutcome:
        """Resolve transcript with configured timeout (default 10s) and one retry on transient failure."""
        client = self._get_client()
        if client is None:
            return ResolveOutcome(result=None, error="GEMINI_API_KEY not set")

        prompt = self._build_prompt(transcript, recent_items)
        last_error: str | None = None

        for attempt in range(2):
            try:
                parsed = self._call_once(client, prompt)
                return ResolveOutcome(result=parsed)
            except genai_errors.ClientError as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                if exc.code == 429 and attempt == 0:
                    time.sleep(1.0 * (attempt + 1))
                    continue
                break
            except (ValidationError, Exception) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                if attempt == 0:
                    continue

        return ResolveOutcome(result=None, error=last_error)

    def _call_map_columns_once(self, client: genai.Client, top_rows: list[list[Any]]) -> ColumnMapping:
        payload = {"top_rows_1_based": [{"row": idx + 1, "values": row} for idx, row in enumerate(top_rows)]}
        prompt = (
            "Identify the header row (1-based) and 0-based column indices from these top rows:\n"
            f"{json.dumps(payload, ensure_ascii=False, default=str)}"
        )
        response = client.models.generate_content(
            model=self.model,
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=COLUMN_MAPPING_SYSTEM_PROMPT,
                response_mime_type="application/json",
                response_schema=ColumnMapping,
                temperature=0.0,
                thinking_config=self._thinking_config(),
            ),
        )
        if response.parsed is not None and isinstance(response.parsed, ColumnMapping):
            return response.parsed
        return ColumnMapping.model_validate_json(response.text or "")

    def map_columns(self, top_rows: list[list[Any]]) -> ColumnMappingOutcome:
        """Map spreadsheet headers to inventory fields with configured timeout (default 10s) and 1 retry."""
        client = self._get_client()
        if client is None:
            return ColumnMappingOutcome(mapping=None, error="GEMINI_API_KEY not set")

        last_error: str | None = None
        for attempt in range(2):
            try:
                mapping = self._call_map_columns_once(client, top_rows)
                return ColumnMappingOutcome(mapping=mapping)
            except genai_errors.ClientError as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                if exc.code == 429 and attempt == 0:
                    time.sleep(1.0 * (attempt + 1))
                    continue
                break
            except (ValidationError, Exception) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                if attempt == 0:
                    continue
        return ColumnMappingOutcome(mapping=None, error=last_error)
