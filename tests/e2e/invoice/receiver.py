"""The invoice fixture business receives and observes native candidates over HTTP."""
from __future__ import annotations

import json
import re
import secrets
import threading
from dataclasses import asdict
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler
from pathlib import Path

from rsi_platform.infrastructure.files import write_json

# The fixture reuses the old single-resource loaders to observe native runtime execution.
from rsi_platform.integrations.harnesses.legacy.runtime import LocalSkillBody, NativePrompt
from rsi_platform.receiver import (
    COVERAGE,
    TRACE_FORMAT,
    UPLOAD_FORMAT,
    canonical,
    restore_execution_upload,
    validate_run_request,
)

from .claude_code import PROMPT, RULES, SKILL, run_claude
from .dsh import read_object, send
from .runtimes import run_native
from .scenario import BASE_SKILL, OPENCODE_AGENT_FILE, PERSONA_SELECTOR, SKILL_PATH
from .slots import make_binding

UPLOAD_BODY_LIMIT = 2_000_000


def now():
    return datetime.now(timezone.utc).isoformat()


class NativeInvoiceService:
    def __init__(self, root, token, facts, command, modules, upload_namespace):
        self.root, self.token, self.facts = root, token, facts
        self.command, self.modules, self.upload_namespace = command, modules, upload_namespace
        self.root.mkdir()
        self.lock, self.slots = threading.Lock(), threading.BoundedSemaphore(2)

    def capabilities(self):
        return {"runtime": self.facts, "evidence_stage": "native", "git_harness": self.upload_namespace,
                "harness_bundle_format": UPLOAD_FORMAT, "trace_format": TRACE_FORMAT}

    def run_runtime(self, workspace, native, adapter, task):
        artifact = self.facts["artifact_digest"]
        family, version = self.facts["family"], self.facts["runtime_version"]
        rule = "cordis.patch.yml" if family == "dsh" else "project/AGENTS.md"
        skill = native / SKILL_PATH
        if skill.is_file():
            source = skill
            loader = LocalSkillBody(make_binding(family, version, "skill"), artifact, BASE_SKILL)
            text = source.read_text(encoding="utf-8").split("\n---\n", 1)[1]
            options = {"skill_name": source.parent.name, "instruction_files": (native / rule,)}
        else:
            source = native / rule
            component = "persona" if family == "dsh" else "rules"
            loader = NativePrompt(make_binding(family, version, component), artifact, adapter.files[rule])
            text = loader.project(source.read_text(encoding="utf-8"))
            options = {}
        session, output, events, calls, visible, extra = run_native(self.command, workspace, loader,
                                                                    source, text, task, modules=self.modules, **options)
        return session, output, {"loader": family, "events": events, "model_calls": calls,
                                 "model_request_digest": visible["digest"], **extra}

    def execute(self, workspace, body):
        key = body["request_id"]
        started = now()
        try:
            candidate, adapter, delivery = restore_execution_upload(
                body["harness_bundle"], self.facts, "native", **self.upload_namespace)
            family = self.facts["family"]
            allowed = {
                "claude-code": {RULES, PROMPT, SKILL},
                "opencode": {"project/AGENTS.md", OPENCODE_AGENT_FILE, SKILL_PATH},
                "dsh": {"cordis.patch.yml", SKILL_PATH},
            }[family]
            if candidate.native["files"].keys() - allowed or any(grant.path not in allowed for grant in adapter.grants):
                raise ValueError("The native invoice fixture has no loader evidence for this target")
            if OPENCODE_AGENT_FILE in candidate.native["files"] and len(candidate.native["files"]) != 1:
                raise ValueError("The named OpenCode Agent fixture expects its standalone project config")
            for grant in adapter.grants:
                if grant.path == "cordis.patch.yml" and grant.selector != tuple(PERSONA_SELECTOR):
                    raise ValueError("The DSH invoice fixture observes Persona prefix only")
                if grant.path == OPENCODE_AGENT_FILE and grant.selector != ("agent", "invoice-auditor", "prompt"):
                    raise ValueError("The OpenCode Agent fixture observes invoice-auditor prompt only")
            native = workspace / "native"
            adapter.materialize(candidate, native)
            runtime_started = now()
            task = body["task"]
            if family == "claude-code":
                session, output, calls, visible, usage = run_claude(
                    Path(self.command[0]), workspace, native, candidate.native["files"], task)
                payload = {"model_requests": calls, "visible_assets": visible}
            elif OPENCODE_AGENT_FILE in candidate.native["files"]:
                loader = NativePrompt(make_binding("opencode", self.facts["runtime_version"], "agent-prompt"),
                                      self.facts["artifact_digest"], adapter.files[OPENCODE_AGENT_FILE])
                source = native / OPENCODE_AGENT_FILE
                session, output, _, calls, visible, activation = run_native(
                    self.command, workspace, loader, source, loader.project(source.read_text(encoding="utf-8")),
                    task, modules=self.modules)
                payload = {"model_requests": calls, "visible_request_digest": visible["digest"], **activation}
                usage = {}
            else:
                session, output, trace = self.run_runtime(workspace, native, adapter, task)
                payload = {"model_requests": trace["model_calls"], "visible_request_digest": trace["model_request_digest"]}
                usage = {}
            runtime_ended = now()
            evidence = {
                "kind": adapter.component.evidence, "request_id": key, "session_id": session, "stage": "native",
                "observations": adapter.observations(adapter.observe(native)),
                "tree_digest": adapter.observe_tree(native, candidate),
            }
            receipt = {
                "request_id": key, "candidate_id": candidate.id, "native_digest": candidate.native_digest,
                "binding": asdict(candidate.binding), "runtime_lock": adapter.lock, "session_id": session,
                "activation_evidence": evidence, **delivery.reference(candidate.id),
            }
            root = {"span_id": "business", "parent_span_id": None, "kind": "business", "name": "invoice_payable",
                    "started_at": started, "ended_at": now(), "status": "completed"}
            runtime = {"span_id": "runtime", "parent_span_id": "business", "kind": "runtime",
                       "name": self.facts["family"], "started_at": runtime_started, "ended_at": runtime_ended,
                       "status": "completed", "attributes": {"runtime_id": self.facts["runtime_id"],
                                                             "session_id": session, "git_commit": delivery.commit}}
            spans = [root, runtime]
            events = [
                {"seq": 1, "span_id": "business", "at": started, "type": "business.input", "data": {"task": task}},
                {"seq": 2, "span_id": "runtime", "at": runtime_ended, "type": "runtime.activation", "data": evidence},
                {"seq": 3, "span_id": "runtime", "at": runtime_ended, "type": "model.requests", "data": payload},
                {"seq": 4, "span_id": "business", "at": runtime_ended, "type": "business.output", "data": {"text": output}},
            ]
            coverage = dict.fromkeys(COVERAGE, {"status": "not_applicable"})
            for name in ("business", "runtime", "model"):
                coverage[name] = {"status": "captured"}
            if usage:
                coverage["usage"] = {"status": "captured"}
            else:
                coverage["usage"] = {"status": "unavailable", "reason": "Usage is not collected by this demo runtime"}
            if any(path.endswith("/SKILL.md") for path in candidate.native["files"]):
                coverage["tools"] = {"status": "partial", "reason": "Native Skill evidence is captured in the fixture model trace"}
            trace = {"format": TRACE_FORMAT, "trace_id": key, "request_id": key, "spans": spans, "events": events,
                     "coverage": coverage, "activation": evidence, "attachments": []}
            result = {"request_id": key, "state": "completed", "receipt": receipt,
                      "trace": trace, "output": output, "usage": usage}
        except Exception as exc:
            trace = {"format": TRACE_FORMAT, "request_id": key, "trace_id": key,
                     "spans": [{"span_id": "business", "parent_span_id": None, "name": "invoice_payable", "kind": "business",
                                "started_at": started, "ended_at": now(), "status": "failed"}], "events": [],
                     "attachments": [], "coverage": dict.fromkeys(COVERAGE, {"status": "not_applicable"})}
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
