"""Shared Benchmark cases, split snapshots, and grading results."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from rsi_platform.protocols.model import BusinessResult

VALIDATION_BENCHMARK_FORMAT = "rsi.benchmark.v2"
VALIDATION_SPLIT = "val"
VALIDATION_DIGEST_KEY = "validation_digest"
VALIDATION_REPORT = "validation-report.json"
GRADERS = {"text_exact", "json_exact", "json_fields", "artifact_checks"}
PRIVATE_FIELDS = {"answer", "expected", "reference", "ground_truth"}


@dataclass(frozen=True)
class Case:
    id: str
    split: str
    public: dict
    expected: object
    tags: tuple[str, ...] = ()


@dataclass(frozen=True)
class SearchSnapshot:
    cases: tuple[Case, ...]
    search_digest: str
    validation_digest: str
    validation_count: int

    @property
    def split_counts(self) -> dict[str, int]:
        return {"train": sum(case.split == "train" for case in self.cases), VALIDATION_SPLIT: self.validation_count}


@dataclass(frozen=True)
class Grade:
    score: float
    reason: str
    metrics: dict | None = None
    evaluation_id: str | None = None
    grade_id: str | None = None


def private_keys(value) -> bool:
    if isinstance(value, dict):
        return bool(PRIVATE_FIELDS & value.keys()) or any(private_keys(item) for item in value.values())
    if isinstance(value, list):
        return any(private_keys(item) for item in value)
    return False


class RemoteGrader(Protocol):
    def grade(self, case: Case, result: BusinessResult, trace_digest: str, *,
              request_id: str, candidate_id: str, record) -> Grade: ...


class Benchmark(Protocol):
    version: str
    method: str
    package_digest: str
    identity: dict

    def search_snapshot(self) -> SearchSnapshot: ...
    def validation_cases(self) -> tuple[tuple[Case, ...], str]: ...
    def grade(self, case: Case, result: BusinessResult, trace_digest: str, *,
              request_id: str, candidate_id: str, record) -> Grade: ...
