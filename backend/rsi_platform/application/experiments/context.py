"""The configured collaborators and budget for one experiment."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from rsi_platform.application.releases.versions import GitHarness
from rsi_platform.integrations.benchmarks.contracts import Benchmark
from rsi_platform.integrations.businesses.ports import BusinessRunner
from rsi_platform.integrations.inputs import InputSnapshot
from rsi_platform.integrations.harnesses.bundle import NativeBundle
from rsi_platform.integrations.optimizers.host import EvidenceConfig, SearchConfig
from rsi_platform.integrations.optimizers.manifests import OptimizerManifest
from rsi_platform.protocols.model import Candidate


@dataclass(frozen=True)
class Settings:
    """A Benchmark search: candidates run on the business and are scored."""
    native_bundle: NativeBundle
    service: BusinessRunner
    optimizer: OptimizerManifest
    parameters: dict
    benchmark: Benchmark
    reflection_model: dict
    config_dir: Path
    max_trials: int
    max_proposals: int
    git: GitHarness
    trace_events: tuple[str, ...] = ()
    max_parallel_trials: int = 1
    validation_repeats: int = 1
    validation_min_correct_delta: int | None = None
    validation_trial_score_delta: float | None = None
    source_trace_format: str | None = None
    capture: dict | None = None
    inputs: tuple[InputSnapshot, ...] = ()
    business_capabilities: dict | None = None

    @property
    def benchmark_version(self) -> str:
        return self.benchmark.version

    def host_config(self) -> SearchConfig:
        return SearchConfig(self.optimizer, self.native_bundle, self.parameters, self.reflection_model, self.config_dir,
                            self.max_trials, self.max_proposals, self.benchmark.method, self.trace_events,
                            self.validation_repeats, self.capture, self.inputs)

    def baseline_candidate(self) -> Candidate:
        return self.native_bundle.baseline_candidate()


@dataclass(frozen=True)
class EvidenceSettings:
    """A proposal from archived evidence: no business trials and no Benchmark."""
    native_bundle: NativeBundle
    optimizer: OptimizerManifest
    parameters: dict
    reflection_model: dict
    config_dir: Path
    max_proposals: int
    git: GitHarness
    inputs: tuple[InputSnapshot, ...]
    capture: dict

    def host_config(self) -> EvidenceConfig:
        return EvidenceConfig(self.optimizer, self.native_bundle, self.parameters, self.reflection_model, self.config_dir,
                              self.max_proposals, self.capture, self.inputs)
