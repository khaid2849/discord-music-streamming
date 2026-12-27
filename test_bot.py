import importlib.metadata
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

import bot


def channel_with(voice):
    channel = mock.Mock()
    channel.guild.voice_client = voice
    channel.connect = mock.AsyncMock()
    return channel


def voice_client(connected=True, playing=False):
    return mock.Mock(
        is_connected=mock.Mock(return_value=connected),
        is_playing=mock.Mock(return_value=playing),
    )


class SinkTest(unittest.TestCase):
    def run_with(self, sink_list):
        with mock.patch.object(bot, "pactl", return_value=sink_list) as pactl:
            bot.ensure_sink()
        return [call.args[0] for call in pactl.call_args_list]

    def test_creates_missing_sink(self):
        calls = self.run_with("0\talsa_output.pci\tmodule\n")
        self.assertEqual(calls, ["list", "load-module", "set-default-sink"])

    def test_reuses_existing_sink(self):
        calls = self.run_with(f"0\talsa_output.pci\tm\n1\t{bot.SINK}\tm\n")
        self.assertEqual(calls, ["list", "set-default-sink"])


@mock.patch.object(bot, "ensure_sink")
@mock.patch.object(bot.discord, "FFmpegPCMAudio")
class StreamingTest(unittest.IsolatedAsyncioTestCase):
    async def test_connects_and_plays(self, audio, _sink):
        voice = voice_client()
        channel = channel_with(None)
        channel.connect.return_value = voice
        await bot.keep_streaming(channel)
        channel.connect.assert_awaited_once_with(self_deaf=True)
        voice.play.assert_called_once()
        audio.assert_called_once_with("discord_stream.monitor", before_options="-f pulse")

    async def test_leaves_a_running_stream_alone(self, _audio, _sink):
        voice = voice_client(playing=True)
        await bot.keep_streaming(channel_with(voice))
        voice.play.assert_not_called()

    async def test_waits_while_reconnecting(self, _audio, _sink):
        voice = voice_client(connected=False)
        channel = channel_with(voice)
        await bot.keep_streaming(channel)
        channel.connect.assert_not_awaited()
        voice.play.assert_not_called()


def voice_channel(number, guild, allowed=True):
    channel = mock.Mock(spec=bot.discord.VoiceChannel, id=number, guild=guild)
    channel.name = f"room {number}"
    channel.permissions_for.return_value = mock.Mock(view_channel=True, connect=True, speak=allowed)
    channel.connect = mock.AsyncMock(return_value=voice_client(playing=True))
    return channel


@mock.patch.object(bot, "ensure_sink")
@mock.patch.object(bot.discord, "FFmpegPCMAudio")
class ChoiceTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.saved = Path(folder.name) / "choice"
        self.guild = mock.Mock(voice_client=None)
        self.home, self.other = voice_channel(1, self.guild), voice_channel(2, self.guild)
        self.guild.voice_channels = [self.home, self.other, voice_channel(3, self.guild, allowed=False)]
        self.client = mock.Mock(get_channel={1: self.home, 2: self.other}.get)

    def stream(self):
        return bot.Stream(self.client, 1, saved=self.saved)

    def connected_to(self, channel):
        voice = voice_client(playing=True)
        voice.channel, voice.disconnect = channel, mock.AsyncMock()
        self.guild.voice_client = voice
        return voice

    async def test_lists_only_channels_where_it_can_be_heard(self, _audio, _sink):
        self.connected_to(self.other)
        state = self.stream().state()
        self.assertEqual([c["id"] for c in state["channels"]], ["1", "2"])
        self.assertEqual(state["current"], "2")

    async def test_switching_reconnects_in_the_new_channel(self, _audio, _sink):
        voice = self.connected_to(self.home)
        voice.disconnect.side_effect = lambda **_: setattr(self.guild, "voice_client", None)
        await self.stream().choose("2")
        voice.disconnect.assert_awaited_once_with(force=True)
        self.other.connect.assert_awaited_once_with(self_deaf=True)

    async def test_leaving_stays_left_even_after_a_restart(self, _audio, _sink):
        voice = self.connected_to(self.home)
        await self.stream().choose(None)
        voice.disconnect.assert_awaited_once_with(force=True)
        self.guild.voice_client = None
        await self.stream().tick()
        self.home.connect.assert_not_awaited()

    async def test_joins_the_configured_channel_until_told_otherwise(self, _audio, _sink):
        await self.stream().tick()
        self.home.connect.assert_awaited_once_with(self_deaf=True)

    async def test_refuses_channels_it_did_not_offer(self, _audio, _sink):
        for wrong in ("3", "999", 2):
            with self.assertRaises(ValueError):
                await self.stream().choose(wrong)
        self.assertFalse(self.saved.exists())

    async def test_control_port_refuses_other_hosts_and_form_posts(self, _audio, _sink):
        client = TestClient(TestServer(bot.control_app(self.stream(), "bot:1")))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        ok = await client.get("/voice", headers={"Host": "bot:1"})
        self.assertEqual(ok.status, 200)
        self.assertEqual((await client.get("/voice", headers={"Host": "evil:1"})).status, 403)
        form = await client.post("/voice", headers={"Host": "bot:1"}, data="channel=2")
        self.assertEqual(form.status, 415)
        self.other.connect.assert_not_awaited()


class VoiceEncryptionTest(unittest.TestCase):
    def test_davey_is_a_version_discord_py_can_drive(self):
        # With davey 0.2, discord.py 2.7.1 keeps the old keys and later joiners hear nothing.
        self.assertTrue(importlib.metadata.version("davey").startswith("0.1."))


if __name__ == "__main__":
    unittest.main()
