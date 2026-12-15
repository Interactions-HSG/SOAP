"""SQLite storage: one file (``data/soap.db``), the same tables for all platforms.

Tables
------
``runs``             one row per iteration of the loop (one feed request of one puppet)
``posts``            every distinct post a puppet was shown, with the full raw payload
``exposures``        every time a post appeared in a feed (run, position in the feed)
``classifications``  the LLM's score (1-5) and reasoning for a post under a persona
``interactions``     what the puppet did (like, save, ...) and whether it worked
``feed``             a ready-made view: one row per post shown, with its rating and actions

See ``docs/data-dictionary.md`` for a column-by-column description.
"""

from __future__ import annotations

import csv
import json
import sqlite3
from collections.abc import Iterable, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from soap.models import Classification, Post

SCHEMA_VERSION = 1

MEDIA_PENDING = "pending"
MEDIA_DOWNLOADED = "downloaded"
MEDIA_NONE = "none"  # the post has no media (text only)
MEDIA_FAILED = "failed"

MAX_MEDIA_ATTEMPTS = 2
MAX_CLASSIFY_ATTEMPTS = 3
MAX_ENGAGE_ATTEMPTS = 2

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    puppet           TEXT NOT NULL,
    platform         TEXT NOT NULL,
    persona          TEXT NOT NULL,
    iteration        INTEGER NOT NULL DEFAULT 1,
    started_at       TEXT NOT NULL,
    finished_at      TEXT,
    status           TEXT NOT NULL DEFAULT 'running',
    posts_seen       INTEGER NOT NULL DEFAULT 0,
    posts_new        INTEGER NOT NULL DEFAULT 0,
    posts_classified INTEGER NOT NULL DEFAULT 0,
    posts_engaged    INTEGER NOT NULL DEFAULT 0,
    error            TEXT
);

CREATE TABLE IF NOT EXISTS posts (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    platform       TEXT NOT NULL,
    puppet         TEXT NOT NULL,
    post_id        TEXT NOT NULL,
    url            TEXT,
    author         TEXT,
    text           TEXT,
    media_type     TEXT,
    created_at     TEXT,
    like_count     INTEGER,
    comment_count  INTEGER,
    view_count     INTEGER,
    share_count    INTEGER,
    is_ad          INTEGER,
    first_seen_at  TEXT NOT NULL,
    last_seen_at   TEXT NOT NULL,
    times_seen     INTEGER NOT NULL DEFAULT 1,
    media_status   TEXT NOT NULL DEFAULT 'pending',
    media_files    TEXT,
    media_error    TEXT,
    media_attempts INTEGER NOT NULL DEFAULT 0,
    raw_json       TEXT,
    UNIQUE (platform, puppet, post_id)
);

CREATE TABLE IF NOT EXISTS exposures (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    post_ref  INTEGER NOT NULL REFERENCES posts (id),
    run_id    INTEGER NOT NULL REFERENCES runs (id),
    position  INTEGER NOT NULL,
    seen_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS classifications (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    post_ref      INTEGER NOT NULL REFERENCES posts (id),
    run_id        INTEGER REFERENCES runs (id),
    persona       TEXT NOT NULL,
    status        TEXT NOT NULL,
    score         INTEGER,
    reasoning     TEXT,
    raw_response  TEXT,
    model         TEXT,
    prompt        TEXT,
    used_media    INTEGER NOT NULL DEFAULT 0,
    classified_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS interactions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    post_ref     INTEGER NOT NULL REFERENCES posts (id),
    run_id       INTEGER REFERENCES runs (id),
    action       TEXT NOT NULL,
    status       TEXT NOT NULL,
    detail       TEXT,
    performed_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_posts_puppet ON posts (puppet, platform);
CREATE INDEX IF NOT EXISTS idx_exposures_run ON exposures (run_id);
CREATE INDEX IF NOT EXISTS idx_exposures_post ON exposures (post_ref);
CREATE INDEX IF NOT EXISTS idx_classifications_post ON classifications (post_ref, persona);
CREATE INDEX IF NOT EXISTS idx_interactions_post ON interactions (post_ref);
"""

# One row per exposure, joined with the post and its latest classification.
# This is the table most analyses start from; it is available as the view
# "feed" inside the database and as feed.csv after "soap export".
_FEED_VIEW = """
CREATE VIEW IF NOT EXISTS feed AS
SELECT
    r.id            AS run_id,
    r.puppet        AS puppet,
    r.platform      AS platform,
    r.persona       AS persona,
    r.iteration     AS iteration,
    r.started_at    AS run_started_at,
    e.position      AS position,
    e.seen_at       AS seen_at,
    p.post_id       AS post_id,
    p.url           AS url,
    p.author        AS author,
    p.text          AS text,
    p.media_type    AS media_type,
    p.created_at    AS created_at,
    p.like_count    AS like_count,
    p.comment_count AS comment_count,
    p.view_count    AS view_count,
    p.share_count   AS share_count,
    p.is_ad         AS is_ad,
    p.times_seen    AS times_seen,
    c.status        AS classification_status,
    c.score         AS score,
    c.reasoning     AS reasoning,
    c.model         AS model,
    c.used_media    AS used_media,
    (SELECT group_concat(i.action, '+') FROM interactions i
      WHERE i.post_ref = p.id AND i.status = 'ok') AS actions
FROM exposures e
JOIN runs r ON r.id = e.run_id
JOIN posts p ON p.id = e.post_ref
LEFT JOIN classifications c ON c.id = (
    SELECT max(c2.id) FROM classifications c2
     WHERE c2.post_ref = p.id AND c2.persona = r.persona
)
"""


def utc_now() -> str:
    """Current time as ISO 8601 text in UTC, e.g. ``2026-01-31T14:05:09+00:00``."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    """Thin wrapper around the SQLite file. Safe to open from several processes."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, timeout=60)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(_SCHEMA)
        self.conn.executescript(_FEED_VIEW)
        self.conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> Database:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # ------------------------------------------------------------------ runs
    def start_run(self, puppet: str, platform: str, persona: str, iteration: int = 1) -> int:
        cursor = self.conn.execute(
            "INSERT INTO runs (puppet, platform, persona, iteration, started_at) VALUES (?, ?, ?, ?, ?)",
            (puppet, platform, persona, iteration, utc_now()),
        )
        self.conn.commit()
        return int(cursor.lastrowid)

    def finish_run(self, run_id: int, status: str, error: str | None = None, **counts: int) -> None:
        allowed = {"posts_seen", "posts_new", "posts_classified", "posts_engaged"}
        unknown = set(counts) - allowed
        if unknown:
            raise ValueError(f"Unknown run counters: {sorted(unknown)}")
        assignments = ["finished_at = ?", "status = ?", "error = ?"]
        values: list[Any] = [utc_now(), status, error]
        for key, value in counts.items():
            assignments.append(f"{key} = ?")
            values.append(int(value))
        values.append(run_id)
        self.conn.execute(f"UPDATE runs SET {', '.join(assignments)} WHERE id = ?", values)
        self.conn.commit()

    # ----------------------------------------------------------------- posts
    def record_feed(self, run_id: int, puppet: str, posts: Sequence[Post]) -> int:
        """Store one feed response. Returns how many posts the puppet had never seen before.

        Every post gets an ``exposures`` row (so repeated recommendations are
        visible), new posts additionally get a ``posts`` row. ``post.db_id`` is
        filled in for all of them.
        """
        new_posts = 0
        now = utc_now()
        for position, post in enumerate(posts, start=1):
            row = self.conn.execute(
                "SELECT id FROM posts WHERE platform = ? AND puppet = ? AND post_id = ?",
                (post.platform, puppet, str(post.post_id)),
            ).fetchone()
            if row is None:
                media_status = MEDIA_NONE if post.media_type == "text" else MEDIA_PENDING
                cursor = self.conn.execute(
                    """INSERT INTO posts (platform, puppet, post_id, url, author, text, media_type,
                                          created_at, like_count, comment_count, view_count,
                                          share_count, is_ad, first_seen_at, last_seen_at,
                                          media_status, raw_json)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        post.platform,
                        puppet,
                        str(post.post_id),
                        post.url,
                        post.author,
                        post.text,
                        post.media_type,
                        post.created_at,
                        post.like_count,
                        post.comment_count,
                        post.view_count,
                        post.share_count,
                        None if post.is_ad is None else int(bool(post.is_ad)),
                        now,
                        now,
                        media_status,
                        json.dumps(post.raw, ensure_ascii=False, default=str),
                    ),
                )
                post.db_id = int(cursor.lastrowid)
                new_posts += 1
            else:
                post.db_id = int(row["id"])
                self.conn.execute(
                    "UPDATE posts SET last_seen_at = ?, times_seen = times_seen + 1 WHERE id = ?",
                    (now, post.db_id),
                )
            self.conn.execute(
                "INSERT INTO exposures (post_ref, run_id, position, seen_at) VALUES (?, ?, ?, ?)",
                (post.db_id, run_id, position, now),
            )
        self.conn.commit()
        return new_posts

    def posts_needing_media(self, puppet: str, platform: str) -> list[Post]:
        rows = self.conn.execute(
            """SELECT * FROM posts
                WHERE puppet = ? AND platform = ?
                  AND (media_status = ? OR (media_status = ? AND media_attempts < ?))
                ORDER BY id""",
            (puppet, platform, MEDIA_PENDING, MEDIA_FAILED, MAX_MEDIA_ATTEMPTS),
        ).fetchall()
        return [_row_to_post(row) for row in rows]

    def set_media(
        self, post_db_id: int, status: str, files: Iterable[str] = (), error: str | None = None
    ) -> None:
        self.conn.execute(
            """UPDATE posts SET media_status = ?, media_files = ?, media_error = ?,
                                media_attempts = media_attempts + 1
                WHERE id = ?""",
            (status, json.dumps(list(files)), error, post_db_id),
        )
        self.conn.commit()

    # ------------------------------------------------------- classifications
    def posts_needing_classification(
        self, puppet: str, platform: str, persona: str, allow_without_media: bool = False
    ) -> list[tuple[Post, list[str]]]:
        """Posts of this puppet without a final verdict for ``persona``.

        Only posts that were shown while the puppet followed this persona are
        considered: giving a puppet a new persona does not re-rate its history.

        Returns ``(post, media_files)`` pairs. Posts whose media is still
        missing are only included if ``allow_without_media`` is set (they are
        then classified from their text alone).
        """
        rows = self.conn.execute(
            """SELECT p.* FROM posts p
                WHERE p.puppet = ? AND p.platform = ?
                  AND EXISTS (SELECT 1 FROM exposures e JOIN runs r ON r.id = e.run_id
                               WHERE e.post_ref = p.id AND r.persona = ?)
                  AND NOT EXISTS (SELECT 1 FROM classifications c
                                   WHERE c.post_ref = p.id AND c.persona = ?
                                     AND c.status NOT IN ('error', 'outage'))
                  AND (SELECT count(*) FROM classifications c
                        WHERE c.post_ref = p.id AND c.persona = ? AND c.status = 'error') < ?
                ORDER BY p.id""",
            (puppet, platform, persona, persona, persona, MAX_CLASSIFY_ATTEMPTS),
        ).fetchall()
        result = []
        for row in rows:
            files = json.loads(row["media_files"] or "[]")
            ready = row["media_status"] in (MEDIA_DOWNLOADED, MEDIA_NONE)
            if ready or allow_without_media:
                result.append((_row_to_post(row), files if row["media_status"] == MEDIA_DOWNLOADED else []))
        return result

    def add_classification(
        self, post_db_id: int, run_id: int | None, persona: str, result: Classification
    ) -> int:
        """Store one rating attempt and return the id of the new row."""
        cursor = self.conn.execute(
            """INSERT INTO classifications (post_ref, run_id, persona, status, score, reasoning,
                                            raw_response, model, prompt, used_media, classified_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                post_db_id,
                run_id,
                persona,
                result.status,
                result.score,
                result.reasoning,
                result.raw_response,
                result.model,
                result.prompt,
                int(result.used_media),
                utc_now(),
            ),
        )
        self.conn.commit()
        return int(cursor.lastrowid)

    def mark_outage(self, classification_ids: Sequence[int]) -> None:
        """Relabel failed attempts that were caused by a classifier outage.

        ``outage`` rows stay in the database as a record, but they do not use
        up a post's rating attempts.
        """
        if not classification_ids:
            return
        marks = ", ".join("?" for _ in classification_ids)
        self.conn.execute(
            f"UPDATE classifications SET status = 'outage' WHERE id IN ({marks})", list(classification_ids)
        )
        self.conn.commit()

    # ---------------------------------------------------------- interactions
    def posts_to_engage(
        self, puppet: str, platform: str, persona: str, threshold: int, run_ids: Sequence[int]
    ) -> list[Post]:
        """Posts to like now: shown in one of ``run_ids``, on-topic, and not engaged with yet.

        Restricting this to the runs of the current session matters: a puppet
        that first only observed (``--no-engage``) must not suddenly like its
        whole history when engagement is switched on.
        """
        if not run_ids:
            return []
        marks = ", ".join("?" for _ in run_ids)
        rows = self.conn.execute(
            """SELECT p.* FROM posts p
                 JOIN classifications c ON c.id = (
                        SELECT max(c2.id) FROM classifications c2
                         WHERE c2.post_ref = p.id AND c2.persona = ?)
                WHERE p.puppet = ? AND p.platform = ?
                  AND c.status = 'ok' AND c.score >= ?
                  AND EXISTS (SELECT 1 FROM exposures e
                               WHERE e.post_ref = p.id AND e.run_id IN ({marks}))
                  AND NOT EXISTS (SELECT 1 FROM interactions i
                                   WHERE i.post_ref = p.id AND i.status IN ('ok', 'skipped'))
                  AND (SELECT count(*) FROM interactions i
                        WHERE i.post_ref = p.id AND i.status = 'failed') < ?
                ORDER BY p.id""".replace("{marks}", marks),
            (persona, puppet, platform, int(threshold), *[int(r) for r in run_ids], MAX_ENGAGE_ATTEMPTS),
        ).fetchall()
        return [_row_to_post(row) for row in rows]

    def add_interaction(
        self, post_db_id: int, run_id: int | None, action: str, status: str, detail: str | None = None
    ) -> None:
        self.conn.execute(
            """INSERT INTO interactions (post_ref, run_id, action, status, detail, performed_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (post_db_id, run_id, action, status, detail, utc_now()),
        )
        self.conn.commit()

    # -------------------------------------------------------------- analysis
    def run_overview(self, puppet: str | None = None, threshold: int = 4) -> list[dict[str, Any]]:
        """Per run: how many posts were shown and what share was on-topic.

        The on-topic share over consecutive runs is the "filter bubble" curve
        reported in the SOAP papers.
        """
        sql = """
        SELECT r.id AS run_id, r.puppet, r.platform, r.persona, r.started_at, r.status,
               count(e.id) AS posts_shown,
               sum(CASE WHEN c.status = 'ok' THEN 1 ELSE 0 END) AS posts_scored,
               sum(CASE WHEN c.status = 'ok' AND c.score >= :threshold THEN 1 ELSE 0 END) AS posts_on_topic,
               r.posts_engaged
          FROM runs r
          LEFT JOIN exposures e ON e.run_id = r.id
          LEFT JOIN classifications c ON c.id = (
                SELECT max(c2.id) FROM classifications c2
                 WHERE c2.post_ref = e.post_ref AND c2.persona = r.persona)
         WHERE (:puppet IS NULL OR r.puppet = :puppet)
         GROUP BY r.id
         ORDER BY r.id
        """
        rows = self.conn.execute(sql, {"puppet": puppet, "threshold": int(threshold)}).fetchall()
        overview = []
        for row in rows:
            item = dict(row)
            scored = item["posts_scored"] or 0
            item["posts_scored"] = scored
            item["posts_on_topic"] = item["posts_on_topic"] or 0
            item["on_topic_share"] = round(item["posts_on_topic"] / scored, 3) if scored else None
            overview.append(item)
        return overview

    def export_csv(self, out_dir: str | Path) -> list[Path]:
        """Write analysis-ready CSV files (UTF-8, one header row). Returns the files."""
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        written = [self._write_csv(out_dir / "feed.csv", "SELECT * FROM feed ORDER BY run_id, position")]
        tables = ["runs", "posts", "exposures", "classifications", "interactions"]
        if self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'reliability_ratings'"
        ).fetchone():
            tables.append("reliability_ratings")
        for table in tables:
            columns = "*"
            if table == "posts":
                # The raw payload is large; it stays in the database.
                names = [row["name"] for row in self.conn.execute("PRAGMA table_info(posts)")]
                columns = ", ".join(name for name in names if name != "raw_json")
            written.append(self._write_csv(out_dir / f"{table}.csv", f"SELECT {columns} FROM {table} ORDER BY id"))
        return written

    def _write_csv(self, path: Path, sql: str) -> Path:
        cursor = self.conn.execute(sql)
        with path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow([column[0] for column in cursor.description])
            writer.writerows(cursor)
        return path


def _row_to_post(row: sqlite3.Row) -> Post:
    try:
        raw = json.loads(row["raw_json"] or "{}")
    except json.JSONDecodeError:
        raw = {}
    return Post(
        platform=row["platform"],
        post_id=row["post_id"],
        url=row["url"],
        author=row["author"],
        text=row["text"],
        media_type=row["media_type"] or "text",
        created_at=row["created_at"],
        like_count=row["like_count"],
        comment_count=row["comment_count"],
        view_count=row["view_count"],
        share_count=row["share_count"],
        is_ad=None if row["is_ad"] is None else bool(row["is_ad"]),
        raw=raw if isinstance(raw, dict) else {"value": raw},
        db_id=int(row["id"]),
    )
