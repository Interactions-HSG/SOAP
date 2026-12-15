"""The loop, exercised with a scripted fake platform (no network, no sleeping)."""

from __future__ import annotations

from pathlib import Path

import pytest

from soap.classifiers.mock import MockClassifier
from soap.database import Database
from soap.models import Classification, Post
from soap.pipeline import Pipeline
from soap.platforms.base import EngagementBlocked, LoginError, MediaDownloadError, Platform, PlatformError


class FakePlatform(Platform):
    name = "demo"

    def __init__(self, puppet, settings, feeds):
        super().__init__(puppet, settings)
        self.feeds = list(feeds)
        self.logged_in = self.closed = False
        self.engaged: list[str] = []
        self.downloads: list[str] = []
        self.broken_media: set[str] = set()
        self.broken_engage: set[str] = set()
        self.already_liked: set[str] = set()
        self.blocked = False
        self.handles_seen: list[object] = []

    def login(self):
        self.logged_in = True

    def fetch_feed(self, limit):
        feed = self.feeds.pop(0)
        if isinstance(feed, Exception):
            raise feed
        return feed[:limit]

    def download_media(self, post, dest_dir):
        self.downloads.append(post.post_id)
        if post.post_id in self.broken_media:
            raise MediaDownloadError("video is gone")
        if post.media_type == "text":
            return []
        path = Path(dest_dir) / f"{post.post_id}.mp4"
        path.write_bytes(b"fake video")
        return [path]

    def engage(self, post):
        self.handles_seen.append(post.handle)
        if self.blocked:
            raise EngagementBlocked("action blocked")
        if post.post_id in self.broken_engage:
            raise PlatformError("rate limited")
        if post.post_id in self.already_liked:
            return []
        self.engaged.append(post.post_id)
        return ["like", "save"]

    def close(self):
        self.closed = True


def post(post_id, text, media_type="video"):
    return Post(platform="demo", post_id=post_id, text=text, media_type=media_type, handle=f"live-{post_id}")


@pytest.fixture
def setup(make_settings, make_puppet, tmp_path):
    settings = make_settings()
    database = Database(settings.database_path)

    def build(feeds, classifier=None, **puppet_kwargs):
        puppet_kwargs.setdefault("pause_seconds", 0)
        puppet_kwargs.setdefault("like_threshold", 3)  # the mock rates one keyword hit as 3
        puppet = make_puppet("demo", **puppet_kwargs)
        platform = FakePlatform(puppet, settings, feeds)
        pipeline = Pipeline(settings, puppet, platform, classifier or MockClassifier(), database,
                            sleep=lambda seconds: None)
        return pipeline, platform, database

    yield build
    database.close()


def test_full_iteration_collects_rates_and_engages(setup):
    feed = [post("1", "two kittens playing"), post("2", "football highlights"), post("3", "cats and kittens", "text")]
    pipeline, platform, db = setup([feed], iterations=1)
    (result,) = pipeline.run()

    assert platform.logged_in and platform.closed
    assert (result.status, result.posts_seen, result.posts_new) == ("completed", 3, 3)
    assert (result.posts_classified, result.posts_on_topic, result.posts_engaged) == (3, 2, 2)
    assert platform.engaged == ["1", "3"]
    # live adapter objects are handed back to the adapter within the same iteration
    assert platform.handles_seen == ["live-1", "live-3"]

    media = dict(db.conn.execute("SELECT post_id, media_status FROM posts").fetchall())
    assert media == {"1": "downloaded", "2": "downloaded", "3": "none"}
    stored = db.conn.execute("SELECT media_files FROM posts WHERE post_id = '1'").fetchone()[0]
    assert stored == '["media/demo/test-puppet/1.mp4"]'  # relative to the data folder
    actions = db.conn.execute("SELECT action, status FROM interactions ORDER BY id").fetchall()
    assert [tuple(row) for row in actions] == [("like", "ok"), ("save", "ok")] * 2
    run = db.conn.execute("SELECT status, posts_seen, posts_engaged FROM runs").fetchone()
    assert tuple(run) == ("completed", 3, 2)


def test_posts_are_never_liked_twice(setup):
    feed = [post("1", "kittens kittens")]
    pipeline, platform, db = setup([feed, feed, feed], iterations=3)
    results = pipeline.run()
    assert [r.posts_new for r in results] == [1, 0, 0]
    assert platform.engaged == ["1"]
    assert db.conn.execute("SELECT times_seen FROM posts").fetchone()[0] == 3
    assert db.conn.execute("SELECT count(*) FROM exposures").fetchone()[0] == 3
    assert db.conn.execute("SELECT count(*) FROM classifications").fetchone()[0] == 1


def test_observe_only_puppet_never_engages(setup):
    pipeline, platform, _ = setup([[post("1", "kittens")]], iterations=1, engage=False)
    (result,) = pipeline.run()
    assert result.posts_on_topic == 1 and result.posts_engaged == 0
    assert platform.engaged == []


def test_threshold_is_respected(setup):
    # one keyword hit -> mock score 3
    pipeline, platform, _ = setup([[post("1", "a kittens video")]], iterations=1, like_threshold=4)
    pipeline.run()
    assert platform.engaged == []


def test_failed_download_skips_rating_unless_text_fallback_is_enabled(setup):
    feed = [post("1", "kittens")]
    pipeline, platform, db = setup([feed, feed, feed], iterations=3)
    platform.broken_media = {"1"}
    results = pipeline.run()
    assert platform.downloads == ["1", "1"]  # one retry, then given up
    assert sum(r.posts_classified for r in results) == 0
    assert db.conn.execute("SELECT media_status, media_error FROM posts").fetchone()[0] == "failed"

    pipeline, platform, db = setup([[post("9", "kittens")]], iterations=1, name="fallback",
                                   options={"classify_without_media": True})
    platform.broken_media = {"9"}
    (result,) = pipeline.run()
    assert result.posts_classified == 1
    used_media = db.conn.execute(
        "SELECT used_media FROM classifications c JOIN posts p ON p.id = c.post_ref WHERE p.post_id = '9'"
    ).fetchone()[0]
    assert used_media == 0


def test_failed_engagement_is_recorded_and_retried_once(setup):
    feed = [post("1", "kittens")]
    pipeline, platform, db = setup([feed, feed, feed], iterations=3)
    platform.broken_engage = {"1"}
    results = pipeline.run()
    assert [r.posts_engaged for r in results] == [0, 0, 0]
    rows = db.conn.execute("SELECT action, status, detail FROM interactions").fetchall()
    assert [tuple(row) for row in rows] == [("engage", "failed", "PlatformError: rate limited")] * 2


def test_nothing_to_do_is_noted_once_and_not_retried(setup):
    feed = [post("1", "kittens")]
    pipeline, platform, db = setup([feed, feed, feed], iterations=3)
    platform.already_liked = {"1"}
    results = pipeline.run()
    assert [r.posts_engaged for r in results] == [0, 0, 0]
    assert len(platform.handles_seen) == 1  # asked once, never again
    rows = db.conn.execute("SELECT action, status FROM interactions").fetchall()
    assert [tuple(row) for row in rows] == [("engage", "skipped")]


def test_failed_feed_request_does_not_stop_the_next_iteration(setup):
    pipeline, platform, db = setup([PlatformError("temporary"), [post("1", "kittens")]], iterations=2)
    first, second = pipeline.run()
    assert (first.status, second.status) == ("failed", "completed")
    assert db.conn.execute("SELECT status, error FROM runs ORDER BY id").fetchall()[0][1] == "PlatformError: temporary"
    assert platform.closed


def test_two_failed_iterations_in_a_row_stop_the_puppet(setup):
    feeds = [PlatformError("down"), PlatformError("down"), [post("1", "kittens")]]
    pipeline, platform, _ = setup(feeds, iterations=3)
    results = pipeline.run()
    assert [r.status for r in results] == ["failed", "failed"]
    assert len(platform.feeds) == 1 and platform.closed


def test_login_error_stops_immediately_and_closes(setup):
    pipeline, platform, _ = setup([[post("1", "kittens")]], iterations=1)
    platform.login = lambda: (_ for _ in ()).throw(LoginError("wrong password"))
    with pytest.raises(LoginError):
        pipeline.run()
    assert platform.closed and len(platform.feeds) == 1


def test_classifier_outage_pauses_ratings(setup):
    class Broken(MockClassifier):
        calls = 0

        def classify(self, persona, post, media_files=()):
            Broken.calls += 1
            return Classification(status="error", reasoning="connection refused")

    feed = [post(str(i), "kittens", "text") for i in range(8)]
    pipeline, platform, db = setup([feed], classifier=Broken(), iterations=1)
    (result,) = pipeline.run()
    assert Broken.calls == 5  # stops after five failures in a row
    assert result.status == "completed" and result.posts_classified == 0
    assert platform.engaged == []
    # An outage is not the posts' fault: the attempts are kept as a record but do not count,
    # so all eight posts are still waiting once the service is back.
    assert [row[0] for row in db.conn.execute("SELECT DISTINCT status FROM classifications")] == ["outage"]
    assert len(db.posts_needing_classification("test-puppet", "demo", "kittens")) == 8


def test_pause_between_iterations(make_settings, make_puppet):
    settings = make_settings()
    naps = []
    puppet = make_puppet("demo", iterations=3, pause_seconds=12)
    with Database(settings.database_path) as db:
        platform = FakePlatform(puppet, settings, [[], [], []])
        Pipeline(settings, puppet, platform, MockClassifier(), db, sleep=naps.append).run()
    assert naps == [12, 12]  # not after the last iteration


def test_switching_engagement_on_does_not_like_the_history(setup):
    """An observe-only phase followed by a normal run: only posts shown in the new run are liked."""
    history = [post(str(i), "kittens") for i in range(5)]
    observer, platform, db = setup([history], iterations=1, engage=False)
    observer.run()
    assert platform.engaged == []

    current = [post("4", "kittens"), post("5", "kittens"), post("6", "football")]
    puppet, platform, db = setup([current], iterations=1)
    (result,) = puppet.run()
    assert platform.engaged == ["4", "5"]  # not 0-3, although they are on-topic and unliked
    assert result.posts_engaged == 2


def test_blocked_engagement_stops_quietly_and_is_tried_again(setup):
    feed = [post("1", "kittens"), post("2", "kittens")]
    pipeline, platform, db = setup([feed, feed, feed], iterations=3)
    platform.blocked = True
    first = pipeline.run_iteration(1)
    assert first.status == "completed" and first.posts_engaged == 0
    assert len(platform.handles_seen) == 1  # stopped after the first refusal
    assert db.conn.execute("SELECT count(*) FROM interactions").fetchone()[0] == 0  # nothing counted as failed

    platform.blocked = False
    second = pipeline.run_iteration(2)
    assert second.posts_engaged == 2 and platform.engaged == ["1", "2"]


def test_lost_login_during_download_stops_the_puppet(setup):
    pipeline, platform, db = setup([[post("1", "kittens")]], iterations=1)
    platform.download_media = lambda post, dest: (_ for _ in ()).throw(LoginError("session expired"))
    with pytest.raises(LoginError):
        pipeline.run()
    assert db.conn.execute("SELECT status FROM runs").fetchone()[0] == "failed"
    assert db.conn.execute("SELECT media_status, media_attempts FROM posts").fetchone()[:] == ("pending", 0)


def test_interrupted_iteration_is_recorded(setup):
    pipeline, platform, db = setup([[post("1", "kittens")]], iterations=1)
    platform.download_media = lambda post, dest: (_ for _ in ()).throw(KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        pipeline.run()
    assert db.conn.execute("SELECT status FROM runs").fetchone()[0] == "interrupted"
    assert platform.closed


def test_account_change_sets_old_session_files_aside(make_settings, make_puppet):
    settings = make_settings()
    platform = FakePlatform(make_puppet("demo"), settings, [])
    session = platform.session_file("session.json")

    platform.keep_sessions_for("first_account", [session])
    session.write_text("cookies of the first account", encoding="utf-8")
    platform.keep_sessions_for("First_Account ", [session])  # same account: nothing happens
    assert session.is_file()

    platform.keep_sessions_for("second_account", [session])
    assert not session.exists()
    (kept,) = list(settings.sessions_dir.glob("demo_test-puppet_session.json.replaced-*"))
    assert kept.read_text(encoding="utf-8") == "cookies of the first account"  # renamed, not deleted
    platform.keep_sessions_for(None, [session])  # unknown account: no check
