"""Documentation hygiene: links must resolve and examples must stay in sync with the code."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from soap.config import SUPPORTED_PLATFORMS
from soap.platforms import get_platform_class

ROOT = Path(__file__).resolve().parent.parent
MARKDOWN_FILES = sorted(
    path
    for path in ROOT.rglob("*.md")
    if not any(part.startswith(".") or part in {"data", "exports", "node_modules"} for part in path.relative_to(ROOT).parts)
)
_LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")


@pytest.mark.parametrize("markdown", MARKDOWN_FILES, ids=lambda path: str(path.relative_to(ROOT)))
def test_relative_links_resolve(markdown: Path):
    for target in _LINK.findall(markdown.read_text(encoding="utf-8")):
        if target.startswith(("http://", "https://", "mailto:", "#")):
            continue
        file_part = target.split("#", 1)[0]
        assert (markdown.parent / file_part).exists(), f"{markdown.relative_to(ROOT)} links to missing {target}"


@pytest.mark.parametrize("platform", [name for name in SUPPORTED_PLATFORMS if name != "demo"])
def test_every_platform_folder_has_a_readme_and_loads(platform: str):
    folder = ROOT / "soap" / "platforms" / platform
    assert (folder / "README.md").is_file(), f"{platform} needs a README.md"
    adapter = get_platform_class(platform)
    assert adapter.name == platform


def test_env_example_mentions_every_credential_the_adapters_need():
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    for platform in SUPPORTED_PLATFORMS:
        if platform == "demo":
            continue
        adapter = get_platform_class(platform)
        for key in adapter.required_settings:
            assert f"{key}=" in example, f".env.example lacks {key}"
        for key in adapter.required_credentials:
            assert f"{platform.upper()}_{key}=" in example, f".env.example lacks {platform.upper()}_{key}"


def test_no_secrets_or_data_files_are_tracked_by_accident():
    """The repository must never contain databases, sessions, media or a real .env."""
    forbidden_suffixes = {".db", ".sqlite", ".sqlite3", ".mp4", ".mov", ".webm", ".heic", ".log"}
    offenders = []
    for path in ROOT.rglob("*"):
        relative = path.relative_to(ROOT)
        if not path.is_file() or relative.parts[0] in {".git", ".venv", "venv", "data", "exports"}:
            continue
        if any(part in {"__pycache__", ".pytest_cache", ".ruff_cache"} for part in relative.parts):
            continue
        if path.suffix.lower() in forbidden_suffixes or path.name == ".env" or path.name == "puppets.yaml":
            offenders.append(str(relative))
        if re.match(r"session.*\.json$|.*cookies.*\.json$", path.name):
            offenders.append(str(relative))
    assert offenders == [], f"These files must not be in the repository folder: {offenders}"
