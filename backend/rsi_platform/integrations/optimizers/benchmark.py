"""Versioned projection of a registered Benchmark into an author's optimizer interface."""
from dataclasses import asdict, dataclass

from rsi_platform.protocols.model import digest
from rsi_platform.protocols.trace import trace_feedback
from rsi_platform.protocols.validation import IDENTIFIER

GRADING_METHODS = {"text_exact", "json_exact", "json_fields", "artifact_checks", "http"}


@dataclass(frozen=True)
class BenchmarkAdapter:
    id: str
    version: str
    required_splits: tuple[str, ...]
    grading_methods: tuple[str, ...]
    startup_inputs: str
    train_references: bool
    validation_feedback: str
    train_component_trace: bool

    @classmethod
    def load(cls, row):
        fields = {"id", "version", "required_splits", "grading_methods", "startup_inputs",
                  "train_references", "validation_feedback", "train_component_trace"}
        if (not isinstance(row, dict) or row.keys() != fields
                or not all(isinstance(row[key], str) and IDENTIFIER.fullmatch(row[key]) for key in ("id", "version"))
                or row["required_splits"] != ["train", "val"]
                or row["startup_inputs"] not in ("ids", "public")
                or row["validation_feedback"] not in ("scores", "diagnostics")
                or any(type(row[key]) is not bool for key in ("train_references", "train_component_trace"))
                or row["train_references"] and row["startup_inputs"] != "public"):
            raise ValueError("Invalid optimizer Benchmark adapter declaration")
        methods = row["grading_methods"]
        if (not isinstance(methods, list) or not methods
                or not all(isinstance(method, str) and method in GRADING_METHODS for method in methods)
                or len(set(methods)) != len(methods)):
            raise ValueError("Invalid grading methods in optimizer Benchmark adapter")
        return cls(**(row | {"required_splits": tuple(row["required_splits"]), "grading_methods": tuple(methods)}))

    @property
    def identity(self) -> dict:
        contract = asdict(self)
        for key in ("required_splits", "grading_methods"):
            contract[key] = list(contract[key])
        return contract | {"digest": digest(contract)}

    def startup(self, cases, grading_method):
        if grading_method not in self.grading_methods:
            raise ValueError(f"{self.id} Benchmark adapter does not support {grading_method} scoring")
        groups = {"train": [case.id for case in cases if case.split == "train"],
                  "val": [case.id for case in cases if case.split == "val"]}
        if any(not groups[split] for split in self.required_splits):
            raise ValueError(f"{self.id} Benchmark adapter requires nonempty train and val splits")
        if self.startup_inputs == "public":
            groups["case_inputs"] = {case.id: case.public for case in cases}
        if self.train_references:
            groups["train_references"] = {case.id: case.expected for case in cases if case.split == "train"}
        return groups

    def feedback(self, case, result, grade, trace_digest, *, capture_traces, trace_events, grading_method,
                 component_feedback=None):
        return optimizer_feedback(self, case, result, grade, trace_digest, capture_traces=capture_traces,
                                  trace_events=trace_events, grading_method=grading_method,
                                  component_feedback=component_feedback)


def optimizer_feedback(adapter, case, result, grade, trace_digest, *, capture_traces, trace_events, grading_method,
                       component_feedback=None):
    score_only = case.split == "val" and (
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
