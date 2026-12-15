"""Project scored trial evidence into the original optimizer callback."""
from rsi_platform.protocols.trace import trace_feedback


def optimizer_feedback(adapter, case, result, grade, trace_digest, *, capture_traces, trace_events, grading_method,
                       component_feedback=None):
    score_only = case.split in {"val", "dev"} and (
        adapter.validation_feedback == "scores" or grading_method == "http")
    row = {"case_id": case.id, "score": grade.score,
           "input": {} if score_only else case.public,
           "output": "" if score_only else result.output[:12000],
           "reason": "" if score_only else grade.reason,
           "trace": trace_feedback(result.raw_trace, trace_events) if capture_traces and not score_only else ()}
    if not score_only:
        row["trace_digest"] = trace_digest
    if case.split == "train" and capture_traces and component_feedback is not None:
        row["component_trace"] = component_feedback(result.raw_trace)
    return row
