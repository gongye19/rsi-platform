"""Physical business requests permitted for a Benchmark run."""
from dataclasses import dataclass


@dataclass(frozen=True, kw_only=True)
class TrialBudget:
    search: int
    retries: int
    acceptance: int

    def __post_init__(self) -> None:
        if any(type(value) is not int or value < 0 for value in (self.search, self.retries, self.acceptance)):
            raise ValueError("Trial allocations must be nonnegative integers")

    @property
    def total(self) -> int:
        return self.search + self.retries + self.acceptance
