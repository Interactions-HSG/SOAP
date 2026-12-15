# How SOAP works

## The idea

Recommender systems react to what an account does. A **sock puppet** is a research account that
behaves according to a fixed rule, so that the platform's reaction can be measured. In SOAP the
rule is a **persona**: a short description of one interest (for example aviation). The puppet
"likes" what matches the persona and ignores everything else.

## One iteration

Each puppet repeats four steps. One pass is called an *iteration* (a `run` in the database).

| Step | What happens | Where in the code |
|---|---|---|
| 1. Collect | The platform is asked for the puppet's current recommendations (e.g. 10 Reels). | `soap/platforms/<platform>/` |
| 2. Save | Posts and their complete metadata are written to the database; images and videos are downloaded. | `soap/database.py`, `soap/media.py` |
| 3. Classify | A multimodal LLM rates each post from 1 (unrelated to the persona) to 5 (entirely on-topic) and gives its reasoning. This is the *deductive coding* step. | `soap/classifiers/` |
| 4. Engage | Posts at or above the `like_threshold` (default 4) are liked (on Instagram also saved). | `soap/pipeline.py` |

Then the puppet waits (`pause_seconds`) and starts again. Because every iteration is stored with
its posts, positions and scores, you can plot the **share of on-topic posts per iteration** – the
curve that shows a feed narrowing around a topic. `soap status` prints that share.

![Process diagram of the original SOAP prototype](img/SOAP_system.png)

*The process as published in the 2024 paper (Instagram, Gemini on Vertex AI). SOAP 2 follows the
same four phases for every platform; it likes and saves, but no longer uses the "report" action.*

## Design choices worth knowing

- **Every exposure is recorded.** If a post is recommended three times, there are three rows in
  `exposures` but one row in `posts`. It is rated once and liked at most once.
- **Nothing is thrown away.** The platform's complete raw answer for each post is stored in
  `posts.raw_json`, so later analyses can use fields SOAP does not interpret today.
- **The prompt and model are stored with every rating**, which makes every rating traceable.
- **Only what is in front of the puppet gets liked.** A post is liked in the session in which it
  was shown. Turning engagement on after an observe-only phase (`--no-engage`, `engage: false`)
  never likes the history, and giving a puppet a new persona does not re-rate old posts.
- **A post is rated with its media.** If the video or image cannot be downloaded, the post is left
  unrated (and counted as such) rather than judged by its caption alone. Set the puppet option
  `classify_without_media: true` to rate such posts from text; these ratings are flagged
  (`used_media = 0`).
- **Failures do not stop a run.** A broken download, an unparseable LLM answer or a failed like is
  recorded with its error message and the loop continues. Two failed iterations in a row, or a failed
  login, stop that puppet. If the LLM service is down, the affected posts are rated once it is back;
  if a platform temporarily refuses likes ("action blocked", rate limit), liking pauses and is tried
  again in the next iteration.
- **Only passive signals.** Adapters can like (and on Instagram save). They never comment, follow,
  share or send messages.
- **Control puppets.** A puppet with `engage: false` scrolls and is rated in the same way but never
  likes anything – useful as a baseline.

## Folder map

```
soap/
  cli.py            the `soap` command
  config.py         reads .env and puppets.yaml
  pipeline.py       the four-step loop
  database.py       the SQLite database
  media.py          local media folder (and optional cloud bucket)
  reliability.py    intra-/inter-rater reliability checks
  classifiers/      gemini.py, openai_compatible.py (local models), mock.py (offline demo)
  platforms/        instagram/, tiktok/, x/, bluesky/, demo/ – one folder per platform
personas/           the persona texts
docs/               this documentation
tests/              automated tests (they never touch a real platform)
```
