"""Tests for the TikTok adapter.

TikAPI, yt-dlp and ``requests`` are replaced by fakes: no test reaches the
network, uses a real account or waits. All keys and addresses are made up.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
import tikapi
import tikapi.api
import yt_dlp

from soap.config import ConfigError
from soap.models import MEDIA_ALBUM, MEDIA_IMAGE, MEDIA_VIDEO, Post
from soap.platforms import get_platform_class
from soap.platforms.base import LoginError, MediaDownloadError, PlatformError
from soap.platforms.tiktok import TikTokPlatform, media
from soap.platforms.tiktok.platform import TikTokOptions

API_KEY = "FakeApiKey0000000000"
ACCOUNT_KEY = "FakeAccountKey000000"
PROXY = "http://proxyuser:proxy-secret@proxy.invalid:8080"
SECRETS = (API_KEY, ACCOUNT_KEY, PROXY, "proxy-secret")

POST_ID = "7300000000000000001"
REAL_YOUTUBE_DL = yt_dlp.YoutubeDL


# ---------------------------------------------------------------------------
# Safety net and fakes
# ---------------------------------------------------------------------------
class NetworkUsed(BaseException):
    """Not an ``Exception`` on purpose: the adapter must not be able to swallow it."""


@pytest.fixture(autouse=True)
def sleeps(monkeypatch) -> list[float]:
    """Block the network and the clock for every test. Returns the recorded waits."""

    def refuse(*args, **kwargs):
        raise NetworkUsed("a test tried to reach the network")

    monkeypatch.setattr(requests.Session, "request", refuse)
    monkeypatch.setattr(yt_dlp, "YoutubeDL", refuse)
    waits: list[float] = []
    monkeypatch.setattr("time.sleep", waits.append)
    return waits


def api_error(message: str = "TikAPI refused the request", status: int = 403) -> Exception:
    """An error as the tikapi library raises it for a failed request."""
    error = tikapi.ResponseException(message)
    error.response = SimpleNamespace(status_code=status)
    return error


class FakeResponse:
    def __init__(self, body: dict) -> None:
        self._body = body

    def json(self) -> dict:
        return self._body

    def raise_for_status(self) -> None:
        pass


class FakeUser:
    """Stands in for the object ``TikAPI(key).user(accountKey=...)`` returns and records all calls."""

    def __init__(self, pages=(), comments=(), failing=()) -> None:
        self.calls: list[tuple[str, dict]] = []
        self._pages = list(pages)
        self._failing = set(failing)
        self.posts = SimpleNamespace(
            explore=self._endpoint("explore", self._next_page),
            followingPosts=self._endpoint("followingPosts", self._next_page),
            like=self._endpoint("like", dict),
            comments=SimpleNamespace(
                list=self._endpoint("comments.list", lambda: {"comments": list(comments)}),
                like=self._endpoint("comments.like", dict),
            ),
        )

    def _endpoint(self, name: str, answer):
        def call(**params):
            self.calls.append((name, params))
            if name in self._failing:
                raise api_error(f"refused, key was {API_KEY}")
            return FakeResponse(answer())

        return call

    def _next_page(self) -> dict:
        return self._pages.pop(0) if self._pages else {"itemList": []}

    def names(self) -> list[str]:
        return [name for name, _ in self.calls]


def video_item(post_id: str | int = POST_ID, **changes) -> dict:
    """A feed item shaped like the ones TikAPI returns (made-up content)."""
    item = {
        "id": post_id,
        "desc": "A kitten discovers snow #cats",
        "createTime": 1700000000,
        "isAd": False,
        "author": {"id": "111", "uniqueId": "kitten.fan_1", "nickname": "Kitten Fan"},
        "stats": {"diggCount": 1200, "commentCount": 34, "playCount": 56000, "shareCount": 7},
        "video": {
            "duration": 12,
            "format": "mp4",
            "downloadAddr": f"https://media.invalid/download/{post_id}",
            "playAddr": f"https://media.invalid/play/{post_id}",
        },
        "music": {"id": "222", "title": "original sound"},
    }
    item.update(changes)
    return item


def photo_item(post_id: str = "7300000000000000009", pictures: int = 2) -> dict:
    """A photo post: every picture has a dead first link and a working second one."""
    host = "https://media.invalid"
    images = [
        {"imageURL": {"urlList": [f"{host}/broken/{n}.jpeg", f"{host}/photo/{n}.jpeg?x=1"]}}
        for n in range(1, pictures + 1)
    ]
    return video_item(post_id, video={"duration": 0}, imagePost={"images": images})


def feed(*items: dict, **extra) -> dict:
    return {"itemList": list(items), **extra}


@pytest.fixture
def make_platform(make_settings, make_puppet, monkeypatch):
    """Factory: a TikTok adapter with fake keys; logged in to ``user`` if one is given."""

    def _make(user: FakeUser | None = None, options: dict | None = None, **env: str) -> TikTokPlatform:
        env = {"TIKAPI_KEY": API_KEY, "TIKTOK_ACCOUNT_KEY": ACCOUNT_KEY, **env}
        puppet = make_puppet("tiktok", options={"delay_seconds": 0, **(options or {})})
        platform = TikTokPlatform(puppet, make_settings(**env))
        if user is not None:
            monkeypatch.setattr(tikapi, "TikAPI", lambda api_key: SimpleNamespace(user=lambda **kwargs: user))
            platform.login()
        return platform

    return _make


@pytest.fixture
def ytdlp(monkeypatch) -> SimpleNamespace:
    """Replace ``yt_dlp.YoutubeDL``. Set ``ytdlp.fails = True`` to make every download fail."""
    state = SimpleNamespace(options=[], urls=[], fails=False)

    class FakeYoutubeDL:
        def __init__(self, options: dict) -> None:
            self.options = options
            state.options.append(options)

        def __enter__(self):
            return self

        def __exit__(self, *exc_info) -> bool:
            return False

        def download(self, urls: list[str]) -> int:
            state.urls.extend(urls)
            if state.fails:
                self.options["logger"].error(f"ERROR: proxy {PROXY} gave up")
                raise yt_dlp.utils.DownloadError(f"video unavailable through {PROXY}")
            name = self.options["outtmpl"]["default"].replace("%(ext)s", "mp4")
            (Path(self.options["paths"]["home"]) / name).write_bytes(b"video from yt-dlp")
            return 0

    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYoutubeDL)
    return state


@pytest.fixture
def downloads(monkeypatch) -> list[SimpleNamespace]:
    """Replace ``requests.get``. Links containing ``broken`` answer with HTTP 403."""
    calls: list[SimpleNamespace] = []

    class FakeDownload:
        def __init__(self, url: str) -> None:
            self.status_code = 403 if "broken" in url else 200
            self.headers = {"Content-Type": "text/html" if "webpage" in url else "video/mp4"}
            self._data = f"bytes of {url}".encode()

        def __enter__(self):
            return self

        def __exit__(self, *exc_info) -> bool:
            return False

        def iter_content(self, chunk_size: int = 1):
            yield self._data[:5]
            yield self._data[5:]

    def get(url: str, **kwargs) -> FakeDownload:
        calls.append(SimpleNamespace(url=url, **kwargs))
        return FakeDownload(url)

    monkeypatch.setattr(requests, "get", get)
    return calls


@pytest.fixture
def dest(tmp_path: Path) -> Path:
    """A download folder that does not exist yet."""
    return tmp_path / "downloads" / "tiktok"


def stored_post(item: dict | None = None) -> Post:
    """A post as the pipeline hands it over after a restart: no ``handle``."""
    item = video_item() if item is None else item
    return Post(platform="tiktok", post_id=str(item["id"]), raw=item)


# ---------------------------------------------------------------------------
# check() and options
# ---------------------------------------------------------------------------
def test_is_registered():
    assert get_platform_class("tiktok") is TikTokPlatform
    assert TikTokPlatform.name == "tiktok"
    assert TikTokPlatform.required_packages == ("tikapi", "yt_dlp")


def test_check_reports_missing_key_and_credential(make_settings, make_puppet):
    problems = TikTokPlatform.check(make_puppet("tiktok"), make_settings())

    assert "TIKAPI_KEY is missing in .env" in problems
    assert "TIKTOK_ACCOUNT_KEY is missing in .env" in problems


def test_check_uses_the_account_prefix_of_the_puppet(make_settings, make_puppet):
    settings = make_settings(TIKAPI_KEY=API_KEY, TIKTOK_ACCOUNT_KEY=ACCOUNT_KEY)

    assert TikTokPlatform.check(make_puppet("tiktok"), settings) == []
    assert TikTokPlatform.check(make_puppet("tiktok", account="TIKTOK_2"), settings) == [
        "TIKTOK_2_ACCOUNT_KEY is missing in .env"
    ]


def test_check_reports_a_malformed_key_without_showing_it(make_settings, make_puppet):
    settings = make_settings(TIKAPI_KEY="paste-your-key-here", TIKTOK_ACCOUNT_KEY=ACCOUNT_KEY)

    problems = TikTokPlatform.check(make_puppet("tiktok"), settings)

    assert len(problems) == 1
    assert problems[0].startswith("TIKAPI_KEY in .env does not look like a TikAPI key")
    assert "paste-your-key-here" not in problems[0]


@pytest.mark.parametrize(
    ("options", "word"),
    [
        ({"feed": "for_you"}, "feed"),
        ({"like_comments": -1}, "like_comments"),
        ({"like_comments": 31}, "like_comments"),
        ({"like_comments": "many"}, "like_comments"),
        ({"like_comments": True}, "like_comments"),
        ({"delay_seconds": -1}, "delay_seconds"),
        ({"delay_seconds": "soon"}, "delay_seconds"),
    ],
)
def test_invalid_options_are_reported(make_settings, make_puppet, options, word):
    settings = make_settings(TIKAPI_KEY=API_KEY, TIKTOK_ACCOUNT_KEY=ACCOUNT_KEY)
    puppet = make_puppet("tiktok", options=options)

    problems = TikTokPlatform.check(puppet, settings)

    assert len(problems) == 1 and word in problems[0]
    with pytest.raises(ConfigError, match=word):
        TikTokPlatform(puppet, settings)


def test_default_options_reproduce_the_original_behaviour(make_settings, make_puppet):
    platform = TikTokPlatform(make_puppet("tiktok"), make_settings())

    assert platform.options == TikTokOptions(feed="explore", like_comments=0, delay_seconds=1.0)


# ---------------------------------------------------------------------------
# login()
# ---------------------------------------------------------------------------
def test_login_creates_the_client_from_the_keys(make_platform, monkeypatch):
    seen = {}

    def fake_tikapi(api_key):
        seen["api_key"] = api_key
        return SimpleNamespace(user=lambda **kwargs: seen.update(user=kwargs) or "the user")

    monkeypatch.setattr(tikapi, "TikAPI", fake_tikapi)
    platform = make_platform()

    platform.login()

    assert seen == {"api_key": API_KEY, "user": {"accountKey": ACCOUNT_KEY}}


def test_login_gives_the_proxy_to_the_client_and_leaves_the_environment_alone(make_platform, monkeypatch):
    seen = {}
    client = SimpleNamespace(user=lambda **kwargs: seen.update(kwargs))
    monkeypatch.setattr(tikapi, "TikAPI", lambda api_key: client)
    environment = dict(os.environ)

    make_platform(TIKTOK_PROXY=PROXY).login()

    assert seen["__options__"] == {"proxies": {"http": PROXY, "https": PROXY}}
    assert dict(os.environ) == environment


def test_login_sends_no_request(make_platform):
    make_platform().login()  # the real tikapi library; the safety net would catch any request


@pytest.mark.parametrize("missing", ["TIKAPI_KEY", "TIKTOK_ACCOUNT_KEY"])
def test_login_fails_when_a_key_is_missing(make_platform, missing):
    platform = make_platform(**{missing: ""})

    with pytest.raises(LoginError, match=missing) as failure:
        platform.login()

    assert not any(secret in str(failure.value) for secret in SECRETS)


def test_login_fails_for_a_malformed_key_without_showing_it(make_platform):
    platform = make_platform(TIKTOK_ACCOUNT_KEY="wrong key!")

    with pytest.raises(LoginError, match="TIKTOK_ACCOUNT_KEY") as failure:
        platform.login()

    assert "wrong key!" not in str(failure.value)


def test_login_error_never_contains_secrets(make_platform, monkeypatch):
    def broken_tikapi(api_key):
        raise RuntimeError(f"cannot start with {api_key} and {ACCOUNT_KEY} via {PROXY}")

    monkeypatch.setattr(tikapi, "TikAPI", broken_tikapi)
    platform = make_platform(TIKTOK_PROXY=PROXY)

    with pytest.raises(LoginError, match="Could not create the TikAPI client") as failure:
        platform.login()

    assert not any(secret in str(failure.value) for secret in SECRETS)
    assert failure.value.__cause__ is None and failure.value.__suppress_context__


def test_feed_and_engagement_need_a_login(make_platform):
    platform = make_platform()

    with pytest.raises(PlatformError, match="login"):
        platform.fetch_feed(5)
    with pytest.raises(PlatformError, match="login"):
        platform.engage(stored_post())


# ---------------------------------------------------------------------------
# fetch_feed()
# ---------------------------------------------------------------------------
def test_fetch_feed_maps_an_item_to_a_post(make_platform):
    item = video_item()
    user = FakeUser(pages=[feed(item)])

    [post] = make_platform(user).fetch_feed(10)

    assert user.calls == [("explore", {"count": 10})]
    assert post.platform == "tiktok"
    assert post.post_id == POST_ID
    assert post.url == f"https://www.tiktok.com/@kitten.fan_1/video/{POST_ID}"
    assert post.author == "kitten.fan_1"
    assert post.text == "A kitten discovers snow #cats"
    assert post.media_type == MEDIA_VIDEO
    assert post.created_at == "2023-11-14T22:13:20+00:00"
    assert (post.like_count, post.comment_count, post.view_count, post.share_count) == (1200, 34, 56000, 7)
    assert post.is_ad is False
    assert post.raw == item
    assert post.handle is None


def test_fetch_feed_keeps_order_respects_limit_and_skips_items_without_id(make_platform, sleeps):
    items = [video_item("101"), {"desc": "no id"}, video_item(102), video_item(""), video_item("103")]
    user = FakeUser(pages=[feed(*items)])

    posts = make_platform(user).fetch_feed(2)

    assert [post.post_id for post in posts] == ["101", "102"]
    assert user.calls == [("explore", {"count": 2})]
    assert sleeps == []


def test_fetch_feed_raw_is_the_complete_json_serialisable_item(make_platform):
    item = video_item(extra={"nested": [1, 2, {"deep": None}]})
    link_headers = {"$other": {"videoLinkHeaders": {"Cookie": "tt_chain_token=made-up"}}}
    user = FakeUser(pages=[feed(item, **link_headers)])

    [post] = make_platform(user).fetch_feed(1)

    assert json.loads(json.dumps(post.raw)) == item
    # The download headers TikAPI recommends can hold cookies: memory only, never part of ``raw``.
    assert post.handle == {"video_link_headers": {"Cookie": "tt_chain_token=made-up"}}
    assert "made-up" not in json.dumps(post.raw)


def test_fetch_feed_handles_sparse_items(make_platform):
    sparse = {"id": 55, "author": {"nickname": "Only A Nickname"}, "isAd": True}
    user = FakeUser(pages=[feed(sparse)])

    [post] = make_platform(user).fetch_feed(5)

    assert post.post_id == "55"
    assert post.author == "Only A Nickname"
    assert post.url == "https://www.tiktok.com/@_/video/55"
    assert post.is_ad is True
    assert (post.text, post.created_at, post.like_count, post.view_count) == (None, None, None, None)


def test_fetch_feed_recognises_photo_posts(make_platform):
    user = FakeUser(pages=[feed(photo_item("1", pictures=3), photo_item("2", pictures=1), video_item("3"))])

    posts = make_platform(user).fetch_feed(5)

    assert [post.media_type for post in posts] == [MEDIA_ALBUM, MEDIA_IMAGE, MEDIA_VIDEO]


def test_fetch_feed_asks_for_more_when_the_limit_exceeds_one_page(make_platform):
    first = feed(*[video_item(str(n)) for n in range(30)])
    second = feed(*[video_item(str(n)) for n in range(25, 45)])  # overlaps with the first page
    user = FakeUser(pages=[first, second])

    posts = make_platform(user).fetch_feed(40)

    assert user.calls == [("explore", {"count": 30}), ("explore", {"count": 10})]
    assert [post.post_id for post in posts] == [str(n) for n in range(40)]


def test_fetch_feed_sends_one_request_per_page_and_stops_when_nothing_is_new(make_platform):
    page = feed(video_item("1"), video_item("2"))

    short_page = FakeUser(pages=[page, page])
    assert len(make_platform(short_page).fetch_feed(10)) == 2
    assert short_page.calls == [("explore", {"count": 10})]  # a short answer is not topped up

    repeating = FakeUser(pages=[page, page, page])
    assert [post.post_id for post in make_platform(repeating).fetch_feed(90)] == ["1", "2"]
    assert repeating.calls == [("explore", {"count": 30}), ("explore", {"count": 30})]


def test_fetch_feed_can_read_the_following_feed(make_platform):
    first = feed(*[video_item(str(n)) for n in range(30)], hasMore=True, cursor=1700000000000)
    second = feed(video_item("30"), video_item("31"), hasMore=False)
    user = FakeUser(pages=[first, second])

    posts = make_platform(user, options={"feed": "following"}).fetch_feed(35)

    assert user.calls == [
        ("followingPosts", {"count": 30, "cursor": None}),
        ("followingPosts", {"count": 5, "cursor": "1700000000000"}),
    ]
    assert len(posts) == 32


def test_fetch_feed_with_limit_zero_sends_nothing(make_platform):
    user = FakeUser(pages=[feed(video_item())])

    assert make_platform(user).fetch_feed(0) == []
    assert user.calls == []


def test_fetch_feed_error_is_a_platform_error_without_secrets(make_platform):
    platform = make_platform(FakeUser(failing={"explore"}))

    with pytest.raises(PlatformError, match="HTTP 403") as failure:
        platform.fetch_feed(5)

    assert not any(secret in str(failure.value) for secret in SECRETS)
    assert not isinstance(failure.value, LoginError)


# ---------------------------------------------------------------------------
# download_media()
# ---------------------------------------------------------------------------
def test_download_uses_ytdlp_and_names_the_file_after_the_post(make_platform, ytdlp, dest):
    user = FakeUser(pages=[feed(video_item())])
    platform = make_platform(user)
    [post] = platform.fetch_feed(1)

    files = platform.download_media(post, dest)

    assert files == [dest / f"{POST_ID}.mp4"]
    assert files[0].read_bytes() == b"video from yt-dlp"
    assert ytdlp.urls == [f"https://www.tiktok.com/@kitten.fan_1/video/{POST_ID}"]
    [options] = ytdlp.options
    assert options["noplaylist"] is True and options["quiet"] is True
    assert "cookiesfrombrowser" not in options and "cookiefile" not in options
    assert "proxy" not in options


def test_download_works_for_a_stored_post_without_handle_or_login(make_platform, ytdlp, dest):
    post = stored_post()
    assert post.handle is None and post.url is None

    files = make_platform().download_media(post, dest)

    assert [path.name for path in files] == [f"{POST_ID}.mp4"]
    assert ytdlp.urls == [f"https://www.tiktok.com/@kitten.fan_1/video/{POST_ID}"]


def test_download_gives_the_proxy_to_ytdlp(make_platform, ytdlp, dest):
    make_platform(SOAP_PROXY=PROXY).download_media(stored_post(), dest)

    assert ytdlp.options[0]["proxy"] == PROXY


def test_download_reuses_a_file_that_is_already_there(make_platform, ytdlp, dest):
    dest.mkdir(parents=True)
    existing = dest / f"{POST_ID}.mp4"
    existing.write_bytes(b"downloaded earlier")
    (dest / f"{POST_ID}.webm.part").write_bytes(b"unfinished")

    assert make_platform().download_media(stored_post(), dest) == [existing]
    assert ytdlp.urls == []


def test_download_falls_back_to_the_direct_link(make_platform, ytdlp, downloads, dest):
    ytdlp.fails = True

    files = make_platform().download_media(stored_post(), dest)

    assert files == [dest / f"{POST_ID}.mp4"]
    assert files[0].read_bytes() == f"bytes of https://media.invalid/download/{POST_ID}".encode()
    [request] = downloads
    assert request.headers["Referer"] == f"https://www.tiktok.com/@kitten.fan_1/video/{POST_ID}"
    assert request.headers["User-Agent"].startswith("Mozilla/")
    assert request.proxies is None and request.stream is True and request.timeout > 0
    assert [path.name for path in dest.iterdir()] == [f"{POST_ID}.mp4"]


def test_fallback_uses_the_proxy_and_the_headers_tikapi_recommends(make_platform, ytdlp, downloads, dest):
    ytdlp.fails = True
    link_headers = {"$other": {"videoLinkHeaders": {"Cookie": "tt_chain_token=made-up", "Origin": 1}}}
    platform = make_platform(FakeUser(pages=[feed(video_item(), **link_headers)]), TIKTOK_PROXY=PROXY)
    [post] = platform.fetch_feed(1)

    platform.download_media(post, dest)

    [request] = downloads
    assert request.headers["Cookie"] == "tt_chain_token=made-up"
    assert request.headers["Origin"] == "1"
    assert request.proxies == {"http": PROXY, "https": PROXY}


def test_fallback_tries_the_play_link_when_the_download_link_fails(make_platform, ytdlp, downloads, dest):
    ytdlp.fails = True
    links = {"downloadAddr": "https://media.invalid/broken/video", "playAddr": "https://media.invalid/play/v"}

    files = make_platform().download_media(stored_post(video_item(video=links)), dest)

    assert [request.url for request in downloads] == list(links.values())
    assert files[0].read_bytes() == b"bytes of https://media.invalid/play/v"


def test_failed_download_is_reported_and_leaves_no_files(make_platform, ytdlp, downloads, dest, caplog):
    ytdlp.fails = True
    caplog.set_level(logging.DEBUG)
    links = {"downloadAddr": "https://media.invalid/broken/a", "playAddr": "https://media.invalid/webpage"}
    post = stored_post(video_item(video=links))

    with pytest.raises(MediaDownloadError, match=POST_ID) as failure:
        make_platform(TIKTOK_PROXY=PROXY).download_media(post, dest)

    message = str(failure.value)
    assert "yt-dlp" in message and "HTTP 403" in message and "text/html" in message
    assert not any(secret in message + caplog.text for secret in SECRETS)
    assert "yt-dlp:" in caplog.text  # yt-dlp's own output went to the log, not to the terminal
    assert list(dest.iterdir()) == []


def test_download_without_any_stored_link_fails_cleanly(make_platform, ytdlp, dest):
    ytdlp.fails = True
    post = Post(platform="tiktok", post_id=POST_ID)

    with pytest.raises(MediaDownloadError, match="no direct video link"):
        make_platform().download_media(post, dest)

    assert ytdlp.urls == [f"https://www.tiktok.com/@_/video/{POST_ID}"]


def test_download_refuses_an_id_that_is_not_a_tiktok_id(make_platform, ytdlp, dest):
    post = Post(platform="tiktok", post_id="../outside")

    with pytest.raises(MediaDownloadError, match="not a TikTok post id"):
        make_platform().download_media(post, dest)

    assert ytdlp.urls == [] and not dest.exists()


def test_download_saves_the_pictures_of_a_photo_post(make_platform, downloads, dest):
    post = stored_post(photo_item(pictures=2))  # yt-dlp is not faked here: it must not be used

    files = make_platform().download_media(post, dest)

    assert [path.name for path in files] == ["7300000000000000009_01.jpeg", "7300000000000000009_02.jpeg"]
    assert files[1].read_bytes() == b"bytes of https://media.invalid/photo/2.jpeg?x=1"
    assert [request.url.split("/")[3] for request in downloads] == ["broken", "photo", "broken", "photo"]


def test_download_of_a_photo_post_fails_when_no_picture_can_be_fetched(make_platform, downloads, dest):
    item = photo_item()
    item["imagePost"]["images"] = [{"imageURL": {"urlList": ["https://media.invalid/broken/1.jpeg"]}}, {}]

    with pytest.raises(MediaDownloadError, match="pictures of TikTok post 7300000000000000009"):
        make_platform().download_media(stored_post(item), dest)

    assert list(dest.iterdir()) == []


def test_ytdlp_options_are_accepted_by_the_installed_ytdlp(tmp_path):
    options = media.ytdlp_options(POST_ID, tmp_path, proxy="http://proxy.invalid:8080")

    with REAL_YOUTUBE_DL(options) as downloader:  # creating it and naming a file needs no network
        name = downloader.prepare_filename({"id": "anything", "title": "anything", "ext": "mp4"})
        assert downloader.params.get("cookiesfrombrowser") is None

    assert Path(name).resolve() == (tmp_path / f"{POST_ID}.mp4").resolve()


# ---------------------------------------------------------------------------
# engage()
# ---------------------------------------------------------------------------
def test_engage_only_likes_the_post_by_default(make_platform, sleeps):
    user = FakeUser(comments=[{"cid": "1"}, {"cid": "2"}])
    platform = make_platform(user)

    assert platform.engage(stored_post(video_item(7300000000000000001))) == ["like"]
    assert user.calls == [("like", {"media_id": POST_ID})]
    assert sleeps == []


def test_engage_also_likes_the_top_comments(make_platform, sleeps):
    comments = [{"cid": 9001}, {"text": "no id"}, {"cid": "9003"}, {"cid": "9004"}]
    user = FakeUser(comments=comments)
    platform = make_platform(user, options={"like_comments": 3})

    assert platform.engage(stored_post()) == ["like", "like_comments"]
    assert user.calls == [
        ("like", {"media_id": POST_ID}),
        ("comments.list", {"media_id": POST_ID}),
        ("comments.like", {"media_id": POST_ID, "comment_id": "9001"}),
        ("comments.like", {"media_id": POST_ID, "comment_id": "9003"}),
    ]
    assert sleeps == []


def test_engage_raises_without_secrets_when_the_like_is_refused(make_platform):
    user = FakeUser(comments=[{"cid": "1"}], failing={"like"})
    platform = make_platform(user, options={"like_comments": 2})

    with pytest.raises(PlatformError, match="HTTP 403") as failure:
        platform.engage(stored_post())

    assert user.names() == ["like"]  # the comments are left alone
    assert not any(secret in str(failure.value) for secret in SECRETS)


def test_engage_reports_only_what_worked(make_platform, caplog):
    no_comment_likes = FakeUser(comments=[{"cid": "1"}, {"cid": "2"}], failing={"comments.like"})
    assert make_platform(no_comment_likes, options={"like_comments": 2}).engage(stored_post()) == ["like"]
    # it stops at the first comment that cannot be liked
    assert no_comment_likes.names() == ["like", "comments.list", "comments.like"]

    assert "Stopped liking comments" in caplog.text and "HTTP 403" in caplog.text
    assert not any(secret in caplog.text for secret in SECRETS)

    no_comments = FakeUser(comments=[])
    assert make_platform(no_comments, options={"like_comments": 2}).engage(stored_post()) == ["like"]


def test_engage_pauses_between_requests(make_platform, sleeps):
    user = FakeUser(comments=[{"cid": "1"}, {"cid": "2"}])
    platform = make_platform(user, options={"like_comments": 2, "delay_seconds": 5})

    platform.engage(stored_post())
    platform.engage(stored_post(video_item("7300000000000000002")))

    assert len(user.calls) == 8
    assert len(sleeps) == 7  # before every request except the very first
    assert all(4 < wait <= 5 for wait in sleeps)


# ---------------------------------------------------------------------------
# The real tikapi library, with only its HTTP transport replaced
# ---------------------------------------------------------------------------
def test_requests_match_what_the_installed_tikapi_library_expects(make_platform, monkeypatch):
    """Endpoint names, parameter names and types are checked by tikapi itself before sending."""
    sent: list[tuple[str, str, dict]] = []
    answers = {
        "/user/explore": feed(video_item(7300000000000000001)),
        "/user/following_posts": feed(video_item("7300000000000000002"), hasMore=True, cursor=1700000000000),
        "/user/comment/list": {"comments": [{"cid": 7300000000000000101}, {"cid": "7300000000000000102"}]},
    }

    def transport(url: str, method: str, kwargs: dict) -> FakeResponse:
        sent.append((method, url.removeprefix("https://api.tikapi.io"), kwargs))
        return FakeResponse(answers.get(sent[-1][1], {}))

    monkeypatch.setattr(tikapi.api, "make_request", transport)

    for_you = make_platform(options={"like_comments": 2}, TIKTOK_PROXY=PROXY)
    for_you.login()
    [post] = for_you.fetch_feed(5)
    assert for_you.engage(post) == ["like", "like_comments"]

    following = make_platform(options={"feed": "following"})
    following.login()
    assert len(following.fetch_feed(31)) == 1

    assert [(method, path, kwargs.get("params") or kwargs.get("json")) for method, path, kwargs in sent] == [
        ("get", "/user/explore", {"count": 5}),
        ("post", "/user/like", {"media_id": POST_ID}),
        ("get", "/user/comment/list", {"media_id": POST_ID, "count": 30}),
        ("post", "/user/comment/like", {"media_id": POST_ID, "comment_id": "7300000000000000101"}),
        ("post", "/user/comment/like", {"media_id": POST_ID, "comment_id": "7300000000000000102"}),
        ("get", "/user/following_posts", {"count": 30}),
        ("get", "/user/following_posts", {"count": 30, "cursor": "1700000000000"}),
    ]
    for _, _, kwargs in sent:
        assert kwargs["headers"]["X-API-KEY"] == API_KEY
        assert kwargs["headers"]["X-ACCOUNT-KEY"] == ACCOUNT_KEY
    assert all(kwargs["proxies"] == {"http": PROXY, "https": PROXY} for _, _, kwargs in sent[:5])
    assert all(kwargs["proxies"] is None for _, _, kwargs in sent[5:])  # the proxy belongs to one client only
    assert all(kwargs["timeout"] == 90 for _, _, kwargs in sent)  # never wait forever for TikAPI
