"""Turning Instagram's raw API items into SOAP ``Post`` objects.

Everything in this module is plain data handling: nothing here talks to the
network. An "item" is the dictionary Instagram's mobile API returns for one
post. SOAP keeps that dictionary unchanged in ``Post.raw`` because it holds
many fields (for example the gen-AI labels) that are lost otherwise.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlsplit

from soap.models import MEDIA_ALBUM, MEDIA_IMAGE, MEDIA_TEXT, MEDIA_VIDEO, Post

PLATFORM_NAME = "instagram"

# Instagram's own numbers for the kind of a post.
_IG_MEDIA_TYPES = {1: MEDIA_IMAGE, 2: MEDIA_VIDEO, 8: MEDIA_ALBUM}

# Posts ("media") have 19-digit ids. Users, comments and locations have shorter
# ones, which is how the Explore page search tells them apart.
_MEDIA_PK_DIGITS = 19

# Fields Instagram adds to an item when it is a paid advertisement.
_AD_MARKERS = ("ad_id", "ad_action", "ad_metadata", "dr_ad_type", "injected")

_FULL_MEDIA_ID = re.compile(r"^\d+_\d+$")

_CONTENT_TYPES = {
    "video/mp4": "mp4",
    "video/quicktime": "mov",
    "video/webm": "webm",
    "image/jpeg": "jpg",
    "image/heic": "heic",
    "image/heif": "heic",
    "image/webp": "webp",
    "image/png": "png",
}
_KNOWN_EXTENSIONS = {"mp4", "mov", "webm", "jpg", "heic", "webp", "png"}


@dataclass(frozen=True)
class MediaSource:
    """One downloadable file of a post."""

    url: str
    kind: str
    """``video`` or ``image``."""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def to_json_safe(data: Any) -> Any:
    """Return a copy of ``data`` that can always be stored as JSON."""
    return json.loads(json.dumps(data, default=str))


def _as_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _first_int(item: dict[str, Any], *keys: str) -> int | None:
    for key in keys:
        number = _as_int(item.get(key))
        if number is not None:
            return number
    return None


def _iso_time(value: Any) -> str | None:
    """Convert Instagram's ``taken_at`` (seconds since 1970) to ISO 8601 text in UTC."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        moment = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc).isoformat()
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return str(value)
    while seconds > 1e11:  # some fields are in milli- or microseconds
        seconds /= 1000
    try:
        return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _area(candidate: dict[str, Any]) -> int:
    return (_as_int(candidate.get("width")) or 0) * (_as_int(candidate.get("height")) or 0)


def _best_video_url(item: dict[str, Any]) -> str | None:
    versions = [v for v in item.get("video_versions") or [] if isinstance(v, dict) and v.get("url")]
    if not versions:
        return None
    return str(max(versions, key=_area)["url"])


def _best_image_url(item: dict[str, Any]) -> str | None:
    images = item.get("image_versions2") or {}
    candidates = [c for c in images.get("candidates") or [] if isinstance(c, dict) and c.get("url")]
    if not candidates:
        return None

    def quality(candidate: dict[str, Any]) -> tuple[int, bool]:
        # Largest picture wins; at equal size a JPEG is preferred over HEIC.
        return _area(candidate), ".heic" not in urlsplit(str(candidate["url"])).path.lower()

    return str(max(candidates, key=quality)["url"])


# ---------------------------------------------------------------------------
# Item -> Post
# ---------------------------------------------------------------------------
def media_kind(item: dict[str, Any]) -> str:
    """SOAP's media type (``video``, ``image``, ``album``) of an Instagram item."""
    kind = _IG_MEDIA_TYPES.get(_as_int(item.get("media_type")) or 0)
    if kind:
        return kind
    if item.get("carousel_media"):
        return MEDIA_ALBUM
    if item.get("video_versions"):
        return MEDIA_VIDEO
    if item.get("image_versions2"):
        return MEDIA_IMAGE
    return MEDIA_TEXT


def looks_like_ad(item: dict[str, Any]) -> bool | None:
    """``True`` if the item carries Instagram's advertisement markers, otherwise ``None``.

    SOAP knows no reliable sign for "this is not an ad", so a post without
    markers is recorded as "unknown" rather than as ``False``. Paid
    partnerships between a creator and a brand are *not* counted as ads; they
    stay visible in the raw data (``is_paid_partnership``, ``sponsor_tags``).
    """
    if item.get("product_type") == "ad" or any(item.get(marker) for marker in _AD_MARKERS):
        return True
    return None


def post_url(item: dict[str, Any]) -> str | None:
    """Public link: ``/reel/<code>/`` for Reels, ``/p/<code>/`` for everything else."""
    code = item.get("code")
    if not code:
        return None
    section = "reel" if item.get("product_type") == "clips" else "p"
    return f"https://www.instagram.com/{section}/{code}/"


def post_from_item(item: dict[str, Any], handle: Any = None) -> Post:
    """Build a :class:`~soap.models.Post` from one raw Instagram item."""
    pk = item.get("pk") or str(item.get("id") or "").split("_")[0]
    if not pk:
        raise ValueError("Instagram returned an item without an id.")
    user = item.get("user") if isinstance(item.get("user"), dict) else {}
    caption = item.get("caption") if isinstance(item.get("caption"), dict) else {}
    return Post(
        platform=PLATFORM_NAME,
        post_id=str(pk),
        url=post_url(item),
        author=user.get("username"),
        text=caption.get("text") or "",
        media_type=media_kind(item),
        created_at=_iso_time(item.get("taken_at")),
        like_count=_as_int(item.get("like_count")),
        comment_count=_as_int(item.get("comment_count")),
        view_count=_first_int(item, "play_count", "ig_play_count", "view_count", "video_view_count"),
        share_count=_as_int(item.get("reshare_count")),
        is_ad=looks_like_ad(item),
        raw=to_json_safe(item),
        handle=handle,
    )


def full_media_id(item: dict[str, Any]) -> str | None:
    """The id Instagram needs for a like: ``<post id>_<author id>``, if the item has it."""
    candidate = str(item.get("id") or "")
    if _FULL_MEDIA_ID.match(candidate):
        return candidate
    user = item.get("user") if isinstance(item.get("user"), dict) else {}
    pk = item.get("pk")
    user_pk = user.get("pk") or user.get("pk_id") or user.get("id")
    if pk and user_pk and str(pk).isdigit() and str(user_pk).isdigit():
        return f"{pk}_{user_pk}"
    return None


# ---------------------------------------------------------------------------
# Explore page
# ---------------------------------------------------------------------------
def _is_media_pk(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return len(str(value)) == _MEDIA_PK_DIGITS
    return isinstance(value, str) and value.isdigit() and len(value) == _MEDIA_PK_DIGITS


def find_media_pks(data: Any) -> list[str]:
    """Collect the ids of all posts in an Explore page response.

    The response is deeply nested and its layout changes often, so SOAP simply
    walks through all of it and picks up every post id (``pk``) in the order
    of appearance. The single pictures inside an album are skipped: they are
    part of their album, not recommendations of their own.
    """
    found: list[str] = []
    seen: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "pk" and _is_media_pk(value):
                    if str(value) not in seen:
                        seen.add(str(value))
                        found.append(str(value))
                elif key != "carousel_media":
                    walk(value)
        elif isinstance(node, list):
            for entry in node:
                walk(entry)

    walk(data)
    return found


# ---------------------------------------------------------------------------
# Downloads
# ---------------------------------------------------------------------------
def _single_source(item: dict[str, Any]) -> MediaSource | None:
    video_url = _best_video_url(item)
    if video_url and _as_int(item.get("media_type")) != 1:
        return MediaSource(url=video_url, kind=MEDIA_VIDEO)
    image_url = _best_image_url(item)
    if image_url and _as_int(item.get("media_type")) != 2:
        return MediaSource(url=image_url, kind=MEDIA_IMAGE)
    return None


def media_sources(item: dict[str, Any]) -> list[MediaSource]:
    """The files that make up a post: one video, one image, or all parts of an album.

    Returns an empty list if any part has no download link, so that the caller
    asks Instagram again instead of saving half an album.
    """
    parts = item.get("carousel_media") if media_kind(item) == MEDIA_ALBUM else [item]
    sources = [_single_source(part) for part in parts or [] if isinstance(part, dict)]
    if not sources or any(source is None for source in sources):
        return []
    return [source for source in sources if source is not None]


def file_extension(url: str, content_type: str | None, kind: str) -> str:
    """File ending for a download, taken from what the server actually delivered."""
    mime = (content_type or "").split(";")[0].strip().lower()
    if mime in _CONTENT_TYPES:
        return _CONTENT_TYPES[mime]
    suffix = PurePosixPath(urlsplit(url).path).suffix.lower().lstrip(".")
    suffix = {"jpeg": "jpg", "heif": "heic"}.get(suffix, suffix)
    if suffix in _KNOWN_EXTENSIONS:
        return suffix
    return "mp4" if kind == MEDIA_VIDEO else "jpg"
