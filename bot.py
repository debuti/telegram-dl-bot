#!/usr/bin/env python3
"""Telegram bot that downloads the videos and files it receives, several at a time."""

import argparse
import asyncio
import datetime
import html
import logging
import mimetypes
import os
import re
import time
from dataclasses import dataclass, field

from telethon import Button, TelegramClient, events
from telethon.errors import MessageIdInvalidError, MessageNotModifiedError
from telethon.tl.types import DocumentAttributeFilename

SESSION_NAME = "telegram-dl-bot"
PROGRESS_EVERY_S = 4       # Seconds between status message updates (avoids Telegram flood limits)
FILENAME_MSG_WINDOW_S = 5  # A text sent this close before a media is used as its file name
MAX_NAME_LEN = 100
MAX_MSG_LEN = 4000          # Telegram allows 4096 characters per message
BAR_WIDTH = 12
MAX_PARALLEL = 5
MAX_BUTTON_ROWS = 20
RESUME_ALIGN = 2**20       # Resumed downloads restart at a 1 MiB boundary (Telegram offset rules)
ACTION_ICONS = {"up": "⏫", "now": "⚡", "pause": "⏸", "resume": "▶", "cancel": "✖"}

log = logging.getLogger("telegram-dl-bot")


def parse_args():
    env = os.getenv
    p = argparse.ArgumentParser(description="Telegram Video Downloader Bot")
    p.add_argument("--api-id", type=int, default=int(env("TELEGRAM_BOT_API_ID", 0)), help="Telegram API ID (default: from env)")
    p.add_argument("--api-hash", default=env("TELEGRAM_BOT_API_HASH", ""), help="Telegram API Hash (default: from env)")
    p.add_argument("--bot-token", default=env("TELEGRAM_BOT_TOKEN", ""), help="Telegram Bot Token (default: from env)")
    p.add_argument("--download-folder", default=env("TELEGRAM_BOT_DL_FOLDER", "downloads"), help="Download folder (default: from env)")
    p.add_argument("--session-folder", default=env("TELEGRAM_BOT_SESSION_FOLDER", "."), help="Folder for the Telegram session file (default: from env or .)")
    p.add_argument("--allowed-users", default=env("TELEGRAM_BOT_ALLOWED_USERS", ""),
                   help="Comma-separated Telegram user IDs allowed to use the bot (default: from env). Empty = nobody.")
    p.add_argument("--parallel", type=int, default=int(env("TELEGRAM_BOT_PARALLEL", 3)),
                   help="Number of simultaneous downloads (default: from env or 3)")
    p.add_argument("-v", "--verbose", action="count", default=0, help="Increase verbosity (-v info, -vv debug)")
    return p.parse_args()


def sanitize_filename(name):
    """Makes a user-given name safe to use as a single file name (no paths, no hidden files)."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    name = name.strip().lstrip(".").strip()
    return name[:MAX_NAME_LEN]


def get_file_extension(message):
    """Extension from the original file name, else from the MIME type, else .mp4."""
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


@dataclass
class Item:
    id: int
    name: str
    path: str
    message: object        # The Telegram message holding the media
    board: object
    state: str = "queued"  # queued | downloading | paused | done | failed | cancelled
    current: int = 0
    total: int = 0
    started: float = 0.0
    resumed_from: int = 0
    error: str = ""

    @property
    def closed(self):
        return self.state in ("done", "failed", "cancelled")


def bar(fraction, width=BAR_WIDTH):
    filled = round(max(0.0, min(1.0, fraction)) * width)
    return "▰" * filled + "▱" * (width - filled)


def pct(item):
    return int(item.current / item.total * 100) if item.total else 0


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
            if i.state == "downloading":
                speed = (i.current - i.resumed_from) / max(time.monotonic() - i.started, 1e-6)
                lines.append(f"{n}. ⬇ <b>{name}</b>\n<code>{bar(i.current / i.total if i.total else 0)}</code> "
                             f"{pct(i)}% · {i.current / 2**20:.0f}/{mb(i.total)} · {mb(speed)}/s")
            elif i.state == "queued":
                lines.append(f"{n}. ⏳ {name}" + (f" · {pct(i)}%" if i.current else ""))
            elif i.state == "paused":
                lines.append(f"{n}. ⏸ {name} · {pct(i)}%")
            elif i.state == "done":
                lines.append(f"{n}. ✅ {name}")
            elif i.state == "cancelled":
                lines.append(f"{n}. ✖ <s>{name}</s>")
            else:
                lines.append(f"{n}. ❌ {name}: {html.escape(i.error)}")
        text = "\n".join([f"<b>{head}</b>", *lines])
        if len(text) > MAX_MSG_LEN:  # Too many files: collapse the finished ones
            keep = [l for l, i in zip(lines, self.items) if not i.closed or i.state == "failed"]
            text = "\n".join([f"<b>{head}</b>", *keep, f"✅ {done} done"])[:MAX_MSG_LEN]
        return text, self.buttons(parallel)

    def buttons(self, parallel):
        actions = {"queued": ("up", "now", "pause", "cancel"), "downloading": ("pause", "cancel"),
                   "paused": ("resume", "cancel"), "failed": ("resume", "cancel")}
        rows = []
        for n, i in enumerate(self.items, 1):
            if i.state in actions and len(rows) < MAX_BUTTON_ROWS:
                icons = dict(ACTION_ICONS, resume="🔁" if i.state == "failed" else "▶")
                rows.append([Button.inline(f"{n} {icons[a]}", f"{a}:{i.id}") for a in actions[i.state]])
        if not self.finished():
            rows.append([Button.inline("➖", "par:-1"), Button.inline(f"{parallel} at once", "noop:0"),
                         Button.inline("➕", "par:1")])
        return rows or None


def buttons_key(rows):
    return [[(b.text, b.data) for b in r] for r in rows or []]


class Bot:
    def __init__(self, args):
        self.args = args
        self.allowed = {int(x) for x in re.split(r"[,\s]+", args.allowed_users) if x}
        self.client = TelegramClient(os.path.join(args.session_folder, SESSION_NAME),
                                     api_id=args.api_id, api_hash=args.api_hash)
        self.parallel = max(1, min(MAX_PARALLEL, args.parallel))
        self.pending_text = {}  # {user_id: (timestamp, text)}
        self.reserved = set()   # Paths of downloads not finished yet
        self.boards = {}        # {chat_id: current Board}
        self.live = []          # Boards whose message may still need updates (current and older ones)
        self.items = {}         # {item_id: Item}
        self.waiting = []       # Queued items, in priority order
        self.active = {}        # {item_id: Task}, in start order
        self.next_id = 1
        self.lock = asyncio.Lock()

    # --- Status message: one per chat, refreshed periodically (avoids Telegram flood limits) ---

    async def refresher(self):
        while True:
            await asyncio.sleep(PROGRESS_EVERY_S)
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

    async def send(self, chat_id, text):
        try:
            return await self.client.send_message(chat_id, text)
        except Exception as e:
            log.warning("Unable to send message (%s): %s", e, text)

    # --- File names ---

    def unique_path(self, name, ext):
        """A path in the download folder not taken nor queued: 'name.ext', 'name (1).ext'..."""
        folder = self.args.download_folder
        candidate, n = f"{name}{ext}", 1
        while True:
            path = os.path.join(folder, candidate)
            if path not in self.reserved and not os.path.exists(path) and not os.path.exists(path + ".part"):
                self.reserved.add(path)
                return candidate, path
            candidate, n = f"{name} ({n}){ext}", n + 1

    def pick_name(self, event):
        """Caption, else a text sent just before, else the current date."""
        name = ""
        if event.message.text:
            log.debug("File name from caption")
            name = sanitize_filename(event.message.text)
        else:
            ts, text = self.pending_text.pop(event.sender_id, (0, ""))
            if time.time() - ts <= FILENAME_MSG_WINDOW_S:
                log.debug("File name from previous message")
                name = sanitize_filename(text)
        return name or datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")

    # --- Scheduling ---

    def schedule(self):
        """Starts queued items while there are free slots."""
        while self.waiting and len(self.active) < self.parallel:
            item = self.waiting.pop(0)
            item.state = "downloading"
            self.active[item.id] = asyncio.create_task(self.run_item(item))

    async def run_item(self, item):
        try:
            await self.download(item)
            item.state = "done"
            self.reserved.discard(item.path)
            log.info("Download complete: %s", item.path)
        except asyncio.CancelledError:
            pass  # Paused, cancelled or preempted: whoever stopped it set the new state
        except Exception as e:
            log.exception("Download failed: %s", item.name)
            item.state, item.error = "failed", f"{type(e).__name__}: {e}"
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

    async def download(self, item):
        """Downloads into a .part file, resuming it if it exists, and renames it when complete."""
        part = item.path + ".part"
        start = os.path.getsize(part) // RESUME_ALIGN * RESUME_ALIGN if os.path.exists(part) else 0
        item.total = item.message.file.size or 0
        item.current = item.resumed_from = start
        item.started = time.monotonic()
        log.info("Downloading: %s (from %s)", item.name, mb(start))
        with open(part, "ab") as f:
            f.truncate(start)
            async for chunk in self.client.iter_download(item.message.media, offset=start, file_size=item.total or None):
                f.write(chunk)
                item.current += len(chunk)
        os.replace(part, item.path)

    # --- Handlers ---

    async def on_message(self, event):
        if event.sender_id not in self.allowed:
            log.warning("Ignoring message from non-allowed user %s", event.sender_id)
            return

        # When forwarding media with a comment, the text may arrive first and the media second
        if event.text and not event.media:
            self.pending_text[event.sender_id] = (time.time(), event.text)
            return

        chat_id = event.chat_id
        if not (event.video or event.document):
            await self.send(chat_id, "🗙 Unable to manage message, send videos or documents.")
            return

        file_name, file_path = self.unique_path(self.pick_name(event), get_file_extension(event.message))
        log.info("Queued: %s", file_name)
        board = self.boards.get(chat_id)
        if board is None or (board.finished() and board.shown is not None):
            board = self.boards[chat_id] = Board(chat_id)  # New batch; the old message stays as history
            self.live.append(board)
        item = Item(self.next_id, file_name, file_path, event.message, board)
        self.next_id += 1
        self.items[item.id] = item
        board.items.append(item)
        board.repost = True
        self.waiting.append(item)
        self.schedule()

    async def on_button(self, event):
        if event.sender_id not in self.allowed:
            return await event.answer("Not allowed")
        action, _, arg = event.data.decode().partition(":")
        note = await self.apply(action, int(arg))
        await event.answer(note or "")
        for board in list(self.live):
            if board.msg is not None and board.msg.id == event.message_id:
                await self.refresh(board)

    async def apply(self, action, arg):
        """Runs a button action; returns a short note for the user, if any."""
        if action == "par":
            self.parallel = max(1, min(MAX_PARALLEL, self.parallel + arg))
            self.schedule()  # Lowering it lets running downloads finish; it applies to the next ones
            return f"{self.parallel} at once"
        item = self.items.get(arg)
        if item is None:
            return None
        if action == "up" and item.state == "queued":
            self.waiting.remove(item)
            self.waiting.insert(0, item)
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
        elif action == "cancel" and not item.state in ("done", "cancelled"):
            if item in self.waiting:
                self.waiting.remove(item)
            await self.stop(item, "cancelled")
            if os.path.exists(item.path + ".part"):
                os.remove(item.path + ".part")
            self.reserved.discard(item.path)
            return "Cancelled"
        return None

    async def run(self):
        if not self.allowed:
            log.warning("No allowed users configured (TELEGRAM_BOT_ALLOWED_USERS): the bot will ignore everyone")
        await self.client.start(bot_token=self.args.bot_token)
        self.client.add_event_handler(self.on_message, events.NewMessage(incoming=True))
        self.client.add_event_handler(self.on_button, events.CallbackQuery())
        refresher = asyncio.create_task(self.refresher())
        log.info("Listening for videos (%s parallel downloads)...", self.parallel)
        try:
            await self.client.run_until_disconnected()
        finally:
            refresher.cancel()
            for task in self.active.values():
                task.cancel()


async def amain(args):
    # The client is created inside the running loop, so Telethon binds to it
    await Bot(args).run()


def main():
    args = parse_args()
    level = [logging.WARNING, logging.INFO, logging.DEBUG][min(args.verbose, 2)]
    logging.basicConfig(format="%(asctime)s - %(levelname)s - %(message)s", level=level)
    os.makedirs(args.download_folder, exist_ok=True)
    os.makedirs(args.session_folder, exist_ok=True)
    asyncio.run(amain(args))


if __name__ == "__main__":
    main()
