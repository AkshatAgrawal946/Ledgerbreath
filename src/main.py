"""LedgerBreath entry point (Milestone 1: config, permissions, logging, --dry-run)."""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from pathlib import Path
from typing import Any

# Ensure src/ imports work when invoked as `python src/main.py`
SRC_DIR = Path(__file__).resolve().parent
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from brain_gemini import ActionType, Entry, GeminiResolver  # noqa: E402
from bridge_mac import OSBridge  # noqa: E402
from config import ConfigError, load_config  # noqa: E402
from permissions import check_permissions  # noqa: E402
from session_log import SessionLogger  # noqa: E402
from stt_sarvam import SarvamSTTClient  # noqa: E402


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="LedgerBreath hands-free voice inventory")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Read final transcripts from stdin, run Gemini resolver, and print intended actions.",
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="With --dry-run, execute resolved entries through the OS bridge (Excel or keystrokes).",
    )
    parser.add_argument(
        "--stt-only",
        action="store_true",
        help="Stream mic audio to Sarvam STT and print partials/finals without Gemini or OS bridge.",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Run full pipeline: mic -> Sarvam STT -> Gemini resolver -> OS bridge.",
    )
    parser.add_argument(
        "--no-hud",
        action="store_true",
        help="Run without the macOS floating HUD (headless / terminal mode).",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Optional path to config.json.",
    )
    return parser.parse_args(argv)


def _update_recent_items(
    recent_items: list[dict[str, Any]],
    entry: Entry,
    next_row: int,
) -> int:
    """Simulate row tracking in dry-run so UPDATE_PREVIOUS_ROW / UNDO_LAST have context."""
    if entry.action == ActionType.NEW_ROW:
        recent_items.append(
            {
                "row": next_row,
                "item_name": entry.item_name or "",
                "good_qty": entry.good_qty,
                "expired_qty": entry.expired_qty if entry.expired_qty is not None else 0,
                "flagged": entry.needs_verification,
            }
        )
        return next_row + 1

    if entry.action == ActionType.UPDATE_PREVIOUS_ROW and recent_items:
        target = (entry.target_item or "").strip().lower()
        idx = len(recent_items) - 1
        if target:
            for i in range(len(recent_items) - 1, -1, -1):
                if target in str(recent_items[i]["item_name"]).lower():
                    idx = i
                    break
        if entry.good_qty is not None:
            recent_items[idx]["good_qty"] = entry.good_qty
        if entry.expired_qty is not None:
            recent_items[idx]["expired_qty"] = entry.expired_qty
        if entry.needs_verification:
            recent_items[idx]["flagged"] = True
        return next_row

    if entry.action == ActionType.UNDO_LAST and recent_items:
        recent_items.pop()
        return max(2, next_row - 1)

    return next_row


def run_dry_run(config_path: Path | None, *, no_hud: bool, execute: bool = False) -> int:
    """Run stdin -> Gemini resolver -> stdout JSON (and OS bridge when --execute is set)."""
    try:
        cfg = load_config(config_path, require_sarvam=False, require_gemini=True)
    except ConfigError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    perm = check_permissions(check_mic=not no_hud)
    if not perm.all_ok:
        print(perm.format_instructions(), file=sys.stderr)
    else:
        print("[OK] Startup permission check passed.")

    logger = SessionLogger()
    resolver = GeminiResolver(
        api_key=cfg.gemini_api_key,
        model=cfg.gemini_model,
        keyterms=cfg.keyterms,
    )

    bridge: OSBridge | None = None
    if execute:
        bridge = OSBridge(
            columns=cfg.columns,
            logger=logger,
            resolver=resolver,
            keystroke_delay_ms=cfg.keystroke_delay_ms,
            on_status=lambda s: print(f"[BRIDGE] {s}"),
            on_tone=lambda t: print(f"[TONE]   {t}"),
        )
        bridge.start()

    recent_items: list[dict[str, Any]] = []
    next_row = 2

    mode_label = f"--dry-run --execute ({bridge.current_mode})" if bridge else "--dry-run (print-only)"
    print(
        f"LedgerBreath {mode_label} ready (model={cfg.gemini_model}, log={logger.log_path}).\n"
        "Type a transcript per line and press Enter (type 'rescan' to re-scan headers, Ctrl+D to quit)."
    )

    try:
        for raw_line in sys.stdin:
            transcript = raw_line.strip()
            if not transcript:
                continue
            if transcript.lower() == "rescan" and bridge is not None:
                bridge.request_rescan()
                print("[BRIDGE] Header rescan requested for next write.")
                continue

            utterance_id = logger.log_raw(transcript)
            context_items = bridge.get_recent_items() if bridge else recent_items
            t0 = time.perf_counter()
            outcome = resolver.resolve(transcript, context_items)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0

            if not outcome.ok or outcome.result is None:
                logger.log_outcome(
                    utterance_id,
                    transcript,
                    parsed_result=None,
                    outcome="saved_to_log_only",
                    error=outcome.error,
                )
                print(f"[AMBER] Saved to log only ({elapsed_ms:.0f} ms): {outcome.error}")
                continue

            parsed_dict = outcome.result.model_dump(mode="json")
            print(f"[{elapsed_ms:.0f} ms] {json.dumps(parsed_dict, indent=2, ensure_ascii=False)}")

            if bridge is not None:
                bridge.enqueue(utterance_id, transcript, outcome.result)
                bridge.wait_until_idle()
            else:
                logger.log_outcome(
                    utterance_id,
                    transcript,
                    parsed_result=parsed_dict,
                    outcome="dry_run_printed",
                )
                for entry in outcome.result.entries:
                    next_row = _update_recent_items(recent_items, entry, next_row)
                    print(f"  -> DRY-RUN ACTION: {entry.model_dump(mode='json')}")
    finally:
        if bridge is not None:
            bridge.stop()

    return 0


def run_stt_only(config_path: Path | None) -> int:
    """Milestone 2: Mic -> Sarvam STT streaming, printing partials/finals and logging finals."""
    try:
        cfg = load_config(config_path, require_sarvam=True, require_gemini=False)
    except ConfigError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    perm = check_permissions(check_mic=True)
    if not perm.all_ok:
        print(perm.format_instructions(), file=sys.stderr)
        if not perm.microphone_ok:
            return 1
    else:
        print("[OK] Startup permission check passed.")

    logger = SessionLogger()
    print_lock = threading.Lock()
    fatal_event = threading.Event()
    last_partial_len = 0

    def _clear_partial_line() -> None:
        nonlocal last_partial_len
        if last_partial_len > 0:
            sys.stdout.write("\r" + (" " * (last_partial_len + 12)) + "\r")
            sys.stdout.flush()
            last_partial_len = 0

    def on_partial(text: str) -> None:
        nonlocal last_partial_len
        with print_lock:
            msg = f"[PARTIAL] {text}"
            pad = max(0, last_partial_len - len(msg))
            sys.stdout.write("\r" + msg + (" " * pad))
            sys.stdout.flush()
            last_partial_len = len(msg)

    def on_final(text: str) -> None:
        if not text.strip():
            return
        logger.log_raw(text)
        with print_lock:
            _clear_partial_line()
            print(f"[FINAL]   {text}")

    def on_status(status: str) -> None:
        with print_lock:
            _clear_partial_line()
            print(f"[STATUS]  {status}")

    def on_error(msg: str, is_fatal: bool) -> None:
        with print_lock:
            _clear_partial_line()
            print(f"[ERROR]   {msg}", file=sys.stderr)
        if is_fatal:
            fatal_event.set()

    stt = SarvamSTTClient(
        api_key=cfg.sarvam_api_key,
        language_code=cfg.language_code,
        mode=cfg.stt_mode,
        silence_duration_ms=cfg.silence_duration_ms,
        keyterms=cfg.keyterms,
        on_partial=on_partial,
        on_final=on_final,
        on_status=on_status,
        on_error=on_error,
    )

    print(
        f"LedgerBreath --stt-only ready (lang={cfg.language_code}, log={logger.log_path}).\n"
        "Speak Hindi, English, or Hinglish. Press 'p'+Enter to Pause/Resume, 'q'+Enter or Ctrl+C to quit."
    )
    stt.start()

    try:
        while not fatal_event.is_set():
            if sys.stdin.isatty():
                line = sys.stdin.readline()
                if not line:
                    break
                cmd = line.strip().lower()
                if cmd == "p":
                    stt.toggle_paused()
                elif cmd == "rescan":
                    bridge.request_rescan()
                    _safe_print("[BRIDGE]  Header rescan requested.")
                elif cmd == "q":
                    break
            else:
                fatal_event.wait(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        stt.stop()
        with print_lock:
            _clear_partial_line()
            print("Stopped.")

    return 1 if fatal_event.is_set() else 0


def run_live(config_path: Path | None, *, no_hud: bool) -> int:
    """Milestone 3: Mic -> Sarvam STT -> Gemini resolver -> OS bridge (headless)."""
    if not no_hud:
        print("[INFO] HUD is Milestone 4; running in terminal (--no-hud) mode.")

    try:
        cfg = load_config(config_path, require_sarvam=True, require_gemini=True)
    except ConfigError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    perm = check_permissions(check_mic=True)
    if not perm.all_ok:
        print(perm.format_instructions(), file=sys.stderr)
        if not perm.microphone_ok:
            return 1
    else:
        print("[OK] Startup permission check passed.")

    logger = SessionLogger()
    resolver = GeminiResolver(
        api_key=cfg.gemini_api_key,
        model=cfg.gemini_model,
        keyterms=cfg.keyterms,
    )
    print_lock = threading.Lock()
    fatal_event = threading.Event()
    last_partial_len = 0

    def _clear_partial_line() -> None:
        nonlocal last_partial_len
        if last_partial_len > 0:
            sys.stdout.write("\r" + (" " * (last_partial_len + 12)) + "\r")
            sys.stdout.flush()
            last_partial_len = 0

    def _safe_print(msg: str, *, err: bool = False) -> None:
        with print_lock:
            _clear_partial_line()
            print(msg, file=sys.stderr if err else sys.stdout)

    bridge = OSBridge(
        columns=cfg.columns,
        logger=logger,
        resolver=resolver,
        keystroke_delay_ms=cfg.keystroke_delay_ms,
        on_status=lambda s: _safe_print(f"[BRIDGE]  {s}"),
        on_tone=lambda t: _safe_print(f"[TONE]    {t}"),
    )
    bridge.start()

    import queue as _queue

    final_queue: _queue.Queue[tuple[str, str] | None] = _queue.Queue()

    def _resolver_worker() -> None:
        while True:
            item = final_queue.get()
            if item is None:
                final_queue.task_done()
                break
            utterance_id, transcript = item
            try:
                outcome = resolver.resolve(transcript, bridge.get_recent_items())
                if not outcome.ok or outcome.result is None:
                    logger.log_outcome(
                        utterance_id,
                        transcript,
                        parsed_result=None,
                        outcome="saved_to_log_only",
                        error=outcome.error,
                    )
                    _safe_print(f"[AMBER]   Saved to log only: {outcome.error}")
                else:
                    bridge.enqueue(utterance_id, transcript, outcome.result)
            except Exception as exc:
                logger.log_outcome(
                    utterance_id,
                    transcript,
                    parsed_result=None,
                    outcome="saved_to_log_only",
                    error=f"{type(exc).__name__}: {exc}",
                )
                _safe_print(f"[AMBER]   Saved to log only: {exc}")
            finally:
                final_queue.task_done()

    resolver_thread = threading.Thread(target=_resolver_worker, name="gemini-resolver", daemon=True)
    resolver_thread.start()

    def on_partial(text: str) -> None:
        nonlocal last_partial_len
        with print_lock:
            msg = f"[PARTIAL] {text}"
            pad = max(0, last_partial_len - len(msg))
            sys.stdout.write("\r" + msg + (" " * pad))
            sys.stdout.flush()
            last_partial_len = len(msg)

    def on_final(text: str) -> None:
        if not text.strip():
            return
        utterance_id = logger.log_raw(text)
        _safe_print(f"[FINAL]   {text}")
        final_queue.put((utterance_id, text))

    def on_error(msg: str, is_fatal: bool) -> None:
        _safe_print(f"[ERROR]   {msg}", err=True)
        if is_fatal:
            fatal_event.set()

    stt = SarvamSTTClient(
        api_key=cfg.sarvam_api_key,
        language_code=cfg.language_code,
        mode=cfg.stt_mode,
        silence_duration_ms=cfg.silence_duration_ms,
        keyterms=cfg.keyterms,
        on_partial=on_partial,
        on_final=on_final,
        on_status=lambda s: _safe_print(f"[STT]     {s}"),
        on_error=on_error,
    )

    print(
        f"LedgerBreath --live ready (model={cfg.gemini_model}, stt={cfg.stt_mode}, bridge={bridge.current_mode}).\n"
        "Press 'p'+Enter to Pause/Resume, 'q'+Enter or Ctrl+C to quit."
    )
    stt.start()

    try:
        while not fatal_event.is_set():
            if sys.stdin.isatty():
                line = sys.stdin.readline()
                if not line:
                    break
                cmd = line.strip().lower()
                if cmd == "p":
                    stt.toggle_paused()
                elif cmd == "rescan":
                    bridge.request_rescan()
                    _safe_print("[BRIDGE]  Header rescan requested.")
                elif cmd == "q":
                    break
            else:
                fatal_event.wait(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        stt.stop()
        final_queue.put(None)
        resolver_thread.join(timeout=5.0)
        bridge.wait_until_idle()
        bridge.stop()
        _safe_print("Stopped.")

    return 1 if fatal_event.is_set() else 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.dry_run:
        return run_dry_run(args.config, no_hud=args.no_hud, execute=args.execute)
    if args.stt_only:
        return run_stt_only(args.config)
    if args.live:
        return run_live(args.config, no_hud=args.no_hud)

    print(
        "Use --dry-run [--execute], --stt-only, or --live --no-hud. "
        "Example: python src/main.py --dry-run --execute --no-hud"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
