"""The contract every platform adapter fulfils.

SOAP's pipeline only ever calls the five methods below. Adding a new platform
means writing one class that implements them - see ``docs/adding-a-platform.md``.
"""

from __future__ import annotations

import hashlib
import importlib.util
import logging
from abc import ABC, abstractmethod
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import ClassVar

from soap.config import PuppetConfig, Settings
from soap.models import Post

# Options read by SOAP itself, valid for every platform.
CORE_OPTIONS = ("classify_without_media",)


class PlatformError(Exception):
    """Something went wrong while talking to a platform."""


class LoginError(PlatformError):
    """The puppet could not log in. The run for this puppet is stopped."""


class MediaDownloadError(PlatformError):
    """The media of one post could not be downloaded. The pipeline carries on."""


class EngagementBlocked(PlatformError):
    """The platform currently refuses likes for this account (rate limit, "action blocked").

    The pipeline stops engaging for this iteration without counting the
    remaining posts as failed, so they are tried again later.
    """


class Platform(ABC):
    """Base class for platform adapters.

    One instance is created per sock puppet and run. Adapters must not print
    or log passwords, tokens or cookies.
    """

    name: ClassVar[str] = ""
    """Identifier used in ``puppets.yaml`` (``platform: ...``)."""

    required_credentials: ClassVar[tuple[str, ...]] = ()
    """Keys looked up as ``<ACCOUNT>_<KEY>`` in ``.env``, e.g. ``("USERNAME", "PASSWORD")``."""

    required_settings: ClassVar[tuple[str, ...]] = ()
    """Global ``.env`` variables the platform needs, e.g. ``("TIKAPI_KEY",)``."""

    required_packages: ClassVar[tuple[str, ...]] = ()
    """Importable module names that must be installed, e.g. ``("instagrapi",)``."""

    known_options: ClassVar[tuple[str, ...]] = ()
    """Names this adapter understands in the ``options:`` block of ``puppets.yaml``."""

    def __init__(self, puppet: PuppetConfig, settings: Settings) -> None:
        self.puppet = puppet
        self.settings = settings
        self.log = logging.getLogger(f"soap.{self.name or 'platform'}.{puppet.name}")

    # -- configuration check (no network) ---------------------------------
    @classmethod
    def check(cls, puppet: PuppetConfig, settings: Settings) -> list[str]:
        """Return human-readable problems that would stop this puppet from running."""
        problems = []
        for module in cls.required_packages:
            if importlib.util.find_spec(module) is None:
                problems.append(
                    f"Python package '{module}' is not installed "
                    f"(pip install -r requirements.txt)."
                )
        for key in cls.required_settings:
            if settings.get(key) is None:
                problems.append(f"{key} is missing in .env")
        for key in cls.required_credentials:
            if puppet.credential(settings, key, required=False) is None:
                problems.append(f"{puppet.env_key(key)} is missing in .env")
        return problems

    @classmethod
    def notes(cls, puppet: PuppetConfig, settings: Settings) -> list[str]:
        """Hints that do not stop a run, e.g. an option name this platform does not know."""
        known = set(cls.known_options) | set(CORE_OPTIONS)
        unknown = sorted(set(puppet.options) - known)
        if not unknown:
            return []
        return [
            f"option(s) {', '.join(unknown)} are not used by the {cls.name} platform "
            f"(known: {', '.join(sorted(known))}) - check the spelling"
        ]

    # -- the five steps the pipeline uses ---------------------------------
    @abstractmethod
    def login(self) -> None:
        """Authenticate the puppet. Raise :class:`LoginError` on failure."""

    @abstractmethod
    def fetch_feed(self, limit: int) -> list[Post]:
        """Return up to ``limit`` posts the platform currently recommends to the puppet.

        The order must be the order in which the platform returned them.
        """

    @abstractmethod
    def download_media(self, post: Post, dest_dir: Path) -> list[Path]:
        """Save the post's images / videos into ``dest_dir`` and return the files.

        File names must be unique per post: start them with the post id (or,
        if the id is not a valid file name, with something derived from it).
        Return an empty list for text-only posts; raise
        :class:`MediaDownloadError` if media exists but cannot be fetched.
        """

    @abstractmethod
    def engage(self, post: Post) -> list[str]:
        """Send the positive signal(s) for a post the persona is interested in.

        Returns the names of the actions that were carried out, e.g.
        ``["like", "save"]``. Raise :class:`PlatformError` if the signal could
        not be sent (the pipeline records the reason and tries once more
        later). Return an empty list only if there was nothing left to do, for
        example because the post is already liked.

        SOAP is deliberately limited to passive signals: adapters never
        comment, share, follow or message.
        """

    def close(self) -> None:
        """Release connections. Called once at the end of a run."""

    # -- helpers for adapters ----------------------------------------------
    def session_file(self, suffix: str = "session.json") -> Path:
        """Where this puppet's login session may be cached (never committed)."""
        self.settings.sessions_dir.mkdir(parents=True, exist_ok=True)
        return self.settings.sessions_dir / f"{self.name}_{self.puppet.name}_{suffix}"

    def keep_sessions_for(self, account: str | None, files: Sequence[Path]) -> None:
        """Make sure cached login files belong to ``account`` (its user name or handle).

        If the puppet was pointed at another account since the files were
        written, they are set aside (renamed, never deleted), so the new
        account starts with a fresh login instead of the old account's session.
        """
        if not account:
            return
        marker = self.session_file("account.sha256")
        fingerprint = hashlib.sha256(account.strip().lower().encode("utf-8")).hexdigest()
        previous = marker.read_text(encoding="utf-8").strip() if marker.is_file() else None
        if previous == fingerprint:
            return
        if previous is not None:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            moved = 0
            for path in files:
                if path.exists():
                    path.rename(path.with_name(f"{path.name}.replaced-{stamp}"))
                    moved += 1
            if moved:
                self.log.warning(
                    "Puppet '%s' now uses a different account; the saved login of the previous "
                    "account was set aside (%d file(s) renamed to *.replaced-%s).",
                    self.puppet.name,
                    moved,
                    stamp,
                )
        marker.write_text(fingerprint + "\n", encoding="utf-8")
