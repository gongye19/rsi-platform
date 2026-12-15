"""Read directory packages and HTTP snapshots into the same Benchmark contract."""
from __future__ import annotations

import json
import time
from pathlib import Path
from urllib.parse import quote, urlparse

from rsi_platform.infrastructure.http import connection
from rsi_platform.integrations.benchmarks.contracts import VALIDATION_BENCHMARK_FORMAT
from rsi_platform.integrations.benchmarks.snapshot import SNAPSHOT_FORMAT, SPLITS, RegisteredBenchmark, validate_identity

SNAPSHOT_LIMIT = 32_000_000


def _read(path: Path) -> bytes:
    with path.open("rb") as stream:
        data = stream.read(SNAPSHOT_LIMIT + 1)
    if len(data) > SNAPSHOT_LIMIT:
        raise ValueError(f"Benchmark source exceeds {SNAPSHOT_LIMIT} bytes")
    return data


def directory_snapshot(directory: Path) -> RegisteredBenchmark:
    base = directory.resolve()
    manifest = json.loads(_read(base / "benchmark.json"))
    if not isinstance(manifest, dict) or manifest.get("format") not in (VALIDATION_BENCHMARK_FORMAT, SNAPSHOT_FORMAT):
        raise ValueError("Unsupported Benchmark directory manifest")
    splits = manifest.get("splits")
    if not isinstance(splits, dict) or set(splits) != set(SPLITS):
        raise ValueError("Benchmark directory must declare train and val splits")

    paths = {}
    for split in SPLITS:
        entry = splits[split]
        if manifest["format"] == SNAPSHOT_FORMAT and isinstance(entry, dict):
            entry = entry.get("path", f"{split}.jsonl")
        if not isinstance(entry, str) or not entry or Path(entry).is_absolute():
            raise ValueError(f"Benchmark {split} path must be a relative file inside the directory")
        path = (base / entry).resolve()
        if not path.is_relative_to(base) or path in paths.values():
            raise ValueError("Benchmark split files must be distinct and inside the directory")
        paths[split] = path
    rows = {split: [json.loads(line) for line in _read(path).splitlines() if line.strip()]
            for split, path in paths.items()}
    return RegisteredBenchmark.from_source(manifest, rows)


def http_snapshot(base_url: str, benchmark_id: str, version: str, token_env: str | None = None) -> RegisteredBenchmark:
    validate_identity(benchmark_id, version)
    address = urlparse(base_url)
    if address.scheme != "https" and address.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("External Benchmark exports use HTTPS or local loopback")
    config = {"url": base_url}
    if token_env is not None:
        config["token_env"] = token_env
    http = connection(config)
    path = f"/v1/benchmarks/{quote(benchmark_id, safe='')}/versions/{quote(version, safe='')}"
    source = http.request(path, deadline=time.monotonic() + 30)
    if set(source) != {"manifest", "cases"}:
        raise ValueError("Benchmark HTTP response must contain manifest and cases")
    snapshot = RegisteredBenchmark.from_source(source["manifest"], source["cases"])
    if (snapshot.manifest["benchmark_id"], snapshot.version) != (benchmark_id, version):
        raise ValueError("Benchmark HTTP response identity does not match the requested ID and version")
    return snapshot
