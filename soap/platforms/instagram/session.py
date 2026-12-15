"""Logging a sock puppet in to Instagram and keeping its session alive.

Instagram is strict about automated logins. To look like one phone that stays
logged in, SOAP stores the session (cookies and device ids) in a file per
puppet and reuses it for the next run. Only when Instagram no longer accepts
that session does SOAP log in with username and password again.

The ``instagrapi`` library is imported inside the functions, so the rest of
SOAP keeps working when it is not installed.
"""

from __future__ import annotations

import logging
import os
import secrets
import string
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import urlsplit

from soap.platforms.base import LoginError, PlatformError

T = TypeVar("T")

# The Android app and phone model the original SOAP studies identified as.
DEFAULT_USER_AGENT = (
    "Instagram 410.0.0.0.96 Android "
    "(33/13; 480dpi; 1080x2400; xiaomi; M2007J20CG; surya; qcom; en_US; 641123490)"
)

# If Instagram ends the session more often than this within one run, something is
# wrong with the account; logging in again and again would only make it worse.
MAX_RELOGINS_PER_RUN = 3

_PASSWORD_LENGTH = 20
_PASSWORD_SYMBOLS = "!@%*-_"  # safe to copy into a .env file without quoting

# instagrapi writes every request (and, at DEBUG level, every response) to
# these loggers. Responses can contain session data, so they are kept quiet.
_LIBRARY_LOGGERS = ("instagrapi", "private_request", "public_request", "graphql_request")

# What Instagram's refusals mean, in plain language. The names are exception
# classes of instagrapi; they are looked up by name because older versions of
# the library do not have all of them.
_ACCOUNT_PROBLEMS: tuple[tuple[tuple[str, ...], str], ...] = (
    (
        ("BadPassword", "BadCredentials"),
        "Instagram rejected the username or password.",
    ),
    (
        ("TwoFactorRequired",),
        "Two-factor authentication is switched on for this account. SOAP cannot enter the codes, "
        "so please switch it off for the puppet account.",
    ),
    (
        ("AccountSuspended",),
        "Instagram has suspended or disabled this account.",
    ),
    (
        ("ChallengeError", "CaptchaChallengeRequired"),
        "Instagram asks for an extra identity check (a 'challenge'). Open Instagram with this account "
        "in the app or a browser, complete the check there, then start SOAP again.",
    ),
    (
        ("FeedbackRequired",),
        "Instagram has blocked this kind of action for the account ('action blocked'). "
        "Let the account rest for at least a day.",
    ),
    (
        ("PleaseWaitFewMinutes", "RateLimitError", "ClientThrottledError"),
        "Instagram asks to wait before sending more requests. Try again later and consider a "
        "larger delay_range.",
    ),
    (
        ("SentryBlock", "ProxyAddressIsBlocked"),
        "Instagram has blocked the IP address SOAP connects from. Use a different (residential) proxy.",
    ),
)
_NETWORK_PROBLEM = "Instagram could not be reached. Check the internet connection and the proxy setting."


# ---------------------------------------------------------------------------
# Helpers without state
# ---------------------------------------------------------------------------
def create_client(proxy: str | None, delay_range: Sequence[float]) -> Any:
    """Build an ``instagrapi.Client`` that waits ``delay_range`` seconds before each request."""
    try:
        from instagrapi import Client
    except ImportError as exc:
        raise PlatformError(
            "The Python package 'instagrapi' is not installed (pip install -r requirements.txt)."
        ) from exc

    for name in _LIBRARY_LOGGERS:
        library_logger = logging.getLogger(name)
        if library_logger.getEffectiveLevel() < logging.WARNING:
            library_logger.setLevel(logging.WARNING)
    return Client(proxy=proxy or None, delay_range=[delay_range[0], delay_range[1]])


def _is_instance_of(exc: BaseException, names: Sequence[str]) -> bool:
    try:
        from instagrapi import exceptions as ig_exceptions
    except ImportError:
        return False

    classes = tuple(cls for cls in (getattr(ig_exceptions, name, None) for name in names) if cls)
    return bool(classes) and isinstance(exc, classes)


def account_problem(exc: BaseException) -> str | None:
    """Explain ``exc`` if it means that Instagram is holding the account back.

    Returns ``None`` for errors that concern a single post or request only.
    """
    for names, explanation in _ACCOUNT_PROBLEMS:
        if _is_instance_of(exc, names):
            return explanation
    return None


def network_problem(exc: BaseException) -> str | None:
    """Explain ``exc`` if Instagram could not be reached at all."""
    import requests

    if isinstance(exc, requests.RequestException) or _is_instance_of(exc, ("ClientConnectionError",)):
        return _NETWORK_PROBLEM
    return None


def generate_password() -> str:
    """A random 20-character password with lower case, upper case, digits and symbols."""
    alphabet = string.ascii_letters + string.digits + _PASSWORD_SYMBOLS
    while True:
        password = "".join(secrets.choice(alphabet) for _ in range(_PASSWORD_LENGTH))
        if (
            any(char.islower() for char in password)
            and any(char.isupper() for char in password)
            and any(char.isdigit() for char in password)
            and any(char in _PASSWORD_SYMBOLS for char in password)
        ):
            return password


def write_private_file(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` so that only the current user can read it (mode 0600)."""
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)
    _make_private(path)


def _make_private(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:  # e.g. file systems without Unix permissions
        pass


def proxy_mapping(proxy: str | None) -> dict[str, str] | None:
    """The ``proxies`` argument for ``requests`` (a proxy without scheme is taken as ``http://``)."""
    if not proxy:
        return None
    address = proxy if "://" in proxy else f"http://{proxy}"
    return {"http": address, "https": address}


def proxy_secrets(proxy: str | None) -> list[str]:
    """The parts of a proxy URL that must never show up in a log."""
    if not proxy:
        return []
    parts = urlsplit(proxy if "://" in proxy else f"//{proxy}")
    return [value for value in (proxy, parts.password, parts.netloc if parts.password else None) if value]


# ---------------------------------------------------------------------------
# The session of one puppet
# ---------------------------------------------------------------------------
class InstagramSession:
    """Logs one puppet in and hands out its ``instagrapi`` client."""

    def __init__(
        self,
        *,
        puppet_name: str,
        username: str,
        env_password: str,
        session_path: Path,
        new_password_path: Path,
        previous_password_path: Path,
        proxy: str | None,
        delay_range: Sequence[float],
        user_agent: str,
        log: logging.Logger,
    ) -> None:
        self.puppet_name = puppet_name
        self.username = username
        self.session_path = session_path
        self.new_password_path = new_password_path
        self.previous_password_path = previous_password_path
        self.proxy = proxy
        self.delay_range = delay_range
        self.user_agent = user_agent
        self.log = log

        self._env_password = env_password
        self._password = env_password
        self._uses_stored_password = False
        self._password_changed = False
        self._device_ids: dict[str, Any] | None = None
        self._relogins = 0
        self._client: Any = None

    # -- public interface -------------------------------------------------
    @property
    def client(self) -> Any:
        """The logged-in ``instagrapi`` client."""
        if self._client is None:
            raise PlatformError(
                f"Puppet '{self.puppet_name}' is not logged in to Instagram yet - call login() first."
            )
        return self._client

    @property
    def logged_in(self) -> bool:
        return self._client is not None

    def login(self) -> None:
        """Reuse the saved session if Instagram still accepts it, otherwise log in afresh."""
        self._client = None
        self._device_ids = None
        self._password = self._read_password()
        if self.proxy:
            self.log.info("Connecting to Instagram through the configured proxy.")

        client = None
        if self.session_path.is_file():
            try:
                client = self._login_with_saved_session()
                self.log.info("Logged in to Instagram with the saved session.")
            except Exception as exc:
                if account_problem(exc) or network_problem(exc):
                    # A second attempt would not help and makes the account look more suspicious.
                    raise self._login_error(exc) from exc
                self.log.info(
                    "The saved Instagram session can no longer be used (%s); "
                    "logging in with username and password.",
                    type(exc).__name__,
                )
                self._discard_session_file()

        if client is None:
            try:
                client = self._login_with_password()
            except Exception as exc:
                raise self._login_error(exc) from exc
            self.log.info("Logged in to Instagram with username and password.")

        self._client = client
        self.save()

    def call(self, what: str, request: Callable[[Any], T]) -> T:
        """Run ``request(client)``; if the session has expired, log in again and retry once."""
        from instagrapi.exceptions import LoginRequired

        try:
            return request(self.client)
        except LoginRequired:
            if self._relogins >= MAX_RELOGINS_PER_RUN:
                raise LoginError(
                    self._login_message(
                        f"Instagram ended the session more than {MAX_RELOGINS_PER_RUN} times in this run."
                    )
                ) from None
            self._relogins += 1
            self.log.warning(
                "Instagram ended the session while %s; logging in again and retrying once.", what
            )
        self.login()
        try:
            return request(self.client)
        except LoginRequired as exc:
            raise LoginError(
                self._login_message("Instagram ended the session again right after a new login.")
            ) from exc

    def save(self) -> None:
        """Store the session (cookies, device ids) for the next run. The file is private to the user."""
        try:
            if not self.session_path.exists():
                write_private_file(self.session_path, "{}")
            self.client.dump_settings(self.session_path)
            _make_private(self.session_path)
        except Exception as exc:  # a session that cannot be saved must not stop the run
            self.log.warning("Could not save the Instagram session file (%s).", type(exc).__name__)

    def close(self) -> None:
        """Save the session and close the network connections. The puppet stays logged in."""
        if self._client is None:
            return
        self.save()
        for name in ("private", "public", "graphql"):
            close = getattr(getattr(self._client, name, None), "close", None)
            if callable(close):
                try:
                    close()
                except Exception:  # closing is best effort
                    pass
        self._client = None

    def redact(self, text: str) -> str:
        """Remove passwords and proxy credentials from a text before it is logged."""
        for secret in [self._env_password, self._password, *proxy_secrets(self.proxy)]:
            if secret:
                text = text.replace(secret, "***")
        return text

    # -- the two ways to log in --------------------------------------------
    def _login_with_saved_session(self) -> Any:
        client = self._new_client()
        client.load_settings(self.session_path)
        self._device_ids = (client.get_settings() or {}).get("uuids") or None
        # Loading a session resets the user agent to the library default.
        client.set_user_agent(self.user_agent)
        self._send_login(client)
        client.get_timeline_feed()  # raises LoginRequired if Instagram no longer accepts the session
        return client

    def _login_with_password(self) -> Any:
        client = self._new_client()
        if self._device_ids:
            # Keep the device ids of the old session: Instagram then sees the same phone again.
            client.set_uuids(self._device_ids)
        self._send_login(client)
        return client

    def _new_client(self) -> Any:
        client = create_client(self.proxy, self.delay_range)
        client.set_user_agent(self.user_agent)
        client.change_password_handler = self._on_password_change
        client.challenge_code_handler = self._on_challenge_code
        return client

    def _send_login(self, client: Any) -> None:
        """Log in; if Instagram forces a password change on the way, log in once more with the new one."""
        self._password_changed = False
        try:
            accepted = client.login(self.username, self._password)
        except Exception:
            if not self._password_changed:
                raise
            self.log.info("Logging in again with the new password.")
            accepted = client.login(self.username, self._password)
        if accepted is False:
            raise LoginError(self._login_message("Instagram did not accept the login."))

    def _discard_session_file(self) -> None:
        try:
            self.session_path.unlink()
        except OSError:
            pass

    # -- passwords ------------------------------------------------------------
    def _read_password(self) -> str:
        """The password from ``new_password.txt`` if Instagram forced a change, else the one from ``.env``."""
        self._uses_stored_password = False
        try:
            stored = self.new_password_path.read_text(encoding="utf-8").strip()
        except OSError:
            stored = ""
        if stored:
            self._uses_stored_password = True
            return stored
        return self._env_password

    def _on_password_change(self, username: str) -> str:
        """Called by instagrapi when Instagram demands a new password for the account."""
        new_password = generate_password()
        if self.new_password_path.exists():
            # Keep the password used so far, in case Instagram does not accept the new one.
            os.replace(self.new_password_path, self.previous_password_path)
            _make_private(self.previous_password_path)
        write_private_file(self.new_password_path, new_password + "\n")
        self._password = new_password
        self._uses_stored_password = True
        self._password_changed = True
        self.log.warning(
            "Instagram demanded a password change for puppet '%s'. SOAP generated a new password and "
            "stored it in %s (your .env file was not changed). SOAP reads the password from that file "
            "from now on - keep it safe, you need it to log in to the account yourself.",
            self.puppet_name,
            self.new_password_path,
        )
        return new_password

    def _on_challenge_code(self, username: str, choice: Any = None) -> str:
        """Called by instagrapi when Instagram sends a verification code by e-mail or SMS."""
        from instagrapi.exceptions import ChallengeRequired

        interactive = sys.stdin is not None and sys.stdin.isatty()
        if not interactive:
            raise ChallengeRequired("A verification code is needed, but nobody is there to type it in.")
        channel = str(getattr(choice, "name", "") or "e-mail or SMS").lower().replace("email", "e-mail")
        code = input(
            f"Instagram sent a verification code by {channel} to the account of puppet "
            f"'{self.puppet_name}'. Please type it in and press Enter: "
        ).strip()
        if not code:
            raise ChallengeRequired("No verification code was entered.")
        return code

    # -- error messages ---------------------------------------------------------
    def _login_message(self, reason: str) -> str:
        message = f"Instagram login failed for puppet '{self.puppet_name}': {reason}"
        if self._uses_stored_password:
            message += (
                f" SOAP used the password stored in {self.new_password_path} (written after Instagram "
                "demanded a password change). If you have changed the password yourself since then, "
                "delete that file so that the password from .env is used again."
            )
        return message

    def _login_error(self, exc: BaseException) -> LoginError:
        """Turn any failure into a :class:`LoginError` whose text contains no secrets."""
        if isinstance(exc, LoginError):
            return exc
        if isinstance(exc, PlatformError):
            return LoginError(str(exc))
        reason = account_problem(exc) or network_problem(exc)
        if reason is None:
            reason = (
                f"unexpected answer from Instagram ({type(exc).__name__}). Check the username and password "
                "in .env; if they are correct, Instagram may be refusing automated logins for this "
                "account or IP address - try again later or log in once by hand."
            )
        self.log.debug("Login failure details: %s", self.redact(str(exc))[:500])
        return LoginError(self._login_message(reason))
