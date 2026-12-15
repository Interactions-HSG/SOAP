# Coming from the research prototype (SOAP 1)

SOAP 2 is a rewrite of the scripts used for the 2024 paper. The method is the same – collect,
save, classify, engage – but the code is organised differently. The prototype is preserved under
the git tag `v1-research-prototype`.

## Where things went

| Prototype | SOAP 2 |
|---|---|
| `orchestrator.py` | `soap run` (`soap/pipeline.py`) |
| `exploreFeed_scraper.py` | `soap/platforms/instagram/` with `feed: explore` (new default: `feed: reels`) |
| `saveFeedCloud.py` | the save step; media is stored in `data/media/`, a bucket is optional (`SOAP_GCS_BUCKET`) |
| `VertexAI.py` | `soap/classifiers/gemini.py` |
| `steering_wheel.py` | the engage step of the pipeline |
| `sessionCreator.py`, `login.py` | `soap/platforms/instagram/session.py` |
| `primer_prompts.py` (a dictionary keyed by account name) | one text file per persona in `personas/`, assigned in `puppets.yaml` |
| `TikTok/TikTok_*.py` | `soap/platforms/tiktok/` |
| `reliability-evaluation/*.py` | `soap reliability` ([guide](reliability.md)) |
| `posts_database.db` (`Post`, `Interpretation`) | `data/soap.db` (`posts`, `exposures`, `classifications`, `interactions`, `runs`) |

## Settings

| Prototype (`.env`) | SOAP 2 (`.env`) |
|---|---|
| `USERNAME`, `PASSWORD` | `INSTAGRAM_USERNAME`, `INSTAGRAM_PASSWORD` (one prefix per account) |
| `PROJECT_NAME` | `GOOGLE_CLOUD_PROJECT` (or simply `GEMINI_API_KEY`) |
| `BUCKET_NAME` | `SOAP_GCS_BUCKET` (optional) |
| `GOOGLE_APPLICATION_CREDENTIALS` | unchanged |

The persona is no longer chosen by account name: `puppets.yaml` says which puppet uses which
persona file. The original primer prompts work unchanged as persona files.

## Differences that matter when comparing results

- **Answer parsing.** The score is read from the start of the model's answer, so colons inside
  the reasoning (for example time stamps) cannot be mistaken for the separator. Answers that do not
  follow the format are stored as `parse_error` and are never liked.
- **Threshold.** `like_threshold: 4` equals the prototype's `score > 3`.
- **Blocked answers.** If the model refuses to answer, the post is stored as `blocked` and not liked.
- **Exposures.** Every appearance of a post in a feed is recorded; a post is rated once per persona
  and liked at most once. Diversity measures based on "rows per run" should use the `exposures`
  table (or the `feed` view).
- **Model.** The Gemini versions used in the papers have been retired by Google. Ratings from the
  current default model are not directly comparable; run a [reliability check](reliability.md).
- **Media.** The model receives the media file directly instead of a storage-bucket link, so no
  Google Cloud project is required any more.
- **Database.** The schema is new and the same for all platforms. Old databases are not converted
  automatically.
