"""Coordinate a business trial, evidence storage, and Benchmark scoring."""
from __future__ import annotations

import asyncio
from statistics import mean

from rsi_platform.integrations.benchmarks.contracts import Case, Grade
from rsi_platform.application.experiments.context import Settings
from rsi_platform.application.experiments.ports import (
    BundleRunner,
    GitRefRunner,
    TrialLedger,
)
from rsi_platform.application.experiments.validation import compare_case
from rsi_platform.integrations.harnesses.git_manifest import GitDelivery
from rsi_platform.protocols.model import (
    BusinessRunFailed,
    Candidate,
    ExperimentError,
    InfrastructureError,
)


async def trial(settings: Settings, ledger: TrialLedger, candidate: Candidate, case: Case, phase: str,
                delivery: GitDelivery | None = None):
    key = ledger.reserve(candidate, phase, case.id, case.public)
    try:
        if delivery is None and settings.git is not None:
            delivery = await stage(settings, ledger, candidate)
        if delivery is None:
            result = await asyncio.to_thread(settings.service.run, candidate, case.public, key, phase)
        elif settings.git is not None and settings.git.transport == "bundle":
            if not isinstance(settings.service, BundleRunner):
                raise ValueError("This business adapter does not implement Git harness uploads")
            upload = await asyncio.to_thread(settings.git.execution_upload, delivery, candidate)
            result = await asyncio.to_thread(settings.service.run_bundle, candidate, case.public, key, delivery, upload)
        else:
            if not isinstance(settings.service, GitRefRunner):
                raise ValueError("This business adapter does not implement Git-ref replay")
            result = await asyncio.to_thread(settings.service.run_git, candidate, case.public, key, delivery)
        return key, result, ledger.collect(key, result)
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
                           delivery: GitDelivery | None = None, *, reuse_validation: bool = False):
    async def evaluate(case):
        return await validation_score(settings, ledger, candidate, case, phase, delivery, reuse=reuse_validation)

    return await ordered_trials(settings, cases, evaluate)


async def validation_score(settings, ledger, candidate, case, phase, delivery=None, *, reuse):
    repeats = settings.validation_repeats if case.split == "val" else 1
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


async def stage(settings: Settings, ledger: TrialLedger, candidate: Candidate) -> GitDelivery:
    delivery = await asyncio.to_thread(settings.git.stage, candidate, ledger.run_id, settings.algorithm,
                                       settings.profile.id, settings.benchmark_version,
                                       algorithm_source=settings.author.commit)
    if settings.git.local is not None:
        ledger.candidate_commit(candidate.id, delivery.reference(candidate.id))
    return delivery


async def grade_trial(suite, ledger, case, candidate, request_id, result, trace_digest) -> Grade:
    def record(kind, body):
        ledger.write_report(f"grades/{request_id}/{kind}.json", body)

    try:
        grade = await asyncio.to_thread(suite.grade, case, result, trace_digest, request_id=request_id,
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


async def author_feedback(settings: Settings, ledger: TrialLedger, candidate: Candidate, cases: list[Case], *,
                          capture_traces: bool, baseline: Candidate | None = None) -> list[dict]:
    """Run a batch selected by the optimizer and expose only its allowed feedback."""
    ledger.register(candidate)
    adapter = settings.author.benchmark_adapter
    component_feedback = settings.author.component_trace() if capture_traces else None

    async def evaluate(case: Case) -> dict:
        if case.split == "val" and settings.validation_repeats > 1:
            row = await validation_score(settings, ledger, candidate, case, "val", reuse=True)
            score = row["score"]
            minimum = settings.validation_min_correct_delta
            trial_delta = settings.validation_trial_score_delta
            if minimum is not None or trial_delta is not None:
                if baseline is None:
                    raise ValueError("Binary validation requires the frozen baseline candidate")
                prior = (row["repetitions"] if baseline.id == candidate.id else
                         ledger.validation_results(baseline, case.id, case.public, settings.validation_repeats))
                outcome = compare_case(prior, row["repetitions"], repeats=settings.validation_repeats,
                                       minimum_correct_delta=minimum, trial_score_delta=trial_delta)
                # Keep GEPA's validation grades on the existing zero-to-one scale.
                score = (outcome["score"] + 1) / 2
            grade, result, trace_digest = Grade(score, row["reason"]), None, None
        else:
            request_id, result, trace_digest = await trial(settings, ledger, candidate, case, case.split)
            grade = await grade_trial(settings.benchmark, ledger, case, candidate, request_id, result, trace_digest)
        return adapter.feedback(case, result, grade, trace_digest, capture_traces=capture_traces,
                                trace_events=settings.trace_events, grading_method=settings.benchmark.method,
                                component_feedback=component_feedback)

    return await ordered_trials(settings, cases, evaluate)
