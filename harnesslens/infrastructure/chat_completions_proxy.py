"""HarnessLens pass-through logging proxy for Chat Completions and Responses.

OpenCode talks the OpenAI-compatible Chat Completions API, so unlike the codex
(Responses) and claude (Anthropic) proxies this one does NO format translation —
it forwards each request verbatim to https://api.deepseek.com/v1 and relays the
response (streaming SSE or buffered JSON) back unchanged. Its sole job is to
RECORD, for every API call, the COMPLETE request the model saw (system prompt +
all messages + tool definitions) plus the assembled response and usage, so the
true model-visible context — AFTER opencode's native skill loading and plugin
post-processing of tool returns — is captured at the ground-truth boundary.

One proxy is started per isolated HarnessLens call and writes
`<trial>/api_calls.jsonl` (one JSON object per upstream call), so attribution to
(run, cell, version, task, trial) is structural (the file path) and call_index is
a clean per-trial monotonic counter.

Role tagging: the tau² user-simulator is pointed at base url `.../usersim/v1`, so
requests whose path begins with `/usersim` are logged with role="user_sim" (and
the `/usersim` prefix is stripped before forwarding); everything else is the
agent (role="agent").
"""

import http.server
import fcntl
import json
import os
from pathlib import Path
import random
import signal
import socketserver
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

from harnesslens.core.artifacts import read_json
from harnesslens.infrastructure.provider_account import (
    OUTCOME as ACCOUNT_ERROR, account_error_code, record_account_error,
)

KEY = ""
LOG_FILE = None
AGENT_SEED = None
LOGGER_VERSION = "atomic-flock-v1"

_call_counter = 0
_counter_lock = threading.Lock()
_log_lock = threading.Lock()
_active_requests = 0
_active_cond = threading.Condition()
# Provider-specific meanings verified against https://docs.bigmodel.cn/cn/faq/api-code.
_RETRYABLE_429_CODES = {"limit_burst_rate", "rate_limit_exceeded", "rate_limit_error",
                        "too_many_requests", "throttling.resourceexhausted", "1302", "1305"}
_TRANSIENT_UPSTREAM_STATUSES = {500, 502, 503, 504}


def _provider_error_code(body):
    try:
        payload = json.loads(body.decode("utf-8", "replace"))
    except (AttributeError, json.JSONDecodeError, UnicodeDecodeError):
        return ""
    error = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict):
        return str(error.get("code") or error.get("type") or "")
    if isinstance(payload, dict):
        return str(payload.get("code") or payload.get("type") or "")
    return ""


def _upstream_retry_policy(status, body, attempt, retry_after=""):
    """Return a bounded retry delay, or None when the error must be relayed."""
    status = int(status)
    code = _provider_error_code(body).strip().lower()
    if account_error_code(status, body):
        return None
    if status in _TRANSIENT_UPSTREAM_STATUSES:
        try:
            maximum_attempts = int(os.environ.get("HAI_PROVIDER_RETRY_ATTEMPTS", "4"))
        except ValueError:
            maximum_attempts = 4
        maximum_attempts = max(1, min(maximum_attempts, 6))
        if int(attempt) >= maximum_attempts:
            return None
        delay = min(5.0 * (2 ** (int(attempt) - 1)), 60.0)
        advised = _retry_after_seconds(retry_after)
        return max(delay, advised or 0) if (advised or 0) <= 120 else None
    if status != 429:
        return None
    advised = _retry_after_seconds(retry_after)
    if code not in _RETRYABLE_429_CODES and advised is None:
        return None
    try:
        maximum_attempts = int(os.environ.get("HAI_PROVIDER_RETRY_ATTEMPTS", "4"))
    except ValueError:
        maximum_attempts = 4
    maximum_attempts = max(1, min(maximum_attempts, 6))
    if int(attempt) >= maximum_attempts:
        return None
    delay = min(5.0 * (2 ** (int(attempt) - 1)), 60.0)
    return max(delay, advised or 0) if (advised or 0) <= 120 else None


def _retry_after_seconds(value):
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except (ValueError, TypeError):
        try:
            return max(0.0, parsedate_to_datetime(value).timestamp() - time.time())
        except (ValueError, TypeError, OverflowError):
            return None


def _jitter(delay):
    return delay + random.uniform(0, min(1.0, delay * .1))


def _seconds(name, default):
    value = float(os.environ.get(name, default))
    if not 0 < value <= 7200:
        raise ValueError(f"{name} must be between 0 and 7200 seconds")
    return value


def _upstream_exception_retry_delay(attempt):
    """Back off transient connection failures before returning a synthetic 502."""
    try:
        maximum_attempts = int(os.environ.get("HAI_PROVIDER_RETRY_ATTEMPTS", "4"))
    except ValueError:
        maximum_attempts = 4
    maximum_attempts = max(1, min(maximum_attempts, 6))
    if int(attempt) >= maximum_attempts:
        return None
    return min(5.0 * (2 ** (int(attempt) - 1)), 60.0)


def _provider_slot_count():
    try:
        count = int(os.environ.get("HAI_PROVIDER_MAX_CONCURRENCY", "20"))
    except ValueError:
        count = 20
    return max(1, min(count, 64))


def _acquire_provider_slot():
    root = os.environ.get("HAI_PROVIDER_SLOT_DIR", "/tmp/harnesslens-provider-slots")
    os.makedirs(root, exist_ok=True)
    deadline = time.monotonic() + _seconds("HAI_PROVIDER_SLOT_TIMEOUT_S", 120)
    while time.monotonic() < deadline:
        for index in range(_provider_slot_count()):
            fd = os.open(os.path.join(root, f"slot-{index:02d}.lock"), os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except BlockingIOError:
                os.close(fd)
        time.sleep(0.1)
    raise TimeoutError("timed out waiting for a shared provider concurrency slot")


def _release_provider_slot(fd):
    if fd is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


DEFAULT_UPSTREAM_BASE_URL = "https://api.deepseek.com/v1"


def _upstream_base_url() -> str:
    """Resolve the upstream endpoint the way every other module does.

    DEEPSEEK_BASE_URL is the documented variable; DEEPSEEK_URL is the older
    name kept for compatibility. Requiring only the older one used to surface
    as an opaque 502 from this proxy.
    """
    return str(
        os.environ.get("DEEPSEEK_BASE_URL")
        or os.environ.get("DEEPSEEK_URL")
        or DEFAULT_UPSTREAM_BASE_URL
    ).rstrip("/")


def _upstream_url(path):
    base = _upstream_base_url()
    normalized_path = path if path.startswith("/") else f"/{path}"
    if urlsplit(base).path.rstrip("/") and normalized_path.startswith("/v1/"):
        normalized_path = normalized_path[len("/v1"):]
    return f"{base}{normalized_path}"


def _next_call_index():
    global _call_counter
    with _counter_lock:
        _call_counter += 1
        return _call_counter


def _effective_request(role, request):
    """Apply the role's configured model options and preserve user-sim requests."""
    if not isinstance(request, dict):
        return request
    effective = dict(request)
    api = os.environ.get("HAI_PROXY_API", "responses" if "input" in effective else "chat_completions")
    if role == "agent" and AGENT_SEED is not None and os.environ.get("HAI_PROXY_API") != "responses" and "input" not in effective:
        effective["seed"] = int(AGENT_SEED)
    if role == "agent" and (options := os.environ.get("HAI_PROXY_GENERATION")):
        from harnesslens.core.model_config import apply_generation_options
        effective = apply_generation_options(effective, api, json.loads(options))
    return effective


def _log(entry):
    if not LOG_FILE:
        return
    entry = dict(entry)
    entry.setdefault("logger_version", LOGGER_VERSION)
    payload = (json.dumps(entry, ensure_ascii=False, default=str) + "\n").encode("utf-8")
    with _log_lock:
        fd = os.open(LOG_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            view = memoryview(payload)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError("short write while recording OpenCode API trace")
                view = view[written:]
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(fd)
        # Compact, append-only telemetry avoids rereading full prompts on every UI poll.
        # Usage belongs to the provider response, never inferred from text length.
        usage = entry.get("usage") or {}
        compact = {k: entry[k] for k in ("ts", "event", "call_index", "role", "model", "upstream_status") if k in entry}
        compact["finished_at"] = time.time()
        if "event" not in entry:
            compact["seconds"] = max(0, compact["finished_at"] - entry.get("ts", compact["finished_at"]))
            compact["failed"] = bool(entry.get("error"))
            compact["usage"] = {k: usage[k] for k in ("input_tokens", "output_tokens", "prompt_tokens", "completion_tokens", "total_tokens") if k in usage}
            details = usage.get("input_tokens_details") or usage.get("prompt_tokens_details") or {}
            compact["cached_input_tokens"] = details.get("cached_tokens", usage.get("prompt_cache_hit_tokens", 0))
        with open(str(Path(LOG_FILE).with_name("api_usage.jsonl")), "a", encoding="utf-8") as stream:
            stream.write(json.dumps(compact) + "\n")


def _begin_request():
    global _active_requests
    with _active_cond:
        _active_requests += 1


def _end_request():
    global _active_requests
    with _active_cond:
        _active_requests = max(0, _active_requests - 1)
        _active_cond.notify_all()


def _graceful_shutdown(_signum, _frame):
    """Let in-flight proxy threads finish writing complete JSONL records.

    The rollout worker terminates this per-trial proxy immediately after the agent
    process exits. Without a SIGTERM handler, Python can exit while a proxy thread
    is serializing a large request/response entry, leaving a truncated JSON line.
    Downstream HarnessLens analysis requires complete API-boundary traces, so wait briefly
    for active handlers and the log lock before exiting.
    """
    deadline = time.time() + 25.0
    with _active_cond:
        while _active_requests and time.time() < deadline:
            _active_cond.wait(timeout=0.1)
    if _active_requests == 0:
        with _log_lock:
            pass
    sys.exit(0)


def _assemble_stream(buf_text):
    """Reconstruct an OpenAI chat-completion response object from a buffered SSE
    stream (sequence of `data: {chunk}` lines). Returns (response_obj, usage)."""
    if any(line.startswith("event: response.") or '"type":"response.' in line.replace(" ", "") for line in buf_text.splitlines()):
        return _assemble_responses_stream(buf_text)
    content_parts = []
    reasoning_parts = []
    tool_calls = {}          # index -> {id, name, arguments}
    model = ""
    finish_reason = None
    usage = None
    role = "assistant"
    stream_error = None
    for line in buf_text.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        data = line[len("data:"):].strip()
        if not data or data == "[DONE]":
            continue
        try:
            chunk = json.loads(data)
        except json.JSONDecodeError:
            continue
        if chunk.get("model"):
            model = chunk["model"]
        if chunk.get("error"):
            stream_error = chunk["error"]
        if chunk.get("usage"):
            usage = chunk["usage"]
        for choice in chunk.get("choices", []) or []:
            delta = choice.get("delta", {}) or {}
            if delta.get("role"):
                role = delta["role"]
            if delta.get("content"):
                content_parts.append(delta["content"])
            if delta.get("reasoning_content"):
                reasoning_parts.append(delta["reasoning_content"])
            for tc in delta.get("tool_calls", []) or []:
                idx = tc.get("index", 0)
                slot = tool_calls.setdefault(idx, {"id": None, "name": None, "arguments": ""})
                if tc.get("id"):
                    slot["id"] = tc["id"]
                fn = tc.get("function", {}) or {}
                if fn.get("name"):
                    slot["name"] = fn["name"]
                if fn.get("arguments"):
                    slot["arguments"] += fn["arguments"]
            if choice.get("finish_reason"):
                finish_reason = choice["finish_reason"]
    message = {"role": role, "content": "".join(content_parts) or None}
    if reasoning_parts:
        message["reasoning_content"] = "".join(reasoning_parts)
    if tool_calls:
        message["tool_calls"] = [
            {"id": tc["id"], "type": "function",
             "function": {"name": tc["name"], "arguments": tc["arguments"]}}
            for _, tc in sorted(tool_calls.items())
        ]
    resp_obj = {"model": model, "object": "chat.completion",
                "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}]}
    if usage is not None:
        resp_obj["usage"] = usage
    if stream_error:
        resp_obj["error"] = stream_error
    return resp_obj, usage


def _assemble_responses_stream(buf_text):
    """Keep the provider's native response, including reasoning/tool items."""
    events = []
    response = None
    for line in buf_text.splitlines():
        if not line.startswith("data:"):
            continue
        try:
            event = json.loads(line[5:].strip())
        except ValueError:
            continue
        events.append(event)
        if event.get("type") in {"response.completed", "response.failed", "response.incomplete"}:
            response = event.get("response")
    if not isinstance(response, dict):
        return {"object": "response", "status": "interrupted", "events": events}, None
    return response, _normalized_usage(response.get("usage"))


def _normalized_usage(usage):
    if isinstance(usage, dict) and "input_tokens" in usage and "output_tokens" in usage:
        return {**usage, "total_tokens": usage["input_tokens"] + usage["output_tokens"]}
    return usage


def _stream_terminal(line):
    line = line.strip()
    if line == b"data: [DONE]":
        return True
    if line.startswith(b"data:"):
        try:
            return json.loads(line[5:]).get("type") in {"response.completed", "response.failed", "response.incomplete"}
        except (ValueError, AttributeError):
            pass
    return False


class StreamProgress:
    """Observations, not inferred token counts or billing guarantees."""
    def __init__(self, started):
        self.started = started
        self.first_byte = self.first_event = self.first_content = None
        self.last_event = started
        self.raw_bytes = self.events = 0
        self.tail = b""

    def observe(self, chunk):
        now = time.monotonic()
        if self.first_byte is None:
            self.first_byte = now
        self.raw_bytes += len(chunk)
        lines = (self.tail + chunk).split(b"\n")
        self.tail = lines.pop()
        for line in lines:
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if data == b"[DONE]":
                self.events += 1; self.last_event = now
                continue
            try:
                event = json.loads(data)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            self.events += 1; self.last_event = now
            if self.first_event is None:
                self.first_event = now
            choices = event.get("choices") or []
            visible = any(any((c.get("delta") or {}).get(k) for k in
                             ("content", "reasoning_content", "tool_calls")) for c in choices)
            visible = visible or bool(event.get("delta"))
            if visible and self.first_content is None:
                self.first_content = now

    def timeout(self, deadline):
        now = time.monotonic()
        remaining = deadline - now
        if self.first_event is None:
            remaining = min(remaining, self.started + _seconds("HAI_PROVIDER_FIRST_EVENT_TIMEOUT_S", 600) - now)
        else:
            remaining = min(remaining, self.last_event + _seconds("HAI_PROVIDER_STREAM_IDLE_TIMEOUT_S", 300) - now)
        if remaining <= 0:
            raise TimeoutError("provider stream first-event/idle/total deadline exceeded")
        return min(remaining, _seconds("HAI_PROVIDER_HTTP_TIMEOUT_S", 300))

    def summary(self):
        elapsed = lambda value: None if value is None else round(value - self.started, 4)
        return {"raw_bytes": self.raw_bytes, "parsed_events": self.events,
                "first_byte_s": elapsed(self.first_byte), "first_event_s": elapsed(self.first_event),
                "first_content_s": elapsed(self.first_content),
                "elapsed_s": round(time.monotonic() - self.started, 4)}


def _read_timeout(response, seconds):
    # urllib's socket timeout is per blocking read, not a whole-response deadline.
    # Refresh it before EVERY read, so a final blocking read cannot outlive the budget.
    sock = getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
    if sock is not None:
        sock.settimeout(max(.001, seconds))


def _request_progress(call_index, phase, **fields):
    if not LOG_FILE:
        return
    path = Path(LOG_FILE).with_name("provider_progress.jsonl")
    row = {"at": time.time(), "call_index": call_index, "phase": phase, **fields}
    with path.open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        stream.write(json.dumps(row) + "\n")
        stream.flush()


class H(http.server.BaseHTTPRequestHandler):
    def _retry_upstream(self, call_index, role, status, error_code, attempt, delay):
        _request_progress(call_index, "retrying", status=status, attempt=attempt, retry_delay_s=delay)
        self._trace({
            "ts": time.time(),
            "event": "upstream_retry",
            "call_index": call_index,
            "harness": "opencode",
            "role": role,
            "upstream_status": status,
            "error_code": error_code,
            "upstream_attempt": attempt,
            "retry_delay_s": delay,
        })
        time.sleep(delay)

    def _trace(self, entry):
        for header, field in (("x-harnesslens-session-id", "session_id"), ("x-harnesslens-agent", "agent_name")):
            value = self.headers.get(header)
            if value:
                entry[field] = value[:512]
        _log(entry)

    def do_GET(self):
        # Non-LLM passthrough (e.g. /v1/models). Not logged.
        path = self._upstream_path()
        try:
            r = urllib.request.Request(_upstream_url(path),
                                       headers={"Authorization": f"Bearer {KEY}"}, method="GET")
            with urllib.request.urlopen(r, context=ssl.create_default_context(), timeout=120) as resp:
                body = resp.read()
                self.send_response(resp.status)
                self.send_header("Content-Type", resp.headers.get("Content-Type", "application/json"))
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        except Exception as e:  # noqa: BLE001
            self._error(e)

    def _role(self):
        return "user_sim" if self.path.startswith("/usersim") else "agent"

    def _upstream_path(self):
        # Strip the /usersim role-tag prefix; everything else forwards verbatim.
        p = self.path
        if p.startswith("/usersim"):
            p = p[len("/usersim"):] or "/"
        return p

    def _block_account_request(self, receipt_path, *, call_index, ts, request):
        receipt = read_json(receipt_path) if receipt_path else None
        if receipt is None:
            return False
        status, code = receipt["status"], receipt["code"]
        self._trace({"event": "provider_account_blocked", "ts": ts, "call_index": call_index,
                     "request": request, "response": None, "upstream_status": status,
                     "error_code": code, "failure_kind": ACCOUNT_ERROR})
        _request_progress(call_index, "blocked", status=status, failure_kind=ACCOUNT_ERROR, error_code=code)
        body = json.dumps({"error": {"type": code, "code": code,
                          "message": "Analysis paused after a provider account refusal; see run evidence."}}).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (OSError, ValueError):
            pass
        return True

    def do_POST(self):
        _begin_request()
        provider_slot = None
        try:
            role = self._role()
            path = self._upstream_path()
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            try:
                req_json = json.loads(body)
            except (json.JSONDecodeError, ValueError):
                req_json = None
            req_json = _effective_request(role, req_json)
            if isinstance(req_json, dict):
                body = json.dumps(req_json, ensure_ascii=False).encode("utf-8")
            stream = bool(req_json.get("stream")) if isinstance(req_json, dict) else False
            call_index = _next_call_index()
            ts = time.time()
            receipt_path = self.server.account_receipt
            block_fields = {"call_index": call_index, "ts": ts, "request": req_json}

            if self._block_account_request(receipt_path, **block_fields):
                return
            started = time.monotonic()
            _request_progress(call_index, "waiting_capacity")
            try:
                provider_slot = _acquire_provider_slot()
            except TimeoutError as exc:
                self._trace({"ts": ts, "call_index": call_index, "request": req_json, "response": None,
                      "upstream_status": 503, "error": "provider capacity wait timed out"})
                _request_progress(call_index, "failed", status=503, failure_kind="capacity_wait")
                self._error(exc)
                return
            slot_wait_s = time.monotonic() - started
            request_started = time.monotonic()
            deadline = request_started + _seconds("HAI_PROVIDER_REQUEST_BUDGET_S", 600)
            hdrs = {"Content-Type": "application/json", "Authorization": f"Bearer {KEY}"}
            upstream_attempt = 0
            while True:
                if self._block_account_request(receipt_path, **block_fields):
                    return
                if time.monotonic() >= deadline:
                    self._trace({"ts": ts, "call_index": call_index, "request": req_json, "response": None,
                          "upstream_status": 504, "error": "provider request retry budget exhausted"})
                    _request_progress(call_index, "failed", status=504, failure_kind="retry_budget")
                    self._error(TimeoutError("provider request retry budget exhausted"))
                    return
                if meter := getattr(self.server, 'request_meter', None):
                    from harnesslens.infrastructure.request_meter import RequestLimitReached, check_meter
                    try:
                        check_meter(meter, claim=True)
                    except RequestLimitReached as exc:
                        self._trace({"ts": ts, "call_index": call_index, "request": req_json,
                                     "response": None, "upstream_status": 429,
                                     "failure_kind": "comparison_request_limit", "error": str(exc)})
                        self.send_error(429, "Local comparison request allowance reached")
                        return
                upstream_attempt += 1
                _request_progress(call_index, "connecting", attempt=upstream_attempt)
                try:
                    r = urllib.request.Request(
                        _upstream_url(path), data=body, headers=hdrs, method="POST"
                    )
                    resp = urllib.request.urlopen(
                        r, context=ssl.create_default_context(), timeout=min(_seconds("HAI_PROVIDER_HTTP_TIMEOUT_S", 300), max(.01, deadline - time.monotonic()))
                    )
                    break
                except urllib.error.HTTPError as e:
                    err_body = e.read()
                    account_code = account_error_code(e.code, err_body) if receipt_path else ""
                    error_code = account_code or _provider_error_code(err_body)
                    account_fields = {}
                    if account_code:
                        record_account_error(receipt_path, status=e.code, code=account_code,
                                             trace=LOG_FILE, call_index=call_index)
                        account_fields = {"failure_kind": ACCOUNT_ERROR, "error_code": account_code}
                    delay = _upstream_retry_policy(
                        e.code,
                        err_body,
                        upstream_attempt,
                        e.headers.get("Retry-After", ""),
                    )
                    e.close()
                    delay = _jitter(delay) if delay is not None else None
                    if delay is not None and time.monotonic() + delay < deadline:
                        self._retry_upstream(call_index, role, e.code, error_code, upstream_attempt, delay)
                        continue
                    self._trace({"ts": ts, "call_index": call_index, "harness": "opencode", "role": role,
                          "model": (req_json or {}).get("model") if isinstance(req_json, dict) else None,
                          "request": req_json, "response": None, "usage": None,
                          "stream": stream, "upstream_status": e.code,
                          "upstream_attempt_count": upstream_attempt,
                          "error": err_body.decode("utf-8", "replace")[:2000], **account_fields})
                    _request_progress(call_index, "failed", status=e.code, attempt=upstream_attempt,
                                      **account_fields)
                    try:
                        self.send_response(e.code)
                        self.send_header("Content-Type", e.headers.get("Content-Type", "application/json"))
                        self.send_header("Content-Length", str(len(err_body)))
                        self.end_headers()
                        self.wfile.write(err_body)
                    except (OSError, ValueError):
                        pass
                    return
                except Exception as e:  # noqa: BLE001
                    delay = _upstream_exception_retry_delay(upstream_attempt)
                    delay = _jitter(delay) if delay is not None else None
                    if delay is not None and time.monotonic() + delay < deadline:
                        self._retry_upstream(call_index, role, 502, type(e).__name__, upstream_attempt, delay)
                        continue
                    self._trace({"ts": ts, "call_index": call_index, "harness": "opencode", "role": role,
                          "request": req_json, "response": None, "usage": None,
                          "stream": stream, "upstream_status": 502, "error": str(e)})
                    _request_progress(call_index, "failed", status=502, attempt=upstream_attempt)
                    self._error(e)
                    return

            _request_progress(call_index, "response_headers", status=resp.status)
            progress = StreamProgress(request_started)
            status = resp.status
            ctype = resp.headers.get("Content-Type", "")
            is_stream = stream or "text/event-stream" in ctype

            chunks = []
            read_error = ""
            stream_tail = b""
            terminal_pending = False
            if is_stream:
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", ctype or "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.end_headers()
                except (OSError, ValueError):
                    pass
            try:
                read = getattr(resp, "read1", resp.read)
                while True:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("provider response exceeded request budget")
                    _read_timeout(resp, progress.timeout(deadline))
                    chunk = read(8192)
                    if not chunk:
                        break
                    was_empty = progress.raw_bytes == 0
                    progress.observe(chunk)
                    if was_empty:
                        _request_progress(call_index, "receiving", **progress.summary())
                    chunks.append(chunk)
                    if is_stream:
                        try:
                            self.wfile.write(chunk)
                            self.wfile.flush()
                        except (OSError, ValueError):
                            pass  # Retain upstream response even after client cancellation.
                        tail = stream_tail + chunk
                        lines = tail.split(b"\n")
                        done = False
                        for line in lines[:-1]:
                            if not line.rstrip(b"\r"):
                                done = done or terminal_pending
                                terminal_pending = False
                            else:
                                terminal_pending = terminal_pending or _stream_terminal(line)
                        stream_tail = lines[-1]
                        if done:
                            break  # SSE dispatch needs the blank line, including across TCP chunks.
            except Exception as exc:
                read_error = type(exc).__name__ + ": " + str(exc)
            finally:
                resp.close()
            raw = b"".join(chunks)
            if is_stream:
                if terminal_pending:
                    read_error = read_error or "upstream SSE ended before terminal event delimiter"
                resp_json, usage = _assemble_stream(raw.decode("utf-8", "replace"))
                finished = any(item.get("finish_reason") for item in resp_json.get("choices", [])) or resp_json.get("status") == "completed"
                if resp_json.get("object") == "response" and resp_json.get("status") != "completed":
                    read_error = read_error or "upstream Responses generation did not complete"
                if resp_json.get("error") or any(item.get("finish_reason") in {"error", "network_error", "server_error"} for item in resp_json.get("choices", [])):
                    read_error = read_error or "upstream SSE reported a generation error"
                if not read_error and b"[DONE]" not in raw and not finished:
                    read_error = "upstream SSE ended without a completion marker"
            else:
                try:
                    resp_json = json.loads(raw)
                except (ValueError, UnicodeDecodeError):
                    resp_json = None
                    read_error = read_error or "upstream returned invalid JSON"
                usage = _normalized_usage(resp_json.get("usage")) if isinstance(resp_json, dict) else None
                if isinstance(resp_json, dict) and resp_json.get("error"):
                    read_error = read_error or "upstream returned an error payload"
                if isinstance(resp_json, dict) and resp_json.get("object") == "response" and resp_json.get("status") != "completed":
                    read_error = read_error or "upstream Responses generation did not complete"
            transport = progress.summary()
            entry = {"ts": ts, "call_index": call_index, "harness": "opencode", "role": role,
                     "model": req_json.get("model") if isinstance(req_json, dict) else None, "request": req_json,
                     "response": None if read_error else resp_json, "usage": usage,
                     "stream": is_stream, "upstream_status": status,
                     "upstream_attempt_count": upstream_attempt,
                     "transport": {**transport, "capacity_wait_s": round(slot_wait_s, 4)}}
            if read_error:
                entry["failure_kind"] = ("stream_no_bytes" if not progress.raw_bytes else
                                         "stream_no_events" if not progress.events else
                                         "stream_partial" if is_stream else "response_incomplete")
            if read_error:
                entry.update(error=read_error, partial_response=resp_json)
            self._trace(entry)
            if read_error:
                _request_progress(call_index, "failed", status=status, failure_kind=entry["failure_kind"], **transport)
            else:
                _request_progress(call_index, "completed", status=status, **transport)
            if not is_stream:
                if read_error:
                    self._error(RuntimeError(read_error))
                else:
                    self.send_response(status)
                    self.send_header("Content-Type", ctype or "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    try:
                        self.wfile.write(raw)
                    except (OSError, ValueError):
                        pass
        finally:
            _release_provider_slot(provider_slot)
            _end_request()

    def _error(self, e):
        try:
            err = json.dumps({"error": str(e)}).encode()
            self.send_response(502)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(err)))
            self.end_headers()
            self.wfile.write(err)
        except Exception:  # noqa: BLE001
            pass

    def log_message(self, *a):
        pass


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    allow_reuse_address = True
    daemon_threads = False
    account_receipt: Path | None = None



def _resolve_api_key(explicit: str | None) -> str:
    """Take the provider key from the environment rather than from argv.

    A key on the command line is readable by any user on the host via `ps`.
    ``--key`` is still honoured so an externally built command keeps working,
    but every caller in this repository now relies on the inherited env.
    """
    key = str(explicit or os.environ.get("DEEPSEEK_API_KEY") or "").strip()
    if not key:
        raise SystemExit(
            "provider key is unavailable: set DEEPSEEK_API_KEY in the environment"
        )
    return key


def main():
    # Exit if the orchestrator is SIGKILLed; see harnesslens/infrastructure/child_lifetime.py.
    try:
        from harnesslens.infrastructure.child_lifetime import exit_when_orphaned
    except ImportError:  # pragma: no cover - standalone/in-container execution
        try:
            from child_lifetime import exit_when_orphaned  # type: ignore
        except ImportError:
            exit_when_orphaned = None  # type: ignore[assignment]
    if exit_when_orphaned is not None:
        exit_when_orphaned()
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=0)
    p.add_argument("--key")  # deprecated: prefer DEEPSEEK_API_KEY
    p.add_argument("--log-file", required=True)
    p.add_argument("--agent-seed", type=int)
    p.add_argument("--account-receipt", type=Path)
    p.add_argument("--request-meter", type=Path)
    a = p.parse_args()
    global KEY, LOG_FILE, AGENT_SEED
    KEY = _resolve_api_key(a.key)
    LOG_FILE = a.log_file
    AGENT_SEED = a.agent_seed
    open(LOG_FILE, "w").close()
    Path(LOG_FILE).with_name("api_usage.jsonl").write_text("")
    signal.signal(signal.SIGTERM, _graceful_shutdown)
    signal.signal(signal.SIGINT, _graceful_shutdown)
    s = ThreadingHTTPServer((a.host, a.port), H)
    s.account_receipt = a.account_receipt
    s.request_meter = a.request_meter
    print(f"PORT={s.server_address[1]}", flush=True)
    s.serve_forever()


if __name__ == "__main__":
    main()
