"""Resolve the immutable plan after the caller observes and validates its dependencies."""
from rsi_platform.integrations.benchmarks.contracts import validation_digest_key
from rsi_platform.application.experiments.context import Settings
from rsi_platform.integrations.optimizers.host import AuthorSearch
from rsi_platform.protocols.model import digest


def search_plan(settings: Settings, optimizer: AuthorSearch) -> dict:
    snapshot = settings.benchmark.search_snapshot()
    search_cases, search_hash = snapshot.cases, snapshot.search_digest
    plan = optimizer.plan(search_cases, snapshot.validation_count)
    baseline = settings.baseline_candidate()
    decision = {
        "algorithm_profile": settings.profile.id, "algorithm_backend": settings.author.commit,
        "author_optimizer": optimizer.optimizer.identity,
        "optimizer_registration": optimizer.optimizer.registration,
        "parameters": plan["parameters"],
        "baseline_id": baseline.id, "binding": baseline.record()["binding"], "operation": settings.profile.operation,
        "worker": optimizer.reflection.identity, "benchmark_version": settings.benchmark_version,
        "benchmark_package_digest": settings.benchmark.package_digest, "search_digest": search_hash,
        "trace_events": settings.trace_events,
        "runtime_lock": settings.adapter.lock, "native_baseline_digest": digest(settings.adapter.files),
        "native_selection": settings.adapter.selection, "evidence_stage": settings.adapter.evidence_stage,
        "resources": list(optimizer.projection.slots),
        "target_compatibility": optimizer.projection.matches,
    }
    if snapshot.validation_split == "val":
        decision["validation_split"] = "val"
        decision["validation_repeats"] = settings.validation_repeats
        if settings.validation_min_correct_delta is not None:
            decision["validation_min_correct_delta"] = settings.validation_min_correct_delta
        if settings.validation_trial_score_delta is not None:
            decision["validation_trial_score_delta"] = settings.validation_trial_score_delta
    if (benchmark_lock := getattr(settings.benchmark, "lock", None)) is not None:
        decision["benchmark_lock"] = benchmark_lock
    decision[validation_digest_key(snapshot.validation_split)] = snapshot.validation_digest
    if settings.git is not None:
        decision["git_harness"] = settings.git.identity
    decision["decision_id"] = digest(decision)
    return decision


