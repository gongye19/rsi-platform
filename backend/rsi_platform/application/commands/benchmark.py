"""Select the configured Benchmark registry and import or inspect immutable snapshots."""
from __future__ import annotations

from pathlib import Path

from rsi_platform.application.setup.platform import PlatformConfig, load_platform_config, reference
from rsi_platform.integrations.benchmarks.importing import directory_snapshot, http_snapshot
from rsi_platform.integrations.benchmarks.registration import BENCHMARK_FIELDS, entry_snapshot, registration_snapshot
from rsi_platform.integrations.benchmarks.store import BenchmarkRegistry


def _registry(platform: PlatformConfig | None) -> BenchmarkRegistry:
    return BenchmarkRegistry(platform.benchmark_registry if platform else None)


def list_benchmarks(benchmark_id: str | None, *, platform_config: Path | None = None) -> list[dict]:
    return _registry(load_platform_config(platform_config)).list(benchmark_id)


def show_benchmark(benchmark_id: str, version: str, *, platform_config: Path | None = None) -> dict:
    snapshot = _registry(load_platform_config(platform_config)).load(benchmark_id, version)
    return {"manifest": snapshot.manifest, "lock": snapshot.identity}


def import_benchmark(*, platform_config: Path | None = None, ref: str | None = None,
                     registration: Path | None = None, directory: Path | None = None, url: str | None = None,
                     benchmark_id: str | None = None, version: str | None = None, token_env: str | None = None) -> dict:
    platform = load_platform_config(platform_config)
    if sum(value is not None for value in (ref, registration, directory, url)) != 1:
        raise ValueError("Select one Benchmark source")
    if url is None and any(value is not None for value in (benchmark_id, version, token_env)):
        source = "--ref" if ref is not None else "--registration" if registration is not None else "--directory"
        raise ValueError(f"{source} reads the Benchmark identity from its source; "
                         "--benchmark-id, --version and --token-env belong to --url")
    if ref is not None:
        if platform is None:
            raise ValueError("--ref requires platform.toml")
        ref = platform.resolve_ref("benchmarks", ref)
        entry = platform.entry("benchmarks", ref, BENCHMARK_FIELDS)
        snapshot = entry_snapshot(reference(ref), entry, platform.path.parent)
    elif registration is not None:
        snapshot = registration_snapshot(registration)
    elif directory is not None:
        snapshot = directory_snapshot(directory)
    else:
        if url is None or benchmark_id is None or version is None:
            raise ValueError("--url requires --benchmark-id and --version")
        snapshot = http_snapshot(url, benchmark_id, version, token_env)
    return _registry(platform).register(snapshot)
