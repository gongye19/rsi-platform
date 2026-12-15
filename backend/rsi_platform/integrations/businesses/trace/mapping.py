"""Normalize a verified HTTP source response before archiving or projection."""
from __future__ import annotations

import json

from rsi_platform.integrations.businesses.trace.opencode import opencode_events
from rsi_platform.protocols.model import canonical
from rsi_platform.protocols.trace import CANONICAL_TRACE_FORMAT, TRACE_FORMAT, timestamp


def _availability(*entries):
    relevant = [entry for entry in entries if entry["status"] != "not_applicable"]
    if not relevant:
        return {"status": "not_applicable"}
    if all(entry["status"] == "captured" for entry in relevant):
        return {"status": "captured"}
    status = "unavailable" if all(entry["status"] == "unavailable" for entry in relevant) else "partial"
    return {"status": status, "reason": "; ".join(dict.fromkeys(entry["reason"] for entry in relevant if "reason" in entry))}


def normalize_terminal(raw, attachments, candidate, *, mapping_error=None):
    trace = raw["trace"]
    if trace["format"] == CANONICAL_TRACE_FORMAT:
        return raw
    if trace["format"] != TRACE_FORMAT:
        raise ValueError("Unsupported business trace source")
    receipt = raw.get("receipt")
    spans, events, models, tools = [], [], False, False
    if candidate.binding.family == "opencode" and mapping_error is None:
        spans, events, models, tools = opencode_events(trace, attachments, receipt, candidate)
    original = trace["coverage"]
    coverage = {"run": original["business"], "model": original["model"],
                "execution": _availability(original["runtime"], original["tools"], original["external_io"]),
                "artifacts": original["artifacts"]}
    if models:
        omitted = {"model.request", "model.response"}
    else:
        omitted = set()
        if coverage["model"]["status"] == "captured":
            coverage["model"] = {"status": "partial", "reason": "Legacy source did not provide complete model exchanges"}
    if tools:
        omitted.add("tool.completed")
    elif original["tools"]["status"] == "captured":
        coverage["execution"] = {"status": "partial", "reason": "Legacy source recorded tool summaries without native execution intervals"}
    usage = raw.get("usage", {})
    if models:
        measured = [event["data"]["usage"] or {} for event in events if event["type"] == "call.result"
                    and event["data"]["kind"] == "model"]
        usage = {key: _total(measured, key) for key in ("input_tokens", "output_tokens", "total_tokens")}
    source = {"format": trace["format"], "coverage": original}
    if mapping_error is not None:
        source.update(mapping_error=mapping_error, events=trace["events"])
        events = []
        for category in ("model", "execution"):
            coverage[category] = {"status": "unavailable", "reason": "Could not map raw evidence; source was retained"}
    else:
        source["events"] = [event for event in trace["events"] if event["type"] in omitted]
        if "output_media_type" in raw:
            source["output_media_type"] = raw["output_media_type"]
        events = [*_runtime_starts(trace, candidate.binding),
                  *(event.copy() for event in trace["events"] if event["type"] not in omitted), *events]
        for event in trace["events"]:
            if event["type"] in {"business.input", "business.output"}:
                key = "task" if event["type"] == "business.input" else "output"
                value = event["data"].get(key, event["data"].get("text"))
                if value is not None:
                    events.append({**event, "type": "step.input" if key == "task" else "step.output",
                                   "data": {"content": {"kind": "inline", "value": value}}})
    events.sort(key=lambda item: timestamp(item["at"]))
    for seq, event in enumerate(events, 1):
        event["seq"] = seq
    trace = {**trace, "format": CANONICAL_TRACE_FORMAT, "spans": [*trace["spans"], *spans],
             "events": events, "coverage": coverage, "activation": receipt["activation_evidence"] if receipt else None}
    trace["extensions"] = {**trace.get("extensions", {}), "rsi.source": source}
    output = raw.get("output")
    if isinstance(output, str):
        media = raw.get("output_media_type", "text/plain")
        value = json.loads(output) if media == "application/json" else output
        output = {"media_type": media, "content": {"kind": "inline", "value": value}}
    normalized = {key: value for key, value in raw.items() if key != "output_media_type"}
    return {**normalized, "output": output, "receipt": receipt, "error": raw.get("error"), "trace": trace, "usage": usage}


def _runtime_starts(trace, binding):
    recorded = {event["span_id"] for event in trace["events"] if event["type"] == "runtime.started"}
    for span in trace["spans"]:
        attrs = span.get("attributes", {})
        if span["kind"] != "runtime" or span["span_id"] in recorded or attrs.get("runtime_id") != binding.runtime_id:
            continue
        identity = {key: attrs[key] for key in ("session_id", "parent_session_id", "agent_id") if attrs.get(key)}
        yield {"span_id": span["span_id"], "at": span["started_at"], "type": "runtime.started",
               "data": {**identity, "runtime_id": binding.runtime_id,
                        "family": binding.family, "runtime_version": binding.runtime_version}}


def _total(measured, key):
    values = [item.get(key) for item in measured]
    return sum(values) if values and all(type(value) is int and value >= 0 for value in values) else None


def scoring_output(output, trace, attachments):
    if isinstance(output, str):
        return output
    if not isinstance(output, dict) or not isinstance(output.get("media_type"), str):
        raise ValueError("Invalid business output")
    content = output["content"]
    if content["kind"] == "inline":
        value = content["value"]
        return value if isinstance(value, str) else canonical(value).decode()
    if content["kind"] == "artifact":
        if output["media_type"].startswith("text/") or output["media_type"] == "application/json":
            ref = next(item for item in trace["attachments"] if item["artifact_id"] == content["artifact_id"])
            return attachments[ref["sha256"]].decode("utf-8")
        return canonical(content).decode()
    raise ValueError("Completed business output must be inline or an artifact")
