"""Run original author search and paired validation."""
from __future__ import annotations

import asyncio
from functools import partial
from statistics import mean

from rsi_platform.integrations.benchmarks.contracts import (
    VALIDATION_DIGEST_KEY,
    VALIDATION_REPORT,
    VALIDATION_SPLIT,
)
from rsi_platform.application.experiments.context import Settings, EvidenceSettings
from rsi_platform.application.experiments.trials import (
    ACCEPTANCE_PHASE,
    search_feedback,
    independent_eval,
    stage,
)
from rsi_platform.application.experiments.ports import TrialLedger
from rsi_platform.application.experiments.comparison import compare_validation
from rsi_platform.integrations.optimizers.host import SearchHost, EvidenceAnalysis
from rsi_platform.application.releases.bundles import HARNESS_BUNDLE_FORMAT
from rsi_platform.protocols.model import digest


async def search(settings: Settings, ledger: TrialLedger, host: SearchHost, *, decision: dict,
                 lock_digest: str) -> dict:
    snapshot = settings.benchmark.search_snapshot()
    baseline = settings.baseline_candidate()
    ledger.register(baseline)
    ledger.state("searching", algorithm=settings.optimizer.name, search_digest=snapshot.search_digest,
                 benchmark_version=settings.benchmark_version)
    candidate = await host.evolve(ledger.root / "optimizer", snapshot.cases, snapshot.validation_count,
                                       partial(search_feedback, settings, ledger, baseline=baseline),
                                       partial(ledger.write_report, "optimizer/author-selection.json"))
    return await validate_selection(settings, ledger, candidate, baseline, decision, host.reflection.calls,
                                    lock_digest=lock_digest)


async def validate_selection(settings, ledger, candidate, baseline, decision, proposals, *, lock_digest: str):
    """Accept the frozen candidate on validation runs that the search never saw.

    An optimizer may rank candidates on `val` scores. Reusing those scores here would accept the
    candidate on the same noisy sample that selected it, so both versions are run again.
    """
    validation_hash = decision[VALIDATION_DIGEST_KEY]
    ledger.state("frozen", candidate_id=candidate.id, baseline_id=baseline.id)
    if candidate.id == baseline.id:
        ledger.state("no_upgrade", candidate_id=candidate.id, reason="algorithm selected the baseline", proposals=proposals)
        return {"state": "no_upgrade", "run_id": ledger.run_id, "candidate_id": candidate.id}
    ledger.state("validating", candidate_id=candidate.id, **{VALIDATION_DIGEST_KEY: validation_hash})
    validation, actual_digest = settings.benchmark.validation_cases()
    if actual_digest != validation_hash:
        raise ValueError("The Benchmark validation split changed after the candidate was frozen")
    old = await independent_eval(settings, ledger, baseline, validation, ACCEPTANCE_PHASE)
    new = await independent_eval(settings, ledger, candidate, validation, ACCEPTANCE_PHASE)
    old_mean, new_mean = mean(row["score"] for row in old), mean(row["score"] for row in new)
    comparison = {}
    minimum = decision.get("validation_min_correct_delta")
    trial_delta = decision.get("validation_trial_score_delta")
    if minimum is not None or trial_delta is not None:
        comparison = compare_validation(old, new, repeats=settings.validation_repeats, minimum_correct_delta=minimum,
                                        trial_score_delta=trial_delta)
        accepted = comparison["accepted"]
    else:
        accepted = new_mean > old_mean and all(after["score"] >= before["score"]
                                               for before, after in zip(old, new, strict=True))
    state = "accepted" if accepted else "no_upgrade"
    report = {"state": state, "run_id": ledger.run_id, "algorithm": settings.optimizer.name, "proposals": proposals,
              "baseline_id": baseline.id, "candidate_id": candidate.id, "benchmark_version": settings.benchmark_version,
              "search_digest": decision["search_digest"], VALIDATION_DIGEST_KEY: validation_hash,
              "baseline_mean": old_mean, "candidate_mean": new_mean, "baseline": old, "candidate": new,
              "validation_split": VALIDATION_SPLIT, "validation_repeats": settings.validation_repeats,
              "validation_runs": "independent", "lock_digest": lock_digest}
    if comparison:
        report["validation_comparison"] = comparison
    if "benchmark_lock" in decision:
        report["benchmark_lock"] = decision["benchmark_lock"]
    if adapter := decision.get("author_optimizer", {}).get("benchmark_adapter"):
        report["benchmark_adapter"] = adapter
    ledger.write_report(VALIDATION_REPORT, report)
    origin = {}
    if accepted:
        changed_slots = [name for name, signature in candidate.native["resource_digests"].items()
                         if signature != baseline.native["resource_digests"][name]]
        delivery = await stage(settings, ledger, candidate)
        origin["git_candidate"] = delivery.reference(candidate.id)
        bundle = {"format": HARNESS_BUNDLE_FORMAT, "candidate": candidate.record(), "compatibility": decision,
                  "changed_slots": changed_slots, "report_digest": digest(report),
                  "validation": {"state": state, "benchmark_version": settings.benchmark_version,
                                 "baseline_mean": old_mean, "candidate_mean": new_mean},
                  "lock_digest": lock_digest, **origin}
        ledger.write_report("harness-bundle.json", {**bundle, "bundle_digest": digest(bundle)})
    ledger.state(state, candidate_id=candidate.id, baseline_mean=old_mean, candidate_mean=new_mean)
    return {"state": state, "run_id": ledger.run_id, "candidate_id": candidate.id,
            "baseline_mean": old_mean, "candidate_mean": new_mean, **origin}



async def propose_from_evidence(settings: EvidenceSettings, ledger: TrialLedger, host: EvidenceAnalysis, *,
                                decision: dict, lock_digest: str) -> dict:
    baseline = settings.native_bundle.baseline_candidate()
    ledger.register(baseline)
    ledger.state("analyzing", algorithm=settings.optimizer.name, evidence=decision["evidence"])
    candidate = await host.propose(ledger.root / "optimizer")
    ledger.register(candidate)
    result = {"state": "proposed" if candidate.id != baseline.id else "no_change",
              "run_id": ledger.run_id, "candidate_id": candidate.id}
    if candidate.id != baseline.id:
        delivery = await asyncio.to_thread(settings.git.stage, candidate, ledger.run_id, settings.optimizer.name,
                                           settings.optimizer.id, algorithm_source=settings.optimizer.commit)
        reference = delivery.reference(candidate.id)
        ledger.candidate_commit(candidate.id, reference)
        result["git_candidate"] = reference
        ledger.write_report("harness-proposal.json", {
            "format": "rsi.harness-proposal.v1", "lock_digest": lock_digest,
            "baseline_id": baseline.id, "candidate": candidate.record(), "evidence": decision["evidence"], **result,
        })
    ledger.state(result["state"], candidate_id=candidate.id, baseline_id=baseline.id)
    return result
