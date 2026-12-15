"""Shared Benchmark cases, split snapshots, and grading results."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from rsi_platform.protocols.model import BusinessResult

BENCHMARK_FORMAT = "rsi.benchmark.v1"
VALIDATION_BENCHMARK_FORMAT = "rsi.benchmark.v2"
GRADERS = {"text_exact", "json_exact", "json_fields", "artifact_checks"}
PRIVATE_FIELDS = {"answer", "expected", "reference", "ground_truth"}


def validation_digest_key(split: str) -> str:
    return "validation_digest" if split == "val" else "sealed_digest"


def validation_report_name(split: str) -> str:
    return "validation-report.json" if split == "val" else "sealed-report.json"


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
    validation_split: str

    @property
    def split_counts(self) -> dict[str, int]:
        counts = {split: sum(case.split == split for case in self.cases)
                  for split in ("train", "val" if self.validation_split == "val" else "dev")}
        return counts | {self.validation_split: self.validation_count}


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


class Benchmark(Protocol):
    version: str
    method: str
    package_digest: str | None
    validation_split: str

    def search_snapshot(self) -> SearchSnapshot: ...
    def validation_cases(self) -> tuple[tuple[Case, ...], str]: ...
    def grade(self, case: Case, result: BusinessResult, trace_digest: str, *,
              request_id: str, candidate_id: str, record) -> Grade: ...
