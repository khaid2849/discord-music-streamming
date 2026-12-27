import importlib.metadata
import unittest
from unittest import mock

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


class VoiceEncryptionTest(unittest.TestCase):
    def test_davey_is_a_version_discord_py_can_drive(self):
        # With davey 0.2, discord.py 2.7.1 keeps the old keys and later joiners hear nothing.
        self.assertTrue(importlib.metadata.version("davey").startswith("0.1."))


if __name__ == "__main__":
    unittest.main()
