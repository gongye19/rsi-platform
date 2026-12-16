"""Freeze the inputs the selected workflow has been authorized to use."""
from dataclasses import asdict

from rsi_platform.application.experiments.context import Settings, EvidenceSettings
from rsi_platform.application.experiments.lock import VALIDATION_DIGEST_KEY
from rsi_platform.integrations.optimizers.host import SearchHost, EvidenceAnalysis
from rsi_platform.protocols.model import digest


def _binding_decision(settings, host, baseline, parameters) -> dict:
    return {
        "algorithm_profile": settings.optimizer.id, "algorithm_backend": settings.optimizer.commit,
        "author_optimizer": host.optimizer.identity,
        "optimizer_registration": host.optimizer.registration,
        "parameters": parameters, "baseline_id": baseline.id, "binding": baseline.record()["binding"],
        "operation": settings.optimizer.operation, "worker": host.reflection.identity,
        "runtime_lock": settings.native_bundle.runtime_lock, "native_baseline_digest": digest(settings.native_bundle.files),
        "native_selection": settings.native_bundle.selection, "evidence_stage": settings.native_bundle.evidence_stage,
        "resources": list(host.projection.slots), "target_compatibility": host.projection.matches,
    }


def search_plan(settings: Settings, host: SearchHost) -> tuple[dict, dict]:
    snapshot = settings.benchmark.search_snapshot()
    plan = host.plan(snapshot.cases, snapshot.acceptance_count)
    decision = _binding_decision(settings, host, settings.baseline_candidate(), plan["parameters"])
    decision["trial_budget"] = asdict(host.trial_budget(plan, snapshot.acceptance_count))
    decision.update(benchmark_version=settings.benchmark_version, benchmark_package_digest=settings.benchmark.package_digest,
                    search_digest=snapshot.search_digest, trace_events=settings.trace_events)
    if (business_versions := (settings.business_capabilities or {}).get("business_versions")) is not None:
        decision["business_versions"] = business_versions
    decision["validation_split"] = snapshot.acceptance_split
    decision["validation_repeats"] = settings.validation.repeats
    if settings.validation.min_correct_delta is not None:
        decision["validation_min_correct_delta"] = settings.validation.min_correct_delta
    if settings.validation.trial_score_delta is not None:
        decision["validation_trial_score_delta"] = settings.validation.trial_score_delta
    decision["benchmark_lock"] = settings.benchmark.identity
    decision[VALIDATION_DIGEST_KEY] = snapshot.validation_digest
    decision["git_harness"] = settings.git.identity
    if settings.inputs:
        decision["evidence"] = [snapshot.identity for snapshot in settings.inputs]
    decision["decision_id"] = digest(decision)
    return decision, host.startup(plan)


def proposal_plan(settings: EvidenceSettings, host: EvidenceAnalysis) -> tuple[dict, dict]:
    plan = host.plan()
    decision = _binding_decision(settings, host, settings.native_bundle.baseline_candidate(), plan["parameters"])
    decision.update(workflow="evidence", evidence=[snapshot.identity for snapshot in settings.inputs],
                    git_harness=settings.git.identity)
    decision["decision_id"] = digest(decision)
    return decision, host.startup(plan)
