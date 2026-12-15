"""Read the feed items TikAPI returns.

TikAPI hands TikTok's own item objects through. SOAP reads the few fields
below and keeps the complete item in ``Post.raw``, so nothing is lost.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from soap.models import MEDIA_ALBUM, MEDIA_IMAGE, MEDIA_VIDEO, Post

PLATFORM = "tiktok"

_EXTENSION = re.compile(r"^[a-z0-9]{2,5}$")


def post_from_item(item: Any, handle: Any = None) -> Post | None:
    """Turn one feed item into a :class:`Post`. Returns ``None`` if it has no id."""
    if not isinstance(item, dict) or not item.get("id"):
        return None
    post_id = str(item["id"])
    author = _dict(item.get("author"))
    stats = _dict(item.get("stats"))
    text = item.get("desc")
    return Post(
        platform=PLATFORM,
        post_id=post_id,
        url=post_url(author_handle(item), post_id),
        author=author_handle(item) or _text(author.get("nickname")),
        text=text if isinstance(text, str) else None,
        media_type=media_type(item),
        created_at=_iso_time(item.get("createTime")),
        like_count=_count(stats.get("diggCount")),
        comment_count=_count(stats.get("commentCount")),
        view_count=_count(stats.get("playCount")),
        share_count=_count(stats.get("shareCount")),
        is_ad=bool(item["isAd"]) if "isAd" in item else None,
        raw=item,
        handle=handle,
    )


def author_handle(item: dict[str, Any]) -> str | None:
    """The author's ``@handle`` (TikTok calls it ``uniqueId``)."""
    return _text(_dict(item.get("author")).get("uniqueId"))


def post_url(handle: str | None, post_id: str) -> str:
    """Public link to a post. TikTok finds the post by its id, so ``_`` works for an unknown handle."""
    return f"https://www.tiktok.com/@{handle or '_'}/video/{post_id}"


def media_type(item: dict[str, Any]) -> str:
    """``video``, or ``image`` / ``album`` for a photo post with one / several pictures."""
    images = photo_images(item)
    if images is None:
        return MEDIA_VIDEO
    return MEDIA_ALBUM if len(images) > 1 else MEDIA_IMAGE


def photo_images(item: dict[str, Any]) -> list[Any] | None:
    """The pictures of a photo post, or ``None`` if the item is an ordinary video."""
    image_post = item.get("imagePost")
    if not isinstance(image_post, dict):
        return None
    images = image_post.get("images")
    return images if isinstance(images, list) else []


def image_links(item: dict[str, Any]) -> list[list[str]]:
    """For every picture of a photo post: the links it can be downloaded from."""
    links = []
    for image in photo_images(item) or []:
        candidates = _dict(_dict(image).get("imageURL")).get("urlList")
        links.append([url for url in candidates if _is_link(url)] if isinstance(candidates, list) else [])
    return links


def video_links(item: dict[str, Any]) -> list[str]:
    """Direct video links of an item: ``downloadAddr`` first, then ``playAddr``.

    The links are signed by TikTok and stop working after a while.
    """
    video = _dict(item.get("video"))
    links: list[str] = []
    for key in ("downloadAddr", "playAddr"):
        url = video.get(key)
        if _is_link(url) and url not in links:
            links.append(url)
    return links


def video_extension(item: dict[str, Any]) -> str:
    """File extension of the video, ``mp4`` unless the item says otherwise."""
    extension = str(_dict(item.get("video")).get("format") or "").lower()
    return extension if _EXTENSION.match(extension) else "mp4"


# -- small helpers -----------------------------------------------------------
def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _text(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _is_link(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(("http://", "https://"))


def _count(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _iso_time(value: Any) -> str | None:
    """Unix seconds (``createTime``) -> ISO 8601 text in UTC."""
    try:
        seconds = int(value)
        if seconds <= 0:
            return None
        return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return None
