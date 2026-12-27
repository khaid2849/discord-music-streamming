import unittest
from unittest import mock

import announce
import web


class AnnouncerTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.announcer = announce.Announcer("token", "1", "https://host/music/")
        self.announcer.send = mock.AsyncMock(return_value={"id": "42"})

    async def ticks(self, *args, times=announce.SETTLE):
        for _ in range(times):
            await self.announcer.update(*args)

    async def test_one_message_per_song_edited_when_next_changes(self):
        await self.ticks("a", True, "Bài A", None, times=10)
        await self.ticks("a", True, "Bài A", "Bài B")
        await self.ticks("b", True, "Bài B", None)
        self.assertEqual([call.args[:2] for call in self.announcer.send.await_args_list],
                         [("POST", ""), ("PATCH", "/42"), ("POST", "")])
        first = self.announcer.send.await_args_list[0].args[2]
        self.assertIn("Bài A", first)
        self.assertIn("<https://host/music/>", first)

    async def test_skipped_and_paused_songs_are_not_announced(self):
        await self.ticks("a", True, "A", None, times=announce.SETTLE - 1)
        await self.ticks("b", False, "B", None)
        self.announcer.send.assert_not_awaited()

    def test_titles_cannot_format_or_link(self):
        text = announce.line("[free nitro](https://evil.example)\n**x**")
        self.assertNotIn("://", text)
        self.assertNotIn("\n", text)
        self.assertNotIn("**", text)
        self.assertTrue(text.startswith("\\["), text)


class PlayerAnnounceTest(unittest.IsolatedAsyncioTestCase):
    async def test_tick_reports_the_page_title_and_the_next_queued_song(self):
        chrome = mock.Mock(send=mock.AsyncMock())
        chrome.evaluate = mock.AsyncMock(return_value={"id": "a" * 11, "video": True, "ad": False, "paused": False,
                                                       "ended": False, "time": 5, "duration": 200, "title": "Thật"})
        player = web.Player(chrome)
        player.announcer = mock.Mock(update=mock.AsyncMock())
        player.queue = [{"id": "b" * 11, "title": "Kế"}]
        player.current = {"id": "a" * 11, "title": "Khách gõ"}
        player.started = player.now() - 60
        await player.tick()
        player.announcer.update.assert_awaited_once_with(("a" * 11, player.started), True, "Thật", "Kế")
        chrome.evaluate.return_value = {**chrome.evaluate.return_value, "ad": True}
        await player.tick()
        player.announcer.update.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
