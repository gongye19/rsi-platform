"""Run a frozen candidate against a pinned Benchmark case."""
from __future__ import annotations

from rsi_platform.application.experiments.context import Settings
from rsi_platform.application.experiments.ports import TrialLedger
from rsi_platform.application.experiments.trials import grade_row, grade_trial, register, trial
from rsi_platform.application.experiments.lock import VALIDATION_DIGEST_KEY
from rsi_platform.protocols.model import digest


def _frozen_conditions(settings: Settings, decision: dict, validation_digest: str) -> tuple[tuple[str, object, object], ...]:
    """Pair every value frozen in the accepted decision with the value this replay would use."""
    if "business_versions" in decision:
        raise ValueError("Replay requires a new preflight for this obsolete version lock")
    frozen_adapter = decision["author_optimizer"].get("benchmark_adapter")
    return (
        ("evidence identities or digests", decision.get("evidence", []), [item.identity for item in settings.inputs]),
        ("Benchmark identity or digest", decision.get("benchmark_lock"), settings.benchmark.identity),
        ("platform version", decision.get("version_id", decision.get("platform_version")),
         (settings.business_capabilities or {}).get("version_id")),
        ("Benchmark adapter", frozen_adapter,
         settings.optimizer.require_benchmark_adapter().identity if frozen_adapter is not None else None),
        ("validation repeat count", decision.get("validation_repeats", 1), settings.validation.repeats),
        ("validation comparison threshold", decision.get("validation_min_correct_delta"),
         settings.validation.min_correct_delta),
        ("validation trial score threshold", decision.get("validation_trial_score_delta"),
         settings.validation.trial_score_delta),
        ("native baseline", decision.get("native_baseline_digest"), digest(settings.native_bundle.files)),
        ("platform selection", decision.get("native_selection"), settings.native_bundle.selection),
        ("runtime", decision.get("runtime_lock"), settings.native_bundle.runtime_lock),
        ("Benchmark package", decision.get("benchmark_package_digest"), settings.benchmark.package_digest),
        ("Benchmark validation split", decision.get(VALIDATION_DIGEST_KEY), validation_digest),
    )


async def replay(settings: Settings, ledger: TrialLedger, candidate, decision: dict, case_id: str | None) -> dict:
    if candidate.binding != settings.native_bundle.binding or decision["benchmark_version"] != settings.benchmark_version:
        raise ValueError("Bundle binding or benchmark version does not match this experiment configuration")
    cases, validation_digest = settings.benchmark.validation_cases()
    for name, frozen, actual in _frozen_conditions(settings, decision, validation_digest):
        if frozen != actual:
            raise ValueError(f"Replay changed the frozen {name}")
    if any(case.split != decision.get("validation_split", "val") for case in cases):
        raise ValueError("Replay changed the frozen Benchmark validation split")
    settings.native_bundle.verify(candidate)
    chosen = next((case for case in cases if case.id == case_id), None) if case_id else cases[0]
    if chosen is None:
        raise ValueError("Unknown replay case")
    ledger.state("replaying", candidate_id=candidate.id)
    register(settings, ledger, settings.baseline_candidate(), baseline=True)
    register(settings, ledger, candidate)
    # One fresh request shows that the frozen candidate still loads and answers; it is not a re-validation.
    request_id, result, trace_digest = await trial(settings, ledger, candidate, chosen, "replay")
    grade = await grade_trial(settings.benchmark, ledger, chosen, candidate, request_id, result, trace_digest)
    row = grade_row(chosen.id, request_id, trace_digest, grade)
    result = {"state": "reloaded", "run_id": ledger.run_id, "candidate_id": candidate.id, **row}
    ledger.state("reloaded", candidate_id=candidate.id, score=row["score"], request_id=row["request_id"])
    return result
