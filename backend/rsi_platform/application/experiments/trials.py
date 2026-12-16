"""Coordinate a business trial, its archived trace, and Benchmark scoring."""
from __future__ import annotations

import asyncio
from statistics import mean

from rsi_platform.integrations.benchmarks.contracts import Case, Grade
from rsi_platform.application.experiments.context import Settings
from rsi_platform.application.experiments.ports import TrialLedger
from rsi_platform.application.experiments.comparison import compare_case
from rsi_platform.integrations.harnesses.git_manifest import GitDelivery
from rsi_platform.protocols.model import (
    BusinessResult,
    canonical,
    BusinessRunFailed,
    Candidate,
    ExperimentError,
    InfrastructureError,
)
from rsi_platform.protocols.validation import check_fields, require


# Trials recorded under this phase are kept apart from the `val` scores an optimizer saw during search.
ACCEPTANCE_PHASE = "acceptance"


def _verify_trial_versions(settings: Settings, terminal: dict) -> None:
    versions = (settings.business_capabilities or {}).get("business_versions")
    if versions is not None:
        receipt = terminal.get("receipt")
        require(isinstance(receipt, dict), "Missing receipt for the locked business versions")
        check_fields(receipt, {"business_versions": versions})


async def trial(settings: Settings, ledger: TrialLedger, candidate: Candidate, case: Case, phase: str,
                delivery: GitDelivery | None = None):
    key = ledger.reserve(candidate, phase, case.id, case.public)
    try:
        if delivery is None:
            delivery = await stage(settings, ledger, candidate, settings.benchmark_version)
        upload = await asyncio.to_thread(settings.git.execution_upload, delivery, candidate)
        result = await asyncio.to_thread(settings.service.run_bundle, candidate, case.public, key, delivery, upload)
        trace_digest = ledger.collect(key, result)
        _verify_trial_versions(settings, result.raw_trace)
        return key, result, trace_digest
    except BusinessRunFailed as exc:
        ledger.archive(key, exc.result, exc.attachments)
        ledger.fail(key, exc.code)
        raise
    except asyncio.CancelledError:
        ledger.fail(key, "cancelled")
        raise
    except Exception as exc:
        ledger.fail(key, exc.code if isinstance(exc, ExperimentError) else "internal_error")
        raise


async def independent_eval(settings: Settings, ledger: TrialLedger, candidate: Candidate, cases: tuple[Case, ...], phase: str,
                           delivery: GitDelivery | None = None):
    """Run every case afresh. Search-phase scores are never reused here."""
    async def evaluate(case):
        return await validation_score(settings, ledger, candidate, case, phase, delivery, reuse=False)

    return await ordered_trials(settings, cases, evaluate)


async def validation_score(settings, ledger, candidate, case, phase, delivery=None, *, reuse):
    """Score one validation case `validation_repeats` times. `reuse` counts the search-phase runs already graded."""
    repeats = settings.validation_repeats
    rows = []
    if reuse:
        rows = [{**row, "reused": True}
                for row in ledger.validation_results(candidate, case.id, case.public, repeats)]
    for _ in range(len(rows), repeats):
        request_id, result, trace = await trial(settings, ledger, candidate, case, phase, delivery)
        grade = await grade_trial(settings.benchmark, ledger, case, candidate, request_id, result, trace)
        rows.append(grade_row(case.id, request_id, trace, grade))
    if repeats == 1:
        return rows[0]
    return {"case_id": case.id, "score": mean(row["score"] for row in rows),
            "reason": f"Mean of {repeats} validation runs", "request_id": rows[0]["request_id"],
            "trace_digest": rows[0]["trace_digest"], "repetitions": rows}


async def stage(settings, ledger: TrialLedger, candidate: Candidate, benchmark_version: str | None = None) -> GitDelivery:
    """Commit a candidate to the run's Git branch and record the commit in the ledger."""
    delivery = await asyncio.to_thread(settings.git.stage, candidate, ledger.run_id, settings.optimizer.name,
                                       settings.optimizer.id, benchmark_version,
                                       algorithm_source=settings.optimizer.commit)
    ledger.candidate_commit(candidate.id, delivery.reference(candidate.id))
    return delivery


async def grade_trial(benchmark, ledger, case, candidate, request_id, result, trace_digest) -> Grade:
    def record(kind, body):
        ledger.write_report(f"grades/{request_id}/{kind}.json", body)

    try:
        grade = await asyncio.to_thread(benchmark.grade, case, result, trace_digest, request_id=request_id,
                                        candidate_id=candidate.id, record=record)
    except (InfrastructureError, KeyError, ValueError, TypeError) as exc:
        ledger.fail(request_id, getattr(exc, "code", "grading_failed"))
        raise
    if case.split == "val":
        record("feedback", grade_row(case.id, request_id, trace_digest, grade))
    ledger.grade(request_id, grade.score)
    return grade


def grade_row(case_id: str, request_id: str, trace_digest: str, grade: Grade) -> dict:
    row = {"case_id": case_id, "score": grade.score, "reason": grade.reason,
           "request_id": request_id, "trace_digest": trace_digest}
    if grade.grade_id is not None:
        row.update(grade_id=grade.grade_id, evaluation_id=grade.evaluation_id, metrics=grade.metrics)
    return row


async def ordered_trials(settings, cases, evaluate):
    if settings.max_parallel_trials == 1:
        return [await evaluate(case) for case in cases]
    slots = asyncio.Semaphore(settings.max_parallel_trials)

    async def execute(case):
        async with slots:
            return await evaluate(case)

    rows = await asyncio.gather(*(execute(case) for case in cases), return_exceptions=True)
    for row in rows:
        if isinstance(row, BaseException):
            raise row
    return rows


async def search_feedback(settings: Settings, ledger: TrialLedger, candidate: Candidate, cases: list[Case], *,
                          capture_traces: bool, baseline: Candidate | None = None) -> list[dict]:
    """Run a batch selected by the optimizer and expose only its allowed feedback."""
    ledger.register(candidate)
    benchmark_adapter = settings.optimizer.benchmark_adapter
    component_feedback = settings.optimizer.component_trace() if capture_traces else None
    include_usage = settings.optimizer.target_token_usage
    validation_reserve = (2 * settings.benchmark.search_snapshot().validation_count * settings.validation_repeats
                          if include_usage else 0)

    async def evaluate(case: Case) -> dict:
        failed = False
        if case.split == "val" and settings.validation_repeats > 1:
            row = await validation_score(settings, ledger, candidate, case, "val", reuse=True)
            score = row["score"]
            minimum = settings.validation_min_correct_delta
            trial_delta = settings.validation_trial_score_delta
            if minimum is not None or trial_delta is not None:
                if baseline is None:
                    raise ValueError("Thresholded validation requires the frozen baseline candidate")
                # An optimizer may score a candidate on a case before it scored the baseline there,
                # so the baseline's runs are filled in on demand and then reused.
                prior = row if baseline.id == candidate.id else await validation_score(
                    settings, ledger, baseline, case, "val", reuse=True)
                outcome = compare_case(prior["repetitions"], row["repetitions"], repeats=settings.validation_repeats,
                                       minimum_correct_delta=minimum, trial_score_delta=trial_delta)
                # Keep GEPA's validation grades on the existing zero-to-one scale.
                score = (outcome["score"] + 1) / 2
            grade, result, trace_digest = Grade(score, row["reason"]), None, None
        else:
            try:
                request_id, result, trace_digest = await trial(settings, ledger, candidate, case, case.split)
                if include_usage and result.usage.get("total_tokens") is None and ledger.remaining() > validation_reserve:
                    # Preserve the incomplete attempt and obtain a new measurement instead of
                    # letting one rate-limited model request invalidate the whole search baseline.
                    # The optimizer's own budget does not count this extra trial, so it is only spent
                    # while the trials reserved for final validation stay untouched.
                    ledger.fail(request_id, "agent_usage_unavailable")
                    request_id, result, trace_digest = await trial(settings, ledger, candidate, case, case.split)
            except BusinessRunFailed as error:
                if not settings.optimizer.score_agent_failures or error.result["error"]["code"] not in {
                    "agent_error", "agent_timeout", "tool_error", "tool_timeout",
                }:
                    raise
                _verify_trial_versions(settings, error.result)
                failed = True
                raw = error.result
                result = BusinessResult("", {}, raw.get("usage") or {}, raw)
                trace_digest = None
                grade = Grade(0, str(error))
            else:
                grade = await grade_trial(settings.benchmark, ledger, case, candidate, request_id, result, trace_digest)
        row = benchmark_adapter.feedback(case, result, grade, trace_digest, capture_traces=capture_traces,
                               trace_events=settings.trace_events, grading_method=settings.benchmark.method,
                               component_feedback=component_feedback)
        if include_usage and result is not None:
            public = canonical(row["input"])
            if len(public) > 16_000:
                row["input"] = {"truncated": public[:16_000].decode("utf-8", errors="ignore")}
            row["reason"] = row["reason"][:4_000]
            row.update(total_tokens=result.usage.get("total_tokens") if isinstance(result.usage, dict) else None,
                       failed=failed)
        return row

    return await ordered_trials(settings, cases, evaluate)
