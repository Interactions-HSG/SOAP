"""The Instagram adapter: what a sock puppet sees, downloads and likes.

It reads one of two recommendation feeds:

* ``reels``   - the endless Reels feed (the Reels tab of the app);
* ``explore`` - the grid of the Explore page (the magnifying-glass tab).

Posts the persona is interested in are liked and saved (bookmarked). Both are
passive signals; SOAP never comments, follows, shares or sends messages.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar

import requests

from soap.config import ConfigError, PuppetConfig, Settings
from soap.models import MEDIA_TEXT, Post
from soap.platforms.base import EngagementBlocked, LoginError, MediaDownloadError, Platform, PlatformError
from soap.platforms.instagram import mapping
from soap.platforms.instagram.session import (
    DEFAULT_USER_AGENT,
    InstagramSession,
    account_problem,
    network_problem,
    proxy_mapping,
)

FEED_REELS = "reels"
FEED_EXPLORE = "explore"
FEEDS = (FEED_REELS, FEED_EXPLORE)

ACTION_LIKE = "like"
ACTION_SAVE = "save"
ALLOWED_ACTIONS = (ACTION_LIKE, ACTION_SAVE)

DEFAULT_ACTIONS = (ACTION_LIKE, ACTION_SAVE)
DEFAULT_DELAY_RANGE = (10.0, 20.0)  # seconds between two requests to Instagram

# One request to the Reels feed returns a handful of reels. If more are asked
# for, SOAP "scrolls on" - but never further than this many requests per fetch.
_MAX_REELS_REQUESTS = 5

# On the Explore page SOAP gives up after this many posts without details,
# instead of sending Instagram one failing request after the other.
_MAX_EXPLORE_SKIPS = 5

_DOWNLOAD_TIMEOUT = (15, 120)  # seconds to connect / to wait for data
_DOWNLOAD_CHUNK = 256 * 1024


@dataclass(frozen=True)
class InstagramOptions:
    """The ``options:`` of an Instagram puppet in ``puppets.yaml``."""

    feed: str = FEED_REELS
    actions: tuple[str, ...] = DEFAULT_ACTIONS
    delay_range: tuple[float, float] = DEFAULT_DELAY_RANGE
    user_agent: str = DEFAULT_USER_AGENT


def read_options(puppet: PuppetConfig) -> InstagramOptions:
    """Check the puppet's options and fill in the defaults. Raises :class:`ConfigError`."""
    where = f"Puppet '{puppet.name}'"

    feed = puppet.option("feed")
    feed = FEED_REELS if feed is None else str(feed).strip().lower()
    if feed not in FEEDS:
        raise ConfigError(f"{where}: option 'feed' is '{feed}', but must be one of: {', '.join(FEEDS)}.")

    actions = puppet.option("actions")
    if actions is None:
        actions = DEFAULT_ACTIONS
    if isinstance(actions, str) or not isinstance(actions, (list, tuple)):
        raise ConfigError(f"{where}: option 'actions' must be a list, for example [like, save].")
    cleaned = [str(action).strip().lower() for action in actions]
    unknown = [action for action in cleaned if action not in ALLOWED_ACTIONS]
    if unknown:
        raise ConfigError(
            f"{where}: option 'actions' contains {unknown}, but only {list(ALLOWED_ACTIONS)} are allowed. "
            "SOAP never comments, follows, shares or sends messages."
        )

    delay = puppet.option("delay_range")
    if delay is None:
        delay = DEFAULT_DELAY_RANGE
    numbers_ok = (
        isinstance(delay, (list, tuple))
        and len(delay) == 2
        and all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in delay)
        and all(math.isfinite(value) for value in delay)
    )
    if not numbers_ok or delay[0] < 0 or delay[0] > delay[1]:
        raise ConfigError(
            f"{where}: option 'delay_range' must be two numbers [min_seconds, max_seconds] "
            "with 0 <= min <= max, for example [10, 20]."
        )

    user_agent = puppet.option("user_agent")
    user_agent = DEFAULT_USER_AGENT if user_agent is None else str(user_agent).strip()
    if not user_agent:
        raise ConfigError(
            f"{where}: option 'user_agent' must not be empty (leave it out to use the default)."
        )

    return InstagramOptions(
        feed=feed,
        actions=tuple(dict.fromkeys(cleaned)),  # no duplicates, order kept
        delay_range=(float(delay[0]), float(delay[1])),
        user_agent=user_agent,
    )


class _DownloadFailed(Exception):
    """A file could not be fetched from Instagram's media servers."""


class InstagramPlatform(Platform):
    """Sock puppet on Instagram, driven through the ``instagrapi`` library."""

    name: ClassVar[str] = "instagram"
    required_credentials: ClassVar[tuple[str, ...]] = ("USERNAME", "PASSWORD")
    required_packages: ClassVar[tuple[str, ...]] = ("instagrapi",)
    known_options: ClassVar[tuple[str, ...]] = ("feed", "actions", "delay_range", "user_agent")

    def __init__(self, puppet: PuppetConfig, settings: Settings) -> None:
        super().__init__(puppet, settings)
        self.options = read_options(puppet)
        self._session: InstagramSession | None = None
        self._engagement_stopped: str | None = None

    @classmethod
    def check(cls, puppet: PuppetConfig, settings: Settings) -> list[str]:
        """Missing packages and credentials, plus mistakes in the puppet's options."""
        problems = super().check(puppet, settings)
        try:
            read_options(puppet)
        except ConfigError as exc:
            problems.append(str(exc))
        return problems

    # -- login ------------------------------------------------------------------
    def login(self) -> None:
        """Log the puppet in, reusing the saved session of the last run if possible."""
        if self._session is None:
            proxy = self.puppet.proxy(self.settings)
            self.keep_sessions_for(
                self.puppet.credential(self.settings, "USERNAME", required=False),
                [
                    self.session_file("session.json"),
                    self.session_file("new_password.txt"),
                    self.session_file("previous_password.txt"),
                ],
            )
            self._session = InstagramSession(
                puppet_name=self.puppet.name,
                username=self.puppet.credential(self.settings, "USERNAME") or "",
                env_password=self.puppet.credential(self.settings, "PASSWORD") or "",
                session_path=self.session_file("session.json"),
                new_password_path=self.session_file("new_password.txt"),
                previous_password_path=self.session_file("previous_password.txt"),
                proxy=proxy,
                delay_range=self.options.delay_range,
                user_agent=self.options.user_agent,
                log=self.log,
            )
        self._session.login()

    def close(self) -> None:
        """Save the session for the next run and close the connections (no logout)."""
        if self._session is not None:
            self._session.close()

    def _connected(self) -> InstagramSession:
        if self._session is None or not self._session.logged_in:
            raise PlatformError(
                f"Puppet '{self.puppet.name}' is not logged in to Instagram yet - call login() first."
            )
        return self._session

    def _platform_error(self, doing: str, exc: Exception) -> PlatformError:
        reason = account_problem(exc) or network_problem(exc) or f"unexpected error ({type(exc).__name__})"
        return PlatformError(f"Instagram: {doing} failed for puppet '{self.puppet.name}': {reason}")

    # -- feed ---------------------------------------------------------------------
    def fetch_feed(self, limit: int) -> list[Post]:
        """Return up to ``limit`` posts Instagram currently recommends, in feed order."""
        session = self._connected()
        if limit <= 0:
            return []
        if self.options.feed == FEED_EXPLORE:
            items = self._explore_items(session, limit)
        else:
            items = self._reels_items(session, limit)

        posts: list[Post] = []
        seen: set[str] = set()
        for item in items:
            try:
                post = mapping.post_from_item(item, handle=self._as_media(item))
            except (KeyError, TypeError, ValueError) as exc:
                self.log.warning(
                    "Skipping one item Instagram returned in an unknown format (%s).", type(exc).__name__
                )
                continue
            if post.post_id in seen:
                continue
            seen.add(post.post_id)
            posts.append(post)
        self.log.info("Fetched %d post(s) from the Instagram %s feed.", len(posts[:limit]), self.options.feed)
        return posts[:limit]

    def _reels_items(self, session: InstagramSession, limit: int) -> list[dict[str, Any]]:
        """Read the Reels feed (``clips/discover/``), scrolling on until ``limit`` reels are there."""
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        cursor = ""
        used_cursors = {cursor}
        for _ in range(_MAX_REELS_REQUESTS):
            params = {"max_id": cursor} if cursor else {}
            try:
                result = session.call(
                    "reading the Reels feed",
                    lambda client, params=params: client.private_request(
                        "clips/discover/", data=" ", params=params
                    ),
                )
            except LoginError:
                raise
            except Exception as exc:
                if items:  # keep what the earlier requests delivered
                    self.log.warning("Reading more of the Reels feed failed (%s).", type(exc).__name__)
                    break
                raise self._platform_error("reading the Reels feed", exc) from exc

            if not isinstance(result, dict):
                result = {}
            entries = result.get("items") or result.get("items_with_ads") or []
            new = 0
            for entry in entries:
                media = entry.get("media") if isinstance(entry, dict) else None
                if not isinstance(media, dict) or str(media.get("pk")) in seen:
                    continue
                seen.add(str(media.get("pk")))
                items.append(media)
                new += 1
            if not entries:
                self.log.warning("Instagram returned no reels (fields in the answer: %s).", sorted(result))

            paging = result.get("paging_info") or {}
            cursor = str(paging.get("max_id") or "")
            if len(items) >= limit or new == 0 or not paging.get("more_available"):
                break
            if not cursor or cursor in used_cursors:
                break
            used_cursors.add(cursor)
        return items[:limit]

    def _explore_items(self, session: InstagramSession, limit: int) -> list[dict[str, Any]]:
        """Read the Explore page, then ask Instagram for the full details of each post on it."""
        try:
            page = session.call("opening the Explore page", lambda client: client.explore_page())
        except LoginError:
            raise
        except Exception as exc:
            raise self._platform_error("opening the Explore page", exc) from exc

        pks = mapping.find_media_pks(page)
        if not pks:
            self.log.warning("Instagram returned an Explore page without posts.")
        items: list[dict[str, Any]] = []
        skipped = 0
        for pk in pks:
            if len(items) >= limit or skipped > _MAX_EXPLORE_SKIPS:
                break
            try:
                items.append(self._media_info(session, pk))
            except LoginError:
                raise
            except Exception as exc:
                if account_problem(exc) or network_problem(exc):
                    if items:
                        self.log.warning("Stopped reading the Explore page early (%s).", type(exc).__name__)
                        break
                    raise self._platform_error("reading the Explore page", exc) from exc
                skipped += 1
                self.log.warning(
                    "Skipping Explore post %s: no details available (%s).", pk, type(exc).__name__
                )
        return items

    def _media_info(self, session: InstagramSession, pk: str) -> dict[str, Any]:
        """Ask Instagram for the complete, current data of one post."""
        result = session.call(
            "reading a post",
            lambda client: client.private_request(f"media/{pk}/info/"),
        )
        item = (result.get("items") or [None])[0]
        if not isinstance(item, dict):
            raise PlatformError(f"Instagram returned no data for post {pk}.")
        return item

    def _as_media(self, item: dict[str, Any]) -> Any:
        """instagrapi's ``Media`` object for an item, or ``None`` if the library cannot read it."""
        try:
            from instagrapi.extractors import extract_media_v1

            return extract_media_v1(item)
        except Exception as exc:
            self.log.debug("instagrapi could not parse item %s (%s).", item.get("pk"), type(exc).__name__)
            return None

    # -- media --------------------------------------------------------------------
    def download_media(self, post: Post, dest_dir: Path) -> list[Path]:
        """Save the post's video / image(s) into ``dest_dir``; file names start with the post id.

        The download links Instagram hands out expire after a while. If the
        stored ones no longer work (typical for posts reloaded from the
        database), SOAP asks Instagram once for fresh links.
        """
        if post.media_type == MEDIA_TEXT:
            return []
        dest_dir = Path(dest_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)

        sources = mapping.media_sources(post.raw if isinstance(post.raw, dict) else {})
        if sources:
            try:
                return self._download_all(post, sources, dest_dir)
            except _DownloadFailed as exc:
                self.log.info(
                    "Stored download links of post %s did not work (%s); asking for new ones.",
                    post.post_id,
                    exc,
                )

        try:
            item = self._media_info(self._connected(), post.post_id)
        except LoginError:
            raise
        except Exception as exc:
            if isinstance(exc, PlatformError):
                reason = str(exc)
            else:
                reason = account_problem(exc) or network_problem(exc) or type(exc).__name__
            raise MediaDownloadError(
                f"Could not get download links for Instagram post {post.post_id}: {reason}"
            ) from exc
        sources = mapping.media_sources(item)
        if not sources:
            raise MediaDownloadError(f"Instagram offers no downloadable media for post {post.post_id}.")
        try:
            return self._download_all(post, sources, dest_dir)
        except _DownloadFailed as exc:
            raise MediaDownloadError(
                f"Could not download the media of Instagram post {post.post_id}: {exc}"
            ) from exc

    def _download_all(self, post: Post, sources: list[mapping.MediaSource], dest_dir: Path) -> list[Path]:
        """Download every file of a post; on failure nothing half-finished is left behind."""
        stem = re.sub(r"[^A-Za-z0-9_-]", "_", post.post_id)
        paths: list[Path] = []
        try:
            for number, source in enumerate(sources, start=1):
                name = stem if len(sources) == 1 else f"{stem}_{number:02d}"
                paths.append(self._download_file(source, dest_dir, name))
        except _DownloadFailed:
            for path in paths:
                path.unlink(missing_ok=True)
            raise
        return paths

    def _download_file(self, source: mapping.MediaSource, dest_dir: Path, name: str) -> Path:
        """Fetch one file from Instagram's media servers (through the puppet's proxy, if any)."""
        proxies = proxy_mapping(self.puppet.proxy(self.settings))
        partial = dest_dir / f"{name}.part"
        try:
            response = requests.get(source.url, stream=True, timeout=_DOWNLOAD_TIMEOUT, proxies=proxies)
            try:
                response.raise_for_status()
                written = 0
                with open(partial, "wb") as handle:
                    for chunk in response.iter_content(chunk_size=_DOWNLOAD_CHUNK):
                        handle.write(chunk)
                        written += len(chunk)
                headers = response.headers
            finally:
                response.close()
        except (requests.RequestException, OSError) as exc:
            partial.unlink(missing_ok=True)
            status = getattr(getattr(exc, "response", None), "status_code", None)
            detail = f"HTTP {status}" if status else type(exc).__name__
            raise _DownloadFailed(detail) from exc

        # Compare with the announced size (not possible when the server compressed the transfer).
        announced = str(headers.get("Content-Length") or "")
        size_known = announced.isdigit() and not headers.get("Content-Encoding")
        if written == 0 or (size_known and int(announced) != written):
            partial.unlink(missing_ok=True)
            raise _DownloadFailed("the file arrived incomplete")
        extension = mapping.file_extension(source.url, headers.get("Content-Type"), source.kind)
        path = dest_dir / f"{name}.{extension}"
        partial.replace(path)
        return path

    # -- engagement -----------------------------------------------------------------
    def engage(self, post: Post) -> list[str]:
        """Like and/or save the post (see the ``actions`` option). Returns what worked.

        If Instagram blocks the account's actions, SOAP stops liking and saving
        for the rest of the run instead of making matters worse.
        """
        session = self._connected()
        if self._engagement_stopped:
            raise EngagementBlocked(f"No more likes or saves in this run. {self._engagement_stopped}")

        done: list[str] = []
        for action in self.options.actions:
            try:
                accepted = self._send_action(session, action, post)
            except LoginError:
                raise
            except Exception as exc:
                problem = account_problem(exc)
                if problem:
                    self._engagement_stopped = problem
                    self.log.warning("Could not %s post %s. %s", action, post.post_id, problem)
                    if not done:
                        raise EngagementBlocked(f"Could not {action} post {post.post_id}. {problem}") from exc
                else:
                    self.log.warning("Could not %s post %s (%s).", action, post.post_id, type(exc).__name__)
                    if not done:
                        raise PlatformError(
                            f"Could not {action} post {post.post_id} ({type(exc).__name__})."
                        ) from exc
                break
            if not accepted:
                self.log.warning("Instagram did not confirm the %s for post %s.", action, post.post_id)
                if not done:
                    raise PlatformError(f"Instagram did not confirm the {action} for post {post.post_id}.")
                break
            done.append(action)
        return done

    def _send_action(self, session: InstagramSession, action: str, post: Post) -> bool:
        """Send one like or save to Instagram. ``True`` if Instagram confirmed it."""
        if action == ACTION_LIKE:
            media_id = self._full_media_id(session, post)
            return bool(session.call("liking a post", lambda client: client.media_like(media_id)))
        return bool(session.call("saving a post", lambda client: client.media_save(post.post_id)))

    def _full_media_id(self, session: InstagramSession, post: Post) -> str:
        """``<post id>_<author id>``: from the post's data if possible, otherwise asked from Instagram."""
        from_handle = str(getattr(post.handle, "id", "") or "")
        if re.fullmatch(r"\d+_\d+", from_handle):
            return from_handle
        from_raw = mapping.full_media_id(post.raw if isinstance(post.raw, dict) else {})
        if from_raw:
            return from_raw
        return str(session.call("looking up a post", lambda client: client.media_id(post.post_id)))
