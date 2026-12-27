"""Business HTTP request, trace, and attachment contracts."""
from __future__ import annotations

import re
from datetime import datetime

from rsi_platform.protocols.model import canonical
from rsi_platform.protocols.validation import HEX, IDENTIFIER, required_text

TRACE_FORMAT = "rsi.business-trace.v1"
CANONICAL_TRACE_FORMAT = "rsi.business-trace.v2"
COVERAGE = {"business", "runtime", "model", "tools", "external_io", "artifacts", "usage"}
CANONICAL_COVERAGE = {"run", "model", "execution", "artifacts"}
MAX_ATTACHMENT_BYTES = 32_000_000
MAX_ATTACHMENTS_BYTES = 64_000_000
MAX_INLINE_ATTACHMENT_BYTES = 256_000


def attachment_path(request_id: str, artifact_id: str) -> str:
    if not HEX.fullmatch(request_id) or not IDENTIFIER.fullmatch(artifact_id):
        raise ValueError("Invalid request or artifact ID")
    return f"/v1/runs/{request_id}/artifacts/{artifact_id}"


def validate_run_request(body: dict, *, experiment: bool) -> None:
    required = {"request_id", "task", "harness_bundle"} if experiment else {"request_id", "task"}
    if not isinstance(body, dict) or body.keys() != required:
        raise ValueError("Invalid business run envelope")
    if not isinstance(body["request_id"], str) or not HEX.fullmatch(body["request_id"]):
        raise ValueError("Invalid request ID")
    if not isinstance(body["task"], dict) or experiment and not isinstance(body["harness_bundle"], dict):
        raise ValueError("Task and harness bundle must be JSON objects")
    canonical(body)


def timestamp(value: str) -> datetime:
    if not isinstance(value, str) or not re.fullmatch(
            r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})", value):
        raise ValueError("Expected an RFC 3339 timestamp")
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def validate_trace(trace: dict, request_id: str, *, receipt: dict | None, error: dict | None = None) -> None:
    if (not isinstance(trace, dict) or trace.get("format") not in (TRACE_FORMAT, CANONICAL_TRACE_FORMAT)
            or trace.get("request_id") != request_id
            or not isinstance(trace.get("trace_id"), str) or not IDENTIFIER.fullmatch(trace["trace_id"])):
        raise ValueError("Invalid business trace identity or format")
    if not isinstance(trace.get("spans"), list) or not isinstance(trace.get("events"), list):
        raise ValueError("Trace requires spans and events")
    spans, root_id = _validate_spans(trace["spans"])
    artifact_ids = _validate_attachments(trace.get("attachments"), request_id)
    _validate_events(trace["events"], spans, artifact_ids)

    coverage = trace.get("coverage")
    required_coverage = CANONICAL_COVERAGE if trace["format"] == CANONICAL_TRACE_FORMAT else COVERAGE
    if not isinstance(coverage, dict) or not required_coverage <= coverage.keys():
        raise ValueError("Missing trace coverage categories")
    if trace["format"] == CANONICAL_TRACE_FORMAT:
        if coverage.keys() != CANONICAL_COVERAGE:
            raise ValueError("Unexpected normalized coverage categories")
        validate_calls(trace["events"], artifact_ids, trace.get("activation"))
    for entry in coverage.values():
        if (not isinstance(entry, dict) or entry.get("status") not in ("captured", "partial", "unavailable", "not_applicable")
                or entry["status"] in ("partial", "unavailable")
                and (not isinstance(entry.get("reason"), str) or not entry["reason"].strip())):
            raise ValueError("Invalid trace coverage status")

    if receipt is not None:
        if trace.get("activation") != receipt.get("activation_evidence") or not isinstance(trace.get("activation"), dict):
            raise ValueError("Trace activation differs from the run receipt")
        identity = {"session_id": receipt["session_id"], "runtime_id": receipt["binding"]["runtime_id"],
                    **({"git_commit": receipt["git_commit"]} if "git_commit" in receipt
                       else {"candidate_id": receipt["candidate_id"]})}
        activated = any(span["kind"] == "runtime" and all(span.get("attributes", {}).get(k) == v
                                                           for k, v in identity.items()) for span, _, _ in spans.values())
        if trace["format"] == CANONICAL_TRACE_FORMAT and not activated:
            activated = any(event["type"] == "runtime.started" and spans[event["span_id"]][0]["kind"] == "runtime"
                            and all(event["data"].get(k) == v for k, v in identity.items() if k != "git_commit")
                            and all(event["data"].get(k, v) == v for k, v in identity.items())
                            for event in trace["events"])
        if (error is None and spans[root_id][0]["status"] != "completed") or not activated:
            raise ValueError("Trace is missing the completed business run or activated runtime session")
    if error is not None:
        if (not isinstance(error, dict) or not all(isinstance(error.get(k), str) and error[k] for k in ("code", "message"))
                or spans[root_id][0]["status"] not in {"failed", "interrupted", "cancelled"}
                or (error.get("span_id") is not None and error["span_id"] not in spans)):
            raise ValueError("Invalid trace failure status or error")


def _validate_spans(entries: list) -> tuple[dict, str]:
    spans = {}
    for span in entries:
        if not isinstance(span, dict) or not {"span_id", "parent_span_id", "name", "kind", "started_at", "ended_at", "status"} <= span.keys():
            raise ValueError("Incomplete trace span")
        sid, parent = span["span_id"], span["parent_span_id"]
        if (not isinstance(sid, str) or not IDENTIFIER.fullmatch(sid) or sid in spans
                or parent is not None and not isinstance(parent, str)
                or any(not isinstance(span[key], str) or not span[key].strip() for key in ("name", "kind", "status"))
                or not isinstance(span.get("attributes", {}), dict)
                or span["status"] not in {"completed", "failed", "skipped", "cancelled", "interrupted"}):
            raise ValueError("Invalid trace span")
        start = timestamp(span["started_at"])
        end = timestamp(span["ended_at"]) if span["ended_at"] is not None else None
        if end is None and span["status"] != "interrupted" or end is not None and end < start:
            raise ValueError("Invalid trace span interval")
        spans[sid] = (span, start, end)
    roots = [sid for sid, (span, _, _) in spans.items() if span["parent_span_id"] is None]
    if len(roots) != 1 or spans[roots[0]][0]["kind"] != "business":
        raise ValueError("Trace requires one root business span")
    children = {sid: [] for sid in spans}
    for sid, (span, start, end) in spans.items():
        parent = span["parent_span_id"]
        if parent is not None:
            if parent not in spans:
                raise ValueError("Unknown trace parent")
            _, parent_start, parent_end = spans[parent]
            if start < parent_start or end is not None and parent_end is not None and end > parent_end:
                raise ValueError("Trace span lies outside its parent")
            children[parent].append(sid)
    pending, reached = roots.copy(), set()
    while pending:
        sid = pending.pop()
        reached.add(sid)
        pending.extend(children[sid])
    if len(reached) != len(spans):
        raise ValueError("Trace contains unreachable spans")
    return spans, roots[0]


def _validate_attachments(items, request_id: str) -> set[str]:
    if not isinstance(items, list) or len(items) > 128:
        raise ValueError("Invalid trace attachment list")
    artifact_ids, total = set(), 0
    for item in items:
        if (not isinstance(item, dict) or not {"artifact_id", "media_type", "size_bytes", "sha256"} <= item.keys()
                or len({"uri", "content_b64"} & item.keys()) != 1):
            raise ValueError("Invalid trace attachment")
        aid, size, sha = item["artifact_id"], item["size_bytes"], item["sha256"]
        if (not isinstance(aid, str) or aid in artifact_ids or not IDENTIFIER.fullmatch(aid)
                or type(size) is not int or not 0 <= size <= MAX_ATTACHMENT_BYTES
                or not isinstance(sha, str) or not HEX.fullmatch(sha)
                or not isinstance(item["media_type"], str) or not item["media_type"].strip()):
            raise ValueError("Invalid attachment identity, path, or size")
        if "uri" in item and item["uri"] != attachment_path(request_id, aid):
            raise ValueError("Invalid attachment URI")
        if "content_b64" in item and (size > MAX_INLINE_ATTACHMENT_BYTES or not isinstance(item["content_b64"], str)
                                     or len(item["content_b64"]) != 4 * ((size + 2) // 3)):
            raise ValueError("Invalid inline attachment size")
        artifact_ids.add(aid)
        total += size
    if total > MAX_ATTACHMENTS_BYTES:
        raise ValueError("Trace attachments exceed the run limit")
    return artifact_ids


def _validate_events(entries: list, spans: dict, artifact_ids: set[str]) -> None:
    previous = 0
    for event in entries:
        if (not isinstance(event, dict) or not {"seq", "span_id", "at", "type", "data"} <= event.keys()
                or type(event["seq"]) is not int or event["seq"] <= previous
                or not isinstance(event["span_id"], str) or event["span_id"] not in spans
                or not isinstance(event["type"], str) or not event["type"].strip() or not isinstance(event["data"], dict)):
            raise ValueError("Invalid trace event or sequence")
        _, start, end = spans[event["span_id"]]
        at = timestamp(event["at"])
        if at < start or end is not None and at > end:
            raise ValueError("Trace event lies outside its span")
        if "artifact_id" in event and (not isinstance(event["artifact_id"], str) or event["artifact_id"] not in artifact_ids):
            raise ValueError("Unknown artifact in trace event")
        previous = event["seq"]


def validate_content(value, artifact_ids):
    if not isinstance(value, dict):
        raise ValueError("Expected a normalized content object")
    kind = value.get("kind")
    if kind == "artifact" and value.get("artifact_id") in artifact_ids:
        return
    if kind == "inline" and "value" in value:
        return
    if kind in ("unavailable", "redacted") and isinstance(value.get("reason"), str) and value["reason"].strip():
        return
    raise ValueError("Invalid normalized content or artifact reference")


def _validate_resource_use(data: dict, activation: dict | None) -> None:
    resource_id = required_text(data, "resource_id")
    kind = required_text(data, "kind")
    signature = required_text(data, "digest")
    if not HEX.fullmatch(signature):
        raise ValueError("Invalid harness.used digest")
    if activation is not None:
        observations = activation.get("observations") if isinstance(activation, dict) else None
        observed = observations.get(resource_id) if isinstance(observations, dict) else None
        if not isinstance(observed, dict) or (observed.get("kind"), observed.get("digest")) != (kind, signature):
            raise ValueError("harness.used differs from activation observations")


def validate_calls(events: list, artifact_ids: set[str], activation: dict | None = None) -> None:
    requests, results, resource_calls = {}, set(), set()
    for event in events:
        kind, data = event["type"], event["data"]
        if kind in {"step.input", "step.output"}:
            validate_content(data.get("content"), artifact_ids)
        if kind == "harness.used":
            _validate_resource_use(data, activation)
            if "call_id" in data:
                resource_calls.add(required_text(data, "call_id"))
        if kind not in {"call.request", "call.result"}:
            continue
        call_id = data.get("call_id")
        identity = data.get("kind"), data.get("target")
        if (not isinstance(call_id, str) or not call_id or identity[0] not in {"model", "tool", "external_io"}
                or not isinstance(identity[1], str) or not identity[1]):
            raise ValueError("Invalid normalized call identity")
        if kind == "call.request":
            if call_id in requests:
                raise ValueError("Duplicate normalized call request")
            validate_content(data.get("input"), artifact_ids)
            requests[call_id] = identity
        else:
            if requests.get(call_id) != identity or call_id in results:
                raise ValueError("Normalized call result does not match its request")
            results.add(call_id)
            if data.get("state") == "completed":
                validate_content(data.get("output"), artifact_ids)
            elif (data.get("state") not in {"failed", "cancelled", "interrupted"}
                  or not isinstance(data.get("error"), dict)):
                raise ValueError("Invalid normalized call outcome")
    if requests.keys() != results or not resource_calls <= requests.keys():
        raise ValueError("Unpaired normalized call or unknown resource call reference")


def trace_feedback(raw: dict, event_types: tuple[str, ...]) -> tuple[dict, ...]:
    trace = raw.get("trace", {})
    if not event_types or not isinstance(trace, dict) or trace.get("format") not in (TRACE_FORMAT, CANONICAL_TRACE_FORMAT):
        return ()
    spans = {span["span_id"]: span["name"] for span in trace["spans"]}
    selected = []
    remaining = 8_000
    for event in reversed(trace["events"]):
        if event["type"] in event_types:
            item = {"type": "BusinessTraceEvent", "event_type": event["type"], "stage": spans[event["span_id"]],
                    "seq": event["seq"], "data": event["data"]}
            size = len(canonical(item))
            if size <= remaining:
                selected.append(item)
                remaining -= size
            if len(selected) == 24:
                break
    return tuple(reversed(selected))
