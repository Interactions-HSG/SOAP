"""Classifier back-ends, tested against fake servers (no network, no API key)."""

from __future__ import annotations

import base64
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from soap.classifiers import build_classifier
from soap.classifiers.frames import extract_frames
from soap.classifiers.gemini import GeminiClassifier
from soap.classifiers.mock import MockClassifier
from soap.classifiers.openai_compatible import OpenAICompatibleClassifier
from soap.config import Persona
from soap.models import Post

PERSONA = Persona(name="kittens", text="The user loves kittens.")
POST = Post(platform="demo", post_id="1", text="A kitten video", author="cat_account")


# ----------------------------------------------------------------- factory
def test_factory_selects_the_provider(make_settings):
    assert isinstance(build_classifier(make_settings()), MockClassifier)
    assert isinstance(build_classifier(make_settings(SOAP_LLM_PROVIDER="gemini")), GeminiClassifier)
    openai = build_classifier(make_settings(SOAP_LLM_PROVIDER="openai", SOAP_LLM_MODEL="llava"))
    assert isinstance(openai, OpenAICompatibleClassifier) and openai.model == "llava"


def test_mock_classifier_matches_keywords():
    mock = MockClassifier()
    assert mock.classify(PERSONA, POST).score == 3
    assert mock.classify(PERSONA, Post(platform="demo", post_id="2", text="Football")).score == 1


# ------------------------------------------------------------------ Gemini
class FakeGenaiClient:
    """Stands in for google.genai.Client and records what SOAP sends."""

    instances: list[FakeGenaiClient] = []
    script: list = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.requests = []
        self.uploads = []
        self.models = SimpleNamespace(generate_content=self._generate)
        self.files = SimpleNamespace(upload=self._upload, get=self._get)
        FakeGenaiClient.instances.append(self)

    def _generate(self, **kwargs):
        self.requests.append(kwargs)
        item = FakeGenaiClient.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def _upload(self, file):
        self.uploads.append(file)
        return SimpleNamespace(name="files/abc", state="PROCESSING", uri="https://files/abc", mime_type="video/mp4")

    def _get(self, name):
        return SimpleNamespace(name=name, state="ACTIVE", uri="https://files/abc", mime_type="video/mp4")


def answer(text, **extra):
    return SimpleNamespace(text=text, prompt_feedback=None, candidates=[], **extra)


@pytest.fixture
def gemini(monkeypatch, make_settings):
    from google import genai

    FakeGenaiClient.instances, FakeGenaiClient.script = [], []
    monkeypatch.setattr(genai, "Client", FakeGenaiClient)

    def build(**env):
        env.setdefault("SOAP_LLM_PROVIDER", "gemini")
        naps = []
        classifier = GeminiClassifier(make_settings(**env), sleep=naps.append)
        return classifier, naps

    return build


def test_gemini_needs_a_key_or_a_project(gemini):
    classifier, _ = gemini()
    assert "GEMINI_API_KEY" in classifier.check()[0]
    result = classifier.classify(PERSONA, POST)
    assert result.status == "error" and "GEMINI_API_KEY" in result.reasoning
    assert gemini(GEMINI_API_KEY="k")[0].check() == []
    assert gemini(GOOGLE_CLOUD_PROJECT="p")[0].check() == []


def test_gemini_api_key_request_with_inline_video(gemini, tmp_path):
    video = tmp_path / "1.mp4"
    video.write_bytes(b"video-bytes")
    classifier, _ = gemini(GEMINI_API_KEY="k", SOAP_LLM_MODEL="gemini-test")
    FakeGenaiClient.script = [answer("5:All kittens: really")]
    result = classifier.classify(PERSONA, POST, [video, tmp_path / "missing.mp4"])

    assert (result.status, result.score, result.reasoning) == ("ok", 5, "All kittens: really")
    assert result.used_media and result.model == "gemini-test" and "A kitten video" in result.prompt
    client = FakeGenaiClient.instances[0]
    assert client.kwargs == {"api_key": "k"}
    request = client.requests[0]
    assert request["model"] == "gemini-test"
    parts = request["contents"][0].parts
    assert parts[0].inline_data.data == b"video-bytes" and parts[0].inline_data.mime_type == "video/mp4"
    assert "The user loves kittens." in parts[1].text
    config = request["config"]
    assert config.temperature == 1.0 and len(config.safety_settings) == 4


def test_gemini_vertex_mode(gemini):
    classifier, _ = gemini(GOOGLE_CLOUD_PROJECT="my-project", GOOGLE_CLOUD_LOCATION="europe-west4")
    FakeGenaiClient.script = [answer("1:no")]
    result = classifier.classify(PERSONA, POST)
    assert result.score == 1 and not result.used_media
    assert FakeGenaiClient.instances[0].kwargs == {
        "vertexai": True, "project": "my-project", "location": "europe-west4"}


def test_gemini_large_files_go_through_the_files_api(gemini, tmp_path, monkeypatch):
    import soap.classifiers.gemini as module

    monkeypatch.setattr(module, "INLINE_LIMIT_BYTES", 4)
    video = tmp_path / "1.mp4"
    video.write_bytes(b"larger than four bytes")
    classifier, naps = gemini(GEMINI_API_KEY="k")
    FakeGenaiClient.script = [answer("4:yes")]
    result = classifier.classify(PERSONA, POST, [video])
    client = FakeGenaiClient.instances[0]
    assert client.uploads == [str(video)] and naps == [2]
    assert client.requests[0]["contents"][0].parts[0].file_data.file_uri == "https://files/abc"
    assert result.used_media


def test_gemini_retries_when_rate_limited(gemini):
    from google.genai import errors

    classifier, naps = gemini(GEMINI_API_KEY="k")
    busy = errors.APIError(429, {"error": {"message": "quota", "status": "RESOURCE_EXHAUSTED"}})
    FakeGenaiClient.script = [busy, busy, answer("3:ok")]
    assert classifier.classify(PERSONA, POST).score == 3
    assert naps == [15, 30]

    FakeGenaiClient.script = [errors.APIError(400, {"error": {"message": "bad", "status": "INVALID_ARGUMENT"}})]
    result = classifier.classify(PERSONA, POST)
    assert result.status == "error" and "400" in result.reasoning


def test_gemini_blocked_and_unparseable_answers(gemini):
    classifier, _ = gemini(GEMINI_API_KEY="k")
    FakeGenaiClient.script = [
        SimpleNamespace(text=None, prompt_feedback=SimpleNamespace(block_reason="SAFETY"), candidates=[]),
        SimpleNamespace(text=None, prompt_feedback=None, candidates=[SimpleNamespace(finish_reason="SAFETY")]),
        SimpleNamespace(text=None, prompt_feedback=None, candidates=[SimpleNamespace(finish_reason="MAX_TOKENS")]),
        answer("I think this is a lovely video."),
    ]
    statuses = [classifier.classify(PERSONA, POST).status for _ in range(4)]
    assert statuses == ["blocked", "blocked", "error", "parse_error"]


# ------------------------------------------------------- OpenAI-compatible
class FakeResponse:
    def __init__(self, status_code=200, content="4:kittens", finish_reason="stop", refusal=None):
        self.status_code = status_code
        self.text = "server said no"
        self._body = {"choices": [{"finish_reason": finish_reason,
                                   "message": {"content": content, "refusal": refusal}}]}

    def json(self):
        return self._body


@pytest.fixture
def openai(monkeypatch, make_settings):
    import soap.classifiers.openai_compatible as module

    calls, script = [], []

    def fake_post(url, json, headers, timeout):
        calls.append(SimpleNamespace(url=url, json=json, headers=headers))
        return script.pop(0) if script else FakeResponse()

    monkeypatch.setattr(module.requests, "post", fake_post)

    def build(**env):
        env = {"SOAP_LLM_PROVIDER": "openai", "OPENAI_BASE_URL": "http://localhost:11434/v1/",
               "SOAP_LLM_MODEL": "llava", **env}
        return OpenAICompatibleClassifier(make_settings(**env), sleep=lambda s: None)

    return SimpleNamespace(build=build, calls=calls, script=script, module=module)


def test_openai_check(make_settings):
    problems = OpenAICompatibleClassifier(make_settings(SOAP_LLM_PROVIDER="openai")).check()
    assert len(problems) == 2 and "OPENAI_BASE_URL" in problems[0] and "SOAP_LLM_MODEL" in problems[1]


def test_openai_request_with_image(openai, tmp_path):
    image = tmp_path / "1.jpg"
    image.write_bytes(b"jpeg-bytes")
    result = openai.build(OPENAI_API_KEY="token").classify(PERSONA, POST, [image])
    assert (result.status, result.score, result.used_media) == ("ok", 4, True)
    call = openai.calls[0]
    assert call.url == "http://localhost:11434/v1/chat/completions"
    assert call.headers["Authorization"] == "Bearer token"
    assert call.json["model"] == "llava"
    text_part, image_part = call.json["messages"][0]["content"]
    assert "The user loves kittens." in text_part["text"]
    expected = "data:image/jpeg;base64," + base64.b64encode(b"jpeg-bytes").decode()
    assert image_part["image_url"]["url"] == expected


def test_openai_without_key_sends_no_auth_header(openai):
    openai.build().classify(PERSONA, POST)
    assert "Authorization" not in openai.calls[0].headers
    assert len(openai.calls[0].json["messages"][0]["content"]) == 1


def test_openai_videos_become_frames(openai, tmp_path, monkeypatch):
    video = tmp_path / "1.mp4"
    video.write_bytes(b"video")

    def fake_frames(path, count, out_dir):
        frames = []
        for index in range(count):
            frame = out_dir / f"f{index}.jpg"
            frame.write_bytes(b"frame")
            frames.append(frame)
        return frames

    monkeypatch.setattr(openai.module, "extract_frames", fake_frames)
    result = openai.build(SOAP_VIDEO_FRAMES="3").classify(PERSONA, POST, [video])
    assert result.used_media and len(openai.calls[0].json["messages"][0]["content"]) == 4

    # without ffmpeg the post is still rated, from its text alone
    monkeypatch.setattr(openai.module, "extract_frames", lambda path, count, out_dir: [])
    result = openai.build().classify(PERSONA, POST, [video])
    assert result.status == "ok" and not result.used_media


def test_openai_errors_refusals_and_retries(openai):
    classifier = openai.build()
    openai.script.extend([FakeResponse(503), FakeResponse(content="2:meh")])
    assert classifier.classify(PERSONA, POST).score == 2

    openai.script.append(FakeResponse(401))
    result = classifier.classify(PERSONA, POST)
    assert result.status == "error" and "401" in result.reasoning

    openai.script.append(FakeResponse(finish_reason="content_filter"))
    assert classifier.classify(PERSONA, POST).status == "blocked"
    openai.script.append(FakeResponse(content=None, refusal="I cannot help with that"))
    assert classifier.classify(PERSONA, POST).status == "blocked"
    openai.script.append(FakeResponse(content=""))
    assert classifier.classify(PERSONA, POST).status == "error"


# ------------------------------------------------------------------ frames
@pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="ffmpeg not installed")
def test_extract_frames_from_a_real_video(tmp_path):
    video = tmp_path / "clip.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=10",
         "-pix_fmt", "yuv420p", str(video)],
        check=True,
    )
    frames = extract_frames(video, 3, tmp_path / "frames")
    assert len(frames) == 3
    assert all(frame.read_bytes()[:2] == b"\xff\xd8" for frame in frames)  # JPEG files


def test_extract_frames_of_a_broken_file_returns_nothing(tmp_path):
    broken = tmp_path / "broken.mp4"
    broken.write_bytes(b"not a video")
    assert extract_frames(broken, 3, tmp_path / "frames") == []
