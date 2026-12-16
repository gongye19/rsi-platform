"""The configured collaborators and budget for one experiment."""
from __future__ import annotations

from dataclasses import dataclass

from rsi_platform.application.releases.versions import GitHarness
from rsi_platform.integrations.benchmarks.contracts import Benchmark
from rsi_platform.integrations.businesses.ports import BusinessRunner
from rsi_platform.integrations.inputs import InputSnapshot
from rsi_platform.integrations.harnesses.bundle import NativeBundle
from rsi_platform.integrations.optimizers.host import EvidenceConfig, SearchConfig
from rsi_platform.integrations.optimizers.manifests import OptimizerManifest
from rsi_platform.protocols.model import Candidate


@dataclass(frozen=True, kw_only=True)
class ValidationPolicy:
    repeats: int = 1
    min_correct_delta: int | None = None
    trial_score_delta: float | None = None


@dataclass(frozen=True, kw_only=True)
class Settings:
    """A Benchmark search: candidates run on the business and are scored."""
    native_bundle: NativeBundle
    service: BusinessRunner
    optimizer: OptimizerManifest
    parameters: dict
    benchmark: Benchmark
    reflection_model: dict
    max_trials: int
    max_proposals: int
    git: GitHarness
    trace_events: tuple[str, ...] = ()
    max_parallel_trials: int = 1
    validation: ValidationPolicy = ValidationPolicy()
    source_trace_format: str | None = None
    capture: dict | None = None
    inputs: tuple[InputSnapshot, ...] = ()
    business_capabilities: dict | None = None

    @property
    def benchmark_version(self) -> str:
        return self.benchmark.version

    def host_config(self) -> SearchConfig:
        return SearchConfig(
            optimizer=self.optimizer, native_bundle=self.native_bundle, parameters=self.parameters,
            reflection_model=self.reflection_model, max_trials=self.max_trials, max_proposals=self.max_proposals,
            benchmark_method=self.benchmark.method, trace_events=self.trace_events,
            validation_repeats=self.validation.repeats, capture=self.capture, inputs=self.inputs,
        )

    def baseline_candidate(self) -> Candidate:
        return self.native_bundle.baseline_candidate()


@dataclass(frozen=True, kw_only=True)
class EvidenceSettings:
    """A proposal from archived evidence: no business trials and no Benchmark."""
    native_bundle: NativeBundle
    optimizer: OptimizerManifest
    parameters: dict
    reflection_model: dict
    max_proposals: int
    git: GitHarness
    inputs: tuple[InputSnapshot, ...]
    capture: dict

    def host_config(self) -> EvidenceConfig:
        return EvidenceConfig(
            optimizer=self.optimizer, native_bundle=self.native_bundle, parameters=self.parameters,
            reflection_model=self.reflection_model, max_proposals=self.max_proposals,
            capture=self.capture, inputs=self.inputs,
        )
