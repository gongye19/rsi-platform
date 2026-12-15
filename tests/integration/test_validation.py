import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from rsi_platform.integrations.benchmarks.sources.local import BenchmarkSpec
from rsi_platform.infrastructure.files import write_json
from rsi_platform.infrastructure.ledger import Ledger
from rsi_platform.infrastructure.trace import LocalTraceArchive
from rsi_platform.application.bootstrap.config import load_settings
from rsi_platform.integrations.benchmarks.contracts import BENCHMARK_FORMAT, VALIDATION_BENCHMARK_FORMAT, Case, Grade
from rsi_platform.application.experiments.replay import replay
from rsi_platform.application.experiments.run import validate_selection
from rsi_platform.application.experiments.trials import author_feedback, independent_eval
from rsi_platform.application.experiments.validation import compare_case, compare_validation
from rsi_platform.integrations.optimizers.registry import GEPA
from rsi_platform.protocols.model import Binding, BusinessResult, Candidate


class ValidationTest(unittest.IsolatedAsyncioTestCase):
    async def test_gepa_receives_mean_and_acceptance_reuses_the_same_runs(self):
        with TemporaryDirectory() as directory:
            root = Path(directory) / "run"
            binding = Binding("battery", "v1", "test", "opencode", "1", "test", "catalog", "rules")
            candidate = Candidate(binding, "base", {})
            case = Case("claim", "val", {"question": "Check a claim"}, True)
            scores = iter(("0", "1", "1"))
            request_ids = []

            def run(_candidate, _public, request_id, phase):
                self.assertEqual(phase, "val")
                request_ids.append(request_id)
                return BusinessResult(next(scores), {}, {}, {"request_id": request_id})

            settings = SimpleNamespace(
                service=SimpleNamespace(run=run), git=None, author=GEPA, trace_events=(),
                benchmark=SimpleNamespace(method="text_exact", grade=lambda case, result, *_args, **_kw:
                                          Grade(float(result.output), "Fixture score")),
                max_parallel_trials=1, validation_repeats=3, validation_min_correct_delta=None,
                validation_trial_score_delta=None,
            )
            with Ledger(root, "repeat", 3, LocalTraceArchive(root)) as ledger:
                row, = await author_feedback(settings, ledger, candidate, [case], capture_traces=True)
                self.assertEqual(row["score"], 2 / 3)
                self.assertEqual(row["trace"], ())
                self.assertEqual(row["output"], "")
                reused, = await independent_eval(settings, ledger, candidate, (case,), "val", reuse_validation=True)
            self.assertEqual(len(set(request_ids)), 3)
            self.assertEqual(reused["score"], row["score"])
            self.assertEqual([run["request_id"] for run in reused["repetitions"]], request_ids)
            self.assertTrue(all(run["reused"] for run in reused["repetitions"]))

    async def test_thresholded_validation_accepts_when_improved_cases_outnumber_regressions(self):
        with TemporaryDirectory() as directory:
            root = Path(directory) / "run"
            binding = Binding("battery", "v1", "test", "opencode", "1", "test", "catalog", "rules")
            baseline = Candidate(binding, "base", {"rule": "baseline"})
            candidate = Candidate(binding, "base", {"rule": "candidate"})
            cases = tuple(Case(key, "val", {"question": key}, True)
                          for key in ("small-loss", "first-win", "second-win", "large-loss"))
            scores = {
                (baseline.id, "small-loss"): iter("100"),
                (candidate.id, "small-loss"): iter("000"),
                (baseline.id, "first-win"): iter("000"),
                (candidate.id, "first-win"): iter("101"),
                (baseline.id, "second-win"): iter("100"),
                (candidate.id, "second-win"): iter("111"),
                (baseline.id, "large-loss"): iter("111"),
                (candidate.id, "large-loss"): iter("000"),
            }

            def run(current, public, request_id, phase):
                self.assertEqual(phase, "val")
                return BusinessResult(next(scores[current.id, public["question"]]), {}, {}, {"request_id": request_id})

            settings = SimpleNamespace(
                service=SimpleNamespace(run=run), git=None, author=GEPA, algorithm="gepa", trace_events=(),
                benchmark=SimpleNamespace(method="text_exact", grade=lambda case, result, *_args, **_kw:
                                          Grade(float(result.output), "Fixture score")),
                adapter=None, benchmark_version="v1", max_parallel_trials=1, validation_repeats=3,
                validation_min_correct_delta=2, validation_trial_score_delta=None,
            )
            decision = {"search_digest": "search", "validation_digest": "validation", "validation_split": "val",
                        "validation_min_correct_delta": 2}
            with Ledger(root, "repeat", 24, LocalTraceArchive(root)) as ledger:
                old = await author_feedback(settings, ledger, baseline, list(cases), capture_traces=False, baseline=baseline)
                new = await author_feedback(settings, ledger, candidate, list(cases), capture_traces=False, baseline=baseline)
                self.assertEqual([row["score"] for row in old], [0.5, 0.5, 0.5, 0.5])
                self.assertEqual([row["score"] for row in new], [0.5, 1.0, 1.0, 0.0])
                result = await validate_selection(settings, ledger, candidate, baseline, cases, decision, 1)
                report = json.loads((ledger.root / "validation-report.json").read_bytes())
            self.assertEqual(result["state"], "accepted")
            self.assertEqual(result["baseline_mean"], result["candidate_mean"])
            self.assertEqual(report["validation_comparison"]["score"], 1)
            self.assertEqual(report["validation_comparison"]["improved"], ["first-win", "second-win"])
            self.assertEqual(report["validation_comparison"]["unchanged"], ["small-loss"])
            self.assertEqual(report["validation_comparison"]["regressed"], ["large-loss"])

    def test_equal_numbers_of_improved_and_regressed_cases_do_not_pass(self):
        baseline = [{"case_id": "one", "repetitions": [{"score": 0}] * 3},
                    {"case_id": "two", "repetitions": [{"score": 1}] * 3}]
        candidate = [{"case_id": "one", "repetitions": [{"score": 1}] * 3},
                     {"case_id": "two", "repetitions": [{"score": 0}] * 3}]
        result = compare_validation(baseline, candidate, repeats=3, minimum_correct_delta=2)
        self.assertEqual(result["score"], 0)
        self.assertFalse(result["accepted"])

    def test_continuous_repetitions_ignore_an_isolated_score_jump(self):
        def rows(scores):
            return [{"score": score} for score in scores]

        reference = rows([0.5, 0.375, 0.625])
        for after, expected in (([0.375, 1, 0.5], 0), ([0.5, 0.625, 0.625], 1),
                                ([0.375, 0.5, 0.25], -1)):
            with self.subTest(after=after):
                result = compare_case(reference, rows(after), repeats=3, trial_score_delta=0.125)
                self.assertEqual(result["score"], expected)

    def test_binary_validation_compares_correct_counts_instead_of_trial_order(self):
        def to_rows(scores):
            return [{"score": score} for score in scores]

        for baseline, candidate, want in (
            ([1, 0, 0], [0, 1, 1], 0),
            ([0, 0, 0], [0, 1, 1], 1),
            ([1, 1, 1], [0, 1, 0], -1),
        ):
            result = compare_case(to_rows(baseline), to_rows(candidate), repeats=3, minimum_correct_delta=2)
            self.assertEqual(result["score"], want)
        with self.assertRaisesRegex(ValueError, "scores of 0 or 1"):
            compare_case(to_rows([0, 0, 0]), to_rows([1, 0.5, 0]), repeats=3, minimum_correct_delta=2)

    async def test_replay_rejects_changed_benchmark_adapter(self):
        binding = Binding("invoice", "v1", "test", "opencode", "1", "test", "catalog", "rules")
        candidate = Candidate(binding, "base", {})
        settings = SimpleNamespace(adapter=SimpleNamespace(binding=binding), author=GEPA,
                                   benchmark=SimpleNamespace(), benchmark_version="v1")
        bundle = {"validation": {"benchmark_version": "v1"},
                  "compatibility": {"author_optimizer": {"benchmark_adapter": {
                      **GEPA.benchmark_adapter.identity, "version": "different",
                  }}}}
        with patch("rsi_platform.application.experiments.replay.accepted_candidate", return_value=candidate):
            with self.assertRaisesRegex(ValueError, "changed the frozen Benchmark adapter"):
                await replay(settings, None, bundle, None)

    def test_new_experiments_require_local_train_val_before_connecting(self):
        settings = """
[business]
agent_id = "invoice"
revision = "v1"
[runtime]
id = "invoice.opencode"
family = "opencode"
version = "1.18.31"
protocol = "rsi.native-bundle.v2"
catalog_revision = "catalog"
slot = "rules"
[algorithm]
name = "gepa"
[worker]
[benchmark]
"""
        with TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "run.toml"
            write_json(root / "old-benchmark.json", {
                "format": BENCHMARK_FORMAT, "benchmark_id": "invoice", "version": "v1",
                "splits": {"search": "search.jsonl", "sealed": "sealed.jsonl"}, "grading": {"method": "text_exact"},
            })
            for benchmark, message in (
                ('provider = "http"', "local benchmark.manifest"),
                ('manifest = "old-benchmark.json"', "train and val"),
            ):
                with self.subTest(benchmark=benchmark), patch("rsi_platform.application.bootstrap.config.business_endpoint") as connect:
                    config.write_text(settings + benchmark)
                    with self.assertRaisesRegex(ValueError, message):
                        load_settings(config, author_only=True)
                    connect.assert_not_called()

    async def test_val_reuses_only_existing_scores_and_fills_missing_cases(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = root / "benchmark.json"
            write_json(manifest, {
                "format": VALIDATION_BENCHMARK_FORMAT, "benchmark_id": "invoice", "version": "v2",
                "splits": {"train": "train.jsonl", "val": "val.jsonl"}, "grading": {"method": "text_exact"},
            })
            for split, questions in (("train", ["learn"]), ("val", ["check-one", "check-two"])):
                rows = [{"id": key, "split": split, "public": {"question": key}, "expected": "correct"} for key in questions]
                (root / f"{split}.jsonl").write_text("\n".join(map(json.dumps, rows)))

            benchmark = BenchmarkSpec.load(manifest)
            snapshot = benchmark.search_snapshot()
            self.assertEqual(snapshot.split_counts, {"train": 1, "val": 2})
            binding = Binding("invoice", "v1", "test", "opencode", "1", "test", "catalog", "rules")
            baseline = Candidate(binding, "base", {"rules": "wrong"})
            candidate = Candidate(binding, "base", {"rules": "correct"})
            calls = []

            def run(current, public, request_id, phase):
                calls.append((current.id, public["question"], phase))
                return BusinessResult(current.native["rules"], {}, {}, {"request_id": request_id})

            settings = SimpleNamespace(
                git=None, service=SimpleNamespace(run=run), benchmark=benchmark,
                benchmark_version=benchmark.version, algorithm="test", adapter=None, max_parallel_trials=2,
                validation_repeats=1,
            )
            decision = {"search_digest": snapshot.search_digest, "validation_split": "val",
                        "validation_digest": snapshot.validation_digest}
            cases, _ = benchmark.validation_cases()
            run = root / "run"
            with Ledger(run, "run", 4, LocalTraceArchive(run)) as ledger:
                ledger.register(baseline)
                ledger.register(candidate)
                await independent_eval(settings, ledger, baseline, cases, "val")
                await independent_eval(settings, ledger, candidate, cases[:1], "val")
                result = await validate_selection(settings, ledger, candidate, baseline, None, decision, 1)
                report = json.loads((ledger.root / "validation-report.json").read_bytes())
                self.assertFalse((ledger.root / "sealed-report.json").exists())
                self.assertTrue((ledger.root / "harness-bundle.json").exists())
            self.assertEqual(result["state"], "accepted")
            self.assertEqual(len(calls), 4)
            self.assertEqual(calls[-1], (candidate.id, "check-two", "val"))
            self.assertTrue(all(row["reused"] for row in report["baseline"]))
            self.assertTrue(report["candidate"][0]["reused"])
            self.assertNotIn("reused", report["candidate"][1])
