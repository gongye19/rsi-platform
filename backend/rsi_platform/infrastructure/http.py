"""JSON HTTP transport shared by the business, Benchmark, and model clients."""
from __future__ import annotations

import http.client
import json
import os
import socket
import ssl
import threading
import time
from contextlib import suppress
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import HTTPHandler, HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from rsi_platform.infrastructure.progress import progress
from rsi_platform.protocols.model import InfrastructureError, canonical
from rsi_platform.protocols.validation import required_text


class HttpFailure(InfrastructureError):
    def __init__(self, status: int | None, method: str, path: str, retry_after: str | None = None, *, reason: str = ""):
        self.status = status
        self.retry_after = retry_after
        hints = {400: "请求格式有误", 401: "凭据无效或已过期", 403: "账号无访问权限",
                 404: "检查服务地址和接口路径", 409: "请求与现有记录冲突", 413: "请求体过大",
                 429: "请求限流，请降低并发或稍后重试"}
        detail = f"HTTP {status}" if status else "transport failure"
        hint = reason or hints.get(status or 0, "上游服务异常" if status and status >= 500 else "")
        super().__init__(f"{method} {path}: {detail}" + (f" ({hint})" if hint else ""))


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _DeadlineRequest(Request):
    """Interrupt a response even if it keeps sending data faster than the idle timeout."""

    timer: threading.Timer | None = None
    deadline: float

    def response(self, sock: socket.socket, **kwargs) -> http.client.HTTPResponse:
        def interrupt() -> None:
            with suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)

        self.timer = threading.Timer(max(0.0, self.deadline - time.monotonic()), interrupt)
        self.timer.daemon = True
        self.timer.start()
        return http.client.HTTPResponse(sock, **kwargs)


class _DeadlineHandler(HTTPSHandler, HTTPHandler):
    """Keep urllib's proxy and TLS handling. Arm the timer before reading headers."""

    def do_open(self, http_class, req, **kwargs):
        def connect(*args, **options):
            conn = http_class(*args, **options)
            conn.response_class = req.response
            return conn

        return super().do_open(connect, req, **kwargs)


class JsonHttp:
    def __init__(self, base_url: str, token: str = "", *, socket_timeout: float = 15):
        url = urlparse(base_url)
        if url.scheme not in {"http", "https"} or not url.hostname or url.username or url.password or url.params or url.query or url.fragment:
            raise ValueError("Expected an HTTP(S) service URL without credentials, query, or fragment")
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.socket_timeout = socket_timeout
        self.opener = build_opener(NoRedirect(), _DeadlineHandler())

    def request(self, path: str, *, body: dict | None = None, deadline: float, idempotency_key: str | None = None,
                headers: dict | None = None) -> dict:
        payload = self.read(path, body=body, deadline=deadline, limit=32_000_000, accept="application/json",
                             idempotency_key=idempotency_key, headers=headers)
        try:
            value = json.loads(payload, parse_constant=_reject_constant)
        except (UnicodeError, ValueError) as exc:
            raise InfrastructureError(f"Invalid JSON from {path}") from exc
        if not isinstance(value, dict):
            raise InfrastructureError(f"Expected a JSON object from {path}")
        return value

    def read(self, path: str, *, body: dict | None, deadline: float, limit: int, accept: str,
              idempotency_key: str | None = None, headers: dict | None = None) -> bytes:
        method = "POST" if body is not None else "GET"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise InfrastructureError(f"Deadline expired for {method} {path}")
        headers = {**(headers or {}), "Accept": accept}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key
        if body is not None:
            headers["Content-Type"] = "application/json"
        req = _DeadlineRequest(self.base_url + path, data=None if body is None else canonical(body),
                               headers=headers, method=method)
        req.deadline = deadline
        try:
            with self.opener.open(req, timeout=min(remaining, self.socket_timeout)) as response:
                payload = response.read(limit + 1)
                if time.monotonic() >= deadline:
                    raise InfrastructureError(f"Deadline expired for {method} {path}")
                if len(payload) <= limit and response.length:
                    raise HttpFailure(None, method, path, reason="响应传输不完整")
        except HTTPError as exc:
            exc.close()
            raise HttpFailure(exc.code, method, path, exc.headers.get("Retry-After")) from None
        except (URLError, OSError, http.client.HTTPException) as exc:
            if time.monotonic() >= deadline:
                raise InfrastructureError(f"Deadline expired for {method} {path}") from None
            cause = exc.reason if isinstance(exc, URLError) else exc
            reasons = {socket.gaierror: "域名解析失败", ssl.SSLError: "TLS 握手或证书校验失败",
                       TimeoutError: "连接或读取超时", ConnectionRefusedError: "连接被拒绝，请检查服务端口",
                       ConnectionResetError: "连接被重置"}
            hint = next((text for kind, text in reasons.items() if isinstance(cause, kind)), type(cause).__name__)
            raise HttpFailure(None, method, path, reason=hint) from None
        finally:
            if req.timer is not None:
                req.timer.cancel()
        if len(payload) > limit:
            raise InfrastructureError(f"Response from {path} exceeds {limit} bytes")
        return payload


def require_https_or_loopback(url: str, what: str) -> None:
    address = urlparse(url)
    if address.scheme != "https" and address.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError(f"{what} uses HTTPS or local loopback")


TRANSIENT_STATUSES = frozenset({None, 429, 502, 503, 504})


def request_with_retry(http: JsonHttp, path: str, *, deadline: float, pause, body: dict | None = None,
                       idempotency_key: str | None = None, headers: dict | None = None, retry=TRANSIENT_STATUSES, attempts: int = 3) -> dict:
    """Retry transient failures. `pause(attempt, failure)` waits or raises once the deadline is spent."""
    for attempt in range(attempts):
        try:
            return http.request(path, body=body, deadline=deadline, idempotency_key=idempotency_key, headers=headers)
        except HttpFailure as exc:
            if exc.status not in retry or attempt == attempts - 1 or time.monotonic() >= deadline:
                raise
            progress("HTTP retry %d/%d status=%s", attempt + 1, attempts - 1, exc.status)
            pause(attempt, exc)
    raise AssertionError("unreachable")


def _reject_constant(constant: str):
    raise ValueError(f"Invalid JSON constant: {constant}")


def connection(section: dict, *, socket_timeout: float = 15) -> JsonHttp:
    token_env = section.get("token_env")
    token = ""
    if token_env is not None:
        token = os.environ.get(required_text(section, "token_env"), "")
        if not token:
            raise ValueError(f"Required environment variable {token_env} is empty")
    return JsonHttp(required_text(section, "url"), token, socket_timeout=socket_timeout)
