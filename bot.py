#!/usr/bin/env python3
"""Telegram bot that downloads the videos and files it receives, several at a time."""

import argparse
import asyncio
import datetime
import html
import json
import logging
import math
import mimetypes
import os
import re
import shutil
import time
import unicodedata
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

from telethon import Button, TelegramClient, events
from telethon.errors import (FileReferenceExpiredError, FloodWaitError, MessageIdInvalidError,
                             MessageNotModifiedError)
from telethon.tl.types import DocumentAttributeFilename

SESSION_NAME = "telegram-dl-bot"
PROGRESS_EVERY_S = 4         # Seconds between status message updates (avoids Telegram flood limits)
FILENAME_MSG_WINDOW_S = 5    # A text sent this close before a media is used as its file name
RENAME_WINDOW_S = 120        # After pressing ✏️, the next text within this time is the new name
MAX_NAME_LEN = 100
MAX_MSG_LEN = 4000           # Telegram allows 4096 characters per message
BAR_WIDTH = 12
MAX_PARALLEL = 5
MAX_SEGMENTS = 8
MAX_BUTTONS = 100            # Telegram rejects messages with more inline buttons
MAX_ERROR_LEN = 200
CHUNK = 512 * 1024           # Telegram's biggest download request
SEGMENT_MIN = 64 * 2**20     # Files smaller than this are downloaded as a single segment
RESUME_BACKOFF = 8 * 2**20   # On resume, re-download this much of each segment (unflushed data)
RETRY_WAITS = [5, 15, 30, 60, 120]
SPACE_MARGIN = 2**30         # Keep at least this much free on the download disk
HISTORY_LEN = 200
BROWSE_PAGE = 10           # Folders per page in the folder picker
ACTION_ICONS = {"up": "⏫", "now": "⚡", "pause": "⏸", "resume": "▶", "rename": "✏️", "folder": "📁", "cancel": "✖"}
ACTIONS = {"queued": ("up", "now", "pause", "rename", "folder", "cancel"),
           "downloading": ("pause", "rename", "folder", "cancel"),
           "paused": ("resume", "rename", "folder", "cancel"), "failed": ("resume", "cancel")}
HELP = ("Send me videos, photos or files and I'll download them.\n"
        "The caption (or a text sent just before) is the file name.\n\n"
        "/status: show the downloads message again\n"
        "/settings: download folder, parallel downloads, connections per file\n"
        "/space: free disk space\n"
        "/history: last downloads")

log = logging.getLogger("telegram-dl-bot")


def parse_args():
    env = os.getenv
    p = argparse.ArgumentParser(description="Telegram Video Downloader Bot")
    p.add_argument("--api-id", type=int, default=int(env("TELEGRAM_BOT_API_ID", 0)), help="Telegram API ID (default: from env)")
    p.add_argument("--api-hash", default=env("TELEGRAM_BOT_API_HASH", ""), help="Telegram API Hash (default: from env)")
    p.add_argument("--bot-token", default=env("TELEGRAM_BOT_TOKEN", ""), help="Telegram Bot Token (default: from env)")
    p.add_argument("--download-folder", default=env("TELEGRAM_BOT_DL_FOLDER", "downloads"), help="Download folder (default: from env)")
    p.add_argument("--session-folder", default=env("TELEGRAM_BOT_SESSION_FOLDER", "."),
                   help="Folder for the Telegram session, the queue and the history (default: from env or .)")
    p.add_argument("--allowed-users", default=env("TELEGRAM_BOT_ALLOWED_USERS", ""),
                   help="Comma-separated Telegram user IDs allowed to use the bot (default: from env). Empty = nobody.")
    p.add_argument("--parallel", type=int, default=int(env("TELEGRAM_BOT_PARALLEL", 3)),
                   help="Number of simultaneous downloads (default: from env or 3)")
    p.add_argument("--segments", type=int, default=int(env("TELEGRAM_BOT_SEGMENTS", 4)),
                   help="Parallel connections per file (default: from env or 4)")
    p.add_argument("--browse-root", default=env("TELEGRAM_BOT_BROWSE_ROOT", "/"),
                   help="The folder picker can't go above this folder (default: from env or /)")
    p.add_argument("-v", "--verbose", action="count", default=0, help="Increase verbosity (-v info, -vv debug)")
    return p.parse_args()


def clean_name(text):
    """A tidy, safe file name from a caption: first line, no emojis, symbols, underscores or paths."""
    line = next((l for l in (text or "").splitlines() if l.strip()), "")
    line = re.sub(r"\s*[|:/\\]+\s*", " - ", line)
    line = "".join(c for c in line if unicodedata.category(c)[0] in "LNZ" or c in "()[]-.,'&!+#")
    line = re.sub(r"\s+", " ", line)
    line = re.sub(r"(\s*-\s*){2,}", " - ", line)
    line = line.strip(" -.,")
    return line[:MAX_NAME_LEN].strip()


def get_file_extension(message):
    """Extension from the original file name, else from the MIME type, else .mp4."""
    if message.photo:
        return ".jpg"
    doc = message.document
    if doc:
        for attr in doc.attributes or []:
            if isinstance(attr, DocumentAttributeFilename):
                ext = os.path.splitext(attr.file_name)[1]
                if ext:
                    return ext
        ext = mimetypes.guess_extension(doc.mime_type or "")
        if ext:
            return ext
    return ".mp4"


def mb(n):
    return f"{n / 2**20:.1f} MB"


def gb(n):
    return f"{n / 2**30:.1f} GB"


def bar(fraction, width=BAR_WIDTH):
    filled = round(max(0.0, min(1.0, fraction)) * width)
    return "▰" * filled + "▱" * (width - filled)


def inside(path, root):
    """Whether path is root or below it (so '/data2' is not inside '/data')."""
    path, root = os.path.abspath(path), os.path.abspath(root)
    return path == root or path.startswith(root.rstrip("/") + "/")


def write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


def read_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except Exception as e:
        log.warning("Unable to read %s: %s", path, e)
        return default


class NoSpace(Exception):
    pass


@dataclass
class Item:
    id: int
    name: str
    path: str
    chat_id: int
    msg_id: int
    board: object = None
    message: object = None  # The Telegram message holding the media (fetched again after a restart)
    state: str = "queued"   # queued | downloading | paused | done | failed | cancelled
    total: int = 0
    segments: list = field(default_factory=list)  # [[start, end, pos], ...] byte ranges of the file
    started: float = 0.0
    resumed_from: int = 0
    error: str = ""
    note: str = ""          # Transient info, e.g. "retrying in 15s"

    @property
    def closed(self):
        return self.state in ("done", "failed", "cancelled")

    @property
    def current(self):
        return sum(pos - start for start, _, pos in self.segments)

    def pct(self):
        return int(self.current / self.total * 100) if self.total else 0

    def to_json(self):
        return {k: getattr(self, k) for k in ("id", "name", "path", "chat_id", "msg_id", "state", "total", "segments", "error")}


@dataclass
class Board:
    """The single status message of a chat: every download of the current batch, with buttons."""
    chat_id: int
    items: list = field(default_factory=list)
    msg: object = None
    shown: object = None   # (text, buttons) currently shown in Telegram
    repost: bool = False   # Send it again so it stays at the bottom of the chat

    def finished(self):
        return all(i.closed for i in self.items)

    def render(self, parallel):
        done = sum(i.state == "done" for i in self.items)
        failed = sum(i.state == "failed" for i in self.items)
        head = "✅ Downloads finished" if self.finished() else "📥 Downloads"
        head += f" ({done}/{len(self.items)}" + (f", {failed} failed)" if failed else ")")
        if not self.finished():
            head += f" · {parallel} at once"
        lines = []
        for n, i in enumerate(self.items, 1):
            name = html.escape(i.name)
            note = f" · <i>{html.escape(i.note)}</i>" if i.note else ""
            if i.state == "downloading":
                speed = (i.current - i.resumed_from) / max(time.monotonic() - i.started, 1e-6)
                lines.append(f"{n}. ⬇ <b>{name}</b>\n<code>{bar(i.current / i.total if i.total else 0)}</code> "
                             f"{i.pct()}% · {i.current / 2**20:.0f}/{mb(i.total)} · {mb(speed)}/s{note}")
            elif i.state == "queued":
                lines.append(f"{n}. ⏳ {name}" + (f" · {i.pct()}%" if i.current else "") + note)
            elif i.state == "paused":
                lines.append(f"{n}. ⏸ {name} · {i.pct()}%")
            elif i.state == "done":
                lines.append(f"{n}. ✅ {name}")
            elif i.state == "cancelled":
                lines.append(f"{n}. ✖ <s>{name}</s>")
            else:
                lines.append(f"{n}. ❌ {name}: {html.escape(i.error)}")
        text = "\n".join([f"<b>{head}</b>", *lines])
        if len(text) > MAX_MSG_LEN:  # Too many files: collapse the finished ones, then cut whole lines
            keep = [l for l, i in zip(lines, self.items) if not i.closed or i.state == "failed"]
            tail = [f"✅ {done} done"] if done else []
            while keep and len("\n".join([f"<b>{head}</b>", *keep, *tail])) > MAX_MSG_LEN:
                keep.pop()
                tail = [f"… {len(lines) - len(keep) - done} more", *([f"✅ {done} done"] if done else [])]
            text = "\n".join([f"<b>{head}</b>", *keep, *tail])
        return text, self.buttons(parallel)

    def buttons(self, parallel):
        rows, room = [], MAX_BUTTONS - 3  # Keep room for the parallelism row
        for n, i in enumerate(self.items, 1):
            if i.state in ACTIONS and len(ACTIONS[i.state]) <= room:
                icons = dict(ACTION_ICONS, resume="🔁" if i.state == "failed" else "▶")
                rows.append([Button.inline(f"{n} {icons[a]}", f"{a}:{i.id}") for a in ACTIONS[i.state]])
                room -= len(ACTIONS[i.state])
        if not self.finished():
            rows.append([Button.inline("➖", "par:-1"), Button.inline(f"{parallel} at once", "noop:0"),
                         Button.inline("➕", "par:1")])
        return rows or None


def buttons_key(rows):
    return [[(b.text, b.data) for b in r] for r in rows or []]


class Libraries:
    """Tells Jellyfin and Plex about new files so they show up right away, without waiting for a scan."""

    def __init__(self):
        env = os.getenv
        self.tasks = set()  # Keeps a reference so running notifications aren't garbage collected
        self.jellyfin_url = env("JELLYFIN_URL", "").rstrip("/")
        self.jellyfin_key = env("JELLYFIN_API_KEY", "")
        self.jellyfin_map = parse_path_map(env("JELLYFIN_PATH_MAP", ""))
        self.plex_url = env("PLEX_URL", "").rstrip("/")
        self.plex_token = env("PLEX_TOKEN", "")
        self.plex_map = parse_path_map(env("PLEX_PATH_MAP", ""))

    def status(self):
        return {"Jellyfin": bool(self.jellyfin_url and self.jellyfin_key), "Plex": bool(self.plex_url and self.plex_token)}

    def updated(self, path):
        """Notifies in the background: a library being down must never delay or break a download."""
        for name, ok in self.status().items():
            if ok:
                task = asyncio.create_task(self._notify(name, path))
                self.tasks.add(task)
                task.add_done_callback(self.tasks.discard)

    async def _notify(self, name, path):
        try:
            if name == "Jellyfin":
                await asyncio.to_thread(self._jellyfin, path)
            else:
                await asyncio.to_thread(self._plex, path)
        except Exception as e:
            log.warning("Unable to notify %s about %s: %s", name, path, e)

    def _jellyfin(self, path):
        body = json.dumps({"Updates": [{"Path": map_path(path, self.jellyfin_map), "UpdateType": "Created"}]}).encode()
        req = urllib.request.Request(f"{self.jellyfin_url}/Library/Media/Updated", data=body, method="POST",
                                     headers={"Content-Type": "application/json",
                                              "Authorization": f'MediaBrowser Token="{self.jellyfin_key}"'})
        urllib.request.urlopen(req, timeout=15).close()
        log.info("Jellyfin notified: %s", path)

    def _plex(self, path):
        folder = os.path.dirname(map_path(path, self.plex_map))
        q = urllib.parse.urlencode({"X-Plex-Token": self.plex_token})
        with urllib.request.urlopen(f"{self.plex_url}/library/sections?{q}", timeout=15) as r:
            root = ET.fromstring(r.read())
        for section in root.iter("Directory"):  # Partial scan of the folder in every library that contains it
            for loc in section.iter("Location"):
                lib = loc.get("path", "").rstrip("/")
                if folder == lib or folder.startswith(lib + "/"):
                    q = urllib.parse.urlencode({"path": folder, "X-Plex-Token": self.plex_token})
                    urllib.request.urlopen(f"{self.plex_url}/library/sections/{section.get('key')}/refresh?{q}",
                                           timeout=15).close()
                    log.info("Plex notified (%s): %s", section.get("title"), folder)


def parse_path_map(text):
    """'/host/a=/lib/a,/host/b=/lib/b' -> [('/host/a', '/lib/a'), ...], longest first."""
    pairs = [tuple(p.strip().rstrip("/") for p in x.split("=", 1)) for x in text.split(",") if "=" in x]
    return sorted(pairs, key=lambda p: -len(p[0]))


def map_path(path, mapping):
    """Translates a path as the bot sees it into the path the media server sees."""
    for src, dst in mapping:
        if path == src or path.startswith(src + "/"):
            return dst + path[len(src):]
    return path


@dataclass
class Browser:
    """A folder picker shown as a message with buttons: for the default folder or for one download."""
    target: object         # "default" or an item id
    path: str
    page: int = 0
    msg: object = None
    dirs: list = field(default_factory=list)

    def render(self, root, title):
        try:
            self.dirs = sorted((d.name for d in os.scandir(self.path) if d.is_dir() and not d.name.startswith(".")),
                               key=str.lower)
        except OSError:
            self.dirs = []
        pages = max(1, math.ceil(len(self.dirs) / BROWSE_PAGE))
        self.page = min(self.page, pages - 1)
        shown = self.dirs[self.page * BROWSE_PAGE:(self.page + 1) * BROWSE_PAGE]
        rows = [[Button.inline(f"📁 {d[:28]}", f"bd:{self.page * BROWSE_PAGE + n + k}")
                 for k, d in enumerate(shown[n:n + 2])] for n in range(0, len(shown), 2)]
        nav = []
        if self.path != root:
            nav.append(Button.inline("⬆ Up", "bu:0"))
        if pages > 1:
            nav += [Button.inline("◀", "bp:-1"), Button.inline(f"{self.page + 1}/{pages}", "noop:0"),
                    Button.inline("▶", "bp:1")]
        if nav:
            rows.append(nav)
        rows.append([Button.inline("✅ Use this folder", "bk:0"), Button.inline("✖ Close", "bx:0")])
        text = f"📁 <b>{html.escape(title)}</b>\n<code>{html.escape(self.path)}</code>"
        if not self.dirs:
            text += "\n<i>No subfolders</i>"
        return text, rows


class Bot:
    def __init__(self, args):
        self.args = args
        self.allowed = {int(x) for x in re.split(r"[,\s]+", args.allowed_users) if x}
        self.client = TelegramClient(os.path.join(args.session_folder, SESSION_NAME),
                                     api_id=args.api_id, api_hash=args.api_hash)
        self.queue_file = os.path.join(args.session_folder, "queue.json")
        self.history_file = os.path.join(args.session_folder, "history.json")
        self.settings_file = os.path.join(args.session_folder, "settings.json")
        self.root = os.path.abspath(args.browse_root)
        settings = read_json(self.settings_file, {})
        self.folder = settings.get("folder") or os.path.abspath(args.download_folder)
        self.segments = settings.get("segments") or args.segments
        self.parallel = max(1, min(MAX_PARALLEL, settings.get("parallel") or args.parallel))
        self.libraries = Libraries()
        self.browsers = {}      # {user_id: Browser}
        self.pending_text = {}  # {user_id: (timestamp, text)}
        self.renaming = {}      # {user_id: (item_id, timestamp)}
        self.reserved = set()   # Paths of downloads not finished yet
        self.boards = {}        # {chat_id: current Board}
        self.live = []          # Boards whose message may still need updates (current and older ones)
        self.items = {}         # {item_id: Item}
        self.waiting = []       # Queued items, in priority order
        self.active = {}        # {item_id: Task}, in start order
        self.next_id = 1
        self.lock = asyncio.Lock()
        self.closing = False

    # --- Persistence: the queue survives restarts, downloads resume from their .part files ---

    def save_settings(self):
        try:
            write_json(self.settings_file, {"folder": self.folder, "parallel": self.parallel, "segments": self.segments})
        except Exception as e:
            log.warning("Unable to save the settings: %s", e)

    def save(self):
        open_items = [i for i in self.items.values() if not i.closed]
        order = {i.id: n for n, i in enumerate(self.waiting)}
        open_items.sort(key=lambda i: (order.get(i.id, -1), i.id))  # Running first, then queue order
        try:
            write_json(self.queue_file, {"next_id": self.next_id, "items": [i.to_json() for i in open_items]})
        except Exception as e:
            log.warning("Unable to save the queue: %s", e)

    def restore(self):
        data = read_json(self.queue_file, {})
        self.next_id = data.get("next_id", 1)
        for d in data.get("items", []):
            item = Item(**d)
            if item.state in ("downloading", "queued"):
                item.state = "queued"
                self.waiting.append(item)
            board = self.boards.get(item.chat_id)
            if board is None:
                board = self.boards[item.chat_id] = Board(item.chat_id, repost=True)
                self.live.append(board)
            item.board = board
            board.items.append(item)
            self.items[item.id] = item
            self.reserved.add(item.path)
        if self.items:
            log.info("Restored %s downloads from the previous run", len(self.items))

    def add_history(self, item):
        history = read_json(self.history_file, [])
        history.append({"name": item.name, "path": item.path, "size": item.total,
                        "at": datetime.datetime.now().isoformat(timespec="seconds")})
        try:
            write_json(self.history_file, history[-HISTORY_LEN:])
        except Exception as e:
            log.warning("Unable to save the history: %s", e)

    # --- Status message: one per chat, refreshed periodically (avoids Telegram flood limits) ---

    async def refresher(self):
        while True:
            await asyncio.sleep(PROGRESS_EVERY_S)
            if self.active:
                self.save()  # Keeps the download positions for resuming
            for board in list(self.live):
                await self.refresh(board)
                if board.finished() and board.shown is not None and board is not self.boards.get(board.chat_id):
                    self.live.remove(board)

    async def refresh(self, board):
        async with self.lock:
            try:
                await self._refresh(board)
            except Exception as e:  # Never let the status message break the bot; retried next tick
                log.debug("Unable to update status of chat %s: %s", board.chat_id, e)

    async def _refresh(self, board):
        text, buttons = board.render(self.parallel)
        key = (text, buttons_key(buttons))
        if board.repost or board.msg is None:
            old = board.msg
            board.msg = await self.client.send_message(board.chat_id, text, parse_mode="html", buttons=buttons)
            board.shown, board.repost = key, False
            if old is not None:
                try:
                    await self.client.delete_messages(board.chat_id, old.id)
                except Exception as e:
                    log.debug("Unable to delete old status: %s", e)
        elif key != board.shown:
            try:
                await self.client.edit_message(board.chat_id, board.msg.id, text, parse_mode="html", buttons=buttons)
            except MessageNotModifiedError:
                pass
            except MessageIdInvalidError:  # The user deleted it: send a new one next time
                board.msg = None
                return
            board.shown = key

    async def send(self, chat_id, text, **kwargs):
        try:
            return await self.client.send_message(chat_id, text, **kwargs)
        except Exception as e:
            log.warning("Unable to send message (%s): %s", e, text)

    # --- File names ---

    def unique_path(self, name, ext, folder=None):
        """A path in the folder not taken nor queued: 'name.ext', 'name (1).ext'..."""
        folder = folder or self.folder
        candidate, n = f"{name}{ext}", 1
        while True:
            path = os.path.join(folder, candidate)
            if path not in self.reserved and not os.path.exists(path) and not os.path.exists(path + ".part"):
                self.reserved.add(path)
                return candidate, path
            candidate, n = f"{name} ({n}){ext}", n + 1

    def pick_name(self, event):
        """Caption, else a text sent just before, else the original file name, else the current date."""
        name = clean_name(event.message.raw_text)
        if not name:
            ts, text = self.pending_text.pop(event.sender_id, (0, ""))
            if time.time() - ts <= FILENAME_MSG_WINDOW_S:
                name = clean_name(text)
        if not name and event.file and event.file.name:
            name = clean_name(os.path.splitext(event.file.name)[0])
        return name or datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")

    def rename(self, item, text):
        name = clean_name(text)
        if not name:
            return None
        return self.relocate(item, name, os.path.dirname(item.path))

    def relocate(self, item, name, folder):
        """Changes the name and/or folder of a download, moving its .part file if it has one."""
        ext = os.path.splitext(item.path)[1]
        if name.endswith(ext):
            name = name[:-len(ext)]
        old = item.path
        if os.path.join(folder, name + ext) == old:  # Same name and folder: nothing to do
            return item.name
        self.reserved.discard(old)
        new_name, new_path = self.unique_path(name, ext, folder)
        if os.path.exists(old + ".part"):  # A running download keeps writing to it: Linux renames open files fine
            try:
                os.rename(old + ".part", new_path + ".part")
            except OSError as e:
                self.reserved.discard(new_path)
                self.reserved.add(old)
                raise RuntimeError(f"can't move it there ({e.strerror})")
        item.name, item.path = new_name, new_path
        self.save()
        return item.name

    # --- Scheduling ---

    def schedule(self):
        """Starts queued items while there are free slots."""
        while self.waiting and len(self.active) < self.parallel and not self.closing:
            item = self.waiting.pop(0)
            item.state = "downloading"
            self.active[item.id] = asyncio.create_task(self.run_item(item))
        self.save()

    async def run_item(self, item):
        try:
            attempt = 0  # Failed tries in a row without progress
            while True:
                before = item.current
                try:
                    await self.download(item)
                    break
                except (asyncio.CancelledError, NoSpace):
                    raise
                except FileReferenceExpiredError as e:
                    item.message, wait, error = None, 1, e  # Fetch the message again to get a fresh reference
                except FloodWaitError as e:
                    wait, error = e.seconds + 1, e
                except Exception as e:
                    wait, error = None, e
                if item.current > before:  # It was progressing: a fresh set of retries
                    attempt = 0
                log.warning("Download error (try %s): %s: %s", attempt + 1, item.name, error)
                if attempt == len(RETRY_WAITS):
                    raise error
                wait = wait or RETRY_WAITS[attempt]
                item.note = f"retrying in {wait}s ({attempt + 1}/{len(RETRY_WAITS)})"
                attempt += 1
                await asyncio.sleep(wait)
                item.note = ""
            item.state, item.note = "done", ""
            self.reserved.discard(item.path)
            self.add_history(item)
            log.info("Download complete: %s", item.path)
            self.libraries.updated(item.path)
        except asyncio.CancelledError:
            item.note = ""  # Paused, cancelled or preempted: whoever stopped it set the new state
        except Exception as e:
            if isinstance(e, NoSpace):
                log.warning("Download failed: %s: %s", item.name, e)
            else:
                log.exception("Download failed: %s", item.name)
            item.state, item.note = "failed", ""
            item.error = (str(e) if isinstance(e, NoSpace) else f"{type(e).__name__}: {e}")[:MAX_ERROR_LEN]
        finally:
            self.active.pop(item.id, None)
            self.schedule()

    async def stop(self, item, new_state):
        """Stops a running download, keeping its .part file for resuming."""
        item.state = new_state
        task = self.active.get(item.id)
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.save()

    def check_space(self, item):
        others = sum(i.total - i.current for i in self.items.values() if i.state == "downloading" and i is not item)
        needed = item.total - item.current + others + SPACE_MARGIN
        free = shutil.disk_usage(os.path.dirname(item.path)).free
        if free < needed:
            raise NoSpace(f"Not enough space: needs {gb(needed)}, {gb(free)} free")

    def plan_segments(self, total, part):
        if os.path.exists(part):  # A .part from an older version: continue it as a single segment
            pos = os.path.getsize(part) // CHUNK * CHUNK
            return [[0, total, min(pos, total)]]
        n = max(1, self.segments) if total >= SEGMENT_MIN else 1
        size = math.ceil(total / n / 2**20) * 2**20 or CHUNK
        return [[s, min(s + size, total), s] for s in range(0, max(total, 1), size)]

    async def download(self, item):
        """Downloads into a .part file with several connections, resuming where it stopped."""
        if item.message is None:
            item.message = await self.client.get_messages(item.chat_id, ids=item.msg_id)
            if item.message is None or not item.message.file:
                raise RuntimeError("the message is no longer available")
        item.total = item.message.file.size or 0
        part = item.path + ".part"
        os.makedirs(os.path.dirname(item.path), exist_ok=True)
        if not item.segments or not os.path.exists(part):
            item.segments = self.plan_segments(item.total, part)
        else:  # Resuming: back off a bit in case the last written data didn't reach the disk
            for seg in item.segments:
                seg[2] = max(seg[0], (seg[2] - RESUME_BACKOFF) // CHUNK * CHUNK)
        self.check_space(item)
        if item.message.photo:  # Small, and Telethon's size for photos isn't what it downloads: one plain request
            return await self.download_photo(item, part)
        item.started, item.resumed_from = time.monotonic(), item.current
        log.info("Downloading: %s (%s segments, from %s)", item.name, len(item.segments), mb(item.current))
        fd = os.open(part, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            try:
                async with asyncio.TaskGroup() as tg:
                    for seg in item.segments:
                        tg.create_task(self.download_segment(item, seg, fd))
            except BaseExceptionGroup as eg:
                raise eg.exceptions[0]
        finally:
            os.close(fd)
        if item.total and item.current != item.total:
            raise RuntimeError(f"incomplete download ({item.current} of {item.total} bytes)")
        part = item.path + ".part"  # item.path may have changed if renamed meanwhile
        os.truncate(part, item.total)
        os.replace(part, item.path)

    async def download_photo(self, item, part):
        item.segments, item.started, item.resumed_from = [[0, item.total, 0]], time.monotonic(), 0
        with open(part, "wb") as f:
            await self.client.download_media(item.message, file=f)
        part = item.path + ".part"  # item.path may have changed if renamed meanwhile
        item.total = os.path.getsize(part)
        item.segments = [[0, item.total, item.total]]
        os.replace(part, item.path)

    async def download_segment(self, item, seg, fd):
        start, end, pos = seg
        if pos >= end:
            return
        chunks = math.ceil((end - pos) / CHUNK)
        async for chunk in self.client.iter_download(item.message.media, offset=pos, limit=chunks,
                                                     request_size=CHUNK, file_size=item.total or None):
            chunk = chunk[:end - seg[2]]
            os.pwrite(fd, chunk, seg[2])
            seg[2] += len(chunk)
            if seg[2] >= end:
                break

    # --- Handlers ---

    async def on_message(self, event):
        if event.sender_id not in self.allowed:
            log.warning("Ignoring message from non-allowed user %s", event.sender_id)
            return
        chat_id = event.chat_id

        if event.text and not event.media:
            if event.text.startswith("/"):
                return await self.command(event)
            item_id, ts = self.renaming.pop(event.sender_id, (None, 0))
            item = self.items.get(item_id)
            if item and not item.closed and time.time() - ts <= RENAME_WINDOW_S:
                name = self.rename(item, event.raw_text)
                await self.send(chat_id, f"✏️ Renamed to \"{name}\"" if name else "✏️ Invalid name, not renamed")
                if item.board:
                    await self.refresh(item.board)
                return
            # When forwarding media with a comment, the text may arrive first and the media second
            self.pending_text[event.sender_id] = (time.time(), event.raw_text)
            return

        if not (event.video or event.document or event.photo):
            await self.send(chat_id, "🗙 Unable to manage message, send videos, photos or documents.")
            return

        file_name, file_path = self.unique_path(self.pick_name(event), get_file_extension(event.message))
        log.info("Queued: %s", file_name)
        board = self.boards.get(chat_id)
        if board is None or (board.finished() and board.shown is not None):
            board = self.boards[chat_id] = Board(chat_id)  # New batch; the old message stays as history
            self.live.append(board)
        item = Item(self.next_id, file_name, file_path, chat_id, event.message.id, board, event.message)
        self.next_id += 1
        self.items[item.id] = item
        board.items.append(item)
        board.repost = True
        self.waiting.append(item)
        self.schedule()

    async def command(self, event):
        cmd = event.text.split()[0].split("@")[0].lower()
        chat_id = event.chat_id
        if cmd == "/status":
            board = self.boards.get(chat_id)
            if board is None or (board.finished() and board.shown is not None):
                return await self.send(chat_id, "Nothing downloading right now.")
            board.repost = True
            await self.refresh(board)
        elif cmd == "/settings":
            text, rows = self.render_settings()
            await self.send(chat_id, text, parse_mode="html", buttons=rows)
        elif cmd == "/space":
            u = shutil.disk_usage(self.folder)
            await self.send(chat_id, f"💾 {gb(u.free)} free of {gb(u.total)} ({u.used / u.total * 100:.0f}% used)")
        elif cmd == "/history":
            history = read_json(self.history_file, [])[-15:]
            lines = [f"{h['at'][5:16].replace('T', ' ')} · {html.escape(h['name'])} · {mb(h['size'])}"
                     for h in reversed(history)]
            await self.send(chat_id, "<b>Last downloads</b>\n" + "\n".join(lines) if lines else "No downloads yet.",
                            parse_mode="html")
        else:
            await self.send(chat_id, HELP)

    def render_settings(self):
        libs = " · ".join(f"{k} {'✅' if v else '—'}" for k, v in self.libraries.status().items())
        text = (f"⚙️ <b>Settings</b>\n"
                f"📁 Download folder: <code>{html.escape(self.folder)}</code>\n"
                f"⬇ Downloads at once: {self.parallel}\n"
                f"🔀 Connections per file: {self.segments}\n"
                f"📺 Libraries: {libs}")
        rows = [[Button.inline("📁 Change download folder", "folder:0")],
                [Button.inline("➖", "par:-1"), Button.inline(f"{self.parallel} at once", "noop:0"), Button.inline("➕", "par:1")],
                [Button.inline("➖", "seg:-1"), Button.inline(f"{self.segments} connections", "noop:0"), Button.inline("➕", "seg:1")]]
        return text, rows

    def browser_title(self, browser):
        if browser.target == "default":
            return "Download folder for new files"
        item = self.items.get(browser.target)
        return f"Folder for \"{item.name}\"" if item else "Folder"

    async def show_browser(self, event, browser):
        text, rows = browser.render(self.root, self.browser_title(browser))
        if browser.msg is None:
            browser.msg = await self.send(event.chat_id, text, parse_mode="html", buttons=rows)
        else:
            try:
                await self.client.edit_message(event.chat_id, browser.msg.id, text, parse_mode="html", buttons=rows)
            except MessageNotModifiedError:
                pass

    async def browse(self, event, action, arg):
        """Handles the folder picker buttons; returns a short note for the user, if any."""
        b = self.browsers.get(event.sender_id)
        if b is None or b.msg is None or b.msg.id != event.message_id:
            return "This folder picker has expired"
        if action == "bd" and 0 <= arg < len(b.dirs):
            b.path, b.page = os.path.join(b.path, b.dirs[arg]), 0
        elif action == "bu" and b.path != self.root and inside(os.path.dirname(b.path), self.root):
            b.path, b.page = os.path.dirname(b.path), 0
        elif action == "bp":
            b.page = max(0, b.page + arg)
        elif action in ("bk", "bx"):
            del self.browsers[event.sender_id]
            note = None
            if action == "bk":
                note = self.choose_folder(b)
            try:
                await self.client.delete_messages(event.chat_id, b.msg.id)
            except Exception:
                pass
            if action == "bk" and b.target == "default":
                text, rows = self.render_settings()
                await self.send(event.chat_id, text, parse_mode="html", buttons=rows)
            return note
        await self.show_browser(event, b)
        return None

    def choose_folder(self, b):
        if b.target == "default":
            self.folder = b.path
            self.save_settings()
            return "New files will go here"
        item = self.items.get(b.target)
        if item is None or item.closed:
            return "That download is already finished"
        try:
            self.relocate(item, item.name, b.path)
        except RuntimeError as e:
            return str(e)
        return "Moved"

    async def on_button(self, event):
        if event.sender_id not in self.allowed:
            return await event.answer("Not allowed")
        action, _, arg = event.data.decode().partition(":")
        if action in ("bd", "bu", "bp", "bk", "bx"):
            return await event.answer(await self.browse(event, action, int(arg)) or "")
        if action in ("par", "seg") and await self.is_settings_message(event):
            await self.apply(action, int(arg), event)
            await event.answer("")
            text, rows = self.render_settings()
            try:
                await event.edit(text, parse_mode="html", buttons=rows)
            except MessageNotModifiedError:
                pass
            return
        note = await self.apply(action, int(arg), event)
        await event.answer(note or "")
        for board in list(self.live):
            if board.msg is not None and board.msg.id == event.message_id:
                await self.refresh(board)

    async def is_settings_message(self, event):
        msg = await event.get_message()
        return bool(msg and msg.raw_text.startswith("⚙️"))

    async def apply(self, action, arg, event=None):
        """Runs a button action; returns a short note for the user, if any."""
        if action == "par":
            self.parallel = max(1, min(MAX_PARALLEL, self.parallel + arg))
            self.save_settings()
            self.schedule()  # Lowering it lets running downloads finish; it applies to the next ones
            return f"{self.parallel} at once"
        if action == "seg":
            self.segments = max(1, min(MAX_SEGMENTS, self.segments + arg))
            self.save_settings()  # Applies to the next files started
            return f"{self.segments} connections per file"
        if action == "folder" and arg == 0 and event is not None:
            self.browsers[event.sender_id] = b = Browser("default", self.folder if inside(self.folder, self.root) else self.root)
            await self.show_browser(event, b)
            return None
        item = self.items.get(arg)
        if item is None:
            return None
        if action == "up" and item.state == "queued":
            self.waiting.remove(item)
            self.waiting.insert(0, item)
            self.save()
        elif action == "now" and item.state == "queued":
            self.waiting.remove(item)
            self.waiting.insert(0, item)
            if len(self.active) >= self.parallel:
                victim = self.items[list(self.active)[-1]]  # The last one started
                await self.stop(victim, "queued")           # Its slot goes to this item
                self.waiting.insert(0, victim)              # And it resumes as soon as there is room
            self.schedule()
        elif action == "pause" and item.state in ("queued", "downloading"):
            if item in self.waiting:
                self.waiting.remove(item)
            await self.stop(item, "paused")
        elif action == "resume" and item.state in ("paused", "failed"):
            item.state, item.error = "queued", ""
            self.waiting.append(item)
            self.schedule()
        elif action == "folder" and not item.closed and event is not None:
            folder = os.path.dirname(item.path)
            self.browsers[event.sender_id] = b = Browser(item.id, folder if inside(folder, self.root) else self.root)
            await self.show_browser(event, b)
        elif action == "rename" and not item.closed and event is not None:
            self.renaming[event.sender_id] = (item.id, time.time())
            await self.send(event.chat_id, f"✏️ Send the new name for \"{item.name}\"")
            return "Send the new name"
        elif action == "cancel" and item.state not in ("done", "cancelled"):
            if item in self.waiting:
                self.waiting.remove(item)
            await self.stop(item, "cancelled")
            if os.path.exists(item.path + ".part"):
                os.remove(item.path + ".part")
            self.reserved.discard(item.path)
            self.save()
            return "Cancelled"
        return None

    async def run(self):
        if not self.allowed:
            log.warning("No allowed users configured (TELEGRAM_BOT_ALLOWED_USERS): the bot will ignore everyone")
        await self.client.start(bot_token=self.args.bot_token)
        self.client.add_event_handler(self.on_message, events.NewMessage(incoming=True))
        self.client.add_event_handler(self.on_button, events.CallbackQuery())
        self.restore()
        self.schedule()
        refresher = asyncio.create_task(self.refresher())
        log.info("Listening for videos (%s parallel downloads)...", self.parallel)
        try:
            await self.client.run_until_disconnected()
        finally:
            self.closing = True
            refresher.cancel()
            for task in self.active.values():
                task.cancel()
            self.save()


async def amain(args):
    # The client is created inside the running loop, so Telethon binds to it
    await Bot(args).run()


def main():
    args = parse_args()
    level = [logging.WARNING, logging.INFO, logging.DEBUG][min(args.verbose, 2)]
    logging.basicConfig(format="%(asctime)s - %(levelname)s - %(message)s", level=level)
    logging.getLogger("telethon").setLevel(max(level, logging.WARNING))
    os.makedirs(args.download_folder, exist_ok=True)
    os.makedirs(args.session_folder, exist_ok=True)
    asyncio.run(amain(args))


if __name__ == "__main__":
    main()
