"""Append-only JSONL session logger so no spoken count is ever lost."""

from __future__ import annotations

import json
import os
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from config import PROJECT_ROOT

DEFAULT_LOG_PATH = PROJECT_ROOT / "session_log.jsonl"


def resolve_default_log_path() -> Path:
    """Resolve session_log.jsonl path using DATA_DIR env override if set."""
    data_dir = os.getenv("DATA_DIR", "").strip()
    if data_dir:
        return Path(data_dir) / "session_log.jsonl"
    return DEFAULT_LOG_PATH


class SessionLogger:
    """Append-only JSONL logger for raw transcripts, parsed results, and outcomes."""

    def __init__(self, log_path: Path | None = None) -> None:
        self.log_path = log_path or resolve_default_log_path()
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    @staticmethod
    def _now_iso() -> str:
        return datetime.now(timezone.utc).isoformat()

    def _append(self, record: dict[str, Any]) -> None:
        line = json.dumps(record, ensure_ascii=False)
        with self._lock:
            with self.log_path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
                fh.flush()

    def log_raw(self, raw_transcript: str) -> str:
        """Persist raw final transcript before any API call; returns utterance ID."""
        utterance_id = uuid.uuid4().hex[:12]
        self._append(
            {
                "id": utterance_id,
                "timestamp": self._now_iso(),
                "stage": "raw",
                "raw_transcript": raw_transcript,
            }
        )
        return utterance_id

    def log_outcome(
        self,
        utterance_id: str,
        raw_transcript: str,
        parsed_result: dict[str, Any] | None,
        outcome: str,
        error: str | None = None,
    ) -> None:
        """Persist parsed Gemini result and bridge execution outcome."""
        record: dict[str, Any] = {
            "id": utterance_id,
            "timestamp": self._now_iso(),
            "stage": "resolved",
            "raw_transcript": raw_transcript,
            "parsed_result": parsed_result,
            "outcome": outcome,
        }
        if error:
            record["error"] = error
        self._append(record)
