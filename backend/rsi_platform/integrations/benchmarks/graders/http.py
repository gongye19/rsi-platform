"""Pinned external Benchmark cases and scoring over the Benchmark HTTP contract."""

from __future__ import annotations

import base64
import hashlib
import math
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlencode, urlsplit

import rfc8785
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from rsi_platform.infrastructure.http import HttpFailure, JsonHttp
from rsi_platform.integrations.benchmarks.contracts import (
    Case,
    Grade,
    SearchSnapshot,
    private_keys,
)
from rsi_platform.protocols.model import InfrastructureError

FORMAT = "rsi.benchmark-http.v2"
LEGACY_FORMAT = "rsi.benchmark-http.v1"
_PART = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_DIGEST = re.compile(r"sha256:[a-f0-9]{64}")
_SPLITS = {FORMAT: ("train", "val"), LEGACY_FORMAT: ("train", "dev", "sealed")}
_RETRY = {None, 408, 429, 500, 502, 503, 504}


class RemoteGradeError(InfrastructureError):
    code = "benchmark_grading_failed"


def wire_digest(value) -> str:
    return blob_digest(rfc8785.dumps(value))


def blob_digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def remote_schema(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if key in ("$ref", "$dynamicRef", "$recursiveRef") and (
                not isinstance(item, str) or not item.startswith("#")
            ):
                raise ValueError("Benchmark JSON Schema references must stay within the schema")
            remote_schema(item)
    elif isinstance(value, list):
        for item in value:
            remote_schema(item)


def retry_delay(header: str | None, interval: float) -> float:
    if header is None:
        return interval
    if header.isdecimal():
        return max(interval, int(header))
    try:
        delta = parsedate_to_datetime(header) - datetime.now(timezone.utc)
        return max(interval, delta.total_seconds())
    except (ValueError, TypeError, OverflowError):
        return interval


def wait(deadline: float, interval: float, retry_after: str | None = None):
    delay = retry_delay(retry_after, interval)
    if time.monotonic() + delay >= deadline:
        raise RemoteGradeError("External Benchmark request exceeded its deadline")
    time.sleep(delay)


class RemoteBenchmark:
    method = "http"
    requires_trace = True

    def __init__(self, url, benchmark_id, version, search_token, sealed_token=None, *, timeout=300, interval=0.25):
        if any(not isinstance(part, str) or not _PART.fullmatch(part) for part in (benchmark_id, version)):
            raise ValueError("Invalid Benchmark id or version")
        address = urlsplit(url)
        if address.scheme != "https" and address.hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise ValueError("External Benchmark uses HTTPS or local loopback")
        if not search_token:
            raise ValueError("External Benchmark requires a read and grading credential")
        self.version = version
        self.base = f"/v1/benchmarks/{benchmark_id}/versions/{version}"
        self.timeout, self.interval = timeout, interval
        self.search = JsonHttp(url, search_token)
        self._cases: dict[str, tuple[Case, ...]] = {}
        manifest = self._request(self.search, self.base + "/manifest", time.monotonic() + self.timeout)
        self._validate_manifest(manifest, benchmark_id, version)
        self.validation_split = "val" if manifest["format"] == FORMAT else "sealed"
        if self.validation_split == "sealed" and (not sealed_token or search_token == sealed_token):
            raise ValueError("Legacy Benchmark requires distinct search and sealed credentials")
        self.sealed = JsonHttp(url, sealed_token) if self.validation_split == "sealed" else None
        self.manifest = manifest
        self.package_digest = manifest["benchmark_digest"]
        self.input_schema = Draft202012Validator(manifest["input_schema"])

    @staticmethod
    def _validate_manifest(manifest, benchmark_id, version):
        if manifest.get("format") not in _SPLITS or (manifest.get("benchmark_id"), manifest.get("version")) != (benchmark_id, version):
            raise ValueError("External Benchmark returned a different version")
        for name in ("benchmark_digest", "dataset_digest", "evaluator_digest"):
            if not _DIGEST.fullmatch(manifest[name]):
                raise ValueError(f"Malformed manifest {name}")
        if wire_digest({key: value for key, value in manifest.items() if key != "benchmark_digest"}) != manifest["benchmark_digest"]:
            raise ValueError("External Benchmark manifest digest mismatch")
        if manifest["score_kind"] not in {"binary", "continuous"} or not manifest["output_media_type"]:
            raise ValueError("External Benchmark scoring type is unsupported")
        if set(manifest["splits"]) != set(_SPLITS[manifest["format"]]):
            raise ValueError("External Benchmark split declaration does not match its protocol format")
        for entry in manifest["splits"].values():
            if type(entry["count"]) is not int or entry["count"] < 1 or not _DIGEST.fullmatch(entry["sha256"]):
                raise ValueError("Invalid Benchmark split declaration")
        if not isinstance(manifest["input_schema"], dict):
            raise ValueError("Benchmark input schema must be an object")
        remote_schema(manifest["input_schema"])
        try:
            Draft202012Validator.check_schema(manifest["input_schema"])
        except SchemaError as exc:
            raise ValueError("Invalid Benchmark input schema") from exc
        requirements = manifest.get("required_evidence", [])
        ids = set()
        for requirement in requirements:
            kind, identity = requirement["kind"], requirement["id"]
            if kind not in {"trace_events", "attachment"} or not isinstance(identity, str) or not identity or (kind, identity) in ids:
                raise ValueError("Invalid Benchmark evidence declaration")
            ids.add((kind, identity))
            if kind == "trace_events" and (not isinstance(requirement.get("event_types"), list)
                    or not requirement["event_types"] or not all(isinstance(value, str) and value for value in requirement["event_types"])):
                raise ValueError("Benchmark Trace evidence must list event types")

    def _request(self, http, path, deadline, *, body=None, key=None):
        for attempt in range(3):
            try:
                return http.request(path, deadline=deadline, body=body, idempotency_key=key)
            except HttpFailure as exc:
                if exc.status not in _RETRY or attempt == 2:
                    raise
                wait(deadline, max(self.interval, 2 ** attempt), exc.retry_after)

    def _load_cases(self, split: str):
        if split in self._cases:
            return self._cases[split]
        http = self.sealed if split == "sealed" else self.search
        expected = self.manifest["splits"][split]
        records = []
        params = {"split": split, "benchmark_digest": self.package_digest, "limit": 100}
        seen = set()
        deadline = time.monotonic() + self.timeout
        while True:
            page = self._request(http, self.base + "/cases?" + urlencode(params), deadline)
            if (page.get("benchmark_digest"), page.get("split")) != (self.package_digest, split):
                raise ValueError("Benchmark returned cases from another version or split")
            batch = page["cases"]
            if not isinstance(batch, list) or not batch or len(records) + len(batch) > expected["count"]:
                raise ValueError("External Benchmark case count mismatch")
            records.extend(batch)
            cursor = page["next_cursor"]
            if cursor is None:
                break
            if not isinstance(cursor, str) or not cursor or cursor in seen:
                raise ValueError("Invalid Benchmark case cursor")
            seen.add(cursor)
            params["cursor"] = cursor
        identifiers = [item["case_id"] for item in records]
        if (len(records) != expected["count"] or identifiers != sorted(set(identifiers))
                or wire_digest(records) != expected["sha256"]):
            raise ValueError("External Benchmark split digest mismatch")
        cases = []
        for item in records:
            public = item["public_input"]
            if (not isinstance(item["case_id"], str) or not item["case_id"] or not isinstance(public, dict)
                    or private_keys(public) or set(item) - {"case_id", "public_input", "tags"}
                    or not self.input_schema.is_valid(public)):
                raise ValueError("External Benchmark returned an invalid public task")
            cases.append(Case(item["case_id"], split, public, None, tuple(item.get("tags", []))))
        others = [case for existing in self._cases.values() for case in existing]
        ids = {case.id for case in cases}
        inputs = {wire_digest(case.public) for case in cases}
        if any(case.id in ids or wire_digest(case.public) in inputs for case in others):
            raise ValueError("External Benchmark splits overlap")
        self._cases[split] = tuple(cases)
        return self._cases[split]

    def search_snapshot(self) -> SearchSnapshot:
        splits = self.manifest["splits"]
        names = ("train", "val" if self.validation_split == "val" else "dev")
        search = tuple(case for name in names for case in self._load_cases(name))
        validation = splits[self.validation_split]
        return SearchSnapshot(search, wire_digest({name: splits[name]["sha256"] for name in names}),
                              validation["sha256"], validation["count"], self.validation_split)

    def validation_cases(self):
        return self._load_cases(self.validation_split), self.manifest["splits"][self.validation_split]["sha256"]

    def _evidence(self, trace: dict, artifacts: dict) -> list[dict]:
        evidence = []
        for rule in self.manifest.get("required_evidence", []):
            key, kind = rule["id"], rule["kind"]
            if kind == "trace_events":
                kinds = set(rule["event_types"])
                events = [entry for entry in trace["events"] if entry["type"] in kinds]
                if {entry["type"] for entry in events} != kinds:
                    raise RemoteGradeError("Business Trace lacks a Benchmark-required event")
                data, media_type = rfc8785.dumps(events), "application/json"
            else:
                ref = next((item for item in trace["attachments"] if item["artifact_id"] == key), None)
                if ref is None or ref["sha256"] not in artifacts or rule.get("media_type", ref["media_type"]) != ref["media_type"]:
                    raise RemoteGradeError("Business Trace lacks a Benchmark-required attachment")
                data, media_type = artifacts[ref["sha256"]], ref["media_type"]
            evidence.append({"kind": kind, "id": key, "media_type": media_type, "size_bytes": len(data),
                             "sha256": blob_digest(data), "content_b64": base64.b64encode(data).decode("ascii")})
        return sorted(evidence, key=lambda item: (item["kind"], item["id"]))

    def grade(self, case, result, trace_digest, *, request_id, candidate_id, record) -> Grade:
        trace = result.raw_trace["trace"]
        environment = self.manifest.get("environment_revision")
        if environment is not None and trace.get("extensions", {}).get("environment_revision") != environment:
            raise RemoteGradeError("Business did not attest to the Benchmark environment revision")
        evidence = self._evidence(trace, result.attachments)
        output = {"output": result.output, "media_type": self.manifest["output_media_type"], "evidence": evidence}
        digestable = {**output, "evidence": [{k: v for k, v in item.items() if k != "content_b64"} for item in evidence]}
        identity = {"benchmark_digest": self.package_digest, "evaluator_digest": self.manifest["evaluator_digest"],
                    "case_id": case.id, "split": case.split}
        evaluation_id = wire_digest({**identity, "request_id": request_id})
        identity["evaluation_id"] = evaluation_id
        body = {**identity, "trial_id": request_id, "business_request_id": request_id, "candidate_id": candidate_id,
                "result_digest": wire_digest(digestable), "trace_digest": "sha256:" + trace_digest, "result": output}
        if environment is not None:
            body["environment_revision"] = environment
        record("request", body)
        http = self.sealed if case.split == "sealed" else self.search
        deadline = time.monotonic() + self.timeout
        job = self._request(http, self.base + "/grades", deadline, body=body, key=evaluation_id)
        grade_id = job["grade_id"]
        if not _PART.fullmatch(grade_id):
            raise RemoteGradeError("Invalid external grade ID")
        while True:
            if any(job.get(key) != value for key, value in identity.items()) or job.get("grade_id") != grade_id:
                raise RemoteGradeError("External grade job identity mismatch")
            record("job", job)
            state = job["state"]
            if (state == "completed") != ("feedback" in job) or (state == "failed") != ("problem" in job):
                raise RemoteGradeError("External grade state and payload disagree")
            if state == "completed":
                break
            if state == "failed":
                raise RemoteGradeError(f"External grader failed: {job['problem']['code']}")
            if state not in {"queued", "running"}:
                raise RemoteGradeError("Unknown external grade state")
            wait(deadline, self.interval)
            job = self._request(http, self.base + "/grades/" + grade_id, deadline)
        feedback = job["feedback"]
        score, metrics, reason = feedback["score"], feedback.get("metrics", {}), feedback.get("reason", "")
        if (type(score) not in (float, int) or not 0 <= score <= 1
                or (self.manifest["score_kind"] == "binary" and score not in (0, 1))
                or not isinstance(reason, str) or len(reason) > 4000 or not isinstance(metrics, dict)
                or any(type(value) not in (float, int) or not math.isfinite(value) for value in metrics.values())):
            raise RemoteGradeError("External grader returned invalid feedback")
        return Grade(float(score), reason, metrics, evaluation_id, grade_id)
