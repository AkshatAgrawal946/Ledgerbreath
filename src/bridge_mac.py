"""macOS Stage 3 Bridge: ExcelAdapter (xlwings), NumbersAdapter (AppleScript), and pynput fallback."""

from __future__ import annotations

import subprocess
import time
from typing import Any, Callable

import psutil
import xlwings as xw
from AppKit import NSWorkspace
from pynput.keyboard import Controller as KeyboardController
from pynput.keyboard import Key

from brain_gemini import ActionType, Entry, GeminiResolver
from bridge_core import (
    MODE_SMART_EXCEL,
    MODE_SMART_NUMBERS,
    MODE_UNIVERSAL,
    OSBridge as CoreOSBridge,
    SpreadsheetAdapter,
    _index_to_col,
    _normalize_top_rows,
)
from config import ColumnMapping as ConfigColumnMapping
from session_log import SessionLogger

EXCEL_BUNDLE_ID = "com.microsoft.Excel"
NUMBERS_BUNDLE_ID = "com.apple.iWork.Numbers"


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


class MacModeProvider:
    """Detects running Excel or Numbers instances on macOS."""

    def __init__(self) -> None:
        self._last_supported_app: str | None = None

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

    def __call__(self, _force: bool) -> tuple[SpreadsheetAdapter | None, list[str]]:
        front = _frontmost_supported_app()
        if front is not None:
            self._last_supported_app = front

        excel_running, numbers_running = _running_app_flags()
        excel_adapter, excel_err = self._detect_excel_adapter() if excel_running else (None, None)
        numbers_adapter, numbers_err = self._detect_numbers_adapter() if numbers_running else (None, None)

        chosen: SpreadsheetAdapter | None = None
        if excel_adapter is not None and numbers_adapter is not None:
            chosen = numbers_adapter if self._last_supported_app == "numbers" else excel_adapter
        elif excel_adapter is not None:
            chosen = excel_adapter
        elif numbers_adapter is not None:
            chosen = numbers_adapter

        msgs: list[str] = []
        if chosen is None:
            if excel_err:
                msgs.append(f"Excel detection error ({excel_err})")
            if numbers_err:
                msgs.append(f"Numbers detection error ({numbers_err})")
        return chosen, msgs


class PynputUniversalExecutor:
    """Fallback keystroke-based spreadsheet writer using pynput."""

    def __init__(self, keystroke_delay_ms: int = 15, universal_countdown_s: int = 3) -> None:
        self.keystroke_delay_s = max(0.0, keystroke_delay_ms / 1000.0)
        self.universal_countdown_s = max(0, universal_countdown_s)
        self._keyboard = KeyboardController()
        self._countdown_done = False

    def reset_countdown(self) -> None:
        self._countdown_done = False

    def _ensure_countdown(self) -> None:
        if self._countdown_done or self.universal_countdown_s <= 0:
            self._countdown_done = True
            return
        print("Universal Keystroke mode: focus your spreadsheet window now...")
        for sec in range(self.universal_countdown_s, 0, -1):
            print(f"  Typing starts in {sec}...", flush=True)
            time.sleep(1.0)
        self._countdown_done = True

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
        self._ensure_countdown()
        self._type_text(item)
        self._press_key(Key.tab)
        self._type_text(good)
        self._press_key(Key.tab)
        self._type_text(expired)
        self._press_key(Key.tab)
        self._type_text(flag)
        self._press_key(Key.enter)

    def __call__(
        self,
        entry: Entry,
        on_status: Callable[[str], None],
        on_tone: Callable[[str], None],
    ) -> tuple[str, str | None]:
        label = "Universal Keystroke"
        if entry.action == ActionType.UNDO_LAST:
            on_status(f"[{label}] Can't undo in Universal mode")
            on_tone("thud")
            return "skipped", None

        if entry.action == ActionType.NEW_ROW:
            item_val = entry.item_name or "?"
            good_val = entry.good_qty if entry.good_qty is not None else 0
            exp_val = entry.expired_qty if entry.expired_qty is not None else 0
            flag_val = entry.flag_note or ("VERIFY: Missing item name" if not entry.item_name else "")
            self._type_row(item_val, str(good_val), str(exp_val), flag_val)
            on_status(f"[{label}] Typed row: {item_val} ({good_val} good, {exp_val} exp)")
            return "written", None

        if entry.action == ActionType.UPDATE_PREVIOUS_ROW:
            item_val = entry.target_item or ""
            good_val = "" if entry.good_qty is None else str(entry.good_qty)
            exp_val = "" if entry.expired_qty is None else str(entry.expired_qty)
            flag_val = "CORRECTION of earlier row"
            if entry.flag_note:
                flag_val = f"{flag_val} ({entry.flag_note})"
            self._type_row(item_val, good_val, exp_val, flag_val)
            on_status(f"[{label}] Typed correction row for {item_val or 'previous item'}")
            return "updated", None

        return "skipped", None


class OSBridge(CoreOSBridge):
    """macOS OSBridge pre-wired with Excel/Numbers detection and pynput fallback."""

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
        self._universal = PynputUniversalExecutor(
            keystroke_delay_ms=keystroke_delay_ms,
            universal_countdown_s=universal_countdown_s,
        )

        def _handle_mode_change(mode: str) -> None:
            if mode == MODE_UNIVERSAL:
                self._universal.reset_countdown()
            if on_mode_change:
                on_mode_change(mode)

        super().__init__(
            columns=columns,
            logger=logger,
            resolver=resolver,
            mode_provider=MacModeProvider(),
            universal_executor=self._universal,
            default_mode=MODE_UNIVERSAL,
            on_mode_change=_handle_mode_change,
            on_status=on_status,
            on_tone=on_tone,
        )
