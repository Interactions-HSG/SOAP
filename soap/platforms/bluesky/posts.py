"""Translate Bluesky's feed JSON into SOAP :class:`~soap.models.Post` objects.

Every function here works on the stored JSON of a feed item (``Post.raw``), so
a post that was just fetched and a post that is read back from the database
after a restart are handled by exactly the same code. Nothing in this module
talks to the network.

Layout of ``raw`` (Bluesky's own ``feedViewPost`` format, unchanged)::

    {"post": {"uri": "at://did:plc:.../app.bsky.feed.post/3k...",
              "cid": "...",
              "author": {"did": "did:plc:...", "handle": "name.bsky.social"},
              "record": {"text": "...", "createdAt": "...", "embed": {...}},
              "embed": {...},            # ready-to-use media links
              "likeCount": 1, "replyCount": 2, "repostCount": 3},
     "reason": {...}, "reply": {...}}    # only for reposts / replies
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from soap.models import MEDIA_ALBUM, MEDIA_IMAGE, MEDIA_TEXT, MEDIA_VIDEO, Post

PLATFORM = "bluesky"

INVALID_HANDLE = "handle.invalid"
"""What Bluesky reports when an account's handle does not resolve any more."""

_AT_URI = re.compile(r"^at://([^/?#]+)/([^/?#]+)/([^/?#]+)$")
_UNSAFE_IN_FILE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


@dataclass(frozen=True)
class MediaItem:
    """One image or video attached to a post."""

    kind: str
    """:data:`~soap.models.MEDIA_IMAGE` or :data:`~soap.models.MEDIA_VIDEO`."""

    url: str | None
    """Full-size image link, or the streaming playlist (``.m3u8``) of a video."""

    blob_cid: str | None = None
    """Videos only: id of the original file on the author's server."""

    mime_type: str | None = None
    """Videos only: file type of the original, e.g. ``video/mp4``."""


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def post_view(raw: dict[str, Any]) -> dict[str, Any]:
    """Return the post inside a stored feed item (also accepts a bare post)."""
    inner = raw.get("post")
    return inner if isinstance(inner, dict) else raw


def author_did(raw: dict[str, Any]) -> str | None:
    """Account id (DID) of the post's author."""
    return _dict(post_view(raw).get("author")).get("did")


def liked_by_viewer(raw: dict[str, Any]) -> bool:
    """``True`` if the puppet had already liked the post when the feed was fetched."""
    return bool(_dict(post_view(raw).get("viewer")).get("like"))


def split_at_uri(uri: str) -> tuple[str, str, str] | None:
    """Split ``at://<account>/<collection>/<record key>`` into its three parts."""
    match = _AT_URI.match(uri or "")
    return (match.group(1), match.group(2), match.group(3)) if match else None


def post_url(uri: str, author: str | None) -> str | None:
    """Public bsky.app link of a post; ``author`` is a handle or a DID."""
    parts = split_at_uri(uri)
    if parts is None:
        return None
    return f"https://bsky.app/profile/{author or parts[0]}/post/{parts[2]}"


def media_prefix(post_id: str) -> str:
    """File-name-safe stand-in for a post id (an AT-URI contains ``:`` and ``/``).

    ``at://did:plc:abc123/app.bsky.feed.post/3kxyz`` becomes ``did-plc-abc123_3kxyz``:
    the author's DID with ``-`` instead of ``:``, an underscore, the record key.
    """
    parts = split_at_uri(post_id)
    name = f"{parts[0].replace(':', '-')}_{parts[2]}" if parts else post_id
    return _UNSAFE_IN_FILE_NAME.sub("-", name).strip(".-") or "post"


def media_items(raw: dict[str, Any]) -> list[MediaItem]:
    """List the post's own images / video, in the order Bluesky shows them."""
    view = post_view(raw)
    return _items_of_embed(_dict(view.get("embed")), _dict(_dict(view.get("record")).get("embed")))


def _items_of_embed(embed: dict[str, Any], record_embed: dict[str, Any]) -> list[MediaItem]:
    """Read one embed. ``embed`` holds the links, ``record_embed`` the original file ids."""
    kind = str(embed.get("$type", ""))
    if kind.startswith("app.bsky.embed.recordWithMedia"):  # a quote post with its own media
        return _items_of_embed(_dict(embed.get("media")), _dict(record_embed.get("media")))
    if kind.startswith("app.bsky.embed.images"):
        return _images(embed.get("images"), preview="thumb")
    if kind.startswith("app.bsky.embed.gallery"):
        return _images(embed.get("items"), preview="thumbnail")
    if kind.startswith("app.bsky.embed.video"):
        blob = _dict(record_embed.get("video"))
        blob_cid = embed.get("cid") or _dict(blob.get("ref")).get("$link")
        if embed.get("playlist") or blob_cid:
            return [MediaItem(MEDIA_VIDEO, embed.get("playlist"), blob_cid, blob.get("mimeType"))]
    # Link cards (app.bsky.embed.external) and plain quotes (app.bsky.embed.record)
    # carry no media of the post itself.
    return []


def _images(entries: Any, preview: str) -> list[MediaItem]:
    """Images of a list: the full-size link, or the preview link if that is all there is."""
    links = [_dict(entry).get("fullsize") or _dict(entry).get(preview) for entry in _list(entries)]
    return [MediaItem(MEDIA_IMAGE, link) for link in links if link]


def media_type(items: list[MediaItem]) -> str:
    """Map the attached media to one of :data:`soap.models.MEDIA_TYPES`."""
    if any(item.kind == MEDIA_VIDEO for item in items):
        return MEDIA_VIDEO
    if len(items) > 1:
        return MEDIA_ALBUM
    return MEDIA_IMAGE if items else MEDIA_TEXT


def to_post(raw: dict[str, Any], handle: Any = None) -> Post | None:
    """Build a :class:`Post` from one feed item, or ``None`` if it holds no post."""
    view = post_view(raw)
    uri = view.get("uri")
    if not isinstance(uri, str) or split_at_uri(uri) is None:
        return None
    author = _dict(view.get("author"))
    record = _dict(view.get("record"))
    name = author.get("handle")
    if not name or name == INVALID_HANDLE:
        name = author.get("did")
    return Post(
        platform=PLATFORM,
        post_id=uri,
        url=post_url(uri, name),
        author=name,
        text=record.get("text"),
        media_type=media_type(media_items(raw)),
        created_at=record.get("createdAt") or view.get("indexedAt"),
        like_count=view.get("likeCount"),
        comment_count=view.get("replyCount"),
        view_count=None,  # the feed API reports no view counts
        share_count=view.get("repostCount"),
        is_ad=None,  # the feed API has no field that marks advertisements
        raw=raw,
        handle=handle,
    )
