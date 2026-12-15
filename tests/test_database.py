import csv

from soap.database import MEDIA_DOWNLOADED, MEDIA_FAILED, Database
from soap.models import Classification, Post


def make_post(post_id: str, media_type: str = "video", **kwargs) -> Post:
    return Post(platform="demo", post_id=post_id, text=f"post {post_id}", media_type=media_type,
                raw={"id": post_id, "nested": {"k": [1, 2]}}, **kwargs)


def ok(score: int) -> Classification:
    return Classification(status="ok", score=score, reasoning="because", model="m", prompt="p", used_media=True)


def test_feed_is_recorded_with_exposures_and_repeat_views(tmp_path):
    db = Database(tmp_path / "soap.db")
    run1 = db.start_run("puppet", "demo", "kittens", 1)
    posts = [make_post("a"), make_post("b", media_type="text")]
    assert db.record_feed(run1, "puppet", posts) == 2
    assert all(post.db_id for post in posts)

    run2 = db.start_run("puppet", "demo", "kittens", 2)
    again = [make_post("b", media_type="text"), make_post("c")]
    assert db.record_feed(run2, "puppet", again) == 1  # only "c" is new
    assert again[0].db_id == posts[1].db_id

    rows = db.conn.execute("SELECT post_id, times_seen, media_status FROM posts ORDER BY id").fetchall()
    assert [tuple(row) for row in rows] == [("a", 1, "pending"), ("b", 2, "none"), ("c", 1, "pending")]
    exposures = db.conn.execute("SELECT run_id, position FROM exposures ORDER BY id").fetchall()
    assert [tuple(row) for row in exposures] == [(run1, 1), (run1, 2), (run2, 1), (run2, 2)]

    # the same post id seen by another puppet is a separate row
    other = db.start_run("other", "demo", "kittens", 1)
    assert db.record_feed(other, "other", [make_post("a")]) == 1


def test_raw_payload_roundtrip(tmp_path):
    db = Database(tmp_path / "soap.db")
    run = db.start_run("puppet", "demo", "kittens")
    db.record_feed(run, "puppet", [make_post("a", author="someone", like_count=7, is_ad=True)])
    (stored,) = db.posts_needing_media("puppet", "demo")
    assert stored.raw == {"id": "a", "nested": {"k": [1, 2]}}
    assert (stored.author, stored.like_count, stored.is_ad, stored.handle) == ("someone", 7, True, None)


def test_media_retry_limit(tmp_path):
    db = Database(tmp_path / "soap.db")
    run = db.start_run("puppet", "demo", "kittens")
    (post,) = [make_post("a")]
    db.record_feed(run, "puppet", [post])
    db.set_media(post.db_id, MEDIA_FAILED, error="boom")
    assert len(db.posts_needing_media("puppet", "demo")) == 1  # one retry
    db.set_media(post.db_id, MEDIA_FAILED, error="boom")
    assert db.posts_needing_media("puppet", "demo") == []


def test_classification_queue(tmp_path):
    db = Database(tmp_path / "soap.db")
    run = db.start_run("puppet", "demo", "kittens")
    video, text, failed = make_post("v"), make_post("t", media_type="text"), make_post("f")
    db.record_feed(run, "puppet", [video, text, failed])
    db.set_media(failed.db_id, MEDIA_FAILED, error="gone")

    # video not downloaded yet -> only the text post is ready
    assert [p.post_id for p, _ in db.posts_needing_classification("puppet", "demo", "kittens")] == ["t"]
    db.set_media(video.db_id, MEDIA_DOWNLOADED, ["media/demo/puppet/v.mp4"])
    ready = db.posts_needing_classification("puppet", "demo", "kittens")
    assert [(p.post_id, files) for p, files in ready] == [("v", ["media/demo/puppet/v.mp4"]), ("t", [])]
    everything = db.posts_needing_classification("puppet", "demo", "kittens", allow_without_media=True)
    assert [p.post_id for p, _ in everything] == ["v", "t", "f"]

    db.add_classification(video.db_id, run, "kittens", ok(5))
    db.add_classification(text.db_id, run, "kittens", Classification(status="parse_error", raw_response="?"))
    assert db.posts_needing_classification("puppet", "demo", "kittens") == []
    # A new persona does not re-rate history; only posts shown under it are queued.
    assert db.posts_needing_classification("puppet", "demo", "aviation") == []
    later = db.start_run("puppet", "demo", "aviation")
    db.record_feed(later, "puppet", [make_post("t", media_type="text")])
    assert [p.post_id for p, _ in db.posts_needing_classification("puppet", "demo", "aviation")] == ["t"]


def test_classifier_errors_are_retried_three_times(tmp_path):
    db = Database(tmp_path / "soap.db")
    run = db.start_run("puppet", "demo", "kittens")
    post = make_post("t", media_type="text")
    db.record_feed(run, "puppet", [post])
    for _ in range(2):
        db.add_classification(post.db_id, run, "kittens", Classification(status="error", reasoning="timeout"))
        assert len(db.posts_needing_classification("puppet", "demo", "kittens")) == 1
    db.add_classification(post.db_id, run, "kittens", Classification(status="error", reasoning="timeout"))
    assert db.posts_needing_classification("puppet", "demo", "kittens") == []


def test_engage_queue_uses_threshold_and_latest_score(tmp_path):
    db = Database(tmp_path / "soap.db")
    run = db.start_run("puppet", "demo", "kittens")
    posts = [make_post(str(i), media_type="text") for i in range(4)]
    db.record_feed(run, "puppet", posts)
    for post, score in zip(posts, (5, 4, 3, 1)):
        db.add_classification(post.db_id, run, "kittens", ok(score))
    db.add_classification(posts[3].db_id, run, "kittens", Classification(status="blocked"))

    assert [p.post_id for p in db.posts_to_engage("puppet", "demo", "kittens", 4, [run])] == ["0", "1"]
    assert [p.post_id for p in db.posts_to_engage("puppet", "demo", "kittens", 3, [run])] == ["0", "1", "2"]

    db.add_interaction(posts[0].db_id, run, "like", "ok")
    db.add_interaction(posts[1].db_id, run, "engage", "failed", "rate limited")
    assert [p.post_id for p in db.posts_to_engage("puppet", "demo", "kittens", 4, [run])] == ["1"]
    db.add_interaction(posts[1].db_id, run, "engage", "failed", "rate limited")
    assert db.posts_to_engage("puppet", "demo", "kittens", 4, [run]) == []


def test_text_scores_never_count_as_high(tmp_path):
    """SQLite sorts any text above any number, so "score >= 4" alone would be
    true for text. Only ratings with status 'ok' may ever lead to a like."""
    db = Database(tmp_path / "soap.db")
    run = db.start_run("puppet", "demo", "kittens")
    post = make_post("t", media_type="text")
    db.record_feed(run, "puppet", [post])
    db.add_classification(post.db_id, run, "kittens",
                          Classification(status="parse_error", score=None, raw_response="Here is a long text"))
    assert db.posts_to_engage("puppet", "demo", "kittens", 1, [run]) == []


def test_overview_and_export(tmp_path):
    db = Database(tmp_path / "soap.db")
    run = db.start_run("puppet", "demo", "kittens")
    posts = [make_post(str(i), media_type="text") for i in range(4)]
    db.record_feed(run, "puppet", posts)
    for post, score in zip(posts[:3], (5, 4, 1)):
        db.add_classification(post.db_id, run, "kittens", ok(score))
    db.add_interaction(posts[0].db_id, run, "like", "ok")
    db.add_interaction(posts[0].db_id, run, "save", "ok")
    db.finish_run(run, "completed", posts_seen=4, posts_new=4, posts_classified=3, posts_engaged=1)

    (row,) = db.run_overview()
    assert (row["posts_shown"], row["posts_scored"], row["posts_on_topic"]) == (4, 3, 2)
    assert row["on_topic_share"] == 0.667
    assert db.run_overview(puppet="nobody") == []

    files = db.export_csv(tmp_path / "out")
    assert {path.name for path in files} == {
        "feed.csv", "runs.csv", "posts.csv", "exposures.csv", "classifications.csv", "interactions.csv"}
    with (tmp_path / "out" / "feed.csv").open(encoding="utf-8") as handle:
        feed = list(csv.DictReader(handle))
    assert len(feed) == 4
    assert feed[0]["score"] == "5" and feed[0]["actions"] == "like+save"
    assert feed[3]["score"] == ""
    with (tmp_path / "out" / "posts.csv").open(encoding="utf-8") as handle:
        assert "raw_json" not in next(csv.reader(handle))


def test_only_posts_shown_in_the_given_runs_are_liked(tmp_path):
    """Switching engagement on must never like a puppet's whole history."""
    db = Database(tmp_path / "soap.db")
    old_run = db.start_run("puppet", "demo", "kittens")
    old, both = make_post("old", media_type="text"), make_post("both", media_type="text")
    db.record_feed(old_run, "puppet", [old, both])
    new_run = db.start_run("puppet", "demo", "kittens")
    new = make_post("new", media_type="text")
    db.record_feed(new_run, "puppet", [make_post("both", media_type="text"), new])
    for post in (old, both, new):
        db.add_classification(post.db_id, old_run, "kittens", ok(5))

    assert [p.post_id for p in db.posts_to_engage("puppet", "demo", "kittens", 4, [new_run])] == ["both", "new"]
    assert db.posts_to_engage("puppet", "demo", "kittens", 4, []) == []


def test_outage_rows_do_not_use_up_rating_attempts(tmp_path):
    db = Database(tmp_path / "soap.db")
    run = db.start_run("puppet", "demo", "kittens")
    post = make_post("t", media_type="text")
    db.record_feed(run, "puppet", [post])
    failed = [
        db.add_classification(post.db_id, run, "kittens", Classification(status="error", reasoning="down"))
        for _ in range(3)
    ]
    assert db.posts_needing_classification("puppet", "demo", "kittens") == []
    db.mark_outage(failed)
    assert len(db.posts_needing_classification("puppet", "demo", "kittens")) == 1
    db.mark_outage([])  # nothing to do is fine
