"""In-memory SpreadsheetAdapter for the LedgerBreath web console."""

from __future__ import annotations

import threading
from typing import Any

from bridge_core import MODE_WEB, SpreadsheetAdapter


class WebSheetAdapter(SpreadsheetAdapter):
    """Thread-safe in-memory spreadsheet backed by a list of rows."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._version = 1
        self._rows: list[list[Any]] = []
        self._last_written_row: int | None = None
        self._flagged_rows: set[int] = set()
        self.reset()

    @property
    def mode_id(self) -> str:
        return MODE_WEB

    @property
    def sheet_key(self) -> str:
        with self._lock:
            return f"web:sheet:{self._version}"

    def reset(self) -> None:
        """Reset to a clean sheet seeded with the default header row."""
        with self._lock:
            self._version += 1
            self._rows = [["Item", "Good", "Expired/Damaged", "Flag"]]
            self._last_written_row = None
            self._flagged_rows.clear()

    def load_messy_sheet(self) -> None:
        """Load a messy demo sheet with a title banner row and reordered headers."""
        with self._lock:
            self._version += 1
            self._rows = [
                ["Daily Stock Count - Store #4", None, None, None, None, None],
                [],
                ["SKU", "Product", "In Stock", "Rate", "Kharab", "Notes"],
            ]
            self._last_written_row = None
            self._flagged_rows.clear()

    def read_top_rows(self, n: int = 5) -> list[list[Any]]:
        with self._lock:
            out = [list(r[:20]) for r in self._rows[:n]]
            while len(out) < n:
                out.append([])
            return out

    def find_next_row(self, item_col: int, header_row: int) -> int:
        with self._lock:
            last_used = header_row
            for idx in range(header_row, len(self._rows)):
                row = self._rows[idx]
                val = row[item_col] if item_col < len(row) else None
                if val not in (None, ""):
                    last_used = idx + 1
            return last_used + 1

    def _ensure_cell(self, row_idx: int, col_idx: int) -> None:
        while len(self._rows) <= row_idx:
            self._rows.append([])
        while len(self._rows[row_idx]) <= col_idx:
            self._rows[row_idx].append(None)

    def write_row(self, row: int, values_by_col: dict[int, Any]) -> None:
        if not values_by_col:
            return
        with self._lock:
            row_idx = row - 1
            max_col = max(values_by_col.keys())
            self._ensure_cell(row_idx, max_col)
            for col, val in values_by_col.items():
                self._rows[row_idx][col] = val
            self._last_written_row = row
            if any(isinstance(v, str) and v.strip().startswith("VERIFY") for v in values_by_col.values()):
                self._flagged_rows.add(row)

    def update_cells(self, row: int, values_by_col: dict[int, Any]) -> None:
        if not values_by_col:
            return
        with self._lock:
            row_idx = row - 1
            max_col = max(values_by_col.keys())
            self._ensure_cell(row_idx, max_col)
            for col, val in values_by_col.items():
                self._rows[row_idx][col] = val
            self._last_written_row = row
            if any(isinstance(v, str) and v.strip().startswith("VERIFY") for v in values_by_col.values()):
                self._flagged_rows.add(row)

    def clear_row(self, row: int, cols: list[int]) -> None:
        with self._lock:
            row_idx = row - 1
            if 0 <= row_idx < len(self._rows):
                for col in cols:
                    if col < len(self._rows[row_idx]):
                        self._rows[row_idx][col] = None
                # Trim trailing completely empty rows
                while len(self._rows) > 1 and all(v in (None, "") for v in self._rows[-1]):
                    self._rows.pop()
            self._flagged_rows.discard(row)
            if self._last_written_row == row:
                self._last_written_row = None

    def find_target_row(
        self,
        item_col: int,
        header_row: int,
        target_item: str,
        max_row: int,
    ) -> int | None:
        with self._lock:
            needle = target_item.strip().lower()
            end_idx = min(len(self._rows), max_row)
            for idx in range(end_idx - 1, header_row - 1, -1):
                row = self._rows[idx]
                val = str(row[item_col] if item_col < len(row) else "" or "").strip().lower()
                if val and (val == needle or needle in val or val in needle):
                    return idx + 1
            return None

    def snapshot(self) -> dict[str, Any]:
        """Return a JSON-serializable snapshot of the sheet for the web UI."""
        with self._lock:
            max_cols = max((len(r) for r in self._rows), default=4)
            max_cols = max(max_cols, 4)
            padded = [list(r) + [None] * (max_cols - len(r)) for r in self._rows]
            return {
                "rows": padded,
                "last_written_row": self._last_written_row,
                "flagged_rows": sorted(self._flagged_rows),
            }
