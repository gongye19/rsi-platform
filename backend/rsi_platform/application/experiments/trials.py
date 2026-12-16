"""Coordinate a business trial, its archived trace, and Benchmark scoring."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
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
    digest,
    ActivationRejected,
)
from rsi_platform.protocols.validation import check_fields


# Trials recorded under this phase are kept apart from the `val` scores an optimizer saw during search.
ACCEPTANCE_PHASE = "acceptance"


def _verify_trial_versions(settings: Settings, terminal: dict) -> None:
    versions = (settings.business_capabilities or {}).get("business_versions")
    if versions is not None:
        receipt = terminal.get("receipt")
        if not isinstance(receipt, dict):
            raise ActivationRejected("Missing receipt for the locked business versions")
        check_fields(receipt, {"business_versions": versions})


def _check_dispatch(stopped: asyncio.Event | None) -> None:
    if stopped is not None and stopped.is_set():
        raise InfrastructureError("Trial batch already stopped")


async def trial(settings: Settings, ledger: TrialLedger, candidate: Candidate, case: Case, phase: str,
                delivery: GitDelivery | None = None, *, retry_of: str | None = None,
                stopped: asyncio.Event | None = None) -> tuple[str, BusinessResult, str]:
    _check_dispatch(stopped)
    request_id = ledger.reserve(candidate, phase, case.id, case.public, retry_of=retry_of)
    try:
        if delivery is None:
            delivery = await stage(settings, ledger, candidate, settings.benchmark_version)
        upload = await asyncio.to_thread(settings.git.execution_upload, delivery, candidate)
        _check_dispatch(stopped)
        result = await asyncio.to_thread(settings.service.run_bundle, candidate, case.public, request_id, delivery, upload)
        trace_digest = ledger.collect(request_id, result)
        _verify_trial_versions(settings, result.raw_trace)
        return request_id, result, trace_digest
    except BusinessRunFailed as exc:
        ledger.archive(request_id, exc.result, exc.attachments)
        ledger.fail(request_id, exc.code)
        raise
    except asyncio.CancelledError:
        ledger.fail(request_id, "cancelled")
        raise
    except Exception as exc:
        ledger.fail(request_id, exc.code if isinstance(exc, ExperimentError) else "internal_error")
        raise


async def independent_eval(settings: Settings, ledger: TrialLedger, candidate: Candidate, cases: tuple[Case, ...], phase: str,
                           delivery: GitDelivery | None = None):
    """Run every case afresh. Search-phase scores are never reused here."""
    async def evaluate(case, stopped):
        return await validation_score(settings, ledger, candidate, case, phase, delivery, reuse=False, stopped=stopped)

    return await ordered_trials(settings, cases, evaluate)


async def validation_score(settings, ledger, candidate, case, phase, delivery=None, *, reuse, stopped):
    """Score one validation case `validation_repeats` times. `reuse` counts the search-phase runs already graded."""
    repeats = settings.validation.repeats
    rows = []
    if reuse:
        rows = [{**row, "reused": True}
                for row in ledger.validation_results(candidate, case.id, case.public, repeats)]
    for _ in range(len(rows), repeats):
        request_id, result, trace = await trial(settings, ledger, candidate, case, phase, delivery, stopped=stopped)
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
        if case.split == "val":
            record("feedback", grade_row(case.id, request_id, trace_digest, grade))
        ledger.grade(request_id, grade.score)
    except (Exception, asyncio.CancelledError) as exc:
        ledger.fail(request_id, "cancelled" if isinstance(exc, asyncio.CancelledError) else getattr(exc, "code", "grading_failed"))
        raise
    return grade


def grade_row(case_id: str, request_id: str, trace_digest: str, grade: Grade) -> dict:
    row = {"case_id": case_id, "score": grade.score, "reason": grade.reason,
           "request_id": request_id, "trace_digest": trace_digest}
    if grade.grade_id is not None:
        row.update(grade_id=grade.grade_id, evaluation_id=grade.evaluation_id, metrics=grade.metrics)
    return row


async def ordered_trials(settings: Settings, cases: Sequence[Case],
                         evaluate: Callable[[Case, asyncio.Event], Awaitable[dict]]) -> list[dict]:
    """Stop dispatch on failure and drain in-flight requests before the ledger closes."""
    stopped = asyncio.Event()
    if settings.max_parallel_trials == 1:
        return [await evaluate(case, stopped) for case in cases]
    pending = iter(enumerate(cases))
    results: dict[int, dict] = {}
    errors: list[Exception] = []

    async def worker() -> None:
        while not errors:
            item = next(pending, None)
            if item is None:
                return
            index, case = item
            try:
                results[index] = await evaluate(case, stopped)
            except Exception as exc:
                stopped.set()
                errors.append(exc)

    await asyncio.gather(*(worker() for _ in range(min(settings.max_parallel_trials, len(cases)))))
    if errors:
        raise errors[0]
    return [results[index] for index in range(len(cases))]


async def _validation_grade(settings: Settings, ledger: TrialLedger, candidate: Candidate, case: Case,
                            baseline: Candidate | None, stopped: asyncio.Event) -> Grade:
    validation = await validation_score(settings, ledger, candidate, case, "val", reuse=True, stopped=stopped)
    policy = settings.validation
    if policy.min_correct_delta is None and policy.trial_score_delta is None:
        return Grade(validation["score"], validation["reason"])
    if baseline is None:
        raise ValueError("Thresholded validation requires the frozen baseline candidate")
    prior = validation if baseline.id == candidate.id else await validation_score(
        settings, ledger, baseline, case, "val", reuse=True, stopped=stopped)
    outcome = compare_case(prior["repetitions"], validation["repetitions"], repeats=policy.repeats,
                           minimum_correct_delta=policy.min_correct_delta, trial_score_delta=policy.trial_score_delta)
    return Grade((outcome["score"] + 1) / 2, validation["reason"])


_SCORABLE_FAILURES = {"agent_error", "agent_timeout", "tool_error", "tool_timeout"}


async def _search_trial(settings: Settings, ledger: TrialLedger, candidate: Candidate,
                        case: Case, stopped: asyncio.Event) -> tuple[Grade, BusinessResult, str | None, bool]:
    """Retain failed attempts. Only a declared business failure may become a zero grade."""
    try:
        request_id, result, trace_digest = await trial(settings, ledger, candidate, case, case.split, stopped=stopped)
        if settings.optimizer.target_token_usage and result.usage.get("total_tokens") is None and ledger.can_retry():
            _check_dispatch(stopped)
            ledger.fail(request_id, "agent_usage_unavailable")
            request_id, result, trace_digest = await trial(settings, ledger, candidate, case, case.split,
                                                           retry_of=request_id, stopped=stopped)
    except BusinessRunFailed as error:
        raw = error.result
        if not settings.optimizer.score_agent_failures or raw["error"]["code"] not in _SCORABLE_FAILURES:
            raise
        _verify_trial_versions(settings, raw)
        return Grade(0, str(error)), BusinessResult("", {}, raw.get("usage") or {}, raw), None, True
    grade = await grade_trial(settings.benchmark, ledger, case, candidate, request_id, result, trace_digest)
    return grade, result, trace_digest, False


async def search_feedback(settings: Settings, ledger: TrialLedger, candidate: Candidate, cases: list[Case], *,
                          capture_traces: bool, baseline: Candidate | None = None) -> list[dict]:
    """Run a batch selected by the optimizer and expose only its allowed feedback."""
    ledger.register(candidate)
    adapter = settings.optimizer.require_benchmark_adapter()
    component_feedback = settings.optimizer.component_trace() if capture_traces else None

    async def evaluate(case: Case, stopped: asyncio.Event) -> dict:
        if case.split == "val" and settings.validation.repeats > 1:
            grade = await _validation_grade(settings, ledger, candidate, case, baseline, stopped)
            result, trace_digest, failed = None, None, False
        else:
            grade, result, trace_digest, failed = await _search_trial(settings, ledger, candidate, case, stopped)
        feedback = adapter.feedback(case, result, grade, trace_digest, capture_traces=capture_traces,
                                    trace_events=settings.trace_events, grading_method=settings.benchmark.method,
                                    component_feedback=component_feedback)
        if settings.optimizer.target_token_usage and result is not None:
            public = canonical(feedback["input"])
            if len(public) > 16_000:
                feedback["input"] = {"truncated": public[:16_000].decode("utf-8", errors="ignore")}
            feedback["reason"] = feedback["reason"][:4_000]
            feedback.update(total_tokens=result.usage.get("total_tokens") if isinstance(result.usage, dict) else None,
                            failed=failed)
        return feedback

    # Only repeated validation uses stable cached scores. Preserve every training sample.
    if settings.validation.repeats == 1:
        return await ordered_trials(settings, cases, evaluate)
    unique: list[Case] = []
    positions = []
    validation: dict[tuple[str, str], int] = {}
    for case in cases:
        index = len(unique)
        if case.split == "val":
            index = validation.setdefault((case.id, digest(case.public)), index)
        if index == len(unique):
            unique.append(case)
        positions.append(index)
    rows = await ordered_trials(settings, unique, evaluate)
    return [rows[index] for index in positions]
