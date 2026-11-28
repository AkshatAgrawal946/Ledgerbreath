"""Backward-compatible re-export of portable bridge core and macOS adapters."""

from bridge_core import (  # noqa: F401
    APP_CHECK_INTERVAL_S,
    ADAPTER_RETRY_COUNT,
    ADAPTER_RETRY_DELAY_S,
    HEADER_RECHECK_INTERVAL_S,
    MODE_LABELS,
    MODE_SMART_EXCEL,
    MODE_SMART_NUMBERS,
    MODE_UNIVERSAL,
    MODE_WEB,
    BridgeJob,
    ResolvedColumns,
    SpreadsheetAdapter,
    _col_to_index,
    _hash_top_rows,
    _index_to_col,
    _normalize_top_rows,
)
from bridge_mac import (  # noqa: F401
    EXCEL_BUNDLE_ID,
    NUMBERS_BUNDLE_ID,
    ExcelAdapter,
    MacModeProvider,
    NumbersAdapter,
    OSBridge,
    PynputUniversalExecutor,
    _as_literal,
    _frontmost_supported_app,
    _run_osascript,
    _running_app_flags,
)
