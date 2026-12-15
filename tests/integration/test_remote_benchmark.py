"""Exercise the external Benchmark adapter over HTTP without an upstream model."""

import json
import os
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from rsi_platform.integrations.benchmarks.graders.http import (
    FORMAT,
    LEGACY_FORMAT,
    RemoteBenchmark,
    RemoteGradeError,
    wire_digest,
)
from rsi_platform.integrations.benchmarks.registry import BenchmarkRegistry
from rsi_platform.integrations.benchmarks.registration import connect_registered_grader, load_run_benchmark
from rsi_platform.integrations.benchmarks.snapshot import RegisteredBenchmark, _split_metadata, http_evaluator
from rsi_platform.protocols.model import BusinessResult, digest


@contextmanager
def provider(*, fail_grade=False, tamper=False, legacy=False, score=0):
    splits = ("train", "dev", "sealed") if legacy else ("train", "val")
    cases = {split: [{"case_id": split + "-1", "public_input": {"question": f"{split} question"}}]
             for split in splits}
    manifest = {"format": LEGACY_FORMAT if legacy else FORMAT, "benchmark_id": "smoke",
                "version": "v1", "dataset_digest": wire_digest(cases),
                "evaluator_digest": wire_digest("grade-v1"), "output_media_type": "text/plain",
                "score_kind": "binary" if score in (0, 1) else "continuous",
                "input_schema": {"type": "object", "required": ["question"]},
                "splits": {split: {"count": len(rows), "sha256": wire_digest(rows)} for split, rows in cases.items()}}
    manifest["benchmark_digest"] = wire_digest(manifest)
    seen = []
    submitted = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def write(self, obj, status=200):
            payload = json.dumps(obj).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            path = urlsplit(self.path)
            token = self.headers.get("Authorization")
            if path.path.endswith("/manifest"):
                self.write(manifest)
            elif path.path.endswith("/cases"):
                split = parse_qs(path.query)["split"][0]
                seen.append((split, token))
                if (split == "sealed") != (token == "Bearer sealed"):
                    self.write({}, 403)
                    return
                rows = cases[split]
                if tamper:
                    rows = [{**rows[0], "public_input": {"question": "Modified"}}]
                self.write({"benchmark_digest": manifest["benchmark_digest"], "split": split, "cases": rows, "next_cursor": None})
            elif fail_grade:
                self.write({**submitted["job"], "state": "failed", "problem": {"code": "judge_timeout", "retryable": True}})
            else:
                self.write({**submitted["job"], "state": "completed", "feedback": {"score": score, "reason": "Rubric applied"}})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            submitted.update(body=body, key=self.headers.get("Idempotency-Key"),
                             job={key: body[key] for key in ("benchmark_digest", "evaluator_digest", "case_id", "split", "evaluation_id")})
            submitted["job"]["grade_id"] = "job-1"
            self.write({**submitted["job"], "state": "queued"}, 202)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            benchmark = RemoteBenchmark(f"http://127.0.0.1:{server.server_port}", "smoke", "v1", "search",
                                        "sealed" if legacy else None,
                                        interval=0.001)
            yield benchmark, seen, submitted
        finally:
            server.shutdown()
            thread.join()


class RemoteBenchmarkTest(unittest.TestCase):
    def test_registered_snapshot_pins_continuous_grader_and_uses_canonical_cases(self):
        with provider(score=0.625) as (remote, _, submitted), TemporaryDirectory() as directory:
            path = Path(directory)
            cases = {split: [{"id": case.id, "split": split, "public": case.public, "expected": None}
                             for case in remote.search_snapshot().cases if case.split == split]
                     for split in ("train", "val")}
            source = {"splits": {split: _split_metadata(rows) for split, rows in cases.items()},
                      "input_schema": {"type": "object"}, "output_schema": {"type": "string"}, "fixtures": []}
            upstream = {key: remote.manifest[key] for key in ("benchmark_digest", "evaluator_digest", "score_kind")}
            manifest = {"format": "rsi.benchmark.v3", "benchmark_id": "smoke", "version": "v1",
                        "evaluator": http_evaluator(upstream, []), "dataset_digest": digest(source), **source}
            raw_snapshot = RegisteredBenchmark.from_source(manifest, cases)
            registry = BenchmarkRegistry(path / "registry.sqlite3")
            registry.register(raw_snapshot)
            options = {"benchmark_id": "smoke", "version": "v1",
                       "grader": {"url": remote.search.base_url, "token_env": "RSI_TEST_GRADER", "poll_seconds": 0.001}}
            with patch.dict(os.environ, {"RSI_BENCHMARK_REGISTRY": str(registry.path), "RSI_TEST_GRADER": "search"}):
                snapshot = load_run_benchmark(options, path)
                benchmark = connect_registered_grader(snapshot, options, {})
                changed = {**manifest, "evaluator": http_evaluator({**upstream, "evaluator_digest": wire_digest("changed")}, [])}
                with self.assertRaisesRegex(ValueError, "does not match its live grader contract"):
                    connect_registered_grader(RegisteredBenchmark.from_source(changed, cases), options, {})
            self.assertEqual(benchmark.lock, raw_snapshot.lock)
            case = benchmark.validation_cases()[0][0]
            grade = benchmark.grade(case, BusinessResult("report", {}, {}, {"trace": {}}), "a" * 64,
                                    request_id="b" * 64, candidate_id="candidate", record=lambda *_: None)
            self.assertEqual(grade.score, 0.625)
            self.assertEqual(submitted["body"]["benchmark_digest"], upstream["benchmark_digest"])

    def test_search_only_fetches_two_splits_and_grades_async(self):
        with provider() as (benchmark, seen, submitted):
            snapshot = benchmark.search_snapshot()
            self.assertEqual(seen, [("train", "Bearer search"), ("val", "Bearer search")])
            self.assertEqual(snapshot.split_counts, {"train": 1, "val": 1})
            case = snapshot.cases[1]
            saved = {}
            grade = benchmark.grade(case, BusinessResult("wrong", {}, {}, {"trace": {}}), "a" * 64,
                                    request_id="b" * 64, candidate_id="candidate", record=saved.__setitem__)
            self.assertEqual(grade.score, 0)
            self.assertEqual(submitted["key"], grade.evaluation_id)
            self.assertEqual(saved["job"]["state"], "completed")
            validation, digest = benchmark.validation_cases()
            self.assertEqual(seen, [("train", "Bearer search"), ("val", "Bearer search")])
            self.assertEqual([case.split for case in validation], ["val"])
            self.assertEqual(digest, snapshot.validation_digest)

    def test_legacy_version_keeps_sealed_scope(self):
        with provider(legacy=True) as (benchmark, seen, _):
            snapshot = benchmark.search_snapshot()
            self.assertEqual(seen, [("train", "Bearer search"), ("dev", "Bearer search")])
            self.assertEqual(snapshot.split_counts, {"train": 1, "dev": 1, "sealed": 1})
            self.assertEqual(benchmark.validation_cases()[1], snapshot.validation_digest)
            self.assertEqual(seen[-1], ("sealed", "Bearer sealed"))

    def test_failed_judge_is_diagnostic_without_score(self):
        with provider(fail_grade=True) as (benchmark, _, _):
            case = benchmark.search_snapshot().cases[0]
            saved = {}
            with self.assertRaisesRegex(RemoteGradeError, "judge_timeout"):
                benchmark.grade(case, BusinessResult("answer", {}, {}, {"trace": {}}), "a" * 64,
                                request_id="b" * 64, candidate_id="candidate", record=saved.__setitem__)
            self.assertEqual(saved["job"]["state"], "failed")
            self.assertNotIn("feedback", saved["job"])

    def test_rejects_changed_case_at_pinned_version(self):
        with provider(tamper=True) as (benchmark, _, _):
            with self.assertRaisesRegex(ValueError, "split digest mismatch"):
                benchmark.search_snapshot()
