"""Execute business tasks over HTTP and verify their activation receipts."""
from __future__ import annotations

import time
from dataclasses import replace

from rsi_platform.infrastructure.http import TRANSIENT_STATUSES, HttpFailure, JsonHttp, connection, request_with_retry
from rsi_platform.integrations.businesses.trace.attachments import collect_attachments
from rsi_platform.integrations.businesses.trace.mapping import normalize_terminal
from rsi_platform.integrations.businesses.trace.receipts import verify_bundle_receipt
from rsi_platform.integrations.harnesses.bundle import NativeBundle
from rsi_platform.protocols.diagnostics import step
from rsi_platform.protocols.model import BusinessResult, BusinessRunFailed, Candidate, InfrastructureError, canonical
from rsi_platform.protocols.trace import validate_content, validate_run_request, validate_trace
from rsi_platform.protocols.validation import check_fields

_TERMINAL_FAILURES = {"failed", "cancelled", "interrupted"}


class HttpBusinessEndpoint:
    def __init__(self, config: dict):
        self.http = connection(config)

    def capabilities(self, timeout: float) -> dict:
        return self.http.request("/v1/capabilities", deadline=time.monotonic() + timeout)

    def runner(self, native_bundle: NativeBundle, timeout: float, poll: float) -> HttpBundleRunner:
        return HttpBundleRunner(self.http, native_bundle, timeout, poll)


def _wait(deadline: float, interval: float) -> None:
    delay = min(interval, deadline - time.monotonic())
    if delay <= 0:
        raise InfrastructureError("Remote job deadline expired")
    time.sleep(delay)


def submit_and_wait(http: JsonHttp, create: str, status_path: str, body: dict, deadline: float, interval: float,
                    *, version_id: int | None = None) -> dict:
    """Submit one run and poll it to a terminal state, returning failed runs with their evidence."""
    request_id = body["request_id"]
    with step("提交业务任务", "检查 POST /v1/runs、鉴权与请求 ID。重复提交应返回同一任务。"):
        headers = {"X-Platform-Version-Id": str(version_id)} if version_id is not None else {}
        response = request_with_retry(http, create, body=body, deadline=deadline, headers=headers,
                                      pause=lambda attempt, _exc: _wait(deadline, interval * (attempt + 1)))
        check_fields(response, {"request_id": request_id})

    while True:
        with step("查询业务任务", "检查 GET /v1/runs/{request_id} 的可用性和业务超时设置。"):
            try:
                status = http.request(status_path, deadline=deadline)
            except HttpFailure as exc:
                if exc.status not in TRANSIENT_STATUSES:
                    raise
                if time.monotonic() + interval >= deadline:
                    raise InfrastructureError(f"Remote job deadline expired. Last failure: {exc}") from exc
                _wait(deadline, interval)
                continue
            check_fields(status, {"request_id": request_id})
            state = status.get("state")
            if state == "completed" or state in _TERMINAL_FAILURES:
                return status
            if state not in {"queued", "running"}:
                raise InfrastructureError(f"Remote task did not complete ({state})")
            _wait(deadline, interval)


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


def scoring_output(output, trace, attachments) -> str:
    """The text a grader scores: the inline value, or the text artifact the output points to."""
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


class HttpBundleRunner:
    """Upload one native candidate per request and check that the business loaded exactly that candidate."""

    def __init__(self, http: JsonHttp, native_bundle: NativeBundle, timeout: float, poll: float):
        self.http, self.native_bundle, self.timeout, self.poll = http, native_bundle, timeout, poll

    def run_bundle(self, candidate: Candidate, task: dict, request_id: str,
                   upload: dict, *, version_id: int | None = None) -> BusinessResult:
        self.native_bundle.verify(candidate)
        body = {"request_id": request_id, "task": task, "harness_bundle": upload}
        validate_run_request(body, experiment=True)
        deadline = time.monotonic() + self.timeout
        result = submit_and_wait(self.http, "/v1/runs", f"/v1/runs/{request_id}", body, deadline, self.poll,
                                 version_id=version_id)
        if result["state"] != "completed":
            raise self._failure(result, candidate, request_id, deadline)
        with step("核对候选加载回执", "核对候选 ID、资源摘要、运行时和实际加载证据。"):
            receipt, evidence = verify_bundle_receipt(result, candidate, self.native_bundle, request_id)
        with step("读取 Trace 和附件", "检查 Trace 格式、附件地址、大小及摘要。"):
            attachments = self._trace_attachments(result, request_id, receipt, deadline)
            result = self._normalize(result, attachments, candidate, request_id)
        try:
            output = scoring_output(result.get("output"), result.get("trace"), attachments)
        except (KeyError, TypeError, ValueError) as exc:
            raise InfrastructureError(f"Invalid business output: {exc}") from exc
        return replace(_result(result, output, evidence), attachments=attachments)

    def _failure(self, result: dict, candidate: Candidate, request_id: str,
                 deadline: float) -> BusinessRunFailed:
        error = result.get("error")
        if not isinstance(error, dict):
            raise InfrastructureError("Missing business error in terminal response")
        receipt = None
        if result.get("receipt") is not None:
            receipt, _ = verify_bundle_receipt(result, candidate, self.native_bundle, request_id)
        attachments = self._trace_attachments(result, request_id, receipt, deadline, error=error)
        try:
            normalized = self._normalize(result, attachments, candidate, request_id)
        except InfrastructureError as exc:
            # Keep the source evidence when it cannot be mapped, so the failed trial stays inspectable.
            normalized = normalize_terminal(result, attachments, candidate, mapping_error=str(exc))
        return BusinessRunFailed(normalized, attachments)

    def _trace_attachments(self, result: dict, request_id: str, receipt: dict | None, deadline: float,
                           *, error: dict | None = None) -> dict[str, bytes]:
        trace = result.get("trace")
        if not isinstance(trace, dict):
            raise InfrastructureError("Invalid business trace: expected an object")
        try:
            validate_trace(trace, request_id, receipt=receipt, error=error)
        except (KeyError, TypeError, ValueError) as exc:
            raise InfrastructureError(f"Invalid business trace: {exc}") from exc
        return collect_attachments(self.http, trace, deadline=deadline)

    @staticmethod
    def _normalize(result, attachments, candidate, request_id):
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
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError, OSError) as exc:
            raise InfrastructureError(f"Could not map business trace: {exc}") from exc
