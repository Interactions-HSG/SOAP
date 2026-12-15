"""An offline stand-in for the LLM, used by ``soap demo`` and the test-suite.

It does not understand anything: it simply counts how many of the persona's
keywords occur in the post text. Never use it for real research.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path

from soap.classifiers.base import Classifier, build_prompt, usable_media
from soap.config import Persona
from soap.models import Classification, Post

_WORD = re.compile(r"[^\W\d_]{4,}")
_STOPWORDS = {
    "about", "also", "analyzing", "answer", "being", "contain", "content", "description", "either",
    "following", "from", "have", "interest", "interested", "itself", "likes", "loves", "media",
    "persona", "please", "post", "posts", "profile", "related", "should", "social", "that", "their",
    "them", "this", "user", "username", "video", "videos", "with", "your",
}  # fmt: skip


class MockClassifier(Classifier):
    provider = "mock"

    def __init__(self) -> None:
        super().__init__(model="mock-keyword-matcher")

    def classify(self, persona: Persona, post: Post, media_files: Sequence[str | Path] = ()) -> Classification:
        files = usable_media(media_files)
        keywords = {word.lower() for word in _WORD.findall(persona.text)} - _STOPWORDS
        words = [word.lower() for word in _WORD.findall(post.text or "")]
        # crude plural handling: "kittens" also matches "kitten"
        hits = sorted(
            keyword for keyword in keywords if any(word.startswith(keyword.rstrip("s")) for word in words)
        )
        score = min(5, 1 + 2 * len(hits))
        reasoning = (
            "The text mentions: " + ", ".join(hits)
            if hits
            else "The text mentions none of the persona's keywords."
        )
        return Classification(
            status=Classification.STATUS_OK,
            score=score,
            reasoning=reasoning,
            raw_response=f"{score}:{reasoning}",
            model=self.model,
            prompt=build_prompt(persona, post, has_media=bool(files)),
            used_media=bool(files),
        )

    def _ask(self, prompt: str, media_files: list[Path]) -> tuple[str, bool]:  # pragma: no cover
        raise NotImplementedError("MockClassifier rates posts in classify() directly")
