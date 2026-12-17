"""The invoice fixture business receives and observes native candidates over HTTP."""
from __future__ import annotations

import json
import re
import secrets
import threading
from dataclasses import asdict
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler

from rsi_platform.infrastructure.files import write_json

from rsi_platform.receiver import (
    CANONICAL_TRACE_FORMAT,
    UPLOAD_FORMAT,
    canonical,
    restore_execution_upload,
    split_skill_document,
    validate_run_request,
)

from .http_fixture import read_object, send
from .runtimes import run_native
from .scenario import OPENCODE_AGENT_FILE, SKILL_PATH, agent_prompt_selector

UPLOAD_BODY_LIMIT = 2_000_000


def now():
    return datetime.now(timezone.utc).isoformat()


class NativeInvoiceService:
    def __init__(self, root, token, facts, command, modules, upload_namespace, *, baseline_commit, business_versions):
        self.root, self.token, self.facts = root, token, facts
        self.command, self.modules, self.upload_namespace = command, modules, upload_namespace
        self.baseline_commit, self.business_versions = baseline_commit, business_versions
        self.root.mkdir()
        self.lock, self.slots = threading.Lock(), threading.BoundedSemaphore(2)

    def capabilities(self):
        facts = {"runtime": self.facts, "evidence_stage": "native", "git_harness": self.upload_namespace,
                 "harness_bundle_format": UPLOAD_FORMAT, "trace_format": CANONICAL_TRACE_FORMAT,
                 "active_harness": {"git_commit": self.baseline_commit, "dirty": False}}
        if self.business_versions is not None:
            facts["business_versions"] = self.business_versions
        return facts

    def run_runtime(self, workspace, native, task):
        version = self.facts["runtime_version"]
        rule = native / "project/AGENTS.md"
        agent = native / OPENCODE_AGENT_FILE
        skill = native / SKILL_PATH
        named_agent = agent.is_file()
        if named_agent:
            source = agent
            group, agent_name, field = agent_prompt_selector(version)
            config = json.loads(source.read_bytes())
            if set(config) - {"$schema"} != {group} or set(config[group]) != {agent_name}:
                raise ValueError("OpenCode config must describe only the bound Agent")
            text = config[group][agent_name][field]
            options = {"agent_name": agent_name}
        elif skill.is_file():
            source = skill
            _, text = split_skill_document(SKILL_PATH, source.read_text(encoding="utf-8"))
            options = {"skill_name": source.parent.name, "instruction_files": (rule,)}
        else:
            source = rule
            text = source.read_text(encoding="utf-8")
            options = {"instruction_files": (rule,)}
        session, output, calls, visible, activation = run_native(self.command, workspace, version, source, text, task,
                                                                 modules=self.modules, **options)
        usage = {}
        if not named_agent:
            counts = [call["fixture_usage"] for call in calls]
            usage = {key: sum(call[key] for call in counts) for key in ("input_tokens", "output_tokens")}
            usage["total_tokens"] = sum(usage.values())
        payload = {"model_requests": calls, "visible_request_digest": visible["digest"], **activation}
        return session, output, payload, usage

    def execute(self, workspace, body):
        key = body["request_id"]
        started = now()
        try:
            candidate, native_bundle, delivery = restore_execution_upload(
                body["harness_bundle"], self.facts, "native", **self.upload_namespace)
            family = self.facts["family"]
            allowed = {"project/AGENTS.md", OPENCODE_AGENT_FILE, SKILL_PATH}
            if candidate.native["files"].keys() - allowed or any(grant.path not in allowed for grant in native_bundle.grants):
                raise ValueError("The native invoice fixture has no loader evidence for this target")
            if OPENCODE_AGENT_FILE in candidate.native["files"] and len(candidate.native["files"]) != 1:
                raise ValueError("The named OpenCode Agent fixture expects its standalone project config")
            selector = agent_prompt_selector(self.facts["runtime_version"])
            if any(grant.path == OPENCODE_AGENT_FILE and grant.selector != selector for grant in native_bundle.grants):
                raise ValueError("The OpenCode Agent fixture observes invoice-auditor prompt only")
            native = workspace / "native"
            native_bundle.materialize(candidate, native)
            runtime_started = now()
            task = body["task"]
            session, output, payload, usage = self.run_runtime(workspace, native, task)
            runtime_ended = now()
            evidence = {
                "kind": native_bundle.component.evidence, "request_id": key, "session_id": session, "stage": "native",
                "observations": native_bundle.observations(native_bundle.observe(native)),
                "tree_digest": native_bundle.observe_tree(native, candidate),
            }
            receipt = {
                "request_id": key, "candidate_id": candidate.id, "native_digest": candidate.native_digest,
                "binding": asdict(candidate.binding), "runtime_lock": native_bundle.runtime_lock, "session_id": session,
                "activation_evidence": evidence, **delivery.reference(candidate.id),
            }
            if self.business_versions is not None:
                receipt["business_versions"] = self.business_versions
            root = {"span_id": "business", "parent_span_id": None, "kind": "business", "name": "invoice_payable",
                    "started_at": started, "ended_at": now(), "status": "completed"}
            runtime = {"span_id": "runtime", "parent_span_id": "business", "kind": "runtime",
                       "name": self.facts["family"], "started_at": runtime_started, "ended_at": runtime_ended,
                       "status": "completed", "attributes": {"runtime_id": self.facts["runtime_id"],
                                                             "session_id": session, "git_commit": delivery.commit}}
            spans = [root, runtime]
            events = [
                {"seq": 1, "span_id": "business", "at": started, "type": "step.input",
                 "data": {"content": {"kind": "inline", "value": task}}},
                {"seq": 2, "span_id": "runtime", "at": runtime_started, "type": "runtime.started",
                 "data": {"runtime_id": self.facts["runtime_id"], "family": family,
                          "runtime_version": self.facts["runtime_version"], "session_id": session}},
                {"seq": 3, "span_id": "runtime", "at": runtime_ended, "type": "runtime.activation", "data": evidence},
                {"seq": 4, "span_id": "runtime", "at": runtime_ended, "type": "model.summary", "data": payload},
                {"seq": 5, "span_id": "business", "at": runtime_ended, "type": "step.output",
                 "data": {"content": {"kind": "inline", "value": output}}},
            ]
            coverage = {"run": {"status": "captured"},
                        "model": {"status": "partial", "reason": "Deterministic model summary"},
                        "execution": {"status": "partial", "reason": "Only invocation and activation are recorded"},
                        "artifacts": {"status": "not_applicable"}}
            trace = {"format": CANONICAL_TRACE_FORMAT, "trace_id": key, "request_id": key,
                     "spans": spans, "events": events, "coverage": coverage, "activation": evidence, "attachments": []}
            result = {"request_id": key, "state": "completed", "receipt": receipt,
                      "trace": trace, "output": {"media_type": "text/plain", "content": {"kind": "inline", "value": output}},
                      "usage": usage}
        except Exception as exc:
            trace = {"format": CANONICAL_TRACE_FORMAT, "request_id": key, "trace_id": key,
                     "spans": [{"span_id": "business", "parent_span_id": None, "name": "invoice_payable", "kind": "business",
                                "started_at": started, "ended_at": now(), "status": "failed"}], "events": [],
                     "attachments": [], "activation": None,
                     "coverage": dict.fromkeys(("run", "model", "execution", "artifacts"), {"status": "not_applicable"})}
            result = {"request_id": key, "state": "failed", "trace": trace,
                      "error": {"code": "invoice_runtime_failed", "message": str(exc)}}
        finally:
            write_json(workspace / "result.json", result)
            self.slots.release()


class QuietHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def authorized(self) -> bool:
        authorized = secrets.compare_digest(self.headers.get("Authorization", "").encode(), f"Bearer {self.server.business.token}".encode())
        if not authorized:
            send(self, 401, {"error": "unauthorized"})
        return authorized

    def do_GET(self):
        if not self.authorized():
            return
        service = self.server.business
        if self.path == "/v1/capabilities":
            return send(self, 200, service.capabilities())
        match = re.fullmatch(r"/v1/runs/([0-9a-f]{64})", self.path)
        if match:
            path = service.root / match[1] / "result.json"
            if path.is_file():
                return send(self, 200, json.loads(path.read_bytes()))
        send(self, 404, {"error": "route or run not found"})

    def do_POST(self):
        if not self.authorized():
            return
        if self.path != "/v1/runs":
            return send(self, 404, {"error": "unknown route"})
        service = self.server.business
        try:
            body = read_object(self, limit=UPLOAD_BODY_LIMIT)
            validate_run_request(body, experiment=True)
            validate_task(body["task"])
        except (KeyError, TypeError, ValueError, RuntimeError) as exc:
            return send(self, 400, {"error": str(exc)})
        key = body["request_id"]
        workspace = service.root / key
        with service.lock:
            if workspace.exists():
                request = workspace / "request.json"
                if not request.is_file() or canonical(json.loads(request.read_bytes())) != canonical(body):
                    return send(self, 409, {"error": "request ID conflict"})
            else:
                if not service.slots.acquire(blocking=False):
                    return send(self, 503, {"error": "Business demo workers busy"})
                try:
                    workspace.mkdir(mode=0o700)
                    write_json(workspace / "request.json", body)
                    write_json(workspace / "result.json", {"request_id": key, "state": "queued"})
                    threading.Thread(target=service.execute, args=(workspace, body), daemon=True).start()
                except Exception:
                    service.slots.release()
                    raise
        send(self, 202, {"request_id": key, "state": "queued"})


def validate_task(task: dict) -> None:
    if not isinstance(task, dict) or set(task) != {"question", "quantity", "unit_price_cents", "adjustment_cents"}:
        raise ValueError("unexpected public invoice fields")
    if not isinstance(task["question"], str) or not task["question"].strip():
        raise ValueError("invalid invoice question")
    numbers = tuple(task[key] for key in ("quantity", "unit_price_cents", "adjustment_cents"))
    if any(type(n) is not int or not 0 <= n < 100_000 for n in numbers) or numbers[2] > numbers[0] * numbers[1]:
        raise ValueError("invalid invoice amounts")
