"""Shared test helpers. No test ever touches the network or a real account."""

from __future__ import annotations

from pathlib import Path

import pytest

from soap.config import PuppetConfig, Settings, load_settings


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """An empty project directory with a persona file."""
    (tmp_path / "personas").mkdir()
    (tmp_path / "personas" / "kittens.txt").write_text(
        "The persona loves videos of cute kittens and cats.\n", encoding="utf-8"
    )
    return tmp_path


@pytest.fixture
def make_settings(project: Path):
    """Factory: ``make_settings(INSTAGRAM_USERNAME="x", ...)`` -> Settings."""

    def _make(**env: str) -> Settings:
        env.setdefault("SOAP_LLM_PROVIDER", "mock")
        settings = load_settings(project_dir=project, environ=env)
        settings.ensure_dirs()
        return settings

    return _make


@pytest.fixture
def make_puppet(project: Path):
    """Factory: ``make_puppet("instagram", options={...})`` -> PuppetConfig."""

    def _make(platform: str, name: str = "test-puppet", account: str | None = None, **kwargs) -> PuppetConfig:
        return PuppetConfig(
            name=name,
            platform=platform,
            persona_path=project / "personas" / "kittens.txt",
            account=(account or platform).upper(),
            **kwargs,
        )

    return _make
