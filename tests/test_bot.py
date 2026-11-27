#!/usr/bin/env python3
"""Offline tests with a fake Telegram client. Run: python3 tests/test_bot.py (needs telethon installed)."""

import asyncio
import os
import random
import sys
import tempfile
import types
from html.parser import HTMLParser

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import bot  # noqa: E402

bot.RETRY_WAITS = [0.01] * 5
bot.SEGMENT_MIN = 4 * 2**20
bot.SPACE_MARGIN = 0
FAILS = []


def check(cond, what):
    print(("ok   " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


class FakeFile:
    def __init__(self, size, name="x.mkv"):
        self.size, self.name = size, name


class FakeMessage:
    def __init__(self, msg_id, data, photo=False, text=""):
        self.id, self.data, self.raw_text = msg_id, data, text
        self.photo = photo or None
        self.document = None if photo else types.SimpleNamespace(attributes=[], mime_type="video/x-matroska")
        self.media = self
        self.file = FakeFile(len(data) + (999 if photo else 0))  # Telethon's photo size is not the real one


class FakeClient:
    def __init__(self):
        self.messages, self.sent, self.next_id = {}, [], 1000
        self.fail_after = None   # Raise after serving this many chunks (simulates a dropped connection)
        self.delay = 0

    async def send_message(self, chat_id, text, parse_mode=None, buttons=None):
        n = sum(len(r) for r in buttons or [])
        if n > 100:
            raise ValueError("REPLY_MARKUP_TOO_LONG")
        self.next_id += 1
        m = types.SimpleNamespace(id=self.next_id, text=text, buttons=buttons)
        self.sent.append(m)
        return m

    async def edit_message(self, chat_id, msg_id, text, parse_mode=None, buttons=None):
        await self.send_message(chat_id, text, buttons=buttons)

    async def delete_messages(self, chat_id, ids):
        pass

    async def get_messages(self, chat_id, ids):
        return self.messages.get(ids)

    async def download_media(self, message, file):
        file.write(message.data)

    async def iter_download(self, media, offset, limit, request_size, file_size):
        for n in range(limit):
            if self.fail_after is not None:
                if self.fail_after <= 0:
                    raise ConnectionError("dropped")
                self.fail_after -= 1
            await asyncio.sleep(self.delay)
            chunk = media.data[offset + n * request_size:offset + (n + 1) * request_size]
            if not chunk:
                return
            yield chunk


class TagChecker(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack, self.ok = [], True

    def handle_starttag(self, tag, attrs):
        self.stack.append(tag)

    def handle_endtag(self, tag):
        self.ok = self.ok and bool(self.stack) and self.stack.pop() == tag


def balanced(text):
    p = TagChecker()
    p.feed(text)
    return p.ok and not p.stack


def make_bot(tmp, **kw):
    args = types.SimpleNamespace(api_id=1, api_hash="x", bot_token="x", download_folder=os.path.join(tmp, "dl"),
                                 session_folder=os.path.join(tmp, "data"), allowed_users="1", parallel=2,
                                 segments=4, browse_root=tmp, verbose=0)
    args.__dict__.update(kw)
    os.makedirs(args.session_folder, exist_ok=True)
    b = bot.Bot(args)
    b.client = FakeClient()
    return b


def add(b, data, name, photo=False):
    msg = FakeMessage(len(b.items) + 1, data, photo)
    b.client.messages[msg.id] = msg
    _, path = b.unique_path(name, ".jpg" if photo else ".mkv")
    board = b.boards.setdefault(1, bot.Board(1))
    item = bot.Item(b.next_id, os.path.basename(path), path, 1, msg.id, board, msg)
    b.next_id += 1
    b.items[item.id] = item
    board.items.append(item)
    b.waiting.append(item)
    return item


async def wait_closed(b, items, timeout=10):
    for _ in range(int(timeout / 0.01)):
        if all(i.state not in ("queued", "downloading") for i in items):
            return
        await asyncio.sleep(0.01)


def content_ok(item, data):
    return os.path.exists(item.path) and open(item.path, "rb").read() == data


async def test_downloads():
    with tempfile.TemporaryDirectory() as tmp:
        b = make_bot(tmp)
        big, small = random.randbytes(9 * 2**20 + 12345), random.randbytes(300_000)
        a, c, p = add(b, big, "big"), add(b, small, "small"), add(b, b"photo-bytes", "pic", photo=True)
        b.schedule()
        await wait_closed(b, [a, c, p])
        check(a.state == "done" and content_ok(a, big) and len(a.segments) == 4, "segmented download is byte-exact")
        check(c.state == "done" and content_ok(c, small), "small single-segment download")
        check(p.state == "done" and content_ok(p, b"photo-bytes") and p.total == 11, "photo downloads with real size")


async def test_retries():
    with tempfile.TemporaryDirectory() as tmp:
        b = make_bot(tmp)
        data = random.randbytes(30 * bot.CHUNK)
        b.client.fail_after = 0
        it = add(b, data, "dead")
        b.schedule()
        await wait_closed(b, [it])
        check(it.state == "failed" and "dropped" in it.error, "fails after the retries when there is no progress")

        b = make_bot(tmp, segments=1)
        it = add(b, data, "flaky")
        orig = b.client.iter_download

        async def flaky(*a, **kw):  # Every connection drops after 3 chunks: 10+ drops, but always progressing
            b.client.fail_after = 3
            async for ch in orig(*a, **kw):
                yield ch
        b.client.iter_download = flaky
        bot.RESUME_BACKOFF = 0
        b.schedule()
        await wait_closed(b, [it])
        check(it.state == "done" and content_ok(it, data), "retries reset while the download keeps progressing")
        bot.RESUME_BACKOFF = 8 * 2**20


async def test_controls():
    with tempfile.TemporaryDirectory() as tmp:
        b = make_bot(tmp, parallel=1)
        b.client.delay = 0.05
        data = random.randbytes(6 * 2**20)
        x, y = add(b, data, "x"), add(b, data, "y")
        b.schedule()
        await asyncio.sleep(0.05)
        await b.apply("now", y.id)
        check(y.state == "downloading" and x.state == "queued", "start now preempts the running one")
        await b.apply("pause", y.id)
        check(y.state == "paused" and os.path.exists(y.path + ".part"), "pause keeps the .part")
        sub = os.path.join(tmp, "sub")
        os.makedirs(sub)
        b.relocate(x, x.name, sub)
        check(x.state == "downloading" and x.path.startswith(sub), "move while downloading")
        await b.apply("resume", y.id)
        await wait_closed(b, [x, y])
        check(content_ok(x, data) and content_ok(y, data), "paused and moved downloads finish byte-exact")

        z = add(b, data, "z")
        b.schedule()
        await asyncio.sleep(0.05)
        name = z.name
        b.relocate(z, os.path.splitext(name)[0], os.path.dirname(z.path))
        check(z.name == name, "same folder and name does not add (1)")
        check(b.rename(z, "new name") == "new name.mkv", "rename while downloading")
        await b.apply("cancel", z.id)
        check(z.state == "cancelled" and not os.path.exists(z.path + ".part"), "cancel removes the .part")


async def test_restore():
    with tempfile.TemporaryDirectory() as tmp:
        b = make_bot(tmp, segments=2)
        b.client.delay = 0.05
        data = random.randbytes(8 * 2**20)
        it = add(b, data, "r")
        b.schedule()
        await asyncio.sleep(0.1)
        b.save()
        for t in list(b.active.values()):
            t.cancel()
        await asyncio.sleep(0.05)
        b2 = make_bot(tmp, segments=2)
        b2.client.messages = b.client.messages
        b2.restore()
        b2.schedule()
        await wait_closed(b2, list(b2.items.values()))
        it2 = b2.items[it.id]
        check(it2.state == "done" and content_ok(it2, data), "resumes after a restart byte-exact")


def test_render():
    queued = bot.Board(1, items=[bot.Item(n, f"f{n}", "/x", 1, n) for n in range(30)])
    text, rows = queued.render(3)
    check(sum(len(r) for r in rows) <= 100, "30 queued files: no more than 100 buttons")
    check(rows[-1][1].text == "3 at once", "parallelism row is always there")
    ok = True
    for size in range(150, 400, 7):  # Many lengths, so a cut would sooner or later fall inside a tag
        board = bot.Board(1)
        for n in range(size):
            board.items.append(bot.Item(n, f"<{'a' * (n % 50)}> & {n}", "/x", 1, n,
                                        state=["downloading", "queued", "failed"][n % 3], total=10, error="E" * 50))
        text, _ = board.render(3)
        ok = ok and len(text) <= bot.MAX_MSG_LEN and balanced(text)
        board = bot.Board(1, items=[bot.Item(n, "n" * (n % 13), "/x", 1, n, state="downloading", total=10)
                                    for n in range(size)])
        text, _ = board.render(3)
        ok = ok and len(text) <= bot.MAX_MSG_LEN and balanced(text)
    check(ok, "long boards fit and keep HTML balanced")


def test_inside():
    check(bot.inside("/data/a", "/data") and bot.inside("/data", "/data"), "inside: same and below")
    check(not bot.inside("/data2/a", "/data"), "inside: /data2 is not in /data")
    check(bot.inside("/x", "/"), "inside: everything is in /")


async def main():
    test_render()
    test_inside()
    await test_downloads()
    await test_retries()
    await test_controls()
    await test_restore()
    print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
    sys.exit(1 if FAILS else 0)


asyncio.run(main())
