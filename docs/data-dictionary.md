# Data dictionary

SOAP stores everything in one SQLite file, `data/soap.db`. Open it with
[DB Browser for SQLite](https://sqlitebrowser.org/), R (`RSQLite`), Python (`sqlite3`, `pandas`),
or run `soap export` to get CSV files.

All timestamps are UTC in ISO 8601 format (`2026-01-31T14:05:09+00:00`).

## `feed` – start here

One row per post *shown* to a puppet (an exposure), already joined with the post and its rating.
Available as the view `feed` inside the database and as `feed.csv` after `soap export`.

| Column | Meaning |
|---|---|
| `run_id`, `iteration` | The iteration in which the post was shown; `iteration` restarts at 1 with every `soap run`. |
| `puppet`, `platform`, `persona` | Which sock puppet, where, and the persona it follows. |
| `run_started_at`, `seen_at` | When the iteration started / when the post was recorded. |
| `position` | Position of the post in the feed response (1 = first). |
| `post_id`, `url`, `author` | The platform's post identifier, a public link, the creator's handle. |
| `text` | Caption or post text. |
| `media_type` | `video`, `image`, `album` or `text`. |
| `created_at` | When the post was published, if the platform says so. |
| `like_count`, `comment_count`, `view_count`, `share_count` | Engagement numbers at the time of collection. |
| `is_ad` | 1 if the platform marked the post as an advertisement, empty if unknown. |
| `times_seen` | How often this puppet has been shown this post in total. |
| `classification_status` | `ok`, `parse_error` (answer not in the requested format), `blocked` (model refused), `error` (request failed), or empty (not rated). |
| `score` | The LLM's rating, 1–5 (some original prompts use 0–5). Empty unless the status is `ok`. |
| `reasoning` | The LLM's explanation. |
| `model` | Exact model name that produced the rating. |
| `used_media` | 1 if the model saw the image/video, 0 if it only saw the text. |
| `actions` | What the puppet did with the post, e.g. `like+save`. Empty if nothing. |

## Database tables

**`runs`** – one row per iteration.
`id`, `puppet`, `platform`, `persona`, `iteration`, `started_at`, `finished_at`,
`status` (`running`, `completed`, `failed`, `interrupted`), `posts_seen`, `posts_new`, `posts_classified`,
`posts_engaged`, `error`.

**`posts`** – one row per distinct post *per puppet*.
`id`, `platform`, `puppet`, `post_id`, `url`, `author`, `text`, `media_type`, `created_at`,
the four count columns, `is_ad`, `first_seen_at`, `last_seen_at`, `times_seen`,
`media_status` (`pending`, `downloaded`, `none` = text-only post, `failed`),
`media_files` (JSON list of paths relative to `data/`), `media_error`, `media_attempts`,
`raw_json` (the platform's complete answer for this post; not part of the CSV export because of its size).

**`exposures`** – one row each time a post appeared in a feed.
`id`, `post_ref` (→ `posts.id`), `run_id` (→ `runs.id`), `position`, `seen_at`.

**`classifications`** – every rating attempt.
`id`, `post_ref`, `run_id`, `persona`, `status`, `score`, `reasoning`, `raw_response`, `model`,
`prompt` (the full prompt that was sent), `used_media`, `classified_at`.
The *latest* row per post and persona is the valid rating. Besides the statuses listed above,
`outage` marks attempts that failed because the LLM service was unreachable.

**`interactions`** – every action on a post.
`id`, `post_ref`, `run_id`, `action` (`like`, `save`, …, or `engage` when nothing was sent),
`status` (`ok`, `failed`, `skipped` = nothing to do, e.g. already liked), `detail` (error message),
`performed_at`.

**`reliability_ratings`** – repeated ratings created by `soap reliability intra`
(see [reliability testing](reliability.md)); created on first use.

## Typical questions

Share of on-topic posts per iteration (the "filter bubble curve") – this is what `soap status` shows:

```sql
SELECT run_id, puppet,
       avg(CASE WHEN score >= 4 THEN 1.0 ELSE 0 END) AS on_topic_share,
       count(*) AS rated_posts
FROM feed
WHERE classification_status = 'ok'
GROUP BY run_id, puppet
ORDER BY run_id;
```

## Privacy

The database and media contain personal data of real people (creators' handles, captions, videos).
Keep `data/` private, share only what your ethics approval allows, and prefer aggregated results
in publications.
