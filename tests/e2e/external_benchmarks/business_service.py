"""Run candidate rules and Skills through the original native solver."""

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime, timezone
from math import ceil
from pathlib import Path
from threading import Lock

from harness_seed import RULE, SKILL, SKILL_INSTRUCTION, SKILL_NAME, files_for
from harnesslens.benchmarks.crm_eval import executable
from harnesslens.core.config import opencode_version
from harnesslens.core.model_config import connection, generation_options
from harnesslens.evaluation.native_benchmark import native_attempts, run_trial
from harnesslens.harnesses.channel_preflight import CandidateRuntimeError
from providers import digest_file
from rsi_platform.infrastructure.files import write_json
from rsi_platform.receiver import (
    BUNDLE_COMPONENT,
    BUNDLE_PROTOCOL,
    COVERAGE,
    MAX_ATTACHMENT_BYTES,
    TRACE_FORMAT,
    UPLOAD_FORMAT,
    Binding,
    attachment_path,
    catalog_revision,
    digest,
    restore_execution_upload,
    runtime_identity,
    split_skill_document,
    validate_run_request,
)
from service_http import RequestError

_ARTIFACTS = {"submitted-report": ("answer.txt", "text/plain"),
              "model-requests": ("api_calls.jsonl", "application/x-ndjson"),
              "native-events": ("workspace/.runtime/harnesslens/events.jsonl", "application/x-ndjson"),
              "native-output": ("stdout.jsonl", "application/x-ndjson")}
_ROUTE = re.compile(r"/v1/runs/([0-9a-f]{64})(?:/artifacts/([a-z-]+))?")


def now():
    return datetime.now(timezone.utc).isoformat()


def span(identity, parent, kind, name, start, end, state, **attributes):
    return {"span_id": identity, "parent_span_id": parent, "name": name, "kind": kind,
            "started_at": start, "ended_at": end, "status": state, "attributes": attributes}


class BusinessService:
    def __init__(self, dataset, token, root, parallel):
        binary = executable()
        self.version = opencode_version(binary)
        if self.version != "1.18.32":
            raise ValueError(f"The DataClaw and FDA reference executor requires OpenCode 1.18.32, found {self.version}")
        self.dataset, self.root = dataset, root
        self.tokens = {"business": token}
        self.executor = ThreadPoolExecutor(max_workers=parallel)
        self.lock = Lock()
        self.revision = catalog_revision("opencode", self.version)
        self.artifact = digest({"opencode": digest_file(binary),
                                "solver": digest_file(Path(run_trial.__code__.co_filename))})
        self.binding = Binding(f"{dataset.name}-opencode-business", "native-http-v1", f"{dataset.name}.opencode",
                               "opencode", self.version, BUNDLE_PROTOCOL, self.revision, dataset.name)
        self.facts = runtime_identity(self.binding, self.artifact)
        model = connection("execution")
        self.solver_identity = {key: model[key] for key in ("api", "model", "base_url")}
        self.solver_identity["generation"] = generation_options("execution", api=model["api"])

    def handle(self, handler, scope):
        route = _ROUTE.fullmatch(handler.path)
        if handler.command == "GET" and handler.path == "/v1/capabilities":
            handler.reply(200, {"runtime": self.facts, "evidence_stage": "native", "harness_bundle_format": UPLOAD_FORMAT,
                                "execution_budget_seconds": ceil(self.dataset.adapter.limits().timeout_s * native_attempts()),
                                "trace_format": TRACE_FORMAT, "git_harness": {"business_id": self.binding.agent_id,
                                "harness_id": self.dataset.name}, "benchmark_environment_revision": self.dataset.environment,
                                "benchmark_evidence": {"artifact_ids": list(_ARTIFACTS), "event_types": ["business.input", "runtime.activation",
                                                                                                      "model.summary", "business.output"]}})
        elif handler.command == "POST" and handler.path == "/v1/runs":
            self.submit(handler)
        elif handler.command == "GET" and route:
            self.read(handler, *route.groups())
        else:
            raise RequestError(404, "missing_route", "Unknown business operation")

    def submit(self, handler):
        body = handler.payload()
        validate_run_request(body, experiment=True)
        key = body["request_id"]
        task = body["task"]
        task_id = task["task_id"]
        if self.dataset.cases.get(task_id) != task:
            raise ValueError("Task fields differ from the registered business task")
        root = self.root / key
        with self.lock:
            marker = root / "request.json"
            if marker.exists():
                if json.loads(marker.read_bytes())["payload_digest"] != digest(body):
                    raise RequestError(409, "idempotency_conflict", "Business request payload differs")
            else:
                write_json(marker, {"payload_digest": digest(body)})
                self.executor.submit(self.execute, key, task_id, task, body["harness_bundle"], root)
        handler.reply(202, {"request_id": key, "state": "queued"})

    def read(self, handler, key, artifact):
        root = self.root / key
        if not (root / "request.json").is_file():
            raise RequestError(404, "run_missing", "Business request was not found")
        result_path = root / "result.json"
        if not result_path.is_file():
            handler.reply(200, {"request_id": key, "state": "running"})
            return
        result = json.loads(result_path.read_bytes())
        if artifact is None:
            handler.reply(200, result)
        elif artifact in {item["artifact_id"] for item in result["trace"]["attachments"]}:
            relative, media_type = _ARTIFACTS[artifact]
            handler.reply(200, (root / relative).read_bytes(), content_type=media_type)
        else:
            raise RequestError(404, "artifact_missing", "Business attachment was not found")

    def execute(self, key, task_id, task, upload, root):
        start = now()
        try:
            self.dataset.verify_execution_assets()
            candidate, native_bundle, delivery = restore_execution_upload(upload, self.facts, "native",
                                                                     business_id=self.binding.agent_id,
                                                                     harness_id=self.dataset.name)
            files = candidate.native["files"]
            paths = set(files_for(self.dataset.name))
            if files.keys() != paths or native_bundle.files.keys() != paths or not files[RULE].strip():
                raise ValueError("The candidate must contain the native files for this Benchmark")
            native = root / "native-upload"
            native_bundle.materialize(candidate, native)
            loaded = {path.removeprefix("project/"): (native / path).read_text(encoding="utf-8") for path in sorted(paths)}
            manifest = {"files": [{"path": path, "content": text} for path, text in loaded.items()]}
            skill = SKILL.removeprefix("project/") if SKILL in paths else None
            if skill:
                manifest["instructions"] = [SKILL_INSTRUCTION]
            runtime_start = now()
            row = self.run_native(root, task_id, delivery.commit, manifest)
            self.dataset.verify_execution_assets()
            end = now()
            session = row["primary_session_id"]
            self.check_activation(root, row, loaded, session, skill)
            evidence = {"kind": BUNDLE_COMPONENT.evidence, "request_id": key, "session_id": session, "stage": "native",
                        "tree_digest": native_bundle.observe_tree(native, candidate),
                        "observations": native_bundle.observations(native_bundle.observe(native))}
            receipt = {"request_id": key, "candidate_id": candidate.id, "session_id": session,
                       "native_digest": candidate.native_digest, "binding": asdict(candidate.binding),
                       "runtime_lock": native_bundle.runtime_lock, "activation_evidence": evidence, **delivery.reference(candidate.id)}
            root_span = span("business", None, "business", self.dataset.name, start, end, "completed")
            native_span = span("runtime", "business", "runtime", "opencode", runtime_start, end, "completed", session_id=session,
                               runtime_id=candidate.binding.runtime_id, git_commit=delivery.commit)
            messages = [{"role": item.get("role"), "content": str(item.get("content", ""))[-450:],
                         "tool_calls": [call.get("name") for call in item.get("tool_calls", [])]}
                        for item in row["messages"] if item.get("role") in {"assistant", "tool"}][-8:]
            events = [
                {"seq": 1, "span_id": "business", "at": start, "type": "business.input", "data": {"task": task}},
                {"seq": 2, "span_id": "runtime", "at": end, "type": "runtime.activation", "data": evidence},
                {"seq": 3, "span_id": "runtime", "at": end, "type": "model.summary",
                 "data": {"messages": messages, "usage": row["usage"], "tool_calls": row["n_tool_calls"]}},
                {"seq": 4, "span_id": "business", "at": end, "type": "business.output",
                 "data": {"submission_source": row["submission_source"], "length": len(row["answer"])}},
            ]
            usage = row["usage"]
            trace = {"format": TRACE_FORMAT, "request_id": key, "trace_id": key, "spans": [root_span, native_span],
                     "events": events, "coverage": {**dict.fromkeys(COVERAGE, {"status": "captured"}),
                     "external_io": {"status": "partial", "reason": "Tool exchanges are recorded through the native model stream"}},
                     "attachments": self.attachments(root, key), "activation": evidence,
                     "extensions": {"environment_revision": self.dataset.environment, "solver": self.solver_identity,
                                    "verification_level": row["runtime_load_report"]["verification_level"]}}
            if skill:
                trace["extensions"]["loaded_skill"] = SKILL_NAME
            result = {"request_id": key, "state": "completed", "receipt": receipt, "trace": trace,
                      "output": row["answer"], "usage": usage}
        except Exception as exc:
            write_json(root / "failure.json", {"type": type(exc).__name__, "message": str(exc)})
            error = {"code": "native_business_failed", "message": "The native business execution failed"}
            trace = {"format": TRACE_FORMAT, "request_id": key, "trace_id": key,
                     "spans": [span("business", None, "business", self.dataset.name, start, now(), "failed")],
                     "events": [], "coverage": dict.fromkeys(COVERAGE, {"status": "partial", "reason": error["code"]}),
                     "attachments": self.attachments(root, key)}
            result = {"request_id": key, "state": "failed", "trace": trace, "error": error}
        write_json(root / "result.json", result)

    def run_native(self, root, task_id, version, manifest):
        native = self.dataset.adapter
        attempts = native_attempts()
        signature = {"dataset": self.dataset.environment, "solver": self.solver_identity}
        for attempt in range(attempts):
            try:
                with native.execution_context() as resources:
                    return run_trial(native, resources, root, task_id, 0, 0, "HTTP", version, manifest,
                                     native.limits(), signature, execute_only=True)
            except CandidateRuntimeError:
                raise
            except Exception:
                if attempt + 1 == attempts or not (root / "trial.jsonl").is_file():
                    raise
                time.sleep(attempt + 1)

    @staticmethod
    def check_activation(root, row, loaded, session, skill):
        workspace = root / "workspace"
        observed = (workspace / "AGENTS.md").read_text(encoding="utf-8")
        rules = loaded["AGENTS.md"]
        expected = "\n\n".join([rules, SKILL_INSTRUCTION]) if skill else rules
        config = row["runtime_load_report"]["effective_config"]
        if not session or observed.strip() != expected.strip() or str(workspace / "AGENTS.md") not in config["instructions"]:
            raise ValueError("OpenCode did not load the expected candidate rules")
        with (root / "api_calls.jsonl").open() as stream:
            calls = (json.loads(line) for line in stream if line.strip())
            messages = [entry for call in calls if call.get("session_id") == session
                        for entry in (call.get("request") or {}).get("messages", [])]
        if not any(rules.strip() in message_text(entry) for entry in messages
                   if entry.get("role") in {"system", "developer"}):
            raise ValueError("Candidate rules did not reach the activated OpenCode session")
        if skill:
            path = workspace / skill
            _, body = split_skill_document(skill, loaded[skill])
            body = body.strip()
            skill_paths = config.get("skills", {}).get("paths", [])
            if path.read_text(encoding="utf-8") != loaded[skill] or str(path.parent.parent) not in skill_paths:
                raise ValueError("OpenCode did not register the expected native Skill")
            if not body or not any(body in message_text(entry) for entry in messages if entry.get("role") == "tool"):
                raise ValueError("Candidate Skill body did not reach the activated OpenCode session")

    @staticmethod
    def attachments(root, key):
        result = []
        for artifact, (relative, media_type) in _ARTIFACTS.items():
            path = root / relative
            if path.is_file() and path.stat().st_size <= MAX_ATTACHMENT_BYTES:
                result.append({"artifact_id": artifact, "media_type": media_type, "size_bytes": path.stat().st_size,
                               "sha256": digest_file(path)[7:], "uri": attachment_path(key, artifact)})
        return result


def message_text(entry):
    content = entry.get("content")
    if isinstance(content, list):
        return "\n".join(item["text"] for item in content
                         if isinstance(item, dict) and isinstance(item.get("text"), str))
    return content if isinstance(content, str) else ""
