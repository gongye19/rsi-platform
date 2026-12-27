"""Exercise shared Benchmark ingestion, storage, and run selection."""
import hashlib
import json
import os
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from rsi_platform.application.commands.benchmark import import_benchmark, list_benchmarks, show_benchmark
from rsi_platform.application.setup.config import validation_policy
from rsi_platform.integrations.benchmarks.importing import directory_snapshot, http_snapshot
from rsi_platform.integrations.benchmarks.registration import entry_snapshot, load_run_benchmark
from rsi_platform.integrations.benchmarks.snapshot import RegisteredBenchmark, _split_metadata, evaluator
from rsi_platform.integrations.benchmarks.store import BenchmarkRegistry
from rsi_platform.protocols.model import BusinessResult, canonical, digest
from rsi_platform.receiver.model_gateway import serving
from support import GEPA


class BenchmarkStoreTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "source"
        self.source.mkdir()
        self.registry = BenchmarkRegistry(self.root / "benchmarks.sqlite3")
        self.manifest = {
            "format": "rsi.benchmark.v2",
            "benchmark_id": "battery",
            "version": "v1",
            "splits": {"train": "train.jsonl", "val": "val.jsonl"},
            "grading": {"method": "json_fields"},
        }
        self.cases = {
            split: [{"id": split, "split": split, "public": {"question": question},
                     "expected": {"answer": "锂金属", "confidence": 1.0}}]
            for split, question in (("train", "训练问题"), ("val", "验证问题"))
        }
        self.write_source()

    def write_source(self):
        (self.source / "benchmark.json").write_bytes(canonical(self.manifest))
        for split, rows in self.cases.items():
            data = [json.dumps(row, ensure_ascii=False).encode() for row in rows]
            (self.source / f"{split}.jsonl").write_bytes(b"\r\n" + b"\r\n".join(data) + b"\r\n")

    def test_all_local_imports_share_the_configured_registry(self):
        config = self.root / "platform.toml"
        source = '[source]\nadapter = "directory@v1"\npath = "source"\n'
        registration = self.root / "registration.toml"
        registration.write_text('schema = "rsi.benchmark-registration.v1"\nid = "battery"\nversion = "v1"\n' + source)
        config.write_text('schema = "rsi.platform-config.v1"\n[storage]\nstate_dir = "."\n'
                          '[benchmarks.cells]\nref = "battery@v1"\nsource.path = "source"\n')
        registered = import_benchmark(directory=self.source, platform_config=config)
        self.assertEqual(registered["state"], "registered")
        for options in ({"registration": registration}, {"ref": "battery@v1"}, {"ref": "cells"}):
            with self.subTest(options=options):
                imported = import_benchmark(**options, platform_config=config)
                self.assertEqual(imported, {**registered, "state": "existing"})
        self.assertEqual(list_benchmarks(None, platform_config=config), self.registry.list())
        shown = show_benchmark("battery", "v1", platform_config=config)
        self.assertEqual(shown["lock"]["package_digest"], registered["package_digest"])
        with self.assertRaisesRegex(ValueError, "belong to --url"):
            import_benchmark(ref="battery@v1", version="v2", platform_config=config)
        with self.assertRaisesRegex(ValueError, "--url requires"):
            import_benchmark(url="https://example.invalid", platform_config=config)

    def test_holdout_is_locked_and_excluded_from_optimizer_cases(self):
        original = directory_snapshot(self.source)
        self.manifest = original.manifest.copy()
        self.cases["holdout"] = [{"id": f"final-{i}", "split": "holdout", "public": {"question": str(i)},
                                  "expected": {"answer": "hidden"}} for i in range(2)]
        self.manifest["splits"] = {name: _split_metadata(rows) for name, rows in self.cases.items()}
        self.manifest["dataset_digest"] = digest({key: self.manifest[key]
                                                  for key in ("splits", "input_schema", "output_schema", "fixtures")})
        self.write_source()
        self.registry.register(directory_snapshot(self.source))
        version = self.registry.load("battery", "v1")
        search = version.search_snapshot()
        self.assertEqual(search.search_digest, original.search_snapshot().search_digest)
        self.assertNotEqual(version.package_digest, original.package_digest)
        self.assertEqual([case.id for case in search.cases], ["train", "val"])
        self.assertEqual(search.split_counts, {"train": 1, "val": 1, "holdout": 2})
        self.assertEqual((search.acceptance_count, search.acceptance_split), (2, "holdout"))
        final, signature = version.validation_cases()
        self.assertEqual([case.id for case in final], ["final-0", "final-1"])
        self.assertEqual(signature, self.manifest["splits"]["holdout"]["sha256"])
        self.cases["holdout"][0]["public"] = self.cases["val"][0]["public"]
        self.manifest["splits"]["holdout"] = _split_metadata(self.cases["holdout"])
        with self.assertRaisesRegex(ValueError, "overlap"):
            RegisteredBenchmark.from_source(self.manifest, self.cases)

    def test_repeated_validation_requires_a_benchmark_adapter(self):
        with self.assertRaisesRegex(ValueError, "does not support Benchmark evaluation"):
            validation_policy({"validation_repeats": 2}, directory_snapshot(self.source),
                              replace(GEPA, benchmark_adapter=None))

    def test_partial_credit_is_known_before_business_trials(self):
        budget = {"validation_repeats": 3, "validation_min_correct_delta": 1}
        snapshot = directory_snapshot(self.source)
        with self.assertRaisesRegex(ValueError, "binary"):
            validation_policy(budget, snapshot, GEPA)
        policy = validation_policy({"validation_repeats": 3, "validation_trial_score_delta": 0.1}, snapshot, GEPA)
        self.assertEqual(policy.trial_score_delta, 0.1)
        self.cases["val"][0]["expected"] = {"one": 1}
        self.write_source()
        self.assertEqual(validation_policy(budget, directory_snapshot(self.source), GEPA).min_correct_delta, 1)

    def test_http_and_directory_resolve_to_one_snapshot(self):
        local = directory_snapshot(self.source)

        class Export(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                if self.path != "/v1/benchmarks/battery/versions/v1":
                    self.send_error(404)
                elif self.headers.get("Authorization") != "Bearer import-token":
                    self.send_error(401)
                else:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(canonical({"manifest": local.manifest, "cases": local.cases}))

        with serving(ThreadingHTTPServer(("127.0.0.1", 0), Export)) as server:
            with patch.dict(os.environ, {"BENCHMARK_TEST_TOKEN": "import-token"}):
                source = {"base_url": f"http://127.0.0.1:{server.server_port}", "token_env": "BENCHMARK_TEST_TOKEN"}
                remote = entry_snapshot(("battery", "v1"), {"source": source}, self.root)
                with self.assertRaisesRegex(ValueError, "adapter or fields"):
                    entry_snapshot(("battery", "v1"), {"source": {**source, "path": "source"}}, self.root)
        self.assertEqual(remote.identity, local.identity)
        self.assertEqual(self.registry.register(remote)["state"], "registered")
        self.assertEqual(self.registry.register(local)["state"], "existing")
        self.assertEqual(self.registry.list("battery"), [{"benchmark_id": "battery", "version": "v1",
                                                          "package_digest": local.package_digest}])
        with patch.dict(os.environ, {"RSI_BENCHMARK_REGISTRY": str(self.registry.path)}):
            suite = load_run_benchmark({"benchmark_id": "battery", "version": "v1"})
            with self.assertRaisesRegex(ValueError, "configured package_digest"):
                load_run_benchmark({"benchmark_id": "battery", "version": "v1", "package_digest": "f" * 64})
        self.assertEqual(suite.identity, local.identity)
        self.assertEqual(suite.search_snapshot().split_counts, {"train": 1, "val": 1})

    def test_http_private_references_require_https_off_loopback(self):
        with self.assertRaisesRegex(ValueError, "HTTPS or local loopback"):
            http_snapshot("http://example.invalid", "battery", "v1")

    def test_empty_registry_is_readable(self):
        self.registry.path.touch()
        self.assertEqual(self.registry.list(), [])
        with self.assertRaisesRegex(ValueError, "Unknown Benchmark"):
            self.registry.load("battery", "v1")

    def test_builtin_evaluator_digests(self):
        originals = {
            "text_exact": "014d635a91cc13da272882c648ab5327d3224a0fad7898d5ed6587cff908d5a1",
            "json_exact": "9be0f6345be752b7bc0a5064d4b6c655bd7926ecbde330e0b071aacc61187d3b",
            "json_fields": "157729f8e154009d074d4455eb989e0f16f93e08b521b0001fa7959aee3f19ee",
            "artifact_checks": "e236cdff09fe0c264617b866aa4c2ffb1dcdd7a56406b896ddb11b578e237a88",
        }
        for method, fingerprint in originals.items():
            self.assertEqual(evaluator(method, "1")["digest"], fingerprint)
        self.assertEqual(evaluator("json_exact")["version"], "2")
        self.assertNotEqual(evaluator("json_fields")["digest"], originals["json_fields"])

    def test_json_scoring_accepts_explanation_and_preserves_historic_evaluator(self):
        snapshot = directory_snapshot(self.source)
        manifest = {**snapshot.manifest, "output_schema": {"type": "object", "required": ["answer"]}}
        manifest["dataset_digest"] = digest({key: manifest[key]
                                             for key in ("splits", "input_schema", "output_schema", "fixtures")})
        current = RegisteredBenchmark.from_source(manifest, snapshot.cases)
        historical = RegisteredBenchmark.from_source(
            {**manifest, "version": "strict-v1", "evaluator": evaluator("json_fields", "1")}, snapshot.cases,
        )
        for suite in (current, historical):
            self.registry.register(suite)

        def score(suite, text):
            case, = suite.validation_cases()[0]
            result = BusinessResult(text, {}, {}, {})
            return suite.grade(case, result, "trace", request_id="request", candidate_id="candidate", record=None).score

        current = self.registry.load("battery", current.version)
        historical = self.registry.load("battery", historical.version)
        answer = '{"answer": "锂金属", "confidence": 1.0, "note": "contains a }"}'
        for text in (answer, f"```json {answer}```", f"结论如下：\n```json\n{answer}\n```\n我们核查了来源。",
                     f"结论如下 [来源：\n```json\n{answer}\n```",
                     f"核查结果 [来源 A]：{answer}。"):
            self.assertEqual(score(current, text), 1.0)
        self.assertEqual(score(historical, answer), 1.0)
        self.assertEqual(score(historical, f"结果：{answer}。"), 0.0)
        for text in ("没有输出", answer[:-1], f"{answer}\n{answer}", '{"answer":1,"answer":"锂金属"}',
                     '{"answer":"锂金属","confidence":NaN}'):
            with self.subTest(text=text):
                self.assertEqual(score(current, text), 0.0)
        self.assertEqual(score(current, '结果：{"answer":"锂金属","confidence":0.0}。'), 0.5)

    def test_train_change_rejected_and_new_version_is_independent(self):
        first = directory_snapshot(self.source)
        self.registry.register(first)
        self.cases["train"][0]["expected"]["answer"] = "锂离子"
        self.write_source()
        with self.assertRaisesRegex(ValueError, "already locked to different content"):
            self.registry.register(directory_snapshot(self.source))
        self.manifest["version"] = "v2"
        self.write_source()
        self.assertNotEqual(self.registry.register(directory_snapshot(self.source))["dataset_digest"], first.identity["dataset_digest"])
        self.assertEqual(self.registry.load("battery", "v1").cases["train"][0]["expected"]["answer"], "锂金属")

    def test_legacy_registry_read_then_rename_without_changing_the_snapshot(self):
        snapshot = directory_snapshot(self.source)
        self.registry.register(snapshot)
        with closing(sqlite3.connect(self.registry.path)) as db, db:
            db.execute("ALTER TABLE benchmark_snapshots RENAME TO benchmark_versions")
        before = self.registry.path.read_bytes()
        self.assertEqual(self.registry.load("battery", "v1").identity, snapshot.identity)
        self.assertEqual(self.registry.path.read_bytes(), before)
        self.assertEqual(self.registry.register(snapshot)["state"], "existing")
        with closing(sqlite3.connect(self.registry.path)) as db:
            self.assertEqual(db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(),
                             [("benchmark_snapshots",)])
        self.assertEqual(self.registry.load("battery", "v1").identity, snapshot.identity)

    def test_concurrent_import_is_idempotent(self):
        snapshot = directory_snapshot(self.source)
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(self.registry.register, [snapshot] * 4))
        self.assertCountEqual([result["state"] for result in results], ["registered", "existing", "existing", "existing"])

    def test_case_integrity_checked_when_reopening_registry(self):
        snapshot = directory_snapshot(self.source)
        self.registry.register(snapshot)
        self.cases["val"][0]["expected"]["answer"] = "changed"
        with closing(sqlite3.connect(self.registry.path)) as db, db:
            db.execute("UPDATE benchmark_snapshots SET cases = ?", (canonical(self.cases),))
        with self.assertRaisesRegex(ValueError, "val count or SHA-256 mismatch"):
            self.registry.load("battery", "v1")

    def test_native_v3_directory_validates_schema_and_strips_source_paths(self):
        snapshot = directory_snapshot(self.source)
        manifest = snapshot.manifest
        manifest["input_schema"] = {"type": "object", "required": ["sample_id"]}
        for split, rows in self.cases.items():
            rows[0]["public"] = {"sample_id": split}
            metadata = {"count": len(rows), "sha256": hashlib.sha256(canonical(rows[0]) + b"\n").hexdigest()}
            manifest["splits"][split] = metadata | {"path": f"{split}.jsonl"}
        dataset = {key: manifest[key] for key in ("input_schema", "output_schema", "fixtures")}
        dataset["splits"] = {split: {key: fields[key] for key in ("count", "sha256")}
                             for split, fields in manifest["splits"].items()}
        manifest["dataset_digest"] = digest(dataset)
        self.manifest = manifest
        self.write_source()
        upgraded = directory_snapshot(self.source)
        self.assertEqual(upgraded.manifest["splits"], dataset["splits"])
        manifest["input_schema"]["required"] = ["question"]
        with self.assertRaisesRegex(ValueError, "input_schema mismatch"):
            RegisteredBenchmark.from_source(manifest, self.cases)
