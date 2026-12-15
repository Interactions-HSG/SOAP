"""The ``soap`` command.

    soap demo      try the whole loop offline, no accounts needed
    soap init      create .env and puppets.yaml from the examples
    soap check     verify the configuration before a run
    soap run       let the sock puppets work
    soap status    summary of what was collected so far
    soap export    write the data as CSV files for R, Excel, Stata, ...
    soap reliability   check how consistently the LLM rates posts
"""

from __future__ import annotations

import argparse
import logging
import os
import shutil
import signal
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from soap import __version__, reliability
from soap.classifiers import build_classifier
from soap.config import (
    DEFAULT_PUPPETS_FILE,
    ConfigError,
    PuppetConfig,
    Settings,
    export_google_credentials,
    load_persona,
    load_puppets,
    load_settings,
)
from soap.database import Database
from soap.pipeline import Pipeline
from soap.platforms import LoginError, get_platform_class

log = logging.getLogger("soap")



def _example_dirs(project_dir: Path) -> list[Path]:
    """Folders that may hold .env.example, puppets.example.yaml and personas/."""
    candidates = [project_dir]
    if os.environ.get("SOAP_EXAMPLES_DIR"):  # set in the Docker image
        candidates.append(Path(os.environ["SOAP_EXAMPLES_DIR"]))
    candidates.append(Path(__file__).resolve().parent.parent)  # a git checkout
    return candidates


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="soap",
        description="SOAP - sock-puppet auditing of social media recommender systems.",
        epilog="First time here? Run 'soap demo', then 'soap init'.",
    )
    parser.add_argument("--version", action="version", version=f"soap {__version__}")
    parser.add_argument(
        "--project-dir", default=None, help="folder with .env, puppets.yaml and data/ (default: current folder)"
    )
    parser.add_argument("--env-file", default=None, help="path to the .env file (default: .env)")
    parser.add_argument("-v", "--verbose", action="store_true", help="show debug messages")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")

    commands.add_parser("demo", help="run the full loop offline with invented data (no accounts needed)")
    commands.add_parser("init", help="create .env and puppets.yaml from the examples")

    check = commands.add_parser("check", help="verify the configuration without contacting any platform")
    check.add_argument("--puppets", default=DEFAULT_PUPPETS_FILE, help="puppet file (default: puppets.yaml)")

    run = commands.add_parser("run", help="run the sock puppets")
    run.add_argument("--puppets", default=DEFAULT_PUPPETS_FILE, help="puppet file (default: puppets.yaml)")
    run.add_argument(
        "--puppet", action="append", metavar="NAME", help="only run this puppet (can be given several times)"
    )
    run.add_argument("--iterations", type=int, default=None, help="override the number of iterations")
    run.add_argument("--posts", type=int, default=None, help="override the posts requested per iteration")
    run.add_argument(
        "--no-engage", action="store_true", help="only observe and rate the feed, never like anything"
    )
    run.add_argument(
        "--every",
        type=float,
        default=None,
        metavar="MINUTES",
        help="keep running: start all puppets again every MINUTES minutes until stopped (Ctrl+C)",
    )

    status = commands.add_parser("status", help="show what has been collected so far")
    status.add_argument("--puppet", default=None, metavar="NAME", help="only show this puppet")
    status.add_argument(
        "--threshold", type=int, default=4, help="score from which a post counts as on-topic (default: 4)"
    )

    export = commands.add_parser("export", help="export the database to CSV files")
    export.add_argument("--out", default="exports", help="output folder (default: exports/)")

    reliability.register(commands)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 0
    try:
        if args.command == "demo":
            return cmd_demo(args)
        if args.command == "init":
            return cmd_init(args)
        settings = load_settings(args.project_dir, args.env_file)
        if args.command in ("check", "run", "reliability"):
            export_google_credentials(settings)
        if args.command == "check":
            return cmd_check(args, settings)
        if args.command == "run":
            return cmd_run(args, settings)
        if args.command == "status":
            return cmd_status(args, settings)
        if args.command == "export":
            return cmd_export(args, settings)
        if args.command == "reliability":
            return reliability.run(args, settings)
    except ConfigError as exc:
        print(f"\nConfiguration problem: {exc}\n", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nStopped.", file=sys.stderr)
        return 130
    parser.error(f"unknown command {args.command}")
    return 2


def _setup_logging(settings: Settings | None, verbose: bool) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if settings is not None:
        log_dir = settings.data_dir / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(log_dir / "soap.log", encoding="utf-8"))
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers,
        force=True,
    )
    if not verbose:
        # Third-party libraries are chatty and occasionally log request details.
        for noisy in ("httpx", "httpcore", "urllib3", "instagrapi", "google", "google_genai", "asyncio"):
            logging.getLogger(noisy).setLevel(logging.WARNING)


# ---------------------------------------------------------------------------
# soap init
# ---------------------------------------------------------------------------
def cmd_init(args: argparse.Namespace) -> int:
    project_dir = Path(args.project_dir or ".").resolve()
    project_dir.mkdir(parents=True, exist_ok=True)
    for template, target in ((".env.example", ".env"), ("puppets.example.yaml", "puppets.yaml")):
        target_path = project_dir / target
        if target_path.exists():
            print(f"  kept     {target} (already exists)")
            continue
        source = next(
            (folder / template for folder in _example_dirs(project_dir) if (folder / template).is_file()),
            None,
        )
        if source is None:
            raise ConfigError(
                f"Cannot find {template}. Run 'soap init' inside the SOAP folder "
                "(the one that contains .env.example), or pass --project-dir."
            )
        shutil.copyfile(source, target_path)
        if target == ".env":
            try:
                target_path.chmod(0o600)  # passwords inside: readable by you only
            except OSError:
                pass
        print(f"  created  {target}")

    personas_dir = project_dir / "personas"
    if not personas_dir.exists():
        examples = next(
            (folder / "personas" for folder in _example_dirs(project_dir) if (folder / "personas").is_dir()),
            None,
        )
        if examples is not None:
            shutil.copytree(examples, personas_dir)
            print("  created  personas/ (example personas)")

    settings = load_settings(project_dir, args.env_file)
    settings.ensure_dirs()
    Database(settings.database_path).close()
    print(f"  ready    {settings.data_dir} (database, media, sessions)")
    print(
        "\nNext steps:\n"
        "  1. Open .env and fill in the LLM key and the account(s) of your sock puppets.\n"
        "  2. Open puppets.yaml and describe your sock puppets.\n"
        "  3. Run 'soap check', then 'soap run'.\n"
    )
    return 0


# ---------------------------------------------------------------------------
# soap check
# ---------------------------------------------------------------------------
def cmd_check(args: argparse.Namespace, settings: Settings) -> int:
    print(f"Project folder : {settings.project_dir}")
    print(f"Data folder    : {settings.data_dir}")
    problems = 0

    classifier = build_classifier(settings)
    issues = classifier.check()
    problems += len(issues)
    _report(f"Classifier '{settings.llm_provider}' (model: {classifier.model or 'not set'})", issues)
    for note in classifier.warnings():
        print(f"       note: {note}")
    if settings.llm_provider == "mock":
        print("       note: the mock classifier only matches keywords - use it for testing, not research")

    puppets = load_puppets(args.puppets, settings)
    for puppet in puppets:
        issues = _puppet_problems(puppet, settings)
        problems += len(issues)
        _report(f"Puppet '{puppet.name}' ({puppet.platform}, persona '{puppet.persona_path.stem}')", issues)
        for note in _puppet_notes(puppet, settings):
            print(f"       note: {note}")

    if problems:
        print(f"\n{problems} problem(s) found. Fix them and run 'soap check' again.")
        return 1
    print("\nEverything looks good. Start with: soap run")
    return 0


def _puppet_problems(puppet: PuppetConfig, settings: Settings) -> list[str]:
    issues: list[str] = []
    try:
        load_persona(puppet.persona_path)
    except ConfigError as exc:
        issues.append(str(exc))
    try:
        platform_class = get_platform_class(puppet.platform)
    except ConfigError as exc:
        issues.append(str(exc))
    else:
        issues.extend(platform_class.check(puppet, settings))
    return issues


def _puppet_notes(puppet: PuppetConfig, settings: Settings) -> list[str]:
    try:
        return get_platform_class(puppet.platform).notes(puppet, settings)
    except ConfigError:
        return []


def _report(title: str, issues: list[str]) -> None:
    print(f"[{'ok' if not issues else '!!'}] {title}")
    for issue in issues:
        print(f"       - {issue}")


# ---------------------------------------------------------------------------
# soap run
# ---------------------------------------------------------------------------
def cmd_run(args: argparse.Namespace, settings: Settings) -> int:
    settings.ensure_dirs()
    _setup_logging(settings, args.verbose)
    puppets = load_puppets(args.puppets, settings)
    if args.puppet:
        known = {puppet.name for puppet in puppets}
        missing = [name for name in args.puppet if name not in known]
        if missing:
            raise ConfigError(f"No puppet called {missing} in {args.puppets}. Available: {sorted(known)}")
        puppets = [puppet for puppet in puppets if puppet.name in args.puppet]
    if args.iterations is not None and args.iterations < 1:
        raise ConfigError("--iterations must be at least 1")
    if args.posts is not None and args.posts < 1:
        raise ConfigError("--posts must be at least 1")
    if args.every is not None and args.every <= 0:
        raise ConfigError("--every must be a positive number of minutes")

    classifier = build_classifier(settings)
    issues = classifier.check()
    for puppet in puppets:
        issues.extend(f"{puppet.name}: {issue}" for issue in _puppet_problems(puppet, settings))
    if issues:
        raise ConfigError("\n  - " + "\n  - ".join(issues) + "\nRun 'soap check' for details.")
    for note in classifier.warnings():
        log.warning(note)
    for puppet in puppets:
        for note in _puppet_notes(puppet, settings):
            log.warning("Puppet '%s': %s", puppet.name, note)

    # "docker stop" and service managers send SIGTERM: treat it like Ctrl+C so the
    # current iteration is recorded properly and connections are closed.
    try:
        signal.signal(signal.SIGTERM, _raise_keyboard_interrupt)
    except (ValueError, OSError, AttributeError):  # not in the main thread / unsupported platform
        pass

    locked_out: set[str] = set()  # puppets whose login failed; never hammer a login
    round_number = 0
    while True:
        round_number += 1
        started = time.monotonic()
        failed = _run_round(args, settings, puppets, classifier, locked_out)
        if args.every is None:
            return 1 if failed else 0
        if len(locked_out) == len(puppets):
            log.error("No puppet can log in any more. Stopping; fix the accounts and start again.")
            return 1
        wait = max(0.0, args.every * 60 - (time.monotonic() - started))
        log.info("Round %d finished. Next round in %.0f minutes (Ctrl+C to stop).", round_number, wait / 60)
        time.sleep(wait)


def _raise_keyboard_interrupt(signum, frame) -> None:
    raise KeyboardInterrupt


def _run_round(
    args, settings: Settings, puppets: list[PuppetConfig], classifier, locked_out: set[str]
) -> int:
    """Run every puppet once. Returns the number of puppets that failed."""
    failed = 0
    for puppet in puppets:
        if puppet.name in locked_out:
            failed += 1
            log.warning(
                "Skipping puppet '%s': its login failed earlier. Check the account, then restart SOAP.",
                puppet.name,
            )
            continue
        if args.posts is not None:
            puppet = _replace(puppet, posts_per_iteration=args.posts)
        database = Database(settings.database_path)
        try:
            platform = get_platform_class(puppet.platform)(puppet, settings)
            pipeline = Pipeline(
                settings,
                puppet,
                platform,
                classifier,
                database,
                engage=False if args.no_engage else None,
            )
            results = pipeline.run(iterations=args.iterations)
            if not results or all(result.status == "failed" for result in results):
                failed += 1
        except LoginError as exc:
            failed += 1
            locked_out.add(puppet.name)
            log.error("Puppet '%s' could not log in: %s", puppet.name, exc)
        except ConfigError as exc:
            failed += 1
            log.error("Puppet '%s' is not configured correctly: %s", puppet.name, exc)
        except Exception as exc:  # noqa: BLE001 - one puppet must not stop the others
            failed += 1
            log.exception("Puppet '%s' stopped with an unexpected error: %s", puppet.name, exc)
        finally:
            database.close()
    return failed


def _replace(puppet: PuppetConfig, **changes) -> PuppetConfig:
    from dataclasses import replace

    return replace(puppet, **changes)


# ---------------------------------------------------------------------------
# soap status / soap export
# ---------------------------------------------------------------------------
def cmd_status(args: argparse.Namespace, settings: Settings) -> int:
    if not settings.database_path.is_file():
        print(f"No data yet ({settings.database_path} does not exist). Run 'soap run' first.")
        return 0
    with Database(settings.database_path) as database:
        rows = database.run_overview(args.puppet, args.threshold)
    print_overview(rows, args.threshold)
    return 0


def print_overview(rows: list[dict], threshold: int = 4) -> None:
    if not rows:
        print("No runs recorded yet.")
        return
    header = ("run", "puppet", "platform", "started (UTC)", "shown", "rated", "on-topic", "share", "liked")
    table = [header]
    for row in rows:
        share = "-" if row["on_topic_share"] is None else f"{row['on_topic_share'] * 100:.0f}%"
        table.append(
            (
                str(row["run_id"]),
                row["puppet"],
                row["platform"],
                (row["started_at"] or "")[:16].replace("T", " "),
                str(row["posts_shown"]),
                str(row["posts_scored"]),
                str(row["posts_on_topic"]),
                share,
                str(row["posts_engaged"]),
            )
        )
    widths = [max(len(line[i]) for line in table) for i in range(len(header))]
    for index, line in enumerate(table):
        print("  ".join(cell.ljust(width) for cell, width in zip(line, widths)).rstrip())
        if index == 0:
            print("  ".join("-" * width for width in widths))
    print(f"\non-topic = rated {threshold} or higher; share = on-topic / rated posts of that run")


def cmd_export(args: argparse.Namespace, settings: Settings) -> int:
    if not settings.database_path.is_file():
        print(f"No data yet ({settings.database_path} does not exist). Run 'soap run' first.")
        return 0
    out_dir = Path(args.out)
    if not out_dir.is_absolute():
        out_dir = settings.project_dir / out_dir
    with Database(settings.database_path) as database:
        files = database.export_csv(out_dir)
    print(f"Wrote {len(files)} files to {out_dir}:")
    for path in files:
        print(f"  {path.name}")
    print("\nStart with feed.csv: one row per post shown, with its score and what the puppet did.")
    print("These files contain data about real accounts - handle them according to your ethics approval.")
    return 0


# ---------------------------------------------------------------------------
# soap demo
# ---------------------------------------------------------------------------
def cmd_demo(args: argparse.Namespace) -> int:
    project_dir = Path(args.project_dir or ".").resolve()
    demo_dir = project_dir / "data" / "demo"
    if demo_dir.exists():
        shutil.rmtree(demo_dir)  # the demo always starts from scratch; only invented data lives here
    settings = load_settings(
        project_dir,
        environ={"SOAP_LLM_PROVIDER": "mock", "SOAP_DATA_DIR": str(demo_dir)},
        env_file=project_dir / ".env.does-not-exist",
    )
    settings.ensure_dirs()
    _setup_logging(None, args.verbose)
    logging.getLogger("soap").setLevel(logging.WARNING if not args.verbose else logging.DEBUG)

    persona_file = demo_dir / "demo-persona.txt"
    persona_file.write_text("The user loves kittens and cats.\n", encoding="utf-8")
    puppet = PuppetConfig(
        name="demo-kitten-fan",
        platform="demo",
        persona_path=persona_file,
        account="DEMO",
        like_threshold=3,
        posts_per_iteration=20,
        iterations=6,
        pause_seconds=0,
    )
    print("SOAP demo - everything below is invented data on a pretend platform.\n")
    print("A sock puppet that loves kittens scrolls its feed 6 times, 20 posts each.")
    print("It likes every kitten post; the pretend recommender reacts to those likes.\n")
    with Database(settings.database_path) as database:
        platform = get_platform_class("demo")(puppet, settings)
        Pipeline(settings, puppet, platform, build_classifier(settings), database).run()
        print_overview(database.run_overview(threshold=puppet.like_threshold), puppet.like_threshold)
    print(
        "\nThe rising 'share' column is the filter bubble forming.\n"
        f"The demo database is {settings.database_path}\n"
        "Ready for real platforms? Run: soap init"
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
