"""Exercise physical trial accounting, stop conditions and offline recovery."""
import asyncio
import json
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from rsi_platform.application.commands.experiment import _run_ledger, validate_run_id
from rsi_platform.application.experiments.trials import (
    ACCEPTANCE_PHASE,
    independent_eval,
    ordered_trials,
    search_feedback,
)
from rsi_platform.infrastructure.artifacts import rebuild_index
from rsi_platform.infrastructure.ledger import Ledger
from rsi_platform.infrastructure.trace_archive import LocalTraceArchive
from rsi_platform.integrations.benchmarks.contracts import Case, Grade
from rsi_platform.integrations.optimizers.manifests import OPTIMIZERS
from rsi_platform.protocols.budget import TrialBudget
from rsi_platform.protocols.model import Binding, BusinessResult, Candidate, InfrastructureError
from support import trial_settings


class TrialSafetyTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.candidate = Candidate(Binding("demo", "v1", "test", "opencode", "1", "test", "catalog", "rules"), "base", {})

    def test_git_incompatible_run_names_fail_early(self):
        validate_run_id("pilot.1")
        for name in ("pilot..1", "run.lock", "pilot.", "a" * 65):
            with self.subTest(name=name), self.assertRaises(ValueError):
                validate_run_id(name)

    def test_same_run_label_in_separate_directories_never_reuses_a_request(self):
        ids = set()
        for folder in ("one", "two"):
            root = self.root / folder
            with Ledger(root, "test", 1, LocalTraceArchive(root)) as ledger:
                ledger.register(self.candidate)
                ids.add(ledger.reserve(self.candidate, "train", "case", {}))
                ledger.state(status="searching")
                state = json.loads((root / "state.json").read_bytes())
                self.assertEqual(ledger.db.execute("SELECT id FROM execution").fetchone(), (state["execution_id"],))
                with self.assertRaisesRegex(ValueError, "finished run"):
                    rebuild_index(root)
        self.assertEqual(len(ids), 2)

    async def test_missing_usage_never_consumes_an_acceptance_slot(self):
        def run(_candidate, _public, request_id):
            return BusinessResult("A", {}, {}, {"request_id": request_id})

        train = Case("t", "train", {"question": "one"}, "A")
        val = Case("v", "val", {"question": "two"}, "A")
        benchmark = SimpleNamespace(method="text_exact", grade=lambda *_a, **_k: Grade(1, "ok"))
        for retries, workers in ((0, 1), (1, 1), (1, 5)):
            settings = trial_settings(run, optimizer=OPTIMIZERS["rrsi"], benchmark=benchmark, max_parallel_trials=workers)
            root = self.root / f"{retries}-{workers}"
            budget = TrialBudget(search=5, retries=retries, acceptance=2)
            with self.subTest(retries=retries, workers=workers), Ledger(root, "test", budget.total, LocalTraceArchive(root)) as ledger:
                ledger.allocate(budget)
                rows = await search_feedback(settings, ledger, self.candidate, [train] * 5, capture_traces=False)
                self.assertEqual(len(rows), 5)
                self.assertEqual(ledger.remaining(), 2)
                self.assertEqual(ledger.db.execute("SELECT count(retry_of) FROM trials").fetchone(), (retries,))
                with self.assertRaisesRegex(InfrastructureError, "search trial budget"):
                    ledger.reserve(self.candidate, "train", "t", train.public)
                for _ in range(2):
                    await independent_eval(settings, ledger, self.candidate, (val,), ACCEPTANCE_PHASE)
                self.assertEqual(ledger.remaining(), 0)

    async def test_stop_dispatch_and_drain_an_inflight_case(self):
        started, finished = [], []
        both_started = asyncio.Event()

        async def evaluate(case, stopped):
            started.append(case.id)
            if case.id == "0":
                await both_started.wait()
                raise InfrastructureError("down")
            both_started.set()
            await asyncio.sleep(0.01)
            finished.append(case.id)
            return {}

        cases = [Case(str(number), "train", {}, None) for number in range(10)]
        with self.assertRaisesRegex(InfrastructureError, "down"):
            await ordered_trials(SimpleNamespace(max_parallel_trials=2), cases, evaluate)
        self.assertEqual(started, ["0", "1"])
        self.assertEqual(finished, ["1"])

    async def test_drain_does_not_dispatch_more_repetitions_or_usage_retries(self):
        cases = [Case(key, "val", {"key": key}, "A") for key in ("A", "B", "C")]
        for retries in (False, True):
            calls = []
            started = threading.Barrier(2)
            failed = threading.Event()

            def run(_candidate, public, request_id):
                calls.append(public["key"])
                if len(calls) <= 2:
                    started.wait(timeout=3)
                if public["key"] == "A":
                    raise InfrastructureError("first failure")
                self.assertTrue(failed.wait(timeout=3))
                return BusinessResult("A", {}, {}, {"request_id": request_id})

            benchmark = SimpleNamespace(method="text_exact", grade=lambda *_a, **_k: Grade(1, "ok"))
            settings = trial_settings(run, benchmark=benchmark, optimizer=OPTIMIZERS["rrsi" if retries else "gepa"],
                                      max_parallel_trials=2, validation_repeats=1 if retries else 4)
            root = self.root / str(retries)
            with Ledger(root, "test", 12, LocalTraceArchive(root)) as ledger:
                ledger.register(self.candidate)
                ledger.allocate(TrialBudget(search=6, retries=2, acceptance=4))
                original = ledger.fail

                def fail(request_id, code):
                    original(request_id, code)
                    failed.set()

                with patch.object(ledger, "fail", fail), self.assertRaisesRegex(InfrastructureError, "first failure"):
                    if retries:
                        train = [Case(case.id, "train", case.public, "A") for case in cases]
                        await search_feedback(settings, ledger, self.candidate, train, capture_traces=False)
                    else:
                        await independent_eval(settings, ledger, self.candidate, tuple(cases), ACCEPTANCE_PHASE)
                self.assertCountEqual(calls, ["A", "B"])
                self.assertEqual(ledger.remaining(), 10)

    async def test_duplicate_validation_samples_share_only_identical_inputs(self):
        def run(_candidate, public, request_id):
            return BusinessResult(public["answer"], {}, {}, {"request_id": request_id})

        a, b = [Case("v", "val", {"answer": answer}, "A") for answer in ("A", "B")]
        benchmark = SimpleNamespace(method="text_exact",
                                    grade=lambda case, result, *_a, **_k: Grade(int(result.output == "A"), "ok"))
        settings = trial_settings(run, benchmark=benchmark, max_parallel_trials=3, validation_repeats=3)
        root = self.root / "duplicate"
        with Ledger(root, "test", 8, LocalTraceArchive(root)) as ledger:
            ledger.allocate(TrialBudget(search=6, retries=0, acceptance=2))
            feedback = await search_feedback(settings, ledger, self.candidate, [a, b, a], capture_traces=False)
            self.assertEqual([row["score"] for row in feedback], [1, 0, 1])
            self.assertEqual(ledger.remaining(), 2)

    def test_index_failure_preserves_verdict_and_can_be_repaired_without_new_trials(self):
        root = self.root / "test"
        with patch("rsi_platform.infrastructure.artifacts.index_artifacts", side_effect=OSError("full")):
            with self.assertRaises(OSError), _run_ledger(self.root, SimpleNamespace(), "test", 1) as ledger:
                ledger.lock_digest = "a" * 64
                ledger.state("accepted", candidate_id="candidate")
        state = json.loads((root / "state.json").read_bytes())
        self.assertEqual((state["state"], state["archive_state"]), ("accepted", "failed"))
        state = rebuild_index(root)
        self.assertEqual((state["state"], state["archive_state"]), ("accepted", "complete"))
        self.assertNotIn("archive_error", state)
        self.assertTrue((root / "artifact-index.json").is_file())

    def test_archive_failure_does_not_hide_the_original_error_or_log_private_values(self):
        with patch("rsi_platform.infrastructure.artifacts.index_artifacts", side_effect=OSError("full")):
            with self.assertRaises(KeyError), _run_ledger(self.root, SimpleNamespace(), "test", 1) as ledger:
                ledger.lock_digest = "a" * 64
                raise KeyError("private-value")
        self.assertNotIn("private-value", (self.root / "test/diagnostic.json").read_text())
        self.assertEqual(rebuild_index(self.root / "test")["state"], "failed")
