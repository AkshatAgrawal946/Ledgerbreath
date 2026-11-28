"""Portable Stage 3 core: SpreadsheetAdapter ABC, BridgeJob, header mapping, and OSBridge orchestrator."""

from __future__ import annotations

import hashlib
import json
import queue
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Callable

from brain_gemini import ActionType, ColumnMapping as GeminiColumnMapping
from brain_gemini import Entry, GeminiResolver, UtteranceResult
from config import ColumnMapping as ConfigColumnMapping
from session_log import SessionLogger

MODE_SMART_EXCEL = "smart_excel"
MODE_SMART_NUMBERS = "smart_numbers"
MODE_UNIVERSAL = "universal_keystroke"
MODE_WEB = "web_sheet"

MODE_LABELS = {
    MODE_SMART_EXCEL: "Smart Excel",
    MODE_SMART_NUMBERS: "Smart Numbers",
    MODE_UNIVERSAL: "Universal Keystroke",
    MODE_WEB: "Web Sheet",
}

APP_CHECK_INTERVAL_S = 1.0
HEADER_RECHECK_INTERVAL_S = 30.0
ADAPTER_RETRY_COUNT = 3
ADAPTER_RETRY_DELAY_S = 0.3
MAX_MAPPED_COLS = 20


@dataclass
class BridgeJob:
    """One resolved utterance queued for serial execution on the bridge thread."""

    utterance_id: str
    raw_transcript: str
    result: UtteranceResult


@dataclass
class ResolvedColumns:
    """Active 0-based column indices and 1-based header row for Smart adapters."""

    header_row: int
    item: int
    good_qty: int
    expired_qty: int
    flag_note: int


def _col_to_index(col_letter: str) -> int:
    col_letter = col_letter.strip().upper()
    idx = 0
    for ch in col_letter:
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx


def _index_to_col(idx: int) -> str:
    """Convert 0-based column index (0 -> 'A', 25 -> 'Z', 26 -> 'AA') to Excel letter."""
    n = idx + 1
    chars: list[str] = []
    while n > 0:
        n, rem = divmod(n - 1, 26)
        chars.append(chr(ord("A") + rem))
    return "".join(reversed(chars))


def _normalize_top_rows(raw: Any) -> list[list[Any]]:
    """Normalize top-rows value into a 5-row list of lists."""
    if raw is None:
        return [[] for _ in range(5)]
    if not isinstance(raw, list):
        return [[raw]] + [[] for _ in range(4)]
    if raw and not isinstance(raw[0], list):
        return [list(raw)] + [[] for _ in range(4)]
    rows = [list(r) if isinstance(r, list) else [r] for r in raw[:5]]
    while len(rows) < 5:
        rows.append([])
    return rows


def _hash_top_rows(top_rows: list[list[Any]], *, max_rows: int = 5) -> str:
    trimmed = [
        [None if v in (None, "") else v for v in row[:MAX_MAPPED_COLS]]
        for row in top_rows[:max_rows]
    ]
    payload = json.dumps(trimmed, ensure_ascii=False, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _is_row_empty(row: list[Any]) -> bool:
    return all(v in (None, "") for v in row)


def _validate_column_mapping(mapping: GeminiColumnMapping) -> tuple[bool, str | None]:
    """Validate that mapped column indices are in range and distinct."""
    if mapping.item is None or mapping.good_qty is None:
        return False, "Missing required Item or Good Qty column"

    fields = [
        ("item", mapping.item),
        ("good_qty", mapping.good_qty),
        ("expired_qty", mapping.expired_qty),
        ("flag_note", mapping.flag_note),
    ]
    seen: dict[int, str] = {}
    for name, idx in fields:
        if idx is None:
            continue
        if not (0 <= idx < MAX_MAPPED_COLS):
            return False, f"Column index out of range for {name}: {idx}"
        if idx in seen:
            return False, f"Duplicate column index {idx} for {seen[idx]} and {name}"
        seen[idx] = name
    return True, None


class SpreadsheetAdapter(ABC):
    """Uniform interface for direct spreadsheet manipulation (no focus/keystrokes)."""

    @property
    @abstractmethod
    def mode_id(self) -> str: ...

    @property
    @abstractmethod
    def sheet_key(self) -> str: ...

    @abstractmethod
    def read_top_rows(self, n: int = 5) -> list[list[Any]]: ...

    @abstractmethod
    def find_next_row(self, item_col: int, header_row: int) -> int: ...

    @abstractmethod
    def write_row(self, row: int, values_by_col: dict[int, Any]) -> None: ...

    @abstractmethod
    def update_cells(self, row: int, values_by_col: dict[int, Any]) -> None: ...

    @abstractmethod
    def clear_row(self, row: int, cols: list[int]) -> None: ...

    @abstractmethod
    def find_target_row(
        self,
        item_col: int,
        header_row: int,
        target_item: str,
        max_row: int,
    ) -> int | None: ...


# Type aliases for injectable platform/UI providers
ModeProvider = Callable[[bool], tuple[SpreadsheetAdapter | None, list[str]]]
UniversalExecutor = Callable[[Entry, Callable[[str], None], Callable[[str], None]], tuple[str, str | None]]


class OSBridge:
    """Executes inventory entries against an injected SpreadsheetAdapter or universal fallback."""

    def __init__(
        self,
        columns: ConfigColumnMapping,
        logger: SessionLogger,
        resolver: GeminiResolver | None = None,
        *,
        mode_provider: ModeProvider | None = None,
        universal_executor: UniversalExecutor | None = None,
        default_mode: str = MODE_UNIVERSAL,
        on_mode_change: Callable[[str], None] | None = None,
        on_status: Callable[[str], None] | None = None,
        on_tone: Callable[[str], None] | None = None,
    ) -> None:
        self.columns = columns
        self.logger = logger
        self.resolver = resolver
        self._mode_provider = mode_provider
        self._universal_executor = universal_executor
        self._default_mode = default_mode
        self.on_mode_change = on_mode_change or (lambda _m: None)
        self.on_status = on_status or (lambda _s: None)
        self.on_tone = on_tone or (lambda _t: None)

        self._queue: queue.Queue[BridgeJob | None] = queue.Queue()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

        self._mode: str = default_mode
        self._last_app_check: float = 0.0
        self._adapter: SpreadsheetAdapter | None = None
        self._active_sheet_key: str | None = None

        self._cached_next_row: int | None = None
        self._writes_since_verify: int = 0
        self._written_rows: list[int] = []
        self._action_stack: list[dict[str, Any]] = []

        # Header mapping cache
        self._cached_header_hash: str | None = None
        self._last_header_check_ts: float = 0.0
        self._active_mapping: ResolvedColumns | None = None
        self._mapping_blocked: bool = False
        self._rescan_requested: bool = False

        self._recent_lock = threading.Lock()
        self._recent_items: list[dict[str, Any]] = []

    @property
    def current_mode(self) -> str:
        return self._mode

    @property
    def current_mode_label(self) -> str:
        return MODE_LABELS.get(self._mode, self._mode)

    @property
    def active_mapping(self) -> ResolvedColumns | None:
        return self._active_mapping

    def request_rescan(self) -> None:
        """Force re-reading and re-mapping spreadsheet headers before the next write."""
        self._rescan_requested = True

    def reset_state(self) -> None:
        """Clear cached sheet state and recent items (e.g. when web sheet is reset)."""
        self._reset_sheet_cache()
        with self._recent_lock:
            self._recent_items.clear()

    def get_recent_items(self) -> list[dict[str, Any]]:
        with self._recent_lock:
            return [dict(item) for item in self._recent_items[-15:]]

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._refresh_mode(force=True)
        self._thread = threading.Thread(target=self._worker_loop, name="bridge-worker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._queue.put(None)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5.0)

    def wait_until_idle(self) -> None:
        self._queue.join()

    def enqueue(self, utterance_id: str, raw_transcript: str, result: UtteranceResult) -> None:
        self._queue.put(BridgeJob(utterance_id=utterance_id, raw_transcript=raw_transcript, result=result))

    def _default_resolved_columns(self) -> ResolvedColumns:
        return ResolvedColumns(
            header_row=1,
            item=_col_to_index(self.columns.item) - 1,
            good_qty=_col_to_index(self.columns.good) - 1,
            expired_qty=_col_to_index(self.columns.expired) - 1,
            flag_note=_col_to_index(self.columns.flag) - 1,
        )

    def _set_mode(self, new_mode: str) -> None:
        if new_mode != self._mode:
            self._mode = new_mode
            self.on_mode_change(new_mode)
            self.on_status(f"Bridge mode -> {MODE_LABELS.get(new_mode, new_mode)}")

    def _reset_sheet_cache(self) -> None:
        self._cached_next_row = None
        self._writes_since_verify = 0
        self._written_rows.clear()
        self._action_stack.clear()
        self._cached_header_hash = None
        self._active_mapping = None
        self._mapping_blocked = False

    def _refresh_mode(self, *, force: bool = False) -> None:
        now = time.monotonic()
        if not force and (now - self._last_app_check) < APP_CHECK_INTERVAL_S:
            return
        self._last_app_check = now

        if self._mode_provider is None:
            return

        chosen, status_msgs = self._mode_provider(force)
        for msg in status_msgs:
            self.on_status(msg)

        if chosen is not None:
            if chosen.sheet_key != self._active_sheet_key:
                self._reset_sheet_cache()
                self._active_sheet_key = chosen.sheet_key
            self._adapter = chosen
            self._set_mode(chosen.mode_id)
            if force:
                self._ensure_adapter_mapping(chosen)
        else:
            self._adapter = None
            self._active_sheet_key = None
            self._reset_sheet_cache()
            self._set_mode(self._default_mode)

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                job = self._queue.get(timeout=0.5)
            except queue.Empty:
                self._refresh_mode()
                continue

            if job is None:
                self._queue.task_done()
                break

            try:
                self._refresh_mode()
                self._execute_job(job)
            except Exception as exc:
                self.logger.log_outcome(
                    job.utterance_id,
                    job.raw_transcript,
                    parsed_result=job.result.model_dump(mode="json"),
                    outcome=f"failed ({self._mode})",
                    error=f"{type(exc).__name__}: {exc}",
                )
                self.on_status(f"Bridge error: {exc}")
                self.on_tone("amber")
            finally:
                self._queue.task_done()

    def _execute_job(self, job: BridgeJob) -> None:
        outcomes: list[str] = []
        any_flagged = False
        any_error = False
        last_error: str | None = None

        if self._adapter is not None:
            self._ensure_adapter_mapping(self._adapter)

        for entry in job.result.entries:
            if entry.action == ActionType.IGNORE:
                outcomes.append("skipped")
                self.on_tone("thud")
                continue

            if self._adapter is not None and self._mapping_blocked:
                self.on_status(f"[{self.current_mode_label}] Couldn't find Item/Qty columns")
                self.on_tone("amber")
                outcomes.append("skipped")
                any_flagged = True
                continue

            if entry.needs_verification or entry.flag_note:
                any_flagged = True

            if self._adapter is not None:
                outcome, err = self._execute_adapter_with_retry(entry)
                if outcome == "failed":
                    any_error = True
                    last_error = err
                    self.on_status(f"[{self.current_mode_label}] Write failed: {err}")
                    self.on_tone("amber")
                outcomes.append(outcome)
            elif self._universal_executor is not None:
                outcome, err = self._universal_executor(entry, self.on_status, self.on_tone)
                if outcome == "failed":
                    any_error = True
                    last_error = err
                elif entry.action == ActionType.NEW_ROW and outcome == "written":
                    with self._recent_lock:
                        row_num = len(self._recent_items) + 2
                        self._recent_items.append(
                            {
                                "row": row_num,
                                "item_name": entry.item_name or "?",
                                "good_qty": entry.good_qty if entry.good_qty is not None else 0,
                                "expired_qty": entry.expired_qty if entry.expired_qty is not None else 0,
                                "flagged": bool(entry.needs_verification or entry.flag_note),
                            }
                        )
                elif entry.action == ActionType.UPDATE_PREVIOUS_ROW and outcome == "updated":
                    any_flagged = True
                outcomes.append(outcome)
            else:
                outcomes.append("skipped")

        if not any_error:
            if any_flagged:
                self.on_tone("amber")
            elif any(o in ("written", "updated", "undone") for o in outcomes):
                self.on_tone("clean")

        summary = "+".join(outcomes) if outcomes else "skipped"
        self.logger.log_outcome(
            job.utterance_id,
            job.raw_transcript,
            parsed_result=job.result.model_dump(mode="json"),
            outcome=f"{summary} ({self._mode})",
            error=last_error,
        )

    # ------------------------------------------------------------------
    # Header Scanning & Mapping
    # ------------------------------------------------------------------
    def _ensure_adapter_mapping(self, adapter: SpreadsheetAdapter) -> None:
        now = time.monotonic()
        need_check = (
            self._rescan_requested
            or self._active_mapping is None
            or self._cached_header_hash is None
            or (now - self._last_header_check_ts) > HEADER_RECHECK_INTERVAL_S
        )
        if not need_check:
            return

        self._last_header_check_ts = now
        try:
            top_rows = adapter.read_top_rows(5)
        except Exception as exc:
            self.on_status(f"[{self.current_mode_label}] Header read failed ({exc}); using config.json column order")
            if self._active_mapping is None:
                self._active_mapping = self._default_resolved_columns()
            return

        hash_rows = self._active_mapping.header_row if self._active_mapping is not None else 5
        current_hash = _hash_top_rows(top_rows, max_rows=hash_rows)
        if not self._rescan_requested and self._cached_header_hash == current_hash and self._active_mapping is not None:
            return

        self._rescan_requested = False

        if self.resolver is None:
            self._active_mapping = self._default_resolved_columns()
            self._cached_header_hash = _hash_top_rows(top_rows, max_rows=self._active_mapping.header_row)
            self._mapping_blocked = False
            return

        t0 = time.perf_counter()
        outcome = self.resolver.map_columns(top_rows)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        if not outcome.ok or outcome.mapping is None:
            self.on_status(
                f"[{self.current_mode_label}] Header mapping skipped/failed ({elapsed_ms:.0f} ms: {outcome.error}); "
                "using config.json column order"
            )
            defaults = self._default_resolved_columns()
            self._active_mapping = defaults
            self._cached_header_hash = _hash_top_rows(top_rows, max_rows=defaults.header_row)
            self._mapping_blocked = False
            self._cached_next_row = None
            return

        mapping: GeminiColumnMapping = outcome.mapping
        self.on_status(
            f"[{self.current_mode_label}] Header mapping ({elapsed_ms:.0f} ms): "
            f"{mapping.model_dump(mode='json')}"
        )

        if not mapping.has_headers:
            defaults = self._default_resolved_columns()
            row1_empty = not top_rows or _is_row_empty(top_rows[0])
            if row1_empty:
                adapter.write_row(
                    1,
                    {
                        defaults.item: "Item",
                        defaults.good_qty: "Good",
                        defaults.expired_qty: "Expired/Damaged",
                        defaults.flag_note: "Flag",
                    },
                )
                self.on_status(
                    f"[{self.current_mode_label}] Blank sheet: wrote default headers on row 1 "
                    f"({_index_to_col(defaults.item)}=Item, {_index_to_col(defaults.good_qty)}=Good, "
                    f"{_index_to_col(defaults.expired_qty)}=Expired/Damaged, {_index_to_col(defaults.flag_note)}=Flag)"
                )
                self._cached_next_row = 2
                top_rows = adapter.read_top_rows(5)
            else:
                self._cached_next_row = None
            self._active_mapping = defaults
            self._mapping_blocked = False
            self._cached_header_hash = _hash_top_rows(top_rows, max_rows=defaults.header_row)
            return

        valid, reason = _validate_column_mapping(mapping)
        if not valid:
            self._mapping_blocked = True
            self._active_mapping = None
            self._cached_header_hash = _hash_top_rows(top_rows, max_rows=5)
            self.on_status(f"[{self.current_mode_label}] Invalid column mapping ({reason})")
            return

        assert mapping.item is not None and mapping.good_qty is not None
        header_row = max(1, min(5, mapping.header_row or 1))
        row_vals = top_rows[header_row - 1] if 1 <= header_row <= len(top_rows) else []
        last_non_empty = -1
        for idx, val in enumerate(row_vals):
            if val not in (None, ""):
                last_non_empty = idx
        next_free_col = max(last_non_empty + 1, mapping.item + 1, mapping.good_qty + 1)

        expired_col = mapping.expired_qty
        flag_col = mapping.flag_note
        added_headers: dict[int, str] = {}
        if expired_col is None:
            while next_free_col in (mapping.item, mapping.good_qty, flag_col):
                next_free_col += 1
            expired_col = next_free_col
            next_free_col += 1
            added_headers[expired_col] = "Expired/Damaged"
        if flag_col is None:
            while next_free_col in (mapping.item, mapping.good_qty, expired_col):
                next_free_col += 1
            flag_col = next_free_col
            next_free_col += 1
            added_headers[flag_col] = "Flag"

        if added_headers:
            adapter.write_row(header_row, added_headers)
            added_desc = ", ".join(f"{_index_to_col(c)}={name}" for c, name in sorted(added_headers.items()))
            self.on_status(f"[{self.current_mode_label}] Added missing header(s) on row {header_row}: {added_desc}")
            top_rows = adapter.read_top_rows(5)

        self._active_mapping = ResolvedColumns(
            header_row=header_row,
            item=mapping.item,
            good_qty=mapping.good_qty,
            expired_qty=expired_col,
            flag_note=flag_col,
        )
        self._mapping_blocked = False
        self._cached_header_hash = _hash_top_rows(top_rows, max_rows=header_row)
        self._cached_next_row = None

    # ------------------------------------------------------------------
    # Smart Adapter Execution
    # ------------------------------------------------------------------
    def _get_next_row(self, adapter: SpreadsheetAdapter, mapping: ResolvedColumns) -> int:
        if self._cached_next_row is None or self._writes_since_verify >= 10:
            self._cached_next_row = adapter.find_next_row(mapping.item, mapping.header_row)
            self._writes_since_verify = 0
        return self._cached_next_row

    def _execute_adapter_with_retry(self, entry: Entry) -> tuple[str, str | None]:
        last_err: str | None = None
        for attempt in range(ADAPTER_RETRY_COUNT):
            try:
                adapter = self._adapter
                if adapter is None:
                    raise RuntimeError("No active spreadsheet adapter")
                return self._execute_adapter_once(adapter, entry), None
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {exc}"
                if attempt < ADAPTER_RETRY_COUNT - 1:
                    time.sleep(ADAPTER_RETRY_DELAY_S)
        return "failed", last_err

    def _execute_adapter_once(self, adapter: SpreadsheetAdapter, entry: Entry) -> str:
        mapping = self._active_mapping or self._default_resolved_columns()
        label = self.current_mode_label

        if entry.action == ActionType.NEW_ROW:
            row = self._get_next_row(adapter, mapping)
            raw_item = (entry.item_name or "").strip()
            missing_item = not raw_item
            item_val = raw_item if raw_item else "?"
            good_val = entry.good_qty if entry.good_qty is not None else 0
            exp_val = entry.expired_qty if entry.expired_qty is not None else 0
            flag_val = entry.flag_note or ("VERIFY: Missing item name" if missing_item else "")

            t0 = time.perf_counter()
            adapter.write_row(
                row,
                {
                    mapping.item: item_val,
                    mapping.good_qty: good_val,
                    mapping.expired_qty: exp_val,
                    mapping.flag_note: flag_val,
                },
            )
            write_ms = (time.perf_counter() - t0) * 1000.0

            self._cached_next_row = row + 1
            self._writes_since_verify += 1
            self._written_rows.append(row)
            self._action_stack.append(
                {
                    "type": "new_row",
                    "row": row,
                    "cols": [mapping.item, mapping.good_qty, mapping.expired_qty, mapping.flag_note],
                }
            )
            with self._recent_lock:
                self._recent_items.append(
                    {
                        "row": row,
                        "item_name": item_val,
                        "good_qty": good_val,
                        "expired_qty": exp_val,
                        "flag_note": flag_val,
                        "flagged": bool(entry.needs_verification or flag_val),
                    }
                )
            self.on_status(
                f"[{label}] Wrote row {row} in {write_ms:.0f} ms "
                f"({_index_to_col(mapping.item)}={item_val}, "
                f"{_index_to_col(mapping.good_qty)}={good_val}, "
                f"{_index_to_col(mapping.expired_qty)}={exp_val}, "
                f"{_index_to_col(mapping.flag_note)}={flag_val!r})"
            )
            return "written"

        if entry.action == ActionType.UPDATE_PREVIOUS_ROW:
            if not entry.target_item:
                target_row = self._written_rows[-1] if self._written_rows else None
            else:
                max_row = max(self._get_next_row(adapter, mapping) - 1, mapping.header_row + 1)
                target_row = adapter.find_target_row(mapping.item, mapping.header_row, entry.target_item, max_row)

            if target_row is None:
                self.on_status(f"[{label}] Could not find row for '{entry.target_item or 'last item'}'")
                self.on_tone("thud")
                return "skipped"

            updates: dict[int, Any] = {}
            if entry.good_qty is not None:
                updates[mapping.good_qty] = entry.good_qty
            if entry.expired_qty is not None:
                updates[mapping.expired_qty] = entry.expired_qty
            if entry.flag_note is not None:
                updates[mapping.flag_note] = entry.flag_note

            prev_snapshot: dict[int, Any] = {}
            prev_recent: dict[str, Any] | None = None
            with self._recent_lock:
                for item in reversed(self._recent_items):
                    if item["row"] == target_row:
                        prev_recent = dict(item)
                        if mapping.good_qty in updates:
                            prev_snapshot[mapping.good_qty] = item.get("good_qty", 0)
                        if mapping.expired_qty in updates:
                            prev_snapshot[mapping.expired_qty] = item.get("expired_qty", 0)
                        if mapping.flag_note in updates:
                            prev_snapshot[mapping.flag_note] = item.get("flag_note", "")
                        break

            t0 = time.perf_counter()
            adapter.update_cells(target_row, updates)
            write_ms = (time.perf_counter() - t0) * 1000.0

            self._action_stack.append(
                {
                    "type": "update",
                    "row": target_row,
                    "prev_values": prev_snapshot,
                    "prev_recent": prev_recent,
                }
            )
            with self._recent_lock:
                for item in reversed(self._recent_items):
                    if item["row"] == target_row:
                        if entry.good_qty is not None:
                            item["good_qty"] = entry.good_qty
                        if entry.expired_qty is not None:
                            item["expired_qty"] = entry.expired_qty
                        if entry.flag_note is not None:
                            item["flag_note"] = entry.flag_note
                        if entry.needs_verification or entry.flag_note:
                            item["flagged"] = True
                        break
            self.on_status(f"[{label}] Updated row {target_row} in {write_ms:.0f} ms")
            return "updated"

        if entry.action == ActionType.UNDO_LAST:
            if not self._action_stack:
                self.on_status(f"[{label}] Nothing to undo")
                self.on_tone("thud")
                return "skipped"

            action = self._action_stack[-1]
            row = action["row"]
            t0 = time.perf_counter()
            if action["type"] == "new_row":
                adapter.clear_row(row, action["cols"])
                write_ms = (time.perf_counter() - t0) * 1000.0
                self._action_stack.pop()
                for idx in range(len(self._written_rows) - 1, -1, -1):
                    if self._written_rows[idx] == row:
                        self._written_rows.pop(idx)
                        break
                if self._cached_next_row is not None and row == self._cached_next_row - 1:
                    self._cached_next_row = row
                with self._recent_lock:
                    self._recent_items = [it for it in self._recent_items if it["row"] != row]
                self.on_status(f"[{label}] Undid row {row} in {write_ms:.0f} ms")
                return "undone"

            if action["type"] == "update":
                prev_values = action.get("prev_values") or {}
                if prev_values:
                    adapter.update_cells(row, prev_values)
                write_ms = (time.perf_counter() - t0) * 1000.0
                self._action_stack.pop()
                prev_recent = action.get("prev_recent")
                if prev_recent is not None:
                    with self._recent_lock:
                        for i in range(len(self._recent_items) - 1, -1, -1):
                            if self._recent_items[i]["row"] == row:
                                self._recent_items[i] = dict(prev_recent)
                                break
                self.on_status(f"[{label}] Reverted update on row {row} in {write_ms:.0f} ms")
                return "undone"

        return "skipped"
