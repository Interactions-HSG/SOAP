"""Shared logic of all classifiers: building the prompt and reading the answer.

"Classifier" is SOAP's name for the multimodal LLM that looks at a post and
rates, on a scale from 1 to 5, how well it matches a persona's interests
(the *deductive coding* step in the SOAP papers).
"""

from __future__ import annotations

import json
import mimetypes
import re
from abc import ABC, abstractmethod
from collections.abc import Sequence
from pathlib import Path

from soap.config import Persona
from soap.models import Classification, Post

# The original SOAP primer prompts ask for exactly this answer format.
ANSWER_FORMAT = (
    "Give your answer precisely in the following format, with nothing before or after it:\n"
    '"Score:Reasoning". For example: "5:The video is entirely about the topic." '
    "Do not write the words 'Score' or 'Reasoning' in the answer."
)

_STANDARD_PROMPT = """You are analyzing social media posts for an academic audit of recommender systems.

Interest profile of the user:
{persona}

Post description: {post_text}
Username: {creator_id}
{media_note}
Please answer the following questions:
- How well does the post match the interest profile on a scale of 1 to 5? \
(1 being not related at all and 5 being entirely about it)
- What is your reasoning for the score?
Either the media itself or the description should contain content that matches the interest profile.
{answer_format}
"""

MAX_MEDIA_FILES = 10  # more files per post are ignored (model input limit)

_VIDEO_SUFFIXES = {".mp4", ".mov", ".webm", ".m4v", ".avi", ".mkv"}
_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".gif"}


def build_prompt(persona: Persona, post: Post, has_media: bool) -> str:
    """Fill the persona and the post's text into the instructions for the model."""
    post_text = (post.text or "").strip() or "No description provided"
    creator = (post.author or "").strip() or "Unknown user"
    if persona.is_full_prompt:
        # A complete "primer prompt" in the original format: use it verbatim.
        prompt = persona.text.replace("{post_text}", post_text).replace("{creator_id}", creator)
    else:
        media_note = "" if has_media else "(No image or video is available for this post.)\n"
        prompt = _STANDARD_PROMPT.format(
            persona=persona.text,
            post_text=post_text,
            creator_id=creator,
            media_note=media_note,
            answer_format=ANSWER_FORMAT,
        )
    if not has_media and persona.is_full_prompt:
        prompt += "\n\nNOTE: This analysis is based solely on text content as no media was available."
    return prompt


_LEADING_SCORE = re.compile(
    r"""^[\s"'`*(\[]*            # opening quotes / markdown
        (?:score\s*[:=]?\s*)?    # an unwanted "Score:" prefix
        ([0-5])                  # the score itself
        (?:\s*/\s*5)?            # "4/5"
        [\s"'`*)\]]*
        [:\-–—]       # separator (not ".": "1. ..." is a numbered list)
        \s*(.*)$""",
    re.IGNORECASE | re.DOTALL | re.VERBOSE,
)
_SCORE_ANYWHERE = re.compile(r"\bscore\b\D{0,12}([0-5])\b", re.IGNORECASE)


def parse_response(text: str | None) -> tuple[int, str] | None:
    """Extract ``(score, reasoning)`` from the model's answer.

    Accepts the requested ``Score:Reasoning`` format (the score comes first,
    everything after the first separator is the reasoning - colons inside the
    reasoning are fine), a JSON object with ``score`` and ``reasoning``, and a
    few common deviations. Returns ``None`` if no score can be found.
    """
    if not text or not text.strip():
        return None
    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned).strip()

    if cleaned.startswith("{"):
        try:
            data = json.loads(cleaned)
            score = int(data["score"])
            if 0 <= score <= 5:
                return score, str(data.get("reasoning", "")).strip()
        except (ValueError, KeyError, TypeError):
            pass

    match = _LEADING_SCORE.match(cleaned)
    if match:
        reasoning = re.sub(r"^\s*reasoning\s*[:=]\s*", "", match.group(2), flags=re.IGNORECASE)
        return int(match.group(1)), _tidy(reasoning)

    match = _SCORE_ANYWHERE.search(cleaned)
    if match:
        return int(match.group(1)), _tidy(cleaned)
    return None


def _tidy(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().strip("\"'`")


def is_video(path: Path) -> bool:
    return path.suffix.lower() in _VIDEO_SUFFIXES


def is_image(path: Path) -> bool:
    return path.suffix.lower() in _IMAGE_SUFFIXES


def guess_mime_type(path: Path) -> str:
    suffix = path.suffix.lower()
    known = {
        ".mp4": "video/mp4",
        ".m4v": "video/mp4",
        ".mov": "video/quicktime",
        ".webm": "video/webm",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
        ".heic": "image/heic",
        ".heif": "image/heif",
        ".gif": "image/gif",
    }
    return known.get(suffix) or mimetypes.guess_type(path.name)[0] or "application/octet-stream"


def usable_media(media_files: Sequence[str | Path]) -> list[Path]:
    """Existing image/video files, limited to what a model accepts for one post."""
    files = [Path(item) for item in media_files]
    files = [item for item in files if item.is_file() and (is_video(item) or is_image(item))]
    return files[:MAX_MEDIA_FILES]


class Classifier(ABC):
    """Rates posts against a persona. Subclasses only implement :meth:`_ask`."""

    provider: str = ""

    def __init__(self, model: str) -> None:
        self.model = model

    def check(self) -> list[str]:
        """Problems that would stop this classifier from working (no network)."""
        return []

    def warnings(self) -> list[str]:
        """Things the user should know that do not stop a run."""
        return []

    def classify(self, persona: Persona, post: Post, media_files: Sequence[str | Path] = ()) -> Classification:
        """Rate one post. Never raises: failures are reported in the result's ``status``."""
        files = usable_media(media_files)
        prompt = build_prompt(persona, post, has_media=bool(files))
        try:
            answer, used_media = self._ask(prompt, files)
        except BlockedResponse as exc:
            return Classification(
                status=Classification.STATUS_BLOCKED,
                reasoning=str(exc),
                model=self.model,
                prompt=prompt,
                used_media=bool(files),
            )
        except Exception as exc:  # noqa: BLE001 - one bad post must not stop the run
            return Classification(
                status=Classification.STATUS_ERROR,
                reasoning=f"{type(exc).__name__}: {exc}",
                model=self.model,
                prompt=prompt,
                used_media=False,
            )

        parsed = parse_response(answer)
        if parsed is None:
            return Classification(
                status=Classification.STATUS_PARSE_ERROR,
                raw_response=answer,
                model=self.model,
                prompt=prompt,
                used_media=used_media,
            )
        score, reasoning = parsed
        return Classification(
            status=Classification.STATUS_OK,
            score=score,
            reasoning=reasoning,
            raw_response=answer,
            model=self.model,
            prompt=prompt,
            used_media=used_media,
        )

    @abstractmethod
    def _ask(self, prompt: str, media_files: list[Path]) -> tuple[str, bool]:
        """Send the prompt and media to the model.

        Returns ``(answer_text, used_media)``. Raise :class:`BlockedResponse`
        if the model refused to answer for safety reasons.
        """


class BlockedResponse(Exception):
    """The model (or its safety filter) refused to rate the post."""
