"""Trace archive files and SQLite trial references survive success and failure."""

import hashlib
import json
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from rsi_platform.infrastructure.ledger import Ledger
from rsi_platform.infrastructure.trace_archive import LocalTraceArchive
from rsi_platform.integrations.benchmarks.contracts import Case
from rsi_platform.application.experiments.trials import trial
from rsi_platform.protocols.model import Binding, BusinessResult, BusinessRunFailed, Candidate, digest

from support import trial_settings


class TraceArchiveTest(unittest.IsolatedAsyncioTestCase):
    async def test_completed_and_failed_runs_keep_received_trace_and_attachment(self):
        candidate = Candidate(Binding("invoice", "v1", "runtime", "opencode", "1.18.31", "native", "rev", "rule"),
                              "base", {"rule": "Invoice rules"})
        case = Case("invoice-1", "val", {"question": "Calculate the total"}, "USD 1.00")
        artifact = b"invoice attachment"
        attachment = hashlib.sha256(artifact).hexdigest()

        outcomes = iter(("completed", "failed"))

        def run(_candidate, _public, request_id):
            trace = {"request_id": request_id, "trace": {"events": [{"type": "business.output"}]}, "state": next(outcomes)}
            if trace["state"] == "failed":
                trace["error"] = {"code": "example_failure"}
                raise BusinessRunFailed(trace, {attachment: artifact})
            return BusinessResult("USD 1.00", {}, {}, trace, {attachment: artifact})

        settings = trial_settings(run)
        with TemporaryDirectory() as directory:
            root = Path(directory) / "run"
            with Ledger(root, "archive", 2, LocalTraceArchive(root)) as ledger:
                ledger.register(candidate)
                key, result, trace_digest = await trial(settings, ledger, candidate, case, "val")
                self.assertEqual(trace_digest, digest(result.raw_trace))
                self.assertEqual(json.loads((root / "traces" / f"{trace_digest}.json").read_bytes()), result.raw_trace)
                with self.assertRaises(BusinessRunFailed) as failed:
                    await trial(settings, ledger, candidate, case, "train")
            failure = failed.exception.result
            with closing(sqlite3.connect(root / "ledger.sqlite3")) as db:
                rows = db.execute("SELECT request_id, state, trace_digest, score, error FROM trials ORDER BY ordinal").fetchall()
            self.assertEqual(rows, [(key, "collected", trace_digest, None, None),
                                    (failure["request_id"], "failed", digest(failure), None, "business_run_failed")])
            self.assertEqual(json.loads((root / "traces" / f"{digest(failure)}.json").read_bytes()), failure)
            self.assertEqual(list((root / "artifacts").iterdir()), [root / "artifacts" / attachment])
            self.assertEqual((root / "artifacts" / attachment).read_bytes(), artifact)
