"""Tests for the Bluesky adapter.

Nothing here sleeps or touches the network: the atproto ``Client``, the
``requests`` library and ffmpeg are replaced by small fakes, and every handle,
password and id below is made up.
"""

from __future__ import annotations

import base64
import json
import shutil
import socket
import stat
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest
import requests

atproto = pytest.importorskip("atproto")

from atproto import models  # noqa: E402
from atproto_client.exceptions import BadRequestError, UnauthorizedError  # noqa: E402
from atproto_client.models.common import XrpcError  # noqa: E402
from atproto_client.request import Response  # noqa: E402

from soap.config import ConfigError  # noqa: E402
from soap.models import Post  # noqa: E402
from soap.platforms import get_platform_class  # noqa: E402
from soap.platforms.base import LoginError, MediaDownloadError, PlatformError  # noqa: E402
from soap.platforms.bluesky import BlueskyPlatform  # noqa: E402
from soap.platforms.bluesky import platform as platform_module  # noqa: E402
from soap.platforms.bluesky.platform import DISCOVER_FEED  # noqa: E402
from soap.platforms.bluesky.posts import media_items, media_prefix, to_post  # noqa: E402

HANDLE = "puppet.example.com"
APP_PASSWORD = "abcd-efgh-ijkl-mnop"
PUPPET_DID = "did:plc:pppppppppppppppppppppppp"
AUTHOR_DID = "did:plc:aaaaaaaaaaaaaaaaaaaaaaaa"
AUTHOR_HANDLE = "alice.example.com"
AUTHOR_PDS = "https://pds.example.com"
POST_CID = "bafyfakepostcid"
VIDEO_CID = "bafyfakevideocid"
CDN = "https://cdn.example.com/img/feed_fullsize/plain"
PLAYLIST = f"https://video.example.com/watch/{AUTHOR_DID}/{VIDEO_CID}/playlist.m3u8"
CUSTOM_FEED = "at://did:plc:ffffffffffffffffffffffff/app.bsky.feed.generator/science"
PREFIX = "did-plc-aaaaaaaaaaaaaaaaaaaaaaaa"  # media_prefix() of AUTHOR_DID


# ---------------------------------------------------------------------------
# Made-up feed data in Bluesky's JSON format
# ---------------------------------------------------------------------------
def post_uri(rkey: str, did: str = AUTHOR_DID) -> str:
    return f"at://{did}/app.bsky.feed.post/{rkey}"


def images_view(count: int, kind: str = "jpeg") -> dict:
    images = [
        {"fullsize": f"{CDN}/{AUTHOR_DID}/img{n}@{kind}", "thumb": f"{CDN}/thumb{n}@{kind}", "alt": ""}
        for n in range(1, count + 1)
    ]
    return {"$type": "app.bsky.embed.images#view", "images": images}


def video_view() -> dict:
    return {"$type": "app.bsky.embed.video#view", "cid": VIDEO_CID, "playlist": PLAYLIST}


def video_record() -> dict:
    blob = {"$type": "blob", "ref": {"$link": VIDEO_CID}, "mimeType": "video/mp4", "size": 4}
    return {"$type": "app.bsky.embed.video", "video": blob}


def gallery_view(count: int) -> dict:
    ratio = {"width": 4, "height": 3}
    items = [
        {
            "$type": "app.bsky.embed.gallery#viewImage",
            "fullsize": f"{CDN}/{AUTHOR_DID}/gal{n}@jpeg",
            "thumbnail": f"{CDN}/galthumb{n}@jpeg",
            "alt": "",
            "aspectRatio": ratio,
        }
        for n in range(1, count + 1)
    ]
    return {"$type": "app.bsky.embed.gallery#view", "items": items}


def link_card_view() -> dict:
    card = {"uri": "https://news.example.com/story", "title": "A story", "description": "Text"}
    return {"$type": "app.bsky.embed.external#view", "external": {**card, "thumb": f"{CDN}/card@jpeg"}}


def quote_view(quoted_embeds: list | None = None) -> dict:
    """A quoted post - its media belongs to the quoted post, not to the quoting one."""
    quoted = {
        "$type": "app.bsky.embed.record#viewRecord",
        "uri": post_uri("3kquoted", "did:plc:qqqqqqqqqqqqqqqqqqqqqqqq"),
        "cid": "bafyfakequotedcid",
        "author": {"did": "did:plc:qqqqqqqqqqqqqqqqqqqqqqqq", "handle": "quoted.example.com"},
        "value": {"$type": "app.bsky.feed.post", "text": "quoted", "createdAt": "2025-01-01T00:00:00Z"},
        "indexedAt": "2025-01-01T00:00:01Z",
    }
    if quoted_embeds:
        quoted["embeds"] = quoted_embeds
    return {"$type": "app.bsky.embed.record#view", "record": quoted}


def quote_with_media_view(media: dict) -> dict:
    return {"$type": "app.bsky.embed.recordWithMedia#view", "media": media, "record": quote_view()}


def feed_item(
    rkey: str,
    *,
    text: str = "hello",
    embed: dict | None = None,
    record_embed: dict | None = None,
    handle: str = AUTHOR_HANDLE,
    viewer: dict | None = None,
) -> dict:
    record = {"$type": "app.bsky.feed.post", "text": text, "createdAt": "2025-01-02T03:04:05.000Z"}
    if record_embed:
        record["embed"] = record_embed
    post = {
        "uri": post_uri(rkey),
        "cid": POST_CID,
        "author": {"did": AUTHOR_DID, "handle": handle},
        "record": record,
        "indexedAt": "2025-01-02T03:04:06.000Z",
        "likeCount": 7,
        "replyCount": 2,
        "repostCount": 3,
        "quoteCount": 1,
    }
    if embed:
        post["embed"] = embed
    if viewer:
        post["viewer"] = viewer
    return {"post": post}


def as_stored(raw: dict, post_id: str | None = None) -> Post:
    """A post as SOAP reads it back from the database after a restart: no ``handle``."""
    raw = json.loads(json.dumps(raw))
    return Post(platform="bluesky", post_id=post_id or raw["post"]["uri"], raw=raw, handle=None)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------
def xrpc_error(cls: type, status: int, error: str, message: str) -> Exception:
    """An error exactly as the atproto library raises it for a failed request."""
    return cls(Response(success=False, status_code=status, content=XrpcError(error, message), headers={}))


class FakeBluesky:
    """In-memory Bluesky shared by all fake clients of one test."""

    def __init__(self) -> None:
        self.feed: list[dict] = []
        self.page_cap = 100  # like the real API
        self.respond = None  # optional function(params) -> (items, cursor) replacing the paging below
        self.feed_calls: list[types.SimpleNamespace] = []
        self.logins: list[str] = []  # "password" or "session", in order
        self.sessions: list[str] = []  # session strings the server still accepts
        self.likes: list[tuple[str, str]] = []
        self.like_error: Exception | None = None
        self.clients: list[FakeClient] = []
        self.requests: list[FakeRequest] = []

    def page(self, method: str, params: dict, kwargs: dict):
        self.feed_calls.append(types.SimpleNamespace(method=method, params=dict(params), kwargs=kwargs))
        if self.respond is not None:
            items, cursor = self.respond(params)
        else:
            start = int(params.get("cursor") or 0)
            end = start + min(params["limit"], self.page_cap)
            items, cursor = self.feed[start:end], (str(end) if end < len(self.feed) else None)
        model = models.AppBskyFeedGetTimeline if method == "get_timeline" else models.AppBskyFeedGetFeed
        return models.get_or_create({"feed": items, "cursor": cursor}, model.Response)


class FakeRequest:
    """Stands in for ``atproto.Request`` (the HTTP layer); only remembers its settings."""

    def __init__(self, server: FakeBluesky, **kwargs) -> None:
        self.kwargs = kwargs
        self.closed = False
        server.requests.append(self)

    def close(self) -> None:
        self.closed = True


class FakeClient:
    """Stands in for ``atproto.Client`` with the same method signatures the adapter uses."""

    def __init__(self, server: FakeBluesky, base_url: str | None = None, request: FakeRequest | None = None):
        self.server = server
        self.request = request
        self.me = None
        self._callbacks: list = []
        feed = types.SimpleNamespace(get_feed=self._get_feed, get_timeline=self._get_timeline)
        self.app = types.SimpleNamespace(bsky=types.SimpleNamespace(feed=feed))
        server.clients.append(self)

    def on_session_change(self, callback) -> None:
        self._callbacks.append(callback)

    def login(self, login=None, password=None, session_string=None):
        if session_string:
            self.server.logins.append("session")
            if session_string not in self.server.sessions:
                raise xrpc_error(BadRequestError, 400, "ExpiredToken", "Token has been revoked")
            event, session = "import", session_string
        else:
            self.server.logins.append("password")
            if (login, password) != (HANDLE, APP_PASSWORD):
                raise xrpc_error(
                    UnauthorizedError, 401, "AuthenticationRequired", "Invalid identifier or password"
                )
            number = len(self.server.sessions) + 1
            session = (
                f"{HANDLE}:::{PUPPET_DID}:::access-token-{number}:::refresh-token-{number}:::{AUTHOR_PDS}"
            )
            self.server.sessions.append(session)
            event = "create"
        for callback in self._callbacks:
            callback(event, types.SimpleNamespace(export=lambda: session))
        self.me = types.SimpleNamespace(handle=session.split(":::")[0], did=session.split(":::")[1])
        return self.me

    def _get_feed(self, params, **kwargs):
        return self.server.page("get_feed", params, kwargs)

    def _get_timeline(self, params=None, **kwargs):
        return self.server.page("get_timeline", params or {}, kwargs)

    def like(self, uri: str, cid: str):
        if self.server.like_error is not None:
            raise self.server.like_error
        self.server.likes.append((uri, cid))
        return types.SimpleNamespace(
            uri=f"at://{PUPPET_DID}/app.bsky.feed.like/3klike", cid="bafyfakelikecid"
        )


class FakeResponse:
    def __init__(self, status: int, content: bytes = b"", data: dict | None = None) -> None:
        self.status_code = status
        self.content = content
        self.data = data

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *_exc) -> None:
        return None

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} error", response=self)

    def iter_content(self, chunk_size: int):
        for start in range(0, len(self.content), 3):  # tiny chunks: exercises the streaming loop
            yield self.content[start : start + 3]

    def json(self):
        if self.data is None:
            raise ValueError("not JSON")
        return self.data


class FakeWeb:
    """Replaces ``requests.get``: answers known addresses, fails the test for any other."""

    def __init__(self) -> None:
        self.routes: dict[str, FakeResponse] = {}
        self.calls: list[types.SimpleNamespace] = []

    def add(self, url: str, content: bytes = b"", status: int = 200, data: dict | None = None) -> None:
        self.routes[url] = FakeResponse(status, content, data)

    def add_author_server(self, did: str = AUTHOR_DID, pds: str = AUTHOR_PDS) -> None:
        service = {"id": "#atproto_pds", "type": "AtprotoPersonalDataServer", "serviceEndpoint": pds}
        self.add(f"https://plc.directory/{did}", data={"id": did, "service": [service]})

    def get(self, url, params=None, stream=False, timeout=None, proxies=None):
        self.calls.append(types.SimpleNamespace(url=url, params=params, timeout=timeout, proxies=proxies))
        assert url in self.routes, f"unexpected web request to {url}"
        assert timeout, "every web request needs a timeout"
        return self.routes[url]

    @property
    def urls(self) -> list[str]:
        return [call.url for call in self.calls]


class FakeFfmpeg:
    """Replaces ``shutil.which`` and ``subprocess.run`` as seen by the media module."""

    def __init__(self) -> None:
        self.installed = True
        self.fails = False
        self.error_output = b"warming up\nServer returned 404 Not Found\n"
        self.runs: list[types.SimpleNamespace] = []

    def which(self, name: str) -> str | None:
        return f"/fake/bin/{name}" if self.installed else None

    def run(self, command, check=False, capture_output=False, timeout=None, env=None):
        self.runs.append(types.SimpleNamespace(command=command, env=env, timeout=timeout))
        if self.fails:
            raise subprocess.CalledProcessError(1, command, stderr=self.error_output)
        Path(command[-1]).write_bytes(b"hls-video")
        return subprocess.CompletedProcess(command, 0, b"", b"")


@pytest.fixture(autouse=True)
def no_sleep_no_network(monkeypatch):
    """Safety net: a test that sleeps or opens a connection fails immediately."""

    def forbidden(*_args, **_kwargs):
        raise AssertionError("tests must not sleep or use the network")

    monkeypatch.setattr(time, "sleep", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)


@pytest.fixture
def server(monkeypatch) -> FakeBluesky:
    fake = FakeBluesky()
    monkeypatch.setattr(atproto, "Client", lambda *args, **kwargs: FakeClient(fake, *args, **kwargs))
    monkeypatch.setattr(atproto, "Request", lambda **kwargs: FakeRequest(fake, **kwargs))
    return fake


@pytest.fixture(autouse=True)
def web(monkeypatch) -> FakeWeb:
    fake = FakeWeb()
    monkeypatch.setattr(requests, "get", fake.get)
    return fake


@pytest.fixture(autouse=True)
def ffmpeg(monkeypatch) -> FakeFfmpeg:
    fake = FakeFfmpeg()
    monkeypatch.setattr(shutil, "which", fake.which)
    monkeypatch.setattr(subprocess, "run", fake.run)
    return fake


@pytest.fixture
def make_platform(make_settings, make_puppet):
    """Factory: a Bluesky puppet with fake credentials and no waiting time."""

    def _make(env: dict | None = None, **options) -> BlueskyPlatform:
        options.setdefault("delay_seconds", 0)
        settings = make_settings(BLUESKY_HANDLE=HANDLE, BLUESKY_APP_PASSWORD=APP_PASSWORD, **(env or {}))
        return BlueskyPlatform(make_puppet("bluesky", options=options), settings)

    return _make


@pytest.fixture
def dest(tmp_path) -> Path:
    """An empty folder for downloads (``tmp_path`` itself is the project directory)."""
    folder = tmp_path / "downloads"
    folder.mkdir()
    return folder


@pytest.fixture
def platform(server, make_platform) -> BlueskyPlatform:
    """A logged-in puppet reading the default (Discover) feed."""
    adapter = make_platform()
    adapter.login()
    return adapter


# ---------------------------------------------------------------------------
# Configuration check
# ---------------------------------------------------------------------------
def test_adapter_is_registered_under_its_name():
    assert get_platform_class("bluesky") is BlueskyPlatform
    assert BlueskyPlatform.name == "bluesky"
    assert BlueskyPlatform.required_credentials == ("HANDLE", "APP_PASSWORD")
    assert BlueskyPlatform.required_packages == ("atproto",)


def test_check_reports_missing_credentials(make_settings, make_puppet):
    puppet = make_puppet("bluesky")
    problems = BlueskyPlatform.check(puppet, make_settings())
    assert "BLUESKY_HANDLE is missing in .env" in problems
    assert "BLUESKY_APP_PASSWORD is missing in .env" in problems

    complete = make_settings(BLUESKY_HANDLE=HANDLE, BLUESKY_APP_PASSWORD=APP_PASSWORD)
    assert BlueskyPlatform.check(puppet, complete) == []


def test_check_uses_the_account_prefix_of_the_puppet(make_settings, make_puppet):
    puppet = make_puppet("bluesky", account="BLUESKY_2")
    problems = BlueskyPlatform.check(puppet, make_settings(BLUESKY_HANDLE=HANDLE, BLUESKY_APP_PASSWORD="x"))
    assert problems == ["BLUESKY_2_HANDLE is missing in .env", "BLUESKY_2_APP_PASSWORD is missing in .env"]


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({"feed": "https://bsky.app/profile/someone/feed/science"}, "option 'feed'"),
        ({"feed": post_uri("3kpost")}, "option 'feed'"),
        ({"language": False}, "option 'language'"),  # what YAML makes of an unquoted `no`
        ({"language": "de\r\nX-Injected: 1"}, "option 'language'"),
        ({"delay_seconds": "soon"}, "option 'delay_seconds'"),
        ({"delay_seconds": -1}, "option 'delay_seconds'"),
        ({"delay_seconds": True}, "option 'delay_seconds'"),
    ],
)
def test_check_reports_invalid_options(make_settings, make_puppet, options, expected):
    puppet = make_puppet("bluesky", options=options)
    settings = make_settings(BLUESKY_HANDLE=HANDLE, BLUESKY_APP_PASSWORD=APP_PASSWORD)
    problems = BlueskyPlatform.check(puppet, settings)
    assert len(problems) == 1 and expected in problems[0]
    with pytest.raises(ConfigError, match=expected):
        BlueskyPlatform(puppet, settings)


def test_options_have_documented_defaults(make_puppet):
    options = platform_module.Options.read(make_puppet("bluesky"))
    assert options.feed == "discover"
    assert options.feed_uri == DISCOVER_FEED
    assert options.language is None
    assert options.delay_seconds == 1.0


# ---------------------------------------------------------------------------
# Login
# ---------------------------------------------------------------------------
def test_login_with_handle_and_app_password_saves_private_session(server, make_platform, caplog):
    caplog.set_level("DEBUG")
    adapter = make_platform()
    adapter.login()

    assert server.logins == ["password"]
    session_file = adapter.session_file("session.txt")
    assert session_file.name == "bluesky_test-puppet_session.txt"
    assert session_file.read_text(encoding="utf-8") == server.sessions[0]
    if sys.platform != "win32":
        assert stat.S_IMODE(session_file.stat().st_mode) == 0o600
    assert server.requests[0].kwargs == {"timeout": platform_module.API_TIMEOUT}  # no proxy configured
    for secret in (APP_PASSWORD, "access-token", "refresh-token"):
        assert secret not in caplog.text


def test_login_accepts_handle_written_with_at_sign(server, make_settings, make_puppet):
    settings = make_settings(BLUESKY_HANDLE=f"@{HANDLE}", BLUESKY_APP_PASSWORD=APP_PASSWORD)
    BlueskyPlatform(make_puppet("bluesky"), settings).login()
    assert server.logins == ["password"]


def test_login_error_is_clear_and_secret_free(server, make_settings, make_puppet, caplog):
    caplog.set_level("DEBUG")
    wrong = "wxyz-wxyz-wxyz-wxyz"
    settings = make_settings(BLUESKY_HANDLE=HANDLE, BLUESKY_APP_PASSWORD=wrong)
    adapter = BlueskyPlatform(make_puppet("bluesky"), settings)

    with pytest.raises(LoginError) as error:
        adapter.login()

    message = str(error.value)
    assert "BLUESKY_HANDLE" in message and "BLUESKY_APP_PASSWORD" in message
    assert wrong not in message and wrong not in caplog.text
    assert not adapter.session_file("session.txt").exists()
    assert server.requests[-1].closed
    with pytest.raises(PlatformError, match="login"):
        adapter.fetch_feed(5)


def test_login_error_for_other_failures_never_echoes_the_password(server, make_platform, monkeypatch):
    def broken_login(self, login=None, password=None, session_string=None):
        raise RuntimeError(f"connection lost while sending {password}")

    monkeypatch.setattr(FakeClient, "login", broken_login)
    with pytest.raises(LoginError) as error:
        make_platform().login()
    assert APP_PASSWORD not in str(error.value) and "***" in str(error.value)


def test_login_warns_when_the_password_is_not_an_app_password(server, make_settings, make_puppet, caplog):
    main_password = "MyMainPassword123"
    settings = make_settings(BLUESKY_HANDLE=HANDLE, BLUESKY_APP_PASSWORD=main_password)
    with pytest.raises(LoginError):
        BlueskyPlatform(make_puppet("bluesky"), settings).login()
    assert "does not look like a Bluesky app password" in caplog.text
    assert main_password not in caplog.text


def test_login_reuses_saved_session(server, make_platform):
    make_platform().login()
    second = make_platform()
    second.login()
    assert server.logins == ["password", "session"]
    assert second.fetch_feed(1) == []


def test_login_falls_back_to_password_when_saved_session_is_rejected(server, make_platform):
    first = make_platform()
    first.login()
    server.sessions.clear()  # the server has revoked the old session

    second = make_platform()
    second.login()

    assert server.logins == ["password", "session", "password"]
    assert second.session_file("session.txt").read_text(encoding="utf-8") == server.sessions[-1]


def test_login_survives_a_damaged_session_file(server, make_platform):
    adapter = make_platform()
    adapter.session_file("session.txt").write_text("not a session", encoding="utf-8")
    adapter.login()
    assert server.logins == ["session", "password"]


def test_login_never_uses_the_saved_session_of_another_account(server, make_platform):
    adapter = make_platform()
    other = f"someone-else.example.com:::did:plc:oooooooooooooooooooooooo:::a:::r:::{AUTHOR_PDS}"
    server.sessions.append(other)
    adapter.session_file("session.txt").write_text(other, encoding="utf-8")

    adapter.login()

    assert server.logins == ["session", "password"]
    assert server.clients[0].request.closed  # the foreign session's client was dropped
    assert adapter.session_file("session.txt").read_text(encoding="utf-8").startswith(f"{HANDLE}:::")


def test_proxy_is_used_for_api_and_media(server, web, make_platform, dest):
    proxy = "http://proxy.example.com:8080"
    adapter = make_platform(env={"BLUESKY_PROXY": proxy})
    adapter.login()
    assert server.requests[0].kwargs["proxy"] == proxy

    server.feed = [feed_item("3kimage", embed=images_view(1))]
    web.add(f"{CDN}/{AUTHOR_DID}/img1@jpeg", b"jpeg-bytes")
    adapter.download_media(adapter.fetch_feed(1)[0], dest)
    assert web.calls[0].proxies == {"http": proxy, "https": proxy}


def test_close_releases_the_connection(server, platform):
    platform.close()
    assert server.requests[0].closed
    platform.close()  # harmless when repeated
    with pytest.raises(PlatformError):
        platform.fetch_feed(1)


# ---------------------------------------------------------------------------
# Feed
# ---------------------------------------------------------------------------
def test_fetch_feed_maps_a_post(server, platform):
    server.feed = [feed_item("3kimage", text="A cat", embed=images_view(1))]

    (post,) = platform.fetch_feed(10)

    assert post.platform == "bluesky"
    assert post.post_id == post_uri("3kimage")
    assert post.url == f"https://bsky.app/profile/{AUTHOR_HANDLE}/post/3kimage"
    assert post.author == AUTHOR_HANDLE
    assert post.text == "A cat"
    assert post.media_type == "image"
    assert post.created_at == "2025-01-02T03:04:05.000Z"
    assert (post.like_count, post.comment_count, post.share_count) == (7, 2, 3)
    assert post.view_count is None and post.is_ad is None
    assert isinstance(post.handle, models.AppBskyFeedDefs.PostView)
    assert post.handle.uri == post.post_id


def test_fetch_feed_raw_is_json_and_holds_everything_needed_after_a_restart(server, platform):
    server.feed = [
        feed_item("3kimage", embed=images_view(2)),
        feed_item("3kvideo", embed=video_view(), record_embed=video_record()),
    ]

    image_post, video_post = platform.fetch_feed(10)

    for post in (image_post, video_post):
        assert json.loads(json.dumps(post.raw)) == post.raw
        assert post.raw["post"]["uri"] == post.post_id
        assert post.raw["post"]["cid"] == POST_CID
        assert post.raw["post"]["author"]["did"] == AUTHOR_DID
    assert [image["fullsize"] for image in image_post.raw["post"]["embed"]["images"]] == [
        f"{CDN}/{AUTHOR_DID}/img1@jpeg",
        f"{CDN}/{AUTHOR_DID}/img2@jpeg",
    ]
    assert video_post.raw["post"]["embed"]["playlist"] == PLAYLIST
    assert video_post.raw["post"]["embed"]["cid"] == VIDEO_CID
    assert video_post.raw["post"]["record"]["embed"]["video"]["ref"]["$link"] == VIDEO_CID
    # A stored copy without the library object maps to the same post.
    assert to_post(json.loads(json.dumps(video_post.raw))) == video_post


def test_fetch_feed_raw_keeps_repost_and_reply_context_and_binary_fields(server, platform):
    author = {"did": AUTHOR_DID, "handle": AUTHOR_HANDLE}
    item = feed_item("3kchild")
    item["post"]["labels"] = [
        {
            "src": AUTHOR_DID,
            "uri": post_uri("3kchild"),
            "val": "graphic-media",
            "cts": "2025-01-02T03:04:05Z",
            "sig": {"$bytes": "//79/A"},  # a binary signature (not valid text)
        }
    ]
    parent = {"$type": "app.bsky.feed.defs#postView", **feed_item("3kparent")["post"]}
    item["reply"] = {"root": parent, "parent": parent}
    item["reason"] = {
        "$type": "app.bsky.feed.defs#reasonRepost",
        "by": author,
        "indexedAt": "2025-01-03T00:00:00Z",
    }
    server.feed = [item]

    (post,) = platform.fetch_feed(1)

    assert post.post_id == post_uri("3kchild")  # the reposted post itself, not the repost
    stored = json.loads(json.dumps(post.raw))
    assert stored["reason"]["$type"] == "app.bsky.feed.defs#reasonRepost"
    assert stored["reply"]["parent"]["uri"] == post_uri("3kparent")
    assert stored["post"]["labels"][0]["sig"] == {"$bytes": "//79/A"}


def test_stored_raw_may_also_be_a_bare_post(platform):
    bare = feed_item("3kimage", embed=images_view(2))["post"]
    post = to_post(bare)
    assert (post.post_id, post.media_type, len(media_items(bare))) == (post_uri("3kimage"), "album", 2)
    assert to_post({"post": {"uri": "not an at-uri"}}) is None


def test_fetch_feed_reads_discover_by_default(server, platform):
    platform.fetch_feed(5)
    (call,) = server.feed_calls
    assert call.method == "get_feed"
    assert call.params == {"feed": DISCOVER_FEED, "limit": 5}
    assert call.kwargs == {}  # no Accept-Language unless asked for


def test_fetch_feed_following_reads_the_home_timeline(server, make_platform):
    adapter = make_platform(feed="following")
    adapter.login()
    server.feed = [feed_item("3ka"), feed_item("3kb")]

    posts = adapter.fetch_feed(2)

    assert [call.method for call in server.feed_calls] == ["get_timeline"]
    assert server.feed_calls[0].params == {"limit": 2}
    assert [post.post_id for post in posts] == [post_uri("3ka"), post_uri("3kb")]


def test_fetch_feed_custom_feed_and_language(server, make_platform):
    adapter = make_platform(feed=CUSTOM_FEED, language="de")
    adapter.login()
    adapter.fetch_feed(3)
    (call,) = server.feed_calls
    assert call.method == "get_feed"
    assert call.params == {"feed": CUSTOM_FEED, "limit": 3}
    assert call.kwargs == {"headers": {"Accept-Language": "de"}}


def test_fetch_feed_pages_until_limit_and_keeps_order(server, platform):
    server.feed = [feed_item(f"3k{n:03d}") for n in range(250)]

    posts = platform.fetch_feed(230)

    assert [post.post_id for post in posts] == [post_uri(f"3k{n:03d}") for n in range(230)]
    assert [call.params.get("limit") for call in server.feed_calls] == [100, 100, 30]
    assert [call.params.get("cursor") for call in server.feed_calls] == [None, "100", "200"]


def test_fetch_feed_stops_when_the_feed_ends(server, platform):
    server.feed = [feed_item("3ka"), feed_item("3kb"), feed_item("3kc")]
    server.page_cap = 2
    posts = platform.fetch_feed(10)
    assert [post.post_id for post in posts] == [post_uri("3ka"), post_uri("3kb"), post_uri("3kc")]
    assert len(server.feed_calls) == 2


def test_fetch_feed_removes_duplicates_and_refills(server, platform):
    order = ["3ka", "3kb", "3ka", "3kc", "3kb", "3kd", "3ke"]
    server.feed = [feed_item(rkey) for rkey in order]
    server.page_cap = 3

    posts = platform.fetch_feed(4)

    assert [post.post_id for post in posts] == [post_uri(rkey) for rkey in ("3ka", "3kb", "3kc", "3kd")]


def test_fetch_feed_gives_up_on_a_feed_that_only_repeats_itself(server, platform):
    server.respond = lambda params: ([feed_item("3ka")], "again")
    posts = platform.fetch_feed(5)
    assert [post.post_id for post in posts] == [post_uri("3ka")]
    assert len(server.feed_calls) == 1 + platform_module.EXTRA_PAGES


def test_fetch_feed_with_zero_limit_asks_nothing(server, platform):
    assert platform.fetch_feed(0) == []
    assert server.feed_calls == []


def test_fetch_feed_error_on_first_page_is_a_platform_error(server, platform):
    def unknown_feed(params):
        raise xrpc_error(BadRequestError, 400, "UnknownFeed", "feed not found")

    server.respond = unknown_feed
    with pytest.raises(PlatformError, match="UnknownFeed"):
        platform.fetch_feed(5)


def test_fetch_feed_keeps_posts_when_a_later_page_fails(server, platform):
    def flaky(params):
        if params.get("cursor"):
            raise xrpc_error(BadRequestError, 400, "InternalServerError", "try later")
        return [feed_item("3ka")], "next"

    server.respond = flaky
    assert [post.post_id for post in platform.fetch_feed(5)] == [post_uri("3ka")]


def test_fetch_feed_requires_login(server, make_platform):
    with pytest.raises(PlatformError, match="login"):
        make_platform().fetch_feed(5)


def test_fetch_feed_links_by_did_when_the_handle_is_invalid(server, platform):
    server.feed = [feed_item("3ka", handle="handle.invalid")]
    (post,) = platform.fetch_feed(1)
    assert post.author == AUTHOR_DID
    assert post.url == f"https://bsky.app/profile/{AUTHOR_DID}/post/3ka"


@pytest.mark.parametrize(
    ("embed", "expected", "media_count"),
    [
        (None, "text", 0),
        (images_view(1), "image", 1),
        (images_view(3), "album", 3),
        (video_view(), "video", 1),
        (gallery_view(1), "image", 1),
        (gallery_view(5), "album", 5),
        (link_card_view(), "text", 0),
        (quote_view(quoted_embeds=[images_view(2)]), "text", 0),
        (quote_with_media_view(images_view(1)), "image", 1),
        (quote_with_media_view(images_view(2)), "album", 2),
        (quote_with_media_view(video_view()), "video", 1),
        (quote_with_media_view(link_card_view()), "text", 0),
        ({"$type": "com.example.future#view", "something": "new"}, "text", 0),
    ],
)
def test_fetch_feed_media_types(server, platform, embed, expected, media_count):
    server.feed = [feed_item("3kmedia", embed=embed)]
    (post,) = platform.fetch_feed(1)
    assert post.media_type == expected
    assert len(media_items(post.raw)) == media_count


def test_requests_are_spaced_by_delay_seconds(server, make_platform, monkeypatch):
    class Clock:
        def __init__(self) -> None:
            self.now = 1000.0
            self.naps: list[float] = []

        def monotonic(self) -> float:
            return self.now

        def sleep(self, seconds: float) -> None:
            self.naps.append(seconds)
            self.now += seconds

    clock = Clock()
    monkeypatch.setattr(platform_module, "time", clock)
    server.feed = [feed_item("3ka"), feed_item("3kb")]
    server.page_cap = 1

    adapter = make_platform(delay_seconds=2)
    adapter.login()  # request 1: nothing to wait for
    posts = adapter.fetch_feed(2)  # requests 2 and 3
    clock.now += 60  # e.g. the classifier was busy: no extra wait needed
    adapter.engage(posts[0])  # request 4

    assert clock.naps == [2.0, 2.0]


# ---------------------------------------------------------------------------
# Media
# ---------------------------------------------------------------------------
def test_media_prefix_is_a_safe_file_name():
    assert media_prefix(post_uri("3kxyz")) == f"{PREFIX}_3kxyz"
    assert media_prefix(post_uri("3kxyz", "did:web:example.com")) == "did-web-example.com_3kxyz"
    for odd in ("at://did:plc:abc/app.bsky.feed.post/../..", "../../etc/passwd", "a b:c", ""):
        name = media_prefix(odd)
        assert name and not name.startswith(".") and not set(name) & set('/\\: "')


def test_download_text_post_returns_nothing(server, web, platform, dest):
    server.feed = [feed_item("3ktext"), feed_item("3klink", embed=link_card_view())]
    for post in platform.fetch_feed(2):
        assert platform.download_media(post, dest / "media") == []
    assert web.calls == []


def test_download_images_are_named_after_post_and_position(server, web, platform, tmp_path):
    album = images_view(2)
    album["images"][1]["fullsize"] = f"{CDN}/{AUTHOR_DID}/img2@png"
    server.feed = [feed_item("3kalbum", embed=album)]
    web.add(f"{CDN}/{AUTHOR_DID}/img1@jpeg", b"first-image")
    web.add(f"{CDN}/{AUTHOR_DID}/img2@png", b"second-image")
    folder = tmp_path / "media" / "not-created-yet"

    files = platform.download_media(platform.fetch_feed(1)[0], folder)

    assert files == [folder / f"{PREFIX}_3kalbum_1.jpg", folder / f"{PREFIX}_3kalbum_2.png"]
    assert [file.read_bytes() for file in files] == [b"first-image", b"second-image"]
    assert sorted(path.name for path in folder.iterdir()) == [file.name for file in files]  # no leftovers
    assert all(call.proxies is None for call in web.calls)


def test_download_album_is_all_or_nothing(server, web, platform, dest):
    server.feed = [feed_item("3kalbum", embed=images_view(2))]
    web.add(f"{CDN}/{AUTHOR_DID}/img1@jpeg", b"first-image")
    web.add(f"{CDN}/{AUTHOR_DID}/img2@jpeg", status=404)

    with pytest.raises(MediaDownloadError, match="HTTP 404"):
        platform.download_media(platform.fetch_feed(1)[0], dest)
    assert list(dest.iterdir()) == []


def test_download_video_fetches_the_original_file_from_the_authors_server(
    server, web, ffmpeg, platform, dest
):
    server.feed = [feed_item("3kvideo", embed=video_view(), record_embed=video_record())]
    web.add_author_server()
    web.add(f"{AUTHOR_PDS}/xrpc/com.atproto.sync.getBlob", b"original-mp4")

    files = platform.download_media(platform.fetch_feed(1)[0], dest)

    assert files == [dest / f"{PREFIX}_3kvideo_1.mp4"]
    assert files[0].read_bytes() == b"original-mp4"
    assert web.urls == [f"https://plc.directory/{AUTHOR_DID}", f"{AUTHOR_PDS}/xrpc/com.atproto.sync.getBlob"]
    assert web.calls[1].params == {"did": AUTHOR_DID, "cid": VIDEO_CID}
    assert ffmpeg.runs == []  # no extra tool needed

    # A second video of the same author does not look the server up again.
    platform.download_media(as_stored(feed_item("3kother", embed=video_view())), dest)
    assert web.urls.count(f"https://plc.directory/{AUTHOR_DID}") == 1


def test_download_video_inside_a_quote_post(server, web, platform, dest):
    record_embed = {"$type": "app.bsky.embed.recordWithMedia", "media": video_record()}
    item = feed_item("3kquote", embed=quote_with_media_view(video_view()))
    item["post"]["record"]["embed"] = record_embed  # kept as plain JSON (not sent through the library)
    web.add_author_server()
    web.add(f"{AUTHOR_PDS}/xrpc/com.atproto.sync.getBlob", b"original-mp4")

    files = platform.download_media(as_stored(item), dest)

    assert [file.name for file in files] == [f"{PREFIX}_3kquote_1.mp4"]


def test_download_video_of_a_did_web_author(web, server, platform, dest):
    did = "did:web:video.example.org"
    item = feed_item("3kweb", embed=video_view())
    item["post"]["uri"] = post_uri("3kweb", did)
    item["post"]["author"]["did"] = did
    service = {"id": f"{did}#atproto_pds", "type": "AtprotoPersonalDataServer", "serviceEndpoint": AUTHOR_PDS}
    web.add("https://video.example.org/.well-known/did.json", data={"id": did, "service": [service]})
    web.add(f"{AUTHOR_PDS}/xrpc/com.atproto.sync.getBlob", b"original-mp4")

    files = platform.download_media(as_stored(item), dest)

    assert [file.name for file in files] == ["did-web-video.example.org_3kweb_1.mp4"]


def test_download_video_falls_back_to_the_stream_with_ffmpeg(server, web, ffmpeg, platform, dest):
    server.feed = [feed_item("3kvideo", embed=video_view(), record_embed=video_record())]
    web.add_author_server()
    web.add(f"{AUTHOR_PDS}/xrpc/com.atproto.sync.getBlob", status=400)

    files = platform.download_media(platform.fetch_feed(1)[0], dest)

    assert files == [dest / f"{PREFIX}_3kvideo_1.mp4"]
    assert files[0].read_bytes() == b"hls-video"
    (run,) = ffmpeg.runs
    assert run.command[0] == "/fake/bin/ffmpeg"
    assert run.command[run.command.index("-i") + 1] == PLAYLIST
    assert run.timeout and run.env is None
    assert [path.name for path in dest.iterdir()] == [files[0].name]  # no temporary files left


def test_download_video_without_ffmpeg_explains_what_to_install(server, web, ffmpeg, platform, dest):
    server.feed = [feed_item("3kvideo", embed=video_view(), record_embed=video_record())]
    web.add(f"https://plc.directory/{AUTHOR_DID}", status=404)  # original file cannot be located
    ffmpeg.installed = False

    with pytest.raises(MediaDownloadError) as error:
        platform.download_media(platform.fetch_feed(1)[0], dest)

    assert "ffmpeg" in str(error.value) and "nstall" in str(error.value)
    assert "HTTP 404" in str(error.value)  # ...and why the direct download did not work
    assert list(dest.iterdir()) == []


def test_download_video_reports_ffmpeg_failure(server, web, ffmpeg, platform, dest):
    web.add(f"https://plc.directory/{AUTHOR_DID}", data={"id": AUTHOR_DID, "service": []})
    ffmpeg.fails = True
    with pytest.raises(MediaDownloadError, match="Server returned 404 Not Found"):
        platform.download_media(as_stored(feed_item("3kvideo", embed=video_view())), dest)
    assert list(dest.iterdir()) == []


def test_download_video_stream_respects_the_proxy(server, web, ffmpeg, make_platform, dest):
    post = as_stored(feed_item("3kvideo", embed=video_view()))
    web.add(f"https://plc.directory/{AUTHOR_DID}", status=500)

    http_proxy = "http://user:proxy-secret@proxy.example.com:8080"
    make_platform(env={"BLUESKY_PROXY": http_proxy}).download_media(post, dest)
    assert ffmpeg.runs[0].env["http_proxy"] == http_proxy
    assert http_proxy not in ffmpeg.runs[0].command  # not visible in the process list

    # If ffmpeg complains about the proxy, its address and password stay out of the message.
    ffmpeg.fails = True
    ffmpeg.error_output = f"Connection to {http_proxy} failed".encode()
    with pytest.raises(MediaDownloadError) as error:
        make_platform(env={"BLUESKY_PROXY": http_proxy}).download_media(post, dest)
    assert "proxy-secret" not in str(error.value) and "***" in str(error.value)

    ffmpeg.fails = False
    ffmpeg.runs.clear()
    socks = make_platform(env={"BLUESKY_PROXY": "socks5://proxy.example.com:1080"})
    with pytest.raises(MediaDownloadError, match="proxy"):
        socks.download_media(post, dest / "socks")
    assert ffmpeg.runs == []  # never fetched around the proxy


def test_download_refuses_links_that_are_not_web_addresses(server, web, ffmpeg, platform, dest):
    image = feed_item("3kimage", embed=images_view(1))
    image["post"]["embed"]["images"][0]["fullsize"] = "file:///etc/hosts"
    video = feed_item("3kvideo", embed=video_view())
    video["post"]["embed"]["playlist"] = "file:///etc/hosts"
    web.add(f"https://plc.directory/{AUTHOR_DID}", status=404)

    for item in (image, video):
        with pytest.raises(MediaDownloadError):
            platform.download_media(as_stored(item), dest)
    assert ffmpeg.runs == [] and list(dest.iterdir()) == []


def test_download_works_for_stored_posts_without_login(server, web, make_platform, dest):
    stored = as_stored(feed_item("3kimage", embed=images_view(1)))
    web.add(f"{CDN}/{AUTHOR_DID}/img1@jpeg", b"jpeg-bytes")

    files = make_platform().download_media(stored, dest)  # handle=None, never logged in

    assert [file.name for file in files] == [f"{PREFIX}_3kimage_1.jpg"]
    assert server.logins == []


# ---------------------------------------------------------------------------
# Engagement
# ---------------------------------------------------------------------------
def test_engage_likes_the_post(server, platform):
    server.feed = [feed_item("3ka")]
    (post,) = platform.fetch_feed(1)
    assert platform.engage(post) == ["like"]
    assert server.likes == [(post_uri("3ka"), POST_CID)]


def test_engage_works_for_stored_posts_without_handle(server, platform):
    stored = as_stored(feed_item("3ka"))
    assert stored.handle is None
    assert platform.engage(stored) == ["like"]
    assert server.likes == [(post_uri("3ka"), POST_CID)]


def test_engage_does_not_like_twice(server, platform):
    liked = {"like": f"at://{PUPPET_DID}/app.bsky.feed.like/3kold"}
    server.feed = [feed_item("3ka", viewer=liked)]
    (post,) = platform.fetch_feed(1)
    assert platform.engage(post) == []
    assert server.likes == []


def test_engage_only_ever_likes(server, platform):
    # The fake client offers no other action, so anything but a like would fail here ...
    client = server.clients[-1]
    assert not any(hasattr(client, action) for action in ("repost", "follow", "send_post", "mute"))
    assert platform.engage(as_stored(feed_item("3ka"))) == ["like"]
    # ... and the adapter's code does not mention the library's active functions at all.
    source = Path(platform_module.__file__).read_text(encoding="utf-8")
    for forbidden in ("repost(", "follow(", "send_post", "send_image", "send_video", "delete_post", ".chat"):
        assert forbidden not in source


def test_engage_errors_are_platform_errors(server, platform, make_platform):
    server.like_error = xrpc_error(BadRequestError, 400, "InvalidRequest", "record not found")
    with pytest.raises(PlatformError, match="InvalidRequest"):
        platform.engage(as_stored(feed_item("3ka")))

    without_cid = feed_item("3ka")
    del without_cid["post"]["cid"]
    with pytest.raises(PlatformError, match="cid"):
        platform.engage(as_stored(without_cid))

    with pytest.raises(PlatformError, match="login"):
        make_platform().engage(as_stored(feed_item("3ka")))


# ---------------------------------------------------------------------------
# The real atproto client against an in-process fake server
# ---------------------------------------------------------------------------
def test_real_atproto_client_end_to_end(monkeypatch, make_platform, make_settings, make_puppet):
    """Guards against the atproto library changing a method or signature the adapter relies on.

    The genuine ``atproto.Client`` is used; only its HTTP transport is replaced
    by a function, so no connection is ever opened.
    """
    httpx = pytest.importorskip("httpx")
    seen: list[types.SimpleNamespace] = []

    def token() -> str:
        """A made-up, unsigned login token in the usual three-part format, valid until the year 2100."""

        def part(data: dict) -> str:
            return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()

        return f"{part({'alg': 'none'})}.{part({'sub': PUPPET_DID, 'exp': 4102444800})}.c2ln"

    def answer(request):
        method = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content) if request.content else None
        call = types.SimpleNamespace(method=method, params=dict(request.url.params), body=body)
        call.headers = request.headers
        seen.append(call)
        if method == "com.atproto.server.createSession":
            if body != {"identifier": HANDLE, "password": APP_PASSWORD}:
                return httpx.Response(401, json={"error": "AuthenticationRequired", "message": "Invalid"})
            session = {"accessJwt": token(), "refreshJwt": token(), "handle": HANDLE, "did": PUPPET_DID}
            return httpx.Response(200, json=session)
        if method == "app.bsky.actor.getProfile":
            return httpx.Response(200, json={"did": PUPPET_DID, "handle": HANDLE})
        if method in ("app.bsky.feed.getFeed", "app.bsky.feed.getTimeline"):
            return httpx.Response(200, json={"feed": [feed_item("3kimage", embed=images_view(1))]})
        if method == "com.atproto.repo.createRecord":
            like = {"uri": f"at://{PUPPET_DID}/app.bsky.feed.like/3klike", "cid": "bafyfakelikecid"}
            return httpx.Response(200, json=like)
        return httpx.Response(404, json={"error": "MethodNotImplemented", "message": method})

    real_request = atproto.Request
    monkeypatch.setattr(
        atproto, "Request", lambda **kwargs: real_request(transport=httpx.MockTransport(answer), **kwargs)
    )

    adapter = make_platform(language="de")
    adapter.login()
    (post,) = adapter.fetch_feed(1)
    assert adapter.engage(post) == ["like"]
    adapter.close()

    assert [call.method for call in seen] == [
        "com.atproto.server.createSession",
        "app.bsky.actor.getProfile",
        "app.bsky.feed.getFeed",
        "com.atproto.repo.createRecord",
    ]
    assert seen[2].params == {"feed": DISCOVER_FEED, "limit": "1"}
    assert seen[2].headers["accept-language"] == "de"
    assert seen[2].headers["authorization"].startswith("Bearer ")
    like = seen[3].body
    assert like["collection"] == "app.bsky.feed.like" and like["repo"] == PUPPET_DID
    assert like["record"]["subject"] == {
        "$type": "com.atproto.repo.strongRef",
        "uri": post_uri("3kimage"),
        "cid": POST_CID,
    }
    assert (post.media_type, post.author) == ("image", AUTHOR_HANDLE)

    # A second run restores the saved session instead of sending the password again.
    seen.clear()
    following = make_platform(feed="following")
    following.login()
    following.fetch_feed(1)
    following.close()
    assert [call.method for call in seen] == ["app.bsky.actor.getProfile", "app.bsky.feed.getTimeline"]

    # A wrong password is reported as a LoginError by the real library's error type, too.
    adapter.session_file("session.txt").unlink()
    wrong = make_settings(BLUESKY_HANDLE=HANDLE, BLUESKY_APP_PASSWORD="wxyz-wxyz-wxyz-wxyz")
    with pytest.raises(LoginError, match="BLUESKY_APP_PASSWORD"):
        BlueskyPlatform(make_puppet("bluesky"), wrong).login()
