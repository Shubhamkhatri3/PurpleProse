"""
PurpleProse — say too much, type never.

A pure-Python desktop voice-dictation client. Hit the hotkey (or the mic
button), talk, hit it again, and your cleaned-up text lands in your
clipboard and gets auto-pasted into whatever app you were just in.

Talks to a local PurpleProse FastAPI backend (see ../backend) which does the
actual speech-to-text + LLM cleanup via Groq.
"""

import io
import os
import platform
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import customtkinter as ctk
import keyboard
import numpy as np
import pyperclip
import requests
import sounddevice as sd
import soundfile as sf
from PIL import Image, ImageDraw

try:
    import pystray
except ImportError:
    pystray = None

# --------------------------------------------------------------------------
# Config / palette
# --------------------------------------------------------------------------

BACKEND_URL = os.getenv("PP_BACKEND_URL", "http://127.0.0.1:8420")
BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
SAMPLE_RATE = 16000

PURPLE_900 = "#1E1533"
PURPLE_800 = "#241B3D"
PURPLE_700 = "#2E2249"
PURPLE_600 = "#7C3AED"
PURPLE_500 = "#9061F9"
PURPLE_400 = "#C4B5FD"
PINK_ACCENT = "#E879F9"
TEXT_LIGHT = "#EDE9FE"
TEXT_MUTED = "#A79DC9"
DANGER = "#F87171"
SUCCESS = "#34D399"

MODEL_CHOICES = [
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
    "llama-3.1-8b-instant",
    "llama-3.3-70b-versatile",
]

ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("dark-blue")


# --------------------------------------------------------------------------
# Backend lifecycle
# --------------------------------------------------------------------------

def backend_is_up() -> bool:
    try:
        r = requests.get(f"{BACKEND_URL}/api/v1/health", timeout=1)
        return r.status_code == 200
    except requests.RequestException:
        return False


def launch_backend_if_needed(log_fn=print) -> None:
    if backend_is_up():
        log_fn("Backend already running.")
        return

    log_fn("Starting PurpleProse backend...")
    creationflags = 0
    if platform.system() == "Windows":
        creationflags = subprocess.CREATE_NO_WINDOW

    subprocess.Popen(
        [sys.executable, "-m", "app.serve"],
        cwd=str(BACKEND_DIR),
        creationflags=creationflags,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    for _ in range(60):
        if backend_is_up():
            log_fn("Backend is up.")
            return
        time.sleep(0.5)
    log_fn("Backend did not respond in time — check backend/ manually.")


# --------------------------------------------------------------------------
# OS-level focus tracking + paste automation
# --------------------------------------------------------------------------

def capture_foreground_target():
    """Returns an opaque (target, display_name) for whatever window had
    focus right before the user started dictating, so we can paste back
    into it once transcription finishes."""
    system = platform.system()
    try:
        if system == "Windows":
            import win32gui
            hwnd = win32gui.GetForegroundWindow()
            return hwnd, win32gui.GetWindowText(hwnd) or "System"
        if system == "Darwin":
            script = (
                'tell application "System Events" to get name of '
                "first application process whose frontmost is true"
            )
            name = subprocess.run(
                ["osascript", "-e", script], capture_output=True, text=True
            ).stdout.strip()
            return name, name or "System"
        # Linux
        wid = subprocess.run(
            ["xdotool", "getactivewindow"], capture_output=True, text=True
        ).stdout.strip()
        name = "System"
        if wid:
            name = subprocess.run(
                ["xdotool", "getwindowname", wid], capture_output=True, text=True
            ).stdout.strip() or "System"
        return wid, name
    except Exception:
        return None, "System"


def restore_focus_and_paste(target) -> bool:
    """Best-effort: refocus the captured window and send Ctrl/Cmd+V.
    Always returns True/False for whether automation ran; the clipboard
    already has the text either way, so the user can paste manually."""
    system = platform.system()
    try:
        if system == "Windows":
            if target:
                import win32gui
                try:
                    win32gui.SetForegroundWindow(target)
                except Exception:
                    pass
            time.sleep(0.08)
            keyboard.send("ctrl+v")
            return True
        if system == "Darwin":
            if target:
                subprocess.run(
                    ["osascript", "-e", f'tell application "{target}" to activate'],
                    check=False,
                )
            time.sleep(0.08)
            keyboard.send("command+v")
            return True
        # Linux
        if target:
            subprocess.run(["xdotool", "windowactivate", "--sync", str(target)], check=False)
        time.sleep(0.08)
        subprocess.run(["xdotool", "key", "ctrl+v"], check=False)
        return True
    except Exception:
        return False


# --------------------------------------------------------------------------
# API client
# --------------------------------------------------------------------------

class Api:
    @staticmethod
    def get_settings():
        return requests.get(f"{BACKEND_URL}/api/v1/settings", timeout=5).json()

    @staticmethod
    def save_settings(payload):
        return requests.put(f"{BACKEND_URL}/api/v1/settings", json=payload, timeout=5).json()

    @staticmethod
    def get_history():
        return requests.get(f"{BACKEND_URL}/api/v1/history", timeout=5).json()

    @staticmethod
    def add_history(payload):
        return requests.post(f"{BACKEND_URL}/api/v1/history", json=payload, timeout=5).json()

    @staticmethod
    def toggle_favorite(item_id, is_favorite):
        return requests.patch(
            f"{BACKEND_URL}/api/v1/history/{item_id}/favorite",
            json={"isFavorite": is_favorite},
            timeout=5,
        ).json()

    @staticmethod
    def delete_history(item_id):
        return requests.delete(f"{BACKEND_URL}/api/v1/history/{item_id}", timeout=5)

    @staticmethod
    def get_analytics():
        return requests.get(f"{BACKEND_URL}/api/v1/analytics", timeout=5).json()

    @staticmethod
    def transcribe(wav_bytes, settings):
        files = {"audio": ("dictation.wav", wav_bytes, "audio/wav")}
        data = {
            "provider": "Groq",
            "model": settings.get("model", MODEL_CHOICES[0]),
            "language": settings.get("language", "English"),
            "temperature": str(settings.get("temperature", 0.2)),
            "api_key": settings.get("apiKey", ""),
        }
        resp = requests.post(
            f"{BACKEND_URL}/api/v1/dictation/transcribe", files=files, data=data, timeout=120
        )
        if resp.status_code >= 400:
            detail = resp.json().get("detail", resp.text)
            raise RuntimeError(detail)
        return resp.json()


# --------------------------------------------------------------------------
# Audio recorder
# --------------------------------------------------------------------------

class Recorder:
    def __init__(self):
        self._frames = []
        self._stream = None
        self.recording = False

    def _callback(self, indata, frames, time_info, status):
        self._frames.append(indata.copy())

    def start(self):
        self._frames = []
        self.recording = True
        self._stream = sd.InputStream(
            samplerate=SAMPLE_RATE, channels=1, dtype="int16", callback=self._callback
        )
        self._stream.start()

    def stop(self) -> tuple[bytes, float]:
        self.recording = False
        if self._stream:
            self._stream.stop()
            self._stream.close()
            self._stream = None
        if not self._frames:
            return b"", 0.0
        audio = np.concatenate(self._frames, axis=0)
        duration = len(audio) / SAMPLE_RATE
        buffer = io.BytesIO()
        sf.write(buffer, audio, SAMPLE_RATE, format="WAV", subtype="PCM_16")
        return buffer.getvalue(), duration


# --------------------------------------------------------------------------
# Tray icon
# --------------------------------------------------------------------------

def build_tray_image():
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse((2, 2, 62, 62), fill=PURPLE_600)
    draw.ellipse((22, 14, 42, 38), fill="white")
    draw.rounded_rectangle((28, 36, 36, 48), radius=4, fill="white")
    return img


# --------------------------------------------------------------------------
# Main application
# --------------------------------------------------------------------------

class PurpleProseApp(ctk.CTk):
    def __init__(self):
        super().__init__()
        self.title("PurpleProse")
        self.geometry("980x640")
        self.configure(fg_color=PURPLE_900)
        self.minsize(860, 560)

        self.settings = {}
        self.recorder = Recorder()
        self.current_target = (None, "System")
        self.tray_icon = None
        self.hotkey_handle = None

        self._build_layout()
        self._load_settings()
        self._refresh_history()
        self._refresh_analytics()
        self._register_hotkey()

        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ---- layout -----------------------------------------------------

    def _build_layout(self):
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)

        sidebar = ctk.CTkFrame(self, width=210, fg_color=PURPLE_800, corner_radius=0)
        sidebar.grid(row=0, column=0, sticky="nswe")
        sidebar.grid_propagate(False)

        ctk.CTkLabel(
            sidebar, text="🔮 PurpleProse", font=ctk.CTkFont(size=20, weight="bold"), text_color=TEXT_LIGHT
        ).pack(pady=(28, 2), padx=20, anchor="w")
        self.hotkey_label = ctk.CTkLabel(
            sidebar, text="Hotkey: ctrl+alt+space", font=ctk.CTkFont(size=12), text_color=TEXT_MUTED
        )
        self.hotkey_label.pack(pady=(0, 24), padx=20, anchor="w")

        self.nav_buttons = {}
        for name, icon in [("Home", "🎙️"), ("History", "🕘"), ("Analytics", "📊"), ("Settings", "⚙️")]:
            btn = ctk.CTkButton(
                sidebar,
                text=f"  {icon}  {name}",
                anchor="w",
                fg_color="transparent",
                hover_color=PURPLE_700,
                text_color=TEXT_LIGHT,
                font=ctk.CTkFont(size=14),
                height=40,
                command=lambda n=name: self._show_page(n),
            )
            btn.pack(fill="x", padx=12, pady=4)
            self.nav_buttons[name] = btn

        ctk.CTkLabel(sidebar, text="v1.0.0", text_color=TEXT_MUTED, font=ctk.CTkFont(size=11)).pack(
            side="bottom", pady=14
        )

        self.content = ctk.CTkFrame(self, fg_color=PURPLE_900, corner_radius=0)
        self.content.grid(row=0, column=1, sticky="nswe")
        self.content.grid_rowconfigure(0, weight=1)
        self.content.grid_columnconfigure(0, weight=1)

        self.pages = {
            "Home": self._build_home_page(),
            "History": self._build_history_page(),
            "Analytics": self._build_analytics_page(),
            "Settings": self._build_settings_page(),
        }
        for page in self.pages.values():
            page.grid(row=0, column=0, sticky="nswe")

        self._show_page("Home")

    def _show_page(self, name):
        self.pages[name].tkraise()
        for n, btn in self.nav_buttons.items():
            btn.configure(fg_color=PURPLE_700 if n == name else "transparent")
        if name == "History":
            self._refresh_history()
        elif name == "Analytics":
            self._refresh_analytics()

    # ---- Home page ----------------------------------------------------

    def _build_home_page(self):
        page = ctk.CTkFrame(self.content, fg_color=PURPLE_900)
        page.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            page, text="Speak Naturally.", font=ctk.CTkFont(size=28, weight="bold"), text_color=TEXT_LIGHT
        ).grid(row=0, column=0, pady=(40, 4))
        ctk.CTkLabel(
            page,
            text="AI-powered voice typing for every application.",
            font=ctk.CTkFont(size=14),
            text_color=TEXT_MUTED,
        ).grid(row=1, column=0, pady=(0, 30))

        self.mic_button = ctk.CTkButton(
            page,
            text="🎙️",
            width=140,
            height=140,
            corner_radius=70,
            fg_color=PURPLE_600,
            hover_color=PURPLE_500,
            font=ctk.CTkFont(size=42),
            command=self._toggle_recording,
        )
        self.mic_button.grid(row=2, column=0, pady=10)

        self.status_label = ctk.CTkLabel(
            page, text="Idle — click the mic or press your hotkey", text_color=TEXT_MUTED
        )
        self.status_label.grid(row=3, column=0, pady=(8, 20))

        output_card = ctk.CTkFrame(page, fg_color=PURPLE_800, corner_radius=14)
        output_card.grid(row=4, column=0, padx=60, pady=10, sticky="nswe")
        page.grid_rowconfigure(4, weight=1)

        ctk.CTkLabel(
            output_card, text="LATEST OUTPUT", font=ctk.CTkFont(size=11, weight="bold"), text_color=TEXT_MUTED
        ).pack(pady=(16, 6))

        self.output_box = ctk.CTkTextbox(
            output_card, fg_color=PURPLE_800, text_color=TEXT_LIGHT, wrap="word", height=140
        )
        self.output_box.pack(fill="both", expand=True, padx=20, pady=(0, 10))
        self.output_box.insert("1.0", "Your dictation will show up here.")
        self.output_box.configure(state="disabled")

        ctk.CTkButton(
            output_card, text="📋 Copy", width=100, fg_color=PURPLE_600, hover_color=PURPLE_500,
            command=self._copy_output,
        ).pack(pady=(0, 16))

        return page

    def _set_output(self, text):
        self.output_box.configure(state="normal")
        self.output_box.delete("1.0", "end")
        self.output_box.insert("1.0", text)
        self.output_box.configure(state="disabled")

    def _copy_output(self):
        pyperclip.copy(self.output_box.get("1.0", "end").strip())

    def _set_status(self, text, color=None):
        self.status_label.configure(text=text, text_color=color or TEXT_MUTED)

    # ---- recording flow ------------------------------------------------

    def _toggle_recording(self):
        if not self.recorder.recording:
            self.current_target = capture_foreground_target()
            self.recorder.start()
            self.mic_button.configure(fg_color=DANGER, hover_color="#DC2626")
            self._set_status("● Listening... press again to stop", PINK_ACCENT)
        else:
            wav_bytes, duration = self.recorder.stop()
            self.mic_button.configure(fg_color=PURPLE_600, hover_color=PURPLE_500)
            self._set_status("Transcribing...", TEXT_MUTED)
            if not wav_bytes:
                self._set_status("Didn't catch any audio — try again.", DANGER)
                return
            threading.Thread(
                target=self._process_recording, args=(wav_bytes, duration), daemon=True
            ).start()

    def _process_recording(self, wav_bytes, duration):
        try:
            result = Api.transcribe(wav_bytes, self.settings)
            text = result["text"]
            target, app_name = self.current_target
            self.after(0, self._set_output, text)
            pyperclip.copy(text)
            restore_focus_and_paste(target)
            Api.add_history(
                {
                    "text": text,
                    "durationSeconds": max(int(duration), 1),
                    "wordsCount": len(text.split()),
                    "appName": app_name,
                }
            )
            self.after(0, self._set_status, "✓ Pasted & saved to history", SUCCESS)
            self.after(0, self._refresh_history)
            self.after(0, self._refresh_analytics)
        except Exception as error:
            self.after(0, self._set_status, f"Error: {error}", DANGER)

    # ---- History page ---------------------------------------------------

    def _build_history_page(self):
        page = ctk.CTkFrame(self.content, fg_color=PURPLE_900)
        page.grid_columnconfigure(0, weight=1)
        page.grid_rowconfigure(1, weight=1)

        header = ctk.CTkFrame(page, fg_color="transparent")
        header.grid(row=0, column=0, sticky="we", padx=30, pady=(24, 10))
        ctk.CTkLabel(header, text="Dictation History", font=ctk.CTkFont(size=22, weight="bold"), text_color=TEXT_LIGHT).pack(side="left")
        ctk.CTkButton(header, text="↻ Refresh", width=90, fg_color=PURPLE_600, hover_color=PURPLE_500, command=self._refresh_history).pack(side="right")

        self.history_list = ctk.CTkScrollableFrame(page, fg_color=PURPLE_900)
        self.history_list.grid(row=1, column=0, sticky="nswe", padx=30, pady=(0, 20))
        self.history_list.grid_columnconfigure(0, weight=1)

        return page

    def _refresh_history(self):
        try:
            items = Api.get_history()
        except requests.RequestException:
            return
        for widget in self.history_list.winfo_children():
            widget.destroy()
        if not items:
            ctk.CTkLabel(self.history_list, text="No dictations yet.", text_color=TEXT_MUTED).grid(row=0, column=0, pady=20)
            return
        for i, item in enumerate(items):
            row = ctk.CTkFrame(self.history_list, fg_color=PURPLE_800, corner_radius=10)
            row.grid(row=i, column=0, sticky="we", pady=5)
            row.grid_columnconfigure(0, weight=1)

            preview = item["text"] if len(item["text"]) <= 160 else item["text"][:160] + "…"
            ctk.CTkLabel(row, text=preview, text_color=TEXT_LIGHT, justify="left", anchor="w", wraplength=560).grid(
                row=0, column=0, sticky="we", padx=16, pady=(10, 2)
            )
            meta = f'{item["timestamp"]} · {item["appName"]} · {item["wordsCount"]} words'
            ctk.CTkLabel(row, text=meta, text_color=TEXT_MUTED, font=ctk.CTkFont(size=11), anchor="w").grid(
                row=1, column=0, sticky="we", padx=16, pady=(0, 10)
            )
            star = "★" if item["isFavorite"] else "☆"
            ctk.CTkButton(
                row, text=star, width=36, fg_color="transparent", hover_color=PURPLE_700, text_color=PINK_ACCENT,
                command=lambda i=item: self._toggle_favorite(i),
            ).grid(row=0, column=1, rowspan=2, padx=6)
            ctk.CTkButton(
                row, text="🗑", width=36, fg_color="transparent", hover_color=PURPLE_700, text_color=DANGER,
                command=lambda i=item: self._delete_history_item(i),
            ).grid(row=0, column=2, rowspan=2, padx=(0, 12))

    def _toggle_favorite(self, item):
        try:
            Api.toggle_favorite(item["id"], not item["isFavorite"])
        except requests.RequestException:
            pass
        self._refresh_history()

    def _delete_history_item(self, item):
        try:
            Api.delete_history(item["id"])
        except requests.RequestException:
            pass
        self._refresh_history()
        self._refresh_analytics()

    # ---- Analytics page ---------------------------------------------------

    def _build_analytics_page(self):
        page = ctk.CTkFrame(self.content, fg_color=PURPLE_900)
        page.grid_columnconfigure(0, weight=1)
        page.grid_rowconfigure(1, weight=1)

        ctk.CTkLabel(page, text="Analytics", font=ctk.CTkFont(size=22, weight="bold"), text_color=TEXT_LIGHT).grid(
            row=0, column=0, sticky="w", padx=30, pady=(24, 10)
        )

        self.analytics_list = ctk.CTkScrollableFrame(page, fg_color=PURPLE_900)
        self.analytics_list.grid(row=1, column=0, sticky="nswe", padx=30, pady=(0, 20))
        self.analytics_list.grid_columnconfigure(0, weight=1)

        return page

    def _refresh_analytics(self):
        try:
            data = Api.get_analytics()
        except requests.RequestException:
            return
        for widget in self.analytics_list.winfo_children():
            widget.destroy()

        summary = data["summary"]
        totals = data["totals"]
        cards = [
            ("Estimated time saved", f'{summary["estimatedMinutesSaved"]} min', "vs. a 40 WPM typing baseline"),
            ("Speaking speed", f'{summary["speakingWordsPerMinute"]} WPM', "words spoken / recorded seconds"),
            ("Dictation frequency", f'{totals["dictations"]} sessions', "saved dictations in local history"),
            ("Words captured", f'{totals["words"]} words', "total words across all dictations"),
            ("Average session length", f'{summary["averageVoiceSeconds"]} sec', "average recorded duration"),
            ("Favorite rate", f'{summary["favoriteRate"]}%', "dictations marked important"),
        ]
        for i, (title, value, desc) in enumerate(cards):
            card = ctk.CTkFrame(self.analytics_list, fg_color=PURPLE_800, corner_radius=10)
            card.grid(row=i, column=0, sticky="we", pady=5)
            card.grid_columnconfigure(0, weight=1)
            ctk.CTkLabel(card, text=title, text_color=TEXT_LIGHT, font=ctk.CTkFont(size=14, weight="bold"), anchor="w").grid(
                row=0, column=0, sticky="w", padx=16, pady=(12, 0)
            )
            ctk.CTkLabel(card, text=desc, text_color=TEXT_MUTED, font=ctk.CTkFont(size=11), anchor="w").grid(
                row=1, column=0, sticky="w", padx=16, pady=(0, 12)
            )
            ctk.CTkLabel(card, text=value, text_color=PINK_ACCENT, font=ctk.CTkFont(size=16, weight="bold")).grid(
                row=0, column=1, rowspan=2, padx=16
            )

    # ---- Settings page ---------------------------------------------------

    def _build_settings_page(self):
        page = ctk.CTkFrame(self.content, fg_color=PURPLE_900)
        page.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(page, text="Settings", font=ctk.CTkFont(size=22, weight="bold"), text_color=TEXT_LIGHT).grid(
            row=0, column=0, sticky="w", padx=30, pady=(24, 16)
        )

        card = ctk.CTkFrame(page, fg_color=PURPLE_800, corner_radius=14)
        card.grid(row=1, column=0, sticky="we", padx=30)
        card.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(card, text="Groq API Key", text_color=TEXT_LIGHT, anchor="w").grid(row=0, column=0, sticky="w", padx=20, pady=(18, 4))
        self.api_key_entry = ctk.CTkEntry(card, show="•", fg_color=PURPLE_900, border_color=PURPLE_600)
        self.api_key_entry.grid(row=1, column=0, sticky="we", padx=20)
        ctk.CTkLabel(card, text="Get a free key at console.groq.com/keys", text_color=TEXT_MUTED, font=ctk.CTkFont(size=11), anchor="w").grid(
            row=2, column=0, sticky="w", padx=20, pady=(4, 16)
        )

        ctk.CTkLabel(card, text="Formatting model", text_color=TEXT_LIGHT, anchor="w").grid(row=3, column=0, sticky="w", padx=20)
        self.model_menu = ctk.CTkOptionMenu(card, values=MODEL_CHOICES, fg_color=PURPLE_900, button_color=PURPLE_600, button_hover_color=PURPLE_500)
        self.model_menu.grid(row=4, column=0, sticky="we", padx=20, pady=(4, 16))

        ctk.CTkLabel(card, text="Global hotkey", text_color=TEXT_LIGHT, anchor="w").grid(row=5, column=0, sticky="w", padx=20)
        self.hotkey_entry = ctk.CTkEntry(card, fg_color=PURPLE_900, border_color=PURPLE_600)
        self.hotkey_entry.grid(row=6, column=0, sticky="we", padx=20, pady=(4, 20))

        toggles = ctk.CTkFrame(page, fg_color=PURPLE_800, corner_radius=14)
        toggles.grid(row=2, column=0, sticky="we", padx=30, pady=16)
        self.launch_var = ctk.BooleanVar()
        self.tray_var = ctk.BooleanVar()
        self.notif_var = ctk.BooleanVar()
        for i, (label, var) in enumerate(
            [("Launch at startup", self.launch_var), ("Minimize to tray", self.tray_var), ("Notifications", self.notif_var)]
        ):
            ctk.CTkSwitch(
                toggles, text=label, variable=var, text_color=TEXT_LIGHT,
                progress_color=PURPLE_600, button_color=PURPLE_400,
            ).grid(row=i, column=0, sticky="w", padx=20, pady=10)

        self.settings_status = ctk.CTkLabel(page, text="", text_color=SUCCESS)
        self.settings_status.grid(row=3, column=0, pady=(0, 6))

        ctk.CTkButton(
            page, text="Save settings", fg_color=PURPLE_600, hover_color=PURPLE_500, width=160,
            command=self._save_settings,
        ).grid(row=4, column=0, pady=6)

        return page

    def _load_settings(self):
        try:
            launch_backend_if_needed()
            self.settings = Api.get_settings()
        except requests.RequestException:
            self.settings = {}
        self.api_key_entry.insert(0, self.settings.get("apiKey", ""))
        self.model_menu.set(self.settings.get("model", MODEL_CHOICES[0]))
        hotkey = self.settings.get("hotkey", "ctrl+alt+space")
        self.hotkey_entry.insert(0, hotkey)
        self.hotkey_label.configure(text=f"Hotkey: {hotkey}")
        self.launch_var.set(self.settings.get("launchAtStartup", False))
        self.tray_var.set(self.settings.get("minimizeToTray", True))
        self.notif_var.set(self.settings.get("notifications", True))

    def _save_settings(self):
        payload = {
            **self.settings,
            "apiKey": self.api_key_entry.get().strip(),
            "model": self.model_menu.get(),
            "hotkey": self.hotkey_entry.get().strip() or "ctrl+alt+space",
            "launchAtStartup": self.launch_var.get(),
            "minimizeToTray": self.tray_var.get(),
            "notifications": self.notif_var.get(),
        }
        try:
            self.settings = Api.save_settings(payload)
            self.hotkey_label.configure(text=f"Hotkey: {self.settings['hotkey']}")
            self._register_hotkey()
            self.settings_status.configure(text="Saved ✓", text_color=SUCCESS)
        except requests.RequestException as error:
            self.settings_status.configure(text=f"Failed to save: {error}", text_color=DANGER)
        self.after(2000, lambda: self.settings_status.configure(text=""))

    # ---- hotkey / tray ------------------------------------------------

    def _register_hotkey(self):
        if self.hotkey_handle:
            try:
                keyboard.remove_hotkey(self.hotkey_handle)
            except (KeyError, ValueError):
                pass
        hotkey = self.settings.get("hotkey", "ctrl+alt+space")
        try:
            self.hotkey_handle = keyboard.add_hotkey(
                hotkey, lambda: self.after(0, self._toggle_recording)
            )
        except Exception:
            self.hotkey_handle = None

    def _on_close(self):
        if self.settings.get("minimizeToTray", True) and pystray:
            self.withdraw()
            self._ensure_tray()
        else:
            self.destroy()

    def _ensure_tray(self):
        if self.tray_icon:
            return
        menu = pystray.Menu(
            pystray.MenuItem("Open PurpleProse", lambda: self.after(0, self._show_from_tray)),
            pystray.MenuItem("Quit", lambda: self.after(0, self._quit_from_tray)),
        )
        self.tray_icon = pystray.Icon("PurpleProse", build_tray_image(), "PurpleProse", menu)
        threading.Thread(target=self.tray_icon.run, daemon=True).start()

    def _show_from_tray(self):
        self.deiconify()
        self.lift()

    def _quit_from_tray(self):
        if self.tray_icon:
            self.tray_icon.stop()
        self.destroy()


if __name__ == "__main__":
    app = PurpleProseApp()
    app.mainloop()
