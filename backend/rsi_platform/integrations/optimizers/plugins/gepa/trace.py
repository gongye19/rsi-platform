"""Project causal and diagnostic evidence for a GEPA resource from the run record."""
from rsi_platform.protocols.model import canonical
from rsi_platform.protocols.trace import CANONICAL_TRACE_FORMAT


def component_feedback(record):
    trace = record.get("trace", {})
    if not isinstance(trace, dict) or trace.get("format") != CANONICAL_TRACE_FORMAT:
        return {}
    events = trace["events"]
    uses = {}
    for event in events:
        if event["type"] == "harness.used":
            uses.setdefault(event["data"]["resource_id"], []).append(event)
    projected = {resource_id: _project(events, observed) for resource_id, observed in uses.items()}
    if any(event["type"] == "call.request" and event["data"].get("kind") == "model" for event in events):
        activation = trace.get("activation") or {}
        for resource_id in activation.get("observations", {}):
            projected.setdefault(resource_id, [{"type": "harness.usage_unknown", "data": {"resource_id": resource_id}}])
    return projected


def _project(events, observed):
    calls = {item["data"].get("call_id") for item in observed} - {None}
    related = {item["data"]["call_id"] for item in events if item["type"] == "call.request"
               and item["data"].get("requested_by_call_id") in calls}
    steps = [item for item in events if item["type"] in {"step.input", "step.output"}]
    selected, remaining = [], 8_000
    priority = [*observed,
                *(item for item in events if item["type"] == "call.result"
                  and item["data"].get("call_id") in related | calls),
                *(item for item in events if item["type"] == "call.request"
                  and item["data"].get("call_id") in related),
                *steps,
                *(item for item in events if item["type"] == "call.request" and item["data"].get("call_id") in calls)]
    for event in priority:
        detail = {key: event[key] for key in ("seq", "span_id", "type", "data")}
        if event["type"] == "call.request" and event["data"].get("kind") == "model":
            detail["data"] = {key: event["data"][key] for key in ("call_id", "kind", "target", "provider", "model")
                              if key in event["data"]}
        size = len(canonical(detail))
        if size <= remaining:
            selected.append(detail)
            remaining -= size
        if len(selected) == 24:
            break
    selected.sort(key=lambda event: event["seq"])
    if len(selected) < len(priority):
        selected.append({"type": "projection.truncated", "data": {"omitted_events": len(priority) - len(selected)}})
    return selected
