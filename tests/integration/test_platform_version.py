"""RSI selects one source version and freezes the resulting split."""

import json
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from rsi_platform.application.experiments.trials import _verify_trial_version
from rsi_platform.application.setup.config import _workflow_benchmark
from rsi_platform.integrations.benchmarks.contracts import PACKAGE_FORMAT
from rsi_platform.integrations.benchmarks.snapshot import RegisteredBenchmark
from rsi_platform.integrations.benchmarks.store import (
    BenchmarkRegistry,
    MissingBenchmark,
)
from rsi_platform.integrations.benchmarks.workflow import fetch_snapshot, freeze, select_cases
from rsi_platform.protocols.model import ActivationRejected


class PlatformVersionTest(unittest.TestCase):
    def test_receipt_is_required_and_exact(self):
        _verify_trial_version(1, {"receipt": {"version_id": 1}})
        for receipt in (
            None,
            {},
            {"version_id": True},
            {"version_id": 2},
            {"version_id": "1"},
        ):
            with self.subTest(receipt=receipt), self.assertRaises(ActivationRejected):
                _verify_trial_version(1, {"receipt": receipt})

    def setUp(self):
        self.rows = [
            dict(
                id=f"B{i}",
                task_id=f"T{i}",
                version_id=101,
                revision=1,
                decision="没问题" if i == 2 else None,
                reviewed_at="2026-12-25T00:00:00Z" if i == 2 else None,
                question=f"case {i}",
                rubric=[dict(type="llm", criterion="说明阈值", points=10)],
            )
            for i in (1, 2)
        ]

    def test_read_only_workflow_uses_cases_and_committed_wal_only(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "Workflow #1.sqlite"
            with self.assertRaisesRegex(ValueError, "cases"):
                fetch_snapshot(path, "battery", "lithium", 101)
            self.assertFalse(path.exists())
            with closing(sqlite3.connect(path)) as writer:
                writer.execute("PRAGMA journal_mode=WAL")
                writer.execute("CREATE TABLE cases(id, revision, task_id, version_id, question, rubric, decision, reviewed_at)")
                writer.executemany(
                    "INSERT INTO cases VALUES(:id,:revision,:task_id,:version_id,:question,:rubric,:decision,:reviewed_at)",
                    [dict(row, rubric=json.dumps(row["rubric"])) for row in self.rows],
                )
                writer.execute("INSERT INTO cases(version_id,rubric) VALUES(102,'ignored')")
                writer.commit()
                writer.execute("DELETE FROM cases")
                actual = fetch_snapshot(path, "battery", "lithium", 101)
                self.assertEqual(actual.identity, freeze("battery", "lithium", 101, self.rows).identity)
                writer.rollback()
                self.assertEqual(writer.execute("SELECT count(*) FROM cases").fetchone()[0], 3)

    def test_workflow_snapshot_is_self_contained_and_requires_plain_questions(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "registry.sqlite"
            registry = BenchmarkRegistry(path)
            snap = freeze("battery", "lithium", 101, self.rows)
            registry.register(snap)
            self.assertEqual(registry.register(snap)["state"], "existing")
            self.assertEqual(registry.load("battery", snap.version).cases, snap.cases)
            self.assertFalse(any(p.is_dir() for p in path.parent.iterdir()))
        for invalid in ("  ", None, {"text": "legacy", "files": []}):
            with self.subTest(question=invalid), self.assertRaises(ValueError):
                freeze("battery", "lithium", 101, [dict(self.rows[0], question=invalid), self.rows[1]])
        self.rows[0]["decision"] = "有问题"
        self.assertEqual(len(freeze("battery", "lithium", 101, self.rows).all_cases()), 2)

    def test_rsi_selects_revisions_before_status_and_keeps_rejections(self):
        old = dict(self.rows[0], decision="没问题")
        rejected = dict(old, decision="有问题", revision=2)
        rows = [rejected, old, self.rows[1], dict(old, id="B3", version_id=102)]
        self.assertEqual(select_cases(rows, 101, "approved"), [self.rows[1]])
        self.assertEqual(select_cases(rows, 101, "rejected"), [rejected])
        self.assertEqual(select_cases(rows, 101, "all"), [rejected, self.rows[1]])
        self.assertEqual(select_cases(rows, 101, "approved", {"B1": 1}), [old, self.rows[1]])
        for pins in ({"B1": 3}, {"B1": True}, {"B3": 1}, {"B1": 2}):
            with self.assertRaisesRegex(ValueError, "case_revisions"):
                select_cases(rows, 101, "approved", pins)
        pinned = freeze("battery", "lithium", 101, rows, case_revisions={"B1": 1})
        self.assertEqual(pinned.identity["case_revisions"], {"B1": 1})
        self.assertNotEqual(pinned.version, freeze("battery", "lithium", 101, rows).version)

    def test_snapshot_binds_source_revision_question_and_grading(self):
        def build():
            return freeze("battery", "lithium", 101, self.rows)

        snapshot = build()
        self.rows.reverse()
        self.assertEqual(build().identity, snapshot.identity)
        case = snapshot.all_cases()[0]
        self.assertEqual({c.id: c.version_id for c in snapshot.all_cases()}, {"B1": 101, "B2": 101})
        self.assertEqual(set(case.public), {"question"})
        self.assertEqual(snapshot.validation_score_kind, "continuous")
        self.rows[0]["rubric"][0]["criterion"] = "新评分规则"
        self.assertNotEqual(build().version, snapshot.version)
        self.rows[0]["revision"] = 2
        self.rows[0]["question"] = "查询 B 组的阻抗增量"
        self.assertNotEqual(build().package_digest, snapshot.package_digest)
        for invalid in (
            [],
            self.rows[:1],
            [self.rows[0]] * 2,
        ):
            with self.assertRaises(ValueError):
                freeze("battery", "lithium", 101, invalid)

    def test_identical_question_cannot_leak_across_splits(self):
        rows = [*self.rows, dict(self.rows[0], id="B3")]
        with self.assertRaisesRegex(ValueError, "overlap"):
            freeze("battery", "lithium", 101, rows, validation_case_ids=["B3"])
        snap = freeze("battery", "lithium", 101, rows)
        split = {case.id: case.split for case in snap.all_cases()}
        self.assertEqual(split["B1"], split["B3"])

    def test_swapping_versions_changes_snapshot_even_when_selected_ids_are_the_same(self):
        first = freeze("battery", "lithium", 101, self.rows)
        swapped = [dict(row, version_id=102) for row in self.rows]
        other = freeze("battery", "lithium", 102, swapped)
        self.assertNotEqual(other.package_digest, first.package_digest)
        self.assertNotEqual(other.version, first.version)

    def test_missing_or_invalid_source_cannot_use_an_experiment_default(self):
        for version in (None, False, "101", 0, -1):
            with self.subTest(version=version), self.assertRaises(ValueError):
                freeze(
                    "battery", "lithium", 101, [dict(self.rows[0], version_id=version), self.rows[1]]
                )

    def test_only_one_source_can_be_frozen(self):
        for invalid in (None, True, 0, "101", [101], [101, 102], 102):
            with self.subTest(version=invalid), self.assertRaisesRegex(ValueError, "source_version_id"):
                freeze("battery", "lithium", invalid, self.rows)
        snapshot = freeze("battery", "lithium", 101, self.rows)
        self.assertEqual(snapshot.identity["source_version_id"], 101)
        snapshot.cases["val"][0]["expected"]["version_id"] = 102
        manifest = dict(format=PACKAGE_FORMAT, benchmark_id="battery", version="mixed",
                        grading={"method": "mock_rubric"}, splits={"train": "train.jsonl", "val": "val.jsonl"})
        with self.assertRaisesRegex(ValueError, "exactly one source version"):
            RegisteredBenchmark.from_source(manifest, snapshot.cases)

    def test_unreviewed_filter_is_frozen(self):
        rows = [dict(row, decision=None, reviewed_at=None) for row in self.rows]
        snap = freeze("battery", "lithium", 101, rows, review_status="unreviewed")
        self.assertEqual(snap.identity["review_status"], "unreviewed")
        self.assertNotEqual(snap.version, freeze("battery", "lithium", 101, rows).version)

    def test_rsi_partitions_after_filtering(self):
        def build(**kwargs):
            return freeze("battery", "lithium", 101, self.rows, **kwargs)

        self.assertEqual({c.split for c in build().all_cases()}, {"train", "val"})
        manual = build(validation_case_ids=["B1"])
        self.assertEqual([(c.id, c.split) for c in manual.all_cases()], [("B2", "train"), ("B1", "val")])
        for invalid in ([], ["B3"], ["B1", "B2"]):
            with self.assertRaisesRegex(ValueError, "validation_case_ids"):
                build(validation_case_ids=invalid)
        with self.assertRaisesRegex(ValueError, "review_status"):
            build(review_status="unreviewed")
        with self.assertRaisesRegex(ValueError, "review_status"):
            build(review_status="invalid")
        with self.assertRaisesRegex(ValueError, "review_status"):
            build(review_status="approved")
        self.rows[0].update(decision="没问题", reviewed_at="2026-12-25T00:00:00Z")
        self.assertEqual(build(review_status="approved").identity["review_status"], "approved")
        self.assertNotEqual(build().version, build(review_status="approved").version)
        self.rows.append(dict(self.rows[0], id="B3"))
        auto = {c.id: c.split for c in build().all_cases()}
        self.assertEqual(auto["B1"], auto["B3"])
        with self.assertRaisesRegex(ValueError, "overlap"):
            build(validation_case_ids=["B1"])
        self.rows.pop(1)
        with self.assertRaisesRegex(ValueError, "overlap"):
            freeze("battery", "lithium", 101, self.rows)

    @patch("rsi_platform.application.setup.config.fetch_snapshot")
    def test_lock_never_refetches_or_accepts_a_different_selection(self, fetch):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "registry.sqlite"
            snapshot = freeze("battery", "lithium", 101, self.rows)
            selector = dict(benchmark_id="battery", version="workflow", source_version_id=101)
            experiment = SimpleNamespace(
                benchmark=selector, platform=SimpleNamespace(benchmark_registry=path)
            )
            frozen = dict(benchmark_lock=snapshot.identity)
            with self.assertRaises(MissingBenchmark):
                _workflow_benchmark(experiment, frozen, False)
            BenchmarkRegistry(path).register(snapshot)
            self.assertEqual(_workflow_benchmark(experiment, frozen, True).identity, snapshot.identity)
            with self.assertRaises(ValueError):
                _workflow_benchmark(experiment, None, True)
            with self.assertRaises(ValueError):
                _workflow_benchmark(experiment, dict(frozen, version_id=107), False)
            corrupt = dict(snapshot.identity, package_digest="0" * 64)
            with self.assertRaises(ValueError):
                _workflow_benchmark(experiment, dict(frozen, benchmark_lock=corrupt), False)
            for option in ({"case_revisions": {"B1": 1}}, {"review_status": "unreviewed"}, {"reviewed_only": True}, {"validation_case_ids": ["B1"]}):
                with self.assertRaisesRegex(ValueError, "selection changed"):
                    _workflow_benchmark(
                        SimpleNamespace(benchmark={**selector, **option}, platform=experiment.platform),
                        frozen,
                        False,
                    )
            selector["source_version_id"] = 102
            with self.assertRaises(ValueError):
                _workflow_benchmark(experiment, frozen, False)
            fetch.assert_not_called()
