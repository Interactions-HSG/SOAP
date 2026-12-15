"""X (Twitter) adapter - EXPERIMENTAL.

Reads the home timeline of a sock puppet with the unofficial ``twikit``
client and likes the posts its persona is interested in. See ``README.md``
in this folder for the settings and the known limitations.

twikit is asynchronous, SOAP's pipeline is not. The adapter therefore owns
one private event loop: it is created in :meth:`XPlatform.login`, reused for
every request and closed in :meth:`XPlatform.close`.
"""

from __future__ import annotations

import asyncio
import math
import os
import sys
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any, TypeVar

import requests

from soap.config import ConfigError, PuppetConfig, Settings
from soap.models import Post
from soap.platforms.base import EngagementBlocked, LoginError, MediaDownloadError, Platform, PlatformError
from soap.platforms.x.convert import describe_media, tweet_to_post

T = TypeVar("T")

# puppets.yaml option "feed" -> the twikit method that reads that timeline.
FEED_METHODS = {"foryou": "get_timeline", "following": "get_latest_timeline"}
DEFAULT_FEED = "foryou"
DEFAULT_LANGUAGE = "en-US"
DEFAULT_DELAY_SECONDS = 2.0

MAX_EXTRA_PAGES = 5  # how often the feed is asked for "more" to reach the limit
API_TIMEOUT = 30.0  # seconds; twikit's default of 5 is too short behind a proxy
DOWNLOAD_TIMEOUT = (10, 120)  # seconds to connect / to wait for data
DOWNLOAD_CHUNK = 1 << 16
ALREADY_LIKED = 139  # X's error code for "you have already liked this post"


class XPlatform(Platform):
    """A sock puppet on X. Likes are the only signal it ever sends."""

    name = "x"
    required_credentials = ("USERNAME", "EMAIL", "PASSWORD")
    required_packages = ("twikit",)
    known_options = ("feed", "language", "delay_seconds")

    def __init__(self, puppet: PuppetConfig, settings: Settings) -> None:
        super().__init__(puppet, settings)
        problems = _option_problems(puppet)
        if problems:
            raise ConfigError(f"Puppet '{puppet.name}': " + "; ".join(problems) + ".")
        self._feed = _feed_option(puppet)
        self._language = str(puppet.option("language", DEFAULT_LANGUAGE)).strip()
        self._delay = _delay_option(puppet) or 0.0
        self._client: Any = None  # twikit.Client
        self._loop: asyncio.AbstractEventLoop | None = None
        self._last_call: float | None = None

    @classmethod
    def check(cls, puppet: PuppetConfig, settings: Settings) -> list[str]:
        return super().check(puppet, settings) + _option_problems(puppet)

    # ------------------------------------------------------------------ login
    def login(self) -> None:
        """Reuse the saved session if X still accepts it, otherwise log in with the password."""
        self.close()  # calling login() twice starts from a clean state
        twikit = _import_twikit()
        try:
            self._client = twikit.Client(
                language=self._language,
                proxy=self.puppet.proxy(self.settings),
                timeout=API_TIMEOUT,
            )
        except Exception:  # noqa: BLE001
            # The original error may quote the proxy address, so it is not passed on.
            raise LoginError(
                f"Could not set up the X client for puppet '{self.puppet.name}'. If a proxy is "
                f"configured ({self.puppet.env_key('PROXY')} or SOAP_PROXY), check that it is a "
                "complete address such as http://host:port."
            ) from None
        self._loop = asyncio.new_event_loop()
        cookie_file = self.session_file("cookies.json")
        self.keep_sessions_for(self.puppet.credential(self.settings, "USERNAME", required=False), [cookie_file])
        try:
            if not self._login_with_saved_session(cookie_file):
                self._login_with_password(cookie_file)
        except BaseException:
            self.close()  # a failed login must not leave the event loop behind
            raise

    def _login_with_saved_session(self, cookie_file: Path) -> bool:
        """Load the saved cookies and ask X whether they are still valid."""
        name = self.puppet.name
        if not cookie_file.is_file():
            self.log.info("Puppet '%s' has no saved X session yet.", name)
            return False
        try:
            self._client.load_cookies(str(cookie_file))
        except Exception as exc:  # noqa: BLE001 - damaged file: fall back to the password
            self.log.warning(
                "The saved X session %s cannot be read (%s). Logging in with the password; "
                "the file is replaced once that login succeeds.",
                cookie_file.name,
                type(exc).__name__,
            )
            return False
        try:
            self._run(self._client.user_id)  # small request that only works when logged in
        except PlatformError:
            raise
        except Exception as exc:  # noqa: BLE001
            if not _session_rejected(exc):
                # Network trouble, rate limit, locked account ...: a new password
                # login would not help and could get the account flagged.
                raise LoginError(
                    f"Could not check the saved X session of puppet '{name}' ({_explain(exc)}). "
                    f"The session file was kept. To force a new login, delete {cookie_file.name} "
                    "from the sessions folder."
                ) from exc
            self.log.warning(
                "X no longer accepts the saved session of puppet '%s'. Logging in with the "
                "password; %s is replaced once that login succeeds.",
                name,
                cookie_file.name,
            )
            return False
        self.log.info("Puppet '%s' is logged in to X with its saved session.", name)
        return True

    def _login_with_password(self, cookie_file: Path) -> None:
        name = self.puppet.name
        username = self.puppet.credential(self.settings, "USERNAME")
        email = self.puppet.credential(self.settings, "EMAIL")
        password = self.puppet.credential(self.settings, "PASSWORD")
        totp_secret = self.puppet.credential(self.settings, "TOTP_SECRET", required=False)

        self.log.info("Logging puppet '%s' in to X with user name, e-mail and password.", name)
        # In a terminal twikit may ask for X's confirmation code; elsewhere it must not wait.
        prompt_guard = nullcontext() if _has_terminal() else _no_keyboard_prompt()
        try:
            with prompt_guard:
                self._run(
                    lambda: self._client.login(
                        auth_info_1=username,
                        auth_info_2=email,
                        password=password,
                        totp_secret=totp_secret,
                    )
                )
        except _CodeRequested:
            raise LoginError(
                f"X asked puppet '{name}' for a confirmation code (sent by e-mail or shown by an "
                "authenticator app), but SOAP is not running in a terminal where it could be typed. "
                "Run SOAP once in a terminal, or set "
                f"{self.puppet.env_key('TOTP_SECRET')} for accounts with two-factor authentication."
            ) from None
        except PlatformError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise LoginError(
                f"Puppet '{name}' could not log in to X with its password ({_explain(exc)}). Check "
                f"{self.puppet.env_key('USERNAME')}, {self.puppet.env_key('EMAIL')} and "
                f"{self.puppet.env_key('PASSWORD')} in .env, and that the account can log in at "
                "x.com in a browser."
            ) from exc

        if not self._client.get_cookies():
            raise LoginError(f"X did not open a session for puppet '{name}' (no cookies received).")
        try:
            self._client.save_cookies(str(cookie_file))
            os.chmod(cookie_file, 0o600)  # the cookies are as sensitive as the password
            self.log.info("Puppet '%s' is logged in to X; session saved as %s.", name, cookie_file.name)
        except OSError as exc:
            self.log.warning(
                "Puppet '%s' is logged in to X, but the session could not be saved (%s). "
                "The next run will log in with the password again.",
                name,
                type(exc).__name__,
            )

    # ------------------------------------------------------------------- feed
    def fetch_feed(self, limit: int) -> list[Post]:
        """Read the "For you" (or "Following") timeline in the order X returned it."""
        client = self._require_client()
        if limit <= 0:
            return []
        posts: list[Post] = []
        seen: set[str] = set()
        page = self._api("read the feed", getattr(client, FEED_METHODS[self._feed]))
        extra_pages = 0
        while True:
            new_on_page = 0
            for tweet in page:
                post = tweet_to_post(tweet, self._feed)
                if post is None or post.post_id in seen:
                    continue
                seen.add(post.post_id)
                posts.append(post)
                new_on_page += 1
                if len(posts) >= limit:
                    return posts
            fetch_more = getattr(page, "next", None)
            if new_on_page == 0 or extra_pages >= MAX_EXTRA_PAGES or not callable(fetch_more):
                break
            extra_pages += 1
            page = self._api("read more of the feed", fetch_more)
        self.log.info("X returned %d of the %d requested posts.", len(posts), limit)
        return posts

    # ------------------------------------------------------------------ media
    def download_media(self, post: Post, dest_dir: Path) -> list[Path]:
        """Save photos as images and videos / GIFs as mp4: ``<post id>_<n>.<ext>``."""
        if post.handle is not None:
            media = describe_media(post.handle)  # twikit's media objects
        else:
            media = post.raw.get("media") or []  # the same description, saved in the database
        if not media:
            return []
        dest_dir = Path(dest_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        files: list[Path] = []
        for number, item in enumerate(media, start=1):
            url = item.get("download_url")
            if not url:
                raise MediaDownloadError(
                    f"Tweet {post.post_id}: X offers no downloadable file for its {item.get('type')}."
                )
            target = dest_dir / f"{post.post_id}_{number}{item.get('extension') or '.bin'}"
            self._download(url, target)
            files.append(target)
        return files

    def _download(self, url: str, target: Path) -> None:
        """Fetch one file from X's media servers (they need no login)."""
        proxy = self.puppet.proxy(self.settings)
        unfinished = target.with_name(target.name + ".part")
        size = 0
        try:
            with requests.get(
                url,
                stream=True,
                timeout=DOWNLOAD_TIMEOUT,
                proxies={"http": proxy, "https": proxy} if proxy else None,
            ) as response:
                response.raise_for_status()
                with unfinished.open("wb") as handle:
                    for chunk in response.iter_content(chunk_size=DOWNLOAD_CHUNK):
                        size += handle.write(chunk)
            if size:
                unfinished.replace(target)
        except (requests.RequestException, OSError) as exc:
            unfinished.unlink(missing_ok=True)
            status = getattr(getattr(exc, "response", None), "status_code", None)
            reason = f"HTTP {status}" if status else type(exc).__name__
            # The error text is left out on purpose: it can contain the proxy address.
            raise MediaDownloadError(f"Could not download {target.name} from X ({reason}).") from exc
        if not size:
            unfinished.unlink(missing_ok=True)
            raise MediaDownloadError(f"Could not download {target.name} from X (the file was empty).")

    # ----------------------------------------------------------------- engage
    def engage(self, post: Post) -> list[str]:
        """Like the tweet. Nothing else: no reply, repost, follow or message."""
        client = self._require_client()
        tweet_id = str(post.post_id)
        try:
            response = self._api(f"like tweet {tweet_id}", lambda: client.favorite_tweet(tweet_id))
        except LoginError:
            raise
        except PlatformError as exc:
            if isinstance(exc.__cause__, _import_twikit().errors.TooManyRequests):
                raise EngagementBlocked(str(exc)) from exc
            raise
        errors = _response_errors(response)
        if any(code == ALREADY_LIKED for code, _ in errors):
            self.log.info("Tweet %s was already liked by puppet '%s'.", tweet_id, self.puppet.name)
        elif errors:
            details = "; ".join(f"code {code}: {message[:120]}" for code, message in errors)
            raise PlatformError(f"X did not accept the like for tweet {tweet_id} ({details}).")
        return ["like"]

    # ------------------------------------------------------------------ close
    def close(self) -> None:
        """Close the connection and the event loop. Safe to call more than once."""
        client, loop = self._client, self._loop
        self._client = self._loop = None
        self._last_call = None
        if loop is None or loop.is_closed():
            return
        try:
            if client is not None:
                loop.run_until_complete(client.http.aclose())  # twikit's httpx connection
            pending = asyncio.all_tasks(loop)  # e.g. a request interrupted with Ctrl+C
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.run_until_complete(loop.shutdown_asyncgens())
        except Exception as exc:  # noqa: BLE001 - closing must never hide the real error
            self.log.debug("Ignoring %s while closing the X connection.", type(exc).__name__)
        finally:
            loop.close()

    # ---------------------------------------------------------------- helpers
    def _require_client(self) -> Any:
        if self._client is None or self._loop is None:
            raise PlatformError(f"Puppet '{self.puppet.name}' is not logged in to X - call login() first.")
        return self._client

    def _run(self, call: Callable[[], Awaitable[T]]) -> T:
        """Run one twikit call on the adapter's event loop, after the configured pause."""
        self._require_client()
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass  # the normal case: nothing else is running an event loop
        else:
            raise PlatformError(
                "The X adapter cannot be used from inside a running asyncio event loop "
                "(for example a Jupyter notebook). Run SOAP from the command line instead."
            )
        if self._last_call is not None:
            wait = self._delay - (time.monotonic() - self._last_call)
            if wait > 0:
                time.sleep(wait)
        try:
            return self._loop.run_until_complete(call())
        finally:
            self._last_call = time.monotonic()

    def _api(self, action: str, call: Callable[[], Awaitable[T]]) -> T:
        """Like :meth:`_run`, with twikit's errors turned into SOAP's errors."""
        try:
            return self._run(call)
        except PlatformError:
            raise
        except Exception as exc:  # noqa: BLE001
            message = f"Puppet '{self.puppet.name}' could not {action} on X ({_explain(exc)})."
            if _session_lost(exc):
                raise LoginError(message) from exc
            raise PlatformError(message) from exc


# ---------------------------------------------------------------------------
# Options from puppets.yaml
# ---------------------------------------------------------------------------
def _feed_option(puppet: PuppetConfig) -> str:
    """``foryou`` or ``following``; spelling such as ``For-You`` is accepted."""
    text = str(puppet.option("feed", DEFAULT_FEED)).lower()
    return "".join(character for character in text if character.isalnum())


def _delay_option(puppet: PuppetConfig) -> float | None:
    """Seconds to wait between two requests, or ``None`` if the value is unusable."""
    value = puppet.option("delay_seconds", DEFAULT_DELAY_SECONDS)
    if isinstance(value, bool):
        return None
    try:
        delay = float(value)
    except (TypeError, ValueError):
        return None
    return delay if math.isfinite(delay) and delay >= 0 else None


def _option_problems(puppet: PuppetConfig) -> list[str]:
    problems = []
    if _feed_option(puppet) not in FEED_METHODS:
        problems.append(f"option 'feed' is '{puppet.option('feed')}', but must be 'foryou' or 'following'")
    if _delay_option(puppet) is None:
        problems.append("option 'delay_seconds' must be a number of seconds (0 or more)")
    language = puppet.option("language", DEFAULT_LANGUAGE)
    if not isinstance(language, str) or not language.strip():
        problems.append("option 'language' must be a language code such as 'en-US'")
    return problems


# ---------------------------------------------------------------------------
# twikit: lazy import and error handling
# ---------------------------------------------------------------------------
def _import_twikit() -> Any:
    """Import twikit only when it is needed, so SOAP starts without it."""
    try:
        import twikit
    except ImportError as exc:
        raise LoginError(
            "The X adapter needs the Python package 'twikit' (pip install -r requirements.txt)."
        ) from exc
    return twikit


def _session_rejected(exc: BaseException) -> bool:
    """``True`` if X answered "not logged in" (HTTP 401) to a request made with saved cookies."""
    return isinstance(exc, _import_twikit().errors.Unauthorized)


def _session_lost(exc: BaseException) -> bool:
    """``True`` for errors after which this puppet's run cannot continue."""
    errors = _import_twikit().errors
    return isinstance(exc, (errors.Unauthorized, errors.AccountLocked, errors.AccountSuspended))


def _explain(exc: BaseException) -> str:
    """Name an error and say what it usually means.

    Only the *type* of the error is reported. Its text can contain X's raw
    answer, so it is kept out of log files and the database.
    """
    name = type(exc).__name__
    errors = _import_twikit().errors
    if isinstance(exc, errors.AccountLocked):
        return f"{name}: X has locked the account - open x.com in a browser and complete the check"
    if isinstance(exc, errors.AccountSuspended):
        return f"{name}: X has suspended the account"
    if isinstance(exc, errors.TooManyRequests):
        return f"{name}: X's rate limit was reached - wait a while or raise 'delay_seconds'"
    if isinstance(exc, errors.Unauthorized):
        return f"{name}: X does not accept the session"
    if isinstance(exc, errors.TwitterException):
        return f"{name}: X refused the request"
    if _is_network_error(exc):
        return f"{name}: network problem - check the internet connection and the proxy setting"
    return f"{name}: unexpected answer - X may have changed its website; try 'pip install -U twikit'"


def _is_network_error(exc: BaseException) -> bool:
    if isinstance(exc, (OSError, asyncio.TimeoutError)):
        return True
    try:
        import httpx  # installed together with twikit
    except ImportError:
        return False
    return isinstance(exc, httpx.TransportError)


def _response_errors(response: Any) -> list[tuple[Any, str]]:
    """``(code, message)`` pairs X reported inside an otherwise successful answer."""
    try:
        body = response.json()
    except Exception:  # noqa: BLE001 - no JSON body means nothing was reported
        return []
    if not isinstance(body, dict):
        return []
    errors = body.get("errors") or []
    return [(item.get("code"), str(item.get("message") or "")) for item in errors if isinstance(item, dict)]


# ---------------------------------------------------------------------------
# twikit asks for confirmation codes on the keyboard
# ---------------------------------------------------------------------------
class _CodeRequested(Exception):
    """X wants a confirmation code and nobody is there to type it."""


def _has_terminal() -> bool:
    """``True`` if a person can read a question on the screen and type an answer."""
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except (AttributeError, OSError, ValueError):  # no or closed standard streams
        return False


@contextmanager
def _no_keyboard_prompt() -> Iterator[None]:
    """Make twikit fail instead of waiting for keyboard input.

    When X wants a confirmation code, twikit's ``login`` prints X's message
    and calls ``input()``. In a terminal that is helpful; in an unattended
    run it would block forever. Inside this block both functions are
    therefore replaced in twikit's client module.
    """
    try:
        import twikit.client.client as twikit_module
    except ImportError:  # a twikit version with another layout: nothing to guard
        yield
        return

    def refuse(*_args: Any, **_kwargs: Any) -> str:
        raise _CodeRequested()

    def silent(*_args: Any, **_kwargs: Any) -> None:
        return None

    names = {"input": refuse, "print": silent}
    missing = object()
    previous = {name: vars(twikit_module).get(name, missing) for name in names}
    for name, replacement in names.items():
        setattr(twikit_module, name, replacement)
    try:
        yield
    finally:
        for name, value in previous.items():
            if value is missing:
                delattr(twikit_module, name)
            else:
                setattr(twikit_module, name, value)
