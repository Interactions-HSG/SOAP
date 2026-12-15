"""Bluesky adapter (EXPERIMENTAL): read a feed, download its media, like posts.

Bluesky has an official, open API (the AT Protocol), so no browser automation
is needed. The puppet logs in with its handle and an *app password* through
the ``atproto`` library. See ``README.md`` in this folder for the set-up.
"""

from __future__ import annotations

import math
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar
from urllib.parse import urlparse

from soap.config import ConfigError, PuppetConfig, Settings
from soap.models import MEDIA_IMAGE, Post
from soap.platforms.base import LoginError, MediaDownloadError, Platform, PlatformError
from soap.platforms.bluesky import media
from soap.platforms.bluesky.posts import (
    MediaItem,
    author_did,
    liked_by_viewer,
    media_items,
    media_prefix,
    post_view,
    to_post,
)

if TYPE_CHECKING:
    from atproto import Client

T = TypeVar("T")

DISCOVER_FEED = "at://did:plc:z72i7hdynmk6r22z27h6tvur/app.bsky.feed.generator/whats-hot"
"""Bluesky's official personalised "Discover" feed (its technical name is still ``whats-hot``)."""

APP_PASSWORDS_URL = "https://bsky.app/settings/app-passwords"
PAGE_SIZE = 100  # the API returns at most 100 posts per request
EXTRA_PAGES = 3  # requests that may be spent on replacing duplicates before giving up
API_TIMEOUT = 30.0  # seconds

_FEED_URI = re.compile(r"^at://[^/\s]+/app\.bsky\.feed\.generator/[^/\s]+$")
_LANGUAGE = re.compile(r"^[A-Za-z0-9 ,;=.*-]+$")
_APP_PASSWORD = re.compile(r"^[a-z0-9]{4}(-[a-z0-9]{4}){3}$")


@dataclass(frozen=True)
class Options:
    """A puppet's ``options:`` from ``puppets.yaml``, checked and with defaults filled in."""

    feed: str
    """``discover``, ``following`` or the feed's ``at://`` address, as written by the user."""

    feed_uri: str | None
    """Feed generator to read; ``None`` means the home timeline ("following")."""

    language: str | None
    delay_seconds: float

    @classmethod
    def read(cls, puppet: PuppetConfig) -> Options:
        """Validate the options; raises :class:`ConfigError` with a message for the user."""
        where = f"Puppet '{puppet.name}'"

        feed = str(puppet.option("feed") or "discover").strip()
        if feed.lower() == "discover":
            feed, feed_uri = "discover", DISCOVER_FEED
        elif feed.lower() == "following":
            feed, feed_uri = "following", None
        elif _FEED_URI.match(feed):
            feed_uri = feed
        else:
            raise ConfigError(
                f"{where}: option 'feed' must be 'discover', 'following' or the address of a feed "
                "generator (at://did:.../app.bsky.feed.generator/<name>)."
            )

        language = puppet.option("language")
        if language in (None, ""):
            language = None
        elif isinstance(language, str) and _LANGUAGE.match(language.strip()):
            language = language.strip()
        else:
            # Unquoted YAML turns e.g. `language: no` (Norwegian) into the value false.
            raise ConfigError(
                f"{where}: option 'language' must be text in quotes, for example 'de' or 'en-US,en;q=0.8'."
            )

        delay = puppet.option("delay_seconds", 1)
        try:
            delay_seconds = math.nan if isinstance(delay, bool) else float(delay)
        except (TypeError, ValueError):
            delay_seconds = math.nan
        if not 0 <= delay_seconds < math.inf:
            raise ConfigError(f"{where}: option 'delay_seconds' must be a number of seconds, 0 or more.")

        return cls(feed, feed_uri, language, delay_seconds)


class BlueskyPlatform(Platform):
    """A sock puppet on Bluesky. EXPERIMENTAL - see ``README.md`` in this folder."""

    name = "bluesky"
    required_credentials = ("HANDLE", "APP_PASSWORD")
    required_packages = ("atproto",)
    known_options = ("feed", "language", "delay_seconds")

    def __init__(self, puppet: PuppetConfig, settings: Settings) -> None:
        super().__init__(puppet, settings)
        self.options = Options.read(puppet)
        self._proxy = puppet.proxy(settings)
        self._client: Client | None = None
        self._next_call = 0.0  # earliest time (time.monotonic) of the next API request
        self._pds_by_did: dict[str, str] = {}
        # Values that must never show up in a log line or an error message.
        self._secrets = [value for value in (self._proxy, urlparse(self._proxy or "").password) if value]

    @classmethod
    def check(cls, puppet: PuppetConfig, settings: Settings) -> list[str]:
        """Report missing credentials / packages and invalid ``options`` (no network)."""
        problems = super().check(puppet, settings)
        try:
            Options.read(puppet)
        except ConfigError as exc:
            problems.append(str(exc))
        return problems

    # -- login --------------------------------------------------------------
    def login(self) -> None:
        """Log in with the saved session if there is one, else with handle and app password."""
        handle = (self.puppet.credential(self.settings, "HANDLE") or "").lstrip("@")
        password = self.puppet.credential(self.settings, "APP_PASSWORD") or ""
        self._secrets.append(password)
        self.close()  # in case login() is called a second time
        if not _APP_PASSWORD.match(password):
            self.log.warning(
                "%s does not look like a Bluesky app password (xxxx-xxxx-xxxx-xxxx). Never use the "
                "account's main password: create an app password at %s.",
                self.puppet.env_key("APP_PASSWORD"),
                APP_PASSWORDS_URL,
            )
        client, how = self._restore_session(handle), "saved session"
        if client is None:
            client, how = self._password_login(handle, password), "app password"
        self._client = client
        self.log.info("Logged in to Bluesky (%s).", how)

    def _new_client(self) -> Client:
        """Create an atproto client. Imported here so SOAP starts without the package."""
        try:
            from atproto import Client, Request
        except ImportError as exc:
            raise LoginError(
                "The Bluesky adapter needs the Python package 'atproto' (pip install -r requirements.txt)."
            ) from exc
        try:
            request = Request(timeout=API_TIMEOUT, **({"proxy": self._proxy} if self._proxy else {}))
        except Exception as exc:  # a malformed proxy address, or SOCKS support that is not installed
            detail = str(exc) if isinstance(exc, ImportError) else type(exc).__name__
            raise LoginError(
                f"Could not set up the connection to Bluesky; please check the proxy of puppet "
                f"'{self.puppet.name}' ({detail})."
            ) from None
        client = Client(request=request)
        client.on_session_change(self._save_session)
        return client

    def _password_login(self, handle: str, password: str) -> Client:
        client = self._new_client()
        try:
            profile = self._call(client.login, handle, password)
        except Exception as exc:
            # "from None": the cause is described in the message, with secrets blanked out.
            client.request.close()
            if getattr(getattr(exc, "response", None), "status_code", None) == 401:
                raise LoginError(
                    f"Bluesky rejected the login of puppet '{self.puppet.name}'. Check "
                    f"{self.puppet.env_key('HANDLE')} (the full handle, e.g. name.bsky.social) and "
                    f"{self.puppet.env_key('APP_PASSWORD')} in .env. App passwords are created at "
                    f"{APP_PASSWORDS_URL}."
                ) from None
            raise LoginError(f"Could not log in to Bluesky ({self._describe(exc)}).") from None
        if profile is None:
            client.request.close()
            raise LoginError("Logged in, but the server returned no Bluesky profile for this account.")
        return client

    def _restore_session(self, handle: str) -> Client | None:
        """Reuse the session saved by an earlier run, or return ``None``."""
        try:
            saved = self.session_file("session.txt").read_text(encoding="utf-8").strip()
        except OSError:
            return None
        if not saved:
            return None
        client = self._new_client()
        try:
            profile = self._call(client.login, session_string=saved)
        except Exception as exc:
            self.log.info(
                "The saved Bluesky session cannot be used (%s); logging in again.", type(exc).__name__
            )
            profile = None
        # A session of another account (the handle in .env was changed) must never be used.
        if profile is None or handle.lower() not in (str(profile.handle).lower(), str(profile.did).lower()):
            client.request.close()
            return None
        return client

    def _save_session(self, _event: Any, session: Any) -> None:
        """Store the login tokens for the next run. atproto calls this whenever they change."""
        path = self.session_file("session.txt")
        try:
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as file:
                file.write(session.export())
            os.chmod(path, 0o600)  # also tightens a file that already existed
        except OSError as exc:
            self.log.warning(
                "Could not save the Bluesky session (%s); the next run will log in again.", type(exc).__name__
            )

    # -- feed ---------------------------------------------------------------
    def fetch_feed(self, limit: int) -> list[Post]:
        """Read the configured feed page by page until ``limit`` different posts are collected."""
        client = self._require_client()
        posts: dict[str, Post] = {}  # keyed by post id: keeps the feed order, drops repeats
        cursor: str | None = None
        pages = math.ceil(limit / PAGE_SIZE) + EXTRA_PAGES if limit > 0 else 0
        for _ in range(pages):
            try:
                page = self._call(self._read_page, client, min(limit - len(posts), PAGE_SIZE), cursor)
            except Exception as exc:
                if not posts:
                    raise PlatformError(
                        f"Bluesky did not return the '{self.options.feed}' feed ({self._describe(exc)})."
                    ) from exc
                self.log.warning("Stopped reading the feed early (%s).", self._describe(exc))
                break
            for item in page.feed:
                raw = item.model_dump(mode="json", by_alias=True, exclude_none=True)
                post = to_post(raw, handle=item.post)
                if post is not None and post.post_id not in posts and len(posts) < limit:
                    posts[post.post_id] = post
            cursor = page.cursor
            if len(posts) >= limit or not cursor or not page.feed:
                break
        self.log.info(
            "Fetched %d of %d requested posts from the '%s' feed.", len(posts), limit, self.options.feed
        )
        return list(posts.values())

    def _read_page(self, client: Client, limit: int, cursor: str | None) -> Any:
        """Request one page of the configured feed."""
        params: dict[str, Any] = {"limit": limit}
        if cursor:
            params["cursor"] = cursor
        extra: dict[str, Any] = {}
        if self.options.language:
            extra["headers"] = {"Accept-Language": self.options.language}
        if self.options.feed_uri is None:
            return client.app.bsky.feed.get_timeline(params, **extra)
        return client.app.bsky.feed.get_feed({"feed": self.options.feed_uri, **params}, **extra)

    # -- media --------------------------------------------------------------
    def download_media(self, post: Post, dest_dir: Path) -> list[Path]:
        """Save the post's media as ``<prefix>_<n>.<ext>``.

        A Bluesky post id is an address (``at://did:plc:abc/app.bsky.feed.post/3kxyz``)
        and cannot be a file name, so files start with
        :func:`~soap.platforms.bluesky.posts.media_prefix` instead
        (``did-plc-abc_3kxyz``), followed by the position of the image / video.
        """
        items = media_items(post.raw)
        if not items:
            return []
        dest_dir = Path(dest_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        author = author_did(post.raw)
        prefix = media_prefix(post.post_id)
        files: list[Path] = []
        try:
            for number, item in enumerate(items, start=1):
                stem = f"{prefix}_{number}"
                if item.kind == MEDIA_IMAGE:
                    target = dest_dir / f"{stem}.{media.image_extension(item.url or '')}"
                    files.append(media.save_url(item.url or "", target, proxy=self._proxy))
                else:
                    files.append(self._download_video(item, author, dest_dir, stem))
        except MediaDownloadError:
            for file in files:  # all or nothing: no half-downloaded albums
                file.unlink(missing_ok=True)
            raise
        return files

    def _download_video(self, item: MediaItem, author: str | None, dest_dir: Path, stem: str) -> Path:
        """Fetch the original video file; fall back to recording the stream with ffmpeg."""
        if not (author and item.blob_cid):
            return media.save_hls_video(item.url, dest_dir / f"{stem}.mp4", proxy=self._proxy)
        try:
            if author not in self._pds_by_did:
                self._pds_by_did[author] = media.find_pds(author, proxy=self._proxy)
            target = dest_dir / f"{stem}.{media.video_extension(item.mime_type)}"
            return media.save_blob(self._pds_by_did[author], author, item.blob_cid, target, proxy=self._proxy)
        except MediaDownloadError as blob_error:
            self.log.info("Original video file not available (%s); trying the video stream.", blob_error)
            try:
                return media.save_hls_video(item.url, dest_dir / f"{stem}.mp4", proxy=self._proxy)
            except MediaDownloadError as exc:
                raise MediaDownloadError(
                    f"{exc} (The original file could not be fetched either: {blob_error})"
                ) from exc

    # -- engagement ---------------------------------------------------------
    def engage(self, post: Post) -> list[str]:
        """Like the post. Nothing else is ever done (no reply, repost, follow or message)."""
        client = self._require_client()
        view = post_view(post.raw)
        uri, cid = view.get("uri") or post.post_id, view.get("cid")
        if not cid:
            raise PlatformError(f"Cannot like {post.post_id}: the stored post has no 'cid'.")
        if liked_by_viewer(post.raw):
            self.log.info("Post %s was already liked by this puppet; no second like sent.", uri)
            return []
        try:
            self._call(client.like, uri=uri, cid=cid)
        except Exception as exc:
            raise PlatformError(
                f"Bluesky did not accept the like for {uri} ({self._describe(exc)})."
            ) from exc
        return ["like"]

    def close(self) -> None:
        if self._client is not None:
            self._client.request.close()
            self._client = None

    # -- helpers ------------------------------------------------------------
    def _require_client(self) -> Client:
        if self._client is None:
            raise PlatformError("Not logged in to Bluesky yet - call login() first.")
        return self._client

    def _call(self, function: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        """Run one API request, keeping ``delay_seconds`` between two requests."""
        wait = self._next_call - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        try:
            return function(*args, **kwargs)
        finally:
            self._next_call = time.monotonic() + self.options.delay_seconds

    def _describe(self, error: BaseException) -> str:
        """One-line description of an error, with anything secret blanked out."""
        text = f"{type(error).__name__}: {error}"
        for secret in filter(None, self._secrets):
            text = text.replace(secret, "***")
        return " ".join(text.split()).rstrip(":")[:300]
