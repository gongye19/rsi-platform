"""A small research-QA business that runs OpenCode against a local literature database."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import sqlite3
import subprocess
import threading
from dataclasses import asdict
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler
from pathlib import Path

from rsi_platform.infrastructure.files import write_json
from rsi_platform.receiver import (COVERAGE, TRACE_FORMAT, UPLOAD_FORMAT, attachment_path, canonical, parse_json_output,
                                   restore_execution_upload, validate_run_request)
from rsi_platform.receiver.model_gateway import ModelGateway, serving

HERE = Path(__file__).resolve().parent
RULE = "project/AGENTS.md"
BASE = "Use battery_lookup to ground the answer in the literature database."
BETTER = BASE + " For every answer, include the DOI from the retrieved record in citations."
ARTIFACTS = {"opencode-events": ("opencode.stdout.jsonl", "application/x-ndjson"),
             "model-exchanges": ("provider.jsonl", "application/x-ndjson"),
             "research-answer": ("research-answer.json", "application/json")}


def now():
    return datetime.now(timezone.utc).isoformat()


def saw_model_text(calls, session, roles, text):
    for call in calls:
        if call.get("session_id") != session:
            continue
        for message in call["request"]["messages"]:
            if message.get("role") not in roles:
                continue
            content = message.get("content")
            if isinstance(content, list):
                content = "\n".join(part["text"] for part in content if isinstance(part, dict)
                                    and isinstance(part.get("text"), str))
            if isinstance(content, str) and text in content:
                return True
    return False


def make_database(root):
    source = (HERE / "corpus.json").read_bytes()
    corpus = json.loads(source)
    path = root / "literature.sqlite3"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE papers (topic TEXT PRIMARY KEY, answer TEXT NOT NULL, doi TEXT NOT NULL)")
        conn.executemany("INSERT INTO papers VALUES (:topic, :answer, :doi)", corpus)
    return path, hashlib.sha256(source).hexdigest(), corpus


def artifact(path, request_id, artifact_id, media_type):
    payload = path.read_bytes()
    content = ({"content_b64": base64.b64encode(payload).decode()} if len(payload) <= 8_192
               else {"uri": attachment_path(request_id, artifact_id)})
    return {"artifact_id": artifact_id, "media_type": media_type, "size_bytes": len(payload),
            "sha256": hashlib.sha256(payload).hexdigest(), **content}


def span(sid, parent, name, kind, start, end, status="completed"):
    return {"span_id": sid, "parent_span_id": parent, "name": name, "kind": kind,
            "started_at": start, "ended_at": end, "status": status}


def link_modules(directory, modules, version):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "node_modules").symlink_to(modules, target_is_directory=True)
    dependencies = {"@opencode-ai/plugin": version}
    write_json(directory / "package.json", {"private": True, "type": "module", "dependencies": dependencies})
    write_json(directory / "package-lock.json", {"lockfileVersion": 3, "packages": {"": {"dependencies": dependencies}}})


class ResearchBusiness:
    make_database = staticmethod(make_database)
    harness_files = frozenset({RULE})
    tool_file = HERE / "battery_lookup.ts"
    gateway_timeout = 30
    agent_timeout = 45
    model_output_limit = 2048

    def __init__(self, root, token, facts, namespace, baseline, binary, modules, model_url, model, model_key="", *,
                 model_options=None, max_parallel_runs=2):
        if type(max_parallel_runs) is not int or max_parallel_runs < 1:
            raise ValueError("max_parallel_runs must be a positive integer")
        self.root, self.token, self.facts, self.namespace = root, token, facts, namespace
        self.baseline, self.binary, self.modules = baseline, binary, modules
        self.model_url, self.model, self.model_key = model_url, model, model_key
        self.model_options = model_options
        self.root.mkdir()
        self.database, self.database_revision, self.corpus = self.make_database(root)
        self.lock, self.slots = threading.Lock(), threading.BoundedSemaphore(max_parallel_runs)

    def capabilities(self):
        return {"runtime": self.facts, "evidence_stage": "native", "git_harness": self.namespace,
                "harness_bundle_format": UPLOAD_FORMAT, "trace_format": TRACE_FORMAT,
                "active_harness": {"git_commit": self.baseline, "dirty": False}}

    def prepare(self, task, workspace):
        question = " ".join(task["question"].split())
        matches = [row["topic"] for row in self.corpus if any(key in question.casefold() for key in row["aliases"])]
        if len(matches) != 1:
            raise ValueError("Question must match one topic in the local literature corpus")
        topic, = matches
        write_json(workspace / "research-context.json", {"topic": topic, "database": str(self.database),
                                                          "database_revision": self.database_revision})
        return question, topic

    def prompt(self, question):
        return f"研究问题：{question}\n请查询 battery_lookup，然后输出 JSON，字段为 answer 和 citations（DOI 字符串数组）。"

    def verify(self, reply, evidence):
        return any(reply["answer"] == row.get("answer") and reply["citations"] == [row.get("doi")] for row in evidence)

    def parse_reply(self, text):
        reply = parse_json_output(text, dict)
        if (not isinstance(reply.get("answer"), str)
                or not isinstance(reply.get("citations"), list)
                or not all(isinstance(doi, str) for doi in reply["citations"])):
            raise ValueError("Expected a research response with answer and citations")
        return reply

    def failed_reply(self, errors):
        raise ValueError("OpenCode reported a failed research run")

    def configure_harness(self, native, config_dir):
        return {}, []

    def task_prompt(self, question, native):
        return self.prompt(question)

    def check_harness_files(self, files):
        if set(files) != self.harness_files:
            raise ValueError("The candidate's native file set differs from the research harness")

    def install_tools(self, config_dir):
        tools = config_dir / "tools"
        tools.mkdir()
        (tools / "battery_lookup.ts").write_bytes(self.tool_file.read_bytes())

    def runtime_command(self, args, workspace, config_dir, env, gateway_port):
        sandbox = Path("/usr/bin/sandbox-exec")
        if not sandbox.is_file():
            return args
        profile = (f'(version 1) (allow default) (deny network-outbound) '
                   f'(allow network-outbound (remote tcp "localhost:{gateway_port}"))')
        return [str(sandbox), "-p", profile, *args]

    def lookup_evidence(self, native_events, workspace):
        used = [json.loads(row["part"]["state"]["output"]) for row in native_events if row["type"] == "tool_use"
                and row["part"]["tool"] == "battery_lookup" and row["part"]["state"]["status"] == "completed"]
        if not used or any(row.get("database_revision") != self.database_revision for row in used):
            raise ValueError("OpenCode did not return a result from this run's literature database")
        return used

    def failure_code(self, exc):
        return "research_run_failed"

    def verify_harness_activation(self, native, session, calls):
        rules = (native / RULE).read_text().strip()
        if not saw_model_text(calls, session, {"system", "developer"}, rules):
            raise ValueError("The candidate rules were not observed at the actual model boundary")

    def run_agent(self, workspace, question, native, request_id):
        config_dir = workspace / "config"
        config_dir.mkdir()
        harness_config, agent_flags = self.configure_harness(native, config_dir)
        self.install_tools(config_dir)
        (config_dir / "session.mjs").write_text(
            'export default async () => ({"chat.headers": async (input, output) => {'
            'output.headers["x-business-session-id"] = input.sessionID; }});\n', encoding="utf-8")
        env = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL") if key in os.environ}
        for key in ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "TMPDIR"):
            directory = workspace / key.lower()
            directory.mkdir()
            env[key] = str(directory)
        if self.modules:
            for directory in (workspace, config_dir, Path(env["XDG_CONFIG_HOME"]) / "opencode"):
                link_modules(directory, self.modules, self.facts["runtime_version"])
        env.update(OPENCODE_CONFIG=str(config_dir / "opencode.json"), OPENCODE_CONFIG_DIR=str(config_dir),
                   OPENCODE_DISABLE_PROJECT_CONFIG="1", OPENCODE_DISABLE_DEFAULT_PLUGINS="1",
                   OPENCODE_DISABLE_AUTOUPDATE="1", OPENCODE_DISABLE_MODELS_FETCH="1")
        token = secrets.token_urlsafe(24)
        with serving(ModelGateway(base_url=self.model_url, key=self.model_key, local_token=token, timeout=self.gateway_timeout,
                                   path=workspace / "provider.jsonl", request_id=request_id, provider="battery-gateway",
                                   request_options=self.model_options)) as gateway:
            model = f"research/{self.model}"
            write_json(config_dir / "opencode.json", {
                "model": model, "small_model": model, "enabled_providers": ["research"],
                "instructions": [str(native / RULE)], "plugin": [(config_dir / "session.mjs").as_uri()],
                "provider": {"research": {"npm": "@ai-sdk/openai-compatible",
                    "options": {"baseURL": f"http://127.0.0.1:{gateway.server_port}/v1", "apiKey": token},
                    "models": {self.model: {"name": self.model,
                                            "limit": {"context": 32000, "output": self.model_output_limit}}}}},
                "agent": {"build": {"steps": 5}}, "permission": {"*": "deny", "battery_lookup": "allow"},
                "compaction": {"auto": False},
                **harness_config,
            })
            args = [str(self.binary), "run", "--format", "json", "--dir", str(workspace), *agent_flags, "--",
                    self.task_prompt(question, native)]
            args = self.runtime_command(args, workspace, config_dir, env, gateway.server_port)
            with (workspace / "opencode.stdout.jsonl").open("wb") as stdout, (workspace / "opencode.stderr.log").open("wb") as stderr:
                proc = subprocess.run(args, env=env, cwd=workspace, stdout=stdout, stderr=stderr, timeout=self.agent_timeout)
        rows = [json.loads(line) for line in (workspace / "opencode.stdout.jsonl").read_bytes().splitlines() if line]
        errors = [row["error"] for row in rows if row["type"] == "error"]
        if proc.returncode or errors:
            reply = self.failed_reply(errors)
        else:
            text = "".join(row["part"]["text"] for row in rows if row["type"] == "text").strip()
            reply = self.parse_reply(text)
        session, = {row["sessionID"] for row in rows if "sessionID" in row}
        return session, reply, rows

    def execute(self, workspace, body):
        request_id, start = body["request_id"], now()
        receipt, output, error = None, None, None
        spans, events = [], []
        runtime_id = None
        try:
            candidate, native_bundle, delivery = restore_execution_upload(body["harness_bundle"], self.facts, "native",
                                                                   **self.namespace)
            self.check_harness_files(candidate.native["files"])
            native = workspace / "harness"
            native_bundle.materialize(candidate, native)
            question, topic = self.prepare(body["task"], workspace)
            runtime_started = now()
            spans.append(span("prepare", "run", "route_research_question", "business", start, runtime_started))
            events.append({"span_id": "prepare", "at": runtime_started, "type": "step.output",
                           "data": {"content": {"kind": "inline", "value": {"question": question, "topic": topic,
                                                                            "database_revision": self.database_revision}}}})
            runtime_id = "opencode"
            session, reply, native_events = self.run_agent(workspace, question, native, request_id)
            runtime_ended = now()
            runtime = span(runtime_id, "run", "execute_research_agent", "runtime", runtime_started, runtime_ended)
            runtime["attributes"] = {"runtime_id": candidate.binding.runtime_id, "session_id": session,
                                     "git_commit": delivery.commit}
            spans.append(runtime)
            used = self.lookup_evidence(native_events, workspace)
            calls = [json.loads(line) for line in (workspace / "provider.jsonl").read_bytes().splitlines()]
            self.verify_harness_activation(native, session, calls)
            observations = native_bundle.observations(native_bundle.observe(native))
            evidence = {"kind": native_bundle.component.evidence, "request_id": request_id, "session_id": session,
                        "stage": "native", "tree_digest": native_bundle.observe_tree(native, candidate), "observations": observations}
            receipt = {"request_id": request_id, "session_id": session, "native_digest": candidate.native_digest,
                       "binding": asdict(candidate.binding), "runtime_lock": native_bundle.runtime_lock, "activation_evidence": evidence,
                       **delivery.reference(candidate.id)}
            checked = self.verify(reply, used)
            answer = {**reply, "verified": checked}
            write_json(workspace / "research-answer.json", {"answer": answer, "evidence": used})
            output = canonical(answer).decode()
            end = now()
            spans.append(span("verify", "run", "verify_answer_and_citations", "business", runtime_ended, end))
            events.append({"span_id": "verify", "at": end, "type": "step.output",
                           "data": {"content": {"kind": "artifact", "artifact_id": "research-answer"}}})
        except Exception as exc:
            if runtime_id and not any(item["span_id"] == runtime_id for item in spans):
                spans.append(span(runtime_id, "run", "execute_research_agent", "runtime", runtime_started, now(), "failed"))
            error = {"code": self.failure_code(exc), "message": str(exc), "span_id": spans[-1]["span_id"] if spans else "run"}
        end = now()
        artifacts = [artifact(workspace / filename, request_id, aid, kind)
                     for aid, (filename, kind) in ARTIFACTS.items() if (workspace / filename).is_file()]
        status = "failed" if error else "completed"
        coverage = dict.fromkeys(COVERAGE, {"status": "not_applicable"})
        coverage["business"] = {"status": "captured"}
        for category, aid in (("model", "model-exchanges"), ("tools", "opencode-events"),
                              ("runtime", "opencode-events"), ("artifacts", "research-answer")):
            if any(item["artifact_id"] == aid for item in artifacts):
                coverage[category] = {"status": "captured"}
        if error:
            for category in ("model", "runtime", "tools"):
                if coverage[category]["status"] == "captured":
                    coverage[category] = {"status": "partial", "reason": "Research run terminated before normal completion"}
        for sequence, event in enumerate(events, 1):
            event["seq"] = sequence
        trace = {"format": TRACE_FORMAT, "request_id": request_id, "trace_id": request_id,
                 "spans": [span("run", None, "research_question", "business", start, end, status), *spans],
                 "events": events, "attachments": artifacts, "coverage": coverage,
                 "extensions": {"database_revision": self.database_revision}}
        if receipt:
            trace["activation"] = receipt["activation_evidence"]
        write_json(workspace / "result.json", {"request_id": request_id, "state": status, "output": output,
                                              "output_media_type": "application/json",
                                              "error": error, "receipt": receipt, "trace": trace})

    def run_reserved(self, workspace, body):
        try:
            self.execute(workspace, body)
        finally:
            self.slots.release()


class ResearchHTTP(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def send_json(self, status, body):
        self.send_bytes(status, canonical(body), "application/json")

    def send_bytes(self, status, blob, media_type):
        self.send_response(status)
        self.send_header("Content-Type", media_type)
        self.send_header("Content-Length", str(len(blob)))
        self.end_headers()
        self.wfile.write(blob)

    def authorized(self):
        if not secrets.compare_digest(self.headers.get("Authorization", "").encode(),
                                      f"Bearer {self.server.business.token}".encode()):
            self.send_json(401, {"error": "unauthorized"})
            return False
        return True

    def do_GET(self):
        if not self.authorized():
            return
        service = self.server.business
        if self.path == "/v1/capabilities":
            return self.send_json(200, service.capabilities())
        download = re.fullmatch(r"/v1/runs/([0-9a-f]{64})/artifacts/([a-z-]+)", self.path)
        if download and download[2] in ARTIFACTS:
            workspace = service.root / download[1]
            result = workspace / "result.json"
            if result.is_file():
                manifest = json.loads(result.read_bytes()).get("trace", {}).get("attachments", [])
                if any(record["artifact_id"] == download[2] for record in manifest):
                    filename, media_type = ARTIFACTS[download[2]]
                    return self.send_bytes(200, (workspace / filename).read_bytes(), media_type)
        match = re.fullmatch(r"/v1/runs/([0-9a-f]{64})", self.path)
        if match:
            path = service.root / match[1] / "result.json"
            if path.is_file():
                return self.send_json(200, json.loads(path.read_bytes()))
        self.send_json(404, {"error": "unknown request"})

    def do_POST(self):
        if not self.authorized():
            return
        if self.path != "/v1/runs":
            return self.send_json(404, {"error": "unknown route"})
        try:
            size = int(self.headers["Content-Length"])
            if not 0 < size <= 2_000_000:
                raise ValueError("invalid request size")
            body = json.loads(self.rfile.read(size))
            validate_run_request(body, experiment=True)
            if not isinstance(body["task"].get("question"), str) or not body["task"]["question"].strip():
                raise ValueError("missing research question")
        except (TypeError, ValueError) as exc:
            return self.send_json(400, {"error": str(exc)})
        service, request_id = self.server.business, body["request_id"]
        workspace = service.root / request_id
        with service.lock:
            if workspace.exists():
                if (workspace / "request.json").read_bytes().strip() != canonical(body):
                    return self.send_json(409, {"error": "request ID conflict"})
            else:
                if not service.slots.acquire(blocking=False):
                    return self.send_json(503, {"error": "research workers busy"})
                try:
                    workspace.mkdir(mode=0o700)
                    (workspace / "request.json").write_bytes(canonical(body))
                    write_json(workspace / "result.json", {"request_id": request_id, "state": "queued"})
                    threading.Thread(target=service.run_reserved, args=(workspace, body), daemon=True).start()
                except Exception:
                    service.slots.release()
                    raise
        self.send_json(202, {"request_id": request_id, "state": "queued"})
