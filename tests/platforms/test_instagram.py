"""Tests for the Instagram adapter.

The ``instagrapi`` client and ``requests`` are replaced by fakes: no test
reaches the network, uses a real account or waits. All names, passwords,
addresses and post ids are made up.
"""

from __future__ import annotations

import inspect
import json
import logging
import os
import stat
from datetime import datetime
from pathlib import Path
from typing import Any

import instagrapi
import pytest
import requests
from instagrapi import exceptions as ig_errors
from instagrapi.types import Media

from soap.config import ConfigError
from soap.models import MEDIA_ALBUM, MEDIA_IMAGE, MEDIA_VIDEO, Post
from soap.platforms import get_platform_class
from soap.platforms.base import LoginError, MediaDownloadError, PlatformError
from soap.platforms.instagram import InstagramPlatform, mapping, session
from soap.platforms.instagram.platform import DEFAULT_DELAY_RANGE, read_options

USERNAME = "puppet_account"
PASSWORD = "secret-from-env"
PROXY = "http://proxyuser:proxy-secret@proxy.invalid:8080"
SECRETS = (PASSWORD, PROXY, "proxy-secret", "proxyuser:proxy-secret")

AUTHOR_PK = 4242
LIBRARY_USER_AGENT = "library default user agent"


# ---------------------------------------------------------------------------
# Safety net: no network, no waiting
# ---------------------------------------------------------------------------
class NetworkUsed(BaseException):
    """Not an ``Exception`` on purpose: the adapter must not be able to swallow it."""


class SleepUsed(BaseException):
    """Raised when anything tries to wait."""


@pytest.fixture(autouse=True)
def no_network_no_sleep(monkeypatch) -> None:
    def refuse_network(*args, **kwargs):
        raise NetworkUsed("a test tried to reach the network")

    def refuse_sleep(seconds):
        raise SleepUsed(f"a test tried to sleep for {seconds} s")

    monkeypatch.setattr(requests.Session, "request", refuse_network)
    monkeypatch.setattr("socket.socket.connect", refuse_network)
    monkeypatch.setattr("time.sleep", refuse_sleep)


# ---------------------------------------------------------------------------
# Made-up Instagram data
# ---------------------------------------------------------------------------
def pk_number(n: int) -> int:
    """A 19-digit post id, like Instagram's."""
    return 3_500_000_000_000_000_000 + n


def image_versions(name: str) -> dict[str, Any]:
    return {
        "candidates": [
            {"url": f"https://cdn.example.invalid/{name}_small.jpg", "width": 320, "height": 320},
            {"url": f"https://cdn.example.invalid/{name}_large.jpg", "width": 1080, "height": 1080},
        ]
    }


def video_versions(name: str) -> list[dict[str, Any]]:
    return [
        {"url": f"https://cdn.example.invalid/{name}_low.mp4", "width": 360, "height": 640, "type": 102},
        {"url": f"https://cdn.example.invalid/{name}_high.mp4", "width": 720, "height": 1280, "type": 101},
    ]


def base_item(n: int, media_type: int, product_type: str, **extra: Any) -> dict[str, Any]:
    pk = pk_number(n)
    item = {
        "pk": pk,
        "id": f"{pk}_{AUTHOR_PK}",
        "code": f"Code{n}",
        "taken_at": 1_750_000_000 + n,
        "media_type": media_type,
        "product_type": product_type,
        "user": {"pk": AUTHOR_PK, "username": f"creator_{n}", "full_name": "Made Up", "is_private": False},
        "caption": {"text": f"caption number {n}"},
        "like_count": 100 + n,
        "comment_count": 10 + n,
        "reshare_count": n,
        "image_versions2": image_versions(f"post{n}"),
        # Fields instagrapi's Media model does not keep:
        "gen_ai_detection_method": {"detection_method": "self_disclosure"},
        "has_high_risk_gen_ai_inform_treatment": False,
        "save_count": 5,
    }
    item.update(extra)
    return item


def reel_item(n: int, **extra: Any) -> dict[str, Any]:
    fields = {"video_versions": video_versions(f"post{n}"), "play_count": 5000 + n, **extra}
    return base_item(n, 2, fields.pop("product_type", "clips"), **fields)


def photo_item(n: int, **extra: Any) -> dict[str, Any]:
    return base_item(n, 1, "feed", **extra)


def album_item(n: int) -> dict[str, Any]:
    children = [
        {"pk": pk_number(900 + n), "id": "child-a", "media_type": 1, "image_versions2": image_versions("a")},
        {
            "pk": pk_number(901 + n),
            "id": "child-b",
            "media_type": 2,
            "image_versions2": image_versions("b"),
            "video_versions": video_versions("b"),
        },
        {"pk": pk_number(902 + n), "id": "child-c", "media_type": 1, "image_versions2": image_versions("c")},
    ]
    item = base_item(n, 8, "carousel_container", carousel_media=children)
    del item["image_versions2"]
    return item


def reels_page(items: list[dict[str, Any]], next_cursor: str | None = None) -> dict[str, Any]:
    paging = {"more_available": bool(next_cursor), "max_id": next_cursor or ""}
    return {"items": [{"media": item} for item in items], "paging_info": paging, "status": "ok"}


def explore_page(items: list[dict[str, Any]]) -> dict[str, Any]:
    """A nested Explore answer. Only the grid posts count - not users, albums' pictures or comments."""
    return {
        "sectional_items": [
            {"layout_content": {"medias": [{"media": item} for item in items[:2]]}},
            {"layout_content": {"fill_items": [{"media": item} for item in items[2:]]}},
        ],
        "ranked_user": {"pk": 12345678901},
        "preview_comment": {"pk": 17900000000000001},
        "status": "ok",
    }


def as_stored(post: Post) -> Post:
    """The post as the database hands it back after a restart: no ``handle``."""
    return Post(
        platform=post.platform,
        post_id=post.post_id,
        url=post.url,
        author=post.author,
        media_type=post.media_type,
        raw=json.loads(json.dumps(post.raw)),
    )


# ---------------------------------------------------------------------------
# Fake instagrapi
# ---------------------------------------------------------------------------
class FakeHttp:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class FakeInstagram:
    """What "Instagram" knows and does in a test, shared by every client the adapter creates."""

    def __init__(self) -> None:
        self.clients: list[FakeClient] = []
        self.calls: list[tuple[Any, ...]] = []
        self.valid_passwords = {PASSWORD}
        self.session_accepted = True
        self.failures: dict[str, list[BaseException]] = {}
        self.reels_pages: list[dict[str, Any]] = []
        self.explore: dict[str, Any] = {}
        self.media: dict[str, dict[str, Any]] = {}
        self.demand_password_change = False

    def new_client(self, proxy: str | None, delay_range: Any) -> FakeClient:
        client = FakeClient(self, proxy, delay_range)
        self.clients.append(client)
        return client

    def fail(self, method: str, *errors: BaseException) -> None:
        self.failures.setdefault(method, []).extend(errors)

    def maybe_fail(self, method: str) -> None:
        if self.failures.get(method):
            raise self.failures[method].pop(0)

    def names(self) -> list[str]:
        return [call[0] for call in self.calls]

    def count(self, name: str) -> int:
        return self.names().count(name)

    def requests_to(self, endpoint: str) -> list[tuple[Any, ...]]:
        return [call for call in self.calls if call[0] == "private_request" and call[1] == endpoint]


class FakeClient:
    """Stands in for ``instagrapi.Client``: same methods, no network."""

    def __init__(self, world: FakeInstagram, proxy: str | None, delay_range: Any) -> None:
        self.world = world
        self.proxy = proxy
        self.delay_range = delay_range
        self.user_agent = LIBRARY_USER_AGENT
        self.uuids = {
            "phone_id": f"phone-{len(world.clients) + 1}",
            "uuid": f"device-{len(world.clients) + 1}",
        }
        self.loaded_from: Path | None = None
        self.logged_in = False
        self.change_password_handler = None
        self.challenge_code_handler = None
        self.private, self.public, self.graphql = FakeHttp(), FakeHttp(), FakeHttp()

    # -- settings ---------------------------------------------------------
    def set_user_agent(self, user_agent: str = "") -> bool:
        self.user_agent = user_agent
        return True

    def set_uuids(self, uuids: dict[str, Any]) -> bool:
        self.world.calls.append(("set_uuids", dict(uuids)))
        self.uuids = dict(uuids)
        return True

    def get_settings(self) -> dict[str, Any]:
        return {"uuids": dict(self.uuids), "user_agent": self.user_agent, "cookies": {"sessionid": "fake"}}

    def load_settings(self, path: Path) -> dict[str, Any]:
        self.world.calls.append(("load_settings", Path(path)))
        with open(path, encoding="utf-8") as handle:
            settings = json.load(handle)
        self.uuids = settings["uuids"]
        self.user_agent = LIBRARY_USER_AGENT  # the real library forgets a custom user agent here
        self.loaded_from = Path(path)
        return settings

    def dump_settings(self, path: Path) -> bool:
        self.world.calls.append(("dump_settings", Path(path)))
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(self.get_settings(), handle)
        return True

    # -- login --------------------------------------------------------------
    def login(self, username: str, password: str) -> bool:
        self.world.calls.append(("login", username, password, self.user_agent))
        self.world.maybe_fail("login")
        if self.world.demand_password_change:
            # Instagram wants a new password: instagrapi asks the handler for one, sets it,
            # and then repeats the original request - which still carries the old password.
            self.world.demand_password_change = False
            self.world.valid_passwords = {self.change_password_handler(username)}
            raise ig_errors.ChallengeRequired("challenge_required")
        if password not in self.world.valid_passwords:
            raise ig_errors.BadPassword("The password you entered is incorrect.")
        self.logged_in = True
        return True

    def get_timeline_feed(self) -> dict[str, Any]:
        self.world.calls.append(("get_timeline_feed",))
        self.world.maybe_fail("get_timeline_feed")
        if self.loaded_from is not None and not self.world.session_accepted:
            raise ig_errors.LoginRequired("login_required")
        return {"feed_items": []}

    # -- content --------------------------------------------------------------
    def private_request(self, endpoint: str, data: Any = None, params: Any = None) -> dict[str, Any]:
        self.world.calls.append(("private_request", endpoint, data, params))
        self.world.maybe_fail("private_request")
        assert self.logged_in, "request without login"
        if endpoint == "clips/discover/":
            return self.world.reels_pages.pop(0) if self.world.reels_pages else {"items": [], "status": "ok"}
        if endpoint.startswith("media/") and endpoint.endswith("/info/"):
            pk = endpoint.split("/")[1]
            if pk not in self.world.media:
                raise ig_errors.ClientNotFoundError("Media not found")
            return {"items": [self.world.media[pk]], "status": "ok"}
        raise AssertionError(f"unexpected endpoint {endpoint}")

    def explore_page(self) -> dict[str, Any]:
        self.world.calls.append(("explore_page",))
        self.world.maybe_fail("explore_page")
        return self.world.explore

    # -- actions --------------------------------------------------------------
    def media_like(self, media_id: str) -> bool:
        self.world.calls.append(("media_like", media_id))
        self.world.maybe_fail("media_like")
        return True

    def media_save(self, media_id: str) -> bool:
        self.world.calls.append(("media_save", media_id))
        self.world.maybe_fail("media_save")
        return True

    def media_id(self, media_pk: str) -> str:
        self.world.calls.append(("media_id", media_pk))
        return f"{media_pk}_{AUTHOR_PK}"


@pytest.fixture
def instagram(monkeypatch) -> FakeInstagram:
    world = FakeInstagram()
    monkeypatch.setattr(session, "create_client", world.new_client)
    return world


@pytest.fixture
def build(make_settings, make_puppet):
    """Factory: ``build(feed="explore")`` -> an InstagramPlatform for a made-up account."""

    def _build(env: dict[str, str] | None = None, name: str = "test-puppet", **options: Any):
        values = {"INSTAGRAM_USERNAME": USERNAME, "INSTAGRAM_PASSWORD": PASSWORD}
        values.update(env or {})
        options.setdefault("delay_range", [0, 0])
        return InstagramPlatform(
            make_puppet("instagram", name=name, options=options), make_settings(**values)
        )

    return _build


def logged_in(platform: InstagramPlatform) -> InstagramPlatform:
    platform.login()
    return platform


def file_mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


posix_only = pytest.mark.skipif(os.name != "posix", reason="Unix file permissions")


# ---------------------------------------------------------------------------
# Fake media server
# ---------------------------------------------------------------------------
class FakeResponse:
    def __init__(self, body: bytes = b"", status: int = 200, content_type: str | None = None) -> None:
        self.body = body
        self.status_code = status
        self.headers: dict[str, str] = {"Content-Length": str(len(body))}
        if content_type:
            self.headers["Content-Type"] = content_type
        self.closed = False

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Client Error", response=self)

    def iter_content(self, chunk_size: int = 1):
        for start in range(0, len(self.body), 4):
            yield self.body[start : start + 4]

    def close(self) -> None:
        self.closed = True


class FakeCdn:
    """Replaces ``requests.get``. Unknown or ``expired`` links answer 403, like stale Instagram links."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.expired: set[str] = set()
        self.content_types: dict[str, str] = {}
        self.lie_about_size = False

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        self.requests.append((url, kwargs))
        if url in self.expired:
            return FakeResponse(status=403)
        response = FakeResponse(f"bytes of {url}".encode(), content_type=self.content_types.get(url))
        if self.lie_about_size:
            response.headers["Content-Length"] = str(len(response.body) + 10)
        return response

    def urls(self) -> list[str]:
        return [url for url, _ in self.requests]


@pytest.fixture
def cdn(monkeypatch) -> FakeCdn:
    fake = FakeCdn()
    monkeypatch.setattr(requests, "get", fake.get)
    return fake


@pytest.fixture
def media_dir(tmp_path) -> Path:
    """An empty folder for downloads (the adapter creates it when needed)."""
    return tmp_path / "downloads"


def files_in(folder: Path) -> list[str]:
    return sorted(path.name for path in folder.iterdir()) if folder.exists() else []


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
def test_registered_under_its_name():
    assert get_platform_class("instagram") is InstagramPlatform
    assert InstagramPlatform.name == "instagram"
    assert InstagramPlatform.required_credentials == ("USERNAME", "PASSWORD")
    assert InstagramPlatform.required_packages == ("instagrapi",)


def test_check_reports_missing_credentials(make_settings, make_puppet):
    problems = InstagramPlatform.check(make_puppet("instagram"), make_settings())
    assert any("INSTAGRAM_USERNAME" in problem for problem in problems)
    assert any("INSTAGRAM_PASSWORD" in problem for problem in problems)


def test_check_uses_the_account_prefix(make_settings, make_puppet):
    puppet = make_puppet("instagram", account="INSTAGRAM_2")
    problems = InstagramPlatform.check(puppet, make_settings(INSTAGRAM_2_USERNAME=USERNAME))
    assert problems == ["INSTAGRAM_2_PASSWORD is missing in .env"]


def test_check_passes_with_complete_configuration(make_settings, make_puppet):
    settings = make_settings(INSTAGRAM_USERNAME=USERNAME, INSTAGRAM_PASSWORD=PASSWORD)
    assert InstagramPlatform.check(make_puppet("instagram"), settings) == []


def test_check_reports_wrong_options(make_settings, make_puppet):
    settings = make_settings(INSTAGRAM_USERNAME=USERNAME, INSTAGRAM_PASSWORD=PASSWORD)
    problems = InstagramPlatform.check(make_puppet("instagram", options={"actions": ["comment"]}), settings)
    assert len(problems) == 1 and "comment" in problems[0]


def test_default_options(make_puppet):
    options = read_options(make_puppet("instagram"))
    assert options.feed == "reels"
    assert options.actions == ("like", "save")
    assert options.delay_range == DEFAULT_DELAY_RANGE == (10.0, 20.0)
    assert options.user_agent == session.DEFAULT_USER_AGENT
    assert options.user_agent.startswith("Instagram ") and "Android" in options.user_agent


def test_options_left_empty_in_yaml_fall_back_to_the_defaults(make_puppet):
    empty = {"feed": None, "actions": None, "delay_range": None, "user_agent": None}
    assert read_options(make_puppet("instagram", options=empty)) == read_options(make_puppet("instagram"))


def test_custom_options(make_puppet):
    options = read_options(
        make_puppet(
            "instagram",
            options={
                "feed": "Explore",
                "actions": ["save", "save"],
                "delay_range": [1, 2.5],
                "user_agent": "Instagram 1.0 Android (made up)",
                "classify_without_media": True,  # an option of the pipeline, not ours: ignored
            },
        )
    )
    assert options.feed == "explore"
    assert options.actions == ("save",)
    assert options.delay_range == (1.0, 2.5)
    assert options.user_agent == "Instagram 1.0 Android (made up)"


@pytest.mark.parametrize(
    "options",
    [
        {"feed": "timeline"},
        {"actions": ["like", "comment"]},
        {"actions": ["follow"]},
        {"actions": "like"},
        {"delay_range": [20, 10]},
        {"delay_range": [-1, 5]},
        {"delay_range": [5]},
        {"delay_range": "10-20"},
        {"delay_range": [1, float("inf")]},
        {"user_agent": "  "},
    ],
)
def test_wrong_options_are_rejected(build, options):
    with pytest.raises(ConfigError) as error:
        build(**options)
    assert "test-puppet" in str(error.value)


# ---------------------------------------------------------------------------
# Login and session cache
# ---------------------------------------------------------------------------
def test_first_login_uses_password_and_saves_a_private_session_file(build, instagram):
    platform = build()
    session_path = platform.session_file("session.json")
    assert not session_path.exists()

    platform.login()

    assert instagram.names() == ["login", "dump_settings"]
    assert instagram.calls[0] == ("login", USERNAME, PASSWORD, session.DEFAULT_USER_AGENT)
    assert tuple(instagram.clients[0].delay_range) == (0.0, 0.0)
    assert instagram.clients[0].proxy is None
    assert session_path.name == "instagram_test-puppet_session.json"
    assert json.loads(session_path.read_text())["uuids"] == instagram.clients[0].uuids
    if os.name == "posix":
        assert file_mode(session_path) == 0o600


def test_every_puppet_has_its_own_session_file(build, instagram):
    first, second = build(name="puppet-a"), build(name="puppet-b")
    logged_in(first)
    logged_in(second)
    assert first.session_file("session.json") != second.session_file("session.json")
    assert first.session_file("session.json").exists() and second.session_file("session.json").exists()


def test_second_login_reuses_the_saved_session(build, instagram):
    logged_in(build()).close()
    instagram.calls.clear()

    platform = logged_in(build(user_agent="Instagram 1.0 Android (made up)"))

    session_path = platform.session_file("session.json")
    assert instagram.names() == ["load_settings", "login", "get_timeline_feed", "dump_settings"]
    assert instagram.calls[0] == ("load_settings", session_path)
    assert len(instagram.clients) == 2  # one per run, no extra client for a second attempt
    # Same phone as before, and the configured user agent survives loading the session.
    assert instagram.clients[1].uuids == instagram.clients[0].uuids
    assert instagram.calls[1] == ("login", USERNAME, PASSWORD, "Instagram 1.0 Android (made up)")


def test_expired_session_falls_back_to_a_fresh_login_on_the_same_device(build, instagram):
    logged_in(build()).close()
    old_device = dict(instagram.clients[0].uuids)
    instagram.calls.clear()
    instagram.session_accepted = False

    platform = logged_in(build())

    assert instagram.names() == [
        "load_settings",
        "login",
        "get_timeline_feed",  # Instagram says: login required
        "set_uuids",
        "login",
        "dump_settings",
    ]
    assert instagram.calls[3] == ("set_uuids", old_device)
    assert instagram.clients[-1].loaded_from is None
    assert json.loads(platform.session_file("session.json").read_text())["uuids"] == old_device


def test_unreadable_session_file_falls_back_to_a_fresh_login(build, instagram):
    platform = build()
    platform.session_file("session.json").write_text("this is not JSON", encoding="utf-8")

    platform.login()

    assert instagram.names() == ["load_settings", "login", "dump_settings"]
    assert "uuids" in json.loads(platform.session_file("session.json").read_text())


def test_wrong_password_raises_login_error_without_secrets(build, instagram, caplog):
    caplog.set_level(logging.DEBUG)
    instagram.valid_passwords = {"another-password"}
    platform = build(env={"INSTAGRAM_PROXY": PROXY})

    with pytest.raises(LoginError) as error:
        platform.login()

    message = str(error.value)
    assert "test-puppet" in message and "rejected the username or password" in message
    for secret in SECRETS:
        assert secret not in message
        assert secret not in caplog.text
    assert not platform.session_file("session.json").exists()
    with pytest.raises(PlatformError, match="not logged in"):
        platform.fetch_feed(3)


def test_unknown_login_failure_is_reported_by_type_only(build, instagram, caplog):
    caplog.set_level(logging.DEBUG)
    instagram.fail("login", ig_errors.ClientError(f"server said no to {PASSWORD} via {PROXY}"))
    platform = build(env={"INSTAGRAM_PROXY": PROXY})

    with pytest.raises(LoginError) as error:
        platform.login()

    assert "ClientError" in str(error.value)
    for secret in SECRETS:
        assert secret not in str(error.value)
        assert secret not in caplog.text


def test_proxy_is_passed_to_the_client_but_never_logged(build, instagram, caplog):
    caplog.set_level(logging.DEBUG)
    logged_in(build(env={"INSTAGRAM_PROXY": PROXY}))
    assert instagram.clients[0].proxy == PROXY
    assert "proxy" in caplog.text.lower()
    for secret in SECRETS:
        assert secret not in caplog.text


def test_global_proxy_is_used_when_the_puppet_has_none(build, instagram):
    logged_in(build(env={"SOAP_PROXY": PROXY}))
    assert instagram.clients[0].proxy == PROXY


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (ig_errors.ChallengeRequired("challenge_required"), "identity check"),
        (ig_errors.TwoFactorRequired("two factor"), "Two-factor"),
        (ig_errors.PleaseWaitFewMinutes("wait"), "wait"),
        (ig_errors.ClientConnectionError("ProxyError"), "could not be reached"),
        (requests.ConnectionError("no route"), "could not be reached"),
    ],
)
def test_no_second_login_attempt_when_instagram_holds_the_account_back(build, instagram, error, expected):
    logged_in(build()).close()
    instagram.calls.clear()
    instagram.fail("login", error)
    platform = build()

    with pytest.raises(LoginError, match=expected):
        platform.login()

    assert instagram.count("login") == 1  # no fresh login on top of the refused one
    assert platform.session_file("session.json").exists()  # the session is kept for the next try


def test_verification_code_is_not_asked_for_without_a_terminal(build, instagram):
    platform = logged_in(build())
    handler = instagram.clients[0].challenge_code_handler
    with pytest.raises(ig_errors.ChallengeRequired):
        handler(USERNAME, None)
    assert session.account_problem(ig_errors.ChallengeRequired("x")) is not None
    assert platform is not None


def test_verification_code_can_be_typed_in_at_a_terminal(build, instagram, monkeypatch):
    logged_in(build())
    prompts: list[str] = []
    monkeypatch.setattr("sys.stdin", type("Terminal", (), {"isatty": lambda self: True})())
    monkeypatch.setattr("builtins.input", lambda prompt: prompts.append(prompt) or " 123456 ")

    assert instagram.clients[0].challenge_code_handler(USERNAME, None) == "123456"
    assert "test-puppet" in prompts[0] and USERNAME not in prompts[0]


def test_close_saves_the_session_and_keeps_the_puppet_logged_in_at_instagram(build, instagram):
    platform = logged_in(build())
    instagram.calls.clear()

    platform.close()
    platform.close()  # harmless when repeated

    assert instagram.names() == ["dump_settings"]  # saved once, no logout request
    assert instagram.clients[0].private.closed
    with pytest.raises(PlatformError, match="not logged in"):
        platform.fetch_feed(1)


def test_calls_before_login_are_refused(build, instagram):
    platform = build()
    post = mapping.post_from_item(reel_item(1))
    with pytest.raises(PlatformError, match="not logged in"):
        platform.fetch_feed(5)
    with pytest.raises(PlatformError, match="not logged in"):
        platform.engage(post)
    assert instagram.calls == []


# ---------------------------------------------------------------------------
# Forced password change
# ---------------------------------------------------------------------------
def test_password_change_is_stored_in_a_private_file_and_never_logged(build, instagram, project, caplog):
    caplog.set_level(logging.DEBUG)
    instagram.demand_password_change = True
    platform = build()

    platform.login()

    (new_password,) = instagram.valid_passwords
    password_file = platform.session_file("new_password.txt")
    assert password_file.name == "instagram_test-puppet_new_password.txt"
    assert password_file.read_text(encoding="utf-8").strip() == new_password
    assert new_password != PASSWORD and len(new_password) >= 16
    if os.name == "posix":
        assert file_mode(password_file) == 0o600
    # The first login failed with the old password, the retry used the new one.
    logins = [call for call in instagram.calls if call[0] == "login"]
    assert [call[2] for call in logins] == [PASSWORD, new_password]
    # The user is told what happened and where the password is - but not the password.
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "password change" in warnings[0].getMessage() and str(password_file) in warnings[0].getMessage()
    assert new_password not in caplog.text and PASSWORD not in caplog.text
    assert not (project / ".env").exists()  # .env is never written


def test_password_file_is_used_instead_of_the_env_password(build, instagram):
    platform = build()
    platform.session_file("new_password.txt").write_text("password-from-file\n", encoding="utf-8")
    instagram.valid_passwords = {"password-from-file"}

    platform.login()

    assert instagram.calls[0][:3] == ("login", USERNAME, "password-from-file")


def test_login_error_points_to_the_password_file_when_it_was_used(build, instagram):
    platform = build()
    password_file = platform.session_file("new_password.txt")
    password_file.write_text("outdated-password", encoding="utf-8")

    with pytest.raises(LoginError) as error:
        platform.login()

    assert str(password_file) in str(error.value)
    assert "outdated-password" not in str(error.value)


@posix_only
def test_second_password_change_keeps_the_previous_password(build, instagram):
    platform = build()
    instagram.demand_password_change = True
    platform.login()
    (first_new,) = instagram.valid_passwords

    instagram.demand_password_change = True
    platform.login()  # e.g. a re-login later in the run

    (second_new,) = instagram.valid_passwords
    assert second_new != first_new
    assert platform.session_file("new_password.txt").read_text().strip() == second_new
    previous = platform.session_file("previous_password.txt")
    assert previous.read_text().strip() == first_new
    assert file_mode(previous) == 0o600


def test_generated_passwords_are_strong_and_different():
    passwords = {session.generate_password() for _ in range(50)}
    assert len(passwords) == 50
    for password in passwords:
        assert len(password) == 20
        assert any(c.islower() for c in password) and any(c.isupper() for c in password)
        assert any(c.isdigit() for c in password) and any(not c.isalnum() for c in password)
        assert not any(c.isspace() or c in "#'\"$\\=" for c in password)  # safe inside a .env file


# ---------------------------------------------------------------------------
# Feed: Reels
# ---------------------------------------------------------------------------
def test_reels_feed_is_mapped_to_posts(build, instagram):
    instagram.reels_pages = [reels_page([reel_item(1), reel_item(2), reel_item(3)])]
    platform = logged_in(build())
    instagram.calls.clear()

    posts = platform.fetch_feed(3)

    # Exactly the request the Instagram app sends for the Reels tab, and only one of them.
    assert instagram.calls == [("private_request", "clips/discover/", " ", {})]
    assert [post.post_id for post in posts] == [str(pk_number(n)) for n in (1, 2, 3)]
    post = posts[0]
    assert post.platform == "instagram"
    assert post.url == "https://www.instagram.com/reel/Code1/"
    assert post.author == "creator_1"
    assert post.text == "caption number 1"
    assert post.media_type == MEDIA_VIDEO
    assert post.created_at == "2025-06-15T15:06:41+00:00"
    assert datetime.fromisoformat(post.created_at).timestamp() == 1_750_000_001
    assert (post.like_count, post.comment_count, post.view_count, post.share_count) == (101, 11, 5001, 1)
    assert post.is_ad is None  # no ad marker means unknown, not certainly organic
    assert isinstance(post.handle, Media) and str(post.handle.pk) == post.post_id


def test_raw_keeps_the_complete_item_and_is_json_serialisable(build, instagram):
    item = reel_item(1, odd_value=datetime(2025, 1, 2, 3, 4, 5), nested={"when": datetime(2025, 1, 1)})
    instagram.reels_pages = [reels_page([item])]

    (post,) = logged_in(build()).fetch_feed(1)

    stored = json.loads(json.dumps(post.raw))  # must not raise
    assert stored == post.raw
    assert post.raw["gen_ai_detection_method"] == {"detection_method": "self_disclosure"}  # not in Media
    assert post.raw["save_count"] == 5
    assert post.raw["video_versions"] == item["video_versions"]
    assert isinstance(post.raw["odd_value"], str) and isinstance(post.raw["nested"]["when"], str)
    assert not hasattr(post.handle, "gen_ai_detection_method")


def test_reels_limit_order_and_duplicates(build, instagram):
    items = [reel_item(1), reel_item(2), reel_item(1), reel_item(3), reel_item(4)]
    instagram.reels_pages = [reels_page(items)]

    posts = logged_in(build()).fetch_feed(3)

    assert [post.post_id for post in posts] == [str(pk_number(n)) for n in (1, 2, 3)]


def test_reels_feed_scrolls_on_until_the_limit_is_reached(build, instagram):
    instagram.reels_pages = [
        reels_page([reel_item(1), reel_item(2)], next_cursor="cursor-2"),
        reels_page([reel_item(2), reel_item(3)], next_cursor="cursor-3"),
        reels_page([reel_item(4), reel_item(5)], next_cursor="cursor-4"),
    ]
    platform = logged_in(build())

    posts = platform.fetch_feed(4)

    assert [post.post_id for post in posts] == [str(pk_number(n)) for n in (1, 2, 3, 4)]
    assert [call[3] for call in instagram.requests_to("clips/discover/")] == [
        {},
        {"max_id": "cursor-2"},
        {"max_id": "cursor-3"},
    ]


def test_reels_feed_stops_when_instagram_has_no_more(build, instagram):
    instagram.reels_pages = [reels_page([reel_item(1)]), reels_page([reel_item(9)])]
    posts = logged_in(build()).fetch_feed(10)
    assert [post.post_id for post in posts] == [str(pk_number(1))]
    assert len(instagram.requests_to("clips/discover/")) == 1


def test_reels_feed_never_scrolls_forever(build, instagram):
    instagram.reels_pages = [reels_page([reel_item(n)], next_cursor=f"cursor-{n}") for n in range(1, 50)]
    posts = logged_in(build()).fetch_feed(40)
    assert len(posts) == len(instagram.requests_to("clips/discover/")) == 5


def test_reels_with_ads_and_entries_without_media(build, instagram):
    page = {
        "items_with_ads": [
            {"media": reel_item(1)},
            {"netego": {"pk": 1}},  # not a post
            {"media": reel_item(2, ad_id="238400000000", injected={"label": "Sponsored"})},
        ]
    }
    instagram.reels_pages = [page]

    posts = logged_in(build()).fetch_feed(5)

    assert [post.is_ad for post in posts] == [None, True]


def test_empty_reels_feed_gives_an_empty_list(build, instagram, caplog):
    assert logged_in(build()).fetch_feed(5) == []
    assert "no reels" in caplog.text


def test_limit_zero_asks_instagram_nothing(build, instagram):
    platform = logged_in(build())
    instagram.calls.clear()
    assert platform.fetch_feed(0) == []
    assert instagram.calls == []


def test_expired_session_during_fetch_is_renewed_once(build, instagram, caplog):
    instagram.reels_pages = [reels_page([reel_item(1)])]
    platform = logged_in(build())
    instagram.calls.clear()
    instagram.fail("private_request", ig_errors.LoginRequired("login_required"))

    posts = platform.fetch_feed(1)

    assert [post.post_id for post in posts] == [str(pk_number(1))]
    assert instagram.names() == [
        "private_request",  # refused: login required
        "load_settings",
        "login",
        "get_timeline_feed",
        "dump_settings",
        "private_request",  # the retry
    ]
    assert "logging in again" in caplog.text


def test_session_that_expires_again_right_away_stops_the_puppet(build, instagram):
    platform = logged_in(build())
    instagram.fail("private_request", ig_errors.LoginRequired("a"), ig_errors.LoginRequired("b"))
    with pytest.raises(LoginError):
        platform.fetch_feed(1)
    assert instagram.count("private_request") == 2  # one retry, not more


def test_repeated_session_loss_stops_the_puppet_instead_of_logging_in_forever(build, instagram):
    platform = logged_in(build())
    for _ in range(session.MAX_RELOGINS_PER_RUN):
        instagram.reels_pages = [reels_page([reel_item(1)])]
        instagram.fail("private_request", ig_errors.LoginRequired("login_required"))
        assert len(platform.fetch_feed(1)) == 1  # renewed and retried
    logins_so_far = instagram.count("login")
    assert logins_so_far == 1 + session.MAX_RELOGINS_PER_RUN

    instagram.fail("private_request", ig_errors.LoginRequired("login_required"))
    with pytest.raises(LoginError, match="ended the session"):
        platform.fetch_feed(1)
    assert instagram.count("login") == logins_so_far


def test_feed_errors_become_platform_errors(build, instagram):
    platform = logged_in(build())
    instagram.fail("private_request", ig_errors.PleaseWaitFewMinutes("Please wait a few minutes"))
    with pytest.raises(PlatformError, match="wait") as error:
        platform.fetch_feed(3)
    assert not isinstance(error.value, LoginError)


# ---------------------------------------------------------------------------
# Feed: Explore page
# ---------------------------------------------------------------------------
def test_explore_feed_reads_the_grid_and_then_every_post(build, instagram):
    grid = [photo_item(1), album_item(2), reel_item(3), photo_item(4)]
    instagram.explore = explore_page(grid)
    instagram.media = {str(item["pk"]): item for item in grid}
    platform = logged_in(build(feed="explore"))
    instagram.calls.clear()

    posts = platform.fetch_feed(10)

    assert instagram.names() == ["explore_page"] + ["private_request"] * 4
    assert [call[1] for call in instagram.calls[1:]] == [f"media/{pk_number(n)}/info/" for n in (1, 2, 3, 4)]
    assert [post.post_id for post in posts] == [str(pk_number(n)) for n in (1, 2, 3, 4)]
    assert [post.media_type for post in posts] == [MEDIA_IMAGE, MEDIA_ALBUM, MEDIA_VIDEO, MEDIA_IMAGE]
    assert [post.url for post in posts] == [
        "https://www.instagram.com/p/Code1/",
        "https://www.instagram.com/p/Code2/",
        "https://www.instagram.com/reel/Code3/",
        "https://www.instagram.com/p/Code4/",
    ]
    assert posts[0].view_count is None and posts[2].view_count == 5003
    assert posts[1].raw["carousel_media"][1]["video_versions"]
    assert all(isinstance(post.handle, Media) for post in posts)
    assert json.loads(json.dumps(posts[1].raw)) == posts[1].raw


def test_explore_limit_stops_asking_for_details(build, instagram):
    grid = [photo_item(n) for n in range(1, 7)]
    instagram.explore = explore_page(grid)
    instagram.media = {str(item["pk"]): item for item in grid}
    platform = logged_in(build(feed="explore"))

    posts = platform.fetch_feed(2)

    assert [post.post_id for post in posts] == [str(pk_number(1)), str(pk_number(2))]
    assert instagram.count("private_request") == 2


def test_explore_skips_posts_without_details(build, instagram, caplog):
    grid = [photo_item(1), photo_item(2), photo_item(3)]
    instagram.explore = explore_page(grid)
    instagram.media = {str(item["pk"]): item for item in (grid[0], grid[2])}  # post 2 was deleted

    posts = logged_in(build(feed="explore")).fetch_feed(5)

    assert [post.post_id for post in posts] == [str(pk_number(1)), str(pk_number(3))]
    assert str(pk_number(2)) in caplog.text


def test_explore_stops_early_when_instagram_blocks(build, instagram):
    grid = [photo_item(1), photo_item(2), photo_item(3)]
    instagram.explore = explore_page(grid)
    instagram.media = {str(item["pk"]): item for item in grid}
    platform = logged_in(build(feed="explore"))
    instagram.fail("private_request", ig_errors.PleaseWaitFewMinutes("wait"))

    with pytest.raises(PlatformError, match="wait"):
        platform.fetch_feed(3)  # blocked before the first post: nothing to return
    assert instagram.count("private_request") == 1


def test_find_media_pks_ignores_everything_that_is_not_a_grid_post():
    grid = [photo_item(1), album_item(2), reel_item(3)]
    page = explore_page(grid + [photo_item(1)])  # post 1 shown twice
    page["as_text"] = {"media": {"pk": str(pk_number(7))}}  # newer answers use text ids
    assert mapping.find_media_pks(page) == [str(pk_number(n)) for n in (1, 2, 3, 7)]
    assert mapping.find_media_pks({"pk": True, "items": [{"pk": 123}, "text", None]}) == []


# ---------------------------------------------------------------------------
# Media download
# ---------------------------------------------------------------------------
def test_video_download_is_named_after_the_post(build, instagram, cdn, media_dir):
    instagram.reels_pages = [reels_page([reel_item(1)])]
    platform = logged_in(build())
    (post,) = platform.fetch_feed(1)
    instagram.calls.clear()

    files = platform.download_media(post, media_dir)

    assert files == [media_dir / f"{post.post_id}.mp4"]
    assert files[0].read_bytes() == b"bytes of https://cdn.example.invalid/post1_high.mp4"  # best quality
    assert instagram.calls == []  # fresh links: no extra request to Instagram
    assert files_in(media_dir) == [f"{post.post_id}.mp4"]
    assert cdn.requests[0][1]["stream"] is True and cdn.requests[0][1]["timeout"]
    assert cdn.requests[0][1]["proxies"] is None


@pytest.mark.parametrize(
    ("content_type", "extension"),
    [(None, "jpg"), ("image/jpeg", "jpg"), ("image/heic", "heic"), ("image/webp; charset=binary", "webp")],
)
def test_image_download_keeps_the_delivered_format(build, cdn, media_dir, content_type, extension):
    post = mapping.post_from_item(photo_item(1))
    url = "https://cdn.example.invalid/post1_large.jpg"
    if content_type:
        cdn.content_types[url] = content_type

    files = build().download_media(post, media_dir)  # works without login while the links are fresh

    assert files == [media_dir / f"{post.post_id}.{extension}"]
    assert cdn.urls() == [url]


def test_album_download_saves_every_part_in_order(build, cdn, media_dir):
    post = mapping.post_from_item(album_item(2))

    files = build().download_media(post, media_dir)

    assert [path.name for path in files] == [
        f"{post.post_id}_01.jpg",
        f"{post.post_id}_02.mp4",
        f"{post.post_id}_03.jpg",
    ]
    assert cdn.urls() == [
        "https://cdn.example.invalid/a_large.jpg",
        "https://cdn.example.invalid/b_high.mp4",
        "https://cdn.example.invalid/c_large.jpg",
    ]
    assert all(path.name.startswith(post.post_id) and path.stat().st_size > 0 for path in files)


@pytest.mark.parametrize("make_item", [reel_item, photo_item, album_item])
def test_download_works_for_posts_reloaded_from_the_database(build, cdn, media_dir, make_item):
    stored = as_stored(mapping.post_from_item(make_item(1)))
    assert stored.handle is None

    files = build().download_media(stored, media_dir)

    assert files and all(path.name.startswith(stored.post_id) and path.exists() for path in files)


def test_expired_links_are_renewed_once(build, instagram, cdn, media_dir, caplog):
    caplog.set_level(logging.INFO)
    old = reel_item(1)
    stored = as_stored(mapping.post_from_item(old))
    cdn.expired = {version["url"] for version in old["video_versions"]}
    fresh = reel_item(1, video_versions=video_versions("renewed"))
    instagram.media = {stored.post_id: fresh}
    platform = logged_in(build())
    instagram.calls.clear()

    files = platform.download_media(stored, media_dir)

    assert [call[1] for call in instagram.calls] == [f"media/{stored.post_id}/info/"]
    assert files == [media_dir / f"{stored.post_id}.mp4"]
    assert files[0].read_bytes() == b"bytes of https://cdn.example.invalid/renewed_high.mp4"
    assert "HTTP 403" in caplog.text


def test_post_without_stored_links_is_looked_up(build, instagram, cdn, media_dir):
    stored = Post(platform="instagram", post_id=str(pk_number(1)), media_type=MEDIA_IMAGE, raw={})
    instagram.media = {stored.post_id: photo_item(1)}

    files = logged_in(build()).download_media(stored, media_dir)

    assert files == [media_dir / f"{stored.post_id}.jpg"]


def test_download_failure_raises_and_leaves_no_files(build, instagram, cdn, media_dir):
    album = album_item(2)
    post = mapping.post_from_item(album)
    cdn.expired = {"https://cdn.example.invalid/c_large.jpg"}  # the last part cannot be fetched
    instagram.media = {post.post_id: album}

    with pytest.raises(MediaDownloadError, match="HTTP 403") as error:
        logged_in(build()).download_media(post, media_dir)

    assert post.post_id in str(error.value)
    assert "cdn.example.invalid" not in str(error.value)
    assert files_in(media_dir) == []


def test_incomplete_download_is_refused(build, instagram, cdn, media_dir):
    post = mapping.post_from_item(photo_item(1))
    instagram.media = {post.post_id: photo_item(1)}
    cdn.lie_about_size = True

    with pytest.raises(MediaDownloadError, match="incomplete"):
        logged_in(build()).download_media(post, media_dir)
    assert files_in(media_dir) == []


def test_download_without_links_and_without_login_fails_cleanly(build, instagram, cdn, media_dir):
    stored = Post(platform="instagram", post_id=str(pk_number(1)), media_type=MEDIA_VIDEO, raw={})
    with pytest.raises(MediaDownloadError, match="not logged in"):
        build().download_media(stored, media_dir)


def test_post_that_instagram_no_longer_has_raises_media_download_error(build, instagram, cdn, media_dir):
    stored = Post(platform="instagram", post_id=str(pk_number(1)), media_type=MEDIA_VIDEO, raw={})
    with pytest.raises(MediaDownloadError, match=stored.post_id):
        logged_in(build()).download_media(stored, media_dir)


def test_video_without_video_link_is_not_replaced_by_its_thumbnail(build, instagram, cdn, media_dir):
    item = reel_item(1)
    del item["video_versions"]
    post = mapping.post_from_item(item)
    instagram.media = {post.post_id: item}

    with pytest.raises(MediaDownloadError, match="no downloadable media"):
        logged_in(build()).download_media(post, media_dir)
    assert cdn.requests == []


def test_downloads_go_through_the_puppets_proxy(build, cdn, media_dir):
    post = mapping.post_from_item(photo_item(1))
    build(env={"INSTAGRAM_PROXY": PROXY}).download_media(post, media_dir)
    assert cdn.requests[0][1]["proxies"] == {"http": PROXY, "https": PROXY}


def test_file_extension_rules():
    assert mapping.file_extension("https://x.invalid/a.MP4?token=1", None, MEDIA_VIDEO) == "mp4"
    assert (
        mapping.file_extension("https://x.invalid/a.jpeg", "application/octet-stream", MEDIA_IMAGE) == "jpg"
    )
    assert mapping.file_extension("https://x.invalid/a.heic", None, MEDIA_IMAGE) == "heic"
    assert mapping.file_extension("https://x.invalid/a.jpg", "image/heic", MEDIA_IMAGE) == "heic"
    assert mapping.file_extension("https://x.invalid/download", None, MEDIA_VIDEO) == "mp4"
    assert mapping.file_extension("https://x.invalid/download.php", None, MEDIA_IMAGE) == "jpg"


# ---------------------------------------------------------------------------
# Engagement
# ---------------------------------------------------------------------------
def test_engage_likes_and_saves_by_default(build, instagram):
    instagram.reels_pages = [reels_page([reel_item(1)])]
    platform = logged_in(build())
    (post,) = platform.fetch_feed(1)
    instagram.calls.clear()

    assert platform.engage(post) == ["like", "save"]
    assert instagram.calls == [
        ("media_like", f"{post.post_id}_{AUTHOR_PK}"),
        ("media_save", post.post_id),
    ]


@pytest.mark.parametrize(
    ("actions", "expected_calls"),
    [
        (["like"], ["media_like"]),
        (["save"], ["media_save"]),
        (["save", "like"], ["media_save", "media_like"]),
        ([], []),
    ],
)
def test_engage_with_custom_actions(build, instagram, actions, expected_calls):
    platform = logged_in(build(actions=actions))
    instagram.calls.clear()

    assert platform.engage(mapping.post_from_item(reel_item(1))) == actions
    assert instagram.names() == expected_calls


def test_engage_works_for_posts_reloaded_from_the_database(build, instagram):
    platform = logged_in(build())
    stored = as_stored(mapping.post_from_item(reel_item(1)))
    instagram.calls.clear()

    assert platform.engage(stored) == ["like", "save"]
    assert instagram.calls[0] == ("media_like", f"{stored.post_id}_{AUTHOR_PK}")  # taken from raw


def test_engage_looks_up_the_media_id_when_it_is_missing(build, instagram):
    platform = logged_in(build())
    bare = Post(platform="instagram", post_id=str(pk_number(1)), media_type=MEDIA_VIDEO)
    instagram.calls.clear()

    assert platform.engage(bare) == ["like", "save"]
    assert instagram.calls == [
        ("media_id", bare.post_id),
        ("media_like", f"{bare.post_id}_{AUTHOR_PK}"),
        ("media_save", bare.post_id),
    ]


def test_engage_reports_only_what_worked(build, instagram, caplog):
    platform = logged_in(build())
    post = mapping.post_from_item(reel_item(1))
    instagram.fail("media_save", ig_errors.ClientError("temporary hiccup"))

    assert platform.engage(post) == ["like"]
    assert "Could not save" in caplog.text
    assert platform.engage(post) == ["like", "save"]  # a hiccup does not stop later posts


def test_failed_like_skips_the_save(build, instagram):
    platform = logged_in(build())
    instagram.calls.clear()
    instagram.fail("media_like", ig_errors.MediaUnavailable("Media is unavailable"))

    # A failed like is an error (so the pipeline tries again), never "nothing to do".
    with pytest.raises(PlatformError, match="Could not like"):
        platform.engage(mapping.post_from_item(reel_item(1)))
    assert instagram.names() == ["media_like"]


def test_action_block_stops_engagement_for_the_rest_of_the_run(build, instagram):
    platform = logged_in(build())
    post = mapping.post_from_item(reel_item(1))
    instagram.fail("media_like", ig_errors.FeedbackRequired("feedback_required: This action was blocked"))

    with pytest.raises(PlatformError, match="action blocked"):
        platform.engage(post)
    instagram.calls.clear()
    with pytest.raises(PlatformError, match="No more likes or saves"):
        platform.engage(mapping.post_from_item(reel_item(2)))
    assert instagram.calls == []  # Instagram is left alone


def test_block_after_a_successful_like_still_reports_the_like(build, instagram):
    platform = logged_in(build())
    instagram.fail("media_save", ig_errors.FeedbackRequired("feedback_required"))

    assert platform.engage(mapping.post_from_item(reel_item(1))) == ["like"]
    with pytest.raises(PlatformError):
        platform.engage(mapping.post_from_item(reel_item(2)))


def test_expired_session_during_engage_is_renewed_once(build, instagram):
    platform = logged_in(build())
    instagram.fail("media_like", ig_errors.LoginRequired("login_required"))

    assert platform.engage(mapping.post_from_item(reel_item(1))) == ["like", "save"]
    assert instagram.count("media_like") == 2 and instagram.count("login") == 2


def test_login_error_during_engage_is_not_swallowed(build, instagram):
    platform = logged_in(build())
    instagram.fail("media_like", ig_errors.LoginRequired("login_required"))
    instagram.valid_passwords = set()  # the re-login fails
    instagram.session_accepted = False

    with pytest.raises(LoginError):
        platform.engage(mapping.post_from_item(reel_item(1)))


# ---------------------------------------------------------------------------
# Mapping details
# ---------------------------------------------------------------------------
def test_post_mapping_tolerates_sparse_items():
    post = mapping.post_from_item({"id": f"{pk_number(1)}_{AUTHOR_PK}", "media_type": 2})
    assert post.post_id == str(pk_number(1))
    assert (post.url, post.author, post.created_at, post.like_count, post.view_count) == (None,) * 5
    assert post.text == "" and post.media_type == MEDIA_VIDEO
    with pytest.raises(ValueError):
        mapping.post_from_item({"code": "NoId"})


def test_ads_are_recognised_by_instagrams_markers():
    assert mapping.looks_like_ad(reel_item(1)) is None  # no marker: unknown
    assert mapping.looks_like_ad(reel_item(1, ad_id="1")) is True
    assert mapping.looks_like_ad(reel_item(1, product_type="ad")) is True
    assert mapping.looks_like_ad(reel_item(1, is_paid_partnership=True)) is None  # not a platform ad
    assert mapping.looks_like_ad({}) is None


def test_full_media_id_comes_from_the_item():
    assert mapping.full_media_id(reel_item(1)) == f"{pk_number(1)}_{AUTHOR_PK}"
    assert (
        mapping.full_media_id({"pk": pk_number(1), "user": {"pk": AUTHOR_PK}})
        == f"{pk_number(1)}_{AUTHOR_PK}"
    )
    assert mapping.full_media_id({"pk": pk_number(1)}) is None
    assert mapping.full_media_id({}) is None


# ---------------------------------------------------------------------------
# The installed instagrapi really has what the adapter uses (still no network)
# ---------------------------------------------------------------------------
def test_adapter_only_uses_methods_the_installed_instagrapi_has():
    client_class = instagrapi.Client
    used = {
        "__init__": {"proxy", "delay_range"},
        "login": {"username", "password"},
        "load_settings": {"path"},
        "dump_settings": {"path"},
        "get_settings": set(),
        "set_uuids": {"uuids"},
        "set_user_agent": {"user_agent"},
        "get_timeline_feed": set(),
        "private_request": {"endpoint", "data", "params"},
        "explore_page": set(),
        "media_like": {"media_id"},
        "media_save": {"media_id"},
        "media_id": {"media_pk"},
    }
    for method, parameters in used.items():
        signature = inspect.signature(getattr(client_class, method))
        assert parameters <= set(signature.parameters), method
    assert callable(client_class.change_password_handler) and callable(client_class.challenge_code_handler)
    for name in ("LoginRequired", "ChallengeRequired", "ClientConnectionError"):
        assert issubclass(getattr(ig_errors, name), Exception)
    for names, _ in session._ACCOUNT_PROBLEMS:
        assert any(hasattr(ig_errors, name) for name in names), names


def real_session(folder: Path, **overrides: Any) -> session.InstagramSession:
    """A session object that builds real ``instagrapi.Client`` objects."""
    arguments: dict[str, Any] = {
        "puppet_name": "test-puppet",
        "username": USERNAME,
        "env_password": PASSWORD,
        "session_path": folder / "session.json",
        "new_password_path": folder / "new_password.txt",
        "previous_password_path": folder / "previous_password.txt",
        "proxy": PROXY,
        "delay_range": (0.0, 0.0),
        "user_agent": session.DEFAULT_USER_AGENT,
        "log": logging.getLogger("soap.instagram.test"),
    }
    arguments.update(overrides)
    return session.InstagramSession(**arguments)


def test_real_client_is_configured_offline(tmp_path, caplog):
    """A real ``instagrapi.Client`` is built, saved and restored - without any request."""
    caplog.set_level(logging.DEBUG)
    puppet_session = real_session(tmp_path)
    client = puppet_session._new_client()
    assert isinstance(client, instagrapi.Client)
    assert client.user_agent == session.DEFAULT_USER_AGENT
    assert client.delay_range == [0.0, 0.0]
    assert client.private.proxies == {"http": PROXY, "https": PROXY}
    assert client.change_password_handler == puppet_session._on_password_change
    assert client.challenge_code_handler == puppet_session._on_challenge_code

    puppet_session._client = client
    puppet_session.save()
    saved = json.loads((tmp_path / "session.json").read_text())
    assert saved["user_agent"] == session.DEFAULT_USER_AGENT
    assert "proxy-secret" not in json.dumps(saved)  # the proxy is not written into the session file
    if os.name == "posix":
        assert file_mode(tmp_path / "session.json") == 0o600

    puppet_session.close()
    assert not puppet_session.logged_in
    for secret in SECRETS:
        assert secret not in caplog.text


def test_session_reuse_with_the_real_library(tmp_path, monkeypatch):
    """Saving and reloading a session through the real instagrapi code; only the two requests are faked."""
    logins: list[tuple[str, str, str, str]] = []
    session_accepted = True

    def fake_login(self, username, password):
        logins.append((username, password, self.user_agent, self.get_settings()["uuids"]["phone_id"]))
        return True

    def fake_timeline(self):
        if not session_accepted:
            raise ig_errors.LoginRequired("login_required")
        return {}

    monkeypatch.setattr(instagrapi.Client, "login", fake_login)
    monkeypatch.setattr(instagrapi.Client, "get_timeline_feed", fake_timeline)
    custom_agent = "Instagram 1.0 Android (made up)"

    first = real_session(tmp_path, user_agent=custom_agent)
    first.login()  # no session file yet
    first.close()
    second = real_session(tmp_path, user_agent=custom_agent)
    second.login()  # reuses the file
    second.close()
    session_accepted = False
    third = real_session(tmp_path, user_agent=custom_agent)
    third.login()  # the saved session has expired: fresh login
    third.close()

    assert [entry[:2] for entry in logins] == [(USERNAME, PASSWORD)] * 4
    # instagrapi forgets a custom user agent when it loads a session; the adapter sets it again.
    assert {entry[2] for entry in logins} == {custom_agent}
    # One and the same "phone" through all logins, also after the session expired.
    assert len({entry[3] for entry in logins}) == 1
    saved = json.loads((tmp_path / "session.json").read_text())
    assert saved["uuids"]["phone_id"] == logins[0][3] and saved["user_agent"] == custom_agent


def test_real_extractor_accepts_the_test_items():
    """Guards the fakes: instagrapi's own parser reads the made-up items like real ones."""
    from instagrapi.extractors import extract_media_v1

    for item in (reel_item(1), photo_item(2), album_item(3)):
        media = extract_media_v1(item)
        assert media.id == mapping.full_media_id(item)
    assert len(extract_media_v1(album_item(3)).resources) == 3
