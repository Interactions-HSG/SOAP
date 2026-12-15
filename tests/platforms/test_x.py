"""Tests for the X adapter.

Nothing here touches the network or a real account: ``twikit.Client`` is
replaced by :class:`FakeClient`, downloads by :class:`FakeDownload` and the
clock by :class:`FakeClock`. The tweets are real ``twikit`` objects built from
invented data, so the adapter is checked against the installed twikit version.
"""

from __future__ import annotations

import asyncio
import builtins
import inspect
import json
import os
import stat
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest
import requests
import twikit
import twikit.client.client as twikit_client_module
from twikit.tweet import tweet_from_data
from twikit.utils import Result

from soap.config import ConfigError
from soap.models import Post
from soap.platforms.base import LoginError, MediaDownloadError, PlatformError
from soap.platforms.x import XPlatform
from soap.platforms.x import platform as x_platform
from soap.platforms.x.convert import best_mp4, to_int, to_iso

RealClient = twikit.Client  # kept before any test replaces ``twikit.Client``
real_has_terminal = x_platform._has_terminal  # kept before the ``no_terminal`` fixture replaces it

# Obviously invented values - never use real ones in tests.
USERNAME = "puppet_handle"
EMAIL = "puppet@example.org"
PASSWORD = "not-a-real-password"
CREDENTIALS = {"X_USERNAME": USERNAME, "X_EMAIL": EMAIL, "X_PASSWORD": PASSWORD}
FRESH_COOKIES = {"auth_token": "fresh-fake-token", "ct0": "fresh-fake-csrf"}
OLD_COOKIES = {"auth_token": "old-fake-token", "ct0": "old-fake-csrf"}


# ---------------------------------------------------------------------------
# Invented X data, in the shape of X's web API
# ---------------------------------------------------------------------------
def user_payload(screen_name: str = "cat_fan") -> dict[str, Any]:
    return {
        "rest_id": "900",
        "is_blue_verified": False,
        "legacy": {
            "created_at": "Mon Jan 02 03:04:05 +0000 2017",
            "name": "Cat Fan",
            "screen_name": screen_name,
            "profile_image_url_https": "https://img.example/profile.jpg",
            "location": "",
            "description": "Invented account",
            "entities": {"description": {"urls": []}},
            "pinned_tweet_ids_str": [],
            "verified": False,
            "possibly_sensitive": False,
            "can_dm": False,
            "can_media_tag": False,
            "want_retweets": False,
            "default_profile": True,
            "default_profile_image": False,
            "has_custom_timelines": False,
            "followers_count": 5,
            "fast_followers_count": 0,
            "normal_followers_count": 5,
            "friends_count": 3,
            "favourites_count": 1,
            "listed_count": 0,
            "media_count": 0,
            "statuses_count": 9,
            "is_translator": False,
            "translator_type": "none",
            "withheld_in_countries": [],
        },
    }


def tweet_payload(
    tweet_id: str,
    text: str = "Three kittens in a box",
    media: list[dict[str, Any]] | None = None,
    screen_name: str = "cat_fan",
    **legacy: Any,
) -> dict[str, Any]:
    payload = {
        "__typename": "Tweet",
        "rest_id": tweet_id,
        "core": {"user_results": {"result": user_payload(screen_name)}},
        "edit_control": {"is_edit_eligible": True, "edits_remaining": "5"},
        "views": {"count": "1234", "state": "EnabledWithCount"},
        "legacy": {
            "created_at": "Wed Oct 10 20:19:24 +0000 2018",
            "full_text": text,
            "lang": "en",
            "is_quote_status": False,
            "reply_count": 3,
            "favorite_count": 42,
            "favorited": False,
            "retweet_count": 7,
            "quote_count": 1,
            "bookmark_count": 2,
            "entities": {"hashtags": [], "urls": [], "media": media or []},
        },
    }
    payload["legacy"].update(legacy)
    return payload


def photo(number: int = 1, suffix: str = ".jpg") -> dict[str, Any]:
    return {
        "type": "photo",
        "id_str": f"70{number}",
        "media_url_https": f"https://img.example/media/photo{number}{suffix}",
    }


def video(kind: str = "video") -> dict[str, Any]:
    return {
        "type": kind,
        "id_str": "801",
        "media_url_https": "https://img.example/media/preview.jpg",
        "video_info": {
            "aspect_ratio": [16, 9],
            "duration_millis": 9000,
            "variants": [
                {"content_type": "application/x-mpegURL", "url": "https://video.example/playlist.m3u8"},
                {
                    "bitrate": 256000,
                    "content_type": "video/mp4",
                    "url": "https://video.example/low.mp4?tag=1",
                },
                {
                    "bitrate": 2176000,
                    "content_type": "video/mp4",
                    "url": "https://video.example/high.mp4?tag=1",
                },
                {
                    "bitrate": 832000,
                    "content_type": "video/mp4",
                    "url": "https://video.example/mid.mp4?tag=1",
                },
            ],
        },
    }


def twikit_builtin(name: str) -> Any:
    """Find ``input`` / ``print`` the way the code of the real ``Client.login`` does."""
    return RealClient.login.__globals__.get(name, getattr(builtins, name))


def make_tweet(payload: dict[str, Any]) -> twikit.Tweet:
    """Build a real twikit ``Tweet`` the same way twikit does for a timeline entry."""
    entry = {
        "entryId": f"tweet-{payload['rest_id']}",
        "content": {"itemContent": {"itemType": "TimelineTweet", "tweet_results": {"result": payload}}},
    }
    return tweet_from_data(None, entry)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------
class World:
    """What the pretend X does. Tests change the attributes they care about."""

    def __init__(self) -> None:
        self.clients: list[FakeClient] = []
        self.calls: list[str] = []
        self.loops: list[asyncio.AbstractEventLoop] = []
        self.pages: dict[str, list[list[dict[str, Any]]]] = {"foryou": [[]], "following": [[]]}
        self.client_error: Exception | None = None
        self.session_error: Exception | None = None
        self.login_error: Exception | None = None
        self.feed_error: Exception | None = None
        self.like_error: Exception | None = None
        self.like_body: Any = {"data": {"favorite_tweet": "Done"}}
        self.login_cookies: dict[str, str] = dict(FRESH_COOKIES)
        self.login_kwargs: dict[str, Any] = {}
        self.login_asks_for_code = False
        self.typed_code: str | None = None
        self.liked: list[str] = []
        # Only used with OfflineClient:
        self.answers: dict[str, Any] = {}
        self.requests: list[dict[str, Any]] = []


class FakeConnection:
    def __init__(self) -> None:
        self.closed = False

    async def aclose(self) -> None:
        self.closed = True


class FakeResponse:
    def __init__(self, body: Any) -> None:
        self._body = body

    def json(self) -> Any:
        return self._body


class FakeClient:
    """Stands in for ``twikit.Client``: same method names and signatures, no network."""

    world: World  # set by the ``world`` fixture

    def __init__(self, language="en-US", proxy=None, captcha_solver=None, user_agent=None, **kwargs):
        if self.world.client_error is not None:
            raise self.world.client_error
        self.language = language
        self.proxy = proxy
        self.kwargs = kwargs
        self.http = FakeConnection()
        self.cookies: dict[str, str] = {}
        self.world.clients.append(self)

    def _request(self, name: str) -> None:
        self.world.calls.append(name)
        self.world.loops.append(asyncio.get_running_loop())

    def load_cookies(self, path):
        self.world.calls.append("load_cookies")
        self.cookies = json.loads(Path(path).read_text(encoding="utf-8"))

    def save_cookies(self, path):
        self.world.calls.append("save_cookies")
        Path(path).write_text(json.dumps(self.cookies), encoding="utf-8")

    def get_cookies(self):
        return dict(self.cookies)

    async def user_id(self):
        self._request("user_id")
        if self.world.session_error is not None:
            raise self.world.session_error
        return "900"

    async def login(
        self,
        *,
        auth_info_1,
        auth_info_2=None,
        password,
        totp_secret=None,
        cookies_file=None,
        enable_ui_metrics=True,
    ):
        self._request("login")
        self.world.login_kwargs = {
            "auth_info_1": auth_info_1,
            "auth_info_2": auth_info_2,
            "password": password,
            "totp_secret": totp_secret,
            "cookies_file": cookies_file,
        }
        if self.world.login_error is not None:
            raise self.world.login_error
        if self.world.login_asks_for_code:
            self.world.typed_code = twikit_builtin("input")(">>> ")  # as the real login does
        self.cookies = dict(self.world.login_cookies)

    async def get_timeline(self, count=20, seen_tweet_ids=None, cursor=None):
        return self._page("foryou", "get_timeline", self.get_timeline, count, seen_tweet_ids, cursor)

    async def get_latest_timeline(self, count=20, seen_tweet_ids=None, cursor=None):
        return self._page(
            "following", "get_latest_timeline", self.get_latest_timeline, count, seen_tweet_ids, cursor
        )

    def _page(self, feed, name, method, count, seen_tweet_ids, cursor):
        self._request(name)
        if self.world.feed_error is not None:
            raise self.world.feed_error
        pages = self.world.pages[feed]
        index = int(cursor or 0)
        tweets = [make_tweet(payload) for payload in pages[index]] if index < len(pages) else []
        next_cursor = str(index + 1)
        return Result(tweets, partial(method, count, seen_tweet_ids, next_cursor), next_cursor)

    async def favorite_tweet(self, tweet_id):
        self._request("favorite_tweet")
        if self.world.like_error is not None:
            raise self.world.like_error
        self.world.liked.append(tweet_id)
        return FakeResponse(self.world.like_body)


class OfflineClient(RealClient):
    """The real twikit client; only ``request``, its single door to the network, is replaced.

    ``world.answers`` maps the last part of the requested address (for
    example ``HomeTimeline``) to the JSON X would send, or to a function that
    builds it from the request.
    """

    world: World  # set by the ``offline_twikit`` fixture

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.world.clients.append(self)

    async def request(self, method, url, auto_unlock=True, raise_exception=True, **kwargs):
        endpoint = url.rsplit("/", 1)[-1].split("?")[0]
        self.world.calls.append(endpoint)
        self.world.requests.append({"endpoint": endpoint, "method": method, **kwargs})
        answer = self.world.answers[endpoint]  # KeyError: the adapter asked for something unexpected
        body = answer(self, kwargs) if callable(answer) else answer
        return body, httpx.Response(200, json=body)


def timeline_answer(pages: dict[str | None, list[dict[str, Any]]]):
    """X's answer to a timeline request: the entries for the cursor that was sent."""

    def answer(_client, request: dict[str, Any]) -> dict[str, Any]:
        cursor = request["json"]["variables"].get("cursor")
        entries = [
            *pages.get(cursor, []),
            cursor_entry("Top", "TOP"),
            cursor_entry("Bottom", f"after-{cursor}"),
        ]
        return {"data": {"home": {"home_timeline_urt": {"instructions": [{"entries": entries}]}}}}

    return answer


def tweet_entry(payload: dict[str, Any], promoted: bool = False) -> dict[str, Any]:
    item = {"itemType": "TimelineTweet", "tweet_results": {"result": payload}}
    if promoted:  # how X marks an advertisement: next to the tweet, not inside it
        item["promotedMetadata"] = {"disclosureType": "NoDisclosure"}
    prefix = "promoted-tweet" if promoted else "tweet"
    return {"entryId": f"{prefix}-{payload['rest_id']}", "content": {"itemContent": item}}


def cursor_entry(kind: str, value: str) -> dict[str, Any]:
    return {"entryId": f"cursor-{kind.lower()}-0", "content": {"cursorType": kind, "value": value}}


WHO_TO_FOLLOW = {"entryId": "who-to-follow-0", "content": {"items": [], "displayType": "Vertical"}}


class FakeClock:
    """Replaces ``time`` inside the adapter: ``sleep`` only moves the clock."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class FakeDownload:
    """Stands in for the streaming response of ``requests.get``."""

    def __init__(self, content: bytes = b"media-bytes", status: int = 200) -> None:
        self.content = content
        self.status = status

    def __enter__(self) -> FakeDownload:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def raise_for_status(self) -> None:
        if self.status >= 400:
            response = requests.Response()
            response.status_code = self.status
            raise requests.HTTPError("failed", response=response)

    def iter_content(self, chunk_size: int = 1):
        if self.content:
            yield self.content


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def world(monkeypatch) -> World:
    """Replace ``twikit.Client`` for every test, so none can reach X."""
    world = World()
    monkeypatch.setattr(twikit, "Client", type("FakeClientForTest", (FakeClient,), {"world": world}))
    return world


@pytest.fixture
def offline_twikit(monkeypatch, world) -> World:
    """Use the real twikit client, cut off from the network (see :class:`OfflineClient`)."""
    monkeypatch.setattr(twikit, "Client", type("OfflineClientForTest", (OfflineClient,), {"world": world}))
    world.answers = {
        "settings.json": {"screen_name": USERNAME},
        "UserByScreenName": {"data": {"user": {"result": user_payload(USERNAME)}}},
        "FavoriteTweet": {"data": {"favorite_tweet": "Done"}},
    }
    return world


@pytest.fixture(autouse=True)
def clock(monkeypatch) -> FakeClock:
    """No test ever really waits."""
    clock = FakeClock()
    monkeypatch.setattr(x_platform, "time", clock)
    return clock


@pytest.fixture(autouse=True)
def downloads(monkeypatch) -> list[dict[str, Any]]:
    """Record downloads instead of doing them. ``downloads.response`` can be replaced."""

    class Recorder(list):
        response: Any = FakeDownload()

    recorder = Recorder()

    def fake_get(url, **kwargs):
        recorder.append({"url": url, **kwargs})
        if isinstance(recorder.response, Exception):
            raise recorder.response
        return recorder.response

    monkeypatch.setattr(requests, "get", fake_get)
    return recorder


@pytest.fixture(autouse=True)
def no_terminal(monkeypatch) -> None:
    """Tests behave like an unattended run unless they say otherwise."""
    monkeypatch.setattr(x_platform, "_has_terminal", lambda: False)

    def unexpected_prompt(*_args, **_kwargs):
        raise AssertionError("the adapter waited for keyboard input")

    monkeypatch.setattr(builtins, "input", unexpected_prompt)


@pytest.fixture
def make_platform(make_settings, make_puppet):
    """Factory: ``make_platform(env={...}, options={...})`` -> XPlatform (closed after the test)."""
    created: list[XPlatform] = []

    def _make(
        env: dict[str, str] | None = None, options: dict[str, Any] | None = None, **puppet
    ) -> XPlatform:
        settings = make_settings(**(CREDENTIALS if env is None else env))
        config = make_puppet("x", options={"delay_seconds": 0, **(options or {})}, **puppet)
        platform = XPlatform(config, settings)
        created.append(platform)
        return platform

    yield _make
    for platform in created:
        platform.close()


def save_session(platform: XPlatform, cookies: dict[str, str] | str = OLD_COOKIES) -> Path:
    """Pretend an earlier run left a cookie file behind."""
    path = platform.session_file("cookies.json")
    path.write_text(cookies if isinstance(cookies, str) else json.dumps(cookies), encoding="utf-8")
    return path


def stored(post: Post) -> Post:
    """The post as the database hands it back after a restart: no ``handle``."""
    raw = json.loads(json.dumps(post.raw, ensure_ascii=False, default=str))
    return Post(platform=post.platform, post_id=post.post_id, media_type=post.media_type, raw=raw)


# ---------------------------------------------------------------------------
# The fakes must look like the installed twikit
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "method",
    [
        "__init__",
        "login",
        "user_id",
        "load_cookies",
        "save_cookies",
        "get_cookies",
        "get_timeline",
        "get_latest_timeline",
        "favorite_tweet",
    ],
)
def test_fake_client_matches_the_installed_twikit(method):
    real, fake = getattr(RealClient, method), getattr(FakeClient, method)
    real_parameters = [(p.name, p.kind) for p in inspect.signature(real).parameters.values()]
    fake_parameters = [(p.name, p.kind) for p in inspect.signature(fake).parameters.values()]
    assert fake_parameters == real_parameters
    assert inspect.iscoroutinefunction(fake) == inspect.iscoroutinefunction(real)


def test_real_twikit_client_accepts_the_arguments_the_adapter_passes():
    loop = asyncio.new_event_loop()
    try:
        client = RealClient(
            language="en-US", proxy="http://proxy.invalid:8080", timeout=x_platform.API_TIMEOUT
        )
        assert client.http.timeout.read == x_platform.API_TIMEOUT
        assert "proxy.invalid" in client.proxy
        loop.run_until_complete(client.http.aclose())  # the call close() relies on
    finally:
        loop.close()


# ---------------------------------------------------------------------------
# check() and options
# ---------------------------------------------------------------------------
def test_class_attributes():
    assert XPlatform.name == "x"
    assert XPlatform.required_credentials == ("USERNAME", "EMAIL", "PASSWORD")
    assert XPlatform.required_packages == ("twikit",)


def test_check_reports_missing_credentials(make_settings, make_puppet):
    problems = XPlatform.check(make_puppet("x"), make_settings(X_USERNAME=USERNAME))
    assert problems == ["X_EMAIL is missing in .env", "X_PASSWORD is missing in .env"]


def test_check_uses_the_account_prefix(make_settings, make_puppet):
    problems = XPlatform.check(make_puppet("x", account="X_2"), make_settings(**CREDENTIALS))
    assert [problem.split()[0] for problem in problems] == ["X_2_USERNAME", "X_2_EMAIL", "X_2_PASSWORD"]


def test_check_passes_with_complete_configuration(make_settings, make_puppet):
    puppet = make_puppet("x", options={"feed": "following", "language": "de-DE", "delay_seconds": 0.5})
    assert XPlatform.check(puppet, make_settings(**CREDENTIALS)) == []


def test_check_reports_unusable_options(make_settings, make_puppet):
    puppet = make_puppet("x", options={"feed": "explore", "delay_seconds": -1, "language": ""})
    problems = XPlatform.check(puppet, make_settings(**CREDENTIALS))
    assert len(problems) == 3
    assert "'feed' is 'explore'" in problems[0]
    assert "delay_seconds" in problems[1]
    assert "language" in problems[2]


def test_unusable_option_stops_the_puppet_with_a_config_error(make_platform):
    with pytest.raises(ConfigError, match="'feed' is 'explore'"):
        make_platform(options={"feed": "explore"})


def test_defaults(make_settings, make_puppet):
    platform = XPlatform(make_puppet("x"), make_settings(**CREDENTIALS))
    assert (platform._feed, platform._language, platform._delay) == ("foryou", "en-US", 2.0)


@pytest.mark.parametrize("spelling", ["following", "Following", " FOLLOWING "])
def test_feed_option_ignores_case_and_spaces(make_platform, spelling):
    assert make_platform(options={"feed": spelling})._feed == "following"


# ---------------------------------------------------------------------------
# login
# ---------------------------------------------------------------------------
def test_first_login_uses_the_password_and_saves_the_cookies(make_platform, world):
    platform = make_platform()
    platform.login()

    assert world.calls == ["login", "save_cookies"]
    assert world.login_kwargs == {
        "auth_info_1": USERNAME,
        "auth_info_2": EMAIL,
        "password": PASSWORD,
        "totp_secret": None,
        "cookies_file": None,  # twikit would silently reuse an existing file
    }
    cookie_file = platform.session_file("cookies.json")
    assert cookie_file.name == "x_test-puppet_cookies.json"
    assert json.loads(cookie_file.read_text(encoding="utf-8")) == FRESH_COOKIES
    if os.name != "nt":
        assert stat.S_IMODE(cookie_file.stat().st_mode) == 0o600
    client = world.clients[0]
    assert (client.language, client.proxy) == ("en-US", None)
    assert client.kwargs == {"timeout": x_platform.API_TIMEOUT}


def test_saved_session_is_reused_without_a_password_login(make_platform, world):
    platform = make_platform()
    cookie_file = save_session(platform)
    platform.login()

    assert world.calls == ["load_cookies", "user_id"]
    assert world.clients[0].cookies == OLD_COOKIES
    assert json.loads(cookie_file.read_text(encoding="utf-8")) == OLD_COOKIES


def test_saved_session_works_without_a_password_in_env(make_platform, world):
    platform = make_platform(env={"X_USERNAME": USERNAME})
    save_session(platform)
    platform.login()
    assert "login" not in world.calls


def test_expired_session_falls_back_to_the_password(make_platform, world, caplog):
    platform = make_platform()
    cookie_file = save_session(platform)
    world.session_error = twikit.errors.Unauthorized('status: 401, message: "expired"')
    with caplog.at_level("WARNING"):
        platform.login()

    assert world.calls == ["load_cookies", "user_id", "login", "save_cookies"]
    assert json.loads(cookie_file.read_text(encoding="utf-8")) == FRESH_COOKIES
    assert "no longer accepts the saved session" in caplog.text


def test_damaged_cookie_file_falls_back_to_the_password(make_platform, world, caplog):
    platform = make_platform()
    cookie_file = save_session(platform, "this is not json")
    with caplog.at_level("WARNING"):
        platform.login()

    assert world.calls == ["load_cookies", "login", "save_cookies"]
    assert json.loads(cookie_file.read_text(encoding="utf-8")) == FRESH_COOKIES
    assert "cannot be read" in caplog.text


@pytest.mark.parametrize(
    "error",
    [
        httpx.ConnectError("no route"),
        twikit.errors.TooManyRequests("status: 429"),
        twikit.errors.Forbidden("status: 403"),
        twikit.errors.AccountLocked("locked"),
        KeyError("screen_name"),
    ],
)
def test_session_that_cannot_be_checked_is_kept_and_no_password_is_sent(make_platform, world, error):
    platform = make_platform()
    cookie_file = save_session(platform)
    world.session_error = error

    with pytest.raises(LoginError, match="Could not check the saved X session") as caught:
        platform.login()

    assert "login" not in world.calls
    assert json.loads(cookie_file.read_text(encoding="utf-8")) == OLD_COOKIES
    assert cookie_file.name in str(caught.value)
    assert platform._loop is None and world.loops[0].is_closed()


def test_rejected_login_raises_a_secret_free_login_error(make_platform, world):
    platform = make_platform()
    world.login_error = twikit.errors.BadRequest(
        f'status: 400, message: "wrong password {PASSWORD} for {USERNAME} / {EMAIL}"'
    )
    with pytest.raises(LoginError) as caught:
        platform.login()

    message = str(caught.value)
    assert "BadRequest" in message and "X_PASSWORD" in message
    for secret in (USERNAME, EMAIL, PASSWORD):
        assert secret not in message
    assert not platform.session_file("cookies.json").exists()
    assert platform._loop is None and world.loops[0].is_closed()
    assert world.clients[0].http.closed


def test_failed_login_keeps_an_existing_cookie_file(make_platform, world):
    platform = make_platform()
    cookie_file = save_session(platform)
    world.session_error = twikit.errors.Unauthorized("status: 401")
    world.login_error = twikit.errors.BadRequest("status: 400")
    with pytest.raises(LoginError):
        platform.login()
    assert json.loads(cookie_file.read_text(encoding="utf-8")) == OLD_COOKIES


def test_login_without_a_session_from_x_is_an_error(make_platform, world):
    world.login_cookies = {}
    platform = make_platform()
    with pytest.raises(LoginError, match="no cookies received"):
        platform.login()
    assert not platform.session_file("cookies.json").exists()


def test_missing_password_is_a_config_error(make_platform, world):
    platform = make_platform(env={"X_USERNAME": USERNAME, "X_EMAIL": EMAIL})
    with pytest.raises(ConfigError, match="X_PASSWORD"):
        platform.login()
    assert world.calls == [] and platform._loop is None


def test_login_passes_totp_secret_proxy_and_language(make_platform, world):
    env = {**CREDENTIALS, "X_TOTP_SECRET": "FAKETOTPSECRET", "X_PROXY": "http://proxy.invalid:8080"}
    make_platform(env=env, options={"language": "de-DE"}).login()

    assert world.login_kwargs["totp_secret"] == "FAKETOTPSECRET"
    assert (world.clients[0].language, world.clients[0].proxy) == ("de-DE", "http://proxy.invalid:8080")


def test_global_proxy_is_used_when_the_puppet_has_none(make_platform, world):
    make_platform(env={**CREDENTIALS, "SOAP_PROXY": "http://shared.invalid:3128"}).login()
    assert world.clients[0].proxy == "http://shared.invalid:3128"


def test_unusable_proxy_error_does_not_quote_the_proxy(make_platform, world):
    world.client_error = ValueError("Unknown scheme for proxy URL URL('bad://someone:hidden@proxy.invalid')")
    platform = make_platform(env={**CREDENTIALS, "X_PROXY": "bad://someone:hidden@proxy.invalid"})
    with pytest.raises(LoginError, match="X_PROXY") as caught:
        platform.login()
    assert "hidden" not in str(caught.value) and "proxy.invalid" not in str(caught.value)
    assert caught.value.__cause__ is None and caught.value.__suppress_context__


def test_confirmation_code_without_a_terminal_is_a_login_error(make_platform, world):
    world.login_asks_for_code = True
    platform = make_platform()
    with pytest.raises(LoginError, match="confirmation code") as caught:
        platform.login()

    assert "X_TOTP_SECRET" in str(caught.value)
    assert world.typed_code is None
    assert "input" not in vars(twikit_client_module) and "print" not in vars(twikit_client_module)
    assert not platform.session_file("cookies.json").exists()


def test_confirmation_code_can_be_typed_in_a_terminal(make_platform, world, monkeypatch):
    world.login_asks_for_code = True
    monkeypatch.setattr(x_platform, "_has_terminal", lambda: True)
    monkeypatch.setattr(builtins, "input", lambda _prompt="": "123456")
    make_platform().login()
    assert world.typed_code == "123456"


@pytest.mark.parametrize(
    ("keyboard", "screen", "expected"),
    [(True, True, True), (True, False, False), (False, True, False), (None, True, False)],
)
def test_terminal_detection_needs_keyboard_and_screen(monkeypatch, keyboard, screen, expected):
    class Stream:
        def __init__(self, is_terminal: bool) -> None:
            self.is_terminal = is_terminal

        def isatty(self) -> bool:
            return self.is_terminal

    monkeypatch.setattr(x_platform.sys, "stdin", None if keyboard is None else Stream(keyboard))
    monkeypatch.setattr(x_platform.sys, "stdout", Stream(screen))
    assert real_has_terminal() is expected


def test_keyboard_guard_replaces_twikits_prompt_only_temporarily():
    twikit_globals = RealClient.login.__globals__
    assert twikit_globals is vars(twikit_client_module)
    with x_platform._no_keyboard_prompt():
        with pytest.raises(x_platform._CodeRequested):
            twikit_builtin("input")(">>> ")
        assert twikit_builtin("print") is not builtins.print  # X's message is not printed
    assert "input" not in twikit_globals and "print" not in twikit_globals
    assert twikit_builtin("print") is builtins.print


def test_logs_never_contain_credentials_or_cookies(make_platform, world, caplog):
    env = {
        **CREDENTIALS,
        "X_TOTP_SECRET": "FAKETOTPSECRET",
        "X_PROXY": "http://someone:hidden@proxy.invalid:8080",
    }
    with caplog.at_level("DEBUG"):
        first = make_platform(env=env)
        first.login()  # password login
        first.close()
        world.session_error = twikit.errors.Unauthorized("status: 401")
        make_platform(env=env).login()  # saved session rejected, password login again
        world.session_error = None
        make_platform(env=env).login()  # saved session accepted

    assert caplog.records
    secrets = [
        USERNAME,
        EMAIL,
        PASSWORD,
        "FAKETOTPSECRET",
        "hidden",
        "proxy.invalid",
        *FRESH_COOKIES.values(),
    ]
    for secret in secrets:
        assert secret not in caplog.text


# ---------------------------------------------------------------------------
# fetch_feed
# ---------------------------------------------------------------------------
def test_fetch_feed_maps_a_tweet_to_a_post(make_platform, world):
    world.pages["foryou"] = [[tweet_payload("1001", text="Three kittens in a box #cats")]]
    platform = make_platform()
    platform.login()
    (post,) = platform.fetch_feed(10)

    assert post.platform == "x"
    assert post.post_id == "1001"
    assert post.url == "https://x.com/cat_fan/status/1001"
    assert post.author == "cat_fan"
    assert post.text == "Three kittens in a box #cats"
    assert post.media_type == "text"
    assert post.created_at == "2018-10-10T20:19:24+00:00"
    assert (post.like_count, post.comment_count, post.view_count, post.share_count) == (42, 3, 1234, 7)
    assert post.is_ad is None
    assert isinstance(post.handle, twikit.Tweet)


def test_raw_is_json_serialisable_and_complete(make_platform, world):
    world.pages["foryou"] = [[tweet_payload("1001", media=[photo(1)])]]
    platform = make_platform()
    platform.login()
    raw = platform.fetch_feed(1)[0].raw

    assert json.loads(json.dumps(raw)) == raw  # no ``default=`` needed: plain data only
    assert raw["id"] == "1001" and raw["feed"] == "foryou"
    assert raw["full_text"] == "Three kittens in a box"
    assert raw["favorite_count"] == 42 and raw["view_count"] == "1234"
    assert raw["user"]["screen_name"] == "cat_fan" and raw["user"]["followers_count"] == 5
    assert raw["media"][0]["download_url"] == "https://img.example/media/photo1.jpg"
    assert raw["quote"] is None and raw["retweeted_tweet"] is None
    assert raw["payload"]["legacy"]["full_text"] == "Three kittens in a box"  # X's own answer, untouched
    assert "client" not in json.dumps(raw).lower()


@pytest.mark.parametrize(
    ("feed", "method", "expected_id"),
    [("foryou", "get_timeline", "1"), ("following", "get_latest_timeline", "2")],
)
def test_feed_option_selects_the_timeline(make_platform, world, feed, method, expected_id):
    world.pages = {"foryou": [[tweet_payload("1")]], "following": [[tweet_payload("2")]]}
    platform = make_platform(options={"feed": feed})
    platform.login()
    posts = platform.fetch_feed(5)

    assert [post.post_id for post in posts] == [expected_id]
    assert posts[0].raw["feed"] == feed
    (other_method,) = {"get_timeline", "get_latest_timeline"} - {method}
    assert method in world.calls and other_method not in world.calls


def test_fetch_feed_respects_limit_and_order(make_platform, world):
    world.pages["foryou"] = [[tweet_payload(str(number)) for number in (5, 3, 9, 1, 7)]]
    platform = make_platform()
    platform.login()

    assert [post.post_id for post in platform.fetch_feed(3)] == ["5", "3", "9"]
    assert world.calls.count("get_timeline") == 1
    assert platform.fetch_feed(0) == []
    assert world.calls.count("get_timeline") == 1  # nothing was requested for limit 0


def test_fetch_feed_asks_for_more_until_the_limit_is_reached(make_platform, world):
    world.pages["foryou"] = [
        [tweet_payload("1"), tweet_payload("2")],
        [tweet_payload("3"), tweet_payload("4")],
        [tweet_payload("5"), tweet_payload("6")],
    ]
    platform = make_platform()
    platform.login()

    assert [post.post_id for post in platform.fetch_feed(5)] == ["1", "2", "3", "4", "5"]
    assert world.calls.count("get_timeline") == 3


def test_fetch_feed_drops_tweets_it_already_has(make_platform, world):
    world.pages["foryou"] = [
        [tweet_payload("1"), tweet_payload("2")],
        [tweet_payload("2"), tweet_payload("3")],
    ]
    platform = make_platform()
    platform.login()
    assert [post.post_id for post in platform.fetch_feed(3)] == ["1", "2", "3"]


def test_fetch_feed_stops_when_x_has_nothing_more(make_platform, world):
    world.pages["foryou"] = [[tweet_payload("1"), tweet_payload("2")]]
    platform = make_platform()
    platform.login()

    assert [post.post_id for post in platform.fetch_feed(10)] == ["1", "2"]
    assert world.calls.count("get_timeline") == 2  # the second answer was empty


def test_fetch_feed_limits_the_number_of_extra_pages(make_platform, world):
    world.pages["foryou"] = [[tweet_payload(str(number))] for number in range(1, 30)]
    platform = make_platform()
    platform.login()

    assert len(platform.fetch_feed(25)) == 1 + x_platform.MAX_EXTRA_PAGES
    assert world.calls.count("get_timeline") == 1 + x_platform.MAX_EXTRA_PAGES


@pytest.mark.parametrize(
    ("media", "expected"),
    [
        ([], "text"),
        ([photo(1)], "image"),
        ([photo(1), photo(2)], "album"),
        ([video()], "video"),
        ([video("animated_gif")], "video"),
        ([photo(1), video()], "video"),
    ],
)
def test_media_types(make_platform, world, media, expected):
    world.pages["foryou"] = [[tweet_payload("1", media=media)]]
    platform = make_platform()
    platform.login()
    assert platform.fetch_feed(1)[0].media_type == expected


def test_missing_and_odd_values_are_tolerated(make_platform, world):
    payload = tweet_payload("1", created_at="some time ago", favorite_count="1,500", reply_count=None)
    del payload["views"]
    del payload["legacy"]["retweet_count"]
    world.pages["foryou"] = [[payload]]
    platform = make_platform()
    platform.login()
    (post,) = platform.fetch_feed(1)

    assert post.created_at == "some time ago"  # not parseable: kept as X sent it
    assert (post.like_count, post.comment_count, post.view_count, post.share_count) == (
        1500,
        None,
        None,
        None,
    )


def test_repost_gets_the_complete_text_of_the_original(make_platform, world):
    original = tweet_payload("50", text="A long original text about kittens", screen_name="original_author")
    repost = tweet_payload(
        "51",
        text="RT @original_author: A long original te…",
        retweeted_status_result={"result": original},
    )
    world.pages["foryou"] = [[repost]]
    platform = make_platform()
    platform.login()
    (post,) = platform.fetch_feed(1)

    assert (post.post_id, post.author) == ("51", "cat_fan")
    assert post.text == "RT @original_author: A long original text about kittens"
    assert post.raw["retweeted_tweet"]["id"] == "50"
    assert post.raw["retweeted_tweet"]["user"]["screen_name"] == "original_author"


def test_long_tweet_and_quoted_tweet(make_platform, world):
    payload = tweet_payload("60", text="Shortened…")
    payload["note_tweet"] = {
        "note_tweet_results": {"result": {"text": "The complete long text", "entity_set": {}}}
    }
    payload["quoted_status_result"] = {"result": tweet_payload("61", text="Quoted words", media=[photo(1)])}
    world.pages["foryou"] = [[payload]]
    platform = make_platform()
    platform.login()
    (post,) = platform.fetch_feed(1)

    assert post.text == "The complete long text"
    assert post.raw["quote"]["full_text"] == "Quoted words"
    assert post.media_type == "text"  # the quoted tweet's photo is not this tweet's media


def test_fetch_feed_before_login_is_an_error(make_platform):
    with pytest.raises(PlatformError, match="not logged in"):
        make_platform().fetch_feed(5)


def test_expired_session_while_reading_the_feed_is_a_login_error(make_platform, world):
    platform = make_platform()
    platform.login()
    world.feed_error = twikit.errors.Unauthorized('status: 401, message: "secret-looking server text"')
    with pytest.raises(LoginError, match="could not read the feed") as caught:
        platform.fetch_feed(5)
    assert "secret-looking" not in str(caught.value)


@pytest.mark.parametrize(
    ("error", "hint"),
    [
        (KeyError("screen_name"), "pip install -U twikit"),
        (twikit.errors.TooManyRequests("status: 429"), "rate limit"),
        (httpx.ReadTimeout("slow"), "network problem"),
        (twikit.errors.Forbidden("status: 403"), "refused"),
    ],
)
def test_feed_problems_are_platform_errors_with_a_hint(make_platform, world, error, hint):
    platform = make_platform()
    platform.login()
    world.feed_error = error
    with pytest.raises(PlatformError, match=hint) as caught:
        platform.fetch_feed(5)
    assert not isinstance(caught.value, LoginError)
    assert type(error).__name__ in str(caught.value)


def test_adapter_refuses_to_run_inside_another_event_loop(make_platform):
    platform = make_platform()
    platform.login()

    async def notebook_cell() -> None:
        with pytest.raises(PlatformError, match="event loop"):
            platform.fetch_feed(1)

    asyncio.run(notebook_cell())


# ---------------------------------------------------------------------------
# pause between requests
# ---------------------------------------------------------------------------
def test_no_pause_with_delay_zero(make_platform, world, clock):
    world.pages["foryou"] = [[tweet_payload("1")], [tweet_payload("2")]]
    platform = make_platform()
    platform.login()
    platform.fetch_feed(2)
    assert clock.sleeps == []


def test_pause_between_requests(make_platform, world, clock):
    world.pages["foryou"] = [[tweet_payload("1")], [tweet_payload("2")]]
    platform = make_platform(options={"delay_seconds": 5})
    save_session(platform)
    platform.login()  # one request: no pause before the very first one
    assert clock.sleeps == []

    posts = platform.fetch_feed(2)  # two requests, each 5 s after the previous one
    assert clock.sleeps == [5, 5]

    clock.now += 60  # e.g. the classifier took a minute
    platform.engage(posts[0])
    assert clock.sleeps == [5, 5]

    clock.now += 2
    platform.engage(posts[1])
    assert clock.sleeps == [5, 5, 3]


# ---------------------------------------------------------------------------
# download_media
# ---------------------------------------------------------------------------
def fetch_one(platform: XPlatform, world: World, payload: dict[str, Any]) -> Post:
    world.pages["foryou"] = [[payload]]
    platform.login()
    return platform.fetch_feed(1)[0]


def test_download_media_names_files_after_the_post(make_platform, world, downloads, tmp_path):
    platform = make_platform()
    post = fetch_one(platform, world, tweet_payload("77", media=[photo(1), photo(2, ".png"), video()]))
    files = platform.download_media(post, tmp_path / "media")

    assert [path.name for path in files] == ["77_1.jpg", "77_2.png", "77_3.mp4"]
    assert all(path.read_bytes() == b"media-bytes" for path in files)
    assert [call["url"] for call in downloads] == [
        "https://img.example/media/photo1.jpg",
        "https://img.example/media/photo2.png",
        "https://video.example/high.mp4?tag=1",  # the highest bitrate, not the playlist
    ]
    assert all(call["stream"] and call["timeout"] and call["proxies"] is None for call in downloads)
    assert sorted(path.name for path in (tmp_path / "media").iterdir()) == [
        "77_1.jpg",
        "77_2.png",
        "77_3.mp4",
    ]


def test_download_media_works_from_raw_after_a_restart(make_platform, world, downloads, tmp_path):
    platform = make_platform()
    live = fetch_one(platform, world, tweet_payload("78", media=[photo(1), video("animated_gif")]))
    reloaded = stored(live)
    assert reloaded.handle is None

    files = platform.download_media(reloaded, tmp_path)
    assert [path.name for path in files] == ["78_1.jpg", "78_2.mp4"]
    assert [call["url"] for call in downloads] == [
        "https://img.example/media/photo1.jpg",
        "https://video.example/high.mp4?tag=1",
    ]


def test_download_media_of_a_text_post_is_empty(make_platform, world, downloads, tmp_path):
    platform = make_platform()
    post = fetch_one(platform, world, tweet_payload("79"))

    folder = tmp_path / "media"
    assert platform.download_media(post, folder) == []
    assert platform.download_media(stored(post), folder) == []
    assert platform.download_media(Post(platform="x", post_id="80"), folder) == []
    assert downloads == [] and not folder.exists()


def test_download_media_uses_the_puppet_proxy(make_platform, world, downloads, tmp_path):
    platform = make_platform(env={**CREDENTIALS, "X_PROXY": "http://proxy.invalid:8080"})
    post = fetch_one(platform, world, tweet_payload("81", media=[photo(1)]))
    platform.download_media(post, tmp_path)
    assert downloads[0]["proxies"] == {
        "http": "http://proxy.invalid:8080",
        "https": "http://proxy.invalid:8080",
    }


def test_download_media_needs_no_login(make_platform, world, tmp_path):
    post = stored(fetch_one(make_platform(), world, tweet_payload("82", media=[photo(1)])))
    fresh = make_platform()  # never logged in
    assert [path.name for path in fresh.download_media(post, tmp_path)] == ["82_1.jpg"]


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        (FakeDownload(status=404), "HTTP 404"),
        (requests.ConnectionError("cannot reach http://someone:hidden@proxy.invalid"), "ConnectionError"),
        (FakeDownload(content=b""), "empty"),
    ],
)
def test_failed_download_raises_and_leaves_no_file(
    make_platform, world, downloads, tmp_path, response, reason
):
    platform = make_platform()
    post = fetch_one(platform, world, tweet_payload("83", media=[photo(1)]))
    downloads.response = response

    folder = tmp_path / "media"
    with pytest.raises(MediaDownloadError, match=reason) as caught:
        platform.download_media(post, folder)
    assert "hidden" not in str(caught.value)
    assert list(folder.iterdir()) == []  # no half-written file is left behind


def test_video_without_an_mp4_file_raises(make_platform, world, tmp_path):
    clip = video()
    clip["video_info"]["variants"] = clip["video_info"]["variants"][:1]  # only the streaming playlist
    platform = make_platform()
    post = fetch_one(platform, world, tweet_payload("84", media=[clip]))
    with pytest.raises(MediaDownloadError, match="no downloadable file"):
        platform.download_media(post, tmp_path)


# ---------------------------------------------------------------------------
# engage
# ---------------------------------------------------------------------------
def test_engage_likes_the_tweet(make_platform, world):
    platform = make_platform()
    post = fetch_one(platform, world, tweet_payload("90"))
    assert platform.engage(post) == ["like"]
    assert world.liked == ["90"]


def test_engage_works_without_handle(make_platform, world):
    platform = make_platform()
    platform.login()
    assert platform.engage(Post(platform="x", post_id="91")) == ["like"]
    assert world.liked == ["91"]


def test_a_full_round_only_reads_and_likes(make_platform, world, tmp_path):
    platform = make_platform()
    post = fetch_one(platform, world, tweet_payload("92", media=[photo(1)]))
    platform.download_media(post, tmp_path)
    platform.engage(post)
    # The fake client has no method to reply, repost, follow or message at all.
    assert world.calls == ["login", "save_cookies", "get_timeline", "favorite_tweet"]


def test_like_that_x_did_not_accept_is_an_error(make_platform, world):
    platform = make_platform()
    platform.login()
    world.like_body = {"errors": [{"code": 144, "message": "No status found with that ID."}], "data": {}}
    with pytest.raises(PlatformError, match="code 144: No status found"):
        platform.engage(Post(platform="x", post_id="93"))


def test_already_liked_tweet_counts_as_liked(make_platform, world, caplog):
    platform = make_platform()
    platform.login()
    world.like_body = {"errors": [{"code": 139, "message": "already favorited"}], "data": {}}
    with caplog.at_level("INFO"):
        assert platform.engage(Post(platform="x", post_id="94")) == ["like"]
    assert "already liked" in caplog.text


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (twikit.errors.Unauthorized("status: 401"), LoginError),
        (twikit.errors.AccountLocked("locked"), LoginError),
        (twikit.errors.AccountSuspended("suspended"), LoginError),
        (twikit.errors.Forbidden("status: 403"), PlatformError),
        (twikit.errors.NotFound("status: 404"), PlatformError),
    ],
)
def test_like_errors(make_platform, world, error, expected):
    platform = make_platform()
    platform.login()
    world.like_error = error
    with pytest.raises(expected, match="could not like tweet 95") as caught:
        platform.engage(Post(platform="x", post_id="95"))
    assert type(caught.value) is expected
    assert world.liked == []


def test_engage_before_login_is_an_error(make_platform):
    with pytest.raises(PlatformError, match="not logged in"):
        make_platform().engage(Post(platform="x", post_id="96"))


# ---------------------------------------------------------------------------
# close() and the event loop
# ---------------------------------------------------------------------------
def test_one_event_loop_is_reused_for_all_requests(make_platform, world):
    world.pages["foryou"] = [[tweet_payload("1")], [tweet_payload("2")]]
    platform = make_platform()
    save_session(platform)
    platform.login()
    posts = platform.fetch_feed(2)
    platform.engage(posts[0])

    assert world.calls == ["load_cookies", "user_id", "get_timeline", "get_timeline", "favorite_tweet"]
    assert len(world.loops) == 4 and len({id(loop) for loop in world.loops}) == 1
    assert world.loops[0] is platform._loop


def test_close_closes_loop_and_connection_and_can_be_called_twice(make_platform, world):
    platform = make_platform()
    platform.login()
    loop, client = platform._loop, world.clients[0]
    assert not loop.is_closed() and not client.http.closed

    platform.close()
    assert loop.is_closed() and client.http.closed
    assert platform._loop is None and platform._client is None

    platform.close()  # second call: nothing to do, no error
    with pytest.raises(PlatformError, match="not logged in"):
        platform.fetch_feed(1)


def test_close_without_login_is_harmless(make_platform):
    make_platform().close()


def test_close_cancels_a_request_that_was_interrupted(make_platform, world):
    platform = make_platform()
    platform.login()
    loop = platform._loop
    interrupted = loop.create_task(asyncio.sleep(3600))  # stands in for a request cut off by Ctrl+C
    platform.close()
    assert interrupted.cancelled() and loop.is_closed()


def test_second_login_replaces_the_first_connection(make_platform, world):
    platform = make_platform()
    platform.login()
    first_loop = platform._loop
    platform.login()

    assert first_loop.is_closed() and world.clients[0].http.closed
    assert not platform._loop.is_closed() and len(world.clients) == 2
    assert world.calls == ["login", "save_cookies", "load_cookies", "user_id"]


def test_adapter_does_not_install_a_global_event_loop(make_platform):
    platform = make_platform()
    platform.login()
    with pytest.raises(RuntimeError):
        asyncio.get_running_loop()
    platform.close()


# ---------------------------------------------------------------------------
# The same steps with the real twikit client (network function replaced)
# ---------------------------------------------------------------------------
def test_real_client_reads_the_feed_likes_and_closes(make_platform, offline_twikit, tmp_path, downloads):
    world = offline_twikit
    world.answers["HomeTimeline"] = timeline_answer(
        {
            None: [
                tweet_entry(tweet_payload("1", media=[photo(1)])),
                tweet_entry(tweet_payload("2", text="Buy our cat food"), promoted=True),
                WHO_TO_FOLLOW,
            ],
            "after-None": [tweet_entry(tweet_payload("3"))],
        }
    )
    platform = make_platform()
    save_session(platform)
    platform.login()
    client = world.clients[0]
    assert world.calls == ["settings.json", "UserByScreenName"]  # twikit's user_id()
    assert client.get_cookies() == OLD_COOKIES

    posts = platform.fetch_feed(3)
    assert [post.post_id for post in posts] == ["1", "2", "3"]
    assert world.calls[2:] == ["HomeTimeline", "HomeTimeline"]
    assert world.requests[-1]["json"]["variables"]["cursor"] == "after-None"
    assert all(isinstance(post.handle, twikit.Tweet) for post in posts)
    # Known limitation: twikit returns advertisements, but without their "promoted" label.
    assert [post.is_ad for post in posts] == [None, None, None]

    assert [path.name for path in platform.download_media(posts[0], tmp_path / "media")] == ["1_1.jpg"]

    assert platform.engage(posts[0]) == ["like"]
    assert world.requests[-1]["endpoint"] == "FavoriteTweet"
    assert world.requests[-1]["json"]["variables"] == {"tweet_id": "1"}
    assert world.calls.count("FavoriteTweet") == 1

    world.answers["FavoriteTweet"] = {"errors": [{"code": 144, "message": "No status found with that ID."}]}
    with pytest.raises(PlatformError, match="code 144"):
        platform.engage(posts[2])

    platform.close()
    assert client.http.is_closed


def test_real_client_following_feed(make_platform, offline_twikit):
    offline_twikit.answers["HomeLatestTimeline"] = timeline_answer({None: [tweet_entry(tweet_payload("7"))]})
    platform = make_platform(options={"feed": "following"})
    save_session(platform)
    platform.login()
    assert [post.post_id for post in platform.fetch_feed(1)] == ["7"]
    assert "HomeTimeline" not in offline_twikit.calls


def test_real_client_feed_in_a_new_format_is_a_clear_error(make_platform, offline_twikit):
    payload = tweet_payload("8")
    del payload["core"]["user_results"]["result"]["legacy"]["screen_name"]  # X moved a field
    offline_twikit.answers["HomeTimeline"] = timeline_answer({None: [tweet_entry(payload)]})
    platform = make_platform()
    save_session(platform)
    platform.login()
    with pytest.raises(PlatformError, match="KeyError.*pip install -U twikit"):
        platform.fetch_feed(1)


@pytest.mark.skipif(
    not twikit.__version__.startswith("2.3."), reason="scripted for the login steps of twikit 2.3"
)
@pytest.mark.parametrize("asks_for_code", [False, True])
def test_real_client_password_login(make_platform, offline_twikit, capsys, asks_for_code):
    world = offline_twikit

    def login_step(client, request: dict[str, Any]) -> dict[str, Any]:
        steps = [step.get("subtask_id") for step in request["json"].get("subtask_inputs") or []]
        if "LoginEnterPassword" in steps and asks_for_code:
            hint = {"header": {"secondary_text": {"text": "Check the mailbox of pu***@example.org"}}}
            return {"flow_token": "t", "subtasks": [{"subtask_id": "LoginAcid", "enter_text": hint}]}
        if "AccountDuplicationCheck" in steps:
            client.http.cookies.set("auth_token", FRESH_COOKIES["auth_token"])
            return {"flow_token": "t", "subtasks": []}
        return {"flow_token": "t", "subtasks": [{"subtask_id": "NextStep"}]}

    world.answers.update(
        {
            "activate.json": {"guest_token": "fake-guest-token"},
            "task.json": login_step,
            "sso_init.json": {},
            "js_inst": "function check() {return 1;}",
        }
    )
    platform = make_platform()
    cookie_file = platform.session_file("cookies.json")

    if asks_for_code:
        with pytest.raises(LoginError, match="confirmation code"):
            platform.login()
        assert not cookie_file.exists()
        assert "mailbox" not in capsys.readouterr().out  # X's hint about the address is not printed
        return

    platform.login()
    typed = [
        step["enter_password"]["password"]
        for request in world.requests
        for step in (request.get("json") or {}).get("subtask_inputs") or []
        if "enter_password" in step
    ]
    assert typed == [PASSWORD]
    assert json.loads(cookie_file.read_text(encoding="utf-8")) == {"auth_token": FRESH_COOKIES["auth_token"]}

    again = make_platform()  # a second run: the saved cookies are loaded by the real client
    again.login()
    assert world.clients[-1].get_cookies() == {"auth_token": FRESH_COOKIES["auth_token"]}
    assert world.calls[-2:] == ["settings.json", "UserByScreenName"]


# ---------------------------------------------------------------------------
# small conversion helpers
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (7, 7),
        ("1234", 1234),
        ("1,234", 1234),
        (" 5 ", 5),
        (3.0, 3),
        (None, None),
        ("", None),
        ("many", None),
        (True, None),
    ],
)
def test_to_int(value, expected):
    assert to_int(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("Wed Oct 10 20:19:24 +0000 2018", "2018-10-10T20:19:24+00:00"),
        ("not a date", "not a date"),
        ("", None),
        (None, None),
    ],
)
def test_to_iso(value, expected):
    assert to_iso(value) == expected


def test_best_mp4_ignores_playlists_and_missing_bitrates():
    variants = video()["video_info"]["variants"]
    assert best_mp4(variants)["url"] == "https://video.example/high.mp4?tag=1"
    assert best_mp4([{"content_type": "video/mp4", "url": "https://video.example/gif.mp4"}])["url"].endswith(
        "gif.mp4"
    )
    assert best_mp4(variants[:1]) is None and best_mp4([]) is None
