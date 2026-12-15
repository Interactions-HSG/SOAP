"""Turn twikit's tweet objects into SOAP's plain data.

Nothing in here talks to the network or imports twikit: the functions only
read attributes, so they can be tested and reused without an X account.
"""

from __future__ import annotations

import json
import math
from email.utils import parsedate_to_datetime
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlsplit

from soap.models import MEDIA_ALBUM, MEDIA_IMAGE, MEDIA_TEXT, MEDIA_VIDEO, Post

PLATFORM = "x"

# X's names for the kinds of media a tweet can carry.
PHOTO = "photo"
MOVING = ("video", "animated_gif")  # GIFs are delivered as silent mp4 files

_IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp", ".gif")

# Tweet attributes that hold other twikit objects. They are converted
# explicitly (or left out) instead of being copied into ``raw`` as they are.
_OBJECT_ATTRIBUTES = frozenset(
    {
        "user",
        "media",
        "quote",
        "retweeted_tweet",
        "poll",
        "place",
        "replies",
        "reply_to",
        "related_tweets",
        "thread",
        "created_at_datetime",
    }
)


# ---------------------------------------------------------------------------
# Tweet -> Post
# ---------------------------------------------------------------------------
def tweet_to_post(tweet: Any, feed: str) -> Post | None:
    """Convert one twikit ``Tweet``. Returns ``None`` if it has no id."""
    tweet_id = _attr(tweet, "id")
    if tweet_id in (None, ""):
        return None
    tweet_id = str(tweet_id)
    screen_name = _attr(_attr(tweet, "user"), "screen_name")

    raw = tweet_to_raw(tweet)
    raw["feed"] = feed  # which timeline SOAP read: "foryou" or "following"

    return Post(
        platform=PLATFORM,
        post_id=tweet_id,
        url=f"https://x.com/{screen_name}/status/{tweet_id}" if screen_name else None,
        author=screen_name,
        text=tweet_text(tweet),
        media_type=media_type_of(raw["media"]),
        created_at=to_iso(_attr(tweet, "created_at")),
        like_count=to_int(_attr(tweet, "favorite_count")),
        comment_count=to_int(_attr(tweet, "reply_count")),
        view_count=to_int(_attr(tweet, "view_count")),
        share_count=to_int(_attr(tweet, "retweet_count")),
        # twikit keeps the tweet but drops the "promoted" label of the timeline
        # entry around it, so an advertisement cannot be told apart here.
        is_ad=None,
        raw=raw,
        handle=tweet,
    )


def tweet_text(tweet: Any) -> str | None:
    """The complete text of a tweet.

    For a repost X shortens the text to ``RT @author: beginning...``; the
    complete text of the original tweet is used instead.
    """
    original = _attr(tweet, "retweeted_tweet")
    if original is not None:
        author = _attr(_attr(original, "user"), "screen_name")
        text = _attr(original, "full_text") or _attr(original, "text")
        if author and text:
            return f"RT @{author}: {text}"
    return _attr(tweet, "full_text") or _attr(tweet, "text")


def tweet_to_raw(tweet: Any, include_payload: bool = True) -> dict[str, Any]:
    """A JSON-serialisable dictionary with everything known about a tweet.

    * all plain attributes twikit offers (``full_text``, ``favorite_count``, ...),
    * ``user``: the author's public profile,
    * ``media``: photos / videos with their download addresses,
    * ``quote`` and ``retweeted_tweet``: the tweet that is quoted / reposted,
    * ``payload``: the tweet exactly as X's web API returned it.
    """
    raw = _public_attributes(tweet, skip=_OBJECT_ATTRIBUTES)
    raw["user"] = _public_attributes(_attr(tweet, "user"), skip=_OBJECT_ATTRIBUTES)
    raw["media"] = describe_media(tweet)
    for name in ("quote", "retweeted_tweet"):
        other = _attr(tweet, name)
        raw[name] = None if other is None else tweet_to_raw(other, include_payload=False)
    if include_payload:
        raw["payload"] = _attr(tweet, "_data")
    return json.loads(json.dumps(raw, default=str))


# ---------------------------------------------------------------------------
# Media
# ---------------------------------------------------------------------------
def describe_media(tweet: Any) -> list[dict[str, Any]]:
    """One plain dictionary per photo, video or GIF of a tweet.

    ``download_url`` is the file SOAP saves: the picture itself, or the mp4
    version of a video / GIF with the highest bitrate.
    """
    media = _attr(tweet, "media") or []
    if not media:  # a repost may only carry the media inside the original tweet
        media = _attr(_attr(tweet, "retweeted_tweet"), "media") or []
    return [_describe_one(item) for item in media]


def _describe_one(item: Any) -> dict[str, Any]:
    kind = _attr(item, "type")
    media_url = _attr(item, "media_url")  # for videos this is the preview picture
    entry: dict[str, Any] = {
        "type": kind,
        "id": _attr(item, "id"),
        "media_url": media_url,
        "download_url": None,
        "extension": None,
    }
    if kind == PHOTO:
        entry["download_url"] = media_url
        entry["extension"] = _image_suffix(media_url)
    elif kind in MOVING:
        info = _attr(item, "video_info") or {}
        variants = info.get("variants") or []
        best = best_mp4(variants)
        entry["download_url"] = best.get("url") if best else None
        entry["extension"] = ".mp4"
        entry["bitrate"] = best.get("bitrate") if best else None
        entry["duration_millis"] = info.get("duration_millis")
        entry["variants"] = variants
    return entry


def best_mp4(variants: list[Any]) -> dict[str, Any] | None:
    """The mp4 rendition with the highest bitrate (streaming playlists are ignored)."""
    mp4 = [
        variant
        for variant in variants
        if isinstance(variant, dict) and variant.get("content_type") == "video/mp4" and variant.get("url")
    ]
    return max(mp4, key=lambda variant: variant.get("bitrate") or 0, default=None)


def media_type_of(media: list[dict[str, Any]]) -> str:
    """Map the media of a tweet to SOAP's ``video`` / ``image`` / ``album`` / ``text``."""
    kinds = [item.get("type") for item in media]
    if any(kind in MOVING for kind in kinds):
        return MEDIA_VIDEO
    if len(kinds) == 1:
        return MEDIA_IMAGE
    if len(kinds) > 1:
        return MEDIA_ALBUM
    return MEDIA_TEXT


def _image_suffix(url: Any) -> str:
    suffix = PurePosixPath(urlsplit(str(url or "")).path).suffix.lower()
    return suffix if suffix in _IMAGE_SUFFIXES else ".jpg"


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def to_int(value: Any) -> int | None:
    """``"1,234"`` -> ``1234``; missing or non-numeric values -> ``None``."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) else None
    try:
        return int(str(value).replace(",", "").strip())
    except ValueError:
        return None


def to_iso(created_at: Any) -> str | None:
    """X's ``Wed Oct 10 20:19:24 +0000 2018`` -> ``2018-10-10T20:19:24+00:00``.

    Text that cannot be parsed is returned unchanged. ``parsedate_to_datetime``
    is used because, unlike ``strptime``, it does not depend on the language
    settings of the computer.
    """
    if created_at in (None, ""):
        return None
    text = str(created_at)
    try:
        return parsedate_to_datetime(text).isoformat()
    except (TypeError, ValueError):
        return text


def _attr(obj: Any, name: str, default: Any = None) -> Any:
    """Read an attribute; twikit raises ``KeyError`` when X leaves a field out."""
    try:
        return getattr(obj, name, default)
    except Exception:  # noqa: BLE001 - a missing field must not lose the whole post
        return default


def _public_attributes(obj: Any, skip: frozenset[str] = frozenset()) -> dict[str, Any]:
    """All public attributes of a twikit object that hold plain data."""
    result: dict[str, Any] = {}
    if obj is None:
        return result
    for name in dir(obj):
        if name.startswith("_") or name in skip:
            continue
        try:
            value = getattr(obj, name)
        except Exception:  # noqa: BLE001 - see _attr
            continue
        if not callable(value) and _is_plain(value):
            result[name] = value
    return result


def _is_plain(value: Any) -> bool:
    """``True`` for text, numbers, ``None`` and lists / dictionaries of those."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return True
    if isinstance(value, (list, tuple)):
        return all(_is_plain(item) for item in value)
    if isinstance(value, dict):
        return all(isinstance(key, str) and _is_plain(item) for key, item in value.items())
    return False
