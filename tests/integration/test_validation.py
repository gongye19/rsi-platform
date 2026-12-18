import json
import unittest
from itertools import cycle
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from rsi_platform.infrastructure.ledger import Ledger
from rsi_platform.protocols.budget import TrialBudget
from rsi_platform.infrastructure.trace_archive import LocalTraceArchive
from rsi_platform.integrations.benchmarks.contracts import Case, Grade
from rsi_platform.application.experiments.replay import replay
from rsi_platform.application.experiments.run import validate_selection
from rsi_platform.application.experiments.trials import ACCEPTANCE_PHASE, search_feedback, independent_eval
from rsi_platform.application.experiments.comparison import compare_case, compare_validation
from rsi_platform.protocols.model import ActivationRejected, Binding, BusinessResult, Candidate

from support import GEPA, phases, trial_settings


DECISION = {"search_digest": "search", "validation_digest": "validation", "validation_split": "val",
            "benchmark_lock": None, "author_optimizer": {"benchmark_adapter": None}}


class ValidationTest(unittest.IsolatedAsyncioTestCase):
    def test_decimal_threshold_is_inclusive_in_both_directions(self):
        for old, new, expected in ((0.2, 0.3, 1), (0.3, 0.2, -1), (0.2, 0.29999999999, 0),
                                   (0.29999999999, 0.2, 0)):
            result = compare_case([{"score": old}] * 3, [{"score": new}] * 3, repeats=3, trial_score_delta=0.1)
            self.assertEqual(result["score"], expected)

    async def test_unmatched_business_version_receipt_is_archived_without_a_grade(self):
        versions = {"code_commit": "a" * 40, "data_version": "snapshot-1", "model": {"id": "test-model"}}
        binding = Binding("invoice", "v1", "test", "opencode", "1", "test", "catalog", "rules")
        candidate = Candidate(binding, "base", {})
        case = Case("claim", "val", {"question": "Check a claim"}, True)

        def run(_candidate, _public, request_id):
            return BusinessResult("correct", {}, {}, {"request_id": request_id, "receipt": {
                "business_versions": {**versions, "data_version": "snapshot-2"},
            }})

        settings = trial_settings(run, business_capabilities={"business_versions": versions})
        with TemporaryDirectory() as directory:
            root = Path(directory) / "run"
            with Ledger(root, "drift", 1, LocalTraceArchive(root)) as ledger:
                ledger.register(candidate)
                with self.assertRaisesRegex(ActivationRejected, "business_versions"):
                    await independent_eval(settings, ledger, candidate, (case,), "val")
                entry, = ledger.db.execute("SELECT state, score, trace_digest, error FROM trials")
                state, score, trace_digest, error = entry
                self.assertEqual((state, score, error), ("failed", None, "activation_rejected"))
                archived = json.loads((root / "traces" / f"{trace_digest}.json").read_bytes())
                self.assertEqual(archived["receipt"]["business_versions"]["data_version"], "snapshot-2")

    async def test_gepa_receives_mean_and_acceptance_runs_fresh_trials(self):
        with TemporaryDirectory() as directory:
            root = Path(directory) / "run"
            binding = Binding("battery", "v1", "test", "opencode", "1", "test", "catalog", "rules")
            candidate = Candidate(binding, "base", {})
            case = Case("claim", "val", {"question": "Check a claim"}, True)
            scores = iter(("0", "1", "1", "1", "1", "1"))
            request_ids = []

            def run(_candidate, _public, request_id):
                request_ids.append(request_id)
                return BusinessResult(next(scores), {}, {}, {"request_id": request_id})

            settings = trial_settings(
                run, validation_repeats=3,
                benchmark=SimpleNamespace(method="text_exact", grade=lambda case, result, *_args, **_kw:
                                          Grade(float(result.output), "Fixture score")))
            with Ledger(root, "repeat", 6, LocalTraceArchive(root)) as ledger:
                ledger.allocate(TrialBudget(search=3, retries=0, acceptance=3))
                row, = await search_feedback(settings, ledger, candidate, [case], capture_traces=True)
                self.assertEqual(row["score"], 2 / 3)
                self.assertEqual(row["trace"], ())
                self.assertEqual(row["output"], "")
                again, = await search_feedback(settings, ledger, candidate, [case], capture_traces=True)
                self.assertEqual(again["score"], row["score"])
                self.assertEqual(len(request_ids), 3)
                accepted, = await independent_eval(settings, ledger, candidate, (case,), ACCEPTANCE_PHASE)
                self.assertEqual(phases(ledger), ["val"] * 3 + ["acceptance"] * 3)
            self.assertEqual(len(set(request_ids)), 6)
            self.assertEqual(accepted["score"], 1)
            self.assertEqual([run["request_id"] for run in accepted["repetitions"]], request_ids[3:])
            self.assertFalse(any("reused" in run for run in accepted["repetitions"]))

    async def test_thresholded_validation_accepts_when_improved_cases_outnumber_regressions(self):
        with TemporaryDirectory() as directory:
            root = Path(directory) / "run"
            binding = Binding("battery", "v1", "test", "opencode", "1", "test", "catalog", "rules")
            baseline = Candidate(binding, "base", {"resource_digests": {"rule": "baseline"}})
            candidate = Candidate(binding, "base", {"resource_digests": {"rule": "candidate"}})
            cases = tuple(Case(key, "val", {"question": key}, True)
                          for key in ("small-loss", "first-win", "second-win", "large-loss"))
            scores = {
                (baseline.id, "small-loss"): cycle("100"),
                (candidate.id, "small-loss"): cycle("000"),
                (baseline.id, "first-win"): cycle("000"),
                (candidate.id, "first-win"): cycle("101"),
                (baseline.id, "second-win"): cycle("100"),
                (candidate.id, "second-win"): cycle("111"),
                (baseline.id, "large-loss"): cycle("111"),
                (candidate.id, "large-loss"): cycle("000"),
            }
            def run(current, public, request_id):
                return BusinessResult(next(scores[current.id, public["question"]]), {}, {}, {"request_id": request_id})

            settings = trial_settings(
                run, validation_repeats=3, validation_min_correct_delta=2,
                benchmark=SimpleNamespace(method="text_exact", validation_cases=lambda: (cases, "validation"),
                                          grade=lambda case, result, *_args, **_kw:
                                          Grade(float(result.output), "Fixture score")))
            decision = {**DECISION, "validation_min_correct_delta": 2}
            with Ledger(root, "repeat", 48, LocalTraceArchive(root)) as ledger:
                old = await search_feedback(settings, ledger, baseline, list(cases), capture_traces=False, baseline=baseline)
                new = await search_feedback(settings, ledger, candidate, list(cases), capture_traces=False, baseline=baseline)
                self.assertEqual([row["score"] for row in old], [0.5, 0.5, 0.5, 0.5])
                self.assertEqual([row["score"] for row in new], [0.5, 1.0, 1.0, 0.0])
                result = await validate_selection(settings, ledger, candidate, baseline, decision, 1, lock_digest="d" * 64)
                report = json.loads((ledger.root / "validation-report.json").read_bytes())
                self.assertEqual(phases(ledger), ["val"] * 24 + ["acceptance"] * 24)
            self.assertEqual(report["validation_runs"], "independent")
            self.assertEqual(report["acceptance_rule"], "net_improved_cases")
            self.assertTrue(report["validation_visible_to_search"])
            self.assertEqual(report["regressed_case_ids"], ["small-loss", "large-loss"])
            self.assertEqual(report["max_case_score_drop"], 1)
            self.assertEqual(report["reflection_calls"], 1)
            self.assertEqual(result["state"], "accepted")
            self.assertEqual(result["baseline_mean"], result["candidate_mean"])
            self.assertEqual(result["validation_cases"], 4)
            self.assertEqual(result["regressed_cases"], 2)
            self.assertEqual(result["validation_split"], "val")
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
        settings = trial_settings(
            None, native_bundle=SimpleNamespace(binding=binding, files={}, selection=None, runtime_lock=None),
            benchmark=SimpleNamespace(identity=None, package_digest=None, validation_cases=lambda: ((), None)))
        bundle = {"validation": {"benchmark_version": "v1"},
                  "compatibility": {"author_optimizer": {"benchmark_adapter": {
                      **GEPA.benchmark_adapter.identity, "version": "different",
                  }}}}
        with patch("rsi_platform.application.experiments.replay.accepted_candidate", return_value=candidate):
            with self.assertRaisesRegex(ValueError, "changed the frozen Benchmark adapter"):
                await replay(settings, None, bundle, None)

    async def test_acceptance_ignores_search_scores_and_runs_both_versions_again(self):
        with TemporaryDirectory() as directory:
            cases = tuple(Case(key, "val", {"question": key}, "correct") for key in ("check-one", "check-two"))
            benchmark = SimpleNamespace(
                method="text_exact", version="v2", validation_split="val",
                validation_cases=lambda: (cases, "validation"),
                grade=lambda case, result, *_args, **_kw: Grade(float(result.output == case.expected), "Fixture score"))
            binding = Binding("invoice", "v1", "test", "opencode", "1", "test", "catalog", "rules")
            baseline = Candidate(binding, "base", {"resource_digests": {"rules": "wrong"}})
            candidate = Candidate(binding, "base", {"resource_digests": {"rules": "correct"}})
            calls = []

            def run(current, public, request_id):
                calls.append((current.id, public["question"]))
                return BusinessResult(current.native["resource_digests"]["rules"], {}, {}, {"request_id": request_id})

            settings = trial_settings(run, benchmark=benchmark, benchmark_version=benchmark.version, max_parallel_trials=2)
            decision = DECISION
            run_root = Path(directory) / "run"
            with Ledger(run_root, "run", 7, LocalTraceArchive(run_root)) as ledger:
                ledger.register(baseline)
                ledger.register(candidate)
                await independent_eval(settings, ledger, baseline, cases, "val")
                await independent_eval(settings, ledger, candidate, cases[:1], "val")
                result = await validate_selection(settings, ledger, candidate, baseline, decision, 1, lock_digest="d" * 64)
                report = json.loads((ledger.root / "validation-report.json").read_bytes())
                bundle = json.loads((ledger.root / "harness-bundle.json").read_bytes())
                unchanged = await validate_selection(settings, ledger, baseline, baseline, decision, 1, lock_digest="d" * 64)
                self.assertEqual(phases(ledger), ["val"] * 3 + ["acceptance"] * 4)
            self.assertEqual(result["state"], "accepted")
            self.assertEqual(bundle["changed_slots"], ["rules"])
            self.assertEqual(unchanged["state"], "no_upgrade")
            self.assertEqual(set(calls[3:]), {(version.id, case.id) for version in (baseline, candidate) for case in cases})
            self.assertFalse(any("reused" in row for row in report["baseline"] + report["candidate"]))

    async def test_thresholded_feedback_fills_in_baseline_runs_the_optimizer_has_not_asked_for(self):
        with TemporaryDirectory() as directory:
            root = Path(directory) / "run"
            binding = Binding("battery", "v1", "test", "opencode", "1", "test", "catalog", "rules")
            baseline = Candidate(binding, "base", {"resource_digests": {"rule": "baseline"}})
            candidate = Candidate(binding, "base", {"resource_digests": {"rule": "candidate"}})
            case = Case("claim", "val", {"question": "claim"}, True)
            scores = {baseline.id: cycle("000"), candidate.id: cycle("111")}

            def run(current, _public, request_id):
                return BusinessResult(next(scores[current.id]), {}, {}, {"request_id": request_id})

            settings = trial_settings(
                run, validation_repeats=3, validation_min_correct_delta=2,
                benchmark=SimpleNamespace(method="text_exact", grade=lambda case, result, *_args, **_kw:
                                          Grade(float(result.output), "Fixture score")))
            with Ledger(root, "fill", 6, LocalTraceArchive(root)) as ledger:
                ledger.register(baseline)
                row, = await search_feedback(settings, ledger, candidate, [case], capture_traces=False, baseline=baseline)
                self.assertEqual(row["score"], 1.0)
                self.assertEqual(ledger.remaining(), 0)

