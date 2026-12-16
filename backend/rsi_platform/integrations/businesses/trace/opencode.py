"""Read OpenCode tool events and model exchanges from verified run attachments."""
from __future__ import annotations

import json
from datetime import datetime, timezone

from rsi_platform.protocols.trace import timestamp


def _records(trace, attachments, artifact_id):
    item = next((item for item in trace["attachments"] if item["artifact_id"] == artifact_id), None)
    return [json.loads(line) for line in attachments[item["sha256"]].splitlines() if line.strip()] if item else []


def _at(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat()


def _body(parts):
    if isinstance(parts, dict):
        parts = [parts]
    text, calls, finish = [], {}, None
    for chunk in parts or []:
        for choice in chunk.get("choices") or []:
            # Providers send explicit nulls for an absent delta, message or tool call list.
            message = choice.get("delta") or choice.get("message") or {}
            if isinstance(message.get("content"), str):
                text.append(message["content"])
            finish = choice.get("finish_reason") or finish
            for tool in message.get("tool_calls") or []:
                call = calls.setdefault(tool.get("index", len(calls)), {"name": "", "arguments": ""})
                if tool.get("id"):
                    call["tool_call_id"] = tool["id"]
                function = tool.get("function") or {}
                call["name"] += function.get("name") or ""
                call["arguments"] += function.get("arguments") or ""
    for call in calls.values():
        try:
            call["arguments"] = json.loads(call["arguments"])
        except ValueError:
            pass  # Preserve provider text when it is not valid JSON.
    return {"text": "".join(text), "tool_calls": list(calls.values())}, finish


def _parameters(request):
    return {name: request[name] for name in ("temperature", "top_p", "max_tokens", "max_completion_tokens",
                                             "tool_choice", "reasoning_effort", "thinking", "response_format") if name in request}


def _usage(usage):
    if not isinstance(usage, dict):
        return None
    normalized = {key: usage.get(key, usage.get(alternate)) for key, alternate in (
        ("input_tokens", "prompt_tokens"), ("output_tokens", "completion_tokens"), ("total_tokens", "total_tokens"),
    )}
    inputs, outputs = normalized["input_tokens"], normalized["output_tokens"]
    if normalized["total_tokens"] is None and type(inputs) is int and type(outputs) is int:
        normalized["total_tokens"] = inputs + outputs
    return normalized


def opencode_events(trace, attachments, receipt, candidate):
    """Return additional spans/events based on source contents, not on inferred calls."""
    runtime = next((span for span in trace["spans"] if span["kind"] == "runtime"), None)
    if runtime is None:
        return [], [], False, False
    model_rows = _records(trace, attachments, "model-exchanges")
    tool_rows = _records(trace, attachments, "opencode-events")
    spans, events, requested_by = [], [], {}
    session = receipt["session_id"] if receipt else runtime.get("attributes", {}).get("session_id")
    start, end = timestamp(runtime["started_at"]), timestamp(runtime["ended_at"]) if runtime["ended_at"] else None
    span_ids = {span["span_id"] for span in trace["spans"]}

    def add(kind, call_id, started, ended, target, status, input_data, result_data):
        span_id = "capture-" + call_id
        if span_id in span_ids or timestamp(ended) < timestamp(started):
            raise ValueError("Duplicate OpenCode invocation or invalid call interval")
        span_ids.add(span_id)
        first, last = timestamp(started), timestamp(ended)
        # The v1 trace's business markers may be recorded just outside a subprocess's lifetime.
        if end is not None:
            first, last = min(first, end), min(last, end)
        first, last = max(start, first), max(start, last)
        first, last = first.isoformat(), last.isoformat()
        common = {"call_id": call_id, "kind": kind, "target": target}
        spans.append({"span_id": span_id, "parent_span_id": runtime["span_id"], "name": target, "kind": kind,
                      "started_at": first, "ended_at": last, "status": status})
        events.extend([
            {"span_id": span_id, "at": first, "type": "call.request", "data": {**common, **input_data}},
            {"span_id": span_id, "at": last, "type": "call.result",
             "data": {**common, "state": status, "duration_ms": round((timestamp(ended) - timestamp(started)).total_seconds() * 1000),
                      **result_data}},
        ])
        return span_id, first

    for row in model_rows:
        if row["request_id"] != trace["request_id"] or (
                session is not None and row.get("session_id") not in {None, session}):
            raise ValueError("OpenCode model exchange belongs to a different request or session")
        request = row["request"]
        call_id = f"model-{row['call_index']}"
        provider = row["provider"]
        model = request["model"]
        messages = request.get("messages", [])
        content = {key: request[key] for key in ("messages", "tools", "instructions") if key in request}
        reply, finish = _body(row.get("response"))
        status = "completed" if row["complete"] else "failed"
        outcome = {"usage": _usage(row.get("usage"))}
        if status == "completed":
            outcome["output"] = {"kind": "inline", "value": reply}
        else:
            outcome["error"] = {"code": row.get("failure_kind") or "provider_error",
                                "message": f"Model request did not complete (HTTP {row.get('upstream_status')})"}
        if finish:
            outcome["finish_reason"] = finish
        span_id, at = add("model", call_id, _at(row["started_at"]), _at(row["ended_at"]), model, status,
                          {"provider": provider, "model": model, "input": {"kind": "inline", "value": content},
                           "parameters": _parameters(request)}, outcome)
        for call in reply["tool_calls"]:
            if call.get("tool_call_id"):
                requested_by[call["tool_call_id"]] = call_id
        if receipt and row.get("session_id") == session:
            _record_uses(events, receipt, candidate, messages, span_id, at, call_id)

    native_tools = [row for row in tool_rows if row["type"] == "tool_use"]
    for row in native_tools:
        part = row["part"]
        if session is not None and part["sessionID"] != session:
            raise ValueError("OpenCode tool event belongs to a different session")
        state, native_id = part["state"], part["callID"]
        status = "completed" if state["status"] == "completed" else "failed"
        request = {"input": {"kind": "inline", "value": state["input"]}, "tool_call_id": native_id}
        if native_id in requested_by:
            request["requested_by_call_id"] = requested_by[native_id]
        outcome = ({"output": {"kind": "inline", "value": state["output"]}} if status == "completed"
                   else {"error": {"code": "tool_error", "message": state["error"]}})
        add("tool", "tool-" + native_id, _at(state["time"]["start"] / 1000), _at(state["time"]["end"] / 1000),
            part["tool"], status, request, outcome)
    return spans, events, bool(model_rows), bool(native_tools)


def _record_uses(events, receipt, candidate, messages, span_id, at, call_id):
    system_parts = []
    for message in messages:
        if message["role"] in {"system", "developer"}:
            content = message.get("content")
            if isinstance(content, str):
                system_parts.append(content)
            elif isinstance(content, list):
                system_parts.extend(part["text"] for part in content if isinstance(part, dict) and isinstance(part.get("text"), str))
    for item in candidate.native.get("selection", []):
        if item["component"] != "instructions_rules" or item["selector"]:
            continue
        text = candidate.native["files"].get(item["path"], "").strip()
        evidence = receipt["activation_evidence"]["observations"].get(item["id"])
        if text and evidence and any(text in actual for actual in system_parts):
            events.append({"span_id": span_id, "at": at, "type": "harness.used",
                           "data": {"resource_id": item["id"], "call_id": call_id, **evidence}})
