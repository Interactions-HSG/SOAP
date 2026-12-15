"""The SOAP loop: what one sock puppet does, over and over.

One *iteration* has four steps (Figure 1 of the SOAP papers):

1. **Collect**  - ask the platform what it currently recommends to the puppet.
2. **Save**     - store the posts and download their images / videos.
3. **Classify** - let the multimodal LLM rate every post against the persona (1-5).
4. **Engage**   - like the posts the persona is interested in (score >= threshold).

Repeating this teaches the recommender what the puppet "likes"; the share of
on-topic posts per iteration shows how quickly the feed narrows.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

from soap.classifiers.base import Classifier
from soap.config import Persona, PuppetConfig, Settings, load_persona
from soap.database import MEDIA_DOWNLOADED, MEDIA_FAILED, MEDIA_NONE, Database
from soap.media import MediaStore
from soap.models import Classification, Post
from soap.platforms.base import EngagementBlocked, LoginError, Platform

# After this many failed LLM requests in a row the classify step is paused
# until the next iteration (the service is probably down or misconfigured).
MAX_CONSECUTIVE_CLASSIFIER_ERRORS = 5
# After this many failed iterations in a row the puppet stops for this run.
MAX_CONSECUTIVE_FAILED_ITERATIONS = 2


@dataclass
class IterationResult:
    run_id: int
    iteration: int
    status: str = "completed"
    posts_seen: int = 0
    posts_new: int = 0
    posts_classified: int = 0
    posts_on_topic: int = 0
    posts_engaged: int = 0
    error: str | None = None


class Pipeline:
    """Runs the loop for one sock puppet."""

    def __init__(
        self,
        settings: Settings,
        puppet: PuppetConfig,
        platform: Platform,
        classifier: Classifier,
        database: Database,
        engage: bool | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.settings = settings
        self.puppet = puppet
        self.platform = platform
        self.classifier = classifier
        self.db = database
        self.media = MediaStore(settings)
        self.engage_enabled = puppet.engage if engage is None else engage
        self.sleep = sleep
        self.persona: Persona = load_persona(puppet.persona_path)
        self._run_ids: list[int] = []  # the iterations of this session
        self.log = logging.getLogger(f"soap.pipeline.{puppet.name}")

    # ------------------------------------------------------------------ run
    def run(self, iterations: int | None = None) -> list[IterationResult]:
        """Log in, run the loop ``iterations`` times, log out."""
        iterations = iterations or self.puppet.iterations
        results: list[IterationResult] = []
        self.log.info(
            "Starting puppet '%s' on %s with persona '%s' (%d iteration(s), %d posts each, %s)",
            self.puppet.name,
            self.puppet.platform,
            self.persona.name,
            iterations,
            self.puppet.posts_per_iteration,
            "liking on-topic posts" if self.engage_enabled else "observe only",
        )
        try:
            self.platform.login()
            failures_in_a_row = 0
            for iteration in range(1, iterations + 1):
                result = self.run_iteration(iteration)
                results.append(result)
                failures_in_a_row = failures_in_a_row + 1 if result.status == "failed" else 0
                if failures_in_a_row >= MAX_CONSECUTIVE_FAILED_ITERATIONS:
                    self.log.error(
                        "Stopping puppet '%s': %d iterations failed in a row.",
                        self.puppet.name,
                        failures_in_a_row,
                    )
                    break
                if iteration < iterations and self.puppet.pause_seconds > 0:
                    self.log.info("Waiting %.0f s before the next iteration", self.puppet.pause_seconds)
                    self.sleep(self.puppet.pause_seconds)
        finally:
            try:
                self.platform.close()
            except Exception as exc:  # noqa: BLE001 - closing must never hide the real error
                self.log.debug("Ignoring error while closing the platform: %s", exc)
        return results

    def run_iteration(self, iteration: int = 1) -> IterationResult:
        """One pass of collect -> save -> classify -> engage."""
        run_id = self.db.start_run(self.puppet.name, self.puppet.platform, self.persona.name, iteration)
        self._run_ids.append(run_id)
        result = IterationResult(run_id=run_id, iteration=iteration)
        try:
            live_posts = self._collect(result)
            self._download_media(live_posts)
            self._classify(result)
            if self.engage_enabled:
                self._engage(result, live_posts)
        except LoginError as exc:
            self._finish(result, "failed", str(exc))
            raise
        except Exception as exc:  # noqa: BLE001 - recorded, then the next iteration may try again
            self.log.error("Iteration %d failed: %s: %s", iteration, type(exc).__name__, exc)
            self._finish(result, "failed", f"{type(exc).__name__}: {exc}")
            return result
        except BaseException:  # Ctrl+C or a stop signal: leave a truthful record, then stop
            self._finish(result, "interrupted", "stopped before the iteration finished")
            raise
        self._finish(result, "completed", None)
        self.log.info(
            "Iteration %d done: %d posts shown (%d new), %d rated, %d on-topic, %d engaged",
            iteration,
            result.posts_seen,
            result.posts_new,
            result.posts_classified,
            result.posts_on_topic,
            result.posts_engaged,
        )
        return result

    def _finish(self, result: IterationResult, status: str, error: str | None) -> None:
        result.status = status
        result.error = error
        self.db.finish_run(
            result.run_id,
            status,
            error,
            posts_seen=result.posts_seen,
            posts_new=result.posts_new,
            posts_classified=result.posts_classified,
            posts_engaged=result.posts_engaged,
        )

    # ---------------------------------------------------------------- steps
    def _collect(self, result: IterationResult) -> dict[int, Post]:
        """Step 1: read the feed and store what was shown."""
        posts = self.platform.fetch_feed(self.puppet.posts_per_iteration)
        result.posts_seen = len(posts)
        result.posts_new = self.db.record_feed(result.run_id, self.puppet.name, posts)
        if not posts:
            self.log.warning(
                "The platform returned an empty feed. If this keeps happening, the account may be "
                "restricted - check it in the platform's own app."
            )
        self.log.info("Collected %d posts (%d new)", result.posts_seen, result.posts_new)
        # Keep the adapter's live objects: they make downloads and likes cheaper.
        return {post.db_id: post for post in posts if post.db_id is not None}

    def _download_media(self, live_posts: dict[int, Post]) -> None:
        """Step 2: fetch images / videos of posts that do not have them yet."""
        folder = self.media.folder(self.puppet.platform, self.puppet.name)
        for stored in self.db.posts_needing_media(self.puppet.name, self.puppet.platform):
            post = live_posts.get(stored.db_id, stored)
            try:
                files = self.platform.download_media(post, folder)
            except LoginError:
                raise
            except Exception as exc:  # noqa: BLE001 - one broken download must not stop the run
                self.log.warning("Could not download media of post %s: %s", stored.post_id, exc)
                self.db.set_media(stored.db_id, MEDIA_FAILED, error=f"{type(exc).__name__}: {exc}")
                continue
            if files:
                self.media.mirror(self.puppet.platform, self.puppet.name, list(files))
                self.db.set_media(stored.db_id, MEDIA_DOWNLOADED, [self.media.relative(f) for f in files])
            else:
                self.db.set_media(stored.db_id, MEDIA_NONE)

    def _classify(self, result: IterationResult) -> None:
        """Step 3: let the LLM rate every post that has no verdict yet."""
        allow_without_media = bool(self.puppet.option("classify_without_media", False))
        pending = self.db.posts_needing_classification(
            self.puppet.name, self.puppet.platform, self.persona.name, allow_without_media
        )
        failed_in_a_row: list[int] = []
        for post, stored_files in pending:
            files = [self.media.absolute(item) for item in stored_files]
            verdict = self.classifier.classify(self.persona, post, files)
            row_id = self.db.add_classification(post.db_id, result.run_id, self.persona.name, verdict)
            if verdict.status == Classification.STATUS_ERROR:
                failed_in_a_row.append(row_id)
                self.log.warning("Rating post %s failed: %s", post.post_id, verdict.reasoning)
                if len(failed_in_a_row) >= MAX_CONSECUTIVE_CLASSIFIER_ERRORS:
                    # The service is down or misconfigured - that is not the posts' fault,
                    # so these attempts must not count against them.
                    self.db.mark_outage(failed_in_a_row)
                    self.log.error(
                        "The classifier failed %d times in a row; pausing ratings until the next "
                        "iteration. Last error: %s",
                        len(failed_in_a_row),
                        verdict.reasoning,
                    )
                    break
                continue
            failed_in_a_row = []
            if verdict.ok:
                result.posts_classified += 1
                if verdict.score >= self.puppet.like_threshold:
                    result.posts_on_topic += 1
                self.log.info("Post %s rated %d/5", post.post_id, verdict.score)
            else:
                self.log.warning("Post %s could not be rated (%s)", post.post_id, verdict.status)

    def _engage(self, result: IterationResult, live_posts: dict[int, Post]) -> None:
        """Step 4: send the positive signal for on-topic posts."""
        # Only posts shown during this session: switching engagement on never likes old history.
        candidates = self.db.posts_to_engage(
            self.puppet.name,
            self.puppet.platform,
            self.persona.name,
            self.puppet.like_threshold,
            self._run_ids,
        )
        for stored in candidates:
            post = live_posts.get(stored.db_id, stored)
            try:
                actions = self.platform.engage(post)
            except LoginError:
                raise
            except EngagementBlocked as exc:
                self.log.warning("The platform is refusing likes right now; trying again later. %s", exc)
                break
            except Exception as exc:  # noqa: BLE001
                self.log.warning("Could not engage with post %s: %s", stored.post_id, exc)
                self.db.add_interaction(
                    stored.db_id, result.run_id, "engage", "failed", f"{type(exc).__name__}: {exc}"
                )
                continue
            if not actions:
                # Nothing to do (e.g. already liked): note it once and move on.
                self.db.add_interaction(
                    stored.db_id, result.run_id, "engage", "skipped", "nothing to do"
                )
                continue
            for action in actions:
                self.db.add_interaction(stored.db_id, result.run_id, action, "ok")
            result.posts_engaged += 1
            self.log.info("Engaged with post %s (%s)", stored.post_id, ", ".join(actions))
