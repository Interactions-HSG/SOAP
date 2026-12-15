"""End-to-end checks of the ``soap`` command using the offline demo platform."""

from __future__ import annotations

import csv
from pathlib import Path

import pytest

from soap.cli import main

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def workdir(tmp_path, monkeypatch):
    """An empty project folder; the real environment is hidden from SOAP."""
    for key in ("SOAP_LLM_PROVIDER", "SOAP_DATA_DIR", "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_CLOUD_PROJECT"):
        monkeypatch.delenv(key, raising=False)
    return tmp_path


def soap(workdir: Path, *args: str) -> int:
    return main(["--project-dir", str(workdir), *args])


def write_demo_project(workdir: Path, extra_env: str = "") -> None:
    (workdir / "personas").mkdir()
    (workdir / "personas" / "kittens.txt").write_text("The user loves kittens.\n", encoding="utf-8")
    (workdir / ".env").write_text("SOAP_LLM_PROVIDER=mock\n" + extra_env, encoding="utf-8")
    (workdir / "puppets.yaml").write_text(
        "defaults: {pause_seconds: 0, iterations: 2, posts_per_iteration: 5, like_threshold: 3}\n"
        "puppets:\n"
        "  - {name: kitty, platform: demo, persona: personas/kittens.txt}\n"
        "  - {name: watcher, platform: demo, persona: personas/kittens.txt, engage: false}\n",
        encoding="utf-8",
    )


def test_no_command_prints_help(capsys):
    assert main([]) == 0
    assert "soap demo" in capsys.readouterr().out


def test_demo_runs_offline_and_shows_the_bubble(workdir, capsys):
    assert soap(workdir, "demo") == 0
    out = capsys.readouterr().out
    assert "invented data" in out and "on-topic" in out
    assert (workdir / "data" / "demo" / "soap.db").is_file()
    assert not (workdir / "data" / "soap.db").exists()  # the demo never touches real data


def test_init_creates_config_without_overwriting(workdir, capsys):
    assert soap(workdir, "init") == 0
    env_file = workdir / ".env"
    assert env_file.read_text(encoding="utf-8") == (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    assert (workdir / "puppets.yaml").is_file() and (workdir / "personas" / "aviation.txt").is_file()
    assert (workdir / "data" / "soap.db").is_file()
    assert env_file.stat().st_mode & 0o077 == 0  # private to the user

    env_file.write_text("MINE=1\n", encoding="utf-8")
    assert soap(workdir, "init") == 0
    assert env_file.read_text(encoding="utf-8") == "MINE=1\n"
    assert "already exists" in capsys.readouterr().out


def test_check_reports_missing_credentials(workdir, capsys):
    soap(workdir, "init")
    capsys.readouterr()
    assert soap(workdir, "check") == 1
    out = capsys.readouterr().out
    assert "GEMINI_API_KEY" in out
    assert "INSTAGRAM_USERNAME is missing" in out and "INSTAGRAM_PASSWORD is missing" in out


def test_check_passes_for_a_complete_configuration(workdir, capsys):
    write_demo_project(workdir)
    assert soap(workdir, "check") == 0
    assert "Everything looks good" in capsys.readouterr().out


def test_run_status_export(workdir, capsys):
    write_demo_project(workdir)
    assert soap(workdir, "run") == 0
    assert (workdir / "data" / "logs" / "soap.log").is_file()

    capsys.readouterr()
    assert soap(workdir, "status") == 0
    out = capsys.readouterr().out
    assert out.count("kitty") == 2 and out.count("watcher") == 2

    assert soap(workdir, "status", "--puppet", "watcher") == 0
    assert "kitty" not in capsys.readouterr().out

    assert soap(workdir, "export", "--out", "out") == 0
    with (workdir / "out" / "feed.csv").open(encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 20  # 2 puppets x 2 iterations x 5 posts
    assert {row["puppet"] for row in rows} == {"kitty", "watcher"}
    assert all(row["actions"] == "" for row in rows if row["puppet"] == "watcher")
    assert all(row["score"] for row in rows)


def test_run_options(workdir, capsys):
    write_demo_project(workdir)
    assert soap(workdir, "run", "--puppet", "kitty", "--iterations", "1", "--posts", "3", "--no-engage") == 0
    capsys.readouterr()
    soap(workdir, "status")
    lines = [line for line in capsys.readouterr().out.splitlines() if "demo" in line]
    assert len(lines) == 1 and "watcher" not in lines[0]
    assert lines[0].split()[-1] == "0"  # nothing liked
    assert lines[0].split()[5] == "3"  # three posts shown


def test_run_refuses_to_start_with_an_incomplete_configuration(workdir, capsys):
    write_demo_project(workdir)
    (workdir / ".env").write_text("SOAP_LLM_PROVIDER=gemini\n", encoding="utf-8")
    assert soap(workdir, "run") == 2
    assert "GEMINI_API_KEY" in capsys.readouterr().err
    assert soap(workdir, "run", "--puppet", "nobody") == 2


def test_status_and_export_without_data(workdir, capsys):
    assert soap(workdir, "status") == 0
    assert soap(workdir, "export") == 0
    assert capsys.readouterr().out.count("No data yet") == 2
    assert not (workdir / "exports").exists()


def test_check_points_out_misspelled_options(workdir, capsys):
    write_demo_project(workdir)
    text = (workdir / "puppets.yaml").read_text(encoding="utf-8")
    (workdir / "puppets.yaml").write_text(
        text.replace("engage: false}", "engage: false, options: {sead: 3, classify_without_media: true}}"),
        encoding="utf-8",
    )
    assert soap(workdir, "check") == 0  # a hint, not an error
    out = capsys.readouterr().out
    assert "note: option(s) sead are not used by the demo platform" in out
    assert "classify_without_media" in out.split("known:")[1]


def test_reliability_command_is_available(workdir, capsys):
    write_demo_project(workdir)
    assert soap(workdir, "run", "--puppet", "kitty", "--iterations", "1") == 0
    capsys.readouterr()
    assert soap(workdir, "reliability", "intra", "--puppet", "kitty", "--sample", "3", "--repeats", "2") == 0
    assert "ICC" in capsys.readouterr().out
    assert soap(workdir, "export", "--out", "out") == 0
    assert (workdir / "out" / "reliability_ratings.csv").is_file()
