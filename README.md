# LedgerBreath

Hands-free voice & transcript inventory assistant for spreadsheets.

## Run with Docker

```bash
git clone <repo-url> && cd LedgerBreath
docker compose up --build
# Open http://localhost:3000
```

- **No-key mode:** Starts cleanly with no `.env` or API keys. Clear banners show that `GEMINI_API_KEY` and `SARVAM_API_KEY` are not set, the browser mic is disabled, and the text input works immediately using the deterministic English/Hinglish **Offline rules** parser against the live in-memory sheet (including "Load messy sheet" header mapping and undo/update).
- **With keys:** Copy `.env.example` to `.env` and add `GEMINI_API_KEY` (enables Gemini semantic resolution + column mapping) and/or `SARVAM_API_KEY` (enables live browser microphone streaming via Sarvam `saaras:v4`).
- **Mac-only native app (`python src/main.py`):** Adds direct background writes to Microsoft Excel (`xlwings`) and Apple Numbers (`osascript`), a global hotkey, Universal Keystroke fallback (`pynput`), and macOS permissions/HUD support.
