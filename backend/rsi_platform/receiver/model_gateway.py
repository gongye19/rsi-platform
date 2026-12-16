"""Small, independent OpenAI-compatible gateway for one business trial."""
from __future__ import annotations

import hmac
import http.client
import json
import os
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

MAX_REQUEST_BYTES = 8_000_000
MAX_RESPONSE_BYTES = 16_000_000
MODEL_PATH = "/v1/chat/completions"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def upstream_endpoint(base_url):
    url = urlsplit(base_url)
    if url.scheme not in {"http", "https"} or not url.hostname or url.username or url.password or url.query or url.fragment:
        raise ValueError("BUSINESS_MODEL_BASE_URL must be an HTTP(S) base URL without credentials, query or fragment")
    return base_url.rstrip("/") + "/chat/completions"


@contextmanager
def serving(server):
    with server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()
    # ThreadingHTTPServer waits for the non-daemon gateway handlers on close.


def redact(value, key):
    if isinstance(value, str):
        return value.replace(key, "[REDACTED]") if key else value
    if isinstance(value, dict):
        return {name: redact(item, key) for name, item in value.items()}
    if isinstance(value, list):
        return [redact(item, key) for item in value]
    return value


class ModelGateway(ThreadingHTTPServer):
    daemon_threads = False

    def __init__(self, *, base_url, key, local_token, timeout, path, request_id, provider, request_options=None):
        self.upstream = upstream_endpoint(base_url)
        self.key, self.timeout = key, timeout
        self.local_token = local_token
        self.log_path, self.request_id, self.provider = path, request_id, provider
        self.request_options = request_options or {}
        self.mutex, self.call_index = threading.Lock(), 0
        super().__init__(("127.0.0.1", 0), GatewayHandler)

    def begin(self, request, session_id) -> dict:
        with self.mutex:
            self.call_index += 1
            call_index = self.call_index
        return {
            "request_id": self.request_id, "session_id": session_id, "call_index": call_index,
            "provider": self.provider, "request": request, "response": None, "usage": None,
            "upstream_status": None, "complete": False, "started_at": time.time(),
        }

    def record(self, entry):
        safe_entry = redact(redact(entry, self.key), self.local_token)
        line = json.dumps(safe_entry, ensure_ascii=False) + "\n"
        with self.mutex:
            fd = os.open(self.log_path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as out:
                out.write(line)
                out.flush()
                os.fsync(out.fileno())


class GatewayHandler(BaseHTTPRequestHandler):
    def _json_error(self, status, code):
        body = json.dumps({"error": {"code": code}}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _write_stream(self, data):
        if getattr(self, "client_disconnected", False):
            return
        try:
            self.wfile.write(data)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            self.client_disconnected = True

    def _stream(self, upstream, entry):
        # Forward complete lines immediately, then interpret only complete SSE
        # events for the archive. Keep the parsed deltas even on an interrupted stream.
        self.send_response(upstream.status)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        entry["response"] = []
        event_lines, received, finished, done = [], 0, False, False
        while line := upstream.readline(MAX_RESPONSE_BYTES - received + 1):
            received += len(line)
            if received > MAX_RESPONSE_BYTES:
                raise ValueError("upstream response exceeds capture limit")
            self._write_stream(line)
            text = line.rstrip(b"\r\n")
            if text.startswith(b"data:"):
                event_lines.append(text[5:].lstrip())
            elif not text and event_lines:
                payload = b"\n".join(event_lines)
                event_lines.clear()
                if payload == b"[DONE]":
                    done = True
                    break
                event = json.loads(payload)
                if not isinstance(event, dict):
                    raise ValueError("invalid upstream SSE event")
                entry["response"].append(event)
                if isinstance(event.get("usage"), dict):
                    entry["usage"] = event["usage"]
                if event.get("error") is not None:
                    raise ValueError("upstream SSE returned an error")
                choices = event.get("choices") or []
                if not isinstance(choices, list) or not all(isinstance(choice, dict) for choice in choices):
                    raise ValueError("invalid upstream SSE choices")
                finished |= any(choice.get("finish_reason") for choice in choices)
        if event_lines or not (done or (finished and not upstream.length)) or not entry["response"]:
            raise ValueError("upstream SSE did not finish")

    def _buffered(self, upstream, entry):
        content = upstream.read(MAX_RESPONSE_BYTES + 1)
        if len(content) > MAX_RESPONSE_BYTES or upstream.length:
            raise ValueError("upstream HTTP body is too large or incomplete")
        try:
            body = json.loads(content)
        except (UnicodeDecodeError, ValueError):
            if upstream.status < 400:
                raise
            body = None
        entry["response"] = body
        if isinstance(body, dict):
            entry["usage"] = body.get("usage")
        if upstream.status < 400 and (not isinstance(body, dict) or body.get("error") is not None):
            raise ValueError("invalid successful model response")
        return content

    def do_POST(self):
        gateway = self.server
        assert isinstance(gateway, ModelGateway)
        supplied = self.headers.get("Authorization", "").encode()
        expected = ("Bearer " + gateway.local_token).encode()
        if not hmac.compare_digest(supplied, expected):
            self._json_error(401, "INVALID_MODEL_GATEWAY_TOKEN")
            return
        if self.path != MODEL_PATH:
            self._json_error(404, "UNKNOWN_MODEL_ROUTE")
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= MAX_REQUEST_BYTES:
                raise ValueError("invalid model request size")
            body = self.rfile.read(size)
            request = json.loads(body)
            if len(body) != size or not isinstance(request, dict):
                raise ValueError("invalid model request")
            if gateway.request_options:
                request = {**request, **gateway.request_options}
                body = json.dumps(request, ensure_ascii=False, allow_nan=False).encode()
        except (ValueError, UnicodeDecodeError):
            self._json_error(400, "INVALID_MODEL_REQUEST")
            return

        entry = gateway.begin(request, self.headers.get("x-business-session-id"))
        headers = {"Content-Type": "application/json", "Accept-Encoding": "identity"}
        if gateway.key:
            headers["Authorization"] = "Bearer " + gateway.key
        outgoing = urllib.request.Request(gateway.upstream, body, headers, method="POST")
        streaming = False
        content = b""
        started = time.monotonic()
        try:
            try:
                upstream = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect).open(
                    outgoing, timeout=gateway.timeout)
            except urllib.error.HTTPError as error:
                upstream = error
            with upstream:
                status = upstream.status
                if not isinstance(status, int):
                    raise ValueError("missing upstream HTTP status")
                entry["upstream_status"] = status
                streaming = upstream.status == 200 and upstream.headers.get_content_type() == "text/event-stream"
                if streaming:
                    self._stream(upstream, entry)
                else:
                    content = self._buffered(upstream, entry)
            entry["complete"] = entry["upstream_status"] == 200
            if not entry["complete"]:
                entry["failure_kind"] = "upstream_http_error"
        except (OSError, ValueError, EOFError, http.client.HTTPException) as error:
            entry["failure_kind"] = "upstream_stream_incomplete" if streaming else "upstream_exchange_incomplete"
            entry["error_type"] = type(error).__name__
        finally:
            entry["elapsed_s"] = round(time.monotonic() - started, 3)
            entry["ended_at"] = time.time()
            gateway.record(entry)

        if streaming:
            return
        if entry.get("failure_kind") == "upstream_exchange_incomplete":
            self._json_error(502, "INCOMPLETE_UPSTREAM_RESPONSE")
        else:
            self.send_response(entry["upstream_status"])
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self._write_stream(content)
