"""Configuration: secrets come from ``.env``, the study design from ``puppets.yaml``.

* ``.env`` holds everything that must stay private (passwords, API keys).
* ``puppets.yaml`` describes the sock puppets: which platform each one lives
  on and which persona (topic prompt) drives its behaviour.

Nothing in this module talks to the network.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import dotenv_values

SUPPORTED_PLATFORMS = ("instagram", "tiktok", "x", "bluesky", "demo")
SUPPORTED_LLM_PROVIDERS = ("gemini", "openai", "mock")

# Google retires model versions regularly; change SOAP_LLM_MODEL in .env when it does.
# (The published studies used Gemini 1.5 Flash and 2.5 Flash, which are retired.)
DEFAULT_GEMINI_MODEL = "gemini-3.8-flash"

DEFAULT_PUPPETS_FILE = "puppets.yaml"
DEFAULT_ENV_FILE = ".env"

_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


class ConfigError(Exception):
    """The configuration is incomplete or wrong. The message is meant for the user."""


# ---------------------------------------------------------------------------
# Global settings (.env)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Settings:
    """Project-wide settings, read from the environment / the ``.env`` file."""

    project_dir: Path
    data_dir: Path
    env: Mapping[str, str] = field(repr=False, default_factory=dict)

    # --- classifier (the multimodal LLM that reads the posts) ---
    llm_provider: str = "gemini"
    llm_model: str = ""
    gemini_api_key: str | None = field(default=None, repr=False)
    google_cloud_project: str | None = None
    google_cloud_location: str = "global"
    openai_base_url: str | None = None
    openai_api_key: str | None = field(default=None, repr=False)
    video_frames: int = 6

    # --- optional extras ---
    gcs_bucket: str | None = None
    proxy: str | None = field(default=None, repr=False)

    @property
    def database_path(self) -> Path:
        return self.data_dir / "soap.db"

    @property
    def media_dir(self) -> Path:
        return self.data_dir / "media"

    @property
    def sessions_dir(self) -> Path:
        return self.data_dir / "sessions"

    def get(self, key: str, default: str | None = None) -> str | None:
        """Return an environment value, treating empty strings as missing."""
        value = self.env.get(key)
        if value is None or str(value).strip() == "":
            return default
        return str(value).strip()

    def ensure_dirs(self) -> None:
        for directory in (self.data_dir, self.media_dir, self.sessions_dir, self.data_dir / "logs"):
            directory.mkdir(parents=True, exist_ok=True)
        # Session files contain login cookies: keep them private to the user.
        try:
            os.chmod(self.sessions_dir, 0o700)
        except OSError:
            pass


def load_settings(
    project_dir: str | Path | None = None,
    env_file: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> Settings:
    """Read ``.env`` (if present) and the process environment.

    Real environment variables win over the ``.env`` file, so the same code
    works on a laptop, in Docker and on a server.
    """
    project_dir = Path(project_dir or os.getcwd()).resolve()
    env_path = Path(env_file) if env_file else project_dir / DEFAULT_ENV_FILE
    if not env_path.is_absolute():
        env_path = project_dir / env_path

    values: dict[str, str] = {}
    if env_path.is_file():
        values.update({k: v for k, v in dotenv_values(env_path).items() if v is not None})
    values.update(os.environ if environ is None else environ)

    def get(key: str, default: str | None = None) -> str | None:
        value = values.get(key)
        if value is None or str(value).strip() == "":
            return default
        return str(value).strip()

    data_dir = Path(get("SOAP_DATA_DIR", "data"))
    if not data_dir.is_absolute():
        data_dir = project_dir / data_dir

    provider = (get("SOAP_LLM_PROVIDER", "gemini") or "gemini").lower()
    if provider not in SUPPORTED_LLM_PROVIDERS:
        raise ConfigError(
            f"SOAP_LLM_PROVIDER is '{provider}', but must be one of: "
            + ", ".join(SUPPORTED_LLM_PROVIDERS)
        )

    default_models = {"gemini": DEFAULT_GEMINI_MODEL, "openai": "", "mock": "mock"}
    frames_text = get("SOAP_VIDEO_FRAMES", "6") or "6"
    try:
        video_frames = max(1, int(frames_text))
    except ValueError as exc:
        raise ConfigError(f"SOAP_VIDEO_FRAMES must be a whole number, not '{frames_text}'.") from exc

    return Settings(
        project_dir=project_dir,
        data_dir=data_dir,
        env=values,
        llm_provider=provider,
        llm_model=get("SOAP_LLM_MODEL", default_models[provider]) or "",
        gemini_api_key=get("GEMINI_API_KEY") or get("GOOGLE_API_KEY"),
        google_cloud_project=get("GOOGLE_CLOUD_PROJECT"),
        google_cloud_location=get("GOOGLE_CLOUD_LOCATION", "global") or "global",
        openai_base_url=get("OPENAI_BASE_URL"),
        openai_api_key=get("OPENAI_API_KEY"),
        video_frames=video_frames,
        gcs_bucket=get("SOAP_GCS_BUCKET"),
        proxy=get("SOAP_PROXY"),
    )


def export_google_credentials(settings: Settings) -> None:
    """Make ``GOOGLE_APPLICATION_CREDENTIALS`` from ``.env`` visible to Google's libraries.

    Google's client libraries only look at real environment variables, not at
    our ``.env`` file. A relative path is taken relative to the project folder.
    """
    value = settings.get("GOOGLE_APPLICATION_CREDENTIALS")
    if not value:
        return
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = settings.project_dir / path
    if not path.is_file():
        raise ConfigError(
            f"GOOGLE_APPLICATION_CREDENTIALS points to {path}, but there is no such file. "
            "Fix the path in .env or leave the setting empty."
        )
    os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = str(path)


# ---------------------------------------------------------------------------
# Sock puppets (puppets.yaml)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class PuppetConfig:
    """One sock puppet: an account on a platform that follows one persona."""

    name: str
    """Free label used in the database, file names and on the command line."""

    platform: str
    persona_path: Path
    account: str
    """Prefix of this puppet's variables in ``.env`` (e.g. ``INSTAGRAM``)."""

    like_threshold: int = 4
    """Posts scored at or above this value (1-5) are liked."""

    posts_per_iteration: int = 10
    iterations: int = 3
    pause_seconds: float = 30.0
    """Waiting time between two iterations."""

    engage: bool = True
    """``False`` turns the puppet into a passive observer that never likes anything."""

    options: Mapping[str, Any] = field(default_factory=dict)
    """Platform-specific settings, see the README in each platform folder."""

    def env_key(self, key: str) -> str:
        return f"{self.account}_{key}".upper()

    def credential(self, settings: Settings, key: str, required: bool = True) -> str | None:
        """Look up ``<ACCOUNT>_<KEY>`` (for example ``INSTAGRAM_PASSWORD``)."""
        value = settings.get(self.env_key(key))
        if value is None and required:
            raise ConfigError(
                f"Puppet '{self.name}' needs {self.env_key(key)} - please add it to your .env file."
            )
        return value

    def proxy(self, settings: Settings) -> str | None:
        """Proxy URL for this puppet: ``<ACCOUNT>_PROXY`` or the global ``SOAP_PROXY``."""
        return settings.get(self.env_key("PROXY")) or settings.proxy

    def option(self, key: str, default: Any = None) -> Any:
        """A platform-specific setting from ``options:``; empty values count as not set."""
        value = self.options.get(key)
        return default if value is None else value


_PUPPET_KEYS = {
    "name",
    "platform",
    "persona",
    "account",
    "like_threshold",
    "posts_per_iteration",
    "iterations",
    "pause_seconds",
    "engage",
    "options",
}
_DEFAULT_KEYS = _PUPPET_KEYS - {"name", "platform", "persona", "account"}


def load_puppets(path: str | Path, settings: Settings) -> list[PuppetConfig]:
    """Read and validate ``puppets.yaml``."""
    path = Path(path)
    if not path.is_absolute():
        path = settings.project_dir / path
    if not path.is_file():
        raise ConfigError(
            f"Cannot find {path.name} in {path.parent}. Run 'soap init' to create it "
            "from the example, then edit it."
        )
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path.name} is not valid YAML: {exc}") from exc
    if not isinstance(document, dict) or not isinstance(document.get("puppets"), list):
        raise ConfigError(f"{path.name} must contain a list called 'puppets'.")

    defaults = document.get("defaults") or {}
    if not isinstance(defaults, dict):
        raise ConfigError(f"'defaults' in {path.name} must be a mapping of settings.")
    unknown = set(defaults) - _DEFAULT_KEYS
    if unknown:
        raise ConfigError(f"Unknown setting(s) under 'defaults' in {path.name}: {sorted(unknown)}")

    puppets: list[PuppetConfig] = []
    seen: set[str] = set()
    for index, entry in enumerate(document["puppets"], start=1):
        if not isinstance(entry, dict):
            raise ConfigError(f"Puppet #{index} in {path.name} must be a mapping of settings.")
        puppet = _build_puppet(entry, defaults, index, path)
        if puppet.name in seen:
            raise ConfigError(f"Two puppets are called '{puppet.name}'. Names must be unique.")
        seen.add(puppet.name)
        puppets.append(puppet)
    if not puppets:
        raise ConfigError(f"{path.name} does not define any puppets yet.")
    return puppets


def _build_puppet(entry: dict, defaults: dict, index: int, path: Path) -> PuppetConfig:
    where = f"Puppet #{index} in {path.name}"
    unknown = set(entry) - _PUPPET_KEYS
    if unknown:
        raise ConfigError(f"{where} has unknown setting(s): {sorted(unknown)}")

    name = str(entry.get("name") or "").strip()
    if not _NAME_PATTERN.match(name):
        raise ConfigError(
            f"{where} needs a 'name' made of letters, digits, '-', '_' or '.' (max 64 characters)."
        )
    where = f"Puppet '{name}'"

    platform = str(entry.get("platform") or "").strip().lower()
    if platform not in SUPPORTED_PLATFORMS:
        raise ConfigError(
            f"{where}: platform '{platform}' is not supported. Choose one of: "
            + ", ".join(SUPPORTED_PLATFORMS)
        )

    persona = entry.get("persona")
    if not persona:
        raise ConfigError(f"{where} needs a 'persona' (path to a prompt file in personas/).")
    persona_path = Path(str(persona))
    if not persona_path.is_absolute():
        persona_path = path.parent / persona_path
    if not persona_path.is_file():
        raise ConfigError(f"{where}: persona file not found: {persona_path}")

    merged = {**defaults, **entry}
    options = {**(defaults.get("options") or {}), **(entry.get("options") or {})}

    try:
        like_threshold = int(merged.get("like_threshold", 4))
        posts_per_iteration = int(merged.get("posts_per_iteration", 10))
        iterations = int(merged.get("iterations", 3))
        pause_seconds = float(merged.get("pause_seconds", 30))
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{where}: numeric setting has a non-numeric value ({exc}).") from exc
    if not 1 <= like_threshold <= 5:
        raise ConfigError(f"{where}: like_threshold must be between 1 and 5.")
    if posts_per_iteration < 1 or iterations < 1 or pause_seconds < 0:
        raise ConfigError(
            f"{where}: posts_per_iteration and iterations must be at least 1, "
            "pause_seconds cannot be negative."
        )
    engage = merged.get("engage", True)
    if not isinstance(engage, bool):
        raise ConfigError(f"{where}: 'engage' must be true or false.")

    account = str(entry.get("account") or platform).strip().upper()
    if not re.match(r"^[A-Z][A-Z0-9_]*$", account):
        raise ConfigError(
            f"{where}: 'account' must look like an environment variable prefix, e.g. INSTAGRAM_2."
        )

    return PuppetConfig(
        name=name,
        platform=platform,
        persona_path=persona_path,
        account=account,
        like_threshold=like_threshold,
        posts_per_iteration=posts_per_iteration,
        iterations=iterations,
        pause_seconds=pause_seconds,
        engage=engage,
        options=options,
    )


# ---------------------------------------------------------------------------
# Personas (the "primer prompts")
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Persona:
    """The topic a sock puppet is interested in, written as instructions for the LLM."""

    name: str
    text: str

    @property
    def is_full_prompt(self) -> bool:
        """``True`` for prompts that bring their own ``{post_text}`` placeholder.

        Such files are used verbatim (this is the format of the original SOAP
        "primer prompts"). Otherwise SOAP wraps the topic description in its
        standard instructions.
        """
        return "{post_text}" in self.text


def load_persona(path: str | Path) -> Persona:
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise ConfigError(f"Cannot read persona file {path}: {exc}") from exc
    # Lines starting with '#' are comments for humans, not for the model.
    text = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#")).strip()
    if not text:
        raise ConfigError(f"Persona file {path} is empty.")
    return Persona(name=path.stem, text=text)
