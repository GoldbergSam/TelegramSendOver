from __future__ import annotations

import asyncio
import json
import mimetypes
import os
import queue
import re
import sqlite3
import sys
import tempfile
import threading
import time
import argparse
from pathlib import Path
from typing import Any
import tkinter as tk
from tkinter import messagebox, ttk

import aiohttp
import pystray
from PIL import Image, ImageDraw
from telethon import TelegramClient, utils
from telethon.errors import FloodWaitError, SessionPasswordNeededError

APP_NAME = "Telegram Channel Relay"
MAX_BOT_UPLOAD_BYTES = 49 * 1024 * 1024
POLL_SECONDS = 2.0


def get_data_dir() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", Path.home()))
    else:
        base = Path.home() / ".local" / "share"
    path = base / "TelegramChannelRelay"
    path.mkdir(parents=True, exist_ok=True)
    return path


DATA_DIR = get_data_dir()
CONFIG_PATH = DATA_DIR / "config.json"
SESSION_PATH = DATA_DIR / "telegram_reader"
DATABASE_PATH = DATA_DIR / "relay_state.sqlite3"


def load_config() -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "api_id": "",
        "api_hash": "",
        "phone": "",
        "bot_token": "",
        "source_chat_id": "",
        "destination_chat_id": "",
        "topic_id": "",
        "auto_start_relay": False,
        "launch_on_startup": False,
    }
    try:
        if CONFIG_PATH.exists():
            stored = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(stored, dict):
                defaults.update({k: v for k, v in stored.items() if k in defaults})
    except Exception:
        pass
    return defaults


def save_config(config: dict[str, Any]) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    temporary = CONFIG_PATH.with_suffix(".tmp")
    temporary.write_text(json.dumps(config, indent=2), encoding="utf-8")
    temporary.replace(CONFIG_PATH)


class BotAPI:
    def __init__(self, token: str) -> None:
        self.base_url = f"https://api.telegram.org/bot{token}"
        self.session: aiohttp.ClientSession | None = None

    async def __aenter__(self) -> "BotAPI":
        timeout = aiohttp.ClientTimeout(total=120, connect=20, sock_read=40)
        self.session = aiohttp.ClientSession(timeout=timeout)
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self.session:
            await self.session.close()
            self.session = None

    async def call(self, method: str, fields: dict[str, Any] | None = None) -> Any:
        if not self.session:
            raise RuntimeError("Bot API session is not open")
        cleaned = {k: str(v) for k, v in (fields or {}).items() if v is not None}
        async with self.session.post(f"{self.base_url}/{method}", data=cleaned) as response:
            try:
                payload = await response.json(content_type=None)
            except Exception:
                body = await response.text()
                raise RuntimeError(f"Telegram returned HTTP {response.status}: {body[:400]}")
        if response.status >= 400 or not payload.get("ok"):
            description = payload.get("description", str(payload))
            if "webhook" in description.lower() or "conflict" in description.lower():
                description += " (The bot may already be polling updates elsewhere, or have a webhook configured.)"
            raise RuntimeError(description)
        return payload.get("result")

    async def send_text(self, chat_id: str, topic_id: str, text: str) -> None:
        chunks = [text[i:i + 4000] for i in range(0, len(text), 4000)] or [text]
        for chunk in chunks:
            fields: dict[str, Any] = {"chat_id": chat_id, "text": chunk, "disable_web_page_preview": "false"}
            if topic_id:
                fields["message_thread_id"] = topic_id
            await self.call("sendMessage", fields)

    async def send_media(self, chat_id: str, topic_id: str, method: str, path: Path, caption: str = "") -> None:
        size = path.stat().st_size
        if size > MAX_BOT_UPLOAD_BYTES:
            raise RuntimeError(
                f"File is {size / (1024 * 1024):.1f} MB. This app's Bot API upload limit guard is 49 MB; it was not sent."
            )
        upload_field = {
            "sendPhoto": "photo",
            "sendVideo": "video",
            "sendDocument": "document",
            "sendAudio": "audio",
            "sendVoice": "voice",
            "sendAnimation": "animation",
            "sendSticker": "sticker",
            "sendVideoNote": "video_note",
        }.get(method, "document")
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        caption_supported = method not in {"sendSticker", "sendVideoNote"}
        caption_in_media = caption if caption_supported and len(caption) <= 1000 else ""

        if not self.session:
            raise RuntimeError("Bot API session is not open")
        form = aiohttp.FormData()
        form.add_field("chat_id", str(chat_id))
        if topic_id:
            form.add_field("message_thread_id", str(topic_id))
        if caption_in_media:
            form.add_field("caption", caption_in_media)
        with path.open("rb") as handle:
            form.add_field(upload_field, handle, filename=path.name, content_type=content_type)
            async with self.session.post(f"{self.base_url}/{method}", data=form) as response:
                try:
                    payload = await response.json(content_type=None)
                except Exception:
                    body = await response.text()
                    raise RuntimeError(f"Telegram returned HTTP {response.status}: {body[:400]}")
        if response.status >= 400 or not payload.get("ok"):
            raise RuntimeError(payload.get("description", str(payload)))
        if caption and not caption_in_media:
            await self.send_text(chat_id, topic_id, caption)


def message_is_protected(message: Any, source_entity: Any) -> bool:
    return bool(
        getattr(message, "noforwards", False)
        or getattr(source_entity, "noforwards", False)
        or getattr(getattr(message, "chat", None), "noforwards", False)
    )


def media_method(message: Any) -> str | None:
    if getattr(message, "photo", None):
        return "sendPhoto"
    if getattr(message, "video_note", None):
        return "sendVideoNote"
    if getattr(message, "voice", None):
        return "sendVoice"
    if getattr(message, "audio", None):
        return "sendAudio"
    if getattr(message, "sticker", None):
        return "sendSticker"
    if getattr(message, "gif", None):
        return "sendAnimation"
    mime = getattr(getattr(message, "file", None), "mime_type", "") or ""
    if mime.startswith("video/"):
        return "sendVideo"
    if getattr(message, "document", None):
        return "sendDocument"
    return None


def safe_filename(message: Any) -> str:
    raw = getattr(getattr(message, "file", None), "name", None) or "telegram_media"
    name = Path(str(raw)).name
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._") or "telegram_media"
    return name[:120]


async def relay_message(message: Any, source_entity: Any, bot: BotAPI, destination_id: str, topic_id: str) -> str:
    if message_is_protected(message, source_entity):
        return f"Skipped message {message.id}: source marks it as protected from forwarding/saving."

    body = message.message or ""
    method = media_method(message)
    if not method:
        if body:
            await bot.send_text(destination_id, topic_id, body)
            return f"Relayed text message {message.id}"
        return f"Skipped empty/service message {message.id}"

    with tempfile.TemporaryDirectory(prefix="tg_relay_") as temp_dir:
        destination = Path(temp_dir) / safe_filename(message)
        downloaded = await message.download_media(file=str(destination))
        if not downloaded:
            raise RuntimeError(f"Could not download media from source message {message.id}")
        local_file = Path(downloaded)
        if local_file.stat().st_size > MAX_BOT_UPLOAD_BYTES:
            warning = "⚠️ The original media was not copied because it exceeds this app's Telegram Bot API upload limit."
            await bot.send_text(destination_id, topic_id, (body + "\n\n" if body else "") + warning)
            return f"Skipped oversized media in source message {message.id}; caption/warning sent"
        try:
            await bot.send_media(destination_id, topic_id, method, local_file, caption=body)
        except RuntimeError:
            if method in {"sendSticker", "sendAnimation", "sendVideoNote"}:
                await bot.send_media(destination_id, topic_id, "sendDocument", local_file, caption=body)
            else:
                raise
    return f"Relayed {method.removeprefix('send')} message {message.id}"


class StateStore:
    def __init__(self, path: Path) -> None:
        self.connection = sqlite3.connect(path)
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS relay_state (source_chat_id TEXT PRIMARY KEY, last_message_id INTEGER NOT NULL)"
        )
        self.connection.commit()

    def get_last_id(self, source_id: str) -> int | None:
        row = self.connection.execute(
            "SELECT last_message_id FROM relay_state WHERE source_chat_id=?", (source_id,)
        ).fetchone()
        return int(row[0]) if row else None

    def set_last_id(self, source_id: str, message_id: int) -> None:
        with self.connection:
            self.connection.execute(
                "INSERT INTO relay_state(source_chat_id, last_message_id) VALUES(?, ?) "
                "ON CONFLICT(source_chat_id) DO UPDATE SET last_message_id=excluded.last_message_id",
                (source_id, message_id),
            )

    def close(self) -> None:
        self.connection.close()


class AsyncLoopThread:
    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self._run, name="TelegramRelayLoop", daemon=True)
        self.thread.start()

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def submit(self, coroutine: Any):
        return asyncio.run_coroutine_threadsafe(coroutine, self.loop)

    def stop(self) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)


class TelegramRelayApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title(APP_NAME)
        self.root.geometry("980x760")
        self.root.minsize(860, 680)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.worker = AsyncLoopThread()
        self.client: TelegramClient | None = None
        self.phone_code_hash: str | None = None
        self.awaiting_2fa = False
        self.pending_login_code = ""
        self.pending_2fa_password = ""
        self.relay_future = None
        self.topic_future = None
        self.closing = False
        self.tray_icon: pystray.Icon | None = None
        self.background_start = "--background" in sys.argv
        self.chat_id_to_label: dict[str, str] = {}
        self.chat_label_to_id: dict[str, str] = {}
        self.config = load_config()

        self.api_id_var = tk.StringVar(value=str(self.config["api_id"]))
        self.api_hash_var = tk.StringVar(value=str(self.config["api_hash"]))
        self.phone_var = tk.StringVar(value=str(self.config["phone"]))
        self.bot_token_var = tk.StringVar(value=str(self.config["bot_token"]))
        self.code_var = tk.StringVar()
        self.password_var = tk.StringVar()
        self.source_var = tk.StringVar()
        self.destination_var = tk.StringVar()
        self.topic_var = tk.StringVar(value=str(self.config["topic_id"]))
        self.status_var = tk.StringVar(value="Connecting to saved Telegram session…")
        self.auto_relay_var = tk.BooleanVar(value=bool(self.config.get("auto_start_relay", False)))
        self.startup_var = tk.BooleanVar(value=bool(self.config.get("launch_on_startup", False)))

        self._build_ui()
        self._restore_chat_selections()
        self.root.after(250, self._process_events)
        self._append_log(f"App data and login session are stored in: {DATA_DIR}")
        self._ensure_tray_icon()
        self._apply_startup_setting()
        self.root.after(900, self._restore_saved_session)
        if self.background_start:
            self.root.after(1200, self.root.withdraw)

    def _build_ui(self) -> None:
        style = ttk.Style()
        # Use the native Windows theme where available for a lighter, less dated UI.
        for theme in ("vista", "xpnative", "clam"):
            try:
                style.theme_use(theme)
                break
            except tk.TclError:
                continue
        style.configure("Title.TLabel", font=("Segoe UI", 18, "bold"))
        style.configure("Section.TLabelframe.Label", font=("Segoe UI", 10, "bold"))
        style.configure("Action.TButton", padding=(12, 7))

        outer = ttk.Frame(self.root, padding=18)
        outer.pack(fill="both", expand=True)

        header = ttk.Frame(outer)
        header.pack(fill="x", pady=(0, 12))
        ttk.Label(header, text="Telegram Channel Relay", style="Title.TLabel").pack(anchor="w")
        ttk.Label(
            header,
            text="Automatically copy new posts from a private channel into a selected group topic.",
        ).pack(anchor="w", pady=(3, 0))

        credentials = ttk.LabelFrame(outer, text="1. Telegram credentials", padding=12, style="Section.TLabelframe")
        credentials.pack(fill="x", pady=(0, 10))
        credentials.columnconfigure(1, weight=1)
        credentials.columnconfigure(3, weight=1)

        ttk.Label(credentials, text="API ID").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=5)
        ttk.Entry(credentials, textvariable=self.api_id_var, width=22).grid(row=0, column=1, sticky="ew", pady=5)
        ttk.Label(credentials, text="API Hash").grid(row=0, column=2, sticky="w", padx=(16, 8), pady=5)
        ttk.Entry(credentials, textvariable=self.api_hash_var, show="•").grid(row=0, column=3, sticky="ew", pady=5)

        ttk.Label(credentials, text="Phone number").grid(row=1, column=0, sticky="w", padx=(0, 8), pady=5)
        ttk.Entry(credentials, textvariable=self.phone_var).grid(row=1, column=1, sticky="ew", pady=5)
        ttk.Label(credentials, text="Bot token").grid(row=1, column=2, sticky="w", padx=(16, 8), pady=5)
        ttk.Entry(credentials, textvariable=self.bot_token_var, show="•").grid(row=1, column=3, sticky="ew", pady=5)

        auth_row = ttk.Frame(credentials)
        auth_row.grid(row=2, column=0, columnspan=4, sticky="ew", pady=(8, 0))
        ttk.Button(auth_row, text="Connect Telegram account", style="Action.TButton", command=self.connect_reader).pack(side="left")
        ttk.Label(auth_row, text="Login code").pack(side="left", padx=(14, 5))
        ttk.Entry(auth_row, textvariable=self.code_var, width=14).pack(side="left")
        ttk.Button(auth_row, text="Verify code", command=self.verify_code).pack(side="left", padx=(6, 12))
        ttk.Label(auth_row, text="2-step password").pack(side="left")
        ttk.Entry(auth_row, textvariable=self.password_var, width=16, show="•").pack(side="left", padx=5)
        ttk.Button(auth_row, text="Verify 2FA", command=self.verify_password).pack(side="left")

        chats = ttk.LabelFrame(outer, text="2. Source and destination", padding=12, style="Section.TLabelframe")
        chats.pack(fill="x", pady=(0, 10))
        chats.columnconfigure(1, weight=1)
        chats.columnconfigure(3, weight=1)
        ttk.Label(chats, text="Source private channel").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=6)
        self.source_combo = ttk.Combobox(chats, textvariable=self.source_var, state="readonly")
        self.source_combo.grid(row=0, column=1, sticky="ew", pady=6)
        self.source_combo.bind("<<ComboboxSelected>>", lambda _e: self._save_ui_config())
        ttk.Label(chats, text="Destination group").grid(row=0, column=2, sticky="w", padx=(16, 8), pady=6)
        self.destination_combo = ttk.Combobox(chats, textvariable=self.destination_var, state="readonly")
        self.destination_combo.grid(row=0, column=3, sticky="ew", pady=6)
        self.destination_combo.bind("<<ComboboxSelected>>", lambda _e: self._save_ui_config())

        chat_actions = ttk.Frame(chats)
        chat_actions.grid(row=1, column=0, columnspan=4, sticky="ew", pady=(5, 0))
        ttk.Button(chat_actions, text="Load / refresh chat list", command=self.load_chats).pack(side="left")
        ttk.Label(chat_actions, text="Choose the source channel and destination group from your account's dialogs.").pack(side="left", padx=12)

        topic = ttk.LabelFrame(outer, text="3. Destination topic", padding=12, style="Section.TLabelframe")
        topic.pack(fill="x", pady=(0, 10))
        topic.columnconfigure(1, weight=1)
        ttk.Label(topic, text="Topic ID").grid(row=0, column=0, sticky="w", padx=(0, 8))
        ttk.Entry(topic, textvariable=self.topic_var).grid(row=0, column=1, sticky="ew")
        ttk.Button(topic, text="Detect topic from Telegram", command=self.detect_topic).grid(row=0, column=2, padx=(10, 0))
        ttk.Button(topic, text="Stop detection", command=self.stop_topic_detection).grid(row=0, column=3, padx=(6, 0))
        ttk.Label(
            topic,
            text="Open the exact topic in your destination group and send /settopic@YourBotUsername (the app shows the exact command in the log). Leave Topic ID blank for General (or a normal group).",
            wraplength=900,
        ).grid(row=1, column=0, columnspan=4, sticky="w", pady=(8, 0))

        actions = ttk.LabelFrame(outer, text="4. Automation", padding=12, style="Section.TLabelframe")
        actions.pack(fill="x", pady=(0, 10))
        ttk.Button(actions, text="Start relay", style="Action.TButton", command=self.start_relay).pack(side="left")
        ttk.Button(actions, text="Stop relay", command=self.stop_relay).pack(side="left", padx=8)
        ttk.Label(actions, textvariable=self.status_var).pack(side="left", padx=15)
        ttk.Label(
            actions,
            text="No filters: all new, accessible posts are relayed. Existing history is not copied on first start.",
            wraplength=500,
        ).pack(side="right")
        preferences = ttk.LabelFrame(outer, text="5. Background operation", padding=10, style="Section.TLabelframe")
        preferences.pack(fill="x", pady=(0, 10))
        ttk.Checkbutton(
            preferences, text="Reconnect and start relay automatically when this app opens",
            variable=self.auto_relay_var, command=self._save_preferences,
        ).pack(anchor="w", pady=2)
        ttk.Checkbutton(
            preferences, text="Launch automatically when I sign in to Windows",
            variable=self.startup_var, command=self._save_preferences,
        ).pack(anchor="w", pady=2)
        ttk.Label(preferences, text="Closing this window hides the app in the system tray. Use the tray menu → Exit to fully stop it.", foreground="#666666").pack(anchor="w", pady=(4, 0))

        logs_frame = ttk.LabelFrame(outer, text="Activity log", padding=8, style="Section.TLabelframe")
        logs_frame.pack(fill="both", expand=True)
        self.log_text = tk.Text(logs_frame, height=12, wrap="word", state="disabled", font=("Consolas", 9))
        log_scroll = ttk.Scrollbar(logs_frame, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=log_scroll.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        log_scroll.pack(side="right", fill="y")

        footer = ttk.Label(
            outer,
            text="Your Telegram session and settings stay on this computer. Never share the app data folder or bot token.",
            foreground="#666666",
        )
        footer.pack(anchor="w", pady=(8, 0))

    def _append_log(self, text: str) -> None:
        timestamp = time.strftime("%H:%M:%S")
        self.log_text.configure(state="normal")
        self.log_text.insert("end", f"[{timestamp}] {text}\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def emit(self, event: str, data: Any = None) -> None:
        self.events.put((event, data))

    def _process_events(self) -> None:
        try:
            while True:
                event, data = self.events.get_nowait()
                if event == "log":
                    self._append_log(str(data))
                elif event == "status":
                    self.status_var.set(str(data))
                elif event == "auth_code":
                    self._append_log(str(data))
                    messagebox.showinfo("Telegram login", str(data))
                elif event == "auth_2fa":
                    self.awaiting_2fa = True
                    messagebox.showinfo("Two-step verification", "Telegram requires your 2-step verification password. Enter it and click Verify 2FA.")
                elif event == "chats_loaded":
                    self._populate_chats(data)
                elif event == "topic_detected":
                    topic_id, label = data
                    self.topic_var.set(topic_id)
                    self._save_ui_config()
                    self._append_log(f"Destination topic detected: {label} (ID: {topic_id or 'General'})")
                    self.status_var.set("Topic selected")
                    self.topic_future = None
                elif event == "topic_waiting":
                    self.status_var.set("Waiting for /settopic in the destination topic…")
                    self._append_log(str(data))
                elif event == "relay_started":
                    self.status_var.set("Relay running")
                    self._append_log(str(data))
                elif event == "relay_stopped":
                    self.status_var.set("Relay stopped")
                    self._append_log(str(data))
                    self.relay_future = None
                elif event == "topic_stopped":
                    self.status_var.set("Topic detection stopped")
                    self.topic_future = None
                elif event == "task_error":
                    self.status_var.set("Action failed")
                    self._append_log(f"ERROR: {data}")
                    messagebox.showerror("Telegram Relay", str(data))
                elif event == "app_close":
                    self.root.destroy()
                    return
        except queue.Empty:
            pass
        self.root.after(250, self._process_events)

    def _capture_config(self) -> dict[str, Any]:
        source_id = self.chat_label_to_id.get(self.source_var.get(), self.config.get("source_chat_id", ""))
        destination_id = self.chat_label_to_id.get(self.destination_var.get(), self.config.get("destination_chat_id", ""))
        return {
            "api_id": self.api_id_var.get().strip(),
            "api_hash": self.api_hash_var.get().strip(),
            "phone": self.phone_var.get().strip(),
            "bot_token": self.bot_token_var.get().strip(),
            "source_chat_id": str(source_id or ""),
            "destination_chat_id": str(destination_id or ""),
            "topic_id": self.topic_var.get().strip(),
            "auto_start_relay": bool(self.auto_relay_var.get()),
            "launch_on_startup": bool(self.startup_var.get()),
        }

    def _save_ui_config(self) -> None:
        self.config = self._capture_config()
        save_config(self.config)

    def _restore_chat_selections(self) -> None:
        self.config = load_config()

    def _populate_chats(self, chats: list[dict[str, str]]) -> None:
        self.chat_id_to_label.clear()
        self.chat_label_to_id.clear()
        for item in chats:
            label = f"{item['name']}  |  {item['kind']}  |  {item['id']}"
            self.chat_id_to_label[item["id"]] = label
            self.chat_label_to_id[label] = item["id"]
        values = list(self.chat_label_to_id)
        self.source_combo["values"] = values
        self.destination_combo["values"] = values
        source_id = str(self.config.get("source_chat_id", ""))
        destination_id = str(self.config.get("destination_chat_id", ""))
        if source_id in self.chat_id_to_label:
            self.source_var.set(self.chat_id_to_label[source_id])
        elif values:
            self.source_var.set(values[0])
        if destination_id in self.chat_id_to_label:
            self.destination_var.set(self.chat_id_to_label[destination_id])
        else:
            groups = [x for x in chats if x["kind"] in {"Group", "Supergroup"}]
            if groups:
                self.destination_var.set(self.chat_id_to_label[groups[0]["id"]])
        self._save_ui_config()
        self._append_log(f"Loaded {len(chats)} chats from your Telegram account. Select the source and destination.")
        self.status_var.set("Chat list loaded")

    def _submit(self, coroutine: Any) -> None:
        future = self.worker.submit(coroutine)

        def done(completed):
            try:
                completed.result()
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                self.emit("task_error", str(exc))

        future.add_done_callback(done)

    def connect_reader(self) -> None:
        self._save_ui_config()
        self._submit(self._connect_reader())

    async def _connect_reader(self) -> None:
        api_id_text = str(self.config.get("api_id", "")).strip()
        api_hash = str(self.config.get("api_hash", "")).strip()
        phone = str(self.config.get("phone", "")).strip()
        if not api_id_text or not api_hash or not phone:
            raise RuntimeError("Enter API ID, API Hash, and phone number first.")
        try:
            api_id = int(api_id_text)
        except ValueError:
            raise RuntimeError("API ID must be a number.")
        if self.client is None:
            self.client = TelegramClient(str(SESSION_PATH), api_id, api_hash)
        await self.client.connect()
        if await self.client.is_user_authorized():
            self.emit("log", "Telegram reader account is already authorized.")
            await self._load_chats()
            return
        sent = await self.client.send_code_request(phone)
        self.phone_code_hash = sent.phone_code_hash
        self.emit("auth_code", "Telegram sent a login code. Enter it in the Login code field, then click Verify code.")

    def verify_code(self) -> None:
        self.pending_login_code = self.code_var.get().strip()
        self._submit(self._verify_code())

    async def _verify_code(self) -> None:
        if not self.client or not self.phone_code_hash:
            raise RuntimeError("Click Connect Telegram account first so Telegram can send a login code.")
        code = self.pending_login_code
        if not code:
            raise RuntimeError("Enter the login code from Telegram.")
        try:
            await self.client.sign_in(str(self.config.get("phone", "")).strip(), code, phone_code_hash=self.phone_code_hash)
        except SessionPasswordNeededError:
            self.emit("auth_2fa")
            return
        self.phone_code_hash = None
        self.emit("log", "Telegram account login successful.")
        await self._load_chats()

    def verify_password(self) -> None:
        self.pending_2fa_password = self.password_var.get()
        self._submit(self._verify_password())

    async def _verify_password(self) -> None:
        if not self.client:
            raise RuntimeError("Connect your Telegram account first.")
        # Password is read on the UI thread and copied to the worker before submission.
        password = self.pending_2fa_password
        if not password:
            raise RuntimeError("Enter your Telegram 2-step verification password.")
        await self.client.sign_in(password=password)
        self.awaiting_2fa = False
        self.emit("log", "Telegram 2-step verification successful.")
        await self._load_chats()

    def load_chats(self) -> None:
        self._save_ui_config()
        self._submit(self._load_chats())

    async def _load_chats(self) -> None:
        if not self.client or not await self.client.is_user_authorized():
            raise RuntimeError("Connect and authorize your Telegram account first.")
        chats: list[dict[str, str]] = []
        async for dialog in self.client.iter_dialogs(limit=None):
            entity = dialog.entity
            peer_id = str(utils.get_peer_id(entity))
            if getattr(entity, "broadcast", False):
                kind = "Channel"
            elif getattr(entity, "megagroup", False):
                kind = "Supergroup"
            elif type(entity).__name__ == "Chat":
                kind = "Group"
            else:
                kind = "Other"
            if kind in {"Channel", "Supergroup", "Group"}:
                chats.append({"id": peer_id, "name": dialog.name, "kind": kind})
        chats.sort(key=lambda x: (x["kind"] not in {"Channel", "Supergroup", "Group"}, x["name"].casefold()))
        self.emit("chats_loaded", chats)

    def detect_topic(self) -> None:
        if self.topic_future and not self.topic_future.done():
            messagebox.showinfo("Topic detection", "Topic detection is already running.")
            return
        self._save_ui_config()
        future = self.worker.submit(self._detect_topic())
        self.topic_future = future

        def done(completed):
            try:
                completed.result()
            except asyncio.CancelledError:
                self.emit("topic_stopped")
            except Exception as exc:
                self.emit("task_error", str(exc))
            finally:
                self.topic_future = None

        future.add_done_callback(done)

    async def _detect_topic(self) -> None:
        token = str(self.config.get("bot_token", "")).strip()
        destination_id = str(self.config.get("destination_chat_id", "")).strip()
        if not token or not destination_id:
            raise RuntimeError("Enter a bot token and select the destination group first.")
        if not self.client or not await self.client.is_user_authorized():
            raise RuntimeError("Connect your Telegram reader account before detecting a topic. This also ensures only your account can set the destination topic.")
        owner = await self.client.get_me()
        owner_id = int(owner.id)
        async with BotAPI(token) as bot:
            me = await bot.call("getMe")
            bot_name = me.get("username", "your bot")
            chat = await bot.call("getChat", {"chat_id": destination_id})
            if not chat.get("is_forum", False):
                self.emit("log", "The selected destination does not report Topics enabled. /settopic will still identify General if used in an ordinary group.")
            command_to_send = f"/settopic@{bot_name}"
            self.emit("topic_waiting", f"Bot @{bot_name} is listening. Open the intended destination topic and send {command_to_send} there.")
            offset: int | None = None
            while True:
                fields: dict[str, Any] = {"timeout": 10, "allowed_updates": '["message"]'}
                if offset is not None:
                    fields["offset"] = offset
                updates = await bot.call("getUpdates", fields)
                for update in updates or []:
                    offset = int(update["update_id"]) + 1
                    message = update.get("message")
                    if not message:
                        continue
                    chat_id = str(message.get("chat", {}).get("id", ""))
                    text = (message.get("text") or "").strip()
                    command = text.split(maxsplit=1)[0].split("@", 1)[0].lower() if text else ""
                    sender_id = int(message.get("from", {}).get("id", 0))
                    if chat_id != str(destination_id) or sender_id != owner_id or command != "/settopic":
                        continue
                    thread_id = message.get("message_thread_id")
                    topic_id = str(thread_id) if thread_id is not None else ""
                    title = message.get("chat", {}).get("title", "destination group")
                    response_fields: dict[str, Any] = {
                        "chat_id": destination_id,
                        "text": f"Topic connected to Telegram Channel Relay. Topic ID: {topic_id or 'General'}",
                    }
                    if thread_id is not None:
                        response_fields["message_thread_id"] = thread_id
                    await bot.call("sendMessage", response_fields)
                    self.emit("topic_detected", (topic_id, f"{title} / {topic_id or 'General'}"))
                    return

    def _selected_source_id(self) -> str:
        return str(self.config.get("source_chat_id", ""))

    def _selected_destination_id(self) -> str:
        return str(self.config.get("destination_chat_id", ""))

    def stop_topic_detection(self) -> None:
        if self.topic_future and not self.topic_future.done():
            self.topic_future.cancel()
        else:
            self.status_var.set("Topic detection stopped")

    def start_relay(self) -> None:
        if self.relay_future and not self.relay_future.done():
            messagebox.showinfo("Relay", "The relay is already running.")
            return
        self._save_ui_config()
        future = self.worker.submit(self._relay_loop())
        self.relay_future = future

        def done(completed):
            try:
                completed.result()
            except asyncio.CancelledError:
                self.emit("relay_stopped", "Relay stopped by user.")
            except Exception as exc:
                self.emit("task_error", str(exc))
            finally:
                self.relay_future = None

        future.add_done_callback(done)

    async def _relay_loop(self) -> None:
        if not self.client or not await self.client.is_user_authorized():
            raise RuntimeError("Connect and authorize your Telegram reader account first.")
        token = str(self.config.get("bot_token", "")).strip()
        source_id = self._selected_source_id()
        destination_id = self._selected_destination_id()
        topic_id = str(self.config.get("topic_id", "")).strip()
        if not token or not source_id or not destination_id:
            raise RuntimeError("Enter the bot token and select both source channel and destination group.")
        source = await self.client.get_entity(int(source_id))
        source_title = getattr(source, "title", None) or getattr(source, "username", None) or source_id
        state = StateStore(DATABASE_PATH)
        self.emit("status", "Checking bot and destination…")
        try:
            async with BotAPI(token) as bot:
                me = await bot.call("getMe")
                destination = await bot.call("getChat", {"chat_id": destination_id})
                if topic_id and not destination.get("is_forum", False):
                    raise RuntimeError("A Topic ID was entered, but the selected destination is not a Telegram forum group with Topics enabled.")
                bot_username = me.get("username", "bot")
                last_id = state.get_last_id(source_id)
                if last_id is None:
                    latest = await self.client.get_messages(source, limit=1)
                    last_id = latest[0].id if latest else 0
                    state.set_last_id(source_id, last_id)
                    self.emit(
                        "relay_started",
                        f"Running as @{bot_username}. Reading {source_title}; sending to {destination.get('title', destination_id)} / topic {topic_id or 'General'}. New posts only from this point forward.",
                    )
                else:
                    self.emit(
                        "relay_started",
                        f"Resumed as @{bot_username}. Reading {source_title}; sending to {destination.get('title', destination_id)} / topic {topic_id or 'General'}. Last processed source message: {last_id}.",
                    )

                while True:
                    try:
                        batch = [
                            message async for message in self.client.iter_messages(
                                source, min_id=last_id, reverse=True, limit=100, wait_time=1
                            )
                        ]
                        for message in batch:
                            result = await relay_message(message, source, bot, destination_id, topic_id)
                            state.set_last_id(source_id, message.id)
                            last_id = message.id
                            self.emit("log", result)
                            # Conservative spacing for group messages and media uploads.
                            await asyncio.sleep(3.1)
                    except FloodWaitError as exc:
                        self.emit("log", f"Telegram rate limit: waiting {exc.seconds} seconds.")
                        await asyncio.sleep(exc.seconds + 1)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        self.emit("log", f"Relay error; will retry: {exc}")
                    await asyncio.sleep(POLL_SECONDS)
        finally:
            state.close()

    def stop_relay(self) -> None:
        if self.relay_future and not self.relay_future.done():
            self.relay_future.cancel()
        else:
            self.status_var.set("Relay stopped")

    async def _shutdown(self) -> None:
        for future in (self.relay_future, self.topic_future):
            if future and not future.done():
                future.cancel()
        if self.client:
            try:
                await self.client.disconnect()
            except Exception:
                pass

    def _save_preferences(self) -> None:
        self._save_ui_config()
        self._apply_startup_setting()

    def _apply_startup_setting(self) -> None:
        if sys.platform != "win32":
            return
        try:
            import winreg
            key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_SET_VALUE) as key:
                value_name = "TelegramChannelRelay"
                if bool(self.startup_var.get()):
                    exe = sys.executable
                    if getattr(sys, "frozen", False):
                        command = f'"{exe}" --background'
                    else:
                        command = f'"{exe}" "{Path(__file__).resolve()}" --background'
                    winreg.SetValueEx(key, value_name, 0, winreg.REG_SZ, command)
                else:
                    try:
                        winreg.DeleteValue(key, value_name)
                    except FileNotFoundError:
                        pass
        except Exception as exc:
            self._append_log(f"Could not update Windows startup setting: {exc}")

    def _make_tray_image(self):
        image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        draw = ImageDraw.Draw(image)
        draw.rounded_rectangle((4, 4, 60, 60), radius=15, fill=(35, 136, 220, 255))
        draw.ellipse((17, 17, 47, 47), fill=(255, 255, 255, 255))
        draw.polygon([(17, 38), (11, 53), (30, 44)], fill=(255, 255, 255, 255))
        return image

    def _ensure_tray_icon(self) -> None:
        if self.tray_icon is not None:
            return
        menu = pystray.Menu(
            pystray.MenuItem("Open Telegram Channel Relay", lambda icon, item: self.root.after(0, self._show_window), default=True),
            pystray.MenuItem("Start relay", lambda icon, item: self.root.after(0, self.start_relay)),
            pystray.MenuItem("Stop relay", lambda icon, item: self.root.after(0, self.stop_relay)),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Exit", lambda icon, item: self.root.after(0, self._exit_application)),
        )
        self.tray_icon = pystray.Icon("TelegramChannelRelay", self._make_tray_image(), "Telegram Channel Relay", menu)
        threading.Thread(target=self.tray_icon.run, name="TelegramRelayTray", daemon=True).start()

    def _show_window(self) -> None:
        self.root.deiconify()
        self.root.lift()
        try:
            self.root.focus_force()
        except tk.TclError:
            pass

    def on_close(self) -> None:
        # Closing the window keeps the relay alive in the notification area.
        self.root.withdraw()
        self._ensure_tray_icon()
        self._append_log("Window hidden. Relay continues in the system tray; choose Exit in the tray menu to stop it.")

    def _restore_saved_session(self) -> None:
        if not self.config.get("api_id") or not self.config.get("api_hash") or not self.config.get("phone"):
            self.status_var.set("Setup required")
            return
        future = self.worker.submit(self._startup_connect())
        self.relay_future = future if self.config.get("auto_start_relay") else self.relay_future

        def finished(completed):
            try:
                completed.result()
            except (asyncio.CancelledError,):
                pass
            except Exception as exc:
                self.emit("log", f"Automatic reconnect did not complete: {exc}")
                self.emit("status", "Reconnect needed — open the app")
            finally:
                if self.relay_future is future:
                    self.relay_future = None
        future.add_done_callback(finished)

    async def _startup_connect(self) -> None:
        api_id = int(str(self.config.get("api_id", "")).strip())
        api_hash = str(self.config.get("api_hash", "")).strip()
        if self.client is None:
            self.client = TelegramClient(str(SESSION_PATH), api_id, api_hash)
        await self.client.connect()
        if not await self.client.is_user_authorized():
            self.emit("status", "Telegram login required")
            self.emit("log", "Saved Telegram session is not authorized. Open the app and complete login once.")
            return
        me = await self.client.get_me()
        self.emit("log", f"Reconnected to Telegram as {getattr(me, 'username', None) or getattr(me, 'first_name', 'account')} using the saved session.")
        if self.config.get("auto_start_relay"):
            await self._relay_loop()
        else:
            self.emit("status", "Connected — relay stopped")

    def _exit_application(self) -> None:
        if self.closing:
            return
        self.closing = True
        self.status_var.set("Shutting down…")
        future = self.worker.submit(self._shutdown())

        def finished(_future):
            if self.tray_icon:
                try:
                    self.tray_icon.stop()
                except Exception:
                    pass
            self.worker.stop()
            self.emit("app_close")
        future.add_done_callback(finished)


def main() -> None:
    root = tk.Tk()
    TelegramRelayApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
