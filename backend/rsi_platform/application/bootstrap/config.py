"""Compose business, Harness, Benchmark, and optimizer dependencies from an experiment config."""
from __future__ import annotations

import time
from dataclasses import asdict
from pathlib import Path

from rsi_platform.integrations.businesses.connectors.http import (
    LockedBusiness,
)
from rsi_platform.infrastructure.http import connection
from rsi_platform.application.bootstrap.baseline import (
    git_capabilities,
    git_harness,
    git_inventory,
    native_snapshot,
    registration,
)
from rsi_platform.integrations.benchmarks.registration import connect_registered_grader, load_replay_benchmark, load_run_benchmark
from rsi_platform.integrations.businesses.registry import business_endpoint
from rsi_platform.application.bootstrap.registrations import ExperimentInput, read_experiment
from rsi_platform.application.experiments.context import Settings
from rsi_platform.application.experiments.lock import capture_policy
from rsi_platform.integrations.harnesses.bundle import (
    BUNDLE_COMPONENT,
    BUNDLE_PROTOCOL,
    BUNDLE_PROTOCOLS,
    NativeBundle,
    bundle_lock,
)
from rsi_platform.integrations.harnesses.registry import (
    ACTIVE_RELEASES,
    resolve,
)
from rsi_platform.integrations.harnesses.inventory import compile_edit_plan
from rsi_platform.application.bootstrap.legacy import legacy_runner
from rsi_platform.integrations.harnesses.legacy.profiles import (
    configured_parameters,
    match,
)
from rsi_platform.integrations.optimizers.compatibility import automatic_edit_plan, require_runtime_pair
from rsi_platform.integrations.optimizers.registry import resolve_author
from rsi_platform.integrations.optimizers.text_projection import TextProjection
from rsi_platform.integrations.harnesses.git_manifest import UPLOAD_FORMAT
from rsi_platform.protocols.trace import CANONICAL_TRACE_FORMAT, TRACE_FORMAT
from rsi_platform.protocols.validation import check_fields, positive, required_text


def load_settings(path: Path, *, legacy_replay: bool = False, author_only: bool = False,
                  frozen_git: dict | None = None, frozen_optimizer_commit: str | None = None,
                  frozen_selection: list[dict] | None = None,
                  experiment: ExperimentInput | None = None, local_root: Path | None = None) -> Settings:
    experiment = experiment or read_experiment(path)
    path, data = experiment.path, experiment.data
    business, runtime, binding = registration(data)
    family, protocol = binding.family, binding.protocol
    release = resolve(family, binding.runtime_version)
    component = BUNDLE_COMPONENT if protocol in BUNDLE_PROTOCOLS else release.component(protocol)
    algorithm, benchmark, worker = data["algorithm"], data["benchmark"], data["worker"]
    registry_path = experiment.platform.benchmark_registry if experiment.platform else None
    suite = load_run_benchmark(benchmark, path.parent, registry_path=registry_path) if author_only and not legacy_replay else None
    name = required_text(algorithm, "name")
    backend = algorithm.get("backend", "author" if author_only else "legacy")
    if backend not in {"author", "legacy"} or (author_only and backend != "author"):
        raise ValueError("New experiments require an integrated author optimizer")
    if backend == "author":
        commit = required_text(algorithm, "commit") if "commit" in algorithm else None
        if commit is not None and frozen_optimizer_commit is not None and commit != frozen_optimizer_commit:
            raise ValueError("Replay optimizer commit differs from the original experiment")
        author = resolve_author(name, frozen_optimizer_commit or commit, version=algorithm.get("version"))
    else:
        author = None
    if author is not None and protocol != BUNDLE_PROTOCOL:
        raise ValueError(f"Author optimizers require {BUNDLE_PROTOCOL}")
    if author is not None and not legacy_replay and (family, binding.runtime_version) not in ACTIVE_RELEASES:
        raise ValueError("Runtime version is registered for historical replay")
    if author is not None and not legacy_replay:
        require_runtime_pair(author, family, binding.runtime_version)
    trace_events = algorithm.get("trace_events", list(author.trace_events) if author and experiment.registrations else [])
    if (not isinstance(trace_events, list) or len(trace_events) > 32
            or not all(isinstance(item, str) and item.strip() for item in trace_events)):
        raise ValueError("algorithm.trace_events must be a list of up to 32 event types")
    parameters = algorithm.get("parameters", {})
    if not isinstance(parameters, dict):
        raise ValueError("Algorithm parameters must be a table")
    if author is None and name == "ace":
        parameters = {"max_reflection_rounds": 1, **parameters}
    algorithm_profile = author
    if author is None:
        algorithm_profile = match(name, component, worker, parameters)
    timeout = positive(business.get("timeout_seconds", 60), "timeout_seconds")
    poll = positive(business.get("poll_seconds", 0.25), "poll_seconds")
    endpoint = business_endpoint(business) if protocol == BUNDLE_PROTOCOL else None
    http = None if endpoint is not None else connection(business)
    source = None
    unified_trace = False
    trace_format = None
    facts = {}
    if "git" in data and protocol != BUNDLE_PROTOCOL:
        raise ValueError(f"Git harness source requires {BUNDLE_PROTOCOL}")
    if protocol in BUNDLE_PROTOCOLS:
        artifact = required_text(runtime, "artifact_digest")
        lock = bundle_lock(binding, artifact)
        evidence_stage = business.get("evidence_stage", "native")
        if runtime.get("allowed_operations") != [component.operation]:
            raise ValueError(f"OPERATION_NOT_ALLOWED: experiment must authorize {component.operation}")
        if endpoint is not None:
            if "git" in data:
                facts = git_capabilities(endpoint, timeout, binding, artifact, evidence_stage,
                                         required_text(data["git"], "harness_id"), experiment.facts)
                source = git_harness(data, binding, artifact, facts=facts, frozen=frozen_git, local_root=local_root)
            if author is not None and not legacy_replay and (source is None or source.transport != "bundle"):
                raise ValueError("Author optimizers require a Git baseline and native bundle upload")
            if source is None:
                files = native_snapshot(endpoint, binding, artifact, timeout, evidence_stage)
                resources = None
            else:
                if source.transport == "bundle":
                    check_fields(facts, {"harness_bundle_format": UPLOAD_FORMAT})
                    trace_format = facts.get("trace_format")
                    if trace_format not in (None, TRACE_FORMAT, CANONICAL_TRACE_FORMAT):
                        raise ValueError("Unsupported business trace format")
                    unified_trace = trace_format in (TRACE_FORMAT, CANONICAL_TRACE_FORMAT)
                files, resources = source.baseline.files, git_inventory(source, binding)
            if author is not None and not legacy_replay and not unified_trace:
                raise ValueError(f"Author experiments require business trace {TRACE_FORMAT}")
            selection = data.get("optimization", {})
            if author is not None and experiment.registrations and resources is not None and not selection.get("targets"):
                plan = (frozen_selection if frozen_selection is not None else
                        automatic_edit_plan(binding, files, resources, author, target=experiment.target))
            else:
                plan = compile_edit_plan(binding, files, selection, algorithm_profile, resources=resources)
            if author is None:
                parameters = configured_parameters(name, parameters, plan)
            selected = [item["id"] for item in plan]
        else:
            if not legacy_replay:
                raise ValueError(f"Legacy native bundles are retained for replay and export. New experiments use {BUNDLE_PROTOCOL}")
            selected = runtime.get("resource_ids")
            if not isinstance(selected, list) or not all(isinstance(item, str) for item in selected):
                raise ValueError("Legacy experiment must list resource_ids")
            capabilities = http.request("/v1/capabilities", deadline=time.monotonic() + timeout)
            check_fields(capabilities, {"runtime_lock": lock})
            bundle = capabilities.get("native_bundle")
            if not isinstance(bundle, dict):
                raise ValueError("Business did not advertise a legacy native bundle")
            check_fields(bundle, {"binding": asdict(binding), "evidence_stage": evidence_stage})
            files, plan = bundle["files"], bundle["grants"]
        adapter = NativeBundle(binding, artifact, files, plan, selected, None if author else algorithm_profile, parameters,
                               evidence_stage=evidence_stage)
        if author is not None and not legacy_replay:
            projection = TextProjection(adapter, author)
            operations = experiment.registrations.get("target_operations", [])
            for item, operation in zip(plan, operations):
                compatible = projection.matches.get(item["id"])
                if compatible is not None and compatible["operation"] != operation:
                    raise ValueError(f"The selected target {item['id']} requires {compatible['operation']}")
        service = (endpoint.runner(adapter, timeout, poll, unified_trace=unified_trace)
                   if endpoint is not None else LockedBusiness(http, adapter, timeout, poll))
    else:
        adapter, service = legacy_runner(binding, runtime, component, http, path, timeout, poll)
    if suite is None:
        suite = load_replay_benchmark(benchmark, path.parent, facts, registry_path=registry_path,
                                      allows_remote=author is not None and source is not None and source.transport == "bundle")
    if (trace_events or suite.method in {"artifact_checks", "http"}) and not unified_trace:
        raise ValueError(f"This experiment needs a business service advertising {TRACE_FORMAT}")
    suite = connect_registered_grader(suite, benchmark, facts)
    budget = data.get("budget", {})
    validation_repeats = positive(budget.get("validation_repeats", 1), "validation_repeats", integer=True)
    if validation_repeats > 1 and (author is None or name != "gepa" or suite.validation_split != "val"
                                   or author.benchmark_adapter.validation_feedback != "scores"):
        raise ValueError("validation_repeats above 1 requires GEPA with a score-only val split")
    minimum = budget.get("validation_min_correct_delta")
    if minimum is not None:
        minimum = positive(minimum, "validation_min_correct_delta", integer=True)
        if validation_repeats < 2 or minimum > validation_repeats:
            raise ValueError("validation_min_correct_delta requires repeated validation and cannot exceed validation_repeats")
    trial_delta = budget.get("validation_trial_score_delta")
    if trial_delta is not None:
        trial_delta = positive(trial_delta, "validation_trial_score_delta")
        if (trial_delta > 1 or validation_repeats < 2 or minimum is not None or suite.method != "http"
                or getattr(suite, "lock", None) is None
                or suite.manifest["evaluator"]["upstream"]["score_kind"] != "continuous"):
            raise ValueError("validation_trial_score_delta requires a registered continuous HTTP evaluator, "
                             "repeated validation and a threshold at most 1")
    settings = Settings(adapter, service, name, algorithm_profile, parameters, suite, worker, path.parent,
               positive(budget.get("max_trials", 100), "max_trials", integer=True),
               positive(budget.get("max_proposals", 20), "max_proposals", integer=True), source, tuple(trace_events),
               positive(budget.get("max_parallel_trials", 1), "max_parallel_trials", integer=True),
               validation_repeats, minimum, trial_delta, trace_format, capture_policy(data))
    settings.projection()
    return settings
