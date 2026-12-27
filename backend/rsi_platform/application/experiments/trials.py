"""Coordinate a business trial, its archived trace, and Benchmark scoring."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from statistics import mean

from rsi_platform.application.experiments.comparison import compare_case
from rsi_platform.application.experiments.context import Settings
from rsi_platform.application.experiments.ports import TrialLedger
from rsi_platform.integrations.benchmarks.contracts import Case, Grade
from rsi_platform.protocols.diagnostics import step
from rsi_platform.protocols.model import (
    ActivationRejected,
    BusinessResult,
    BusinessRunFailed,
    Candidate,
    ExperimentError,
    InfrastructureError,
    digest,
)

# Trials recorded under this phase are kept apart from the `val` scores an optimizer saw during search.
ACCEPTANCE_PHASE = "acceptance"


def _verify_trial_version(expected: int | None, terminal: dict) -> None:
    if expected is None:
        return
    receipt = terminal.get("receipt")
    version = receipt.get("version_id") if isinstance(receipt, dict) else None
    if type(version) is not int or version != expected:
        raise ActivationRejected(f"Expected version_id {expected}, got {version!r} in execution receipt")


def _check_dispatch(stopped: asyncio.Event | None) -> None:
    if stopped is not None and stopped.is_set():
        raise InfrastructureError("Trial batch already stopped")


async def trial(settings: Settings, ledger: TrialLedger, candidate: Candidate, case: Case, phase: str,
                *, retry_of: str | None = None,
                stopped: asyncio.Event | None = None) -> tuple[str, BusinessResult, str]:
    _check_dispatch(stopped)
    version_id = case.version_id if case.version_id is not None else (settings.business_capabilities or {}).get("version_id")
    request_id = ledger.reserve(candidate, phase, case.id, case.public, retry_of=retry_of)
    try:
        with step("打包候选 Harness", "检查候选清单和原生组件。"):
            upload = settings.git.execution_upload(candidate)
        _check_dispatch(stopped)
        with step("业务执行", "检查 /v1/runs 的任务状态、加载回执、Trace 和附件。"):
            result = await asyncio.to_thread(settings.service.run_bundle, candidate, case.public, request_id,
                                             upload, version_id=version_id)
        with step("归档和核对 Trace", "检查存储空间、回执版本和业务返回的 Trace。"):
            trace_digest = ledger.collect(request_id, result)
            _verify_trial_version(version_id, result.raw_trace)
        return request_id, result, trace_digest
    except BusinessRunFailed as exc:
        ledger.archive(request_id, exc.result, exc.attachments)
        ledger.fail(request_id, exc.code)
        if exc.result.get("receipt") or exc.result["error"]["code"] in _SCORABLE_FAILURES:
            _verify_trial_version(version_id, exc.result)
        raise
    except asyncio.CancelledError:
        ledger.fail(request_id, "cancelled")
        raise
    except Exception as exc:
        ledger.fail(request_id, exc.code if isinstance(exc, ExperimentError) else "internal_error")
        raise


async def independent_eval(settings: Settings, ledger: TrialLedger, candidate: Candidate, cases: tuple[Case, ...], phase: str):
    """Run every case afresh. Search-phase scores are never reused here."""
    async def evaluate(case, stopped):
        return await validation_score(settings, ledger, candidate, case, phase, reuse=False, stopped=stopped)

    return await ordered_trials(settings, cases, evaluate)


async def validation_score(settings, ledger, candidate, case, phase, *, reuse, stopped):
    """Score one validation case `validation_repeats` times. `reuse` counts the search-phase runs already graded."""
    repeats = settings.validation.repeats
    rows = []
    if reuse:
        rows = [{**row, "reused": True}
                for row in ledger.validation_results(candidate, case.id, case.public, repeats)]
    for _ in range(len(rows), repeats):
        request_id, result, trace = await trial(settings, ledger, candidate, case, phase, stopped=stopped)
        grade = await grade_trial(settings.benchmark, ledger, case, candidate, request_id, result, trace)
        rows.append(grade_row(case.id, request_id, trace, grade))
    if repeats == 1:
        return rows[0]
    return {"case_id": case.id, "score": mean(row["score"] for row in rows),
            "reason": f"Mean of {repeats} validation runs", "request_id": rows[0]["request_id"],
            "trace_digest": rows[0]["trace_digest"], "repetitions": rows}


def register(settings, ledger: TrialLedger, candidate: Candidate, *, baseline: bool = False) -> None:
    """Persist the complete tree once before any trial can reference it."""
    settings.git.save(ledger.root, candidate, baseline=baseline)
    ledger.register(candidate)


async def grade_trial(benchmark, ledger, case, candidate, request_id, result, trace_digest) -> Grade:
    def record(kind, body):
        ledger.write_report(f"grades/{request_id}/{kind}.json", body)

    try:
        with step("Benchmark 评分", "检查评分规则、业务输出、所需证据或评分服务。"):
            grade = await asyncio.to_thread(benchmark.grade, case, result, trace_digest, request_id=request_id,
                                            candidate_id=candidate.id, record=record)
        ledger.grade(request_id, grade.score, grade_feedback(grade))
    except (Exception, asyncio.CancelledError) as exc:
        ledger.fail(request_id, "cancelled" if isinstance(exc, asyncio.CancelledError) else getattr(exc, "code", "grading_failed"))
        raise
    return grade


def grade_row(case_id: str, request_id: str, trace_digest: str, grade: Grade) -> dict:
    return dict(grade_feedback(grade), case_id=case_id, score=grade.score,
                request_id=request_id, trace_digest=trace_digest)


def grade_feedback(grade: Grade) -> dict:
    row = {"reason": grade.reason}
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
        return Grade(0, str(error)), BusinessResult("", {}, raw.get("usage") or {}, raw), None, True
    grade = await grade_trial(settings.benchmark, ledger, case, candidate, request_id, result, trace_digest)
    return grade, result, trace_digest, False


async def search_feedback(settings: Settings, ledger: TrialLedger, candidate: Candidate, cases: list[Case], *,
                          capture_traces: bool, baseline: Candidate | None = None) -> list[dict]:
    """Run a batch selected by the optimizer and expose only its allowed feedback."""
    register(settings, ledger, candidate)
    adapter = settings.optimizer.require_benchmark_adapter()
    component_feedback = settings.optimizer.component_trace() if capture_traces else None

    async def evaluate(case: Case, stopped: asyncio.Event) -> dict:
        if case.split == "val" and settings.validation.repeats > 1:
            grade = await _validation_grade(settings, ledger, candidate, case, baseline, stopped)
            result, trace_digest, failed = None, None, False
        else:
            grade, result, trace_digest, failed = await _search_trial(settings, ledger, candidate, case, stopped)
        return adapter.feedback(
            case, result, grade, trace_digest, capture_traces=capture_traces, trace_events=settings.trace_events,
            grading_method=settings.benchmark.method, component_feedback=component_feedback,
            target_token_usage=settings.optimizer.target_token_usage, failed=failed,
        )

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
