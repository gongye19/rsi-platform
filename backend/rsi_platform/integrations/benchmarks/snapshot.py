"""The canonical Benchmark snapshot and its versioned local evaluator."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from referencing import Registry
from referencing.exceptions import Unresolvable

from rsi_platform.integrations.benchmarks.cases import parse_cases, validate_split_isolation
from rsi_platform.integrations.benchmarks.contracts import Benchmark, GRADERS, VALIDATION_BENCHMARK_FORMAT, Case, Grade, SearchSnapshot
from rsi_platform.integrations.benchmarks.graders.local import JSON_METHODS, decode_json_output, score_case
from rsi_platform.protocols.model import canonical, digest
from rsi_platform.protocols.validation import HEX, IDENTIFIER

SNAPSHOT_FORMAT = "rsi.benchmark.v3"
SPLITS = ("train", "val")
LEGACY_FIELDS = {"format", "benchmark_id", "version", "splits", "grading"}
MANIFEST_FIELDS = {"format", "benchmark_id", "version", "dataset_digest", "splits", "input_schema",
                   "output_schema", "evaluator", "fixtures"}
EVALUATOR_REVISIONS = {method: ("1", "2") if method in JSON_METHODS else ("1",) for method in GRADERS}


def validate_identity(benchmark_id, version):
    if not all(isinstance(value, str) and IDENTIFIER.fullmatch(value) for value in (benchmark_id, version)):
        raise ValueError("Invalid Benchmark ID or version")


def evaluator(method, version=None):
    if not isinstance(method, str) or method not in GRADERS:
        raise ValueError("Unknown Benchmark evaluator")
    # Revisions track scoring semantics, independent of source formatting.
    revisions = EVALUATOR_REVISIONS[method]
    version = revisions[-1] if version is None else version
    if version not in revisions:
        raise ValueError(f"Unsupported version of Benchmark evaluator {method}")
    evidence = [] if method == "artifact_checks" else [{"kind": "output"}]
    definition = {"id": method, "version": version, "required_evidence": evidence, "failure_policy": "ungraded"}
    return {**definition, "digest": digest({**definition, "implementation": f"rsi.builtin.{method}.v{version}"})}


def http_evaluator(upstream, required_evidence):
    """Pin the original scoring contract without storing a network address or credential."""
    if (not isinstance(upstream, dict) or upstream.keys() != {"benchmark_digest", "evaluator_digest", "score_kind"}
            or not all(isinstance(upstream[key], str) and upstream[key].startswith("sha256:")
                       and HEX.fullmatch(upstream[key][7:]) for key in ("benchmark_digest", "evaluator_digest"))
            or upstream["score_kind"] not in ("binary", "continuous")
            or not isinstance(required_evidence, list)
            or any(not isinstance(rule, dict) for rule in required_evidence)):
        raise ValueError("Invalid HTTP Benchmark evaluator identity or evidence")
    definition = {"id": "http", "version": "1", "required_evidence": required_evidence,
                  "failure_policy": "ungraded", "upstream": upstream}
    return {**definition, "digest": digest(definition)}


def _legacy_manifest(manifest):
    grading = manifest["grading"]
    if not isinstance(grading, dict) or set(grading) != {"method"}:
        raise ValueError("Invalid Benchmark grading configuration")
    method = grading["method"]
    return {"benchmark_id": manifest["benchmark_id"], "version": manifest["version"], "format": SNAPSHOT_FORMAT,
            "input_schema": {"type": "object", "required": ["question"],
                             "properties": {"question": {"type": "string", "minLength": 1}}},
            "output_schema": {}, "evaluator": evaluator(method), "fixtures": [], "context": manifest.get("context", {})}


def _schema(value, name):
    if not isinstance(value, dict):
        raise ValueError(f"Benchmark {name} must be a JSON Schema object")
    try:
        Draft202012Validator.check_schema(value)
    except SchemaError as exc:
        raise ValueError(f"Invalid Benchmark {name}: {exc.message}") from None
    # Evaluate schemas using a registry without remote resource retrieval.
    return Draft202012Validator(value, registry=Registry())


def _fixtures(entries):
    if not isinstance(entries, list):
        raise ValueError("Benchmark fixtures must be a list")
    names = set()
    for entry in entries:
        if not isinstance(entry, dict) or not {"id", "version", "digest"} <= entry.keys():
            raise ValueError("Invalid Benchmark fixture")
        validate_identity(entry["id"], entry["version"])
        if entry["id"] in names or not isinstance(entry["digest"], str) or not HEX.fullmatch(entry["digest"]):
            raise ValueError("Invalid or duplicate Benchmark fixture")
        names.add(entry["id"])
    return frozenset(names)


def _split_metadata(rows):
    data = b"".join(canonical(row) + b"\n" for row in rows)
    return {"count": len(rows), "sha256": hashlib.sha256(data).hexdigest()}


@dataclass(frozen=True)
class RegisteredBenchmark:
    manifest: dict
    cases: dict[str, list[dict]]
    _parsed: dict[str, tuple[Case, ...]] = field(repr=False)
    _output_schema: Draft202012Validator = field(repr=False)
    _grader: Benchmark | None = field(default=None, repr=False, compare=False)
    validation_split = "val"

    @classmethod
    def from_source(cls, manifest, cases) -> RegisteredBenchmark:
        if not isinstance(manifest, dict) or not isinstance(cases, dict) or set(cases) != set(SPLITS):
            raise ValueError("A Benchmark snapshot requires a manifest and train/val cases")
        source_format = manifest.get("format")
        legacy = source_format == VALIDATION_BENCHMARK_FORMAT
        required = LEGACY_FIELDS if legacy else MANIFEST_FIELDS
        if source_format not in (VALIDATION_BENCHMARK_FORMAT, SNAPSHOT_FORMAT) or not required <= manifest.keys() <= required | {"context"}:
            raise ValueError(f"Import requires a {SNAPSHOT_FORMAT} snapshot or a {VALIDATION_BENCHMARK_FORMAT} package")
        validate_identity(manifest["benchmark_id"], manifest["version"])
        if not isinstance(manifest["splits"], dict) or set(manifest["splits"]) != set(SPLITS):
            raise ValueError("Benchmark manifest must contain train and val splits")
        if not isinstance(manifest.get("context", {}), dict):
            raise ValueError("Benchmark context must be an object")

        normalized = _legacy_manifest(manifest) if legacy else manifest.copy()
        normalized.setdefault("context", {})
        configured = normalized["evaluator"]
        if not isinstance(configured, dict):
            raise ValueError("Benchmark evaluator must be an object")
        if configured.get("id") == "http":
            expected_evaluator = http_evaluator(configured.get("upstream"), configured.get("required_evidence"))
        else:
            expected_evaluator = evaluator(configured.get("id"), configured.get("version"))
        if configured != expected_evaluator:
            raise ValueError("Benchmark evaluator version, evidence or digest does not match a supported implementation")
        method = configured["id"]
        fixture_ids = _fixtures(normalized["fixtures"])
        input_schema = _schema(normalized["input_schema"], "input_schema")
        output_schema = _schema(normalized["output_schema"], "output_schema")
        parsed, metadata = {}, {}
        for split in SPLITS:
            rows = cases[split]
            if not isinstance(rows, list):
                raise ValueError(f"Benchmark {split} cases must be an array")
            parsed[split] = parse_cases(enumerate(rows, start=1), {split}, method=method, packaged=True,
                                        requires_question=legacy, fixture_ids=None if legacy else fixture_ids)
            for case in parsed[split]:
                try:
                    valid = input_schema.is_valid(case.public)
                except Unresolvable as exc:
                    raise ValueError(f"Unresolvable Benchmark input_schema for {case.id}") from exc
                if not valid:
                    raise ValueError(f"Benchmark input_schema mismatch for {case.id}")
            metadata[split] = _split_metadata(rows)
            if not legacy:
                source_split = manifest["splits"][split]
                if not isinstance(source_split, dict) or set(source_split) - {"count", "sha256", "path"}:
                    raise ValueError(f"Invalid Benchmark {split} descriptor")
                if any(type(source_split.get(key)) is not type(value) or source_split[key] != value
                       for key, value in metadata[split].items()):
                    raise ValueError(f"Benchmark {split} count or SHA-256 mismatch")
        validate_split_isolation(parsed["train"], parsed["val"])

        normalized["splits"] = metadata
        dataset = {key: normalized[key] for key in ("splits", "input_schema", "output_schema", "fixtures")}
        normalized["dataset_digest"] = digest(dataset)
        if not legacy and manifest["dataset_digest"] != normalized["dataset_digest"]:
            raise ValueError("Benchmark dataset digest mismatch")
        return cls(normalized, cases, parsed, output_schema)

    @property
    def version(self) -> str:
        return self.manifest["version"]

    @property
    def method(self) -> str:
        return self.manifest["evaluator"]["id"]

    @property
    def package_digest(self) -> str:
        return digest(self.manifest)

    @property
    def lock(self) -> dict:
        return {"format": SNAPSHOT_FORMAT, "benchmark_id": self.manifest["benchmark_id"], "version": self.version,
                "dataset_digest": self.manifest["dataset_digest"], "evaluator_digest": self.manifest["evaluator"]["digest"],
                "package_digest": self.package_digest}

    def search_snapshot(self) -> SearchSnapshot:
        val, validation_digest = self.validation_cases()
        search_digest = digest({split: self.manifest["splits"][split]["sha256"] for split in SPLITS})
        return SearchSnapshot(self._parsed["train"] + val, search_digest, validation_digest, len(val), "val")

    def validation_cases(self) -> tuple[tuple[Case, ...], str]:
        return self._parsed["val"], self.manifest["splits"]["val"]["sha256"]

    def grade(self, case, result, trace_digest, *, request_id, candidate_id, record) -> Grade:
        revision = self.manifest["evaluator"]["version"]
        if self.manifest["output_schema"]:
            value = result.output
            if self.method not in ("text_exact", "http"):
                try:
                    value = (decode_json_output(case, value, revision=revision)
                             if self.method in JSON_METHODS else json.loads(value))
                except (TypeError, ValueError):
                    return Grade(0.0, "Output did not match the Benchmark output schema")
            try:
                valid = self._output_schema.is_valid(value)
            except Unresolvable as exc:
                raise ValueError("Unresolvable Benchmark output_schema") from exc
            if not valid:
                return Grade(0.0, "Output did not match the Benchmark output schema")
        if self.method == "http":
            if self._grader is None:
                raise ValueError("Registered Benchmark HTTP evaluator is not connected")
            return self._grader.grade(case, result, trace_digest, request_id=request_id, candidate_id=candidate_id,
                                      record=record)
        return Grade(*score_case(case, result.output, self.method, result.raw_trace, revision=revision))
