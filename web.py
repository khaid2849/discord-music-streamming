"""Web remote: search with yt-dlp, play the result in Chrome on this machine."""

import asyncio
import base64
import hmac
import json
import logging
import os
import re
import shutil
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
import yt_dlp
from aiohttp import web

CDP = "http://127.0.0.1:9222"
PROFILE = Path.home() / ".config" / "discord-music-chrome"
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}
GRACE = 8  # seconds a new page gets to load before the queue may move on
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
            raise ValueError("Chỉ nhận link YouTube")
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
        raise ValueError("ID bài hát không hợp lệ")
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
        raise ConnectionError("Không mở được Chrome")


class Player:
    def __init__(self, chrome):
        self.chrome = chrome
        self.queue = []  # shortcut: lost on restart, save to disk if that hurts
        self.current = None
        self.started = 0.0
        self.volume = None
        self.restore_volume = False
        self.lock = asyncio.Lock()

    def now(self):
        return asyncio.get_running_loop().time()

    async def play(self, item):
        await self.chrome.start()
        await self.chrome.send("Page.navigate", url=f"https://www.youtube.com/watch?v={item['id']}")
        self.current, self.started = item, self.now()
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

    async def add(self, items, at=None):
        at = len(self.queue) if at is None else max(0, int(at))
        self.queue[at:at] = items
        state = await self.chrome.evaluate(STATE_JS)
        loading = self.current is not None and self.now() - self.started < GRACE
        if self.queue and not loading and not (state and state["video"]):
            await self.next()

    async def tick(self):
        async with self.lock:
            if not (self.queue or self.restore_volume):
                return
            state = await self.chrome.evaluate(STATE_JS)
            if state and state["video"] and self.restore_volume:
                await self.apply_volume()
                self.restore_volume = False
            if self.queue and state and should_advance(state, self.now() - self.started):
                await self.next()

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
        elif name == "volume":
            self.volume = max(0, min(100, int(data["value"])))
            await self.apply_volume()
        elif name == "remove":
            index = int(data["value"])
            # The queue may have moved since the page drew it, so the ID must still match.
            if 0 <= index < len(self.queue) and self.queue[index]["id"] == data.get("id"):
                del self.queue[index]
        elif name == "clear":
            self.queue.clear()
        else:
            raise web.HTTPNotFound()


def authorized(header, password):
    """Check an HTTP Basic header; any user name, the password must match."""
    try:
        scheme, encoded = header.split(" ", 1)
        given = base64.b64decode(encoded, validate=True).partition(b":")[2]
    except ValueError:
        return False
    return scheme.lower() == "basic" and hmac.compare_digest(given, password.encode())


def make_app(player, allowed_hosts, password):
    @web.middleware
    async def guard(request, handler):
        # Host check stops DNS rebinding; the JSON type stops other sites posting here.
        if request.host not in allowed_hosts:
            raise web.HTTPForbidden(text="Mở trang bằng đúng địa chỉ đã cấu hình")
        if not authorized(request.headers.get("Authorization", ""), password):
            raise web.HTTPUnauthorized(
                headers={"WWW-Authenticate": 'Basic realm="Dieu khien nhac", charset="UTF-8"'}
            )
        if request.method == "POST" and request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        try:
            return await handler(request)
        except (ValueError, KeyError, TypeError) as error:
            return web.json_response({"error": str(error)}, status=400)
        except (yt_dlp.utils.DownloadError, aiohttp.ClientError, ConnectionError) as error:
            log.warning("%s failed: %s", request.path, error)
            return web.json_response({"error": str(error)}, status=502)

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
            task = asyncio.create_task(watch())
            yield
            task.cancel()

    app = web.Application(middlewares=[guard], client_max_size=256 * 1024)
    app.add_routes(
        [
            web.get("/", index),
            web.get("/api/state", state),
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
    password = os.environ.get("WEB_PASSWORD")
    if not password:  # the page may be public, so never start open
        raise SystemExit("Đặt WEB_PASSWORD trong .env")
    hosts = {f"{host}:{port}", os.environ.get("WEB_PUBLIC_HOST") or f"{host}:{port}"}
    app = make_app(Player(Chrome()), hosts, password)
    web.run_app(app, host=host, port=port, access_log=None)


if __name__ == "__main__":
    main()
