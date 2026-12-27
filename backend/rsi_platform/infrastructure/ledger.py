"""Persistent experiment trial and trace accounting."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from uuid import uuid4

from rsi_platform.infrastructure.artifacts import FINAL_STATES, archive_seal, rebuild_index
from rsi_platform.infrastructure.files import json_bytes, write_bytes
from rsi_platform.infrastructure.progress import progress
from rsi_platform.infrastructure.trace_archive import TraceArchive
from rsi_platform.protocols.budget import TrialBudget
from rsi_platform.protocols.model import (
    BusinessResult,
    Candidate,
    InfrastructureError,
    canonical,
    digest,
)


class Ledger:
    def __init__(self, root: Path, run_id: str, max_trials: int, trace_archive: TraceArchive, *,
                 lock: dict | None = None):
        root.mkdir(parents=True, exist_ok=False, mode=0o700)
        self.root, self.run_id, self.max_trials = root, run_id, max_trials
        lock = lock or {}
        self.lock_digest: str | None = lock.get("lock_digest")
        snapshot = lock.get("benchmark", {}).get("snapshot", {})
        baseline = lock.get("harness", {}).get("git", {}).get("baseline_commit")
        optimizer = lock.get("optimizer", {}).get("ref")
        self.phase = "preparing"
        self.trace_archive = trace_archive
        self.budget: TrialBudget | None = None
        # Callbacks write distinct paths. Seal one digest when all grading has finished.
        self._file_hashes: dict[str, str] = {}
        self.execution_id = uuid4().hex
        self.db = sqlite3.connect(root / "ledger.sqlite3")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript("""
            CREATE TABLE experiments (
                id TEXT PRIMARY KEY, run_id TEXT NOT NULL,
                benchmark_id TEXT, benchmark_version TEXT, baseline_commit TEXT,
                optimizer TEXT, lock_digest TEXT, state TEXT NOT NULL,
                result TEXT, archive_digest TEXT,
                archive_state TEXT NOT NULL DEFAULT 'pending' CHECK(archive_state IN ('pending','complete','failed')),
                archive_error TEXT,
                CHECK ((benchmark_id IS NULL) = (benchmark_version IS NULL))
            );
            CREATE TABLE candidates (
                id TEXT PRIMARY KEY, experiment_id TEXT NOT NULL REFERENCES experiments(id),
                native_digest TEXT NOT NULL
            );
            CREATE TABLE trials (
                request_id TEXT PRIMARY KEY, ordinal INTEGER UNIQUE NOT NULL,
                candidate_id TEXT NOT NULL REFERENCES candidates(id),
                phase TEXT NOT NULL, case_id TEXT NOT NULL, input_digest TEXT NOT NULL,
                state TEXT NOT NULL, trace_digest TEXT, score REAL, error TEXT, feedback TEXT,
                allocation TEXT NOT NULL, retry_of TEXT UNIQUE REFERENCES trials(request_id)
            );
            CREATE INDEX trial_allocations ON trials(allocation);
            CREATE INDEX validation_scores ON trials(candidate_id, case_id, input_digest, ordinal DESC)
                WHERE phase='val' AND state='graded';
        """)

        with self.db:
            self.db.execute("""
                INSERT INTO experiments (id, run_id, benchmark_id, benchmark_version,
                                         baseline_commit, optimizer, lock_digest, state)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'preparing')
            """, (self.execution_id, run_id, snapshot.get("benchmark_id"), snapshot.get("version"),
                  baseline, optimizer, self.lock_digest))

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.db.close()

    def write_report(self, relative: str, payload: dict) -> None:
        self.write_record(relative, json_bytes(payload))

    def write_record(self, relative: str, data: bytes) -> None:
        write_bytes(self.root / relative, data)
        self._file_hashes[relative] = hashlib.sha256(data).hexdigest()

    def write_artifact_index(self) -> None:
        if self.lock_digest is not None:
            rebuild_index(self.root)

    def register(self, candidate: Candidate) -> None:
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO candidates (id, experiment_id, native_digest) VALUES (?,?,?)",
                            (candidate.id, self.execution_id, candidate.native_digest))

    def allocate(self, budget: TrialBudget) -> None:
        if budget.total != self.max_trials or self.budget is not None or self.remaining() != self.max_trials:
            raise ValueError("Allocate the full trial budget once before search")
        self.budget = budget
        progress("budget search=%d retries=%d acceptance=%d", budget.search, budget.retries, budget.acceptance)

    def _used(self, allocation: str) -> int:
        return self.db.execute("SELECT count(*) FROM trials WHERE allocation=?", (allocation,)).fetchone()[0]

    def can_retry(self) -> bool:
        return self.budget is not None and self._used("retries") < self.budget.retries

    def reserve(self, candidate: Candidate, phase: str, case_id: str, public: dict, *,
                retry_of: str | None = None) -> str:
        # Only the event-loop thread owns this connection. No await separates the check and insert.
        allocation = "acceptance" if phase == "acceptance" else "search"
        if retry_of is not None:
            allocation = "retries"
        with self.db:
            if self.budget is not None and self._used(allocation) >= getattr(self.budget, allocation):
                raise InfrastructureError(f"Experiment {allocation} trial budget exceeded")
            ordinal = self.db.execute("SELECT count(*) FROM trials").fetchone()[0] + 1
            if ordinal > self.max_trials:
                raise InfrastructureError("Experiment trial budget exceeded")
            input_digest = digest(public)
            request_id = digest({"execution": self.execution_id, "candidate": candidate.id, "phase": phase,
                                 "case_id": case_id, "ordinal": ordinal, "input": input_digest})
            self.db.execute("INSERT INTO trials VALUES (?,?,?,?,?,?, 'reserved', NULL, NULL, NULL, NULL, ?, ?)",
                            (request_id, ordinal, candidate.id, phase, case_id, input_digest, allocation, retry_of))
        progress("trial %d/%d phase=%s candidate=%.12s request=%.12s%s", ordinal, self.max_trials, phase,
                 candidate.id, request_id, " retry" if retry_of else "")
        return request_id

    def remaining(self) -> int:
        """Trials still available in this run's budget."""
        return self.max_trials - self.db.execute("SELECT count(*) FROM trials").fetchone()[0]

    def collect(self, request_id: str, result: BusinessResult) -> str:
        return self.archive(request_id, result.raw_trace, result.attachments)

    def archive(self, request_id: str, raw: dict, attachments: dict[str, bytes]) -> str:
        trace_digest = self.trace_archive.save(raw, attachments)
        with self.db:
            self.db.execute("UPDATE trials SET state='collected', trace_digest=? WHERE request_id=?",
                            (trace_digest, request_id))
        progress("request=%.12s collected", request_id)
        return trace_digest

    def grade(self, request_id: str, score: float, feedback: dict | None = None) -> None:
        with self.db:
            self.db.execute("UPDATE trials SET state='graded', score=?, feedback=? WHERE request_id=?",
                            (score, canonical(feedback).decode() if feedback is not None else None, request_id))
        progress("request=%.12s graded score=%g", request_id, score)

    def validation_results(self, candidate: Candidate, case_id: str, public: dict, limit: int) -> list[dict]:
        # Search-phase scores only. The first graded runs are kept, so an optimizer sees one
        # stable grade per candidate and case however often it asks.
        rows = self.db.execute("""
            SELECT request_id, score, trace_digest, feedback FROM trials
            WHERE candidate_id=? AND phase='val' AND case_id=? AND input_digest=? AND state='graded'
            ORDER BY ordinal ASC LIMIT ?
        """, (candidate.id, case_id, digest(public), limit))
        return [dict(json.loads(feedback), request_id=request, case_id=case_id, score=score, trace_digest=trace)
                for request, score, trace, feedback in rows]

    def fail(self, request_id: str, code: str) -> None:
        with self.db:
            self.db.execute("UPDATE trials SET state='failed', error=? WHERE request_id=?", (code, request_id))
        progress("request=%.12s failed error=%s", request_id, code)

    def state(self, status: str, **details) -> None:
        self.phase = status
        progress("state=%s", status)
        final = status in FINAL_STATES
        with self.db:
            self.db.execute("""
                UPDATE experiments SET state=?, lock_digest=?, result=? WHERE id=?
            """, (status, self.lock_digest, canonical(details).decode(), self.execution_id))
            if final:
                seal = archive_seal(self.db, self._file_hashes)
                self.db.execute("UPDATE experiments SET archive_digest=? WHERE id=?", (seal, self.execution_id))
