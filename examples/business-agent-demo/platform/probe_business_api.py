"""Run one synthetic live API call and retain the exact JSON response bodies."""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BASE = os.environ.get("DEMO_BUSINESS_URL", "http://127.0.0.1:8791").rstrip("/")


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def request(path, data=None, *, token=None, expected=200):
    headers = {"Content-Type": "application/json"} if data is not None else {}
    if token is not None:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(BASE + path, data=data, headers=headers)
    try:
        response = urllib.request.urlopen(req, timeout=65)
    except urllib.error.HTTPError as error:
        response = error
    with response:
        contents = response.read()
        if response.status != expected:
            raise RuntimeError(f"{path}: expected {expected}, received {response.status}: {contents.decode()}")
        return contents


def run(out):
    token = os.environ.get("DEMO_BUSINESS_TOKEN") or (ROOT / ".local-token").read_text().strip()
    health = request("/health")
    request_id = digest({"probe": uuid.uuid4().hex})
    files = {"home": {}, "project": {"AGENTS.md": "Calculate gross from the invoice record. Then subtract adjustment_cents before returning net_cents.\n"}}
    body = {"request_id": request_id, "harness_version": "api-demo-v1", "harness_files": files,
            "harness_digest": digest(files), "component_policy": {"allowed": ["instructions_rules"]},
            "task": {"question": "What amount does this invoice customer owe in USD?", "quantity": 4,
                     "unit_price_cents": 740, "adjustment_cents": 175}, "scope": "TRAIN", "seed": 17}
    wire = json.dumps(body).encode()
    status_path = f"/requests/{request_id}"
    assert json.loads(request(status_path, expected=401))["error"]["code"] == "UNAUTHORIZED"
    samples, status_sizes = [], []
    started = time.monotonic()
    response = request("/solve", wire, token=token, expected=202)
    accepted_elapsed = time.monotonic() - started
    accepted = json.loads(response)
    assert accepted == {"request_id": request_id, "state": "queued"}
    while True:
        elapsed = time.monotonic() - started
        if elapsed >= 60:
            raise RuntimeError("Business execution did not complete in time")
        raw_status = request(status_path, token=token)
        status_sizes.append(len(raw_status))
        status = json.loads(raw_status)
        assert status["request_id"] == request_id
        stage = status["stage"]
        if not samples or samples[-1]["status"]["stage"] != stage:
            samples.append({"after_seconds": round(elapsed, 3), "status": status})
        if status["state"] == "completed":
            break
        if status["state"] not in {"queued", "running"}:
            raise RuntimeError(f"Unexpected terminal state: {status['state']}")
        time.sleep(0.15)
    assert any(s["status"]["state"] in {"queued", "running"} for s in samples)
    trace_path = f"/traces/{request_id}/{status['session_id']}"
    trace = request(trace_path, token=token)
    evidence = json.loads(trace)
    assert evidence["session_id"] == status["session_id"]
    assert all(evidence[field] == body[field] for field in ("request_id", "harness_version", "harness_digest"))
    assert evidence["answer"] == "USD 27.85"
    tools = [p for m in evidence["messages"] for p in m["parts"] if p.get("type") == "tool"]
    assert any(p["tool"] == "invoice_lookup" and p["state"]["status"] == "completed" for p in tools)
    assert any(m["role"] == "tool" for a in evidence["api_calls"] for m in a["request"]["messages"])
    assert any("subtract adjustment_cents" in m["content"]
               for a in evidence["api_calls"] for m in a["request"]["messages"]
               if m["role"] == "system" and isinstance(m["content"], str))

    request(trace_path, expected=401)
    bad_session = request(f"/traces/{request_id}/ses_incorrect", token=token, expected=404)
    assert json.loads(bad_session)["error"]["code"] == "TRACE_NOT_FOUND"
    replay = request("/solve", wire, token=token)
    assert json.loads(replay) == {"request_id": request_id, "state": "completed"}
    assert request(trace_path, token=token) == trace
    conflict = request("/solve", json.dumps(body | {"seed": 19}).encode(), token=token, expected=409)
    assert json.loads(conflict)["error"]["code"] == "REQUEST_ID_CONFLICT"

    out.mkdir(parents=True)
    for name, payload in {"solve-request": wire, "solve-response": response, "trace-response": trace,
                          "health-response": health}.items():
        (out / f"{name}.json").write_bytes(payload)
    (out / "status-samples.json").write_text(json.dumps(samples, indent=2) + "\n")
    sizes = {"solve_request_bytes": len(wire), "solve_response_bytes": len(response),
             "trace_response_bytes": len(trace), "trace_gzip_estimate_bytes": len(gzip.compress(trace, mtime=0)),
             "status_polls": len(status_sizes), "status_response_bytes_min": min(status_sizes),
             "status_response_bytes_max": max(status_sizes),
             "status_response_bytes_total": sum(status_sizes),
             "base_roundtrip_body_bytes": len(wire) + len(response) + len(trace),
             "api_calls": len(evidence["api_calls"]), "completed_tool_calls": len(tools),
             "accepted_s": round(accepted_elapsed, 3), "elapsed_s": round(elapsed, 3)}
    (out / "sizes.json").write_text(json.dumps(sizes, indent=2) + "\n")
    print(json.dumps(sizes, indent=2))
    print(out)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="New folder for the probe's receipts")
    output = parser.parse_args().output.resolve()
    if output.exists():
        parser.error("Choose a new output directory")
    run(output)
