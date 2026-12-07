"""Synthetic invoice service. Only the HTTP contract crosses the server boundary."""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import secrets
import subprocess
import threading
import traceback
from contextlib import ExitStack
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from model_gateway import MODEL_PATH, ModelGateway, serving, upstream_endpoint
from run_mode import (BASE_ENV, COMPONENT_PROTOCOL, SESSION_ID,
                      bootstrap_native_packages, export_session, load_runtime, prepare_run,
                      run_session, runtime_evidence, validate_bundle)

ROOT = Path(__file__).resolve().parent
RUNTIME = load_runtime()
OPENCODE = RUNTIME.binary
TOKEN = os.environ["DEMO_BUSINESS_TOKEN"]
VERSION = subprocess.check_output([OPENCODE, "--version"], env=BASE_ENV, text=True, cwd=ROOT).strip()
if VERSION != RUNTIME.version:
    raise RuntimeError(f"OpenCode version mismatch: expected {RUNTIME.version}, found {VERSION}")
NODE_MODULES = bootstrap_native_packages(RUNTIME)
REQUESTS = ROOT / "requests"
REQUESTS.mkdir(exist_ok=True)
LOCK = threading.Lock()
ACTIVE = set()
SLOTS = threading.BoundedSemaphore(2)
REQUEST_ID = re.compile(r"[a-f0-9]{64}")
UPSTREAM_BASE = os.environ.get("BUSINESS_MODEL_BASE_URL", "").strip()
UPSTREAM_KEY = os.environ.get("BUSINESS_MODEL_API_KEY", "")
MODEL = os.environ.get("BUSINESS_MODEL_NAME", "").strip() if UPSTREAM_BASE else "invoice"
MODEL_TIMEOUT = float(os.environ.get("BUSINESS_MODEL_TIMEOUT_S", "20"))
RUN_TIMEOUT = float(os.environ.get("BUSINESS_OPENCODE_TIMEOUT_S", "30"))
PROVIDER = "configured-upstream" if UPSTREAM_BASE else "local-deterministic"
if UPSTREAM_BASE:
    upstream_endpoint(UPSTREAM_BASE)
    if not MODEL:
        raise ValueError("BUSINESS_MODEL_NAME is required for a configured upstream")
if not all(math.isfinite(value) and value > 0 for value in (MODEL_TIMEOUT, RUN_TIMEOUT)):
    raise ValueError("Business model and OpenCode timeouts must be positive")



def dump(path, value):
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as out:
        json.dump(value, out, ensure_ascii=False, indent=2)
        out.write("\n")
        out.flush()
        os.fsync(out.fileno())
    temporary.replace(path)


def read_json(handler, *, max_bytes):
    size = int(handler.headers.get("Content-Length", "0"))
    if not 0 < size <= max_bytes:
        raise ValueError("Missing or oversized JSON body")
    return json.loads(handler.rfile.read(size))


def send(handler, status, body, *, content_type="application/json"):
    data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
    handler.send_response(status)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    handler.wfile.write(data)


class MockModel(BaseHTTPRequestHandler):
    """Synthetic upstream. The model gateway alone writes provider evidence."""
    def do_POST(self):
        if self.path != MODEL_PATH:
            return send(self, 404, {"error": "Unknown model route"})
        request = read_json(self, max_bytes=1_000_000)
        system = "\n".join(m["content"] for m in request["messages"]
                           if m["role"] in {"system", "developer"} and isinstance(m["content"], str))
        tool_messages = [m for m in request["messages"] if m["role"] == "tool"]
        if tool_messages:
            record = json.loads(tool_messages[-1]["content"])
            gross = record["quantity"] * record["unit_price_cents"]
            adjusts = bool(re.search(r"subtract\s+adjustment_cents", system, re.IGNORECASE))
            net = gross - (record["adjustment_cents"] if adjusts else 0)
            delta, finish = {"role": "assistant", "content": json.dumps({"net_cents": net})}, "stop"
        elif any(t.get("function", {}).get("name") == "invoice_lookup" for t in request.get("tools", [])):
            delta, finish = {"role": "assistant", "tool_calls": [{
                "index": 0, "id": "demo-ledger-lookup", "type": "function",
                "function": {"name": "invoice_lookup", "arguments": "{}"},
            }]}, "tool_calls"
        else:
            # OpenCode also requests a session title without any tools.
            delta, finish = {"role": "assistant", "content": "Invoice net amount"}, "stop"

        def chunk(delta, finish=None):
            return {"id": "demo-invoice", "object": "chat.completion.chunk", "created": 0,
                    "model": request["model"],
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}

        # Deterministic simulated usage with the same shape as provider usage.
        prompt_tokens = max(1, len(json.dumps(request["messages"]).encode()) // 4)
        completion_tokens = max(1, len(json.dumps(delta).encode()) // 4)
        usage = {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
                 "total_tokens": prompt_tokens + completion_tokens}
        if request.get("stream"):
            usage_chunk = chunk({})
            usage_chunk.update(choices=[], usage=usage)
            chunks = [chunk(delta), chunk({}, finish), usage_chunk]
            response = "".join("data: " + json.dumps(item) + "\n\n" for item in chunks) + "data: [DONE]\n\n"
            send(self, 200, response.encode(), content_type="text/event-stream")
        else:
            message = dict(delta)
            for call in message.get("tool_calls", []):
                call.pop("index", None)
            send(self, 200, {"id": "demo-invoice", "object": "chat.completion", "created": 0,
                             "model": request["model"], "usage": usage,
                             "choices": [{"index": 0, "message": message, "finish_reason": finish}]})


def validate(body):
    required = {"task", "request_id", "harness_version", "harness_files", "harness_digest"}
    optional = {"component_policy", "tool_patches", "task_id", "scope", "seed"}
    if not isinstance(body, dict) or not required <= body.keys() <= required | optional:
        raise ValueError("Unexpected request shape")
    if not REQUEST_ID.fullmatch(body["request_id"]):
        raise ValueError("Invalid request identity")
    if "scope" in body and body["scope"] not in {"TRAIN", "TEST"}:
        raise ValueError("Invalid split")
    if "task_id" in body and not isinstance(body["task_id"], str):
        raise ValueError("task_id must be a string")
    if "seed" in body and type(body["seed"]) is not int:
        raise ValueError("seed must be an integer")
    if "component_policy" in body and not isinstance(body["component_policy"], dict):
        raise ValueError("component_policy must be an object")
    if "tool_patches" in body and body["tool_patches"] != {}:
        raise ValueError("This demo supports only the instructions component")
    if not isinstance(body["harness_version"], str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", body["harness_version"]):
        raise ValueError("Invalid harness version")
    task = body["task"]
    if not isinstance(task, dict) or set(task) != {"question", "quantity", "unit_price_cents", "adjustment_cents"}:
        raise ValueError("Expected only public invoice fields")
    if not isinstance(task["question"], str) or not task["question"].strip():
        raise ValueError("Missing invoice question")
    numbers = (task["quantity"], task["unit_price_cents"], task["adjustment_cents"])
    if any(type(n) is not int or not 0 <= n < 100_000 for n in numbers) or numbers[2] > numbers[0] * numbers[1]:
        raise ValueError("Invalid invoice amounts")
    validate_bundle(body["harness_files"], body["harness_digest"], body.get("component_policy"))


def update_progress(workspace, state, stage, *, session_id=None, error=None):
    path = workspace / "status.json"
    progress = json.loads(path.read_text()) if path.is_file() else {
        "request_id": workspace.name, "stages": [],
    }
    now = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    progress.update(state=state, stage=stage, updated_at=now)
    progress["stages"].append({"stage": stage, "at": now})
    if session_id is not None:
        progress["session_id"] = session_id
    if error is not None:
        progress["error"] = error
    dump(path, progress)
    return progress


def read_progress(workspace):
    # Result is published last, after the trace is available. That also lets
    # older archived requests and a restart after result publication be read.
    with LOCK:
        status_path = workspace / "status.json"
        result_path = workspace / "result.json"
        progress = json.loads(status_path.read_text()) if status_path.is_file() else {
            "request_id": workspace.name, "stages": [],
        }
        if result_path.is_file():
            if progress.get("state") != "completed":
                result = json.loads(result_path.read_text())
                progress.update(state="completed", stage="result_ready", session_id=result["session_id"])
        elif (workspace / "error.log").is_file():
            progress.update(state="failed")
        elif workspace.name not in ACTIVE:
            progress.update(state="interrupted")
        return progress


def solve(body, workspace):
    task = body["task"]
    prompt = (task["question"].strip() + "\nUse invoice_lookup to read the invoice ledger. "
              "Return one JSON object with the integer key net_cents.")
    update_progress(workspace, "running", "prepare_harness")
    trace_path = workspace / "provider.jsonl"
    with ExitStack() as stack:
        base_url = UPSTREAM_BASE
        if not base_url:
            mock = stack.enter_context(serving(ThreadingHTTPServer(("127.0.0.1", 0), MockModel)))
            base_url = f"http://127.0.0.1:{mock.server_port}/v1"
        local_token = secrets.token_urlsafe(24)
        gateway = stack.enter_context(serving(ModelGateway(
            base_url=base_url, key=UPSTREAM_KEY if UPSTREAM_BASE else "", local_token=local_token,
            timeout=MODEL_TIMEOUT,
            path=trace_path, request_id=body["request_id"], provider=PROVIDER,
        )))
        ledger = {name: task[name] for name in ("quantity", "unit_price_cents", "adjustment_cents")}
        env, evidence = prepare_run(workspace, body["harness_files"], gateway.server_port, ledger,
                                    NODE_MODULES, VERSION, model=MODEL, local_token=local_token)
        update_progress(workspace, "running", "opencode_run")
        session_id, reply = run_session(OPENCODE, workspace, env, prompt, gateway.server_port, timeout=RUN_TIMEOUT)
    update_progress(workspace, "running", "export_session", session_id=session_id)
    messages = export_session(OPENCODE, workspace, env, session_id)
    update_progress(workspace, "running", "render_business_answer")
    cents = json.loads(reply)["net_cents"]
    if type(cents) is not int or cents < 0:
        raise ValueError("Unexpected invoice output")
    answer = f"USD {cents // 100}.{cents % 100:02d}"
    progress = update_progress(workspace, "running", "archive_trace")
    api_calls, report = runtime_evidence(workspace, evidence, trace_path, session_id)
    receipt = {"request_id": body["request_id"], "harness_version": body["harness_version"],
               "harness_digest": body["harness_digest"], "opencode_version": VERSION,
               "component_protocol": COMPONENT_PROTOCOL, "session_id": session_id}
    totals = [(call.get("usage") or {}).get("total_tokens") for call in api_calls]
    usage = {"total_tokens": sum(totals) if all(type(total) is int and total >= 0 for total in totals) else None,
             "source": "synthetic_upstream" if not UPSTREAM_BASE else "provider"}
    trace = receipt | {"answer": answer, "messages": messages, "api_calls": api_calls,
                       "runtime_report": report, "usage": usage, "business_stages": progress["stages"]}
    if len(json.dumps(trace, ensure_ascii=False).encode()) > 32_000_000:
        raise ValueError("Business trace exceeds the HarnessLens response limit")
    dump(workspace / "trace.json", trace)
    return {"answer": answer, "session_id": session_id, "harness_receipt": receipt}


def execute_request(body, workspace):
    try:
        update_progress(workspace, "running", "build_business_context")
        result = solve(body, workspace)
        # Publish the completion marker only after the answer and trace exist.
        dump(workspace / "result.json", result)
        update_progress(workspace, "completed", "result_ready")
    except Exception:
        (workspace / "error.log").write_text(traceback.format_exc())
        error = {"code": "OPENCODE_EXECUTION_FAILED", "message": "OpenCode execution failed"}
        update_progress(workspace, "failed", "execution_error", error=error)
    finally:
        with LOCK:
            ACTIVE.discard(body["request_id"])
            SLOTS.release()


class BusinessAPI(BaseHTTPRequestHandler):
    def problem(self, status, code, message, *, request_id=None):
        payload = {"error": {"code": code, "message": message}}
        if request_id:
            payload["request_id"] = request_id
        return send(self, status, payload)

    def authorized(self):
        if hmac.compare_digest(self.headers.get("Authorization", "").encode(), ("Bearer " + TOKEN).encode()):
            return True
        self.problem(401, "UNAUTHORIZED", "Unauthorized")
        return False

    def do_GET(self):
        if self.path == "/health":
            return send(self, 200, {"status": "ready", "opencode_version": VERSION, "model": MODEL, "provider": PROVIDER})
        if not self.authorized():
            return
        parts = self.path.split("/")
        if len(parts) == 3 and parts[1] == "requests" and REQUEST_ID.fullmatch(parts[2]):
            workspace = REQUESTS / parts[2]
            if (workspace / "request.json").is_file():
                return send(self, 200, read_progress(workspace))
            return self.problem(404, "REQUEST_NOT_FOUND", "Request not found", request_id=parts[2])
        if (len(parts) == 4 and parts[1] == "traces" and REQUEST_ID.fullmatch(parts[2])
                and SESSION_ID.fullmatch(parts[3])):
            trace = REQUESTS / parts[2] / "trace.json"
            response = trace.with_name("result.json")
            if response.is_file() and trace.is_file():
                data = json.loads(trace.read_text())
                if data["session_id"] == parts[3]:
                    if "answer" not in data:
                        # Read the older sync archive without modifying it.
                        data["answer"] = json.loads(response.read_text())["answer"]
                    return send(self, 200, data)
        self.problem(404, "TRACE_NOT_FOUND", "Trace not found")

    def do_POST(self):
        if not self.authorized():
            return
        if self.path != "/solve":
            return self.problem(404, "ROUTE_NOT_FOUND", "Unknown route")
        try:
            body = read_json(self, max_bytes=65_536)
            validate(body)
        except (KeyError, TypeError, ValueError) as exc:
            return self.problem(400, "INVALID_REQUEST", str(exc))
        workspace = REQUESTS / body["request_id"]
        fingerprint = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
        with LOCK:
            if workspace.exists():
                record = workspace / "request.json"
                if not record.is_file():
                    return self.problem(409, "REQUEST_NOT_COMPLETED", "Prior request storage is incomplete",
                                        request_id=body["request_id"])
                prior = json.loads(record.read_text())
                if fingerprint != prior["sha256"] or prior.get("opencode_version", "1.18.32") != VERSION:
                    return self.problem(409, "REQUEST_ID_CONFLICT", "Request ID already used with a different payload or runtime",
                                        request_id=body["request_id"])
                submitted = False
            elif SLOTS.acquire(blocking=False):
                try:
                    workspace.mkdir(mode=0o700)
                    dump(workspace / "request.json", {"sha256": fingerprint, "body": body, "opencode_version": VERSION})
                    update_progress(workspace, "queued", "accepted")
                    ACTIVE.add(body["request_id"])
                    worker = threading.Thread(target=execute_request, args=(body, workspace), daemon=False)
                    worker.start()
                    submitted = True
                except Exception:
                    ACTIVE.discard(body["request_id"])
                    SLOTS.release()
                    raise
            else:
                return self.problem(503, "BUSINESS_BUSY", "Business workers are busy", request_id=body["request_id"])
        state = "queued" if submitted else read_progress(workspace)["state"]
        status = 202 if state in {"queued", "running"} else 200
        send(self, status, {"request_id": body["request_id"], "state": state})


if __name__ == "__main__":
    server = ThreadingHTTPServer(("127.0.0.1", 8791), BusinessAPI)
    print(f"Business API listening on {server.server_address}", flush=True)
    server.serve_forever()
