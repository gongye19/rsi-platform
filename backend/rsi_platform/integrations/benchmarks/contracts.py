"""Shared Benchmark cases, split snapshots, and grading results."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from rsi_platform.protocols.model import BusinessResult

PACKAGE_FORMAT = "rsi.benchmark.v2"  # a directory package; importing turns it into a rsi.benchmark.v3 snapshot
VALIDATION_SPLIT = "val"
SEARCH_SPLITS = ("train", VALIDATION_SPLIT)
HOLDOUT = "holdout"
GRADERS = {"text_exact", "json_exact", "json_fields", "artifact_checks", "mock_rubric"}
PRIVATE_FIELDS = {"answer", "expected", "reference", "ground_truth"}


def benchmark_splits(splits: object) -> tuple[str, ...]:
    if not isinstance(splits, dict) or set(splits) not in (set(SEARCH_SPLITS), {*SEARCH_SPLITS, HOLDOUT}):
        raise ValueError("Benchmark splits require train, val and optionally holdout")
    return (*SEARCH_SPLITS, HOLDOUT) if HOLDOUT in splits else SEARCH_SPLITS


@dataclass(frozen=True)
class Case:
    id: str
    split: str
    public: dict
    expected: object
    tags: tuple[str, ...] = ()
    version_id: int | None = None


@dataclass(frozen=True)
class SearchSnapshot:
    cases: tuple[Case, ...]
    search_digest: str
    validation_digest: str
    acceptance_count: int
    acceptance_split: str = VALIDATION_SPLIT

    @property
    def split_counts(self) -> dict[str, int]:
        counts = {split: sum(case.split == split for case in self.cases) for split in SEARCH_SPLITS}
        counts[self.acceptance_split] = self.acceptance_count
        return counts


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


class Grader(Protocol):
    def grade(self, case: Case, result: BusinessResult, trace_digest: str, *,
              request_id: str, candidate_id: str, record) -> Grade: ...


class Benchmark(Protocol):
    @property
    def version(self) -> str: ...
    @property
    def method(self) -> str: ...
    @property
    def package_digest(self) -> str: ...
    @property
    def identity(self) -> dict: ...

    def search_snapshot(self) -> SearchSnapshot: ...
    def validation_cases(self) -> tuple[tuple[Case, ...], str]: ...
    def grade(self, case: Case, result: BusinessResult, trace_digest: str, *,
              request_id: str, candidate_id: str, record) -> Grade: ...
