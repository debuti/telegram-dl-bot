#!/usr/bin/env python3
"""Telegram bot that downloads the videos and files it receives, one by one."""

import argparse
import asyncio
import datetime
import logging
import mimetypes
import os
import re
import time

from telethon import TelegramClient, events
from telethon.tl.types import DocumentAttributeFilename

SESSION_NAME = "telegram-dl-bot"
PROGRESS_EVERY_S = 5       # Min seconds between progress edits (avoids Telegram flood limits)
FILENAME_MSG_WINDOW_S = 5  # A text sent this close before a media is used as its file name
MAX_NAME_LEN = 100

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
    return f"{n / 1024 / 1024:.2f} MB"


class Bot:
    def __init__(self, args):
        self.args = args
        self.allowed = {int(x) for x in re.split(r"[,\s]+", args.allowed_users) if x}
        self.client = TelegramClient(os.path.join(args.session_folder, SESSION_NAME),
                                     api_id=args.api_id, api_hash=args.api_hash)
        self.queue = asyncio.Queue()
        self.pending_text = {}  # {user_id: (timestamp, text)}
        self.reserved = set()   # Paths queued but not finished yet

    # --- Messaging helpers: a failed status message must never break a download ---

    async def send(self, chat_id, text):
        try:
            return await self.client.send_message(chat_id, text)
        except Exception as e:
            log.warning("Unable to send message (%s): %s", e, text)

    async def edit(self, chat_id, msg, text):
        if msg is None:
            return await self.send(chat_id, text)
        try:
            await self.client.edit_message(chat_id, msg.id, text)
        except Exception as e:
            log.debug("Unable to edit message (%s): %s", e, text)
        return msg

    async def notify(self, chat_id, msg, text, tries=6):
        """For important messages (done/failed): retry with capped backoff, without blocking the bot."""
        wait = 1
        for _ in range(tries):
            try:
                if msg is None:
                    await self.client.send_message(chat_id, text)
                else:
                    await self.client.edit_message(chat_id, msg.id, text)
                return
            except Exception as e:
                log.debug("Unable to notify (%s), retrying in %ss", e, wait)
                await asyncio.sleep(wait)
                wait = min(wait * 2, 60)
        log.warning("Gave up notifying: %s", text)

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
        body = f"📥 Queued \"{file_name}\" for download."
        log.info(body)
        msg = await self.send(chat_id, body)
        await self.queue.put((event, chat_id, file_name, file_path, msg))

    async def worker(self):
        """Processes downloads one by one; a failed download never stops the queue."""
        while True:
            event, chat_id, file_name, file_path, msg = await self.queue.get()
            try:
                await self.download(event, chat_id, file_name, file_path, msg)
            except Exception as e:
                log.exception("Download failed: %s", file_name)
                await self.notify(chat_id, msg, f"❌ Download failed: \"{file_name}\" ({type(e).__name__}: {e})")
            finally:
                self.reserved.discard(file_path)
                self.queue.task_done()

    async def download(self, event, chat_id, file_name, file_path, msg):
        log.info("Downloading: %s", file_name)
        msg = await self.edit(chat_id, msg, f"⬇ Downloading: \"{file_name}\"...")
        last = 0

        async def progress(current, total):
            nonlocal last
            now = time.monotonic()
            if not total or now - last < PROGRESS_EVERY_S:
                return
            last = now
            await self.edit(chat_id, msg, f"⬇ Downloading: \"{file_name}\"... "
                                          f"{int(current / total * 100)}% ({mb(current)} / {mb(total)})")

        # Download to a .part file so incomplete downloads are never mistaken for finished ones
        part = file_path + ".part"
        try:
            await event.download_media(file=part, progress_callback=progress)
            os.replace(part, file_path)
        except BaseException:
            if os.path.exists(part):
                os.remove(part)
            raise

        body = f"✅ Download complete: `{file_path}`"
        log.info(body)
        await self.notify(chat_id, msg, body)

    async def run(self):
        if not self.allowed:
            log.warning("No allowed users configured (TELEGRAM_BOT_ALLOWED_USERS): the bot will ignore everyone")
        await self.client.start(bot_token=self.args.bot_token)
        self.client.add_event_handler(self.on_message, events.NewMessage(incoming=True))
        worker = asyncio.create_task(self.worker())
        log.info("Listening for videos...")
        try:
            await self.client.run_until_disconnected()
        finally:
            worker.cancel()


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
