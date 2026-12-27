"""Resolve a versioned experiment directly into its executable dependencies."""
from __future__ import annotations

from pathlib import Path

from rsi_platform.application.experiments.context import EvidenceSettings, Settings, ValidationPolicy
from rsi_platform.application.setup.baseline import HarnessBaseline, git_inventory, registered_harness
from rsi_platform.application.setup.platform import CAPTURE_FIELDS
from rsi_platform.application.setup.registrations import ExperimentInput
from rsi_platform.infrastructure.optimizer.reflection import ReflectionModel
from rsi_platform.infrastructure.optimizer.sandbox import run_guest
from rsi_platform.infrastructure.progress import progress
from rsi_platform.integrations.benchmarks.workflow import fetch_snapshot, review_filter
from rsi_platform.integrations.benchmarks.registration import (
    BENCHMARK_FIELDS, connect_registered_grader, entry_snapshot, load_run_benchmark,
)
from rsi_platform.integrations.benchmarks.snapshot import RegisteredBenchmark
from rsi_platform.integrations.benchmarks.store import BenchmarkRegistry, MissingBenchmark
from rsi_platform.integrations.harnesses.bundle import BUNDLE_OPERATION, NativeBundle
from rsi_platform.integrations.harnesses.git_manifest import UPLOAD_FORMAT
from rsi_platform.integrations.harnesses.inventory import compile_edit_plan
from rsi_platform.integrations.harnesses.runtimes.releases import ACTIVE_RELEASES
from rsi_platform.integrations.optimizers.compatibility import automatic_edit_plan, require_runtime_pair
from rsi_platform.integrations.optimizers.host import (
    EvidenceAnalysis,
    EvidenceConfig,
    SearchConfig,
    SearchHost,
    optimizer_projection,
)
from rsi_platform.integrations.optimizers.manifests import OptimizerManifest
from rsi_platform.protocols.diagnostics import step
from rsi_platform.protocols.model import digest
from rsi_platform.protocols.trace import CANONICAL_TRACE_FORMAT, TRACE_FORMAT
from rsi_platform.protocols.validation import check_fields, positive, required_text


def _prepare_bundle(experiment: ExperimentInput, harness: HarnessBaseline, *, replaying: bool,
                    frozen_selection: list[dict] | None) -> NativeBundle:
    optimizer = experiment.optimizer
    binding, source = harness.binding, harness.source
    if not replaying:
        if (binding.family, binding.runtime_version) not in ACTIVE_RELEASES:
            raise ValueError("Runtime version is registered for historical replay")
        require_runtime_pair(optimizer, binding.family, binding.runtime_version)
    files = source.baseline.files
    descriptions = {item.resource["path"]: item.description for item in experiment.targets if item.description}
    if frozen_selection is not None:
        plan = frozen_selection
    elif experiment.targets:
        plan = compile_edit_plan(binding, files, {"targets": [item.selection() for item in experiment.targets],
                                                  "baseline_digest": experiment.baseline_digest},
                                 native_paths=optimizer.operation == BUNDLE_OPERATION, resources=git_inventory(source, binding))
    else:
        if experiment.baseline_digest is not None and experiment.baseline_digest != digest(files):
            raise ValueError("NATIVE_BASELINE_DRIFT: refresh rsi discover before choosing targets again")
        plan = automatic_edit_plan(binding, files, git_inventory(source, binding), optimizer,
                                   target=experiment.target, components=experiment.components,
                                   skill_slots=experiment.skill_slots)
    native_bundle = NativeBundle(binding, harness.artifact, files, plan, [item["id"] for item in plan],
                                 evidence_stage=harness.evidence_stage, skill_descriptions=descriptions)
    if not replaying:
        projection = optimizer_projection(native_bundle, optimizer)
        for item, target in zip(plan, experiment.targets):
            compatible = projection.matches.get(item["id"])
            if compatible is not None and compatible["operation"] != target.operation:
                raise ValueError(f"The selected target {item['id']} requires {compatible['operation']}")
    return native_bundle


def _workflow_benchmark(experiment: ExperimentInput, frozen: dict | None,
                        replaying: bool) -> RegisteredBenchmark:
    selector = experiment.benchmark
    name, version_id = selector["benchmark_id"], selector["source_version_id"]
    status = review_filter(selector)
    validation = selector.get("validation_case_ids")
    revisions = selector.get("case_revisions")
    registry = BenchmarkRegistry(experiment.platform.benchmark_registry)
    if frozen is not None:
        if "version_id" in frozen or "platform_version" in frozen:
            raise ValueError("Use the source version in the Benchmark lock. Create a new preflight lock.")
        locked = frozen["benchmark_lock"]
        if (locked.get("benchmark_id") != name or locked.get("source_version_id") != version_id
                or review_filter(locked) != status or locked.get("case_revisions") != revisions
                or locked.get("validation_case_ids") != validation):
            raise ValueError("Benchmark selection changed since preflight")
        snapshot = registry.load(name, locked["version"])
        if snapshot.identity != locked:
            raise ValueError("Local Benchmark does not match the experiment lock")
    else:
        if replaying:
            raise ValueError("Replay requires the original Benchmark lock")
        ref = experiment.registrations["benchmark"]["ref"]
        entry = experiment.platform.entry("benchmarks", ref, BENCHMARK_FIELDS)
        path = Path(required_text(entry.get("source", {}), "path")).expanduser()
        database = experiment.platform.path.parent / path
        snapshot = fetch_snapshot(database, name, experiment.business["agent_id"], version_id,
                                  review_status=status, case_revisions=revisions, validation_case_ids=validation)
    if selector.get("package_digest", snapshot.package_digest) != snapshot.package_digest:
        raise ValueError("Benchmark digest differs from expected_package_digest")
    return snapshot


def _benchmark(experiment: ExperimentInput, selector: dict, replaying: bool) -> RegisteredBenchmark:
    platform = experiment.platform
    path = platform.benchmark_registry
    identity = (selector["benchmark_id"], selector["version"])
    ref = "@".join(identity)
    progress("读取 Benchmark %s", ref)
    try:
        return load_run_benchmark(selector, registry_path=path)
    except MissingBenchmark:
        if replaying:
            raise
    registration = experiment.registrations["benchmark"]["ref"]
    entry = platform.entry("benchmarks", registration, BENCHMARK_FIELDS)
    if "source" not in entry:
        raise ValueError(f"{ref} 尚未导入。请在 {platform.path} 对应题包下填写 path 或 url，或先导入该版本")
    progress("首次导入 Benchmark %s", ref)
    snapshot = entry_snapshot(identity, entry, platform.path.parent)
    if "package_digest" in selector and snapshot.package_digest != selector["package_digest"]:
        raise ValueError("Resolved Benchmark digest differs from snapshot")
    BenchmarkRegistry(path).register(snapshot)
    return load_run_benchmark(selector, registry_path=path)


@step("校验实验配置", "检查业务、预算、验收规则和 Trace 格式。")
def load_settings(experiment: ExperimentInput, *, replaying: bool = False,
                  frozen_git: dict | None = None, frozen_optimizer_commit: str | None = None,
                  frozen_selection: list[dict] | None = None, frozen_decision: dict | None = None,
                  local_root: Path | None = None) -> Settings | EvidenceSettings:
    """Connect an experiment to its business, baseline, Benchmark and optimizer.

    `replaying` reloads an accepted candidate, so it skips the admission checks that only gate new searches.
    """
    optimizer = experiment.optimizer
    if frozen_optimizer_commit is not None and frozen_optimizer_commit != optimizer.commit:
        raise ValueError("Optimizer commit differs from the original experiment")
    selector = experiment.benchmark
    dynamic = selector is not None and selector["version"] == "workflow"
    benchmark = None
    if selector is not None:
        with step("读取 Benchmark", "核对题目、来源版本和本地快照。"):
            benchmark = (_workflow_benchmark(experiment, frozen_decision, replaying)
                         if dynamic else _benchmark(experiment, selector, replaying))
    harness = registered_harness(experiment, frozen=frozen_git, local_root=local_root)
    if dynamic and frozen_decision is None:
        BenchmarkRegistry(experiment.platform.benchmark_registry).register(benchmark)
    source = harness.source
    with step("选择优化组件", "核对算法与运行时版本。可省略 targets 自动选择，或用 rsi discover 查看可用项。"):
        native_bundle = _prepare_bundle(experiment, harness, replaying=replaying, frozen_selection=frozen_selection)
    budget = experiment.budget
    capture = capture_policy(experiment.capture)
    max_proposals = positive(budget.get("max_proposals", 20), "max_proposals", integer=True)
    if benchmark is None:
        return EvidenceSettings(native_bundle=native_bundle, optimizer=optimizer, parameters=experiment.parameters,
                                reflection_model=experiment.reflection_model, max_proposals=max_proposals,
                                git=source, inputs=experiment.inputs, capture=capture)
    capabilities = harness.capabilities
    if dynamic:
        trace_format = experiment.source_trace_format or CANONICAL_TRACE_FORMAT
    else:
        check_fields(capabilities, {"harness_bundle_format": UPLOAD_FORMAT}, what="Business capabilities")
        trace_format = capabilities.get("trace_format")
    if trace_format not in (TRACE_FORMAT, CANONICAL_TRACE_FORMAT) or CANONICAL_TRACE_FORMAT not in optimizer.trace_formats:
        raise ValueError(f"Benchmark experiments require {CANONICAL_TRACE_FORMAT} or a supported source mapped to it")
    if harness.endpoint is None or selector is None:
        raise ValueError("Benchmark search requires a business endpoint and a registered Benchmark")
    with step("连接 Benchmark 评分服务", "核对 grader 地址、凭据、题目版本和业务可提供的证据。"):
        benchmark = connect_registered_grader(benchmark, selector, capabilities)
    validation = validation_policy(budget, benchmark, optimizer)
    business = experiment.business
    service = harness.endpoint.runner(native_bundle, positive(business.get("timeout_seconds", 60), "business.timeout_seconds"),
                                      positive(business.get("poll_seconds", 0.25), "business.poll_seconds"))
    return Settings(
        native_bundle=native_bundle, service=service, optimizer=optimizer, parameters=experiment.parameters, benchmark=benchmark,
        reflection_model=experiment.reflection_model,
        max_trials=positive(budget.get("max_trials", 100), "max_trials", integer=True),
        max_proposals=max_proposals, git=source, trace_events=optimizer.trace_events,
        max_parallel_trials=positive(budget.get("max_parallel_trials", 1), "max_parallel_trials", integer=True),
        validation=validation,
        source_trace_format=trace_format, capture=capture, inputs=experiment.inputs, business_capabilities=capabilities,
    )


def capture_policy(capture: dict) -> dict:
    if not isinstance(capture, dict) or capture.keys() - CAPTURE_FIELDS:
        raise ValueError(f"capture accepts {', '.join(sorted(CAPTURE_FIELDS))}")
    debug, exports = capture.get("optimizer_debug", False), capture.get("optimizer_exports", [])
    if type(debug) is not bool or not isinstance(exports, list) or not all(isinstance(item, str) and item for item in exports):
        raise ValueError("capture requires a boolean optimizer_debug and an array of optimizer export IDs")
    if len(exports) != len(set(exports)):
        raise ValueError("Duplicate optimizer export ID")
    return {"optimizer_debug": debug, "optimizer_exports": exports}


def validation_policy(budget: dict, benchmark: RegisteredBenchmark, optimizer: OptimizerManifest) -> ValidationPolicy:
    validation_repeats = positive(budget.get("validation_repeats", 1), "validation_repeats", integer=True)
    if validation_repeats > 1 and optimizer.require_benchmark_adapter().validation_feedback != "scores":
        raise ValueError("validation_repeats above 1 requires an optimizer that receives score-only val feedback")
    minimum = budget.get("validation_min_correct_delta")
    if minimum is not None:
        if benchmark.validation_score_kind != "binary":
            raise ValueError("validation_min_correct_delta requires binary validation scores")
        minimum = positive(minimum, "validation_min_correct_delta", integer=True)
        if validation_repeats < 2 or minimum > validation_repeats:
            raise ValueError("validation_min_correct_delta requires repeated validation and cannot exceed validation_repeats")
    trial_delta = budget.get("validation_trial_score_delta")
    if trial_delta is not None:
        trial_delta = positive(trial_delta, "validation_trial_score_delta")
        if (trial_delta > 1 or validation_repeats < 2 or minimum is not None
                or benchmark.validation_score_kind != "continuous"):
            raise ValueError("validation_trial_score_delta requires continuous validation scores, "
                             "repeated validation and a threshold at most 1")
    return ValidationPolicy(repeats=validation_repeats, min_correct_delta=minimum, trial_score_delta=trial_delta)


def configured_host(config: SearchConfig | EvidenceConfig) -> SearchHost | EvidenceAnalysis:
    strategy = config.optimizer.host_strategy()
    with step("配置反思模型", "检查反思模型的 url、model 及 token_env 指定的环境变量。"):
        reflection = ReflectionModel(config.reflection_model, config.max_proposals)
    if isinstance(config, SearchConfig) and config.optimizer.benchmark_adapter and issubclass(strategy, SearchHost):
        return strategy(config, reflection, run_guest)
    if isinstance(config, EvidenceConfig) and config.optimizer.benchmark_adapter is None and issubclass(strategy, EvidenceAnalysis):
        return strategy(config, reflection, run_guest)
    raise ValueError(f"{config.optimizer.id} host does not implement its declared experiment workflow")
