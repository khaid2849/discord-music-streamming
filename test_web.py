import unicodedata
import unittest
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

import web

SONG = {"id": "dQw4w9WgXcQ", "title": "song"}


def state(**changes):
    return {"video": True, "ended": False, "ad": False, "time": 10, "duration": 200, **changes}


class AdvanceTest(unittest.TestCase):
    def test_rules(self):
        self.assertFalse(web.should_advance(state(), 60))
        self.assertTrue(web.should_advance(state(ended=True), 60))
        self.assertTrue(web.should_advance(state(time=199), 60))
        self.assertTrue(web.should_advance(state(video=False), 60))
        self.assertFalse(web.should_advance(state(ended=True, ad=True), 60))
        self.assertFalse(web.should_advance(state(video=False), 2), "page still loading")


class InputTest(unittest.TestCase):
    def test_only_youtube_links_reach_yt_dlp(self):
        for url in ("http://127.0.0.1:9222/json", "https://youtube.com.evil.test/watch"):
            with mock.patch.object(web.yt_dlp, "YoutubeDL") as ydl, self.assertRaises(ValueError):
                web.search(url)
            ydl.assert_not_called()

    def test_results_without_a_video_id_are_dropped(self):
        entries = {"entries": [SONG, {"id": "UCchannel", "title": "channel"}]}
        with mock.patch.object(web.yt_dlp, "YoutubeDL") as ydl:
            ydl.return_value.__enter__.return_value.extract_info.return_value = entries
            self.assertEqual([r["id"] for r in web.search("song")], [SONG["id"]])

    def test_track_rejects_anything_but_an_id(self):
        for bad in ("javascript:alert(1)", "../../etc", None):
            with self.assertRaises(ValueError):
                web.track({"id": bad})


ANSWER = "bí mật"


class ServerTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        chrome = mock.Mock(start=mock.AsyncMock(), send=mock.AsyncMock())
        chrome.evaluate = mock.AsyncMock(return_value=None)
        self.player = web.Player(chrome)
        server = TestServer(web.make_app(self.player, {"allowed:1", "public.example"}, ANSWER))
        self.client = TestClient(server)
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.cookie = (await self.answer(ANSWER)).cookies["nhac"].value
        self.client.session.cookie_jar.clear()

    async def answer(self, text, client="1.1.1.1", **headers):
        headers = {"Host": "public.example", "X-Forwarded-For": client, **headers}
        return await self.client.post("/api/login", headers=headers, json={"answer": text})

    async def post(self, path, host="allowed:1", **kwargs):
        headers = {"Host": host, "Cookie": f"nhac={self.cookie}"}
        return await self.client.post(path, headers=headers, **kwargs)

    async def test_api_needs_the_cookie_but_the_page_does_not(self):
        for cookie in (None, "nhac=wrong", "nhac="):
            headers = {"Host": "public.example", **({"Cookie": cookie} if cookie else {})}
            for method, path in (("GET", "/api/state"), ("POST", "/api/play")):
                response = await self.client.request(method, path, headers=headers, json=SONG)
                self.assertEqual(response.status, 401, (cookie, path))
        self.player.chrome.send.assert_not_awaited()
        self.assertEqual((await self.client.get("/", headers={"Host": "public.example"})).status, 200)

    async def test_answer_ignores_case_spacing_and_unicode_form(self):
        typed = "  " + unicodedata.normalize("NFD", ANSWER).upper() + " "
        response = await self.answer(typed, **{"X-Forwarded-Proto": "https"})
        self.assertEqual(response.status, 200)
        header = response.headers["Set-Cookie"]
        for flag in ("HttpOnly", "Secure", "SameSite=Strict"):
            self.assertIn(flag, header)
        # No Path, so the browser keeps it to .../api/ and never sends it to other apps on the host.
        self.assertNotIn("Path=", header)

    async def test_wrong_answers_are_limited_per_client_and_in_total(self):
        for _ in range(web.PER_CLIENT):
            self.assertEqual((await self.answer("sai")).status, 401)
        self.assertEqual((await self.answer(ANSWER)).status, 429)
        self.assertEqual((await self.answer(ANSWER, client="2.2.2.2")).status, 200)
        for number in range(web.TOTAL - web.PER_CLIENT):
            await self.answer("sai", client=f"10.0.0.{number}")
        self.assertEqual((await self.answer(ANSWER, client="3.3.3.3")).status, 429)
        with mock.patch.object(web.time, "monotonic", return_value=web.time.monotonic() + web.WINDOW + 1):
            self.assertEqual((await self.answer(ANSWER)).status, 200)

    async def test_blocks_other_hosts_and_form_posts(self):
        self.assertEqual((await self.post("/api/clear", host="evil:1", json={})).status, 403)
        self.assertEqual((await self.post("/api/clear", data="x=1")).status, 415)

    async def test_queueing_while_idle_starts_the_first_song(self):
        other = {"id": "9bZkp7q19f0", "title": "other"}
        response = await self.post("/api/queue", json={"items": [SONG, other]})
        self.assertEqual((await response.json())["queue"], [other])
        self.player.chrome.send.assert_awaited_once_with(
            "Page.navigate", url="https://www.youtube.com/watch?v=dQw4w9WgXcQ"
        )

    async def test_remove_needs_a_matching_id_and_undo_restores_the_position(self):
        a, b, c = ({"id": letter * 11, "title": letter} for letter in "abc")
        self.player.chrome.evaluate.return_value = {"video": True}  # busy, so nothing starts
        await self.post("/api/queue", json={"items": [a, b]})
        stale = await self.post("/api/remove", json={"value": 0, "id": b["id"]})
        self.assertEqual((await stale.json())["queue"], [a, b])
        await self.post("/api/remove", json={"value": 0, "id": a["id"]})
        await self.post("/api/queue", json={"items": [c]})
        restored = await self.post("/api/queue", json={"items": [a], "at": 0})
        self.assertEqual((await restored.json())["queue"], [a, b, c])

    async def test_chosen_volume_is_restored_on_the_next_song(self):
        await self.post("/api/volume", json={"value": 40})
        await self.post("/api/play", json=SONG)
        self.player.chrome.evaluate.reset_mock()
        self.player.chrome.evaluate.return_value = {"video": True}
        await self.player.tick()
        self.assertIn("setVolume(40)", self.player.chrome.evaluate.await_args.args[0])
        self.assertFalse(self.player.restore_volume)

    async def test_move_reorders_and_refuses_a_stale_position(self):
        a, b, c = ({"id": letter * 11, "title": letter} for letter in "abc")
        self.player.chrome.evaluate.return_value = {"video": True}  # busy, so nothing starts
        await self.post("/api/queue", json={"items": [a, b, c]})

        async def move(value, to, song):
            response = await self.post("/api/move", json={"value": value, "to": to, "id": song["id"]})
            return (await response.json())["queue"]

        self.assertEqual(await move(2, 0, c), [c, a, b])
        self.assertEqual(await move(0, 2, c), [a, b, c])
        self.assertEqual(await move(0, 2, b), [a, b, c], "the page's list was out of date")
        self.assertEqual(await move(9, 0, a), [a, b, c])

    async def test_bad_id_is_a_client_error(self):
        self.assertEqual((await self.post("/api/play", json={"id": "nope"})).status, 400)


if __name__ == "__main__":
    unittest.main()
