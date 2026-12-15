"""Plain data objects that travel between the pipeline steps.

Every platform adapter turns whatever its API returns into a :class:`Post`.
From then on the rest of SOAP (database, classifier, pipeline) is identical
for all platforms.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# Values allowed in ``Post.media_type``.
MEDIA_VIDEO = "video"
MEDIA_IMAGE = "image"
MEDIA_ALBUM = "album"  # several images and/or videos in one post
MEDIA_TEXT = "text"  # no media at all
MEDIA_TYPES = (MEDIA_VIDEO, MEDIA_IMAGE, MEDIA_ALBUM, MEDIA_TEXT)


@dataclass
class Post:
    """One post that a platform recommended to a sock puppet."""

    platform: str
    """``instagram``, ``tiktok``, ``x`` or ``bluesky``."""

    post_id: str
    """The platform's own identifier of the post (always stored as text)."""

    url: str | None = None
    """Public link to the post, if one can be built."""

    author: str | None = None
    """Public handle of the account that published the post."""

    text: str | None = None
    """Caption / description / post text."""

    media_type: str = MEDIA_TEXT
    """One of :data:`MEDIA_TYPES`."""

    created_at: str | None = None
    """When the post was published (ISO 8601 text), if the platform says so."""

    like_count: int | None = None
    comment_count: int | None = None
    view_count: int | None = None
    share_count: int | None = None

    is_ad: bool | None = None
    """``True`` if the platform marked the post as an advertisement."""

    raw: dict[str, Any] = field(default_factory=dict)
    """The complete, JSON-serialisable payload the platform returned.

    It is stored unchanged in the database so that no information is lost and
    later analyses can use fields SOAP does not know about yet.
    """

    handle: Any = field(default=None, repr=False, compare=False)
    """Adapter-private data needed later to download or like the post.

    Not stored. After a restart the adapter gets the post back from the
    database with ``handle=None`` and must then work from ``post_id`` and
    ``raw`` alone.
    """

    db_id: int | None = field(default=None, compare=False)
    """Row id in the ``posts`` table (set by the database layer)."""


@dataclass
class Classification:
    """The classifier's verdict on one post for one persona."""

    STATUS_OK = "ok"
    STATUS_PARSE_ERROR = "parse_error"  # the model answered, but not in the requested format
    STATUS_BLOCKED = "blocked"  # the model refused / a safety filter stopped the answer
    STATUS_ERROR = "error"  # the request itself failed

    status: str
    score: int | None = None
    """How strongly the post matches the persona's topic, 1 (not at all) to 5."""

    reasoning: str | None = None
    raw_response: str | None = None
    model: str | None = None
    prompt: str | None = None
    used_media: bool = False
    """``False`` if only the text of the post was available to the model."""

    @property
    def ok(self) -> bool:
        return self.status == self.STATUS_OK and self.score is not None
