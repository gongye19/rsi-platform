"""Run an optimizer search with paired validation, or a proposal from archived inputs."""
from __future__ import annotations

from functools import partial

from rsi_platform.application.experiments.lock import VALIDATION_DIGEST_KEY, VALIDATION_REPORT
from rsi_platform.application.experiments.context import Settings, EvidenceSettings
from rsi_platform.application.experiments.trials import (
    ACCEPTANCE_PHASE,
    search_feedback,
    independent_eval,
    stage,
)
from rsi_platform.application.experiments.ports import TrialLedger
from rsi_platform.application.experiments.comparison import assess_validation
from rsi_platform.integrations.optimizers.host import SearchHost, EvidenceAnalysis
from rsi_platform.application.releases.bundles import HARNESS_BUNDLE_FORMAT
from rsi_platform.protocols.budget import TrialBudget
from rsi_platform.protocols.model import Candidate, digest


async def search(settings: Settings, ledger: TrialLedger, host: SearchHost, *, decision: dict, start: dict,
                 lock_digest: str) -> dict:
    snapshot = settings.benchmark.search_snapshot()
    budget = TrialBudget(**decision["trial_budget"])
    ledger.allocate(budget)
    baseline = settings.baseline_candidate()
    ledger.register(baseline)
    ledger.state("searching", algorithm=settings.optimizer.name, search_digest=snapshot.search_digest,
                 benchmark_version=settings.benchmark_version)
    selection = {}
    candidate = await host.evolve(ledger.root / "optimizer", snapshot.cases,
                                  partial(search_feedback, settings, ledger, baseline=baseline), selection.update,
                                  start=start, search_limit=budget.search)
    ledger.write_report("optimizer/author-selection.json", selection)
    return await validate_selection(settings, ledger, candidate, baseline, decision, host.reflection.calls,
                                    lock_digest=lock_digest, evaluated_candidates=selection["evaluated_candidates"])


async def validate_selection(settings: Settings, ledger: TrialLedger, candidate: Candidate, baseline: Candidate,
                             decision: dict, reflection_calls: int, *, lock_digest: str,
                             evaluated_candidates: int | None = None) -> dict:
    """Accept the frozen candidate on validation runs that the search never saw.

    An optimizer may rank candidates on `val` scores. Reusing those scores here would accept the
    candidate on the same noisy sample that selected it, so both versions are run again.
    """
    validation_digest = decision[VALIDATION_DIGEST_KEY]
    ledger.state("frozen", candidate_id=candidate.id, baseline_id=baseline.id)
    if candidate.id == baseline.id:
        ledger.state("no_upgrade", candidate_id=candidate.id, reason="algorithm selected the baseline",
                     reflection_calls=reflection_calls, evaluated_candidates=evaluated_candidates)
        return {"state": "no_upgrade", "run_id": ledger.run_id, "candidate_id": candidate.id}
    ledger.state("validating", candidate_id=candidate.id, **{VALIDATION_DIGEST_KEY: validation_digest})
    validation, actual_digest = settings.benchmark.validation_cases()
    validation_split = decision["validation_split"]
    if actual_digest != validation_digest or any(case.split != validation_split for case in validation):
        raise ValueError("The Benchmark validation split changed after the candidate was frozen")
    baseline_rows = await independent_eval(settings, ledger, baseline, validation, ACCEPTANCE_PHASE)
    candidate_rows = await independent_eval(settings, ledger, candidate, validation, ACCEPTANCE_PHASE)
    assessment = assess_validation(baseline_rows, candidate_rows, settings.validation)
    baseline_mean = assessment["baseline_mean"]
    candidate_mean = assessment["candidate_mean"]
    state = assessment["state"]
    report = {**assessment, "run_id": ledger.run_id, "algorithm": settings.optimizer.name,
              "reflection_calls": reflection_calls, "baseline_id": baseline.id, "candidate_id": candidate.id,
              "benchmark_version": settings.benchmark_version, "search_digest": decision["search_digest"],
              VALIDATION_DIGEST_KEY: validation_digest, "baseline": baseline_rows, "candidate": candidate_rows,
              "validation_split": validation_split, "validation_repeats": settings.validation.repeats,
              "validation_runs": "independent",
              "validation_visible_to_search": validation_split in settings.optimizer.evaluation_splits,
              "lock_digest": lock_digest}
    if evaluated_candidates is not None:
        report["evaluated_candidates"] = evaluated_candidates
    report["benchmark_lock"] = decision["benchmark_lock"]
    report["benchmark_adapter"] = decision["author_optimizer"]["benchmark_adapter"]
    ledger.write_report(VALIDATION_REPORT, report)
    origin = {}
    if state == "accepted":
        changed_slots = [name for name, signature in candidate.native["resource_digests"].items()
                         if signature != baseline.native["resource_digests"][name]]
        delivery = await stage(settings, ledger, candidate, settings.benchmark_version)
        origin["git_candidate"] = delivery.reference(candidate.id)
        bundle = {"format": HARNESS_BUNDLE_FORMAT, "candidate": candidate.record(), "compatibility": decision,
                  "changed_slots": changed_slots, "report_digest": digest(report),
                  "validation": {"state": state, "benchmark_version": settings.benchmark_version,
                                 "baseline_mean": baseline_mean, "candidate_mean": candidate_mean},
                  "lock_digest": lock_digest, **origin}
        ledger.write_report("harness-bundle.json", {**bundle, "bundle_digest": digest(bundle)})
    ledger.state(state, candidate_id=candidate.id, baseline_mean=baseline_mean, candidate_mean=candidate_mean)
    return {"state": state, "run_id": ledger.run_id, "candidate_id": candidate.id,
            "validation_split": validation_split, "validation_cases": len(baseline_rows),
            "regressed_cases": len(assessment["regressed_case_ids"]),
            "baseline_mean": baseline_mean, "candidate_mean": candidate_mean, **origin}


async def propose_from_evidence(settings: EvidenceSettings, ledger: TrialLedger, host: EvidenceAnalysis, *,
                                decision: dict, lock_digest: str, start: dict) -> dict:
    baseline = settings.native_bundle.baseline_candidate()
    ledger.register(baseline)
    ledger.state("analyzing", algorithm=settings.optimizer.name, evidence=decision["evidence"])
    candidate = await host.propose(ledger.root / "optimizer", start)
    ledger.register(candidate)
    result = {"state": "proposed" if candidate.id != baseline.id else "no_change",
              "run_id": ledger.run_id, "candidate_id": candidate.id}
    if candidate.id != baseline.id:
        reference = (await stage(settings, ledger, candidate)).reference(candidate.id)
        result["git_candidate"] = reference
        ledger.write_report("harness-proposal.json", {
            "format": "rsi.harness-proposal.v1", "lock_digest": lock_digest,
            "baseline_id": baseline.id, "candidate": candidate.record(), "evidence": decision["evidence"], **result,
        })
    ledger.state(result["state"], candidate_id=candidate.id, baseline_id=baseline.id)
    return result
