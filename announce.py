"""Tell a Discord text channel what is playing: one message per song, edited when "next" changes."""

import aiohttp
from discord.utils import escape_markdown

API = "https://discord.com/api/v10"
SETTLE = 3  # ticks a song must stay on screen: its title is stale while loading, and skips would spam


def line(title):
    # Titles come from YouTube and from web visitors: no formatting, masked links or bare URLs.
    return escape_markdown(" ".join(title.split()).replace("://", ": //"))


class Announcer:
    def __init__(self, token, channel_id, url):
        self.headers = {"Authorization": f"Bot {token}", "User-Agent": "DiscordBot (stream-bot, 1.0)"}
        self.messages = f"{API}/channels/{channel_id}/messages"
        self.url = url
        self.session = None
        self.seen, self.count = None, 0
        self.key = self.message_id = self.content = None

    async def send(self, method, suffix, content):
        body = {"content": content, "allowed_mentions": {"parse": []}}
        if method == "POST":
            body["flags"] = 4  # no link preview under every song
        async with self.session.request(method, self.messages + suffix, json=body, headers=self.headers) as response:
            response.raise_for_status()
            return await response.json()

    def message(self, title, next_title):
        upcoming = line(next_title) if next_title else "chưa có bài nào chờ, order đi nào!"
        return f"🎶 **Đang hát:** {line(title)}\n⏭️ **Tiếp theo:** {upcoming}\n🎧 Order nhạc tại: <{self.url}>"

    async def update(self, key, playing, title, next_title):
        if key != self.seen:
            self.seen, self.count = key, 0
        self.count += 1
        if self.count < SETTLE:
            return
        content = self.message(title, next_title)
        if key != self.key:
            if not playing:
                return
            # Recorded before sending, so a refused message is not retried every second.
            self.key, self.content, self.message_id = key, content, None
            self.message_id = (await self.send("POST", "", content))["id"]
        elif content != self.content and self.message_id:
            try:
                await self.send("PATCH", f"/{self.message_id}", content)
            except aiohttp.ClientResponseError as error:
                if error.status != 429:  # rate limited edits are retried, a deleted message is not
                    self.content = content
                raise
            self.content = content
