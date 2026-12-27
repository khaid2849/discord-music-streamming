"""Stream everything this machine plays into a voice channel, chosen from the web remote."""

import asyncio
import logging
import os
import subprocess
from pathlib import Path

import discord
from aiohttp import web
from discord.ext import tasks

SINK = "discord_stream"
CHOICE = Path(__file__).with_name(".voice_channel")  # empty means "left"
log = logging.getLogger("stream-bot")


def pactl(*args):
    return subprocess.run(
        ["pactl", *args], check=True, capture_output=True, text=True, timeout=10
    ).stdout


def ensure_sink():
    """Create the virtual speaker if missing and send all system audio to it."""
    sinks = [line.split("\t")[1] for line in pactl("list", "short", "sinks").splitlines()]
    if SINK not in sinks:
        pactl("load-module", "module-null-sink", f"sink_name={SINK}")
    pactl("set-default-sink", SINK)


async def keep_streaming(channel):
    """Connect and start capturing if either has stopped."""
    voice = channel.guild.voice_client
    if voice is None:
        voice = await channel.connect(self_deaf=True)
    # While discord.py is reconnecting, the client exists but is not connected.
    if not voice.is_connected() or voice.is_playing():
        return
    ensure_sink()
    voice.play(
        discord.FFmpegPCMAudio(f"{SINK}.monitor", before_options="-f pulse"),
        after=lambda error: log.warning("Stream ended: %s", error or "ffmpeg exited"),
        signal_type="music",
    )
    log.info("Streaming to %s", channel.name)


class Stream:
    """Which voice channel the bot should be in."""

    def __init__(self, client, home_id, saved=CHOICE):
        self.client, self.home_id, self.saved = client, home_id, saved
        self.lock = asyncio.Lock()  # the watchdog and the web remote must not connect at once
        try:
            text = saved.read_text().strip()
            self.wanted = int(text) if text else None
        except (OSError, ValueError):
            self.wanted = home_id

    def guild(self):
        home = self.client.get_channel(self.home_id)
        return home and home.guild

    def channels(self):
        """Voice channels of the home server where the bot may be heard."""
        guild = self.guild()
        if not guild:
            return []
        allowed = ((c, c.permissions_for(guild.me)) for c in guild.voice_channels)
        return [c for c, may in allowed if may.view_channel and may.connect and may.speak]

    def state(self):
        guild = self.guild()
        voice = guild and guild.voice_client
        return {
            "channels": [{"id": str(c.id), "name": c.name} for c in self.channels()],
            "current": str(voice.channel.id) if voice and voice.is_connected() else None,
        }

    async def tick(self):
        async with self.lock:
            if self.wanted is None:
                return
            channel = self.client.get_channel(self.wanted)
            if not isinstance(channel, discord.VoiceChannel):
                log.error("No voice channel %s: check the ID and that the bot was invited", self.wanted)
                return
            await keep_streaming(channel)

    async def choose(self, channel_id):
        """Join or switch to a channel; None leaves."""
        channel = None
        if channel_id is not None:
            channel = next((c for c in self.channels() if str(c.id) == channel_id), None)
            if channel is None:
                raise ValueError("Unknown voice channel")
        async with self.lock:
            self.wanted = channel and channel.id
            self.saved.write_text(str(self.wanted or ""))
            guild = self.guild()
            voice = guild and guild.voice_client
            # A fresh connection rather than move_to: the encryption keys start over cleanly.
            if voice and (channel is None or voice.channel != channel):
                await voice.disconnect(force=True)
            if channel:
                await keep_streaming(channel)


def control_app(stream, host):
    """Loopback only; web.py is its one client."""
    @web.middleware
    async def guard(request, handler):
        # A page open in this machine's browser must not be able to drive the bot.
        if request.host != host:
            raise web.HTTPForbidden()
        if request.method == "POST" and request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        if not stream.client.is_ready():
            return web.json_response({"error": "The Discord bot is not running"}, status=503)
        return await handler(request)

    async def state(_request):
        return web.json_response(stream.state())

    async def choose(request):
        try:
            await stream.choose((await request.json())["channel"])
        except (ValueError, KeyError, TypeError):
            return web.json_response({"error": "Unknown voice channel"}, status=400)
        except (discord.DiscordException, TimeoutError) as error:
            log.warning("Could not change voice channel: %s", error)
            return web.json_response({"error": "Could not join that channel"}, status=502)
        return web.json_response(stream.state())

    app = web.Application(middlewares=[guard])
    app.add_routes([web.get("/voice", state), web.post("/voice", choose)])
    return app


def main():
    token = os.environ["DISCORD_TOKEN"]
    channel_id = int(os.environ["VOICE_CHANNEL_ID"])
    port = int(os.environ.get("BOT_PORT") or 8766)
    client = discord.Client(intents=discord.Intents(guilds=True, voice_states=True))

    stream = Stream(client, channel_id)

    @tasks.loop(seconds=5)
    async def watchdog():
        try:
            await stream.tick()
        except Exception:  # an escaped error would stop the loop for good
            log.exception("Could not stream, retrying")

    watchdog.before_loop(client.wait_until_ready)

    async def setup_hook():
        runner = web.AppRunner(control_app(stream, f"127.0.0.1:{port}"), access_log=None)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", port).start()
        watchdog.start()

    client.setup_hook = setup_hook
    ensure_sink()  # so the virtual speaker exists before the player is opened
    client.run(token, root_logger=True)


if __name__ == "__main__":
    main()
