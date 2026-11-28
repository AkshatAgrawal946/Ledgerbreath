"""FastAPI web console for LedgerBreath (portable Linux/Docker + local browser UI)."""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = PROJECT_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from brain_gemini import GeminiResolver  # noqa: E402
from bridge_core import MODE_WEB, OSBridge  # noqa: E402
from config import load_config_lenient  # noqa: E402
from session_log import SessionLogger  # noqa: E402
from stt_sarvam import SarvamStream  # noqa: E402
from web.offline_parser import OfflineResolver  # noqa: E402
from web.sheet_adapter import WebSheetAdapter  # noqa: E402

STATIC_DIR = Path(__file__).resolve().parent / "static"


class TranscriptRequest(BaseModel):
    transcript: str


class EventBroadcaster:
    """Thread-safe WebSocket broadcaster for live UI updates."""

    def __init__(self) -> None:
        self._clients: set[WebSocket] = set()
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None

    def set_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def add(self, ws: WebSocket) -> None:
        with self._lock:
            self._clients.add(ws)

    def remove(self, ws: WebSocket) -> None:
        with self._lock:
            self._clients.discard(ws)

    async def broadcast_async(self, payload: dict[str, Any]) -> None:
        with self._lock:
            targets = list(self._clients)
        if not targets:
            return
        msg = json.dumps(payload, ensure_ascii=False)
        dead: list[WebSocket] = []
        for ws in targets:
            try:
                await ws.send_text(msg)
            except Exception:
                dead.append(ws)
        if dead:
            with self._lock:
                for ws in dead:
                    self._clients.discard(ws)

    def broadcast_threadsafe(self, payload: dict[str, Any]) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        asyncio.run_coroutine_threadsafe(self.broadcast_async(payload), loop)


class WebAppState:
    """Shared runtime state for the web console."""

    def __init__(self) -> None:
        self.cfg = load_config_lenient()
        self.logger = SessionLogger()
        self.adapter = WebSheetAdapter()
        self.broadcaster = EventBroadcaster()
        self.utterance_lock = threading.Lock()

        self.gemini_key_set = bool(self.cfg.gemini_api_key)
        self.sarvam_key_set = bool(self.cfg.sarvam_api_key)

        if self.gemini_key_set:
            self.resolver: GeminiResolver | OfflineResolver = GeminiResolver(
                api_key=self.cfg.gemini_api_key,
                model=self.cfg.gemini_model,
                keyterms=self.cfg.keyterms,
            )
            self.active_resolver = "gemini"
            self.active_resolver_label = "Gemini"
        else:
            self.resolver = OfflineResolver(keyterms=self.cfg.keyterms)
            self.active_resolver = "offline"
            self.active_resolver_label = "Offline rules"

        self.bridge = OSBridge(
            columns=self.cfg.columns,
            logger=self.logger,
            resolver=self.resolver,
            mode_provider=lambda _force: (self.adapter, []),
            default_mode=MODE_WEB,
            on_status=lambda s: self.broadcaster.broadcast_threadsafe({"type": "status", "message": s}),
            on_tone=lambda t: self.broadcaster.broadcast_threadsafe({"type": "tone", "tone": t}),
        )

    def status_payload(self) -> dict[str, Any]:
        mapping = self.bridge.active_mapping
        return {
            "gemini_key_set": self.gemini_key_set,
            "sarvam_key_set": self.sarvam_key_set,
            "active_resolver": self.active_resolver,
            "active_resolver_label": self.active_resolver_label,
            "bridge_mode": self.bridge.current_mode,
            "bridge_mode_label": self.bridge.current_mode_label,
            "mapping": {
                "header_row": mapping.header_row,
                "item": mapping.item,
                "good_qty": mapping.good_qty,
                "expired_qty": mapping.expired_qty,
                "flag_note": mapping.flag_note,
            }
            if mapping
            else None,
            "sheet": self.adapter.snapshot(),
        }

    def process_utterance(self, transcript: str) -> dict[str, Any]:
        """Serialize resolve -> bridge execute so recent_items is always up to date."""
        cleaned = transcript.strip()
        if not cleaned:
            return {"ignored": True, "sheet": self.adapter.snapshot()}

        utterance_id = self.logger.log_raw(cleaned)
        with self.utterance_lock:
            recent = self.bridge.get_recent_items()
            t0 = time.perf_counter()
            outcome = self.resolver.resolve(cleaned, recent)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0

            if not outcome.ok or outcome.result is None:
                self.logger.log_outcome(
                    utterance_id,
                    cleaned,
                    parsed_result=None,
                    outcome="saved_to_log_only",
                    error=outcome.error,
                )
                self.broadcaster.broadcast_threadsafe(
                    {"type": "status", "message": f"Resolver error: {outcome.error}"}
                )
                return {
                    "utterance_id": utterance_id,
                    "transcript": cleaned,
                    "error": outcome.error,
                    "elapsed_ms": round(elapsed_ms, 1),
                    "sheet": self.adapter.snapshot(),
                }

            self.bridge.enqueue(utterance_id, cleaned, outcome.result)
            self.bridge.wait_until_idle()

        sheet_snap = self.adapter.snapshot()
        parsed_dict = outcome.result.model_dump(mode="json")
        self.broadcaster.broadcast_threadsafe(
            {
                "type": "sheet_update",
                "utterance_id": utterance_id,
                "transcript": cleaned,
                "result": parsed_dict,
                "elapsed_ms": round(elapsed_ms, 1),
                "status": self.status_payload(),
            }
        )
        return {
            "utterance_id": utterance_id,
            "transcript": cleaned,
            "result": parsed_dict,
            "elapsed_ms": round(elapsed_ms, 1),
            "sheet": sheet_snap,
        }


state = WebAppState()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    state.broadcaster.set_loop(asyncio.get_running_loop())
    state.bridge.start()
    yield
    state.bridge.stop()


app = FastAPI(title="LedgerBreath Web Console", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/status")
async def api_status() -> JSONResponse:
    return JSONResponse(state.status_payload())


@app.post("/api/transcript")
async def api_transcript(req: TranscriptRequest) -> JSONResponse:
    res = await asyncio.to_thread(state.process_utterance, req.transcript)
    return JSONResponse(res)


@app.post("/api/reset")
async def api_reset() -> JSONResponse:
    with state.utterance_lock:
        state.adapter.reset()
        state.bridge.reset_state()
        state.bridge.request_rescan()
        state.bridge._refresh_mode(force=True)
    payload = state.status_payload()
    await state.broadcaster.broadcast_async({"type": "sheet_update", "status": payload})
    return JSONResponse(payload)


@app.post("/api/demo/messy")
async def api_demo_messy() -> JSONResponse:
    with state.utterance_lock:
        state.adapter.load_messy_sheet()
        state.bridge.reset_state()
        state.bridge.request_rescan()
        state.bridge._refresh_mode(force=True)
    payload = state.status_payload()
    await state.broadcaster.broadcast_async({"type": "sheet_update", "status": payload})
    return JSONResponse(payload)


@app.get("/api/log")
async def api_log() -> JSONResponse:
    path = state.logger.log_path
    if not path.exists():
        return JSONResponse({"entries": []})
    lines = path.read_text(encoding="utf-8").splitlines()[-50:]
    entries: list[dict[str, Any]] = []
    for line in lines:
        if not line.strip():
            continue
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return JSONResponse({"entries": list(reversed(entries))})


@app.websocket("/ws/events")
async def ws_events(ws: WebSocket) -> None:
    await ws.accept()
    state.broadcaster.add(ws)
    try:
        await ws.send_text(json.dumps({"type": "init", "status": state.status_payload()}))
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        state.broadcaster.remove(ws)


@app.websocket("/ws/audio")
async def ws_audio(ws: WebSocket) -> None:
    await ws.accept()
    if not state.sarvam_key_set:
        await ws.send_text(json.dumps({"type": "error", "message": "SARVAM_API_KEY not set", "fatal": True}))
        await ws.close(code=4001)
        return

    loop = asyncio.get_running_loop()

    def _on_partial(text: str) -> None:
        state.broadcaster.broadcast_threadsafe({"type": "partial", "text": text})

    def _on_final(text: str) -> None:
        if not text.strip():
            return
        state.broadcaster.broadcast_threadsafe({"type": "final", "text": text})
        loop.run_in_executor(None, state.process_utterance, text)

    def _on_status(msg: str) -> None:
        state.broadcaster.broadcast_threadsafe({"type": "status", "message": f"[STT] {msg}"})

    def _on_error(msg: str, fatal: bool) -> None:
        state.broadcaster.broadcast_threadsafe({"type": "error", "message": msg, "fatal": fatal})

    stream = SarvamStream(
        api_key=state.cfg.sarvam_api_key,
        language_code=state.cfg.language_code,
        mode=state.cfg.stt_mode,
        silence_duration_ms=state.cfg.silence_duration_ms,
        keyterms=state.cfg.keyterms,
        on_partial=_on_partial,
        on_final=_on_final,
        on_status=_on_status,
        on_error=_on_error,
    )
    stream_task = asyncio.create_task(stream.run())

    try:
        while True:
            data = await ws.receive_bytes()
            stream.push_audio(data)
    except WebSocketDisconnect:
        pass
    finally:
        stream.request_stop()
        try:
            await asyncio.wait_for(stream_task, timeout=3.0)
        except Exception:
            stream_task.cancel()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("web.server:app", host="0.0.0.0", port=state.cfg.port, reload=False)
