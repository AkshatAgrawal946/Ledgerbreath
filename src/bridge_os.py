"""Stage 3: OS Bridge (Smart Excel via xlwings, Smart Numbers via AppleScript, Universal via pynput)."""

from __future__ import annotations

import hashlib
import json
import queue
import subprocess
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Callable

import psutil
import xlwings as xw
from AppKit import NSWorkspace
from pynput.keyboard import Controller as KeyboardController
from pynput.keyboard import Key

from brain_gemini import ActionType, ColumnMapping as GeminiColumnMapping
from brain_gemini import Entry, GeminiResolver, UtteranceResult
from config import ColumnMapping as ConfigColumnMapping
from session_log import SessionLogger

MODE_SMART_EXCEL = "smart_excel"
MODE_SMART_NUMBERS = "smart_numbers"
MODE_UNIVERSAL = "universal_keystroke"

MODE_LABELS = {
    MODE_SMART_EXCEL: "Smart Excel",
    MODE_SMART_NUMBERS: "Smart Numbers",
    MODE_UNIVERSAL: "Universal Keystroke",
}

APP_CHECK_INTERVAL_S = 1.0
HEADER_RECHECK_INTERVAL_S = 30.0
ADAPTER_RETRY_COUNT = 3
ADAPTER_RETRY_DELAY_S = 0.3

EXCEL_BUNDLE_ID = "com.microsoft.Excel"
NUMBERS_BUNDLE_ID = "com.apple.iWork.Numbers"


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


def _running_app_flags() -> tuple[bool, bool]:
    """Return (excel_running, numbers_running) without launching either app."""
    excel = False
    numbers = False
    for proc in psutil.process_iter(["name"]):
        name = (proc.info.get("name") or "").lower()
        if "microsoft excel" in name or name == "excel":
            excel = True
        elif "numbers" in name:
            numbers = True
    return excel, numbers


def _frontmost_supported_app() -> str | None:
    """Return 'excel', 'numbers', or None for the current frontmost macOS app."""
    try:
        app = NSWorkspace.sharedWorkspace().frontmostApplication()
        if app is None:
            return None
        bid = app.bundleIdentifier() or ""
        if bid == EXCEL_BUNDLE_ID:
            return "excel"
        if bid == NUMBERS_BUNDLE_ID:
            return "numbers"
        name = (app.localizedName() or "").lower()
        if "excel" in name:
            return "excel"
        if "numbers" in name:
            return "numbers"
    except Exception:
        pass
    return None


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


def _hash_top_rows(top_rows: list[list[Any]]) -> str:
    trimmed = [
        [None if v in (None, "") else v for v in row[:20]]
        for row in top_rows[:5]
    ]
    payload = json.dumps(trimmed, ensure_ascii=False, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _as_literal(val: Any) -> str:
    """Format a Python value as an AppleScript literal."""
    if val is None or val == "":
        return "missing value"
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    escaped = str(val).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "")
    return f'"{escaped}"'


def _run_osascript(script: str, timeout_s: float = 10.0) -> str:
    proc = subprocess.run(
        ["osascript", "-"],
        input=script,
        text=True,
        capture_output=True,
        timeout=timeout_s,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"osascript exit {proc.returncode}").strip()
        raise RuntimeError(err)
    return proc.stdout.strip()


# ----------------------------------------------------------------------
# Spreadsheet Adapters
# ----------------------------------------------------------------------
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


class ExcelAdapter(SpreadsheetAdapter):
    """Smart Excel adapter backed by xlwings."""

    def __init__(self, sheet: Any) -> None:
        self._sheet = sheet

    @property
    def mode_id(self) -> str:
        return MODE_SMART_EXCEL

    @property
    def sheet_key(self) -> str:
        wb_name = getattr(getattr(self._sheet, "book", None), "name", "")
        return f"excel:{wb_name}:{getattr(self._sheet, 'name', '')}"

    def read_top_rows(self, n: int = 5) -> list[list[Any]]:
        return _normalize_top_rows(self._sheet.range(f"A1:T{n}").value)

    def find_next_row(self, item_col: int, header_row: int) -> int:
        col_item = _index_to_col(item_col)
        last_cell_row = self._sheet.cells.last_cell.row
        last_row = self._sheet.range(f"{col_item}{last_cell_row}").end("up").row
        if last_row <= header_row:
            return header_row + 1
        return last_row + 1

    def write_row(self, row: int, values_by_col: dict[int, Any]) -> None:
        self._write_mapped_cells(row, values_by_col)

    def update_cells(self, row: int, values_by_col: dict[int, Any]) -> None:
        self._write_mapped_cells(row, values_by_col)

    def clear_row(self, row: int, cols: list[int]) -> None:
        self._write_mapped_cells(row, {c: None for c in cols})

    def find_target_row(
        self,
        item_col: int,
        header_row: int,
        target_item: str,
        max_row: int,
    ) -> int | None:
        col_i = _index_to_col(item_col)
        start_row = header_row + 1
        end_row = max(max_row, start_row)
        values = self._sheet.range(f"{col_i}{start_row}:{col_i}{end_row}").value
        if not isinstance(values, list):
            values = [values]
        needle = target_item.strip().lower()
        for idx in range(len(values) - 1, -1, -1):
            cell_val = str(values[idx] or "").strip().lower()
            if cell_val and (cell_val == needle or needle in cell_val or cell_val in needle):
                return start_row + idx
        return None

    def _write_mapped_cells(self, row: int, col_values: dict[int, Any]) -> None:
        if not col_values:
            return
        sorted_cols = sorted(col_values.keys())
        span_start = sorted_cols[0]
        span_vals: list[Any] = [col_values[span_start]]
        for idx in range(1, len(sorted_cols)):
            col = sorted_cols[idx]
            if col == sorted_cols[idx - 1] + 1:
                span_vals.append(col_values[col])
            else:
                self._write_span(row, span_start, span_vals)
                span_start = col
                span_vals = [col_values[col]]
        self._write_span(row, span_start, span_vals)

    def _write_span(self, row: int, start_col: int, values: list[Any]) -> None:
        end_col = start_col + len(values) - 1
        if len(values) == 1:
            self._sheet.range(f"{_index_to_col(start_col)}{row}").value = values[0]
        else:
            self._sheet.range(f"{_index_to_col(start_col)}{row}:{_index_to_col(end_col)}{row}").value = [values]


class NumbersAdapter(SpreadsheetAdapter):
    """Smart Numbers adapter backed by AppleScript (osascript, no focus/keystrokes)."""

    def __init__(self, doc_name: str, sheet_name: str, table_name: str) -> None:
        self._doc_name = doc_name
        self._sheet_name = sheet_name
        self._table_name = table_name

    @property
    def mode_id(self) -> str:
        return MODE_SMART_NUMBERS

    @property
    def sheet_key(self) -> str:
        return f"numbers:{self._doc_name}:{self._sheet_name}:{self._table_name}"

    def read_top_rows(self, n: int = 5) -> list[list[Any]]:
        script = f"""
tell application "Numbers"
    tell front document
        tell active sheet
            tell first table
                set rMax to row count
                if rMax > {n} then set rMax to {n}
                set cMax to column count
                if cMax > 20 then set cMax to 20
                set outLines to {{}}
                repeat with r from 1 to rMax
                    set rowVals to {{}}
                    repeat with c from 1 to cMax
                        set v to value of cell c of row r
                        if v is missing value then
                            set end of rowVals to ""
                        else
                            set end of rowVals to (v as text)
                        end if
                    end repeat
                    set AppleScript's text item delimiters to "\\t"
                    set end of outLines to (rowVals as text)
                end repeat
                set AppleScript's text item delimiters to "\\n"
                return outLines as text
            end tell
        end tell
    end tell
end tell
"""
        raw = _run_osascript(script)
        rows: list[list[Any]] = []
        for line in raw.splitlines()[:n]:
            cells = [None if cell == "" else cell for cell in line.split("\t")]
            rows.append(cells)
        while len(rows) < n:
            rows.append([])
        return rows

    def find_next_row(self, item_col: int, header_row: int) -> int:
        col_1 = item_col + 1
        start_row = header_row + 1
        script = f"""
tell application "Numbers"
    tell front document
        tell active sheet
            tell first table
                set rTotal to row count
                set fCount to footer row count
                set dataEnd to rTotal - fCount
                if dataEnd < {start_row} then return {start_row}
                set lastUsed to {header_row}
                repeat with r from {start_row} to dataEnd
                    set v to value of cell {col_1} of row r
                    if v is not missing value and (v as text) is not "" then
                        set lastUsed to r
                    end if
                end repeat
                return lastUsed + 1
            end tell
        end tell
    end tell
end tell
"""
        out = _run_osascript(script)
        return int(out.strip())

    def write_row(self, row: int, values_by_col: dict[int, Any]) -> None:
        self._set_cells(row, values_by_col, ensure_capacity=True)

    def update_cells(self, row: int, values_by_col: dict[int, Any]) -> None:
        self._set_cells(row, values_by_col, ensure_capacity=False)

    def clear_row(self, row: int, cols: list[int]) -> None:
        self._set_cells(row, {c: None for c in cols}, ensure_capacity=False)

    def _set_cells(self, row: int, values_by_col: dict[int, Any], *, ensure_capacity: bool) -> None:
        if not values_by_col:
            return
        max_col_1 = max(values_by_col.keys()) + 1
        set_lines = [
            f"                set value of cell {col + 1} of row {row} to {_as_literal(val)}"
            for col, val in sorted(values_by_col.items())
        ]
        capacity_block = ""
        if ensure_capacity:
            capacity_block = f"""
                set fCount to footer row count
                set dataEnd to (row count) - fCount
                repeat while dataEnd < {row}
                    if dataEnd >= 1 then
                        add row below row dataEnd
                    else
                        add row below last row
                    end if
                    set dataEnd to (row count) - fCount
                end repeat
                repeat while (column count) < {max_col_1}
                    add column after last column
                end repeat"""

        script = f"""
tell application "Numbers"
    tell front document
        tell active sheet
            tell first table{capacity_block}
{chr(10).join(set_lines)}
            end tell
        end tell
    end tell
end tell
"""
        _run_osascript(script)

    def find_target_row(
        self,
        item_col: int,
        header_row: int,
        target_item: str,
        max_row: int,
    ) -> int | None:
        col_1 = item_col + 1
        start_row = header_row + 1
        script = f"""
tell application "Numbers"
    tell front document
        tell active sheet
            tell first table
                set rTotal to (row count) - (footer row count)
                set endRow to {max_row}
                if endRow > rTotal then set endRow to rTotal
                if endRow < {start_row} then return ""
                set outLines to {{}}
                repeat with r from {start_row} to endRow
                    set v to value of cell {col_1} of row r
                    if v is missing value then
                        set end of outLines to ""
                    else
                        set end of outLines to (v as text)
                    end if
                end repeat
                set AppleScript's text item delimiters to "\\n"
                return outLines as text
            end tell
        end tell
    end tell
end tell
"""
        raw = _run_osascript(script)
        values = raw.split("\n") if raw else []
        needle = target_item.strip().lower()
        for idx in range(len(values) - 1, -1, -1):
            cell_val = values[idx].strip().lower()
            if cell_val and (cell_val == needle or needle in cell_val or cell_val in needle):
                return start_row + idx
        return None


# ----------------------------------------------------------------------
# OSBridge Orchestrator
# ----------------------------------------------------------------------
class OSBridge:
    """Executes inventory entries into Excel, Numbers, or Universal Keystroke mode."""

    def __init__(
        self,
        columns: ConfigColumnMapping,
        logger: SessionLogger,
        resolver: GeminiResolver | None = None,
        keystroke_delay_ms: int = 15,
        universal_countdown_s: int = 3,
        on_mode_change: Callable[[str], None] | None = None,
        on_status: Callable[[str], None] | None = None,
        on_tone: Callable[[str], None] | None = None,
    ) -> None:
        self.columns = columns
        self.logger = logger
        self.resolver = resolver
        self.keystroke_delay_s = max(0.0, keystroke_delay_ms / 1000.0)
        self.universal_countdown_s = max(0, universal_countdown_s)
        self.on_mode_change = on_mode_change or (lambda _m: None)
        self.on_status = on_status or (lambda _s: None)
        self.on_tone = on_tone or (lambda _t: None)

        self._keyboard = KeyboardController()
        self._queue: queue.Queue[BridgeJob | None] = queue.Queue()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

        self._mode: str = MODE_UNIVERSAL
        self._last_app_check: float = 0.0
        self._last_supported_app: str | None = None
        self._adapter: SpreadsheetAdapter | None = None
        self._active_sheet_key: str | None = None

        self._cached_next_row: int | None = None
        self._writes_since_verify: int = 0
        self._written_rows: list[int] = []
        self._universal_countdown_done: bool = False

        # Header mapping cache (Smart Excel / Smart Numbers)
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

    def request_rescan(self) -> None:
        """Force re-reading and re-mapping spreadsheet headers before the next write."""
        self._rescan_requested = True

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
            if new_mode == MODE_UNIVERSAL:
                self._universal_countdown_done = False
            self.on_mode_change(new_mode)
            self.on_status(f"Bridge mode -> {MODE_LABELS.get(new_mode, new_mode)}")

    def _detect_excel_adapter(self) -> tuple[ExcelAdapter | None, str | None]:
        try:
            if xw.apps.count == 0:
                return None, None
            app = xw.apps.active
            if app is None or app.books.count == 0:
                return None, None
            wb = app.books.active
            if wb is None:
                return None, None
            sheet = wb.sheets.active
            if sheet is None:
                return None, None
            return ExcelAdapter(sheet), None
        except Exception as exc:
            return None, f"{type(exc).__name__}: {exc}"

    def _detect_numbers_adapter(self) -> tuple[NumbersAdapter | None, str | None]:
        script = """
tell application "Numbers"
    if (count of documents) = 0 then return ""
    tell front document
        set dName to name
        tell active sheet
            set sName to name
            if (count of tables) = 0 then return ""
            set tName to name of first table
            return dName & "\\t" & sName & "\\t" & tName
        end tell
    end tell
end tell
"""
        try:
            out = _run_osascript(script, timeout_s=4.0)
            if not out:
                return None, None
            parts = out.split("\t")
            doc_name = parts[0] if len(parts) > 0 else "Document"
            sheet_name = parts[1] if len(parts) > 1 else "Sheet 1"
            table_name = parts[2] if len(parts) > 2 else "Table 1"
            return NumbersAdapter(doc_name, sheet_name, table_name), None
        except Exception as exc:
            return None, f"{type(exc).__name__}: {exc}"

    def _reset_sheet_cache(self) -> None:
        self._cached_next_row = None
        self._writes_since_verify = 0
        self._written_rows.clear()
        self._cached_header_hash = None
        self._active_mapping = None
        self._mapping_blocked = False

    def _refresh_mode(self, *, force: bool = False) -> None:
        front = _frontmost_supported_app()
        if front is not None:
            self._last_supported_app = front

        now = time.monotonic()
        if not force and (now - self._last_app_check) < APP_CHECK_INTERVAL_S:
            return
        self._last_app_check = now

        excel_running, numbers_running = _running_app_flags()
        excel_adapter, excel_err = self._detect_excel_adapter() if excel_running else (None, None)
        numbers_adapter, numbers_err = self._detect_numbers_adapter() if numbers_running else (None, None)

        chosen: SpreadsheetAdapter | None = None
        if excel_adapter is not None and numbers_adapter is not None:
            if self._last_supported_app == "numbers":
                chosen = numbers_adapter
            else:
                chosen = excel_adapter
        elif excel_adapter is not None:
            chosen = excel_adapter
        elif numbers_adapter is not None:
            chosen = numbers_adapter

        if chosen is not None:
            if chosen.sheet_key != self._active_sheet_key:
                self._reset_sheet_cache()
                self._active_sheet_key = chosen.sheet_key
            self._adapter = chosen
            self._set_mode(chosen.mode_id)
            if force:
                self._ensure_adapter_mapping(chosen)
        else:
            if excel_err:
                self.on_status(f"Excel detection error ({excel_err})")
            if numbers_err:
                self.on_status(f"Numbers detection error ({numbers_err})")
            self._adapter = None
            self._active_sheet_key = None
            self._reset_sheet_cache()
            self._set_mode(MODE_UNIVERSAL)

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
                    app_name = "Excel" if self._mode == MODE_SMART_EXCEL else "Numbers"
                    self.on_status(f"[{self.current_mode_label}] {app_name} busy / check Automation permission: {err}")
                    self.on_tone("amber")
                outcomes.append(outcome)
            else:
                outcome, err = self._execute_universal(entry)
                if outcome == "failed":
                    any_error = True
                    last_error = err
                elif entry.action == ActionType.UPDATE_PREVIOUS_ROW and outcome == "updated":
                    any_flagged = True
                outcomes.append(outcome)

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
    # Header Scanning & Mapping (Smart Excel / Smart Numbers)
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

        current_hash = _hash_top_rows(top_rows)
        if not self._rescan_requested and self._cached_header_hash == current_hash and self._active_mapping is not None:
            return

        self._rescan_requested = False

        if self.resolver is None:
            self._active_mapping = self._default_resolved_columns()
            self._cached_header_hash = current_hash
            self._mapping_blocked = False
            return

        t0 = time.perf_counter()
        outcome = self.resolver.map_columns(top_rows)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        if not outcome.ok or outcome.mapping is None:
            self.on_status(
                f"[{self.current_mode_label}] Header mapping failed ({elapsed_ms:.0f} ms: {outcome.error}); "
                "falling back to config.json column order"
            )
            self._active_mapping = self._default_resolved_columns()
            self._cached_header_hash = current_hash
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
            self._active_mapping = defaults
            self._mapping_blocked = False
            self._cached_next_row = 2
            top_rows = adapter.read_top_rows(5)
            self._cached_header_hash = _hash_top_rows(top_rows)
            return

        if mapping.item is None or mapping.good_qty is None:
            self._mapping_blocked = True
            self._active_mapping = None
            self._cached_header_hash = current_hash
            self.on_status(f"[{self.current_mode_label}] Couldn't find Item/Qty columns")
            return

        header_row = mapping.header_row or 1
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
            expired_col = next_free_col
            next_free_col += 1
            added_headers[expired_col] = "Expired/Damaged"
        if flag_col is None:
            flag_col = next_free_col
            next_free_col += 1
            added_headers[flag_col] = "Flag"

        if added_headers:
            adapter.write_row(header_row, added_headers)
            added_desc = ", ".join(f"{_index_to_col(c)}={name}" for c, name in sorted(added_headers.items()))
            self.on_status(f"[{self.current_mode_label}] Added missing header(s) on row {header_row}: {added_desc}")
            top_rows = adapter.read_top_rows(5)
            current_hash = _hash_top_rows(top_rows)

        self._active_mapping = ResolvedColumns(
            header_row=header_row,
            item=mapping.item,
            good_qty=mapping.good_qty,
            expired_qty=expired_col,
            flag_note=flag_col,
        )
        self._mapping_blocked = False
        self._cached_header_hash = current_hash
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
            item_val = entry.item_name or ""
            good_val = entry.good_qty if entry.good_qty is not None else 0
            exp_val = entry.expired_qty if entry.expired_qty is not None else 0
            flag_val = entry.flag_note or ""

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
            with self._recent_lock:
                self._recent_items.append(
                    {
                        "row": row,
                        "item_name": item_val,
                        "good_qty": good_val,
                        "expired_qty": exp_val,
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

            t0 = time.perf_counter()
            adapter.update_cells(target_row, updates)
            write_ms = (time.perf_counter() - t0) * 1000.0

            with self._recent_lock:
                for item in reversed(self._recent_items):
                    if item["row"] == target_row:
                        if entry.good_qty is not None:
                            item["good_qty"] = entry.good_qty
                        if entry.expired_qty is not None:
                            item["expired_qty"] = entry.expired_qty
                        if entry.needs_verification or entry.flag_note:
                            item["flagged"] = True
                        break
            self.on_status(f"[{label}] Updated row {target_row} in {write_ms:.0f} ms")
            return "updated"

        if entry.action == ActionType.UNDO_LAST:
            if not self._written_rows:
                self.on_status(f"[{label}] Nothing to undo")
                self.on_tone("thud")
                return "skipped"
            row = self._written_rows.pop()
            t0 = time.perf_counter()
            adapter.clear_row(row, [mapping.item, mapping.good_qty, mapping.expired_qty, mapping.flag_note])
            write_ms = (time.perf_counter() - t0) * 1000.0
            if self._cached_next_row is not None and row == self._cached_next_row - 1:
                self._cached_next_row = row
            with self._recent_lock:
                self._recent_items = [it for it in self._recent_items if it["row"] != row]
            self.on_status(f"[{label}] Undid row {row} in {write_ms:.0f} ms")
            return "undone"

        return "skipped"

    # ------------------------------------------------------------------
    # Universal Keystroke Mode (pynput) — fallback only when neither app is open
    # ------------------------------------------------------------------
    def _ensure_universal_countdown(self) -> None:
        if self._universal_countdown_done or self.universal_countdown_s <= 0:
            self._universal_countdown_done = True
            return
        print("Universal Keystroke mode: focus your spreadsheet window now...")
        for sec in range(self.universal_countdown_s, 0, -1):
            print(f"  Typing starts in {sec}...", flush=True)
            time.sleep(1.0)
        self._universal_countdown_done = True

    def _type_text(self, text: str) -> None:
        for ch in text:
            self._keyboard.type(ch)
            if self.keystroke_delay_s > 0:
                time.sleep(self.keystroke_delay_s)

    def _press_key(self, key: Key) -> None:
        self._keyboard.press(key)
        self._keyboard.release(key)
        if self.keystroke_delay_s > 0:
            time.sleep(self.keystroke_delay_s)

    def _type_row(self, item: str, good: str, expired: str, flag: str) -> None:
        self._ensure_universal_countdown()
        self._type_text(item)
        self._press_key(Key.tab)
        self._type_text(good)
        self._press_key(Key.tab)
        self._type_text(expired)
        self._press_key(Key.tab)
        self._type_text(flag)
        self._press_key(Key.enter)

    def _execute_universal(self, entry: Entry) -> tuple[str, str | None]:
        label = self.current_mode_label
        if entry.action == ActionType.UNDO_LAST:
            self.on_status(f"[{label}] Can't undo in Universal mode")
            self.on_tone("thud")
            return "skipped", None

        if entry.action == ActionType.NEW_ROW:
            item_val = entry.item_name or ""
            good_val = entry.good_qty if entry.good_qty is not None else 0
            exp_val = entry.expired_qty if entry.expired_qty is not None else 0
            flag_val = entry.flag_note or ""
            self._type_row(item_val, str(good_val), str(exp_val), flag_val)
            with self._recent_lock:
                row_num = len(self._recent_items) + 2
                self._recent_items.append(
                    {
                        "row": row_num,
                        "item_name": item_val,
                        "good_qty": good_val,
                        "expired_qty": exp_val,
                        "flagged": bool(entry.needs_verification or flag_val),
                    }
                )
            self.on_status(f"[{label}] Typed row: {item_val} ({good_val} good, {exp_val} exp)")
            return "written", None

        if entry.action == ActionType.UPDATE_PREVIOUS_ROW:
            item_val = entry.target_item or ""
            good_val = "" if entry.good_qty is None else str(entry.good_qty)
            exp_val = "" if entry.expired_qty is None else str(entry.expired_qty)
            flag_val = "CORRECTION of earlier row"
            if entry.flag_note:
                flag_val = f"{flag_val} ({entry.flag_note})"
            self._type_row(item_val, good_val, exp_val, flag_val)
            self.on_status(f"[{label}] Typed correction row for {item_val or 'previous item'}")
            return "updated", None

        return "skipped", None
