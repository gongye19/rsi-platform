"""Check, run and replay one experiment."""
from __future__ import annotations

import asyncio
import json
import re
import traceback
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from importlib.resources import files
from pathlib import Path

from rsi_platform.application.experiments.context import EvidenceSettings, Settings
from rsi_platform.application.experiments.lock import (
    LOCK_FILE, load_lock, make_lock, verify_bundle_lock, verify_prepared_lock, verify_replay_targets,
)
from rsi_platform.application.experiments.replay import replay
from rsi_platform.application.experiments.resolve import proposal_plan, search_plan
from rsi_platform.application.experiments.run import propose_from_evidence, search
from rsi_platform.application.releases.bundles import accepted_candidate
from rsi_platform.application.setup.config import configured_host, load_settings
from rsi_platform.application.setup.registrations import ExperimentInput, read_experiment
from rsi_platform.infrastructure.files import write_json
from rsi_platform.infrastructure.ledger import Ledger
from rsi_platform.infrastructure.optimizer.sandbox import build_image, check_startup, fetch_source, require_image
from rsi_platform.infrastructure.progress import progress, progress_log
from rsi_platform.infrastructure.trace_archive import LocalTraceArchive
from rsi_platform.integrations.harnesses.git_manifest import segment
from rsi_platform.integrations.optimizers.host import EvidenceAnalysis, SearchHost
from rsi_platform.protocols.diagnostics import failure_step, step
from rsi_platform.protocols.validation import required_text

RUN_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")


def validate_run_id(run_id: str) -> None:
    if not RUN_ID_PATTERN.fullmatch(run_id):
        raise ValueError("--run-id must be 1–64 characters using letters, digits, dots, dashes, or underscores")
    segment(run_id, "run ID")


def _prepare_optimizer(experiment: ExperimentInput, settings: Settings | EvidenceSettings):
    optimizer = settings.optimizer
    ref = f"{optimizer.name}@{optimizer.version}"
    source = Path(settings.parameters["source_archive"])
    with step("准备算法源码", f"核对 {ref} 的下载网络、SHA-256 和源码包路径 {source}。内网可预置 source_archive。"):
        if not source.exists():
            entries = experiment.platform.entries.get("optimizer_artifacts", {})
            if "source_archive" in entries.get(ref, {}):
                raise FileNotFoundError(f"配置的 source_archive 不存在: {source}")
            progress("下载并校验算法源码 %s", ref)
            fetch_source(optimizer, source)
    config = settings.host_config()
    if optimizer.image is None and "sandbox_image" not in config.parameters:
        with step("构建算法镜像", "检查 Docker 权限、基础镜像和软件源。离线可在 [[artifact]] 指定 sandbox_image。"):
            dockerfile = files(optimizer.package).joinpath("Dockerfile").read_bytes()
            config = replace(config, parameters={**config.parameters, "sandbox_image": build_image(dockerfile)})
    return configured_host(config)


@step("准备实验计划", "核对算法参数、预算、验收集和预检锁。")
def _prepare_run(experiment: ExperimentInput, settings: Settings | EvidenceSettings, approved: dict | None = None):
    progress("检查算法、预算和 Docker 镜像")
    host = _prepare_optimizer(experiment, settings)
    if isinstance(settings, EvidenceSettings) and isinstance(host, EvidenceAnalysis):
        decision, start = proposal_plan(settings, host)

        def execute(ledger, git):
            return propose_from_evidence(replace(settings, git=git), ledger, host, start=start,
                                         decision=decision, lock_digest=lock["lock_digest"])

    elif isinstance(settings, Settings) and isinstance(host, SearchHost):
        decision, start = search_plan(settings, host)

        def execute(ledger, git):
            return search(replace(settings, git=git), ledger, host, start=start,
                          decision=decision, lock_digest=lock["lock_digest"])

    else:
        raise ValueError("Optimizer host does not match the experiment workflow")
    check_startup(start)
    lock = make_lock(experiment, settings, decision)
    with step("核对预检锁", "配置或环境发生变化时重新预检，核实差异后再运行。"):
        verify_prepared_lock(approved, lock)
    with step("准备 Docker 镜像", "检查 docker info、镜像仓库和网络，离线可预装对应镜像。"):
        require_image(host.optimizer)
    return host, lock, execute


def _recorded_platform(lock: dict) -> Path | None:
    recorded = lock.get("source_platform_config")
    return Path(recorded) if recorded else None


@contextmanager
def _run_ledger(output: Path | None, experiment: ExperimentInput, run_id: str, max_trials: int):
    """Open a new run directory and leave a final state and artifact index, even when the run fails."""
    root = ((output or experiment.platform.state_dir / "runs") / run_id).resolve()
    with ExitStack() as stack:
        with step("创建实验目录", "检查目录写权限和剩余空间。指定 --run-id 时请使用新 ID。"):
            ledger = stack.enter_context(Ledger(root, run_id, max_trials, LocalTraceArchive(root)))
            stack.enter_context(progress_log(root / "run.log"))
        progress("run=%s directory=%s", run_id, root)
        try:
            ledger.state("preparing")
            yield ledger
        except (Exception, KeyboardInterrupt) as exc:
            exc.add_note(f"Run details: {root / 'run.log'}")
            try:
                code = "interrupted" if isinstance(exc, KeyboardInterrupt) else getattr(exc, "code", type(exc).__name__)
                progress("run stopped phase=%s error=%s", ledger.phase, code)
                ledger.state("failed", error=code, failed_phase=ledger.phase)
                if not isinstance(exc, KeyboardInterrupt):
                    frames = [{"file": Path(frame.filename).name, "function": frame.name, "line": frame.lineno}
                              for frame in traceback.extract_tb(exc.__traceback__)]
                    ledger.write_report("diagnostic.json", {"error": type(exc).__name__, "step": failure_step(exc),
                                                            "frames": frames})
                ledger.write_artifact_index()
            except Exception as archive_error:
                progress("failure archive incomplete error=%s", type(archive_error).__name__)
                exc.add_note(f"Could not finalize failed run: {type(archive_error).__name__}")
            raise
        progress("archiving")
        try:
            with step("归档实验产物", "核对原始文件和可用空间，按提示重建索引。"):
                ledger.write_artifact_index()
        except (Exception, KeyboardInterrupt) as exc:
            exc.add_note(f"Archive incomplete. Check original files and run rsi reindex {root}")
            progress("archive incomplete error=%s. Check original files and run rsi reindex %s",
                     type(exc).__name__, root)
            raise
        progress("finished state=%s", ledger.phase)


def preflight(config: Path, lock_path: Path | None = None, *, platform_config: Path | None = None) -> dict:
    experiment = read_experiment(config, platform_config=platform_config)
    settings = load_settings(experiment)
    host, lock, _ = _prepare_run(experiment, settings)
    decision = lock["decision"]
    if lock_path is not None:
        if lock_path.resolve() in {experiment.path, experiment.platform.path}:
            raise ValueError("The lock cannot replace an input TOML")
        with step("保存预检锁", "检查 --write-lock 的文件路径和写权限。"):
            write_json(lock_path, lock)
    result = {"state": "compatible", "binding": decision["binding"], "lock_digest": lock["lock_digest"],
              "runtime_lock": decision["runtime_lock"], "profile": decision["algorithm_profile"],
              "operation": decision["operation"], "optimizer_commit": host.optimizer.commit,
              "target_compatibility": host.projection.matches, "worker": host.reflection.identity,
              "git_harness": settings.git.identity, "selection": settings.native_bundle.selection,
              "resources": [{"path": item.path, "label": item.label, "writable": item.writable}
                            for item in settings.native_bundle.projection.resources.values()]}
    if host.optimizer.upstream_version:
        result["optimizer_version"] = host.optimizer.upstream_version
    if "trial_budget" in decision:
        result["trial_budget"] = decision["trial_budget"]
    for field in ("versions", "active_harness_commit"):
        if field in lock["business"]:
            result.setdefault("business", {})[field] = lock["business"][field]
    if "evidence" in lock:
        result["evidence"] = lock["evidence"]
    if isinstance(settings, EvidenceSettings):
        return {**result, "workflow": "evidence"}
    benchmark = {"validation_split": decision["validation_split"],
                 "version": settings.benchmark.version, "grading": settings.benchmark.method,
                 "package_digest": settings.benchmark.package_digest,
                 "adapter": host.optimizer.require_benchmark_adapter().identity,
                 "validation_repeats": settings.validation.repeats, "lock": settings.benchmark.identity}
    if settings.validation.min_correct_delta is not None:
        benchmark["validation_min_correct_delta"] = settings.validation.min_correct_delta
    if settings.validation.trial_score_delta is not None:
        benchmark["validation_trial_score_delta"] = settings.validation.trial_score_delta
    return {**result, "benchmark": benchmark, "trace_events": settings.trace_events,
            "splits": settings.benchmark.search_snapshot().split_counts}


def run_experiment(config: Path | None, output: Path | None, run_id: str, *, lock_path: Path | None = None,
                   platform_config: Path | None = None) -> dict:
    """Search from an experiment TOML, or from a preflight lock that names its TOML."""
    validate_run_id(run_id)
    with step("读取实验锁", "检查 --lock 文件路径、格式和完整性。"):
        approved = load_lock(lock_path) if lock_path is not None else None
    frozen_git = frozen_commit = recorded = None
    if approved is not None:
        config = Path(required_text(approved, "source_config"))
        frozen_git = approved["harness"]["git"]
        frozen_commit = approved["decision"]["author_optimizer"]["commit"]
        recorded = _recorded_platform(approved)
    if config is None:
        raise ValueError("Select an experiment TOML or a prepared lock")
    experiment = read_experiment(config, platform_config=platform_config, recorded_platform=recorded)
    settings = load_settings(experiment, frozen_git=frozen_git, frozen_optimizer_commit=frozen_commit)
    host, lock, execute = _prepare_run(experiment, settings, approved)
    decision = lock["decision"]
    from_evidence = isinstance(settings, EvidenceSettings)
    with _run_ledger(output, experiment, run_id, 0 if from_evidence else settings.max_trials) as ledger:
        root, lock_digest = ledger.root, lock["lock_digest"]
        with step("保存实验配置和版本锁", "检查实验目录权限和可用空间。"):
            ledger.write_record("experiment.toml", experiment.original.encode("utf-8"))
            ledger.write_report(LOCK_FILE, lock)
            ledger.lock_digest = lock_digest
            for snapshot in settings.inputs:
                ledger.write_report(f"evidence/{snapshot.digest}.json", snapshot.document())
        provenance = {"lock_digest": lock_digest, "candidate_storage": "local",
                      "optimizer_registration": host.optimizer.registration["ref"]}
        if from_evidence:
            provenance["workflow"] = "evidence"
        else:
            provenance.update(benchmark_id=decision["benchmark_lock"]["benchmark_id"],
                              benchmark_package_digest=settings.benchmark.package_digest)
        if "evidence" in lock:
            provenance["evidence"] = lock["evidence"]
        with step("创建实验 Git 仓库", "检查 Git 和实验存储目录写权限。"):
            git = settings.git.start_local(root / "harness.git", provenance)
        with step("执行实验", "检查 run.log、state.json 中的阶段和实验产物。"):
            result = asyncio.run(execute(ledger, git))
            if not from_evidence:
                result.update(trials=ledger.max_trials - ledger.remaining(), max_trials=ledger.max_trials)
    return {**result, "optimizer": host.optimizer.registration["ref"], "output": str(root)}


def replay_bundle(config: Path, output: Path | None, run_id: str, bundle_path: Path, *, case_id: str | None = None,
                  git_commit: str | None = None, git_ref: str | None = None,
                  platform_config: Path | None = None) -> dict:
    """Reload an accepted candidate from its run directory in a fresh business request."""
    validate_run_id(run_id)
    bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
    accepted_candidate(bundle)
    run = bundle_path.parent
    lock = load_lock(run / LOCK_FILE)
    verify_bundle_lock(bundle, lock)
    decision = lock["decision"]
    experiment = read_experiment(config, platform_config=platform_config, recorded_platform=_recorded_platform(lock),
                                 archived_inputs=(run / "evidence", lock.get("evidence", [])))
    verify_replay_targets(experiment, lock)
    # Replaying a completed candidate uses its original Git destination even if the registry moved.
    experiment = replace(experiment, git={**experiment.git, "repository": required_text(lock["harness"], "repository")})
    settings = load_settings(experiment, replaying=True, frozen_git=decision["git_harness"],
                             frozen_optimizer_commit=decision["author_optimizer"]["commit"],
                             frozen_selection=lock["targets"], local_root=run / "harness.git")
    if isinstance(settings, EvidenceSettings):
        raise ValueError("An evidence proposal has no Benchmark case to replay")
    with _run_ledger(output, experiment, run_id, settings.max_trials) as ledger:
        ledger.lock_digest = lock["lock_digest"]
        result = asyncio.run(replay(settings, ledger, bundle, case_id, git_commit, git_ref))
        root = ledger.root
    return {**result, "output": str(root)}
