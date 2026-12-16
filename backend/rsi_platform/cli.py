"""Parse command arguments and present platform operations as JSON."""
from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from pathlib import Path

from rsi_platform.application.releases.export import export_git
from rsi_platform.integrations.harnesses.repository import seed_harness
from rsi_platform.application.setup.baseline import discover
from rsi_platform.application.setup.platform import load_platform_config, reference
from rsi_platform.integrations.benchmarks.registration import (
    BENCHMARK_FIELDS,
    import_benchmark_directory,
    import_benchmark_entry,
    import_benchmark_http,
    import_benchmark_registration,
    list_benchmarks,
    show_benchmark,
)
from rsi_platform.application.commands.catalog import catalog, fetch_optimizer
from rsi_platform.application.commands.experiment import preflight, replay_bundle, run_experiment, validate_run_id
from rsi_platform.application.commands.publish import publish_run
from rsi_platform.protocols.model import ExperimentError
from rsi_platform.infrastructure.ledger import rebuild_index
from rsi_platform.infrastructure.progress import progress, progress_log


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="rsi", description="Run a remote harness optimization experiment")
    parser.add_argument("--config", dest="platform_config", type=Path,
                        help="Shared platform TOML (default: RSI_CONFIG or configs/platform.toml)")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("catalog", help="Show exact runtime versions and their implemented component operations")
    benchmark = commands.add_parser("benchmark", help="Import and inspect immutable Benchmark snapshots")
    benchmark_commands = benchmark.add_subparsers(dest="benchmark_command", required=True)
    add_benchmark = benchmark_commands.add_parser("import", help="Validate and register one Benchmark version")
    source = add_benchmark.add_mutually_exclusive_group(required=True)
    source.add_argument("--directory", type=Path, help="Read benchmark.json and its split files from a directory")
    source.add_argument("--url", help="HTTP(S) base URL for the versioned Benchmark export")
    source.add_argument("--registration", type=Path, help="Read a versioned Benchmark registration TOML")
    source.add_argument("--ref", help="Import a Benchmark id@version from platform.toml")
    add_benchmark.add_argument("--benchmark-id")
    add_benchmark.add_argument("--version")
    add_benchmark.add_argument("--token-env", help="Environment variable containing the optional HTTP Bearer token")
    benchmark_list = benchmark_commands.add_parser("list", help="List imported Benchmark versions")
    benchmark_list.add_argument("--benchmark-id")
    benchmark_show = benchmark_commands.add_parser("show", help="Verify and display a registered Benchmark manifest")
    benchmark_show.add_argument("benchmark_id")
    benchmark_show.add_argument("version")
    fetch = commands.add_parser("fetch-optimizer", help="Fetch and verify an optimizer source archive")
    fetch.add_argument("algorithm", help="Algorithm ID or id@platform-version")
    fetch.add_argument("destination", type=Path, nargs="?", help="Defaults to the shared configuration's archive path")
    fetch.add_argument("--commit", help="Select a registered optimizer source commit")
    discover_parser = commands.add_parser("discover", help="Show indexed resources for a registered runtime and baseline")
    discover_parser.add_argument("config", type=Path)
    preflight_parser = commands.add_parser("preflight", help="Check business binding, algorithm and benchmark without running tasks")
    preflight_parser.add_argument("config", type=Path)
    preflight_parser.add_argument("--write-lock", type=Path)
    run = commands.add_parser("run", help="Search, freeze, independently evaluate, and export an accepted bundle")
    replay_parser = commands.add_parser("replay", help="Reload an accepted native bundle in a fresh business request")
    run.add_argument("config", type=Path, nargs="?")
    run.add_argument("--lock", type=Path)
    replay_parser.add_argument("config", type=Path)
    for command in (run, replay_parser):
        command.add_argument("--output", type=Path, help="Defaults to the shared state directory's runs/ or ./runs")
        command.add_argument("--run-id", default=None)
        command.add_argument("--quiet", action="store_true", help="Hide live progress on stderr, keep run.log")
    replay_parser.add_argument("bundle", type=Path)
    replay_parser.add_argument("--case-id", default=None)
    replay_ref = replay_parser.add_mutually_exclusive_group()
    replay_ref.add_argument("--git-commit", help="Replay this exact harness commit")
    replay_ref.add_argument("--git-ref", help="Load an experiment branch, release branch, or published tag")
    export = commands.add_parser("export-git", help="Write native inputs into a caller-owned harness checkout")
    export.add_argument("bundle", type=Path)
    export.add_argument("destination", type=Path)
    seed = commands.add_parser("git-seed", help="Write a native Harness baseline and manifest at the checkout root")
    seed.add_argument("spec", type=Path)
    seed.add_argument("native", type=Path)
    seed.add_argument("checkout", type=Path)
    reindex = commands.add_parser("reindex", help="Rebuild the artifact index of a finished run",
                                   description="Rebuild a finished run's index. Active or forcibly stopped "
                                               "runs without a final state cannot be indexed or resumed.")
    reindex.add_argument("run", type=Path)
    publish = commands.add_parser("publish", help="Append an accepted version to the release branch and create its immutable tag")
    publish.add_argument("run", type=Path, help="Run directory that holds harness-bundle.json and its experiment lock")
    publish.add_argument("--version", required=True)
    args = parser.parse_args(argv)
    if args.command in {"run", "replay"}:
        args.run_id = args.run_id or uuid.uuid4().hex
        try:
            validate_run_id(args.run_id)
        except ValueError as exc:
            parser.error(str(exc))
    try:
        if args.command in {"run", "replay"}:
            with progress_log(quiet=args.quiet):
                progress("rsi %s run=%s preparing configuration and services", args.command, args.run_id)
                result = dispatch(args)
        else:
            result = dispatch(args)
    except KeyboardInterrupt as exc:
        _show_run_notes(exc)
        print("rsi: interrupted (Ctrl+C). Check any submitted remote jobs before restarting.", file=sys.stderr)
        return 130
    except (ExperimentError, OSError, ValueError) as exc:
        if os.environ.get("RSI_DEBUG"):
            raise
        _show_run_notes(exc)
        print(f"rsi: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        # These come from a malformed document (a config, lock, manifest or service reply) or from a
        # platform defect. The traceback tells the two apart, so it is one environment variable away.
        if os.environ.get("RSI_DEBUG"):
            raise
        _show_run_notes(exc)
        detail = f"internal error ({type(exc).__name__})"
        if isinstance(exc, KeyError) and len(exc.args) == 1:
            # A dynamic lookup may contain an input value. Only show short field names.
            key = exc.args[0]
            if isinstance(key, str) and len(key) <= 64 and key.isascii() and key.isidentifier():
                detail = f"missing field {key!r} (KeyError)"
        print(f"rsi: {detail}. Set RSI_DEBUG=1 to see where it was raised", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2 if args.command in {"catalog", "discover"} else None, ensure_ascii=False))
    return 0


def _show_run_notes(error: BaseException) -> None:
    for note in getattr(error, "__notes__", ()):
        if note.startswith(("Run details:", "Archive incomplete.", "Could not finalize failed run:")):
            print(f"rsi: {note}", file=sys.stderr)


def dispatch(args):
    match args.command:
        case "catalog":
            return catalog()
        case "benchmark":
            return benchmark_action(args)
        case "discover":
            return discover(args.config, platform_config=args.platform_config)
        case "preflight":
            return preflight(args.config, args.write_lock, platform_config=args.platform_config)
        case "fetch-optimizer":
            return fetch_optimizer(args.algorithm, args.destination, commit=args.commit, platform_config=args.platform_config)
        case "git-seed":
            return seed_harness(json.loads(args.spec.read_bytes()), args.native, args.checkout)
        case "reindex":
            return rebuild_index(args.run)
        case "publish":
            return publish_run(args.run, args.version)
        case "export-git":
            return export_git(json.loads(args.bundle.read_text(encoding="utf-8")), args.destination)
        case "run":
            if (args.config is None) == (args.lock is None):
                raise ValueError("Select either an experiment TOML or --lock")
            return run_experiment(args.config, args.output, args.run_id, lock_path=args.lock,
                                  platform_config=args.platform_config)
        case "replay":
            return replay_bundle(args.config, args.output, args.run_id, args.bundle, case_id=args.case_id,
                                 git_commit=args.git_commit, git_ref=args.git_ref, platform_config=args.platform_config)


def benchmark_action(args):
    platform = load_platform_config(args.platform_config)
    registry_path = platform.benchmark_registry if platform else None
    if args.benchmark_command == "list":
        return list_benchmarks(args.benchmark_id, registry_path=registry_path)
    if args.benchmark_command == "show":
        return show_benchmark(args.benchmark_id, args.version, registry_path=registry_path)
    explicit = any(value is not None for value in (args.benchmark_id, args.version, args.token_env))
    if args.url is None and explicit:
        source = "--ref" if args.ref is not None else "--registration" if args.registration is not None else "--directory"
        raise ValueError(f"{source} reads the Benchmark identity from its source; --benchmark-id, --version and --token-env belong to --url")
    if args.ref is not None:
        if platform is None:
            raise ValueError("--ref requires platform.toml")
        registration = platform.entry("benchmarks", args.ref, BENCHMARK_FIELDS)
        return import_benchmark_entry(reference(args.ref), registration, platform.path.parent, registry_path=registry_path)
    if args.registration is not None:
        return import_benchmark_registration(args.registration, registry_path=registry_path)
    if args.directory is not None:
        return import_benchmark_directory(args.directory, registry_path=registry_path)
    if args.url is None or args.benchmark_id is None or args.version is None:
        raise ValueError("--url requires --benchmark-id and --version")
    return import_benchmark_http(args.url, args.benchmark_id, args.version, args.token_env, registry_path=registry_path)


if __name__ == "__main__":
    raise SystemExit(main())
