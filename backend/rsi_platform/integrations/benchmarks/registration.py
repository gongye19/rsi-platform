"""Import, load, and connect registered Benchmark snapshots."""
from __future__ import annotations

import tomllib
from dataclasses import replace
from pathlib import Path

from rsi_platform.infrastructure.http import connection
from rsi_platform.integrations.benchmarks.graders.remote import RemoteGrader
from rsi_platform.integrations.benchmarks.importing import directory_snapshot, http_snapshot
from rsi_platform.integrations.benchmarks.snapshot import RegisteredBenchmark, http_evaluator
from rsi_platform.integrations.benchmarks.store import BenchmarkRegistry
from rsi_platform.protocols.validation import positive, required_text

BENCHMARK_SELECTOR = {"benchmark_id", "version"}
BENCHMARK_RUN_OPTIONS = {"package_digest", "grader"}
BENCHMARK_REGISTRATION = "rsi.benchmark-registration.v1"
BENCHMARK_FIELDS = {"source", "expected_package_digest", "grader"}


def load_run_benchmark(benchmark: dict, *, registry_path: Path | None = None) -> RegisteredBenchmark:
    if not BENCHMARK_SELECTOR <= benchmark.keys() <= BENCHMARK_SELECTOR | BENCHMARK_RUN_OPTIONS:
        raise ValueError("Select a registered Benchmark with benchmark_id and version")
    snapshot = BenchmarkRegistry(registry_path).load(required_text(benchmark, "benchmark_id"), required_text(benchmark, "version"))
    if "package_digest" in benchmark and required_text(benchmark, "package_digest") != snapshot.package_digest:
        raise ValueError("Registered Benchmark does not match the configured package_digest")
    if ("grader" in benchmark) != (snapshot.method == "http"):
        raise ValueError("Only an HTTP evaluator requires grader_url and grader_token_env in [[benchmark]]")
    return snapshot


def verify_grader_business(grader: RemoteGrader, capabilities: dict) -> None:
    """Check that the business can supply the environment and evidence the live grader asks for."""
    environment = grader.manifest.get("environment_revision")
    if environment is not None and capabilities.get("benchmark_environment_revision") != environment:
        raise ValueError("Business cannot attest to the configured Benchmark environment")
    supported = capabilities.get("benchmark_evidence", {})
    for requirement in grader.manifest.get("required_evidence", []):
        if requirement["kind"] == "trace_events":
            present = set(requirement["event_types"]) <= set(supported.get("event_types", []))
        else:
            present = requirement["id"] in supported.get("artifact_ids", [])
        if not present:
            raise ValueError("Business does not advertise required Benchmark evidence")


def connect_registered_grader(registered: RegisteredBenchmark, benchmark: dict, capabilities: dict) -> RegisteredBenchmark:
    if registered.method != "http":
        return registered
    config = benchmark["grader"]
    if not isinstance(config, dict) or not {"url", "token_env"} <= config.keys() <= {
        "url", "token_env", "timeout_seconds", "poll_seconds",
    }:
        raise ValueError("Check grader_url and grader_token_env in [[benchmark]]")
    remote = RemoteGrader(connection(config), registered.manifest["benchmark_id"], registered.version,
                          timeout=positive(config.get("timeout_seconds", 300), "benchmark.grader.timeout_seconds"),
                          interval=positive(config.get("poll_seconds", 0.25), "benchmark.grader.poll_seconds"))
    upstream = {key: remote.manifest[key] for key in ("benchmark_digest", "evaluator_digest", "score_kind")}
    if registered.manifest["evaluator"] != http_evaluator(
            upstream, remote.manifest.get("required_evidence", [])):
        raise ValueError("Registered Benchmark does not match its live grader contract")
    verify_grader_business(remote, capabilities)
    live = {(case.split, case.id): case.public for case in remote.cases()}
    frozen = {(case.split, case.id): case.public for case in registered.all_cases()}
    if live != frozen:
        raise ValueError("Registered Benchmark case inputs differ from the grading service")
    return replace(registered, _grader=remote)


def registration_snapshot(path: Path) -> RegisteredBenchmark:
    path = path.resolve()
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    if data.get("schema") != BENCHMARK_REGISTRATION or data.keys() - ({"schema", "id", "version"} | BENCHMARK_FIELDS):
        raise ValueError("Invalid Benchmark registration")
    identity = (required_text(data, "id"), required_text(data, "version"))
    return entry_snapshot(identity, data, path.parent)


def source_adapter(source: dict) -> str:
    """Validate a source without opening the directory or contacting the export service."""
    if not isinstance(source, dict):
        raise ValueError("Benchmark import requires a path or url")
    adapter = source.get("adapter", "directory@v1" if "path" in source else "http-export@v1")
    if adapter == "directory@v1" and source.keys() - {"adapter"} == {"path"}:
        required_text(source, "path")
    elif adapter == "http-export@v1" and source.keys() <= {"adapter", "base_url", "token_env"}:
        required_text(source, "base_url")
        if "token_env" in source:
            required_text(source, "token_env")
    else:
        raise ValueError("Unknown Benchmark source adapter or fields. Choose path or url with optional token_env")
    return adapter


def entry_snapshot(identity: tuple[str, str], data: dict, directory: Path) -> RegisteredBenchmark:
    source = data.get("source", {})
    if source_adapter(source) == "directory@v1":
        snapshot = directory_snapshot(directory / Path(source["path"]).expanduser())
    else:
        snapshot = http_snapshot(source["base_url"], *identity, source.get("token_env"))
    if (snapshot.manifest["benchmark_id"], snapshot.version) != identity:
        raise ValueError("Benchmark source identity does not match its registration")
    if "expected_package_digest" in data and snapshot.package_digest != required_text(data, "expected_package_digest"):
        raise ValueError("Benchmark source does not match expected_package_digest")
    return snapshot
