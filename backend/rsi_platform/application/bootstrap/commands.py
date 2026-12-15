"""Callable platform operations shared by CLI and future management interfaces."""
from __future__ import annotations

import asyncio
import json
import re
from dataclasses import asdict, replace
from pathlib import Path

from rsi_platform.infrastructure.optimizer.sandbox import fetch_source, require_image
from rsi_platform.infrastructure.files import write_bytes, write_json
from rsi_platform.infrastructure.git import HarnessRepository
from rsi_platform.infrastructure.ledger import Ledger
from rsi_platform.infrastructure.trace import LocalTraceArchive
from rsi_platform.application.bootstrap.baseline import git_harness, registration
from rsi_platform.application.bootstrap.config import load_settings
from rsi_platform.application.bootstrap.optimizer import configured_author
from rsi_platform.application.bootstrap.platform import load_platform_config
from rsi_platform.application.bootstrap.registrations import read_experiment
from rsi_platform.application.experiments.lock import LOCK_FILE, load_lock, make_lock, verify_prepared_lock
from rsi_platform.integrations.benchmarks.contracts import validation_report_name
from rsi_platform.application.experiments.replay import replay
from rsi_platform.application.experiments.resolve import search_plan
from rsi_platform.application.experiments.run import search
from rsi_platform.integrations.harnesses.bundle import (
    BUNDLE_PROTOCOL,
    NativeBundle,
    bundle_lock,
)
from rsi_platform.integrations.harnesses.capabilities import group_catalog
from rsi_platform.integrations.harnesses.registry import catalog_records
from rsi_platform.integrations.harnesses.runtimes import catalog_revision, specs_for
from rsi_platform.integrations.harnesses.runtimes.audit import source_inventory
from rsi_platform.integrations.optimizers.compatibility import catalog_targets, group_coverage
from rsi_platform.integrations.optimizers.registry import (
    OPTIMIZERS,
    optimizer_versions,
    resolve_author,
)
from rsi_platform.application.releases.bundles import LOCAL_HARNESS_BUNDLE_FORMAT, accepted_candidate
from rsi_platform.application.releases.versions import GitHarness
from rsi_platform.protocols.model import digest
from rsi_platform.protocols.validation import required_text

RUN_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")


def validate_run_id(run_id: str) -> None:
    if not RUN_ID_PATTERN.fullmatch(run_id):
        raise ValueError("--run-id must be 1–64 characters using letters, digits, dots, dashes, or underscores")


def catalog() -> list[dict]:
    releases = catalog_records()
    for release in releases:
        family, version = release["family"], release["version"]
        native = specs_for(family, version)
        optimizers = {}
        if release["maintenance"] == "active":
            for name, default in OPTIMIZERS.items():
                versions = {}
                for optimizer in optimizer_versions(name):
                    targets = catalog_targets(native, optimizer, family=family, version=version)
                    versions[optimizer.version] = {"id": optimizer.id, "commit": optimizer.commit,
                                                  "registration": optimizer.registration, "target_compatibility": targets,
                                                  "benchmark_adapter": optimizer.benchmark_adapter.identity,
                                                  **({"upstream_version": optimizer.upstream_version}
                                                     if optimizer.upstream_version else {})}
                targets = versions[default.version]["target_compatibility"]
                optimizers[name] = {**default.identity, "registration": default.registration,
                                    "supported_targets": group_coverage(targets),
                                    "target_compatibility": targets}
                if len(versions) > 1:
                    optimizers[name]["versions"] = versions
        release["bundle"] = {
            "protocol": BUNDLE_PROTOCOL, "catalog_revision": catalog_revision(family, version),
            "native_components": [asdict(spec) for spec in native],
            "capability_groups": group_catalog(spec.component for spec in native),
            "author_optimizers": optimizers,
        }
        audit = source_inventory(family, version)
        if audit is not None:
            release["source_inventory"] = audit
    return releases


def fetch_optimizer(algorithm: str, destination: Path | None, *, commit: str | None = None,
                    platform_config: Path | None = None) -> dict:
    name, _, version = algorithm.partition("@")
    optimizer = resolve_author(name, commit, version=version or None)
    if destination is None:
        platform = load_platform_config(platform_config)
        if platform is None:
            raise ValueError("Provide a destination for the source archive or select platform.toml")
        destination = Path(platform.optimizer_artifacts(f"{optimizer.name}@{optimizer.version}")["source_archive"])
    fetch_source(optimizer, destination)
    return {**optimizer.identity, "destination": str(destination.resolve())}


def preflight(config: Path, lock_path: Path | None = None, *, platform_config: Path | None = None) -> dict:
    experiment = read_experiment(config, platform_config=platform_config)
    settings = load_settings(config, author_only=True, experiment=experiment)
    snapshot = settings.benchmark.search_snapshot()
    baseline = settings.baseline_candidate()
    optimizer = configured_author(settings.author_config())
    lock = make_lock(experiment, settings, search_plan(settings, optimizer))
    require_image(optimizer.optimizer)
    if lock_path is not None:
        inputs = {experiment.path}
        if experiment.platform is not None:
            inputs.add(experiment.platform.path)
        if lock_path.resolve() in inputs:
            raise ValueError("The lock cannot replace an input TOML")
        write_json(lock_path, lock)
    worker = optimizer.reflection
    benchmark_lock = getattr(settings.benchmark, "lock", None)
    return {"state": "compatible", "binding": baseline.record()["binding"], "lock_digest": lock["lock_digest"],
                      "runtime_lock": baseline.native.get("runtime_lock"),
                      "profile": settings.profile.id, "operation": settings.profile.operation,
                      "optimizer_commit": optimizer.optimizer.commit, "target_compatibility": optimizer.projection.matches,
                      **({"optimizer_version": optimizer.optimizer.upstream_version} if optimizer.optimizer.upstream_version else {}),
                      "worker": worker.identity,
                      "benchmark": {"version": settings.benchmark.version, "grading": settings.benchmark.method,
                                    "package_digest": settings.benchmark.package_digest,
                                    "adapter": optimizer.optimizer.benchmark_adapter.identity,
                                    "validation_repeats": settings.validation_repeats,
                                    **({"validation_min_correct_delta": settings.validation_min_correct_delta}
                                       if settings.validation_min_correct_delta is not None else {}),
                                    **({"validation_trial_score_delta": settings.validation_trial_score_delta}
                                       if settings.validation_trial_score_delta is not None else {}),
                                    **({"lock": benchmark_lock} if benchmark_lock is not None else {})},
                      "trace_events": settings.trace_events,
                      **({"git_harness": settings.git.identity} if settings.git is not None else {}),
                      **({"selection": settings.adapter.selection} if isinstance(settings.adapter, NativeBundle) else {}),
                      "resources": [{"path": item.path, "label": item.label, "writable": item.writable}
                                    for item in settings.projection().resources.values()],
                      "splits": snapshot.split_counts}


def run_experiment(config: Path | None, output: Path | None, run_id: str, *, bundle: Path | None = None,
                   case_id: str | None = None, git_commit: str | None = None, git_ref: str | None = None,
                   lock_path: Path | None = None, platform_config: Path | None = None) -> dict:
    validate_run_id(run_id)
    replaying = bundle is not None
    native = None
    frozen_git = None
    frozen_optimizer_commit = None
    local_source = None
    author_only = True
    approved = load_lock(lock_path) if lock_path is not None else None
    replay_lock = None
    if approved is not None:
        config = Path(required_text(approved, "source_config"))
        frozen_git = approved["harness"]["git"]
        frozen_optimizer_commit = approved["decision"]["author_optimizer"]["commit"]
    if config is None:
        raise ValueError("Select an experiment TOML or a prepared lock")
    if replaying:
        native = json.loads(bundle.read_text(encoding="utf-8"))
        accepted_candidate(native)
        compatibility = native.get("compatibility", {})
        if not isinstance(compatibility, dict):
            raise ValueError("Invalid experiment compatibility record")
        author = compatibility.get("author_optimizer")
        author_only = isinstance(author, dict)
        frozen_optimizer_commit = author.get("commit") if author_only else None
        frozen_git = compatibility.get("git_harness")
        if native["format"] == LOCAL_HARNESS_BUNDLE_FORMAT:
            replay_lock = load_lock(bundle.parent / LOCK_FILE)
            _verify_bundle_lock(native, replay_lock)
            local_source = bundle.parent / "harness.git"
    original_lock = approved if approved is not None else replay_lock
    recorded_platform = original_lock.get("source_platform_config") if original_lock else None
    experiment = read_experiment(config, platform_config=platform_config,
                                 recorded_platform=Path(recorded_platform) if recorded_platform else None,
                                 legacy_registry=(approved is not None or replaying) and recorded_platform is None)
    if replay_lock is not None:
        # Replaying a completed candidate uses its original Git destination even if the registry moved.
        git = {**experiment.data["git"], "repository": required_text(replay_lock["harness"], "repository")}
        experiment = replace(experiment, data={**experiment.data, "git": git})
    settings = load_settings(config, legacy_replay=replaying,
                             author_only=author_only, frozen_git=frozen_git, frozen_optimizer_commit=frozen_optimizer_commit,
                             frozen_selection=replay_lock["targets"] if replay_lock else None,
                             experiment=experiment, local_root=local_source)
    if output is None:
        output = experiment.platform.state_dir / "runs" if experiment.platform else Path("runs")
    root = (output / run_id).resolve()
    lock = None
    if not replaying:
        optimizer = configured_author(settings.author_config())
        decision = search_plan(settings, optimizer)
        lock = make_lock(experiment, settings, decision)
        verify_prepared_lock(approved, lock)
        require_image(optimizer.optimizer)
    with Ledger(root, run_id, settings.max_trials, LocalTraceArchive(root)) as ledger:
        try:
            if not replaying:
                write_bytes(root / "experiment.toml", experiment.original.encode("utf-8"))
                write_json(root / LOCK_FILE, lock)
                ledger.lock_digest = lock["lock_digest"]
                local = settings.git.start_local(root / "harness.git", {
                    "lock_digest": lock["lock_digest"],
                    "candidate_storage": "local",
                    "optimizer_registration": optimizer.optimizer.registration["ref"],
                    "benchmark_id": settings.benchmark.lock["benchmark_id"] if getattr(settings.benchmark, "lock", None) else None,
                    "benchmark_package_digest": settings.benchmark.package_digest,
                })
                result = asyncio.run(search(replace(settings, git=local), ledger, optimizer, decision=decision,
                                            lock_digest=lock["lock_digest"]))
            else:
                result = asyncio.run(replay(settings, ledger, native, case_id, git_commit, git_ref))
        except (Exception, KeyboardInterrupt) as exc:
            ledger.state("failed", error=getattr(exc, "code", type(exc).__name__))
            try:
                ledger.write_artifact_index()
            except Exception as archive_error:
                exc.add_note(f"Partial artifact index could not be written: {archive_error}")
            raise
        ledger.write_artifact_index()
    return {**result, "output": str(root)}


def _verify_bundle_lock(bundle: dict, lock: dict) -> None:
    if bundle.get("lock_digest") != lock["lock_digest"] or bundle.get("compatibility") != lock["decision"]:
        raise ValueError("The accepted bundle does not match its original experiment lock")


def _verify_report(bundle_path: Path, bundle: dict, candidate_id: str) -> None:
    split = bundle.get("compatibility", {}).get("validation_split", "sealed")
    report = json.loads(bundle_path.with_name(validation_report_name(split)).read_bytes())
    if (digest(report) != bundle["report_digest"] or report.get("state") != "accepted"
            or report.get("candidate_id") != candidate_id
            or report.get("lock_digest") != bundle.get("lock_digest")):
        raise ValueError("Publishing requires the original accepted validation report")


def publish_run(run: Path, version: str, *, bundle_path: Path | None = None) -> dict:
    run = run.resolve()
    path = bundle_path or run / "harness-bundle.json"
    bundle = json.loads(path.read_bytes())
    candidate = accepted_candidate(bundle)
    lock = load_lock(run / LOCK_FILE)
    _verify_bundle_lock(bundle, lock)
    _verify_report(path, bundle, candidate.id)
    git = lock["harness"]["git"]
    commit = required_text(git, "baseline_commit")
    remote = HarnessRepository(required_text(lock["harness"], "repository"), git["business_id"], git["harness_id"])
    local_root = run / "harness.git"
    if not (local_root / "HEAD").is_file():
        raise ValueError("The original local experiment repository is required")
    local = HarnessRepository(str(local_root), remote.business_id, remote.harness_id)
    baseline = local.load(local.baseline_ref(commit), expected=commit, baseline=True)
    source = GitHarness(remote, baseline, required_text(lock["harness"], "baseline_ref"), local=local)
    delivery = source.publish(bundle, version)
    return {"state": "released", "version": version, **source.identity, **delivery.reference(candidate.id)}


def publish_bundle(config: Path, bundle_path: Path, version: str, *, platform_config: Path | None = None) -> dict:
    bundle = json.loads(bundle_path.read_bytes())
    if bundle.get("format") == LOCAL_HARNESS_BUNDLE_FORMAT:
        return publish_run(bundle_path.parent, version, bundle_path=bundle_path)
    if platform_config is not None:
        raise ValueError("Publish a historical bundle with its original experiment configuration")
    candidate = accepted_candidate(bundle)
    data = read_experiment(config, legacy_registry=True).data
    _, runtime, binding = registration(data)
    artifact = required_text(runtime, "artifact_digest")
    if candidate.binding != binding or candidate.native["runtime_lock"] != bundle_lock(binding, artifact):
        raise ValueError("Candidate does not match the registered runtime for publication")
    source = git_harness(data, binding, artifact, frozen=bundle.get("compatibility", {}).get("git_harness"))
    if source is None:
        raise ValueError("Publishing requires a Git-backed experiment")
    _verify_report(bundle_path, bundle, candidate.id)
    delivery = source.publish(bundle, version)
    return {"state": "released", "version": version, **source.identity, **delivery.reference(candidate.id)}
