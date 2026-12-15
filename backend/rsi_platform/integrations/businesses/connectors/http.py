"""Execute business tasks over HTTP and verify their activation receipts."""
from __future__ import annotations

import json
import time
from dataclasses import replace
from urllib.parse import quote

from rsi_platform.integrations.businesses.trace.attachments import collect_attachments
from rsi_platform.integrations.businesses.trace.receipts import locked_receipt, verify_bundle_receipt
from rsi_platform.integrations.businesses.trace.mapping import normalize_terminal, scoring_output
from rsi_platform.infrastructure.http import HttpFailure, JsonHttp, connection
from rsi_platform.integrations.harnesses.bundle import NativeBundle
from rsi_platform.integrations.harnesses.registry import (
    PERSONA_PROTOCOL,
    SKILL_PROTOCOL,
    SKILL_SLOT,
)
from rsi_platform.integrations.harnesses.legacy.runtime import (
    DshTextRow,
    LockedTextSlot,
    NativePrompt,
    OpenCodeRules,
)
from rsi_platform.integrations.harnesses.git_manifest import GitDelivery
from rsi_platform.protocols.model import (
    BusinessResult,
    BusinessRunFailed,
    Candidate,
    InfrastructureError,
    digest,
)
from rsi_platform.protocols.trace import (
    CANONICAL_TRACE_FORMAT,
    TRACE_FORMAT,
    validate_content,
    validate_run_request,
    validate_trace,
)
from rsi_platform.protocols.validation import check_fields, require


class HttpBusinessEndpoint:
    def __init__(self, config: dict):
        self.http = connection(config)

    def capabilities(self, timeout: float) -> dict:
        return self.http.request("/v1/capabilities", deadline=time.monotonic() + timeout)

    def runner(self, adapter: NativeBundle, timeout: float, poll: float, *, unified_trace: bool) -> LockedBusiness:
        return LockedBusiness(self.http, adapter, timeout, poll, unified_trace=unified_trace)


def _wait(deadline: float, interval: float) -> None:
    delay = min(interval, deadline - time.monotonic())
    if delay <= 0:
        raise InfrastructureError("Remote job deadline expired")
    time.sleep(delay)


def submit_and_wait(http: JsonHttp, create: str, status_path: str, body: dict, deadline: float, interval: float,
                    *, return_failure: bool = False) -> dict:
    request_id = body["request_id"]
    for attempt in range(3):
        try:
            response = http.request(create, body=body, deadline=deadline)
            check_fields(response, {"request_id": request_id})
            break
        except HttpFailure as exc:
            if exc.status not in {None, 429, 502, 503, 504} or attempt == 2:
                raise
            _wait(deadline, interval * (attempt + 1))

    while True:
        try:
            status = http.request(status_path, deadline=deadline)
        except HttpFailure as exc:
            if exc.status not in {None, 429, 502, 503, 504}:
                raise
            _wait(deadline, interval)
            continue
        check_fields(status, {"request_id": request_id})
        state = status.get("state")
        if state == "completed" or return_failure and state in {"failed", "cancelled", "interrupted"}:
            return status
        if state not in {"queued", "running"}:
            raise InfrastructureError(f"Remote task did not complete ({state})")
        _wait(deadline, interval)


def _system_text(trace: dict):
    calls = trace.get("api_calls")
    if not isinstance(calls, list):
        return
    for call in calls:
        if not isinstance(call, dict) or call.get("request_id") != trace.get("request_id") or call.get("session_id") != trace.get("session_id"):
            continue
        request = call.get("request", {})
        if not isinstance(request, dict):
            continue
        for message in request.get("messages", []):
            if not isinstance(message, dict) or message.get("role") not in {"system", "developer"}:
                continue
            content = message.get("content")
            if isinstance(content, str):
                yield content
            elif isinstance(content, list):
                yield "\n".join(part["text"] for part in content if isinstance(part, dict)
                                and part.get("type") == "text" and isinstance(part.get("text"), str))


def _result(raw: dict, output: str, evidence: dict) -> BusinessResult:
    if not isinstance(output, str):
        raise InfrastructureError("Remote task output must be a string")
    usage = raw.get("usage", {})
    if not isinstance(usage, dict):
        raise InfrastructureError("Remote usage must be an object")
    tokens = usage.get("total_tokens")
    if tokens is not None and (type(tokens) is not int or tokens < 0):
        raise InfrastructureError("Remote total_tokens is invalid")
    return BusinessResult(output, evidence, {"total_tokens": tokens}, raw)


class OpenCodeBusiness:
    def __init__(self, http: JsonHttp, adapter: OpenCodeRules, timeout: float, poll: float):
        self.http, self.adapter, self.timeout, self.poll = http, adapter, timeout, poll

    def run(self, candidate: Candidate, task: dict, request_id: str, split: str) -> BusinessResult:
        deadline = time.monotonic() + self.timeout
        version = candidate.id
        text = self.adapter.text(candidate)
        payload = {"request_id": request_id, "harness_version": version, "harness_files": candidate.native,
                   "harness_digest": candidate.native_digest, "task": task,
                   "scope": "TEST" if split in {"val", "sealed", "replay"} else "TRAIN",
                   "component_policy": {"effective_allowed": ["instructions_rules"]}}
        status = submit_and_wait(self.http, "/solve", f"/requests/{request_id}", payload, deadline, self.poll)
        session = status.get("session_id")
        require(isinstance(session, str) and bool(session), "OpenCode completion has no session")
        trace = self.http.request(f"/traces/{request_id}/{quote(session, safe='')}", deadline=deadline)
        check_fields(trace, {"request_id": request_id, "session_id": session, "harness_version": version,
                            "harness_digest": candidate.native_digest, "opencode_version": candidate.binding.runtime_version,
                            "component_protocol": candidate.binding.protocol})
        require(any(text.strip() in actual for actual in _system_text(trace)),
                "OpenCode candidate was not seen in a model system/developer request for this session")
        return _result(trace, trace.get("answer"), {"session_id": session, "slot": candidate.binding.slot,
                       "activation": "model_visible", "runtime_version": trace["opencode_version"]})


class DshBusiness:
    def __init__(self, http: JsonHttp, adapter: DshTextRow, timeout: float, poll: float):
        self.http, self.adapter, self.timeout, self.poll = http, adapter, timeout, poll

    def run(self, candidate: Candidate, task: dict, request_id: str, split: str) -> BusinessResult:
        return self._run(candidate, task, request_id, delivery=None)

    def run_git(self, candidate: Candidate, task: dict, request_id: str, delivery: GitDelivery) -> BusinessResult:
        return self._run(candidate, task, request_id, delivery=delivery)

    def _run(self, candidate: Candidate, task: dict, request_id: str, *, delivery: GitDelivery | None) -> BusinessResult:
        text = self.adapter.text(candidate)
        body = {"request_id": request_id, "task": task}
        if delivery is None:
            body["candidate"] = candidate.record()
        else:
            body["harness_ref"] = delivery.reference(candidate.id)
        result = submit_and_wait(self.http, "/v1/runs", f"/v1/runs/{request_id}", body,
                                 time.monotonic() + self.timeout, self.poll)
        receipt = result.get("receipt")
        require(isinstance(receipt, dict), "Missing DSH receipt")
        check_fields(receipt, {"request_id": request_id, "candidate_id": candidate.id,
                               "native_digest": candidate.native_digest, "runtime_version": candidate.binding.runtime_version,
                               "runtime_id": candidate.binding.runtime_id, "protocol": candidate.binding.protocol,
                               "business_revision": candidate.binding.business_revision, "profile": self.adapter.profile,
                               "slot": candidate.binding.slot, "effective_row": candidate.native["full_row"]})
        if delivery is not None:
            check_fields(receipt, delivery.reference(candidate.id))
        evidence = receipt.get("activation_evidence")
        require(isinstance(evidence, dict), "Missing DSH execution evidence")
        trace = result.get("trace")
        require(isinstance(trace, list), "Missing DSH trace")
        check_fields(evidence, {"kind": "model_visible", "slot": candidate.binding.slot,
                                "text_digest": digest(text), "request_id": request_id})
        event_id = evidence.get("event_id")
        require(isinstance(event_id, str) and bool(event_id) and any(isinstance(event, dict)
                    and all(event.get(k) == v for k, v in evidence.items()) for event in trace),
                "Missing matching DSH execution trace event")
        return _result(result, result.get("output"), {"slot": candidate.binding.slot, "activation": "model_visible",
                       "runtime_version": receipt["runtime_version"], "event_id": event_id})


class LockedBusiness:
    def __init__(self, http: JsonHttp, adapter: LockedTextSlot | NativeBundle, timeout: float, poll: float,
                 *, unified_trace: bool = False):
        self.http, self.adapter, self.timeout, self.poll = http, adapter, timeout, poll
        self.unified_trace = unified_trace

    def run(self, candidate: Candidate, task: dict, request_id: str, split: str) -> BusinessResult:
        return self._run(candidate, task, request_id, None)

    def run_git(self, candidate: Candidate, task: dict, request_id: str, delivery: GitDelivery) -> BusinessResult:
        return self._run(candidate, task, request_id, delivery)

    def run_bundle(self, candidate: Candidate, task: dict, request_id: str, delivery: GitDelivery, upload: dict) -> BusinessResult:
        return self._run(candidate, task, request_id, delivery, upload=upload)

    def _run(self, candidate: Candidate, task: dict, request_id: str, delivery: GitDelivery | None,
             *, upload: dict | None = None) -> BusinessResult:
        bundle = isinstance(self.adapter, NativeBundle)
        if bundle:
            self.adapter.verify(candidate)
            body_text = None
        else:
            body_text = self.adapter.text(candidate)
        body = {"request_id": request_id, "task": task}
        if upload is not None:
            body["harness_bundle"] = upload
            validate_run_request(body, experiment=True)
        elif delivery is None:
            body["candidate"] = candidate.record()
        else:
            body["harness_ref"] = delivery.reference(candidate.id)
        deadline = time.monotonic() + self.timeout
        result = submit_and_wait(self.http, "/v1/runs", f"/v1/runs/{request_id}", body, deadline, self.poll,
                                 return_failure=self.unified_trace)
        if result["state"] != "completed":
            error = result.get("error")
            if not isinstance(error, dict):
                raise InfrastructureError("Missing business error in terminal response")
            receipt = None
            if bundle and result.get("receipt") is not None:
                receipt, _ = verify_bundle_receipt(result, candidate, self.adapter, request_id, delivery)
            attachments = self._trace_attachments(result, request_id, receipt, deadline, error=error)
            try:
                normalized = self._normalize(result, attachments, candidate, request_id)
            except InfrastructureError as exc:
                normalized = normalize_terminal(result, attachments, candidate, mapping_error=str(exc))
            raise BusinessRunFailed(normalized, attachments)
        if bundle:
            receipt, evidence = verify_bundle_receipt(result, candidate, self.adapter, request_id, delivery)
            attachments = self._trace_attachments(result, request_id, receipt, deadline)
            result = self._normalize(result, attachments, candidate, request_id)
            try:
                output = scoring_output(result.get("output"), result.get("trace"), attachments)
            except (KeyError, TypeError, ValueError) as exc:
                raise InfrastructureError(f"Invalid business output: {exc}") from exc
            return replace(_result(result, output, evidence), attachments=attachments)
        receipt, evidence = locked_receipt(result, candidate, self.adapter.lock, request_id, delivery)
        session = receipt["session_id"]
        check_fields(evidence, {"kind": self.adapter.component.evidence, "request_id": request_id, "session_id": session,
                                "slot": candidate.binding.slot,
                                "content_digest": digest(candidate.native["content"]), "body_digest": digest(body_text)})
        trace = result.get("trace")
        require(isinstance(trace, dict) and trace.get("activation") == evidence, "Activation missing from trace")
        calls = trace.get("model_calls")
        model_request = evidence.get("model_request_digest")
        require(isinstance(calls, list) and isinstance(model_request, str), "Missing model request trace")
        source = evidence.get("source")
        require(isinstance(source, str) and source.replace("\\", "/").endswith("/" + candidate.binding.slot),
                "The native file source does not match the bound slot")
        matching = [call for call in calls if isinstance(call, dict) and call.get("digest") == model_request]
        if candidate.binding.protocol == SKILL_PROTOCOL:
            self._verify_skill(candidate, body_text, evidence, matching)
        else:
            self._verify_prompt(candidate, body_text, evidence, matching)
        return _result(result, result.get("output"), evidence)

    def _trace_attachments(self, result: dict, request_id: str, receipt: dict | None, deadline: float,
                           *, error: dict | None = None) -> dict[str, bytes]:
        trace = result.get("trace")
        if not self.unified_trace and (not isinstance(trace, dict) or trace.get("format") not in (TRACE_FORMAT, CANONICAL_TRACE_FORMAT)):
            return {}
        try:
            validate_trace(trace, request_id, receipt=receipt, error=error)
        except (KeyError, TypeError, ValueError) as exc:
            raise InfrastructureError(f"Invalid business trace: {exc}") from exc
        return collect_attachments(self.http, trace, deadline=deadline)

    @staticmethod
    def _normalize(result, attachments, candidate, request_id):
        trace = result.get("trace")
        if not isinstance(trace, dict) or trace.get("format") not in (TRACE_FORMAT, CANONICAL_TRACE_FORMAT):
            return result  # A historical bundle replay can still have its original source payload.
        try:
            normalized = normalize_terminal(result, attachments, candidate)
            validate_trace(normalized["trace"], request_id, receipt=normalized.get("receipt"),
                           error=normalized.get("error"))
            if normalized["state"] == "completed":
                artifact_ids = {item["artifact_id"] for item in normalized["trace"]["attachments"]}
                validate_content(normalized["output"]["content"], artifact_ids)
                if normalized.get("error") is not None:
                    raise ValueError("Completed normalized run contains an error")
            elif normalized.get("output") is not None:
                raise ValueError("Failed normalized run contains a final output")
            return normalized
        except (KeyError, TypeError, ValueError, OverflowError, OSError) as exc:
            raise InfrastructureError(f"Could not map business trace: {exc}") from exc

    def _verify_skill(self, candidate: Candidate, text: str, evidence: dict, calls: list[dict]) -> None:
        check_fields(evidence, {"skill_id": SKILL_SLOT.fullmatch(candidate.binding.slot)[1]})
        source = evidence["source"]
        parent = source[:max(source.rfind("/"), source.rfind("\\"))]
        require(any(call.get("tool_call_id") == evidence.get("tool_call_id") and isinstance(call.get("tool_result"), str)
                    and isinstance(call.get("skill_arguments"), list)
                    and self.adapter.component.tool_argument in call["skill_arguments"]
                    and parent in call["tool_result"] and text.strip() in call["tool_result"] for call in calls),
                "Candidate skill body was not observed in the model's tool result")

    def _verify_prompt(self, candidate: Candidate, text: str, evidence: dict, calls: list[dict]) -> None:
        require(isinstance(self.adapter, NativePrompt), "Expected a native prompt adapter")
        check_fields(evidence, {"loader": self.adapter.component.loader})
        if self.adapter.agent is not None:
            check_fields(evidence, {"observed_agent": self.adapter.agent})
        if candidate.binding.protocol == PERSONA_PROTOCOL:
            check_fields(evidence, {"effective_row": json.loads(candidate.native["content"])[0]})
        require(any(call.get("invoice_request") is True and isinstance(call.get("system_text"), str)
                    and text.strip() in call["system_text"] for call in calls),
                "Candidate prompt was not observed in the model's system/developer instructions")
