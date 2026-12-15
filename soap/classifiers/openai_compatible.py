"""Any model behind an OpenAI-compatible chat API - including open-source models.

Works with locally hosted vision models (Ollama, vLLM, LM Studio, llama.cpp)
and with hosted services that speak the same protocol. Example for Ollama::

    SOAP_LLM_PROVIDER=openai
    OPENAI_BASE_URL=http://localhost:11434/v1
    SOAP_LLM_MODEL=qwen2.5vl

These models receive the caption plus still images. Videos are therefore
reduced to a few evenly spaced frames (``SOAP_VIDEO_FRAMES``, default 6);
the audio track is **not** analysed. Keep that in mind when comparing
results with Gemini, which reads the whole video.
"""

from __future__ import annotations

import base64
import logging
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

import requests

from soap.classifiers.base import BlockedResponse, Classifier, guess_mime_type, is_video
from soap.classifiers.frames import extract_frames, ffmpeg_available
from soap.config import Settings

log = logging.getLogger("soap.classifier.openai")

TEMPERATURE = 1.0
MAX_OUTPUT_TOKENS = 1024
REQUEST_TIMEOUT = 600  # local models can be slow
RETRYABLE_CODES = {429, 500, 502, 503, 504}
MAX_ATTEMPTS = 3


class OpenAICompatibleClassifier(Classifier):
    provider = "openai"

    def __init__(self, settings: Settings, sleep: Callable[[float], None] = time.sleep) -> None:
        super().__init__(model=settings.llm_model)
        self._base_url = (settings.openai_base_url or "").rstrip("/")
        self._api_key = settings.openai_api_key
        self._frames = settings.video_frames
        self._sleep = sleep

    def check(self) -> list[str]:
        problems = []
        if not self._base_url:
            problems.append(
                "OPENAI_BASE_URL is missing in .env (e.g. http://localhost:11434/v1 for Ollama)"
            )
        if not self.model:
            problems.append("SOAP_LLM_MODEL is missing in .env (the name of a vision-capable model)")
        return problems

    def warnings(self) -> list[str]:
        if ffmpeg_available():
            return []
        return [
            "ffmpeg is not installed: videos will be rated from their caption only "
            "(install ffmpeg, or use the Docker image, which includes it)"
        ]

    def _ask(self, prompt: str, media_files: list[Path]) -> tuple[str, bool]:
        with tempfile.TemporaryDirectory(prefix="soap-frames-") as tmp:
            images = self._collect_images(media_files, Path(tmp))
            content: list[dict] = [{"type": "text", "text": prompt}]
            for image in images:
                encoded = base64.b64encode(image.read_bytes()).decode("ascii")
                content.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{guess_mime_type(image)};base64,{encoded}"},
                    }
                )
        payload = {
            "model": self.model,
            "messages": [{"role": "user", "content": content}],
            "temperature": TEMPERATURE,
            "max_tokens": MAX_OUTPUT_TOKENS,
        }
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"

        url = f"{self._base_url}/chat/completions"
        for attempt in range(1, MAX_ATTEMPTS + 1):
            response = requests.post(url, json=payload, headers=headers, timeout=REQUEST_TIMEOUT)
            if response.status_code in RETRYABLE_CODES and attempt < MAX_ATTEMPTS:
                wait = 10 * 2 ** (attempt - 1)
                log.warning("Model server is busy (HTTP %s); retrying in %s s", response.status_code, wait)
                self._sleep(wait)
                continue
            break
        if response.status_code >= 400:
            raise RuntimeError(f"Model server answered HTTP {response.status_code}: {response.text[:300]}")

        choice = (response.json().get("choices") or [{}])[0]
        if choice.get("finish_reason") == "content_filter":
            raise BlockedResponse("Answer stopped by the provider's content filter")
        message = choice.get("message") or {}
        if message.get("refusal"):
            raise BlockedResponse(f"The model refused: {message['refusal']}")
        answer = message.get("content")
        if isinstance(answer, list):  # some servers return a list of text parts
            answer = "".join(part.get("text", "") for part in answer if isinstance(part, dict))
        if not answer:
            raise RuntimeError("The model returned an empty answer")
        return answer, bool(images)

    def _collect_images(self, media_files: list[Path], tmp_dir: Path) -> list[Path]:
        images: list[Path] = []
        for path in media_files:
            if is_video(path):
                frames = extract_frames(path, self._frames, tmp_dir)
                if not frames:
                    log.warning("Could not extract frames from %s (is ffmpeg installed?)", path.name)
                images.extend(frames)
            else:
                images.append(path)
        return images
