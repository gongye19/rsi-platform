import json
from types import SimpleNamespace

from harnesslens.infrastructure import chat_completions_proxy as proxy
from harnesslens.evaluation.rollout_outcome import provider_trace_error
from harnesslens.core.artifacts import write_json, read_json
from harnesslens.service import worker


def test_stream_distinguishes_heartbeat_reasoning_content_and_usage(monkeypatch):
    clock = [0.0]; monkeypatch.setattr(proxy.time, "monotonic", lambda: clock[0])
    progress = proxy.StreamProgress(0)
    clock[0] = 1; progress.observe(b": heartbeat\n\n")
    assert progress.summary()["first_byte_s"] == 1
    assert progress.summary()["first_event_s"] is None
    clock[0] = 2; progress.observe(b'data: {"choices":[{"delta":{"reasoning_content":"thinking"}}]}\n\n')
    assert progress.summary()["first_content_s"] == 2
    clock[0] = 3; progress.observe(b'data: {"usage":{"total_tokens":10},"choices":[]}\n\n')
    assert progress.summary()["parsed_events"] == 2
    monkeypatch.setenv("HAI_PROVIDER_STREAM_IDLE_TIMEOUT_S", "2")
    clock[0] = 4
    assert progress.timeout(50) == 1
    # Every blocking read is limited by the current remaining budget.
    calls = []
    response = SimpleNamespace(fp=SimpleNamespace(raw=SimpleNamespace(_sock=SimpleNamespace(settimeout=calls.append))))
    proxy._read_timeout(response, .1)
    assert calls == [.1]


def test_partial_and_unobserved_responses_are_not_called_zero_bytes(tmp_path):
    path = tmp_path / "trace.jsonl"
    entry = {"request": {}, "upstream_status": 200, "response": None,
             "partial_response": {"choices": [{"message": {"content": "partial"}}]},
             "transport": {"raw_bytes": 25}, "failure_kind": "stream_partial",
             "error": "deadline"}
    path.write_text(json.dumps(entry) + "\n")
    error = provider_trace_error(path)
    assert "stream_partial" in error and "bytes=25" in error
    entry["response"] = {"choices": []}; entry.pop("partial_response")
    path.write_text(json.dumps(entry) + "\n")
    assert not provider_trace_error(path)


def test_worker_terminal_status_reconciles_only_stale_running_stage(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "ROOT", tmp_path)
    path = tmp_path / "runs/local_experiments/owned/stage.json"
    write_json(path, {"stage": "train", "status": "running"})
    worker.reconcile_stage("owned", "failed")
    assert read_json(path)["status"] == "failed"
    write_json(path, {"stage": "test_selected", "status": "interrupted"})
    worker.reconcile_stage("owned", "failed")
    assert read_json(path)["status"] == "interrupted"


def test_real_local_stream_read_deadline_retains_partial_evidence(tmp_path, monkeypatch):
    import http.server
    import threading
    import time
    import urllib.request

    class Upstream(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers['Content-Length']))
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.end_headers()
            self.wfile.write(b'data: {"choices":[{"delta":{"reasoning_content":"thinking"}}]}\n\n')
            self.wfile.flush()
            time.sleep(.5)  # Real blocking socket read; no external API.
        def log_message(self, *args):
            pass

    upstream = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Upstream)
    front = proxy.ThreadingHTTPServer(('127.0.0.1', 0), proxy.H)
    threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in (upstream, front)]
    for t in threads: t.start()
    monkeypatch.setattr(proxy, 'LOG_FILE', str(tmp_path/'api_calls.jsonl'))
    monkeypatch.setattr(proxy, '_upstream_url', lambda path: f'http://127.0.0.1:{upstream.server_port}/v1/chat/completions')
    monkeypatch.setattr(proxy, '_acquire_provider_slot', lambda: None)
    monkeypatch.setenv('HAI_PROVIDER_REQUEST_BUDGET_S', '.15')
    request = urllib.request.Request(f'http://127.0.0.1:{front.server_port}/v1/chat/completions',
                data=json.dumps({'model': 'offline', 'stream': True, 'messages': []}).encode(),
                headers={'Content-Type': 'application/json'})
    start = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=2) as response:
            assert b'thinking' in response.read()
        assert time.monotonic() - start < .45
        trace = json.loads((tmp_path/'api_calls.jsonl').read_text().splitlines()[0])
        assert trace['response'] is None and trace['failure_kind'] == 'stream_partial'
        assert trace['transport']['raw_bytes'] > 0
        assert trace['partial_response']['choices'][0]['message']['reasoning_content'] == 'thinking'
        assert json.loads((tmp_path/'provider_progress.jsonl').read_text().splitlines()[-1])['phase'] == 'failed'
    finally:
        for server in (front, upstream): server.shutdown(); server.server_close()


def test_owned_stop_ignores_only_verified_exit_race(monkeypatch):
    import pytest
    monkeypatch.setattr(worker, 'owned_groups', lambda *args: {12345: 'owned'})
    monkeypatch.setattr(worker, '_group_has_live_members', lambda group: True)
    alive = [True]
    monkeypatch.setattr(worker, 'process_identity', lambda pid: 'owned' if alive[0] else '')
    def raced_exit(*args):
        alive[0] = False
        raise PermissionError('group exited during signal')
    monkeypatch.setattr(worker.os, 'killpg', raced_exit)
    worker.stop_owned(12345, 'owned')
    alive[0] = True
    def genuine_denial(*args):
        raise PermissionError('still alive')
    monkeypatch.setattr(worker.os, 'killpg', genuine_denial)
    with pytest.raises(PermissionError, match='still alive'):
        worker.stop_owned(12345, 'owned')


def test_zombie_only_group_is_not_a_live_permission_failure(monkeypatch):
    monkeypatch.setattr(worker, 'owned_groups', lambda *args: {12345: 'owned'})
    monkeypatch.setattr(worker, 'process_identity', lambda pid: 'owned')
    monkeypatch.setattr(worker.time, 'sleep', lambda _: None)
    monkeypatch.setattr(worker, '_group_has_live_members', lambda group: False)
    def denied(*args):
        raise PermissionError('zombie group')
    monkeypatch.setattr(worker.os, 'killpg', denied)
    # Advance the wait deadline without a real three-second spin.
    ticks=iter(range(100));monkeypatch.setattr(worker.time, 'monotonic', lambda: next(ticks))
    worker.stop_owned(12345, 'owned')


def test_live_member_probe_does_not_ignore_live_children_of_a_zombie_leader(monkeypatch):
    monkeypatch.setattr(worker.subprocess, 'check_output', lambda *a, **kw: '12345 Z\n12345 S\n999 Z\n')
    assert worker._group_has_live_members(12345)
    monkeypatch.setattr(worker.subprocess, 'check_output', lambda *a, **kw: '12345 Z\n999 S\n')
    assert not worker._group_has_live_members(12345)
