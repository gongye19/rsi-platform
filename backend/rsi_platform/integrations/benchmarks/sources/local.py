"""Read and score a versioned local Benchmark package."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

from rsi_platform.integrations.benchmarks.cases import parse_cases, validate_split_isolation
from rsi_platform.integrations.benchmarks.contracts import (
    BENCHMARK_FORMAT,
    GRADERS,
    VALIDATION_BENCHMARK_FORMAT,
    Grade,
    SearchSnapshot,
)
from rsi_platform.integrations.benchmarks.graders.local import score_case
from rsi_platform.protocols.model import digest
from rsi_platform.protocols.validation import IDENTIFIER


@dataclass(frozen=True)
class BenchmarkSpec:
    version: str
    search: Path
    validation: Path
    method: str = "text_exact"
    package_digest: str | None = None
    validation_split: str = "sealed"

    @classmethod
    def load(cls, path: Path) -> BenchmarkSpec:
        raw = path.read_bytes()
        manifest = json.loads(raw)
        required = {"format", "benchmark_id", "version", "splits", "grading"}
        if (not isinstance(manifest, dict) or not required <= manifest.keys() <= required | {"context"}
                or manifest["format"] not in {BENCHMARK_FORMAT, VALIDATION_BENCHMARK_FORMAT}
                or not isinstance(manifest.get("context", {}), dict)
                or not all(isinstance(manifest[k], str) and IDENTIFIER.fullmatch(manifest[k]) for k in ("benchmark_id", "version"))):
            raise ValueError("Invalid benchmark manifest")
        grading, splits = manifest["grading"], manifest["splits"]
        names = ("search", "sealed") if manifest["format"] == BENCHMARK_FORMAT else ("train", "val")
        if (not isinstance(grading, dict) or set(grading) != {"method"} or grading["method"] not in GRADERS
                or not isinstance(splits, dict) or set(splits) != set(names)):
            raise ValueError("Invalid benchmark split or grading configuration")
        base = path.resolve().parent
        paths = [(base / splits[name]).resolve() for name in names]
        if any(not p.is_relative_to(base) for p in paths) or paths[0] == paths[1]:
            raise ValueError("Benchmark split files must be distinct and inside the package")
        return cls(manifest["version"], *paths, grading["method"], hashlib.sha256(raw).hexdigest(), names[1])

    def cases(self):
        return load_experiment_cases(self.search, self.validation, method=self.method,
                                     packaged=self.package_digest is not None, validation_split=self.validation_split)

    def validation_cases(self):
        return load_cases(self.validation, {self.validation_split}, method=self.method, packaged=self.package_digest is not None)

    def search_snapshot(self) -> SearchSnapshot:
        search, search_hash, validation, validation_hash = self.cases()
        if self.validation_split == "val":
            search += validation
            search_hash = digest({"train": search_hash, "val": validation_hash})
        return SearchSnapshot(search, search_hash, validation_hash, len(validation), self.validation_split)

    def grade(self, case, result, trace_digest, *, request_id, candidate_id, record):
        return Grade(*score_case(case, result.output, self.method, result.raw_trace))


def load_cases(path: Path, allowed: set[str], *, method: str = "text_exact", packaged: bool = False) -> tuple[tuple[Case, ...], str]:
    data = path.read_bytes()
    rows = ((str(number), json.loads(raw)) for number, raw in enumerate(data.splitlines(), start=1) if raw.strip())
    return parse_cases(rows, allowed, method=method, packaged=packaged), hashlib.sha256(data).hexdigest()


def load_experiment_cases(search: Path, validation: Path, *, method: str = "text_exact", packaged: bool = False,
                          validation_split: str = "sealed"):
    search_splits = {"train"} if validation_split == "val" else {"train", "dev"}
    search_cases, search_hash = load_cases(search, search_splits, method=method, packaged=packaged)
    validation_cases, validation_hash = load_cases(validation, {validation_split}, method=method, packaged=packaged)
    validate_split_isolation(search_cases, validation_cases)
    return search_cases, search_hash, validation_cases, validation_hash
