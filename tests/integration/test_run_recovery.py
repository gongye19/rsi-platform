"""Exercise the CLI progress stream and publication checks with real local run files."""
import hashlib
import io
import json
import os
import sqlite3
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from rsi_platform import cli
from rsi_platform.application.commands.experiment import _run_ledger
from rsi_platform.application.experiments.lock import verify_replay_targets
from rsi_platform.infrastructure.artifacts import read_state, rebuild_index
from rsi_platform.protocols.diagnostics import step
from rsi_platform.protocols.model import Binding, Candidate, InfrastructureError, digest


class RunRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.candidate = Candidate(Binding("demo", "v1", "test", "opencode", "1", "test", "catalog", "rules"), "base", {})
        self.lock = "a" * 64

    def test_register_once_by_content_identity(self):
        with _run_ledger(self.root, SimpleNamespace(), "test", 1) as ledger:
            ledger.register(self.candidate)
            ledger.register(self.candidate)
            self.assertEqual(ledger.db.execute("SELECT * FROM candidates").fetchall(),
                             [(self.candidate.id, ledger.execution_id, self.candidate.native_digest)])

    def test_index_cannot_mask_changed_or_missing_referenced_content(self):
        attachment = b"test attachment"
        sha = hashlib.sha256(attachment).hexdigest()
        with _run_ledger(self.root, SimpleNamespace(), "accepted", 1) as ledger:
            ledger.lock_digest = self.lock
            ledger.register(self.candidate)
            key = ledger.reserve(self.candidate, "acceptance", "case", {})
            trace = ledger.archive(key, {"request_id": key, "trace": {"attachments": [
                {"artifact_id": "text", "media_type": "text/plain", "sha256": sha}]}}, {sha: attachment})
            grade = f"grades/{key}/feedback.json"
            ledger.write_report(grade, {"score": 1})
            ledger.grade(key, 1)
            ledger.write_report("validation-report.json", {
                "state": "accepted", "run_id": "accepted", "lock_digest": self.lock, "candidate_id": self.candidate.id,
                "baseline": [], "baseline_id": "baseline", "candidate": [
                    {"case_id": "case", "repetitions": [{"request_id": key, "trace_digest": trace, "score": 1}]}],
            })
            ledger.state("accepted", candidate_id=self.candidate.id)
        run = ledger.root

        index = run / "artifact-index.json"
        pristine = index.read_bytes()
        for data in (b"", b"{}", b'{"schema":"wrong"}'):
            index.write_bytes(data)
            rebuild_index(run)
            self.assertEqual(index.read_bytes(), pristine)
        for relative in (f"traces/{trace}.json", f"artifacts/{sha}", grade):
            path = run / relative
            original = path.read_bytes()
            for broken in (b'{"trace":{"attachments":[]}}', None):
                with self.subTest(path=relative, missing=broken is None):
                    if broken is None:
                        path.unlink()
                    else:
                        path.write_bytes(broken)
                    with self.assertRaises((ValueError, FileNotFoundError)):
                        rebuild_index(run)
                    state = read_state(run)
                    self.assertEqual((state["state"], state["archive_state"]), ("accepted", "failed"))
                    path.write_bytes(original)
                    rebuild_index(run)
                    self.assertEqual(index.read_bytes(), pristine)

        with closing(sqlite3.connect(run / "ledger.sqlite3")) as db, db:
            db.execute("DELETE FROM trials WHERE request_id=?", (key,))
        with self.assertRaisesRegex(ValueError, "graded trials"):
            rebuild_index(run)

    def test_reindex_rejects_changed_experiment_and_missing_feedback_after_initial_failure(self):
        with patch("rsi_platform.infrastructure.artifacts.index_artifacts", side_effect=OSError("full")):
            with self.assertRaises(OSError), _run_ledger(self.root, SimpleNamespace(), "seal", 1) as ledger:
                ledger.lock_digest = self.lock
                ledger.write_report("grades/one/feedback.json", {"score": 1})
                ledger.state("no_upgrade", reason="baseline")
        feedback = ledger.root / "grades/one/feedback.json"
        original = feedback.read_bytes()
        feedback.unlink()
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            rebuild_index(ledger.root)
        feedback.write_bytes(original)
        self.assertEqual(rebuild_index(ledger.root)["state"], "no_upgrade")
        with closing(sqlite3.connect(ledger.root / "ledger.sqlite3")) as db, db:
            db.execute("UPDATE experiments SET state='accepted'")
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            rebuild_index(ledger.root)

    def test_legacy_reindex_checks_reported_val_trials_without_rewriting_state(self):
        state = {"state": "accepted", "run_id": "legacy", "lock_digest": self.lock, "candidate_id": "new"}
        state_path = self.root / "state.json"
        original = json.dumps(state).encode()
        state_path.write_bytes(original)
        report_path = self.root / "validation-report.json"
        index = self.root / "artifact-index.json"
        report = {**state, "baseline_id": "base", "baseline": [], "candidate": []}
        with closing(sqlite3.connect(self.root / "ledger.sqlite3")) as db, db:
            db.executescript("""
                CREATE TABLE candidate_commits(candidate_id, git_commit, git_ref, bundle_digest);
                CREATE TABLE trials(request_id, ordinal, candidate_id, phase, case_id, state, trace_digest, score);
            """)
            for ordinal, candidate in enumerate(("base", "new", "other")):
                request = f"request-{ordinal}"
                db.execute("INSERT INTO trials VALUES (?, ?, ?, 'val', 'case', 'graded', NULL, ?)",
                           (request, ordinal, candidate, ordinal % 2))
                row = {"case_id": "case", "request_id": request, "score": ordinal % 2, "trace_digest": None}
                if candidate == "base":
                    report["baseline"].append(row)
                elif candidate == "new":
                    report["candidate"].append({"case_id": "case", "repetitions": [row]})
        report_path.write_text(json.dumps(report))
        self.assertEqual(rebuild_index(self.root)["archive_state"], "complete")
        self.assertEqual(state_path.read_bytes(), original)
        saved = index.read_bytes()
        for change in ({"validation_runs": "independent"}, {"candidate_id": "wrong"},
                       {"candidate": [{"case_id": "case", "request_id": "request-1", "trace_digest": None, "score": 0}]}):
            with self.subTest(change=change):
                report_path.write_text(json.dumps({**report, **change}))
                with self.assertRaisesRegex(ValueError, "Validation report"):
                    rebuild_index(self.root)
                self.assertEqual(state_path.read_bytes(), original)
                self.assertEqual(index.read_bytes(), saved)

    def test_unfinished_run_preserves_state_and_index(self):
        state = self.root / "state.json"
        original = json.dumps({"state": "searching", "lock_digest": self.lock}).encode()
        state.write_bytes(original)
        with self.assertRaisesRegex(ValueError, "new --run-id"):
            rebuild_index(self.root)
        self.assertEqual(state.read_bytes(), original)
        self.assertFalse((self.root / "artifact-index.json").exists())

    def test_cli_reports_missing_fields_without_dumping_arbitrary_lookup_values(self):
        for key in ("candidate_id", "private value\\nnew line", "a" * 100, ("user", "data")):
            stderr = io.StringIO()
            with self.subTest(key=key), patch.dict(os.environ, RSI_DEBUG=""), redirect_stderr(stderr), \
                    patch.object(cli, "dispatch", side_effect=KeyError(key)):
                self.assertEqual(cli.main(["catalog"]), 1)
                message = stderr.getvalue()
                self.assertIn("RSI_DEBUG=1", message)
                if key == "candidate_id":
                    self.assertIn("missing field 'candidate_id'", message)
                else:
                    self.assertIn("internal error (KeyError)", message)
                    self.assertNotIn(repr(key), message)

    def test_replay_rejects_changed_endpoint_or_grader(self):
        target = {"agent_id": "demo", "revision": "v1", "adapter": "http@v1", "url": "https://example.org"}
        grader = {"ref": "test@v1", "digest": "grader"}
        experiment = SimpleNamespace(business=target, slot="rules", git={"harness_id": "test"},
                                     registrations={"business": {"ref": "demo@v1"}, "benchmark": grader})
        lock = {"business": {"ref": "demo@v1", "endpoint_digest": digest(target["url"]), "connector": "http@v1",
                             "binding": {"agent_id": "demo", "business_revision": "v1", "slot": "rules"}},
                "harness": {"git": {"harness_id": "test"}}, "benchmark": grader.copy()}
        verify_replay_targets(experiment, lock)
        with patch.dict(target, url="https://other.example.org"), self.assertRaisesRegex(ValueError, "business"):
            verify_replay_targets(experiment, lock)
        with patch.dict(grader, digest="other"), self.assertRaisesRegex(ValueError, "grading"):
            verify_replay_targets(experiment, lock)

    def test_run_summary_is_interactive_only_and_uses_the_actual_verdict(self):
        result = dict(state="accepted", run_id="demo", optimizer="gepa@v1", trials=14, max_trials=18,
                      validation_split="holdout", validation_cases=4, regressed_cases=1,
                      baseline_mean=0.5, candidate_mean=0.5, output="/tmp/demo")
        for tty, flags in [(True, []), (True, ["--json"]), (True, ["--quiet"]), (False, [])]:
            stdout = io.StringIO()
            with self.subTest(tty=tty, flags=flags), patch.object(stdout, "isatty", return_value=tty), \
                    patch.object(cli, "run_experiment", return_value=result), \
                    redirect_stdout(stdout), redirect_stderr(io.StringIO()):
                self.assertEqual(cli.main(["run", *flags]), 0)
                if tty and not flags:
                    for part in ("验收通过", "尚未发布", "14 / 18", "holdout", "得分下降 1 题",
                                 "0.5000", "validation-report.json", "/tmp/demo"):
                        self.assertIn(part, stdout.getvalue())
                else:
                    self.assertEqual(json.loads(stdout.getvalue()), result)
        self.assertIn("验收未通过", cli._run_summary({**result, "state": "no_upgrade"}))

    def test_summary_does_not_claim_validation_for_skipped_or_evidence_runs(self):
        for state, text in (("no_upgrade", "跳过独立验收"), ("proposed", "harness-proposal.json"),
                            ("no_change", "未产生改动")):
            with self.subTest(state=state):
                summary = cli._run_summary(dict(state=state, run_id="demo", optimizer="test", output="out"))
                self.assertIn(text, summary)
                self.assertNotIn("validation-report.json", summary)
                self.assertNotIn("rsi publish", summary)

    def test_cli_live_progress_quiet_failure_and_interruption(self):
        for label, error, expected in (("ok", None, 0), ("quiet", None, 0), ("failed", InfrastructureError("offline"), 1),
                                       ("interrupt", KeyboardInterrupt(), 130)):
            stdout, stderr = io.StringIO(), io.StringIO()

            def run(_config, output, run_id, **_kwargs):
                with _run_ledger(output, SimpleNamespace(), run_id, 1) as ledger:
                    ledger.lock_digest = self.lock
                    ledger.state("searching")
                    ledger.register(self.candidate)
                    ledger.reserve(self.candidate, "train", "case", {"secret": "do-not-log"})
                    if label != "quiet":
                        self.assertIn("trial 1/1", stderr.getvalue())
                    if error:
                        with step("提交业务任务", "检查服务连接。"):
                            raise error
                    ledger.state("no_upgrade")
                return {"state": "no_upgrade"}

            args = ["run", "test.toml", "--output", str(self.root), "--run-id", label]
            if label == "quiet":
                args.append("--quiet")
            with self.subTest(label=label), patch.object(cli, "run_experiment", run), redirect_stdout(stdout), redirect_stderr(stderr):
                self.assertEqual(cli.main(args), expected)
            log = (self.root / label / "run.log").read_text()
            self.assertIn("trial 1/1", log)
            self.assertNotIn("do-not-log", log + stderr.getvalue())
            if error:
                state = read_state(self.root / label)
                self.assertEqual(state["failed_phase"], "searching")
                self.assertEqual(state["error"], "interrupted" if expected == 130 else "infrastructure_error")
                self.assertIn("interrupted" if expected == 130 else "offline", stderr.getvalue())
                if label == "failed":
                    self.assertEqual(stderr.getvalue().count("检查服务连接。"), 1)
                    diagnostic = json.loads((self.root / label / "diagnostic.json").read_bytes())
                    self.assertIn("提交业务任务", diagnostic["step"])
                self.assertEqual(stdout.getvalue(), "")
            else:
                self.assertEqual(json.loads(stdout.getvalue()), {"state": "no_upgrade"})
                self.assertEqual(not stderr.getvalue(), label == "quiet")
