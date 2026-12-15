"""Run a frozen candidate against a pinned Benchmark case."""
from __future__ import annotations

import asyncio

from rsi_platform.integrations.benchmarks.contracts import validation_digest_key
from rsi_platform.application.experiments.context import Settings
from rsi_platform.application.experiments.ports import TrialLedger
from rsi_platform.application.experiments.trials import independent_eval
from rsi_platform.integrations.harnesses.bundle import BUNDLE_PROTOCOL, NativeBundle
from rsi_platform.protocols.model import digest
from rsi_platform.application.releases.bundles import accepted_candidate
from rsi_platform.integrations.harnesses.git_manifest import GitDelivery


async def replay(settings: Settings, ledger: TrialLedger, bundle: dict, case_id: str | None,
                 git_commit: str | None = None, git_ref: str | None = None) -> dict:
    candidate = accepted_candidate(bundle)
    if candidate.binding != settings.adapter.binding or bundle["validation"]["benchmark_version"] != settings.benchmark_version:
        raise ValueError("Bundle binding or benchmark version does not match this experiment configuration")
    decision = bundle.get("compatibility")
    expected_benchmark = decision.get("benchmark_lock") if isinstance(decision, dict) else None
    if expected_benchmark != getattr(settings.benchmark, "lock", None):
        raise ValueError("Replay changed the frozen Benchmark identity or digest")
    author = decision.get("author_optimizer") if isinstance(decision, dict) else None
    expected_adapter = author.get("benchmark_adapter") if isinstance(author, dict) else None
    if expected_adapter is not None and (settings.author is None or settings.author.benchmark_adapter.identity != expected_adapter):
        raise ValueError("Replay changed the frozen Benchmark adapter")
    if isinstance(decision, dict) and decision.get("validation_repeats", 1) != settings.validation_repeats:
        raise ValueError("Replay changed the frozen validation repeat count")
    if isinstance(decision, dict) and decision.get("validation_min_correct_delta") != settings.validation_min_correct_delta:
        raise ValueError("Replay changed the frozen validation comparison threshold")
    if isinstance(decision, dict) and decision.get("validation_trial_score_delta") != settings.validation_trial_score_delta:
        raise ValueError("Replay changed the frozen validation trial score threshold")
    if settings.git is not None:
        delivery = await asyncio.to_thread(settings.git.replay_delivery, bundle, candidate, git_ref or git_commit)
    elif git_ref is not None:
        raise ValueError("--git-ref requires a Git-backed experiment")
    else:
        delivery = GitDelivery(git_commit, bundle["bundle_digest"]) if git_commit is not None else None
    if isinstance(settings.adapter, NativeBundle):
        if candidate.binding.protocol == BUNDLE_PROTOCOL and (
                bundle["compatibility"].get("native_baseline_digest") != digest(settings.adapter.files)
                or bundle["compatibility"].get("native_selection") != settings.adapter.selection):
            raise ValueError("Replay changed the native baseline or the platform selection")
        settings.adapter.verify(candidate)
    else:
        settings.adapter.text(candidate)
    cases, validation_hash = settings.benchmark.validation_cases()
    split = settings.benchmark.validation_split
    digest_key = validation_digest_key(split)
    lock = getattr(settings.adapter, "lock", None)
    if lock is not None and (not isinstance(decision, dict)
            or decision.get("runtime_lock") != lock
            or decision.get("benchmark_package_digest") != settings.benchmark.package_digest
            or decision.get("validation_split", "sealed") != split
            or decision.get(digest_key) != validation_hash):
        raise ValueError("Replay changed the frozen runtime or benchmark validation")
    chosen = next((case for case in cases if case.id == case_id), None) if case_id else cases[0]
    if chosen is None:
        raise ValueError("Unknown replay case")
    ledger.state("replaying", candidate_id=candidate.id)
    ledger.register(candidate)
    row, = await independent_eval(settings, ledger, candidate, (chosen,), "replay", delivery)
    origin = {key: value for key, value in delivery.reference(candidate.id).items() if key != "candidate_id"} if delivery else {}
    result = {"state": "reloaded", "run_id": ledger.run_id, "candidate_id": candidate.id, **row, **origin}
    ledger.state("reloaded", candidate_id=candidate.id, score=row["score"], request_id=row["request_id"], **origin)
    return result
