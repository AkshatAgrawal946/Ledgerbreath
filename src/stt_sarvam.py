"""Stage 1: Sarvam real-time STT streaming (portable SarvamStream + Mac sounddevice wrapper)."""

from __future__ import annotations

import asyncio
import base64
import json
import queue
import threading
import time
from typing import TYPE_CHECKING, Any, Callable

from sarvamai import AsyncSarvamAI, RealtimeAudioInput, RealtimeEnd, RealtimePing
from websockets.exceptions import ConnectionClosed

if TYPE_CHECKING:
    import numpy as np
    import sounddevice as sd

TARGET_SAMPLE_RATE = 16000
BLOCK_DURATION_MS = 100
TARGET_BLOCK_SAMPLES = int(TARGET_SAMPLE_RATE * BLOCK_DURATION_MS / 1000)
MAX_CHUNK_BYTES = TARGET_SAMPLE_RATE * 2 * 400 // 1000  # 400 ms safety cap (< 500 ms limit)
PING_INTERVAL_S = 20.0
FATAL_CODES = {1003, 4000}


class _ReconnectableError(Exception):
    """Raised when the Sarvam WebSocket should reconnect with backoff."""


def resample_int16(pcm: "np.ndarray", src_rate: int, dst_rate: int = TARGET_SAMPLE_RATE) -> "np.ndarray":
    """Resample mono int16 PCM from src_rate to dst_rate using linear interpolation."""
    import numpy as np

    if src_rate == dst_rate or len(pcm) == 0:
        return pcm
    ratio = dst_rate / float(src_rate)
    out_len = max(1, int(round(len(pcm) * ratio)))
    x_old = np.linspace(0.0, 1.0, num=len(pcm), endpoint=False)
    x_new = np.linspace(0.0, 1.0, num=out_len, endpoint=False)
    interpolated = np.interp(x_new, x_old, pcm.astype(np.float32))
    return np.clip(np.rint(interpolated), -32768, 32767).astype(np.int16)


def format_keyterms(keyterms: list[str]) -> str | None:
    """Encode up to 50 keyterms (max 64 chars each) as a JSON list string."""
    cleaned = [t.strip()[:64] for t in keyterms if t.strip()][:50]
    if not cleaned:
        return None
    return json.dumps(cleaned, ensure_ascii=False)


class SarvamStream:
    """Portable asyncio WebSocket client for Sarvam saaras:v4 real-time STT."""

    def __init__(
        self,
        api_key: str,
        language_code: str = "hi-IN",
        mode: str = "translit",
        silence_duration_ms: int = 1200,
        keyterms: list[str] | None = None,
        on_partial: Callable[[str], None] | None = None,
        on_final: Callable[[str], None] | None = None,
        on_status: Callable[[str], None] | None = None,
        on_error: Callable[[str, bool], None] | None = None,
    ) -> None:
        self.api_key = api_key.strip()
        self.language_code = language_code
        self.mode = mode
        self.silence_duration_ms = silence_duration_ms
        self.keyterms = keyterms or []

        self.on_partial = on_partial or (lambda _t: None)
        self.on_final = on_final or (lambda _t: None)
        self.on_status = on_status or (lambda _s: None)
        self.on_error = on_error or (lambda _m, _f: None)

        self._audio_queue: queue.Queue[bytes] = queue.Queue(maxsize=100)
        self._stop_event = threading.Event()
        self._paused_event = threading.Event()

    @property
    def is_paused(self) -> bool:
        return self._paused_event.is_set()

    def set_paused(self, paused: bool) -> None:
        if paused:
            self._paused_event.set()
            self.drain_audio_queue()
            self.on_status("Paused (keepalive ping every 20s)")
        else:
            self.drain_audio_queue()
            self._paused_event.clear()
            self.on_status("Listening")

    def drain_audio_queue(self) -> None:
        while True:
            try:
                self._audio_queue.get_nowait()
            except queue.Empty:
                break

    def push_audio(self, pcm_bytes: bytes) -> None:
        """Enqueue 16 kHz mono int16 PCM audio bytes (thread-safe)."""
        if self._stop_event.is_set() or self._paused_event.is_set() or not pcm_bytes:
            return
        try:
            self._audio_queue.put_nowait(pcm_bytes)
        except queue.Full:
            try:
                self._audio_queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self._audio_queue.put_nowait(pcm_bytes)
            except queue.Full:
                pass

    def reset(self, *, start_paused: bool = False) -> None:
        """Reset stop/pause state before starting a run loop."""
        self._stop_event.clear()
        self.drain_audio_queue()
        if start_paused:
            self._paused_event.set()
        else:
            self._paused_event.clear()

    def request_stop(self) -> None:
        """Signal the streaming loop to end cleanly."""
        self._stop_event.set()

    async def run(self) -> None:
        """Connect to Sarvam STT WebSocket and stream until stopped or fatal error."""
        if not self.api_key:
            self.on_error("SARVAM_API_KEY not set", True)
            self._stop_event.set()
            return

        backoff_s = 1
        client = AsyncSarvamAI(api_subscription_key=self.api_key)
        encoded_keyterms = format_keyterms(self.keyterms)

        while not self._stop_event.is_set():
            connect_kwargs: dict[str, Any] = {
                "language_code": self.language_code,
                "model": "saaras:v4",
                "mode": self.mode,
                "stream_type": "fast",
                "endpointing": "vad",
                "encoding": "linear16",
                "sample_rate": str(TARGET_SAMPLE_RATE),
                "silence_duration_ms": str(self.silence_duration_ms),
            }
            if encoded_keyterms is not None:
                connect_kwargs["keyterms"] = encoded_keyterms

            try:
                self.on_status("Connecting to Sarvam STT...")
                async with client.speech_to_text_realtime_streaming.connect(**connect_kwargs) as ws:
                    backoff_s = 1
                    self.on_status("Paused (keepalive ping every 20s)" if self.is_paused else "Listening")
                    await self._session_tasks(ws)
            except ConnectionClosed as exc:
                code = exc.code
                if code in FATAL_CODES:
                    self.on_error(f"Sarvam WebSocket closed ({code}): {exc.reason or 'fatal error'}", True)
                    self._stop_event.set()
                    return
                self.on_status(f"WebSocket closed ({code}); reconnecting in {backoff_s}s...")
            except _ReconnectableError as exc:
                self.on_status(f"{exc}; reconnecting in {backoff_s}s...")
            except Exception as exc:
                if self._stop_event.is_set():
                    return
                self.on_status(f"Connection error ({type(exc).__name__}: {exc}); reconnecting in {backoff_s}s...")

            if self._stop_event.is_set():
                return
            await asyncio.sleep(backoff_s)
            backoff_s = min(30, backoff_s * 2)

    async def _session_tasks(self, ws: object) -> None:
        sender = asyncio.create_task(self._sender_loop(ws))
        receiver = asyncio.create_task(self._receiver_loop(ws))
        done, pending = await asyncio.wait({sender, receiver}, return_when=asyncio.FIRST_EXCEPTION)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        for task in done:
            exc = task.exception()
            if exc is not None:
                raise exc

    async def _sender_loop(self, ws: object) -> None:
        last_ping = time.monotonic()
        while not self._stop_event.is_set():
            if self._paused_event.is_set():
                self.drain_audio_queue()
                now = time.monotonic()
                if now - last_ping >= PING_INTERVAL_S:
                    await ws.send_realtime_ping(RealtimePing())
                    last_ping = now
                await asyncio.sleep(0.1)
                continue

            try:
                pcm_bytes = self._audio_queue.get_nowait()
            except queue.Empty:
                now = time.monotonic()
                if now - last_ping >= PING_INTERVAL_S:
                    await ws.send_realtime_ping(RealtimePing())
                    last_ping = now
                await asyncio.sleep(0.02)
                continue

            for offset in range(0, len(pcm_bytes), MAX_CHUNK_BYTES):
                chunk = pcm_bytes[offset : offset + MAX_CHUNK_BYTES]
                b64 = base64.b64encode(chunk).decode("ascii")
                await ws.send_realtime_audio_input(RealtimeAudioInput(audio=b64))
                last_ping = time.monotonic()

        try:
            await ws.send_realtime_end(RealtimeEnd())
        except Exception:
            pass

    async def _receiver_loop(self, ws: object) -> None:
        async for message in ws:
            if self._stop_event.is_set():
                return
            event = getattr(message, "event", None)
            if event == "transcript.partial":
                self.on_partial(getattr(message, "text", "") or "")
            elif event == "transcript.final":
                self.on_final(getattr(message, "text", "") or "")
            elif event == "error":
                code_raw = getattr(message, "code", "") or ""
                msg = getattr(message, "message", "") or ""
                is_fatal = bool(getattr(message, "is_fatal", False))
                if str(code_raw) == "chunk_too_large":
                    self.on_status(f"Ignored non-fatal Sarvam warning: chunk_too_large ({msg})")
                    continue
                if str(code_raw) in {"1003", "4000"}:
                    self.on_error(f"Sarvam error {code_raw}: {msg}", True)
                    self._stop_event.set()
                    return
                if str(code_raw) == "1011" or is_fatal:
                    raise _ReconnectableError(f"Sarvam error {code_raw}: {msg}")
                self.on_error(f"Sarvam warning {code_raw}: {msg}", False)
            elif event == "session.begin":
                self.on_status("Sarvam session started")
            elif event == "pong":
                self.on_status("Keepalive pong received")


class SarvamSTTClient:
    """Mac microphone wrapper around SarvamStream using sounddevice on a background thread."""

    def __init__(
        self,
        api_key: str,
        language_code: str = "hi-IN",
        mode: str = "translit",
        silence_duration_ms: int = 1200,
        keyterms: list[str] | None = None,
        on_partial: Callable[[str], None] | None = None,
        on_final: Callable[[str], None] | None = None,
        on_status: Callable[[str], None] | None = None,
        on_error: Callable[[str, bool], None] | None = None,
    ) -> None:
        self._stream_client = SarvamStream(
            api_key=api_key,
            language_code=language_code,
            mode=mode,
            silence_duration_ms=silence_duration_ms,
            keyterms=keyterms,
            on_partial=on_partial,
            on_final=on_final,
            on_status=on_status,
            on_error=on_error,
        )
        self.on_status = self._stream_client.on_status
        self._mute_lock = threading.Lock()
        self._mute_until_ts = 0.0
        self._stream: "sd.InputStream | None" = None
        self._capture_rate: int = TARGET_SAMPLE_RATE
        self._thread: threading.Thread | None = None

    @property
    def is_paused(self) -> bool:
        return self._stream_client.is_paused

    def set_paused(self, paused: bool) -> None:
        self._stream_client.set_paused(paused)

    def toggle_paused(self) -> bool:
        new_state = not self.is_paused
        self.set_paused(new_state)
        return new_state

    def mute_for(self, duration_seconds: float) -> None:
        """Replace mic frames with silence for duration_seconds (feedback-loop guard)."""
        deadline = time.monotonic() + max(0.0, duration_seconds)
        with self._mute_lock:
            if deadline > self._mute_until_ts:
                self._mute_until_ts = deadline

    def _is_muted(self) -> bool:
        with self._mute_lock:
            return time.monotonic() < self._mute_until_ts

    def _open_mic_stream(self) -> "sd.InputStream":
        import numpy as np
        import sounddevice as sd

        def _callback(indata: "np.ndarray", _frames: int, _time_info: object, status: "sd.CallbackFlags") -> None:
            if status:
                self.on_status(f"Audio warning: {status}")
            if self._stream_client._stop_event.is_set() or self._stream_client.is_paused:
                return
            mono = indata[:, 0] if indata.ndim > 1 else indata
            if self._capture_rate != TARGET_SAMPLE_RATE:
                mono = resample_int16(mono, self._capture_rate, TARGET_SAMPLE_RATE)
            if self._is_muted():
                pcm_bytes = b"\x00" * (len(mono) * 2)
            else:
                pcm_bytes = mono.astype(np.int16, copy=False).tobytes()
            self._stream_client.push_audio(pcm_bytes)

        try:
            stream = sd.InputStream(
                samplerate=TARGET_SAMPLE_RATE,
                channels=1,
                dtype="int16",
                blocksize=TARGET_BLOCK_SAMPLES,
                callback=_callback,
            )
            self._capture_rate = TARGET_SAMPLE_RATE
            return stream
        except Exception:
            device_info = sd.query_devices(kind="input")
            default_rate = int(round(float(device_info.get("default_samplerate", 48000))))
            blocksize = max(256, int(round(default_rate * BLOCK_DURATION_MS / 1000.0)))
            stream = sd.InputStream(
                samplerate=default_rate,
                channels=1,
                dtype="int16",
                blocksize=blocksize,
                callback=_callback,
            )
            self._capture_rate = default_rate
            self.on_status(f"CoreAudio refused 16 kHz; capturing at {default_rate} Hz and resampling to 16 kHz")
            return stream

    def start(self, *, start_paused: bool = False) -> None:
        """Open mic stream and start the single background asyncio STT thread."""
        if self._thread and self._thread.is_alive():
            return
        self._stream_client.reset(start_paused=start_paused)
        self._stream = self._open_mic_stream()
        self._stream.start()
        self._thread = threading.Thread(target=self._run_asyncio_thread, name="sarvam-stt", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Stop streaming and close the microphone stream."""
        self._stream_client.request_stop()
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3.0)

    def _run_asyncio_thread(self) -> None:
        asyncio.run(self._stream_client.run())
