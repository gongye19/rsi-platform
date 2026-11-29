"""Business-side OpenCode 1.18.32 helpers; never start or reconfigure a shared server.

The business service owns provisioning, sandboxing, tools and provider trace capture.
Ambiguous POST outcomes are journaled for reconciliation, never automatically replayed.
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import urllib.error
import urllib.request
from urllib.parse import quote, urlencode, urlsplit

from harnesslens.core.artifacts import write_json
from harnesslens.harnesses.business_agent import AgentError, _verify_harness_receipt
from harnesslens.harnesses.native_harness_driver import stable_hash
from harnesslens.harnesses.opencode_components import OPENCODE_VERSION, PROTOCOL


class ReconciliationRequired(AgentError):
    """Remote work may exist; inspecting it must precede another paid submission."""


class OpenCodeServeClient:
    """Pinned synchronous endpoints, scoped by directory on every request.

    A directory header scopes OpenCode configuration; it is NOT an OS sandbox.
    Only point this client at an already isolated business evaluation instance.
    """
    def __init__(self, url, directory, *, timeout=600, password_env="", username="opencode"):
        parsed = urlsplit(url)
        local = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        if not parsed.netloc or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in {"", "/"} or (parsed.scheme != "https" and not (local and parsed.scheme == "http")):
            raise ValueError("Serve URL requires HTTPS or local HTTP, without credentials, path or query")
        if not str(directory) or not Path(directory).is_absolute() or timeout <= 0:
            raise ValueError("Serve needs an absolute remote directory and positive timeout")
        self.url, self.directory, self.timeout = url.rstrip("/"), str(directory), timeout
        self.headers = {"Content-Type": "application/json", "x-opencode-directory": self.directory}
        if password_env:
            password = os.environ.get(password_env)
            if not password:
                raise ValueError("OpenCode serve authentication variable is missing")
            auth = base64.b64encode(f"{username}:{password}".encode()).decode()
            self.headers["Authorization"] = "Basic " + auth
        elif not local:
            raise ValueError("Remote serve requires configured authentication")

    def _request(self, method, path, body=None):
        from harnesslens.harnesses.business_agent import _NoRedirect
        url = self.url + path + "?" + urlencode({"directory": self.directory})
        request = urllib.request.Request(url, None if body is None else json.dumps(body).encode(), self.headers, method=method)
        try:
            with urllib.request.build_opener(_NoRedirect).open(request, timeout=self.timeout) as response:
                raw = response.read(32_000_001)
            if len(raw) > 32_000_000:
                raise ValueError("Serve response exceeds 32 MB")
            return json.loads(raw) if raw else None
        except (OSError, ValueError) as exc:
            status = getattr(exc, "code", None)
            if isinstance(exc, urllib.error.HTTPError):
                exc.close()
            # Neither response bodies nor authentication values enter the error.
            raise AgentError(f"OpenCode serve {method} failed ({type(exc).__name__}); reconcile remote state before retrying", status) from None

    @staticmethod
    def _session(session_id):
        if not isinstance(session_id, str) or not re.fullmatch(r"ses[A-Za-z0-9_-]+", session_id):
            raise ValueError("Invalid OpenCode session identity")
        return quote(session_id, safe="")

    def health(self):
        result = self._request("GET", "/global/health")
        if not isinstance(result, dict) or result.get("version") != OPENCODE_VERSION or result.get("healthy") is False:
            raise AgentError(f"Business serve must use pinned OpenCode {OPENCODE_VERSION}")
        return result

    def create_session(self, *, title, metadata):
        result = self._request("POST", "/session", {"title": title, "metadata": metadata})
        if not isinstance(result, dict):
            raise AgentError("Serve did not return a session")
        self._session(result.get("id"))
        if result.get("directory") not in {None, self.directory}:
            raise AgentError("Serve created the session in a different directory")
        return result["id"]

    def prompt(self, session_id, text, *, provider, model):
        if not provider or not model or not isinstance(text, str) or not text.strip():
            raise ValueError("Fixed business model and nonempty prompt are required")
        return self._request("POST", f"/session/{self._session(session_id)}/message", {
            "model": {"providerID": provider, "modelID": model},
            "parts": [{"type": "text", "text": text}],
        })

    def command(self, session_id, text, *, provider, model, command):
        if not all(isinstance(v, str) and v.strip() for v in (text, provider, model, command)):
            raise ValueError("Fixed model, command and prompt are required")
        return self._request("POST", f"/session/{self._session(session_id)}/command", {
            "model": f"{provider}/{model}", "arguments": text, "command": command,
        })

    def messages(self, session_id):
        result = self._request("GET", f"/session/{self._session(session_id)}/message")
        if not isinstance(result, list):
            raise AgentError("Serve messages must be a native message list")
        return result

    def session(self, session_id):
        return self._request("GET", f"/session/{self._session(session_id)}")

    def abort(self, session_id):
        # An acknowledgement is not proof that all business tools have stopped.
        return self._request("POST", f"/session/{self._session(session_id)}/abort", {})


class BusinessRunJournal:
    """Per-request lock and durable local cache for business-side orchestration.

    Hold locked() during execution. A crash after 'dispatching' may mean a remote
    session exists, so reopening refuses automatic submission. The business service
    must look up the recorded session/request and reconcile it explicitly.
    """
    def __init__(self, root, *, request_id, harness_version, harness_digest, payload):
        if not all(isinstance(v, str) and v for v in (request_id, harness_version, harness_digest)):
            raise ValueError("Request, harness version and digest are required")
        self.identity = {"request_id": request_id, "harness_version": harness_version,
                         "harness_digest": harness_digest, "payload_sha256": stable_hash(payload)}
        self.root = Path(root) / stable_hash(request_id)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = self.root / "business-run.json"
        self.state = None

    @contextmanager
    def locked(self):
        with (self.root / ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.state = json.loads(self.path.read_text()) if self.path.exists() else {**self.identity, "status": "prepared"}
            if any(self.state.get(k) != v for k, v in self.identity.items()):
                raise AgentError("Business request identity changed; use a new request ID")
            try:
                yield self
            finally:
                self.state = None

    def _save(self, **values):
        if self.state is None:
            raise RuntimeError("Hold the request journal lock first")
        self.state.update(values)
        write_json(self.path, self.state)
        self.path.chmod(0o600)

    def cached_result(self):
        if self.state is None:
            raise RuntimeError("Hold the request journal lock first")
        if self.state["status"] != "completed":
            return None
        result = json.loads((self.root / "result.json").read_text())
        if stable_hash(result) != self.state.get("result_sha256"):
            raise AgentError("Cached business result changed")
        return result

    def dispatch(self, client, prompt, *, provider, model, command=None):
        if self.state is None or self.state.get("status") != "prepared":
            raise ReconciliationRequired("Existing business work requires lookup/reconciliation; do not submit again")
        client.health()  # No session/model call until runtime compatibility passes.
        self._save(status="dispatching", directory=client.directory)
        try:
            session = client.create_session(title=self.identity["request_id"], metadata=self.identity)
            self._save(status="running", session_id=session)
            if command is not None:
                return client.command(session, prompt, provider=provider, model=model, command=command)
            return client.prompt(session, prompt, provider=provider, model=model)
        except BaseException:
            self._save(status="uncertain")
            raise

    def complete(self, result):
        if self.state is None or not self.state.get("session_id"):
            raise ReconciliationRequired("Bind a verified existing session before completing")
        context = {**self.identity}
        _verify_harness_receipt(result, context)
        if result["session_id"] != self.state["session_id"]:
            raise AgentError("Completed result belongs to another session")
        validate_evidence(result)
        write_json(self.root / "result.json", result)
        (self.root / "result.json").chmod(0o600)
        self._save(status="completed", result_sha256=stable_hash(result))
        return result

    def cancel(self, client):
        if self.state is None or not self.state.get("session_id"):
            raise ReconciliationRequired("Remote session is unknown; lookup by request ID first")
        result = client.abort(self.state["session_id"])
        self._save(status="cancellation_requested")
        return result

    def reconcile_session(self, session_info):
        """Attach a session fetched by business-owned lookup, never create another.

        Caller must fetch it from the same isolated serve instance. Metadata, ID,
        directory and harness identity are checked before accepting its evidence.
        """
        if self.state is None or self.state.get("status") == "completed":
            raise ReconciliationRequired("Request is not awaiting reconciliation")
        session = session_info.get("id")
        OpenCodeServeClient._session(session)
        if session_info.get("metadata") != self.identity or session_info.get("directory") != self.state.get("directory"):
            raise AgentError("Reconciled session identity or directory mismatch")
        if self.state.get("session_id") not in {None, session}:
            raise AgentError("Cannot replace an existing request session")
        self._save(status="reconciled", session_id=session)


def validate_evidence(result):
    """Validate the transport envelope, not candidate adoption or behavioral effect."""
    if not isinstance(result.get("answer"), str) or not result["answer"].strip():
        raise AgentError("Business answer is missing")
    calls = result.get("api_calls")
    if not isinstance(calls, list) or not calls or any(not isinstance(c, dict) or not isinstance(c.get("request"), dict) or c.get("response") is None for c in calls):
        raise AgentError("Actual provider request/response evidence is required")
    if not isinstance(result.get("messages"), list) or not result["messages"]:
        raise AgentError("Native session messages are missing")
    for message in result["messages"]:
        if not isinstance(message, dict) or not isinstance(message.get("info"), dict) or message["info"].get("sessionID") != result.get("session_id"):
            raise AgentError("Native message belongs to another session")
    usage = result.get("usage", {}).get("total_tokens")
    if type(usage) is not int or usage < 0:
        raise AgentError("Provider-reported token usage is missing")
    report = result.get("runtime_report")
    if not isinstance(report, dict) or report.get("schema") != "harnesslens.channel-load-report.v1" or report.get("harness") != "opencode":
        raise AgentError("Actual component runtime report is missing")
    # Full channel/request validation remains in the existing channel_preflight.
    return result


def collect_result(client, *, session_id, identity, api_calls_path, runtime_report):
    """Run on the BUSINESS host after execution; no new model call or scoring.

    The business provisioner must supply a dedicated, complete proxy trace and
    the real runtime report for this isolated workspace. Paths are never taken
    directly from an untrusted incoming HTTP payload.
    """
    from harnesslens.harnesses.opencode_execution import refresh_report
    messages = client.messages(session_id)
    calls = []
    total = 0
    for line in Path(api_calls_path).read_text().splitlines():
        row = json.loads(line)
        if row.get("event"):
            continue
        if row.get("session_id") not in {None, "", session_id}:
            raise AgentError("Provider trace belongs to another session")
        if row.get("upstream_status", 200) >= 400 or row.get("response") is None:
            raise AgentError("Provider trace includes an unresolved failed call")
        usage = row.get("usage") or {}
        tokens = usage.get("total_tokens")
        if type(tokens) is not int or tokens < 0:
            raise AgentError("Provider trace has missing token usage; do not invent zero")
        total += tokens
        calls.append(row)
    errors = refresh_report(runtime_report, Path(client.directory), Path(api_calls_path))
    if errors:
        raise AgentError("Runtime loading evidence failed validation")
    answers = ["\n".join(part.get("text", "") for part in message.get("parts", []) if part.get("type") == "text")
               for message in messages if message.get("info", {}).get("role") == "assistant"]
    answer = next((text for text in reversed(answers) if text.strip()), "")
    receipt = {**{key: identity[key] for key in ("request_id", "harness_version", "harness_digest")},
               "session_id": session_id, "opencode_version": OPENCODE_VERSION, "component_protocol": PROTOCOL}
    return validate_evidence({**receipt, "harness_receipt": receipt,
        "answer": answer, "messages": messages, "api_calls": calls, "usage": {"total_tokens": total},
        "runtime_report": runtime_report})
