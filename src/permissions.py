"""macOS startup permission checks (Accessibility, Microphone, and guidance)."""

from __future__ import annotations

from dataclasses import dataclass

import sounddevice as sd
from ApplicationServices import AXIsProcessTrusted


@dataclass(frozen=True)
class PermissionStatus:
    """Result of startup macOS permission checks."""

    accessibility_trusted: bool
    microphone_ok: bool
    microphone_error: str | None = None

    @property
    def all_ok(self) -> bool:
        return self.accessibility_trusted and self.microphone_ok

    def missing_items(self) -> list[str]:
        missing: list[str] = []
        if not self.microphone_ok:
            detail = f" ({self.microphone_error})" if self.microphone_error else ""
            missing.append(f"Microphone{detail}")
        if not self.accessibility_trusted:
            missing.append("Accessibility (needed for typing)")
        return missing

    def format_instructions(self) -> str:
        lines = [
            "Permission check notice:",
        ]
        if not self.microphone_ok:
            lines.append(
                f"  - Microphone: failed to open input stream ({self.microphone_error or 'access denied'})."
            )
        if not self.accessibility_trusted:
            lines.append("  - Accessibility: NOT granted (needed for typing keystrokes).")

        lines.extend(
            [
                "",
                "Enable these in System Settings -> Privacy & Security for your terminal app",
                "(Terminal / iTerm / VS Code — permissions belong to the terminal app, not Python):",
                "  1. Microphone",
                "  2. Accessibility (needed for typing)",
                "  3. Input Monitoring (needed for the global hotkey)",
                "  4. Automation -> allow your terminal app to control Microsoft Excel and Numbers",
                "",
                "IMPORTANT: Restart your terminal app after granting Accessibility or Input Monitoring.",
            ]
        )
        return "\n".join(lines)


def check_microphone() -> tuple[bool, str | None]:
    """Attempt to open the default audio input device briefly to verify mic access."""
    try:
        device_info = sd.query_devices(kind="input")
        samplerate = int(device_info.get("default_samplerate", 16000))
        with sd.InputStream(samplerate=samplerate, channels=1, dtype="int16", blocksize=1024):
            pass
        return True, None
    except Exception as exc:
        return False, str(exc)


def check_permissions(*, check_mic: bool = True) -> PermissionStatus:
    """Check Accessibility trust and optionally verify microphone input opens."""
    ax_trusted = bool(AXIsProcessTrusted())
    if check_mic:
        mic_ok, mic_err = check_microphone()
    else:
        mic_ok, mic_err = True, None
    return PermissionStatus(
        accessibility_trusted=ax_trusted,
        microphone_ok=mic_ok,
        microphone_error=mic_err,
    )
