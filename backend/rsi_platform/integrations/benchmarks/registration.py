"""Load a platform-scored Benchmark or restore a historical grading source."""
from __future__ import annotations

import os
import tomllib
from dataclasses import replace
from pathlib import Path

from rsi_platform.integrations.benchmarks.graders.http import RemoteBenchmark
from rsi_platform.integrations.benchmarks.sources.local import BenchmarkSpec
from rsi_platform.integrations.benchmarks.registry import BenchmarkRegistry
from rsi_platform.integrations.benchmarks.sources.snapshots import directory_snapshot, http_snapshot
from rsi_platform.integrations.benchmarks.contracts import Benchmark
from rsi_platform.integrations.benchmarks.snapshot import RegisteredBenchmark, http_evaluator
from rsi_platform.protocols.validation import positive, required_text

BENCHMARK_SELECTOR = {"benchmark_id", "version"}
BENCHMARK_RUN_OPTIONS = {"package_digest", "grader"}
BENCHMARK_REGISTRATION = "rsi.benchmark-registration.v1"
BENCHMARK_FIELDS = {"source", "expected_package_digest", "grader"}


def load_run_benchmark(benchmark: dict, directory: Path, *, registry_path: Path | None = None) -> Benchmark:
    if BENCHMARK_SELECTOR <= benchmark.keys() <= BENCHMARK_SELECTOR | BENCHMARK_RUN_OPTIONS:
        return _registered(benchmark, registry_path)
    if set(benchmark) != {"manifest"}:
        raise ValueError("Select a registered Benchmark with benchmark_id and version, or supply a local benchmark.manifest snapshot")
    suite = BenchmarkSpec.load(directory / required_text(benchmark, "manifest"))
    if suite.validation_split != "val":
        raise ValueError("New experiments require a rsi.benchmark.v2 package with train and val")
    return suite


def load_replay_benchmark(benchmark: dict, directory: Path, facts: dict, *, allows_remote: bool,
                          registry_path: Path | None = None) -> Benchmark:
    if BENCHMARK_SELECTOR <= benchmark.keys() <= BENCHMARK_SELECTOR | BENCHMARK_RUN_OPTIONS:
        return _registered(benchmark, registry_path)
    if benchmark.get("provider") == "http":
        if not allows_remote:
            raise ValueError("Remote Benchmarks require the author optimizer and HTTP bundle flow")
        token_key = "token_env" if "token_env" in benchmark else "search_token_env"
        search_token = os.environ.get(required_text(benchmark, token_key), "")
        sealed_token = os.environ.get(required_text(benchmark, "sealed_token_env"), "") if "sealed_token_env" in benchmark else None
        suite = RemoteBenchmark(required_text(benchmark, "url"), required_text(benchmark, "benchmark_id"),
                                required_text(benchmark, "version"), search_token, sealed_token,
                                timeout=positive(benchmark.get("timeout_seconds", 300), "benchmark.timeout_seconds"),
                                interval=positive(benchmark.get("poll_seconds", 0.25), "benchmark.poll_seconds"))
        verify_grader_business(suite, facts)
        return suite
    if "manifest" in benchmark:
        if set(benchmark) != {"manifest"}:
            raise ValueError("A benchmark package uses only benchmark.manifest")
        return BenchmarkSpec.load(directory / required_text(benchmark, "manifest"))
    if required_text(benchmark, "adapter") != "jsonl-exact":
        raise ValueError("Unsupported benchmark adapter")
    search = (directory / required_text(benchmark, "search")).resolve()
    sealed = (directory / required_text(benchmark, "sealed")).resolve()
    if search == sealed:
        raise ValueError("Search and sealed cases must use separate files")
    return BenchmarkSpec(required_text(benchmark, "version"), search, sealed)


def _registered(benchmark: dict, registry_path: Path | None) -> RegisteredBenchmark:
    snapshot = BenchmarkRegistry(registry_path).load(required_text(benchmark, "benchmark_id"), required_text(benchmark, "version"))
    if "package_digest" in benchmark and required_text(benchmark, "package_digest") != snapshot.package_digest:
        raise ValueError("Registered Benchmark does not match the configured package_digest")
    if ("grader" in benchmark) != (snapshot.method == "http"):
        raise ValueError("Only a registered HTTP evaluator requires a [benchmark.grader] table")
    return snapshot


def verify_grader_business(suite: RemoteBenchmark, facts: dict) -> None:
    environment = suite.manifest.get("environment_revision")
    if environment is not None and facts.get("benchmark_environment_revision") != environment:
        raise ValueError("Business cannot attest to the configured Benchmark environment")
    supported = facts.get("benchmark_evidence", {})
    for requirement in suite.manifest.get("required_evidence", []):
        if requirement["kind"] == "trace_events":
            present = set(requirement["event_types"]) <= set(supported.get("event_types", []))
        else:
            present = requirement["id"] in supported.get("artifact_ids", [])
        if not present:
            raise ValueError("Business does not advertise required Benchmark evidence")


def connect_registered_grader(suite: Benchmark, benchmark: dict, facts: dict) -> Benchmark:
    if not isinstance(suite, RegisteredBenchmark) or suite.method != "http":
        return suite
    config = benchmark["grader"]
    if not isinstance(config, dict) or not {"url", "token_env"} <= config.keys() <= {
        "url", "token_env", "timeout_seconds", "poll_seconds",
    }:
        raise ValueError("Invalid [benchmark.grader] configuration")
    token_env = required_text(config, "token_env")
    token = os.environ.get(token_env, "")
    if not token:
        raise ValueError(f"Required environment variable {token_env} is empty")
    remote = RemoteBenchmark(required_text(config, "url"), suite.manifest["benchmark_id"], suite.version, token,
                             timeout=positive(config.get("timeout_seconds", 300), "benchmark.grader.timeout_seconds"),
                             interval=positive(config.get("poll_seconds", 0.25), "benchmark.grader.poll_seconds"))
    upstream = {key: remote.manifest[key] for key in ("benchmark_digest", "evaluator_digest", "score_kind")}
    if remote.validation_split != "val" or suite.manifest["evaluator"] != http_evaluator(
            upstream, remote.manifest.get("required_evidence", [])):
        raise ValueError("Registered Benchmark does not match its live grader contract")
    verify_grader_business(remote, facts)
    live = {(case.split, case.id): case.public for case in remote.search_snapshot().cases}
    frozen = {(case.split, case.id): case.public for case in suite.search_snapshot().cases}
    if live != frozen:
        raise ValueError("Registered Benchmark case inputs differ from the grading service")
    return replace(suite, _grader=remote)


def import_benchmark_directory(directory: Path, *, registry_path: Path | None = None) -> dict:
    return BenchmarkRegistry(registry_path).register(directory_snapshot(directory))


def import_benchmark_http(url: str, benchmark_id: str, version: str, token_env: str | None, *,
                          registry_path: Path | None = None) -> dict:
    return BenchmarkRegistry(registry_path).register(http_snapshot(url, benchmark_id, version, token_env))


def import_benchmark_registration(path: Path, *, registry_path: Path | None = None) -> dict:
    path = path.resolve()
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    if data.get("schema") != BENCHMARK_REGISTRATION or data.keys() - ({"schema", "id", "version"} | BENCHMARK_FIELDS):
        raise ValueError("Invalid Benchmark registration")
    identity = (required_text(data, "id"), required_text(data, "version"))
    return import_benchmark_entry(identity, data, path.parent, registry_path=registry_path)


def import_benchmark_entry(identity: tuple[str, str], data: dict, directory: Path, *,
                           registry_path: Path | None = None) -> dict:
    source = data.get("source")
    if not isinstance(source, dict):
        raise ValueError("Benchmark registration requires a source table for import")
    match source.get("adapter"):
        case "directory@v1" if set(source) == {"adapter", "path"}:
            snapshot = directory_snapshot(directory / Path(required_text(source, "path")).expanduser())
        case "http-export@v1" if source.keys() <= {"adapter", "base_url", "token_env"}:
            token_env = required_text(source, "token_env") if "token_env" in source else None
            snapshot = http_snapshot(required_text(source, "base_url"), *identity, token_env)
        case _:
            raise ValueError("Unknown Benchmark source adapter or fields")
    if (snapshot.manifest["benchmark_id"], snapshot.version) != identity:
        raise ValueError("Benchmark source identity does not match its registration")
    if "expected_package_digest" in data and snapshot.package_digest != required_text(data, "expected_package_digest"):
        raise ValueError("Benchmark source does not match expected_package_digest")
    return BenchmarkRegistry(registry_path).register(snapshot)


def list_benchmarks(benchmark_id: str | None, *, registry_path: Path | None = None) -> list[dict]:
    return BenchmarkRegistry(registry_path).list(benchmark_id)


def show_benchmark(benchmark_id: str, version: str, *, registry_path: Path | None = None) -> dict:
    snapshot = BenchmarkRegistry(registry_path).load(benchmark_id, version)
    return {"manifest": snapshot.manifest, "lock": snapshot.lock}
