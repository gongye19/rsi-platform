"""The configured collaborators and budget for one experiment."""

from dataclasses import dataclass
from pathlib import Path

from rsi_platform.integrations.benchmarks.contracts import Benchmark
from rsi_platform.integrations.businesses.ports import BusinessRunner
from rsi_platform.integrations.harnesses.bundle import NativeBundle
from rsi_platform.integrations.harnesses.legacy.runtime import RuntimeAdapter
from rsi_platform.integrations.harnesses.legacy.profiles import AlgorithmProfile
from rsi_platform.integrations.harnesses.projection import Projection, single_projection
from rsi_platform.integrations.optimizers.host import SearchConfig
from rsi_platform.integrations.optimizers.registry import AuthorOptimizer
from rsi_platform.application.releases.versions import GitHarness


@dataclass(frozen=True)
class Settings:
    adapter: RuntimeAdapter | NativeBundle
    service: BusinessRunner
    algorithm: str
    profile: AlgorithmProfile | AuthorOptimizer
    parameters: dict
    benchmark: Benchmark
    worker: dict
    config_dir: Path
    max_trials: int
    max_proposals: int
    git: GitHarness | None = None
    trace_events: tuple[str, ...] = ()
    max_parallel_trials: int = 1
    validation_repeats: int = 1
    validation_min_correct_delta: int | None = None
    validation_trial_score_delta: float | None = None
    source_trace_format: str | None = None
    capture: dict | None = None

    @property
    def author(self) -> AuthorOptimizer | None:
        return self.profile if isinstance(self.profile, AuthorOptimizer) else None

    @property
    def benchmark_version(self) -> str:
        return self.benchmark.version

    def author_config(self) -> SearchConfig:
        author = self.author
        if author is None or not isinstance(self.adapter, NativeBundle):
            raise ValueError("New experiments require an integrated author optimizer and native bundle")
        return SearchConfig(author, self.adapter, self.parameters, self.worker, self.config_dir,
                            self.max_trials, self.max_proposals, self.benchmark.method, self.trace_events,
                            self.validation_repeats, self.capture)

    def projection(self) -> Projection:
        if isinstance(self.adapter, NativeBundle):
            return self.adapter.projection
        return single_projection(self.adapter.baseline, self.profile, self.parameters)

    def baseline_candidate(self):
        if isinstance(self.adapter, NativeBundle):
            return self.adapter.baseline_candidate()
        return self.adapter.candidate(self.adapter.baseline)
