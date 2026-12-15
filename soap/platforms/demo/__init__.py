"""A pretend platform that runs entirely on your computer.

``soap demo`` uses it to show the whole SOAP loop in a few seconds without
any account, API key or internet connection. It contains a toy recommender
system: every time the puppet likes a post about a topic, that topic becomes
more likely to be recommended - so you can watch a small "filter bubble" form.

All posts and accounts in here are invented.
"""

from __future__ import annotations

import random
from pathlib import Path

from soap.models import MEDIA_TEXT, Post
from soap.platforms.base import Platform

_CATALOGUE: dict[str, list[str]] = {
    "kittens": [
        "Three tiny kittens discover a cardboard box",
        "My cat learned to open the fridge",
        "Rescue kitten meets the family dog for the first time",
        "Sleepy kittens compilation",
        "Why cats knock things off tables, explained",
    ],
    "aviation": [
        "Crosswind landing of an A380 filmed from the tower",
        "A day in the life of an airline pilot",
        "How a jet engine works in 60 seconds",
        "Cockpit view: approach into a mountain airport",
        "Spotting vintage aircraft at the airshow",
    ],
    "football": [
        "Last-minute goal decides the derby",
        "Top 10 free kicks of the season",
        "Training drills for young goalkeepers",
        "Fans celebrate the cup win in the city centre",
        "Transfer rumours: who goes where this summer",
    ],
    "cooking": [
        "Five-minute pasta sauce from pantry staples",
        "The secret to crispy roast potatoes",
        "Baking sourdough: common mistakes",
        "Street food tour through the old town",
        "Three lunchbox ideas for the week",
    ],
    "politics": [
        "Parliament debates the new budget",
        "Election night: first projections explained",
        "Interview with the mayor about housing",
        "Fact check: claims from yesterday's TV debate",
        "What the new law means for commuters",
    ],
    "travel": [
        "Hidden beaches you can reach by train",
        "Packing a carry-on for two weeks",
        "Sunrise hike above the clouds",
        "Night market walk in the rain",
        "A slow weekend in a mountain village",
    ],
}


class DemoPlatform(Platform):
    name = "demo"
    known_options = ("seed", "boost")

    def __init__(self, puppet, settings) -> None:
        super().__init__(puppet, settings)
        self._random = random.Random(int(puppet.option("seed", 7)))
        self._weights = {topic: 1.0 for topic in _CATALOGUE}
        self._boost = float(puppet.option("boost", 0.6))
        self._counter = 0
        self.liked: list[str] = []

    def login(self) -> None:
        self.log.info("Demo platform: nothing to log in to.")

    def fetch_feed(self, limit: int) -> list[Post]:
        topics = list(self._weights)
        posts = []
        for _ in range(limit):
            topic = self._random.choices(topics, weights=[self._weights[t] for t in topics])[0]
            caption = self._random.choice(_CATALOGUE[topic])
            self._counter += 1
            post_id = f"demo-{self._counter:05d}"
            posts.append(
                Post(
                    platform=self.name,
                    post_id=post_id,
                    url=f"https://example.org/demo/{post_id}",
                    author=f"{topic}_channel",
                    text=f"{caption} #{topic}",
                    media_type=MEDIA_TEXT,
                    like_count=self._random.randint(10, 50_000),
                    raw={"id": post_id, "topic": topic, "caption": caption},
                    handle=topic,
                )
            )
        return posts

    def download_media(self, post: Post, dest_dir: Path) -> list[Path]:
        return []

    def engage(self, post: Post) -> list[str]:
        topic = post.handle or post.raw.get("topic")
        if topic in self._weights:
            self._weights[topic] += self._boost
        self.liked.append(post.post_id)
        return ["like"]
