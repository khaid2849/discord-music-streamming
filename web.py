"""Web remote: search with yt-dlp, play the result in Chrome on this machine."""

import asyncio
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import time
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
import yt_dlp
from aiohttp import web

from announce import Announcer

CDP = "http://127.0.0.1:9222"
PROFILE = Path.home() / ".config" / "discord-music-chrome"
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}
GRACE = 8  # seconds a new page gets to load before the queue may move on
# Wrong answers allowed per WINDOW seconds: the answer is one word, so guessing must be slow.
WINDOW, PER_CLIENT, TOTAL = 600, 5, 30
COOKIE = "nhac"
log = logging.getLogger("web-remote")

STATE_JS = """(() => {
  const p = document.getElementById('movie_player'), v = p && p.querySelector('video');
  return {
    id: p && p.getVideoData ? p.getVideoData().video_id : null,
    video: !!v && !!v.currentSrc,
    paused: v ? v.paused : true,
    ended: !!v && v.ended,
    time: v ? v.currentTime : 0,
    duration: v && Number.isFinite(v.duration) ? v.duration : 0,
    ad: !!p && p.classList.contains('ad-showing'),
    title: document.title.replace(/^\\(\\d+\\) /, '').replace(/ - YouTube$/, ''),
    volume: p && p.getVolume ? p.getVolume() : 100,
  };
})()"""


def search(query):
    """Return videos for a search phrase or a YouTube video/playlist link."""
    query = query.strip()
    if not query:
        return []
    if query.startswith(("http://", "https://")):
        # yt-dlp will fetch any URL it is given, so only YouTube gets through.
        if urlsplit(query).hostname not in YOUTUBE_HOSTS:
            raise ValueError("Only YouTube links are accepted")
        target = query
    else:
        target = f"ytsearch10:{query}"
    options = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": "in_playlist",
        "playlistend": 200,
        "ignore_no_formats_error": True,  # only the ID and title are needed
    }
    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(target, download=False)
    return [
        {"id": e["id"], "title": e.get("title") or e["id"], "duration": e.get("duration")}
        for e in info.get("entries", [info])
        if VIDEO_ID.fullmatch(e.get("id") or "")
    ]


def track(data):
    """Validate a track sent by the browser."""
    if not isinstance(data, dict) or not VIDEO_ID.fullmatch(str(data.get("id"))):
        raise ValueError("Invalid song ID")
    return {"id": data["id"], "title": str(data.get("title") or data["id"])[:200]}


def should_advance(state, since_start):
    """Whether the next queued song should start now."""
    if since_start < GRACE or state["ad"]:
        return False
    if not state["video"] or state["ended"]:
        return True
    # Move just before the end, so YouTube's own autoplay does not get there first.
    return state["duration"] > 0 and state["duration"] - state["time"] < 1.5


class Chrome:
    """One dedicated Chrome window, driven through its local DevTools port."""

    def __init__(self):
        self.session = None
        self.tab = None

    async def page(self):
        async with self.session.get(f"{CDP}/json/list") as response:
            pages = [t for t in await response.json() if t["type"] == "page"]
        if not pages:
            return None
        page = next((t for t in pages if t["id"] == self.tab), pages[0])
        self.tab = page["id"]
        return page

    async def send(self, method, **params):
        page = await self.page()
        if page is None:
            raise ConnectionError("Chrome has no open tab")
        async with self.session.ws_connect(page["webSocketDebuggerUrl"], max_msg_size=0) as socket:
            await socket.send_json({"id": 1, "method": method, "params": params})
            async for message in socket:
                reply = json.loads(message.data)
                if reply.get("id") == 1:
                    if "error" in reply:
                        raise ConnectionError(reply["error"]["message"])
                    return reply["result"]
        raise ConnectionError("Chrome closed the connection")

    async def evaluate(self, expression):
        """Run JavaScript in the page; None if Chrome is not there."""
        try:
            result = await self.send(
                "Runtime.evaluate", expression=expression, returnByValue=True, userGesture=True
            )
        except (aiohttp.ClientError, ConnectionError):
            return None
        return result["result"].get("value")

    async def running(self):
        try:
            return await self.page() is not None
        except aiohttp.ClientError:
            return False

    async def start(self):
        if await self.running():
            return
        subprocess.Popen(
            [
                shutil.which("google-chrome") or "chromium",
                "--remote-debugging-port=9222",
                f"--user-data-dir={PROFILE}",
                "--autoplay-policy=no-user-gesture-required",
                "--password-store=basic",  # auto-login leaves the keyring locked
                "--no-first-run",
                "--no-default-browser-check",
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for _ in range(40):
            await asyncio.sleep(0.5)
            if await self.running():
                return
        raise ConnectionError("Could not open Chrome")


class Player:
    def __init__(self, chrome):
        self.chrome = chrome
        self.queue = []  # shortcut: lost on restart, save to disk if that hurts
        self.current = None
        self.history = []  # songs left behind, newest last
        self.seen = None  # the song on screen, whoever picked it
        self.started = 0.0
        self.volume = None
        self.restore_volume = False
        self.announcer = None
        self.lock = asyncio.Lock()

    def now(self):
        return asyncio.get_running_loop().time()

    def visit(self, item):
        if self.seen and self.seen["id"] != item["id"]:
            self.history.append(self.seen)
            del self.history[:-100]
        self.seen = item

    def loading_other(self, state):
        """Whether Chrome still shows the page before the song just asked for."""
        loading = self.current is not None and self.now() - self.started < GRACE
        return loading and state["id"] != self.current["id"]

    async def play(self, item, remember=True):
        await self.chrome.start()
        await self.chrome.send("Page.navigate", url=f"https://www.youtube.com/watch?v={item['id']}")
        self.current, self.started = item, self.now()
        if remember:
            self.visit(item)
        else:
            self.seen = item
        self.restore_volume = self.volume is not None  # a new page starts at YouTube's own level

    async def apply_volume(self):
        await self.chrome.evaluate(
            f"(p => p && (p.unMute(), p.setVolume({self.volume})))"
            "(document.getElementById('movie_player')); null"
        )

    async def next(self):
        if self.queue:
            await self.play(self.queue[0])
            self.queue.pop(0)
        else:
            await self.chrome.evaluate("document.querySelector('.ytp-next-button')?.click()")

    async def previous(self):
        if not self.history:
            await self.chrome.evaluate("document.getElementById('movie_player')?.seekTo(0, true); null")
            return
        back, left = self.history[-1], self.seen
        await self.play(back, remember=False)
        self.history.pop()
        if left:
            self.queue.insert(0, left)  # so "next" comes back here

    async def add(self, items, at=None):
        at = len(self.queue) if at is None else max(0, int(at))
        self.queue[at:at] = items
        state = await self.chrome.evaluate(STATE_JS)
        loading = self.current is not None and self.now() - self.started < GRACE
        if self.queue and not loading and not (state and state["video"]):
            await self.next()

    async def tick(self):
        async with self.lock:
            state = await self.chrome.evaluate(STATE_JS)
            if state and state["video"] and self.restore_volume:
                await self.apply_volume()
                self.restore_volume = False
            if state and state["video"] and state.get("id") and not state["ad"] and not self.loading_other(state):
                self.visit({"id": state["id"], "title": state["title"]})
            if self.queue and state and should_advance(state, self.now() - self.started):
                await self.next()
                return  # the state read above belongs to the song just left
        await self.announce(state)

    async def announce(self, state):
        """Outside the lock: a slow Discord must not hold up the buttons."""
        if not (self.announcer and state and state["video"] and state["id"]) or state["ad"]:
            return
        if self.loading_other(state):
            return
        try:
            await self.announcer.update(
                (state["id"], self.started), not (state["paused"] or state["ended"]),
                state["title"], self.queue[0]["title"] if self.queue else None,
            )
        except (aiohttp.ClientError, TimeoutError) as error:
            log.warning("Discord announcement failed: %s", error)

    async def command(self, name, data):
        if name == "play":
            await self.play(track(data))
        elif name == "queue":
            await self.add([track(item) for item in data.get("items", [])][:200], data.get("at"))
        elif name == "pause":
            await self.chrome.evaluate(
                "(v => v && (v.paused ? v.play() : v.pause()))"
                "(document.querySelector('#movie_player video')); null"
            )
        elif name == "next":
            await self.next()
        elif name == "previous":
            await self.previous()
        elif name == "volume":
            self.volume = max(0, min(100, int(data["value"])))
            await self.apply_volume()
        elif name == "remove":
            index = int(data["value"])
            # The queue may have moved since the page drew it, so the ID must still match.
            if 0 <= index < len(self.queue) and self.queue[index]["id"] == data.get("id"):
                del self.queue[index]
        elif name == "move":
            index, to = int(data["value"]), int(data["to"])
            if 0 <= index < len(self.queue) and self.queue[index]["id"] == data.get("id"):
                self.queue.insert(max(0, to), self.queue.pop(index))
        elif name == "clear":
            self.queue.clear()
        else:
            raise web.HTTPNotFound()


def normalize(text):
    return unicodedata.normalize("NFC", text).strip().casefold().encode()


class Gate:
    """The security question: remembers wrong answers and issues the session cookie value."""

    def __init__(self, answer):
        self.answer = normalize(answer)
        self.token = secrets.token_urlsafe(32)  # new on every start, so a restart asks again
        self.failures = []  # (time, client)

    def passed(self, cookie):
        return hmac.compare_digest(cookie.encode(), self.token.encode())

    def blocked(self, client):
        since = time.monotonic() - WINDOW
        self.failures = [f for f in self.failures if f[0] > since]
        return len(self.failures) >= TOTAL or sum(f[1] == client for f in self.failures) >= PER_CLIENT

    def try_answer(self, text, client):
        if hmac.compare_digest(normalize(text), self.answer):
            return True
        self.failures.append((time.monotonic(), client))
        return False


def make_app(player, allowed_hosts, answer):
    gate = Gate(answer)

    @web.middleware
    async def guard(request, handler):
        # Host check stops DNS rebinding; the JSON type stops other sites posting here.
        if request.host not in allowed_hosts:
            raise web.HTTPForbidden(text="Mở trang bằng đúng địa chỉ đã cấu hình")
        if request.method == "POST" and request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        try:
            if request.path not in ("/", "/api/login") and not gate.passed(request.cookies.get(COOKIE, "")):
                return web.json_response({"error": "Answer the question first"}, status=401)
            return await handler(request)
        except (ValueError, KeyError, TypeError) as error:
            return web.json_response({"error": str(error)}, status=400)
        except (yt_dlp.utils.DownloadError, aiohttp.ClientError, ConnectionError) as error:
            log.warning("%s failed: %s", request.path, error)
            return web.json_response({"error": str(error)}, status=502)

    async def login(request):
        data = await request.json()
        # Behind Tailscale every connection is local; the visitor is the last forwarded address.
        client = request.headers.get("X-Forwarded-For", request.remote or "").split(",")[-1].strip()
        if gate.blocked(client):
            return web.json_response({"error": "Too many wrong answers, try again in 10 minutes"}, status=429)
        if not gate.try_answer(str(data["answer"]), client):
            log.warning("Wrong answer from %s", client)
            return web.json_response({"error": "Not quite, try again"}, status=401)
        response = web.json_response({})
        response.set_cookie(
            COOKIE, gate.token, max_age=30 * 86400, path="", httponly=True, samesite="Strict",
            secure=request.headers.get("X-Forwarded-Proto") == "https",
        )
        return response

    async def index(_request):
        return web.FileResponse(Path(__file__).with_name("index.html"))

    async def state(_request):
        return web.json_response(
            {"player": await player.chrome.evaluate(STATE_JS), "queue": player.queue}
        )

    async def find(request):
        data = await request.json()
        return web.json_response(await asyncio.to_thread(search, str(data["q"])))

    async def command(request):
        data = await request.json()
        async with player.lock:
            await player.command(request.match_info["name"], data)
        return web.json_response({"queue": player.queue})

    async def background(_app):
        async def watch():
            while True:
                await asyncio.sleep(1)
                try:
                    await player.tick()
                except Exception:  # keep the queue alive whatever Chrome does
                    log.exception("Queue check failed")

        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
            player.chrome.session = session
            if player.announcer:
                player.announcer.session = session
            task = asyncio.create_task(watch())
            yield
            task.cancel()

    app = web.Application(middlewares=[guard], client_max_size=256 * 1024)
    app.add_routes(
        [
            web.get("/", index),
            web.get("/api/state", state),
            web.post("/api/login", login),
            web.post("/api/search", find),
            web.post("/api/{name}", command),
        ]
    )
    app.cleanup_ctx.append(background)
    return app


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    host = os.environ.get("WEB_HOST") or "127.0.0.1"
    port = int(os.environ.get("WEB_PORT") or 8765)
    answer = os.environ.get("WEB_ANSWER")
    if not answer:  # the page may be public, so never start open
        raise SystemExit("Đặt WEB_ANSWER trong .env")
    hosts = {f"{host}:{port}", os.environ.get("WEB_PUBLIC_HOST") or f"{host}:{port}"}
    player = Player(Chrome())
    channel, url = os.environ.get("ANNOUNCE_CHANNEL_ID"), os.environ.get("WEB_PUBLIC_URL")
    if channel and url:
        player.announcer = Announcer(os.environ["DISCORD_TOKEN"], channel, url)
    app = make_app(player, hosts, answer)
    web.run_app(app, host=host, port=port, access_log=None)


if __name__ == "__main__":
    main()
