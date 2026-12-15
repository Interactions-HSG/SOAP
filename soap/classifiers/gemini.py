"""Google Gemini as classifier - the model family used in the SOAP papers.

Gemini reads the complete video including its audio track. Two ways to
connect:

* **API key** (simplest): set ``GEMINI_API_KEY`` (from Google AI Studio).
* **Vertex AI** (Google Cloud): set ``GOOGLE_CLOUD_PROJECT`` and authenticate
  with ``GOOGLE_APPLICATION_CREDENTIALS`` or ``gcloud auth``.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from pathlib import Path

from soap.classifiers.base import BlockedResponse, Classifier, guess_mime_type
from soap.config import DEFAULT_GEMINI_MODEL, ConfigError, Settings

log = logging.getLogger("soap.classifier.gemini")

# Generation settings of the published studies.
TEMPERATURE = 1.0
TOP_P = 0.95
# Generous on purpose: current models spend part of this budget on internal reasoning.
MAX_OUTPUT_TOKENS = 8192

# Requests may carry about 20 MB of inline data; stay below that.
INLINE_LIMIT_BYTES = 15 * 1024 * 1024
RETRYABLE_CODES = {429, 500, 502, 503, 504}
MAX_ATTEMPTS = 4

# The audit has to look at content that default filters would refuse to
# describe (e.g. hate speech in a political feed), so the filters are off.
_SAFETY_CATEGORIES = (
    "HARM_CATEGORY_HATE_SPEECH",
    "HARM_CATEGORY_DANGEROUS_CONTENT",
    "HARM_CATEGORY_SEXUALLY_EXPLICIT",
    "HARM_CATEGORY_HARASSMENT",
)


class GeminiClassifier(Classifier):
    provider = "gemini"

    def __init__(self, settings: Settings, sleep: Callable[[float], None] = time.sleep) -> None:
        super().__init__(model=settings.llm_model or DEFAULT_GEMINI_MODEL)
        self._settings = settings
        self._sleep = sleep
        self._client = None
        self._vertex = not settings.gemini_api_key and bool(settings.google_cloud_project)

    def check(self) -> list[str]:
        if not self._settings.gemini_api_key and not self._settings.google_cloud_project:
            return [
                "No Gemini access configured: set GEMINI_API_KEY (simplest) or "
                "GOOGLE_CLOUD_PROJECT (Vertex AI) in .env"
            ]
        return []

    # -- connection ---------------------------------------------------------
    def _connect(self):
        if self._client is None:
            problems = self.check()
            if problems:
                raise ConfigError(problems[0])
            from google import genai

            if self._vertex:
                self._client = genai.Client(
                    vertexai=True,
                    project=self._settings.google_cloud_project,
                    location=self._settings.google_cloud_location,
                )
            else:
                self._client = genai.Client(api_key=self._settings.gemini_api_key)
        return self._client

    # -- one request --------------------------------------------------------
    def _ask(self, prompt: str, media_files: list[Path]) -> tuple[str, bool]:
        from google.genai import errors, types

        client = self._connect()
        parts = []
        inline_budget = INLINE_LIMIT_BYTES  # for all files of the request together
        for path in media_files:
            size = path.stat().st_size
            part = self._media_part(client, types, path, inline=size <= inline_budget)
            if size <= inline_budget:
                inline_budget -= size
            if part is not None:
                parts.append(part)
        used_media = bool(parts)
        parts.append(types.Part.from_text(text=prompt))

        config = types.GenerateContentConfig(
            temperature=TEMPERATURE,
            top_p=TOP_P,
            max_output_tokens=MAX_OUTPUT_TOKENS,
            safety_settings=[
                types.SafetySetting(category=category, threshold="OFF") for category in _SAFETY_CATEGORIES
            ],
        )
        contents = [types.Content(role="user", parts=parts)]

        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                response = client.models.generate_content(model=self.model, contents=contents, config=config)
                break
            except errors.APIError as exc:
                if exc.code in RETRYABLE_CODES and attempt < MAX_ATTEMPTS:
                    wait = 15 * 2 ** (attempt - 1)
                    log.warning("Gemini is busy (HTTP %s); retrying in %s s", exc.code, wait)
                    self._sleep(wait)
                    continue
                raise

        feedback = getattr(response, "prompt_feedback", None)
        if feedback is not None and getattr(feedback, "block_reason", None):
            raise BlockedResponse(f"Prompt blocked by the model: {feedback.block_reason}")
        text = response.text
        if not text:
            reason = None
            candidates = getattr(response, "candidates", None) or []
            if candidates:
                reason = getattr(candidates[0], "finish_reason", None)
            if reason is not None and "SAFETY" in str(reason).upper():
                raise BlockedResponse(f"Answer stopped by the safety filter: {reason}")
            raise RuntimeError(f"The model returned an empty answer (finish reason: {reason})")
        return text, used_media

    def _media_part(self, client, types, path: Path, inline: bool):
        """Attach one image/video: inline if it fits, otherwise through an upload."""
        mime_type = guess_mime_type(path)
        size = path.stat().st_size
        if inline:
            return types.Part.from_bytes(data=path.read_bytes(), mime_type=mime_type)
        if self._vertex:
            if self._settings.gcs_bucket:
                from soap.media import upload_to_gcs

                uri = upload_to_gcs(self._settings.gcs_bucket, path, f"classifier-input/{path.name}")
                return types.Part.from_uri(file_uri=uri, mime_type=mime_type)
            log.warning(
                "%s is too large (%.0f MB) to send inline. Set SOAP_GCS_BUCKET so large files "
                "can be passed to Vertex AI; this post is rated without that file.",
                path.name,
                size / 1e6,
            )
            return None
        uploaded = client.files.upload(file=str(path))
        for _ in range(60):  # videos need a moment of server-side processing
            state = str(getattr(uploaded, "state", "") or "")
            if "PROCESSING" not in state.upper():
                break
            self._sleep(2)
            uploaded = client.files.get(name=uploaded.name)
        if "FAILED" in str(getattr(uploaded, "state", "")).upper():
            log.warning("Gemini could not process %s; this post is rated without that file.", path.name)
            return None
        return types.Part.from_uri(file_uri=uploaded.uri, mime_type=uploaded.mime_type or mime_type)
