import unittest
from unittest import mock

import web


def song(letter):
    return {"id": letter * 11, "title": letter}


def page(letter, **changes):
    return {"id": letter * 11, "title": letter, "video": True, "ad": False, "paused": False,
            "ended": False, "time": 5, "duration": 200, **changes}


class PreviousTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.chrome = mock.Mock(start=mock.AsyncMock(), send=mock.AsyncMock())
        self.chrome.evaluate = mock.AsyncMock(return_value=None)
        self.player = web.Player(self.chrome)

    def opened(self):
        return self.chrome.send.await_args.kwargs["url"][-11:]

    async def watch(self, state):
        self.chrome.evaluate.return_value = state
        self.player.started -= web.GRACE + 1
        await self.player.tick()

    async def test_previous_walks_back_and_next_returns(self):
        for letter in "abc":
            await self.player.command("play", song(letter))
        await self.player.command("previous", {})
        self.assertEqual(self.opened(), "b" * 11)
        await self.player.command("previous", {})
        self.assertEqual(self.opened(), "a" * 11)
        self.assertEqual(self.player.queue, [song("b"), song("c")])
        await self.player.command("next", {})
        self.assertEqual(self.opened(), "b" * 11)

    async def test_songs_youtube_picked_itself_are_remembered_but_ads_are_not(self):
        await self.player.command("play", song("a"))
        await self.watch(page("a"))
        await self.watch(page("z", ad=True))
        await self.watch(page("b"))  # autoplay moved on
        await self.player.command("previous", {})
        self.assertEqual(self.opened(), "a" * 11)

    async def test_the_old_page_is_not_recorded_while_the_new_one_loads(self):
        await self.player.command("play", song("a"))
        await self.player.command("play", song("b"))
        self.chrome.evaluate.return_value = page("a")
        await self.player.tick()
        self.assertEqual(self.player.history, [song("a")])

    async def test_without_history_the_song_starts_over(self):
        await self.player.command("play", song("a"))
        self.chrome.send.reset_mock()
        await self.player.command("previous", {})
        self.chrome.send.assert_not_awaited()
        self.assertIn("seekTo(0", self.chrome.evaluate.await_args.args[0])


if __name__ == "__main__":
    unittest.main()
