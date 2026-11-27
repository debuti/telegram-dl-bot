#!/usr/bin/env python3
"""Telegram bot that downloads the videos and files it receives, one by one."""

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

from telethon import TelegramClient, events
from telethon.errors import MessageIdInvalidError, MessageNotModifiedError
from telethon.tl.types import DocumentAttributeFilename

SESSION_NAME = "telegram-dl-bot"
PROGRESS_EVERY_S = 4       # Seconds between status message updates (avoids Telegram flood limits)
FILENAME_MSG_WINDOW_S = 5  # A text sent this close before a media is used as its file name
MAX_NAME_LEN = 100
MAX_MSG_LEN = 4000          # Telegram allows 4096 characters per message
BAR_WIDTH = 12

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
    name: str
    path: str
    state: str = "queued"  # queued | downloading | done | failed
    current: int = 0
    total: int = 0
    started: float = 0.0
    error: str = ""


def bar(fraction, width=BAR_WIDTH):
    filled = round(max(0.0, min(1.0, fraction)) * width)
    return "▰" * filled + "▱" * (width - filled)


@dataclass
class Board:
    """The single status message of a chat, listing every download of the current batch."""
    chat_id: int
    items: list = field(default_factory=list)
    msg: object = None
    shown: str = ""        # Text currently shown in Telegram
    repost: bool = False   # Send it again so it stays at the bottom of the chat

    def finished(self):
        return all(i.state in ("done", "failed") for i in self.items)

    def render(self):
        done = sum(i.state == "done" for i in self.items)
        failed = sum(i.state == "failed" for i in self.items)
        head = "✅ Downloads finished" if self.finished() else "📥 Downloads"
        head += f" ({done}/{len(self.items)}" + (f", {failed} failed)" if failed else ")")
        lines = []
        for i in self.items:
            name = html.escape(i.name)
            if i.state == "downloading":
                frac = i.current / i.total if i.total else 0
                speed = i.current / max(time.monotonic() - i.started, 1e-6)
                lines.append(f"⬇ <b>{name}</b>\n<code>{bar(frac)}</code> {int(frac * 100)}% · "
                             f"{i.current / 2**20:.0f}/{mb(i.total)} · {mb(speed)}/s")
            elif i.state == "queued":
                lines.append(f"⏳ {name}")
            elif i.state == "done":
                lines.append(f"✅ {name}")
            else:
                lines.append(f"❌ {name}: {html.escape(i.error)}")
        text = "\n".join([f"<b>{head}</b>", *lines])
        if len(text) > MAX_MSG_LEN:  # Too many files: collapse the finished ones
            pending = [l for l, i in zip(lines, self.items) if i.state in ("queued", "downloading")]
            failed_l = [l for l, i in zip(lines, self.items) if i.state == "failed"]
            text = "\n".join([f"<b>{head}</b>", *failed_l, *pending, f"✅ {done} done"])[:MAX_MSG_LEN]
        return text


class Bot:
    def __init__(self, args):
        self.args = args
        self.allowed = {int(x) for x in re.split(r"[,\s]+", args.allowed_users) if x}
        self.client = TelegramClient(os.path.join(args.session_folder, SESSION_NAME),
                                     api_id=args.api_id, api_hash=args.api_hash)
        self.queue = asyncio.Queue()
        self.pending_text = {}  # {user_id: (timestamp, text)}
        self.reserved = set()   # Paths queued but not finished yet
        self.boards = {}        # {chat_id: Board}

    # --- Status message: one per chat, refreshed periodically (avoids Telegram flood limits) ---

    async def refresher(self):
        while True:
            await asyncio.sleep(PROGRESS_EVERY_S)
            for board in list(self.boards.values()):
                try:
                    await self.refresh(board)
                except Exception as e:  # Never let the status message break the bot; retried next tick
                    log.debug("Unable to update status of chat %s: %s", board.chat_id, e)

    async def refresh(self, board):
        text = board.render()
        if board.repost or board.msg is None:
            old = board.msg
            board.msg = await self.client.send_message(board.chat_id, text, parse_mode="html")
            board.shown, board.repost = text, False
            if old is not None:
                try:
                    await self.client.delete_messages(board.chat_id, old.id)
                except Exception as e:
                    log.debug("Unable to delete old status: %s", e)
        elif text != board.shown:
            try:
                await self.client.edit_message(board.chat_id, board.msg.id, text, parse_mode="html")
            except MessageNotModifiedError:
                pass
            except MessageIdInvalidError:  # The user deleted it: send a new one next tick
                board.msg = None
                return
            board.shown = text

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
        if board is None or (board.finished() and board.shown == board.render()):
            board = self.boards[chat_id] = Board(chat_id)  # New batch; the old message stays as history
        item = Item(file_name, file_path)
        board.items.append(item)
        board.repost = True
        await self.queue.put((event, item))

    async def worker(self):
        """Takes downloads from the queue; a failed download never stops the queue."""
        while True:
            event, item = await self.queue.get()
            try:
                await self.download(event, item)
                item.state = "done"
                log.info("Download complete: %s", item.path)
            except Exception as e:
                log.exception("Download failed: %s", item.name)
                item.state, item.error = "failed", f"{type(e).__name__}: {e}"
            finally:
                self.reserved.discard(item.path)
                self.queue.task_done()

    async def download(self, event, item):
        log.info("Downloading: %s", item.name)
        item.state, item.started = "downloading", time.monotonic()
        item.total = getattr(event.file, "size", 0) or 0

        def progress(current, total):
            item.current, item.total = current, total

        # Download to a .part file so incomplete downloads are never mistaken for finished ones
        part = item.path + ".part"
        try:
            await event.download_media(file=part, progress_callback=progress)
            os.replace(part, item.path)
        except BaseException:
            if os.path.exists(part):
                os.remove(part)
            raise

    async def run(self):
        if not self.allowed:
            log.warning("No allowed users configured (TELEGRAM_BOT_ALLOWED_USERS): the bot will ignore everyone")
        await self.client.start(bot_token=self.args.bot_token)
        self.client.add_event_handler(self.on_message, events.NewMessage(incoming=True))
        tasks = [asyncio.create_task(self.worker()) for _ in range(max(1, self.args.parallel))]
        tasks.append(asyncio.create_task(self.refresher()))
        log.info("Listening for videos (%s parallel downloads)...", len(tasks) - 1)
        try:
            await self.client.run_until_disconnected()
        finally:
            for t in tasks:
                t.cancel()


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
