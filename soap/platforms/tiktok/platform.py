"""TikTok adapter.

SOAP does not talk to TikTok directly. It uses TikAPI (https://tikapi.io), a
paid third-party service the puppet's TikTok account is linked to: TikAPI
fetches the feed and sends the likes on behalf of that account. Media files
are downloaded with yt-dlp. See the README in this folder for the set-up.
"""

from __future__ import annotations

import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from soap.config import ConfigError, PuppetConfig, Settings
from soap.models import Post
from soap.platforms.base import LoginError, MediaDownloadError, Platform, PlatformError
from soap.platforms.tiktok import items, media

FEED_FOR_YOU = "explore"  # TikAPI's name for the "For You" recommendations
FEED_FOLLOWING = "following"
FEEDS = (FEED_FOR_YOU, FEED_FOLLOWING)

PAGE_SIZE = 30  # TikAPI returns at most 30 posts or comments per request
REQUEST_TIMEOUT_SECONDS = 90

# The tikapi library applies the same rule to both keys before every request.
_KEY_FORMAT = re.compile(r"^[a-zA-Z0-9]{10,}$")


@dataclass(frozen=True)
class TikTokOptions:
    """The ``options:`` of a TikTok puppet in ``puppets.yaml``."""

    feed: str = FEED_FOR_YOU
    like_comments: int = 0
    delay_seconds: float = 1.0

    @classmethod
    def from_puppet(cls, puppet: PuppetConfig) -> TikTokOptions:
        """Read and validate the options. Raises :class:`ConfigError` with a message for the user."""
        where = f"Puppet '{puppet.name}'"

        feed = str(puppet.option("feed", FEED_FOR_YOU)).strip().lower()
        if feed not in FEEDS:
            raise ConfigError(
                f"{where}: option 'feed' is '{feed}', but must be '{FEED_FOR_YOU}' "
                f"(TikTok's For You feed) or '{FEED_FOLLOWING}'."
            )

        like_comments = puppet.option("like_comments", 0)
        if isinstance(like_comments, bool) or not isinstance(like_comments, int):
            raise ConfigError(f"{where}: option 'like_comments' must be a whole number, e.g. 3.")
        if not 0 <= like_comments <= PAGE_SIZE:
            raise ConfigError(f"{where}: option 'like_comments' must be between 0 and {PAGE_SIZE}.")

        delay = puppet.option("delay_seconds", 1)
        is_number = isinstance(delay, (int, float)) and not isinstance(delay, bool)
        if not is_number or not math.isfinite(delay) or delay < 0:
            raise ConfigError(f"{where}: option 'delay_seconds' must be a number of seconds, 0 or more.")

        return cls(feed=feed, like_comments=like_comments, delay_seconds=float(delay))


def _ensure_request_timeout() -> None:
    """Give tikapi's HTTP requests a timeout.

    The library sends its requests without one, so a stalled connection would
    hang a puppet (and every puppet after it) forever. Its options offer no
    way to set a timeout, hence this small wrapper around its send function.
    """
    import tikapi.api as api

    original = api.make_request
    if getattr(original, "soap_timeout", False):
        return

    def make_request(url: str, method: str, requests_kwargs: dict[str, Any]) -> Any:
        requests_kwargs.setdefault("timeout", REQUEST_TIMEOUT_SECONDS)
        return original(url, method, requests_kwargs)

    make_request.soap_timeout = True  # type: ignore[attr-defined]
    api.make_request = make_request


class TikTokPlatform(Platform):
    """A TikTok sock puppet, driven through TikAPI."""

    name = "tiktok"
    required_settings = ("TIKAPI_KEY",)
    required_credentials = ("ACCOUNT_KEY",)
    required_packages = ("tikapi", "yt_dlp")
    known_options = ("feed", "like_comments", "delay_seconds")

    def __init__(self, puppet: PuppetConfig, settings: Settings) -> None:
        super().__init__(puppet, settings)
        self.options = TikTokOptions.from_puppet(puppet)
        self._proxy = puppet.proxy(settings)
        self._secrets = _secrets(puppet, settings, self._proxy)
        self._user: Any = None  # tikapi's object for the puppet's TikTok account
        self._next_request_at = 0.0

    @classmethod
    def check(cls, puppet: PuppetConfig, settings: Settings) -> list[str]:
        """The checks of the base class, plus the shape of the keys and the options."""
        problems = super().check(puppet, settings)
        problems.extend(_key_problems(puppet, settings))
        try:
            TikTokOptions.from_puppet(puppet)
        except ConfigError as exc:
            problems.append(str(exc))
        return problems

    # -- login -------------------------------------------------------------
    def login(self) -> None:
        """Prepare the TikAPI client for this puppet.

        No request is sent here. TikAPI's own session check removes an account
        it finds invalid, so SOAP does not use it: a wrong key shows up with the
        first request of ``fetch_feed``.
        """
        api_key = self.settings.get("TIKAPI_KEY")
        account_key = self.puppet.credential(self.settings, "ACCOUNT_KEY", required=False)
        if api_key is None:
            raise LoginError("TIKAPI_KEY is missing in .env (the API key of your TikAPI subscription).")
        if account_key is None:
            raise LoginError(
                f"{self.puppet.env_key('ACCOUNT_KEY')} is missing in .env "
                "(the TikAPI account key of this puppet's TikTok account)."
            )
        problems = _key_problems(self.puppet, self.settings)
        if problems:
            raise LoginError(problems[0])

        # tikapi accepts the proxy per client, so nothing global has to be changed.
        extra: dict[str, Any] = {}
        if self._proxy:
            extra["__options__"] = {"proxies": {"http": self._proxy, "https": self._proxy}}
        try:
            from tikapi import TikAPI  # imported late, so that check() can report a missing package

            _ensure_request_timeout()
            self._user = TikAPI(api_key).user(accountKey=account_key, **extra)
        except ImportError:
            raise LoginError(
                "The Python package 'tikapi' is not installed (pip install -r requirements.txt)."
            ) from None
        except Exception as exc:  # tikapi's exceptions have no common base class
            raise LoginError(f"Could not create the TikAPI client: {self._describe(exc)}") from None
        self.log.info(
            "TikAPI client ready%s. The keys are checked by TikAPI with the first request.",
            " (using a proxy)" if self._proxy else "",
        )

    def close(self) -> None:
        self._user = None

    # -- feed --------------------------------------------------------------
    def fetch_feed(self, limit: int) -> list[Post]:
        """Return up to ``limit`` posts of the configured feed, in TikTok's order.

        One TikAPI request brings at most 30 posts, so a larger ``limit`` takes
        several requests (one per 30 posts, never more).
        """
        user = self._require_login()
        posts: list[Post] = []
        seen: set[str] = set()
        cursor: str | None = None
        without_id = 0

        for _ in range(math.ceil(limit / PAGE_SIZE)):
            count = min(limit - len(posts), PAGE_SIZE)
            if self.options.feed == FEED_FOLLOWING:
                body = self._call("following feed", user.posts.followingPosts, count=count, cursor=cursor)
            else:
                body = self._call("For You feed", user.posts.explore, count=count)

            handle = _post_handle(body)
            new_posts = 0
            for item in _list(body.get("itemList")):
                post = items.post_from_item(item, handle=handle)
                if post is None:
                    without_id += 1
                elif post.post_id not in seen and len(posts) < limit:
                    seen.add(post.post_id)
                    posts.append(post)
                    new_posts += 1
            if new_posts == 0 or len(posts) >= limit:
                break
            if self.options.feed == FEED_FOLLOWING:
                if not body.get("hasMore") or not body.get("cursor"):
                    break
                cursor = str(body["cursor"])

        if without_id:
            self.log.warning("Skipped %d feed item(s) without an id.", without_id)
        self.log.info("Fetched %d post(s) from the '%s' feed.", len(posts), self.options.feed)
        return posts

    # -- media -------------------------------------------------------------
    def download_media(self, post: Post, dest_dir: Path) -> list[Path]:
        """Save the video, or the pictures of a photo post, into ``dest_dir``.

        Works without ``login()`` and without ``post.handle``.
        """
        dest_dir = Path(dest_dir)
        stem = media.file_stem(post.post_id)
        dest_dir.mkdir(parents=True, exist_ok=True)
        raw = post.raw if isinstance(post.raw, dict) else {}
        if items.photo_images(raw) is not None:
            return self._download_images(post, raw, stem, dest_dir)
        return [self._download_video(post, raw, stem, dest_dir)]

    def _download_video(self, post: Post, raw: dict[str, Any], stem: str, dest_dir: Path) -> Path:
        """``<post_id>.<extension>``: yt-dlp first, then the direct links from the feed item."""
        already_there = media.saved_files(dest_dir, stem)
        if already_there:
            return already_there[0]

        url = post.url or items.post_url(items.author_handle(raw), stem)
        problems: list[str] = []
        try:
            return media.download_with_ytdlp(url, stem, dest_dir, self._proxy, self._log_ytdlp)
        except Exception as exc:  # yt-dlp raises many unrelated exception types
            problems.append(f"yt-dlp: {self._describe(exc)}")
            self.log.info("yt-dlp could not download post %s, trying the direct video links.", stem)

        links = items.video_links(raw)
        if not links:
            problems.append("the stored post data contains no direct video link")
        headers = media.request_headers(url, _link_headers(post.handle))
        target = dest_dir / f"{stem}.{items.video_extension(raw)}"
        for link in links:
            try:
                return media.download_file(link, target, headers, self._proxy)
            except MediaDownloadError as exc:
                problems.append(f"direct link: {self._describe(exc)}")
        details = "; ".join(problems)
        raise MediaDownloadError(f"Could not download the video of TikTok post {stem} ({details}).")

    def _download_images(self, post: Post, raw: dict[str, Any], stem: str, dest_dir: Path) -> list[Path]:
        """``<post_id>_01.<extension>``, ``<post_id>_02...``: the pictures of a photo post."""
        url = post.url or items.post_url(items.author_handle(raw), stem)
        headers = media.request_headers(url, _link_headers(post.handle))
        files: list[Path] = []
        problems: list[str] = []
        for number, links in enumerate(items.image_links(raw), start=1):
            reason = "the post data contains no link"
            for link in links:
                target = dest_dir / f"{stem}_{number:02d}.{media.image_extension(link)}"
                try:
                    files.append(media.download_file(link, target, headers, self._proxy))
                    break
                except MediaDownloadError as exc:
                    reason = self._describe(exc)
            else:
                problems.append(f"picture {number}: {reason}")
        if not files:
            details = "; ".join(problems) or "the post data lists no pictures"
            raise MediaDownloadError(f"Could not download the pictures of TikTok post {stem} ({details}).")
        if problems:
            self.log.warning("Post %s: %d picture(s) could not be downloaded.", stem, len(problems))
        return files

    def _log_ytdlp(self, message: str) -> None:
        self.log.debug("yt-dlp: %s", self._scrub(message))

    # -- engagement --------------------------------------------------------
    def engage(self, post: Post) -> list[str]:
        """Like the post and, if ``like_comments`` is set, its top comments.

        Returns the actions that worked: ``like`` and possibly ``like_comments``.
        Raises :class:`PlatformError` with TikAPI's reason if the like itself is
        refused; the comments are then left alone. Nothing else is ever sent:
        no comment, follow, share or message.
        """
        user = self._require_login()
        post_id = str(post.post_id)
        self._call("like", user.posts.like, media_id=post_id)
        actions = ["like"]
        if self.options.like_comments > 0 and self._like_top_comments(user, post_id) > 0:
            actions.append("like_comments")
        return actions

    def _like_top_comments(self, user: Any, post_id: str) -> int:
        """Like the first ``like_comments`` comments TikTok lists. Returns how many were liked."""
        liked = 0
        try:
            body = self._call("comment list", user.posts.comments.list, media_id=post_id)
            for comment in _list(body.get("comments"))[: self.options.like_comments]:
                comment_id = comment.get("cid") if isinstance(comment, dict) else None
                if not comment_id:
                    continue
                like_comment = user.posts.comments.like
                self._call("comment like", like_comment, media_id=post_id, comment_id=str(comment_id))
                liked += 1
        except PlatformError as exc:
            self.log.warning("Stopped liking comments of post %s after %d: %s", post_id, liked, exc)
        return liked

    # -- talking to TikAPI -------------------------------------------------
    def _require_login(self) -> Any:
        if self._user is None:
            raise PlatformError("The TikTok puppet is not logged in yet: call login() first.")
        return self._user

    def _call(self, what: str, endpoint: Callable[..., Any], **params: Any) -> dict[str, Any]:
        """Send one TikAPI request and return the JSON it answers with.

        Leaves at least ``delay_seconds`` between two requests of this puppet.
        """
        wait = self._next_request_at - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        try:
            body = endpoint(**params).json()
        except Exception as exc:  # tikapi's exceptions have no common base class
            raise PlatformError(f"TikAPI request '{what}' failed: {self._describe(exc)}") from None
        finally:
            self._next_request_at = time.monotonic() + self.options.delay_seconds
        return body if isinstance(body, dict) else {}

    def _describe(self, exc: Exception) -> str:
        """A short text for an error, free of keys and proxy passwords."""
        text = " ".join(self._scrub(exc).split()) or type(exc).__name__
        if len(text) > 300:
            text = text[:300] + "..."
        status = getattr(getattr(exc, "response", None), "status_code", None)
        return f"HTTP {status}: {text}" if status else text

    def _scrub(self, text: object) -> str:
        """Blank out keys and proxy details before a text is logged or raised."""
        clean = str(text)
        for secret in self._secrets:
            clean = clean.replace(secret, "***")
        return clean


# -- helpers -----------------------------------------------------------------
def _key_problems(puppet: PuppetConfig, settings: Settings) -> list[str]:
    """Keys that are present but cannot be TikAPI keys (the values are never shown)."""
    keys = {
        "TIKAPI_KEY": settings.get("TIKAPI_KEY"),
        puppet.env_key("ACCOUNT_KEY"): puppet.credential(settings, "ACCOUNT_KEY", required=False),
    }
    return [
        f"{name} in .env does not look like a TikAPI key (only letters and digits, at least 10 of them)."
        for name, value in keys.items()
        if value is not None and not _KEY_FORMAT.match(value)
    ]


def _secrets(puppet: PuppetConfig, settings: Settings, proxy: str | None) -> list[str]:
    """Everything that must never appear in a log line or error message, longest first."""
    values = {settings.get("TIKAPI_KEY"), puppet.credential(settings, "ACCOUNT_KEY", required=False), proxy}
    try:
        password = urlparse(proxy).password if proxy else None
    except ValueError:  # a proxy address that cannot be parsed
        password = None
    if password:
        values.update({password, unquote(password)})
    return sorted((value for value in values if value), key=len, reverse=True)


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _post_handle(body: dict[str, Any]) -> dict[str, Any] | None:
    """Keep the request headers TikAPI recommends for the video links of this answer.

    They can contain cookies, so they travel in ``Post.handle`` (memory only)
    and never reach the database.
    """
    other = body.get("$other")
    headers = other.get("videoLinkHeaders") if isinstance(other, dict) else None
    if not isinstance(headers, dict) or not headers:
        return None
    return {"video_link_headers": {str(name): str(value) for name, value in headers.items()}}


def _link_headers(handle: Any) -> dict[str, str]:
    headers = handle.get("video_link_headers") if isinstance(handle, dict) else None
    return dict(headers) if isinstance(headers, dict) else {}
