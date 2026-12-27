"""Join one voice channel and stream everything this machine plays into it."""

import logging
import os
import subprocess

import discord
from discord.ext import tasks

SINK = "discord_stream"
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


def main():
    token = os.environ["DISCORD_TOKEN"]
    channel_id = int(os.environ["VOICE_CHANNEL_ID"])
    client = discord.Client(intents=discord.Intents(guilds=True, voice_states=True))

    @tasks.loop(seconds=5)
    async def watchdog():
        channel = client.get_channel(channel_id)
        if not isinstance(channel, discord.VoiceChannel):
            log.error("No voice channel %s: check the ID and that the bot was invited", channel_id)
            return
        try:
            await keep_streaming(channel)
        except Exception:  # an escaped error would stop the loop for good
            log.exception("Could not stream, retrying")

    watchdog.before_loop(client.wait_until_ready)

    async def setup_hook():
        watchdog.start()

    client.setup_hook = setup_hook
    ensure_sink()  # so the virtual speaker exists before the player is opened
    client.run(token, root_logger=True)


if __name__ == "__main__":
    main()
