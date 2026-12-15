"""Run original author search and paired validation."""
from __future__ import annotations

from functools import partial
from statistics import mean

from rsi_platform.integrations.benchmarks.contracts import (
    validation_digest_key,
    validation_report_name,
)
from rsi_platform.application.experiments.context import Settings
from rsi_platform.application.experiments.trials import (
    author_feedback,
    independent_eval,
    stage,
)
from rsi_platform.application.experiments.ports import TrialLedger
from rsi_platform.application.experiments.validation import compare_validation
from rsi_platform.integrations.harnesses.bundle import NativeBundle
from rsi_platform.integrations.optimizers.host import AuthorSearch
from rsi_platform.application.releases.bundles import (
    HARNESS_BUNDLE_FORMAT,
    LOCAL_HARNESS_BUNDLE_FORMAT,
)
from rsi_platform.protocols.model import digest


from rsi_platform.application.experiments.resolve import search_plan


async def search(settings: Settings, ledger: TrialLedger, optimizer: AuthorSearch, *, decision: dict | None = None,
                 lock_digest: str | None = None) -> dict:
    snapshot = settings.benchmark.search_snapshot()
    baseline = settings.baseline_candidate()
    ledger.register(baseline)
    if decision is None:
        decision = search_plan(settings, optimizer)
        ledger.write_report("compatibility.json", decision)
    search_hash = snapshot.search_digest
    ledger.state("searching", algorithm=settings.algorithm, search_digest=search_hash,
                 benchmark_version=settings.benchmark_version)
    optimizer_output = "optimizer" if lock_digest else "algorithm"
    candidate = await optimizer.evolve(ledger.root / optimizer_output, snapshot.cases, snapshot.validation_count,
                                       partial(author_feedback, settings, ledger, baseline=baseline),
                                       partial(ledger.write_report, f"{optimizer_output}/author-selection.json"))
    return await validate_selection(settings, ledger, candidate, baseline, None, decision, optimizer.reflection.calls,
                                    lock_digest=lock_digest)


async def validate_selection(settings, ledger, candidate, baseline, validation, decision, proposals, *, lock_digest=None):
    split = decision.get("validation_split", "sealed")
    digest_key = validation_digest_key(split)
    validation_hash = decision[digest_key]
    reuse = split == "val"
    ledger.state("frozen", candidate_id=candidate.id, baseline_id=baseline.id)
    same_version = candidate.id == baseline.id
    if same_version and not reuse and settings.benchmark.method != "http":
        ledger.state("no_upgrade", candidate_id=candidate.id, reason="algorithm selected the baseline", proposals=proposals)
        return {"state": "no_upgrade", "run_id": ledger.run_id, "candidate_id": candidate.id}
    ledger.state("validating", candidate_id=candidate.id, **{digest_key: validation_hash})
    if validation is None:
        validation, actual_digest = settings.benchmark.validation_cases()
        if actual_digest != validation_hash:
            raise ValueError("The Benchmark validation split changed after the candidate was frozen")
    old = await independent_eval(settings, ledger, baseline, validation, split, reuse_validation=reuse)
    new = old if same_version else await independent_eval(settings, ledger, candidate, validation, split, reuse_validation=reuse)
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
    report = {"state": state, "run_id": ledger.run_id, "algorithm": settings.algorithm, "proposals": proposals,
              "baseline_id": baseline.id, "candidate_id": candidate.id, "benchmark_version": settings.benchmark_version,
              "search_digest": decision["search_digest"], digest_key: validation_hash, "baseline_mean": old_mean,
              "candidate_mean": new_mean, "baseline": old, "candidate": new}
    if reuse:
        report["validation_split"] = split
        report["validation_repeats"] = settings.validation_repeats
    if comparison:
        report["validation_comparison"] = comparison
    if "benchmark_lock" in decision:
        report["benchmark_lock"] = decision["benchmark_lock"]
    if adapter := decision.get("author_optimizer", {}).get("benchmark_adapter"):
        report["benchmark_adapter"] = adapter
    if lock_digest is not None:
        report["lock_digest"] = lock_digest
    ledger.write_report(validation_report_name(split), report)
    origin = {}
    if accepted:
        changed_slots = [candidate.binding.slot]
        if isinstance(settings.adapter, NativeBundle):
            changed_slots = [name for name, signature in candidate.native["resource_digests"].items()
                             if signature != baseline.native["resource_digests"][name]]
        bundle = {"format": LOCAL_HARNESS_BUNDLE_FORMAT if lock_digest else HARNESS_BUNDLE_FORMAT,
                  "candidate": candidate.record(), "compatibility": decision,
                  "changed_slots": changed_slots, "report_digest": digest(report),
                  "validation": {"state": state, "benchmark_version": settings.benchmark_version,
                                 "baseline_mean": old_mean, "candidate_mean": new_mean}}
        if lock_digest is not None:
            bundle["lock_digest"] = lock_digest
        if settings.git is not None:
            delivery = await stage(settings, ledger, candidate)
            origin["git_candidate"] = delivery.reference(candidate.id)
            bundle.update(origin)
        ledger.write_report("harness-bundle.json", {**bundle, "bundle_digest": digest(bundle)})
    ledger.state(state, candidate_id=candidate.id, baseline_mean=old_mean, candidate_mean=new_mean)
    return {"state": state, "run_id": ledger.run_id, "candidate_id": candidate.id,
            "baseline_mean": old_mean, "candidate_mean": new_mean, **origin}
