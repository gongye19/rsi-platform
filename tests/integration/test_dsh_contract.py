"""Business HTTP contract tests. This fixture does not execute DSH itself."""
from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from rsi_platform.application.bootstrap.config import load_settings
from rsi_platform.cli import main
from rsi_platform.protocols.model import digest


class DshFixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_json(self, status, data):
        payload = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self):
        if self.path != "/v1/runs":
            return self.send_json(404, {})
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        key = body["request_id"]
        self.server.posts.append(key)
        if key in self.server.rows:
            if self.server.rows[key] != body:
                return self.send_json(409, {})
        else:
            self.server.rows[key] = body
            if self.server.lose_first_response:
                self.server.lose_first_response = False
                return self.send_json(503, {})
        self.send_json(202, {"request_id": key, "state": "queued"})

    def do_GET(self):
        key = self.path.rsplit("/", 1)[-1]
        if key not in self.server.rows:
            return self.send_json(404, {})
        body = self.server.rows[key]
        native = body["candidate"]["native"]
        binding = body["candidate"]["binding"]
        row = native["full_row"]
        text = row["config"]["instructions"]
        case = body["task"]
        gross = case["quantity"] * case["unit_price_cents"]
        net = gross - (case["adjustment_cents"] if "subtract adjustment_cents" in text else 0)
        event = {"kind": "model_visible", "slot": binding["slot"], "request_id": key,
                 "event_id": "model-1", "text_digest": digest(text)}
        receipt = {"request_id": key, "candidate_id": body["candidate"]["candidate_id"],
                   "native_digest": body["candidate"]["native_digest"], "runtime_id": binding["runtime_id"],
                   "business_revision": binding["business_revision"], "profile": native["profile"],
                   "runtime_version": binding["runtime_version"], "slot": binding["slot"], "protocol": binding["protocol"],
                   "effective_row": row, "activation_evidence": event}
        trace = [] if self.server.missing_event else [event]
        self.send_json(200, {"request_id": key, "state": "completed", "receipt": receipt,
                             "output": f"USD {net // 100}.{net % 100:02d}", "trace": trace})


class DshContractTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), DshFixture)
        self.server.rows, self.server.posts = {}, []
        self.server.lose_first_response, self.server.missing_event = False, False
        worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        example = Path(__file__).parents[2] / "tests/e2e/invoice"
        for source, name, split in (("train.jsonl", "search.jsonl", "train"),
                                    ("val.jsonl", "sealed.jsonl", "sealed")):
            rows = [json.loads(line) for line in (example / source).read_text().splitlines()]
            (self.root / name).write_text("".join(json.dumps({**row, "split": split}) + "\n" for row in rows))
        self.settings = self.root / "dsh.toml"
        self.settings.write_text(f'''
[business]
agent_id = "invoice-dsh-fixture"
revision = "fixture.1"
url = "http://127.0.0.1:{self.server.server_port}"
timeout_seconds = 5
poll_seconds = 0.01
[runtime]
id = "invoice-dsh"
family = "dsh"
version = "0.2.3-alpha.4"
protocol = "rsi.dsh-text-row.v1"
slot = "invoice.instructions"
catalog_revision = "catalog.1"
profile = "invoice"
field = "instructions"
base_row = {{ id = "prompt-provider", config = {{ instructions = "Report gross.", mode = "keep-me", enabled = true }} }}
[algorithm]
name = "opro"
parameters = {{ max_steps = 1, num_candidates = 1 }}
[benchmark]
adapter = "jsonl-exact"
version = "invoice-fixture.1"
search = "search.jsonl"
sealed = "sealed.jsonl"
[worker]
mode = "fixture"
''', encoding="utf-8")
        adapter = load_settings(self.settings, legacy_replay=True).adapter
        candidate = adapter.candidate("Then subtract adjustment_cents.")
        bundle = {"format": "rsi.harness-bundle.v1", "candidate": candidate.record(),
                  "validation": {"state": "accepted", "benchmark_version": "invoice-fixture.1"}}
        self.bundle = self.root / "historical-bundle.json"
        self.bundle.write_text(json.dumps({**bundle, "bundle_digest": digest(bundle)}), encoding="utf-8")

    def invoke(self, command, tag, *arguments):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            status = main([command, str(self.settings), *map(str, arguments), "--output", str(self.root), "--run-id", tag])
        return status, stdout.getvalue(), stderr.getvalue()

    def test_native_bundle_replay_and_idempotent_submit(self):
        self.server.lose_first_response = True
        status, stdout, error = self.invoke("replay", "dsh", self.bundle)
        self.assertEqual(status, 0, error)
        result = json.loads(stdout)
        self.assertEqual((result["state"], result["score"]), ("reloaded", 1.0))
        self.assertEqual(len(self.server.posts), len(self.server.rows) + 1)
        bundle_path = self.bundle
        bundle = json.loads(bundle_path.read_text())
        original = bundle["candidate"]["native"]["full_row"]
        self.assertEqual((original["id"], original["config"]["mode"], original["config"]["enabled"]),
                         ("prompt-provider", "keep-me", True))
        self.assertTrue(all(set(body["task"]) == {"question", "quantity", "unit_price_cents", "adjustment_cents"}
                            for body in self.server.rows.values()))
        status, stdout, error = self.invoke("replay", "reload", bundle_path)
        self.assertEqual(status, 0, error)
        self.assertEqual(json.loads(stdout)["candidate_id"], result["candidate_id"])
        original["config"]["mode"] = "tampered"
        bundle_path.write_text(json.dumps(bundle))
        before = len(self.server.rows)
        status, _, _ = self.invoke("replay", "tampered", bundle_path)
        self.assertEqual(status, 1)
        self.assertEqual(len(self.server.rows), before)

    def test_missing_activation_is_never_graded(self):
        self.server.missing_event = True
        status, _, error = self.invoke("replay", "bad-receipt", self.bundle)
        self.assertEqual(status, 1)
        self.assertIn("Missing matching DSH execution trace event", error)
        with closing(sqlite3.connect(self.root / "bad-receipt/ledger.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT state,score,error FROM trials").fetchall(),
                             [("failed", None, "activation_rejected")])
        self.assertFalse((self.root / "bad-receipt/harness-bundle.json").exists())


if __name__ == "__main__":
    unittest.main()
