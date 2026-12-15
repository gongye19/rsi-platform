import hashlib
import json
import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory

from rsi_platform.integrations.benchmarks.sources.local import BenchmarkSpec
from rsi_platform.integrations.benchmarks.contracts import BENCHMARK_FORMAT
from rsi_platform.integrations.benchmarks.graders.local import score_case
from rsi_platform.protocols.trace import (
    TRACE_FORMAT,
    attachment_path,
    trace_feedback,
    validate_run_request,
    validate_trace,
)

REQUEST = "a" * 64
NOW = "2026-12-09T10:00:00Z"


class RunContractTest(unittest.TestCase):
    def setUp(self):
        activation = {"kind": "native_resources_loaded", "session_id": "invoice-1"}
        self.receipt = {"activation_evidence": activation, "binding": {"runtime_id": "invoice.opencode"},
                        "session_id": "invoice-1", "git_commit": "c" * 40}
        business = {"span_id": "root", "parent_span_id": None, "name": "invoice.solve", "kind": "business",
                    "started_at": NOW, "ended_at": NOW, "status": "completed"}
        runtime = {**business, "span_id": "engine", "parent_span_id": "root", "name": "run-opencode", "kind": "runtime",
                   "attributes": {"runtime_id": "invoice.opencode", "session_id": "invoice-1", "git_commit": "c" * 40}}
        self.trace = {"format": TRACE_FORMAT, "request_id": REQUEST, "trace_id": REQUEST, "activation": activation,
                      "spans": [business, runtime], "coverage": {key: {"status": "captured"} for key in
                          ("business", "runtime", "model", "tools", "external_io", "artifacts", "usage")},
                      "events": [{"seq": 1, "span_id": "engine", "at": NOW, "type": "model.response", "data": {"output": 1},
                                  "artifact_id": "session"}],
                      "attachments": [{"artifact_id": "session", "media_type": "application/json", "size_bytes": 2,
                                       "sha256": hashlib.sha256(b"{}").hexdigest(), "uri": attachment_path(REQUEST, "session")}]}

    def test_request_wire_metadata_stays_outside_the_public_task(self):
        body = {"request_id": REQUEST, "task": {"question": "Example"}, "harness_bundle": {}}
        validate_run_request(body, experiment=True)
        validate_run_request({k: body[k] for k in ("request_id", "task")}, experiment=False)
        with self.assertRaises(ValueError):
            validate_run_request(body | {"algorithm": "opro"}, experiment=True)

    def test_trace_identity_graph_attachment_and_projection(self):
        validate_trace(self.trace, REQUEST, receipt=self.receipt)
        feedback, = trace_feedback({"trace": self.trace}, ("model.response",))
        self.assertEqual(feedback["data"], {"output": 1})
        self.assertEqual(trace_feedback({"trace": self.trace}, ("tool.completed",)), ())
        wrong_parent = deepcopy(self.trace)
        wrong_parent["spans"][1]["parent_span_id"] = "engine"
        wrong_attachment = deepcopy(self.trace)
        wrong_attachment["attachments"][0]["uri"] = "https://example.invalid/session"
        wrong_session = deepcopy(self.trace)
        wrong_session["spans"][1]["attributes"]["session_id"] = "invoice-other"
        for invalid in (wrong_parent, wrong_attachment, wrong_session):
            with self.assertRaises(ValueError):
                validate_trace(invalid, REQUEST, receipt=self.receipt)

    def test_failed_trace_keeps_error_stage(self):
        self.trace["spans"][0]["status"] = "failed"
        validate_trace(self.trace, REQUEST, receipt=None,
                       error={"code": "INVOICE_FAILED", "message": "Failed", "span_id": "engine"})


class BenchmarkPackageTest(unittest.TestCase):
    def test_packaged_benchmark_runs_same_scorer_for_search_and_sealed(self):
        with TemporaryDirectory() as directory:
            parent = Path(directory)
            manifest = parent / "benchmark.json"
            manifest.write_text(json.dumps({"format": BENCHMARK_FORMAT, "benchmark_id": "invoice", "version": "v1",
                                            "splits": {"search": "search.jsonl", "sealed": "sealed.jsonl"},
                                            "grading": {"method": "json_fields"}}))
            rows = [{"id": split, "split": split, "public": {"question": split}, "expected": {"net": 1465, "currency": "USD"},
                     "tags": ["invoice"]} for split in ("train", "dev", "sealed")]
            (parent / "search.jsonl").write_text("\n".join(map(json.dumps, rows[:2])))
            (parent / "sealed.jsonl").write_text(json.dumps(rows[2]))
            suite = BenchmarkSpec.load(manifest)
            train, _, sealed, _ = suite.cases()
            self.assertEqual(train[0].tags, ("invoice",))
            self.assertEqual(score_case(train[0], '{"net":1465}', suite.method), (0.5, "1/2 JSON fields matched"))
            self.assertEqual(score_case(sealed[0], '{"net":1465,"currency":"USD"}', suite.method)[0], 1.0)
            rows[2]["public"]["nested"] = {"ground_truth": 1}
            (parent / "sealed.jsonl").write_text(json.dumps(rows[2]))
            with self.assertRaises(ValueError):
                suite.cases()
