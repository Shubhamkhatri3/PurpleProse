# 🔮 PurpleProse

> *Say too much, type never.*

A pure-Python clone of the WisprFlow-style voice dictation app: speak
naturally anywhere on your desktop, get clean AI-polished text
auto-pasted into whatever app you're using — no Electron, no Node, just
Python end to end.

Same core functionality as the reference app (global hotkey, floating mic,
dictation history, usage analytics, Groq-powered transcription + cleanup),
rebuilt with a **FastAPI** backend and a **CustomTkinter** desktop client,
in a purple theme.

*("Purple prose" is the term for writing that's a little too ornate for
its own good. A voice-typing app that turns your rambling into clean text,
in purple — the name writes itself.)*

## Architecture

```
purpleprose/
├── backend/    FastAPI service — Groq Whisper transcription + LLM cleanup,
│               history & analytics persisted to a local SQLite file
└── desktop/    CustomTkinter desktop client — global hotkey, system tray,
                mic recording, and OS-level auto-paste
```

The desktop client auto-starts the backend as a subprocess the first time
you launch it (checks `/api/v1/health`, spawns `python -m app.serve` if it's
not already up) — no need to run two terminals for normal use.

## How it works

1. Press your hotkey (default **Ctrl+Alt+Space**) or click the mic button.
2. PurpleProse notes which window/app was focused, then records your mic
   via `sounddevice`.
3. Press the hotkey again to stop. The WAV is sent to
   `POST /api/v1/dictation/transcribe`.
4. The backend sends it to **Groq Whisper** for transcription, then runs
   the raw transcript through an **LLM** that strips filler words and
   fixes grammar without changing your meaning.
5. The cleaned text comes back, gets copied to your clipboard, and
   PurpleProse refocuses the app you were in and sends Ctrl+V (Cmd+V on
   macOS) automatically.
6. Every dictation is saved to history; the Analytics tab derives stats
   (words dictated, estimated time saved, speaking WPM) from that history.

## Quick start

### 1. Backend

```bash
cd backend
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python -m app.serve
```
Runs at `http://127.0.0.1:8420`.

Get a free Groq key at https://console.groq.com/keys — you'll paste it
into the desktop app's Settings tab (it's saved server-side).

### 2. Desktop

```bash
cd desktop
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python app.py
```

On first run it'll spin up the backend for you automatically if it isn't
already running. Open **Settings**, paste your Groq key, hit **Save
settings**, then press **Ctrl+Alt+Space** anywhere and start talking.

## Notes / known limitations (good interview talking points)

- **Focus-restore + auto-paste is OS-specific**: Windows uses `pywin32`
  (`SetForegroundWindow` + simulated `Ctrl+V` via the `keyboard` library),
  macOS uses `osascript` + `Cmd+V`, Linux uses `xdotool` (`apt install
  xdotool`). There's no cross-platform OS API for "paste into the last
  app" — this is the same trade-off real dictation tools make.
- **Deprecated-model guard**: Groq periodically retires model names (e.g.
  `llama-3.3-70b-versatile` was replaced by `openai/gpt-oss-120b`). The
  backend normalizes known-deprecated model names before calling Groq so a
  stale saved setting doesn't turn into a silent 502 — worth mentioning if
  you hit one, since it's a real failure mode of this kind of app.
- **Global hotkey libraries need elevated permissions on some platforms**
  (e.g. `keyboard` needs root on Linux, and macOS requires granting
  Accessibility permissions to the terminal/app for hotkeys and simulated
  keystrokes to work).
- The tray icon is generated in-code (a simple purple circle) rather than
  loaded from an asset file — swap in a real `.ico`/`.png` before shipping.
- The Groq API key is stored server-side in one shared settings row rather
  than per-device — fine for personal use, but you'd want per-user auth
  for a multi-user product.
- This was scaffolded from an existing Electron/React voice-dictation
  project's backend logic (same DB schema, same Groq prompt, same API
  shape) — the main port here is desktop/Electron+React → desktop/Python+
  CustomTkinter, which is itself a good "why did you choose X over Y"
  interview story (smaller footprint, single language across the stack,
  vs. Electron's richer UI tooling and bigger install size).

## What to highlight on your resume

- Real-time audio capture → cloud AI pipeline (speech-to-text + LLM
  post-processing) with a local FastAPI backend serving a native desktop
  client.
- OS-level automation: global hotkeys, clipboard control, foreground-window
  tracking, and simulated keystrokes across macOS/Windows/Linux.
- Single-language full stack (Python backend + Python desktop UI) as a
  deliberate architectural choice vs. a heavier Electron/Node setup.
- Local-first data model (SQLite) with an analytics layer derived from raw
  usage data.
