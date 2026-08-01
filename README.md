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

