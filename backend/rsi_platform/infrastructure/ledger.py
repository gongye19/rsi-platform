"""Persistent experiment trial and trace accounting."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from rsi_platform.infrastructure.files import write_json
from rsi_platform.infrastructure.artifacts import index_artifacts
from rsi_platform.application.experiments.ports import TraceArchive
from rsi_platform.protocols.model import (
    BusinessResult,
    Candidate,
    InfrastructureError,
    canonical,
    digest,
)


class Ledger:
    def __init__(self, root: Path, run_id: str, max_trials: int, trace_archive: TraceArchive):
        root.mkdir(parents=True, exist_ok=False, mode=0o700)
        self.root, self.run_id, self.max_trials = root, run_id, max_trials
        self.lock_digest: str | None = None
        self.trace_archive = trace_archive
        self.db = sqlite3.connect(root / "ledger.sqlite3")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript("""
            CREATE TABLE candidates(id TEXT PRIMARY KEY, record TEXT NOT NULL);
            CREATE TABLE snapshots(id TEXT PRIMARY KEY, parent_id TEXT, candidate_id TEXT NOT NULL REFERENCES candidates(id));
            CREATE TABLE candidate_commits(candidate_id TEXT PRIMARY KEY REFERENCES candidates(id),
                git_commit TEXT NOT NULL, git_ref TEXT NOT NULL, bundle_digest TEXT NOT NULL);
            CREATE TABLE trials (
                request_id TEXT PRIMARY KEY, ordinal INTEGER UNIQUE NOT NULL,
                candidate_id TEXT NOT NULL REFERENCES candidates(id),
                phase TEXT NOT NULL, case_id TEXT NOT NULL, input_digest TEXT NOT NULL,
                state TEXT NOT NULL, trace_digest TEXT, score REAL, error TEXT
            );
            CREATE INDEX validation_scores ON trials(candidate_id, case_id, input_digest, ordinal DESC)
                WHERE phase='val' AND state='graded';
        """)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.db.close()

    def write_report(self, relative: str, payload: dict) -> None:
        write_json(self.root / relative, payload)

    def candidate_commit(self, candidate_id: str, delivery: dict) -> None:
        row = (candidate_id, delivery["git_commit"], delivery["git_ref"], delivery["bundle_digest"])
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO candidate_commits VALUES (?,?,?,?)", row)
            current = self.db.execute("SELECT * FROM candidate_commits WHERE candidate_id=?", (candidate_id,)).fetchone()
            if current != row:
                raise InfrastructureError("Candidate Git identity changed during the experiment")

    def write_artifact_index(self) -> None:
        if self.lock_digest is not None:
            rows = self.db.execute("SELECT request_id, candidate_id, phase, case_id, trace_digest FROM trials ORDER BY ordinal")
            index = index_artifacts(self.root, self.run_id, self.lock_digest, rows)
            index["candidates"] = [{"candidate_id": candidate_id, "git_commit": commit, "git_ref": ref, "bundle_digest": sha}
                                   for candidate_id, commit, ref, sha in self.db.execute("SELECT * FROM candidate_commits")]
            self.write_report("artifact-index.json", index)

    def register(self, candidate: Candidate, snapshot_id: str | None = None, parent_id: str | None = None) -> None:
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO candidates VALUES (?,?)", (candidate.id, canonical(candidate.record()).decode()))
            if snapshot_id is not None:
                self.db.execute("INSERT OR IGNORE INTO snapshots VALUES (?,?,?)", (snapshot_id, parent_id, candidate.id))
                bound, = self.db.execute("SELECT candidate_id FROM snapshots WHERE id=?", (snapshot_id,)).fetchone()
                if bound != candidate.id:
                    raise InfrastructureError("FlashRSI Snapshot mapped to more than one native candidate")

    def reserve(self, candidate: Candidate, phase: str, case_id: str, public: dict) -> str:
        with self.db:
            ordinal = self.db.execute("SELECT count(*) FROM trials").fetchone()[0] + 1
            if ordinal > self.max_trials:
                raise InfrastructureError("Experiment trial budget exceeded")
            key = digest({"run": self.run_id, "candidate": candidate.id, "phase": phase,
                          "case_id": case_id, "ordinal": ordinal, "input": digest(public)})
            self.db.execute("INSERT INTO trials VALUES (?,?,?,?,?,?, 'reserved', NULL, NULL, NULL)",
                            (key, ordinal, candidate.id, phase, case_id, digest(public)))
            return key

    def collect(self, request_id: str, result: BusinessResult) -> str:
        return self.archive(request_id, result.raw_trace, result.attachments)

    def archive(self, request_id: str, raw: dict, attachments: dict[str, bytes]) -> str:
        trace_digest = self.trace_archive.save(raw, attachments)
        with self.db:
            self.db.execute("UPDATE trials SET state='collected', trace_digest=? WHERE request_id=?",
                            (trace_digest, request_id))
        return trace_digest

    def grade(self, request_id: str, score: float) -> None:
        with self.db:
            self.db.execute("UPDATE trials SET state='graded', score=? WHERE request_id=?", (score, request_id))

    def validation_results(self, candidate: Candidate, case_id: str, public: dict, limit: int) -> list[dict]:
        # Single-rollout acceptance keeps the latest score. Repeated evaluation
        # freezes the first complete sample across selection and acceptance.
        order = "ASC" if limit > 1 else "DESC"
        rows = self.db.execute(f"""
            SELECT request_id, score, trace_digest FROM trials
            WHERE candidate_id=? AND phase='val' AND case_id=? AND input_digest=? AND state='graded'
            ORDER BY ordinal {order} LIMIT ?
        """, (candidate.id, case_id, digest(public), limit))
        results = []
        for request_id, score, trace_digest in rows:
            feedback = json.loads((self.root / "grades" / request_id / "feedback.json").read_bytes())
            if (feedback["request_id"], feedback["case_id"], feedback["score"], feedback["trace_digest"]) != (
                    request_id, case_id, score, trace_digest):
                raise InfrastructureError("Stored validation feedback does not match the graded trial")
            results.append(feedback)
        return results

    def result(self, trace_digest: str) -> dict:
        return self.trace_archive.read(trace_digest)

    def fail(self, request_id: str, code: str) -> None:
        with self.db:
            self.db.execute("UPDATE trials SET state='failed', error=? WHERE request_id=?", (code, request_id))

    def state(self, status: str, **details) -> None:
        lock = {"lock_digest": self.lock_digest} if self.lock_digest is not None else {}
        write_json(self.root / "state.json", {"run_id": self.run_id, "state": status, **lock, **details})
