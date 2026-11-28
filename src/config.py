"""Configuration and environment loading for LedgerBreath."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.json"


@dataclass(frozen=True)
class ColumnMapping:
    """Spreadsheet column letters for each field."""

    item: str = "A"
    good: str = "B"
    expired: str = "C"
    flag: str = "D"


@dataclass(frozen=True)
class AppConfig:
    """Validated application configuration loaded from config.json and .env."""

    language_code: str = "hi-IN"
    stt_mode: str = "translit"
    columns: ColumnMapping = field(default_factory=ColumnMapping)
    keystroke_delay_ms: int = 15
    silence_duration_ms: int = 1200
    hotkey: str = "<ctrl>+<alt>+l"
    keyterms: list[str] = field(default_factory=list)
    sarvam_api_key: str = ""
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    data_dir: Path = PROJECT_ROOT
    port: int = 3000


class ConfigError(RuntimeError):
    """Raised when configuration or required API keys are missing/invalid."""


def _parse_columns(raw: dict) -> ColumnMapping:
    cols_raw = raw.get("columns", {})
    return ColumnMapping(
        item=str(cols_raw.get("item", "A")),
        good=str(cols_raw.get("good", "B")),
        expired=str(cols_raw.get("expired", "C")),
        flag=str(cols_raw.get("flag", "D")),
    )


def _resolve_data_dir() -> Path:
    raw_dir = os.getenv("DATA_DIR", "").strip()
    return Path(raw_dir) if raw_dir else PROJECT_ROOT


def _resolve_port(*, strict: bool) -> int:
    raw_port = os.getenv("PORT", "").strip()
    if not raw_port:
        return 3000
    try:
        return int(raw_port)
    except ValueError as exc:
        if strict:
            raise ConfigError(f"Invalid PORT environment variable: {raw_port!r}") from exc
        return 3000


def load_config(
    config_path: Path | None = None,
    *,
    require_sarvam: bool = True,
    require_gemini: bool = True,
) -> AppConfig:
    """Load .env and config.json, failing fast if required API keys are missing."""
    load_dotenv(PROJECT_ROOT / ".env")

    path = config_path or DEFAULT_CONFIG_PATH
    if not path.exists():
        raise ConfigError(f"Config file not found: {path}")

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Invalid JSON in {path}: {exc}") from exc

    columns = _parse_columns(raw)

    sarvam_key = os.getenv("SARVAM_API_KEY", "").strip()
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    gemini_model = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"

    missing: list[str] = []
    if require_gemini and not gemini_key:
        missing.append("GEMINI_API_KEY")
    if require_sarvam and not sarvam_key:
        missing.append("SARVAM_API_KEY")

    if missing:
        keys = ", ".join(missing)
        raise ConfigError(
            f"Missing required environment variable(s): {keys}. "
            f"Copy .env.example to .env and set them before running."
        )

    return AppConfig(
        language_code=str(raw.get("language_code", "hi-IN")),
        stt_mode=str(raw.get("stt_mode", "translit")),
        columns=columns,
        keystroke_delay_ms=int(raw.get("keystroke_delay_ms", 15)),
        silence_duration_ms=int(raw.get("silence_duration_ms", 1200)),
        hotkey=str(raw.get("hotkey", "<ctrl>+<alt>+l")),
        keyterms=[str(t) for t in raw.get("keyterms", [])],
        sarvam_api_key=sarvam_key,
        gemini_api_key=gemini_key,
        gemini_model=gemini_model,
        data_dir=_resolve_data_dir(),
        port=_resolve_port(strict=True),
    )


def load_config_lenient(config_path: Path | None = None) -> AppConfig:
    """Load .env (if present) and config.json (or defaults), allowing missing API keys."""
    load_dotenv(PROJECT_ROOT / ".env")

    path = config_path or DEFAULT_CONFIG_PATH
    raw: dict = {}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                raw = loaded
        except (json.JSONDecodeError, OSError):
            raw = {}

    columns = _parse_columns(raw)
    sarvam_key = os.getenv("SARVAM_API_KEY", "").strip()
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    gemini_model = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"

    return AppConfig(
        language_code=str(raw.get("language_code", "hi-IN")),
        stt_mode=str(raw.get("stt_mode", "translit")),
        columns=columns,
        keystroke_delay_ms=int(raw.get("keystroke_delay_ms", 15)),
        silence_duration_ms=int(raw.get("silence_duration_ms", 1200)),
        hotkey=str(raw.get("hotkey", "<ctrl>+<alt>+l")),
        keyterms=[str(t) for t in raw.get("keyterms", [])],
        sarvam_api_key=sarvam_key,
        gemini_api_key=gemini_key,
        gemini_model=gemini_model,
        data_dir=_resolve_data_dir(),
        port=_resolve_port(strict=False),
    )
