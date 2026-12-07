import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import harnesslens.infrastructure.chat_completions_proxy as proxy
from harnesslens.core.budget import CreationBudget
from harnesslens.core.profiles import HarnessProfile
from harnesslens.harnesses.runner import IntelligentHarnessRunner
from harnesslens.infrastructure.provider_account import ProviderAccountError, trace_account_error
from harnesslens.infrastructure.request_meter import open_meter
from harnesslens.infrastructure.trace_watch import ProviderTraceWatch
from harnesslens.harnesses.opencode_runtime import _start_proxy, _stop_process, _stream_process
from harnesslens.benchmarks.crm_eval import run_process, crm_workers


@pytest.fixture
def upstream(monkeypatch):
    class Model(BaseHTTPRequestHandler):
        counts = {}; active = 0; peak = 0; lock = threading.Lock()
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            case = body.get("case", "ok")
            with self.lock:
                self.counts[case] = self.counts.get(case, 0) + 1
                count = self.counts[case]
                type(self).active += 1
                type(self).peak = max(self.peak, self.active)
            try:
                time.sleep(.05)
                if case == "connection_drop" and count == 1:
                    self.close_connection = True
                    return
                if case in {"quota", "billing", "generic_forbidden"} or (case in {"rate", "transient"} and count == 1):
                    status = {"transient": 503, "billing": 403, "generic_forbidden": 403}.get(case, 429)
                    code = {"quota": "insufficient_quota", "rate": "limit_burst_rate", "transient": "server_error",
                            "billing": "billing_error", "generic_forbidden": "model_not_allowed"}[case]
                    data = json.dumps({"error": {"code": code}}).encode()
                    content_type = "application/json"
                elif case == "truncated":
                    status, content_type = 200, "text/event-stream"
                    data = b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'
                elif case == "completed_stream":
                    status, content_type = 200, "text/event-stream"
                    data = b'data: {"choices":[{"delta":{"content":"OK"},"finish_reason":"stop"}],"usage":{"total_tokens":3}}\n\ndata: [DONE]\n\n'
                elif case in {"split_responses_terminal", "missing_responses_delimiter"}:
                    status, content_type = 200, "text/event-stream"
                    response = {"object": "response", "status": "completed", "output": [],
                                "usage": {"input_tokens": 2, "output_tokens": 1}}
                    data = ("data: " + json.dumps({"type": "response.completed", "response": response}) + "\r\n\r").encode()
                else:
                    status, content_type = 200, "application/json"
                    data = json.dumps({"choices": [{"message": {"role": "assistant", "content": "OK"}}],
                                       "usage": {"total_tokens": 3}}).encode()
                self.send_response(status); self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data) + (1 if case in {"completed_stream", "split_responses_terminal"} else 0)))
                self.end_headers(); self.wfile.write(data); self.wfile.flush()
                if case == "completed_stream":
                    time.sleep(.7)
                    try: self.wfile.write(b"\n")
                    except OSError: pass
                elif case == "split_responses_terminal":
                    time.sleep(.2)
                    try: self.wfile.write(b"\n"); self.wfile.flush()
                    except OSError: pass
            finally:
                with self.lock: type(self).active -= 1
        def log_message(self, *_): pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Model)
    thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
    monkeypatch.setenv("DEEPSEEK_BASE_URL", f"http://127.0.0.1:{server.server_address[1]}/v1")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "local-test-only")
    yield Model
    server.shutdown(); server.server_close(); thread.join()


@pytest.fixture
def local_proxy(upstream, monkeypatch, tmp_path):
    monkeypatch.setattr(proxy, "KEY", "local-test-only")
    monkeypatch.setattr(proxy, "LOG_FILE", str(tmp_path / "api_calls.jsonl"))
    monkeypatch.setenv("HAI_PROVIDER_SLOT_DIR", str(tmp_path / "slots"))
    monkeypatch.setenv("HAI_PROVIDER_MAX_CONCURRENCY", "2")
    monkeypatch.setenv("HAI_PROVIDER_RETRY_ATTEMPTS", "3")
    policy = proxy._upstream_retry_policy
    monkeypatch.setattr(proxy, "_upstream_retry_policy", lambda *a: .03 if policy(*a) is not None else None)
    exception_policy = proxy._upstream_exception_retry_delay
    monkeypatch.setattr(proxy, "_upstream_exception_retry_delay",
                        lambda attempt: .03 if exception_policy(attempt) is not None else None)
    server = proxy.ThreadingHTTPServer(("127.0.0.1", 0), proxy.H)
    thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}/v1/chat/completions"
    server.shutdown(); server.server_close(); thread.join()


def post(url, case, *, timeout=5):
    body = json.dumps({"model": "local", "case": case, "messages": [{"role": "user", "content": "test"}]}).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, body, {"Content-Type": "application/json"}), timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as response:
        return response.code, response.read()


@pytest.mark.parametrize("case", ["rate", "transient", "connection_drop"])
def test_proxy_recovers_temporary_failure_and_keeps_complete_trace(local_proxy, upstream, tmp_path, case):
    assert post(local_proxy, case)[0] == 200
    assert upstream.counts[case] == 2
    rows = [json.loads(line) for line in (tmp_path / "api_calls.jsonl").read_text().splitlines()]
    assert rows[0]["event"] == "upstream_retry"
    assert rows[-1]["upstream_attempt_count"] == 2 and rows[-1]["response"]
    assert ProviderTraceWatch(tmp_path / "api_calls.jsonl").error() == ""
    progress = [json.loads(line) for line in (tmp_path / "provider_progress.jsonl").read_text().splitlines()]
    assert {row["call_index"] for row in progress} == {rows[-1]["call_index"]}
    assert [row["phase"] for row in progress] == [
        "waiting_capacity", "connecting", "retrying", "connecting", "response_headers", "receiving", "completed",
    ]
    assert progress[2]["status"] == {"rate": 429, "transient": 503, "connection_drop": 502}[case]


def test_proxy_does_not_repeat_permanent_quota_or_incomplete_stream(local_proxy, upstream, tmp_path):
    assert post(local_proxy, "quota")[0] == 429
    assert upstream.counts["quota"] == 1
    assert post(local_proxy, "truncated")[0] == 200
    assert upstream.counts["truncated"] == 1
    rows = [json.loads(line) for line in (tmp_path / "api_calls.jsonl").read_text().splitlines()]
    assert len(rows) == 2
    assert rows[-1]["response"] is None and rows[-1]["partial_response"]
    progress = [json.loads(line) for line in (tmp_path / "provider_progress.jsonl").read_text().splitlines()]
    assert not any(row["phase"] == "retrying" for row in progress)
    failures = [row for row in progress if row["phase"] == "failed"]
    assert [row["status"] for row in failures] == [429, 200]
    assert failures[-1]["failure_kind"] == "stream_partial"
    assert failures[-1]["raw_bytes"] > 0
    partial = tmp_path / "partial.jsonl"
    partial.write_text(json.dumps(rows[-1]) + "\n")
    assert "stream_partial" in ProviderTraceWatch(partial).error()


def test_sse_done_is_logged_without_waiting_for_tcp_eof(local_proxy, tmp_path):
    started = time.monotonic()
    assert post(local_proxy, "completed_stream")[0] == 200
    assert time.monotonic() - started < .5
    row = json.loads((tmp_path / "api_calls.jsonl").read_text().strip())
    assert row["response"] and row["usage"]["total_tokens"] == 3


def test_responses_terminal_delimiter_survives_a_separate_tcp_chunk(local_proxy, tmp_path):
    status, raw = post(local_proxy, "split_responses_terminal")
    assert status == 200 and raw.endswith(b"\r\n\r\n")
    row = json.loads((tmp_path / "api_calls.jsonl").read_text().strip())
    assert row["response"]["status"] == "completed" and "error" not in row


def test_missing_responses_dispatch_delimiter_is_not_a_completed_response(local_proxy, tmp_path):
    assert post(local_proxy, "missing_responses_delimiter")[0] == 200
    row = json.loads((tmp_path / "api_calls.jsonl").read_text().strip())
    assert row["response"] is None and "terminal event delimiter" in row["error"]


def test_crm_monitor_allows_retry_notices(local_proxy, upstream, tmp_path):
    workspace = tmp_path / "workspace"; workspace.mkdir()
    code = "import urllib.request,sys,time;print(urllib.request.urlopen(urllib.request.Request(sys.argv[1],b'{\"case\":\"rate\"}')).read());time.sleep(.5)"
    _, error, status = run_process([sys.executable, "-c", code, local_proxy], cwd=workspace, env=os.environ.copy(), timeout_s=3)
    assert status == 0 and not error and upstream.counts["rate"] == 2


def test_intelligent_monitor_stops_terminal_provider_failure(local_proxy, tmp_path):
    code = "import urllib.request,sys,time;\ntry: urllib.request.urlopen(urllib.request.Request(sys.argv[1],b'{\"case\":\"quota\"}'))\nexcept Exception: pass\ntime.sleep(60)"
    child = subprocess.Popen([sys.executable, "-c", code, local_proxy], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, start_new_session=True)
    started = time.monotonic()
    _, _, outcome = _stream_process(child, prompt="input", timeout_s=10, api_trace_path=tmp_path / "api_calls.jsonl")
    assert outcome == "provider_error" and time.monotonic() - started < 4
    assert child.poll() is not None


def test_intelligent_monitor_allows_connection_retry(local_proxy, upstream, tmp_path):
    code = """import urllib.request, sys, time
request = urllib.request.Request(sys.argv[1], b'{"case":"connection_drop"}')
with urllib.request.urlopen(request) as response:
    print(response.read(), flush=True)
time.sleep(.3)
"""
    child = subprocess.Popen([sys.executable, "-c", code, local_proxy], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
    out, err, outcome = _stream_process(child, prompt="input", timeout_s=5, api_trace_path=tmp_path / "api_calls.jsonl")
    assert outcome == "completed" and child.poll() == 0
    assert upstream.counts["connection_drop"] == 2 and "OK" in out and not err


def test_timeout_covers_a_blocked_prompt_pipe(tmp_path):
    child = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(60)"], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
    started = time.monotonic()
    _, _, outcome = _stream_process(child, prompt="x" * 3_000_000, timeout_s=.2)
    assert outcome == "timeout" and time.monotonic() - started < 4
    assert child.poll() is not None


def test_trace_watch_handles_partial_records_incrementally(tmp_path):
    path = tmp_path / "trace.jsonl"
    path.write_text('{"request":{},"upstream_status":429,')
    watch = ProviderTraceWatch(path)
    assert watch.error() == ""
    with path.open("a") as stream: stream.write('"response":null}\n')
    assert "429" in watch.error()


def test_global_provider_cap_is_shared_by_real_proxy_processes(upstream, monkeypatch, tmp_path):
    monkeypatch.setenv("HAI_PROVIDER_SLOT_DIR", str(tmp_path / "slots"))
    monkeypatch.setenv("HAI_PROVIDER_MAX_CONCURRENCY", "2")
    processes = []
    try:
        urls = []
        for index in range(2):
            directory = tmp_path / str(index); directory.mkdir()
            child, port = _start_proxy(run_root=directory, call_id=str(index)); processes.append(child)
            urls.append(f"http://127.0.0.1:{port}/v1/chat/completions")
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda index: post(urls[index % 2], "ok"), range(8)))
        assert all(result[0] == 200 for result in results)
        assert upstream.peak == 2
        assert sum(len((tmp_path / str(index) / "api_calls.jsonl").read_text().splitlines()) for index in range(2)) == 8
    finally:
        for child in processes: _stop_process(child)


def test_account_failure_stops_other_proxies_and_preserves_the_attempt(upstream, monkeypatch, tmp_path):
    monkeypatch.setenv("HAI_PROVIDER_SLOT_DIR", str(tmp_path / "slots"))
    budget = CreationBudget(tmp_path / "budget.json", total=8, baseline_used=0)
    executable = tmp_path / "fake_opencode"
    executable.write_text(f"#!{sys.executable}\n" + '''
import json, os, sys, urllib.error, urllib.request
sys.stdin.read()
with open(os.environ["OPENCODE_CONFIG"]) as source:
    provider = next(iter(json.load(source)["provider"].values()))
url = provider["options"]["baseURL"] + "/chat/completions"
for case in ("ok", "billing"):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, json.dumps({"case": case}).encode())) as response:
            response.read()
    except urllib.error.HTTPError:
        break
''')
    executable.chmod(0o700)
    monkeypatch.setattr("harnesslens.core.config.resolve_opencode_binary", lambda: executable)
    runner = IntelligentHarnessRunner(
        profile=HarnessProfile("opencode", "test/test", "high", 3),
        budget=budget, workspace_root=tmp_path / "jobs", timeout_s=5,
    )
    sibling_root = tmp_path / "sibling"
    sibling_root.mkdir()
    sibling, port = _start_proxy(run_root=sibling_root, call_id="sibling", account_receipt=budget.provider_account_receipt)
    url = f"http://127.0.0.1:{port}/v1/chat/completions"
    try:
        assert post(url, "generic_forbidden")[0] == 403
        assert not budget.provider_account_receipt.exists()
        with pytest.raises(ProviderAccountError, match="HTTP 403.*billing_error"):
            runner.run_json(job_id="first", system_prompt="Compare TRAIN trials", input_payload={})
        trace = tmp_path / "jobs" / "first" / "api_calls.jsonl"
        rows = [json.loads(line) for line in trace.read_text().splitlines()]
        assert [row["upstream_status"] for row in rows] == [200, 403]
        assert "billing_error" in trace_account_error(trace)
        assert json.loads((trace.parent / "interaction_manifest.json").read_text())["outcome"] == "provider_account_error"
        assert post(url, "fresh_request")[0] == 403
        assert "fresh_request" not in upstream.counts
        blocked = json.loads((sibling_root / "api_calls.jsonl").read_text().splitlines()[-1])
        assert blocked["event"] == "provider_account_blocked"
        assert upstream.counts["billing"] == 1
        with pytest.raises(ProviderAccountError, match="billing_error"):
            runner.run_json(job_id="second", system_prompt="Compare TRAIN trials", input_payload={})
        assert not (tmp_path / "jobs" / "second").exists()
        assert budget.status()["created"] == 1
        receipt = budget.provider_account_receipt
        assert not budget.recover_interrupted_jobs(reason="resume after provider action")
        assert receipt.exists() and not budget.provider_account_receipt.exists()
    finally:
        _stop_process(sibling)


def test_comparison_request_cap_covers_retries_and_other_proxy_processes(upstream, monkeypatch, tmp_path):
    monkeypatch.setenv('HAI_PROVIDER_SLOT_DIR', str(tmp_path/'slots'))
    meter = open_meter(tmp_path/'comparison.json', 3)
    proxies = []
    try:
        urls = []
        for index in range(2):
            directory = tmp_path/f'comparison-{index}'
            directory.mkdir()
            child, port = _start_proxy(run_root=directory, call_id=directory.name, request_meter=meter)
            proxies.append(child)
            urls.append(f'http://127.0.0.1:{port}/v1/chat/completions')
        assert post(urls[0], 'transient', timeout=12)[0] == 200
        with ThreadPoolExecutor(max_workers=2) as workers:
            statuses = sorted(workers.map(lambda url: post(url, 'ok')[0], urls))
        assert statuses == [200, 429]
        assert upstream.counts['transient'] == 2 and upstream.counts['ok'] == 1
        assert json.loads(open_meter(meter, 3).read_text())['started_requests'] == 3
        assert post(urls[1], 'never_sent')[0] == 429
        assert 'never_sent' not in upstream.counts
        with pytest.raises(ValueError, match='durable receipt'):
            open_meter(meter, 4)
    finally:
        for child in proxies:
            _stop_process(child)


def test_crm_concurrency_honors_configured_cap(monkeypatch):
    from harnesslens.benchmarks.adapters import CrmAdapter
    from harnesslens.core.train_protocol import _max_rollout_concurrency

    monkeypatch.setenv("HAI_CRM_MAX_CONCURRENCY", "4")
    assert crm_workers(10, 10) == 4
    assert crm_workers(1, 10) == 1
    assert crm_workers(4, 2) == 2
    monkeypatch.setenv("HAI_CRM_MAX_CONCURRENCY", "64")
    monkeypatch.setenv("HAI_MAX_ROLLOUT_CONCURRENCY", "64")
    assert _max_rollout_concurrency() == CrmAdapter(Path.cwd()).max_concurrency == 64
    assert crm_workers(80, 80) == 64
