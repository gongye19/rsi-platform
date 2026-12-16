"""Persistent experiment trial and trace accounting."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from rsi_platform.infrastructure.progress import progress
from rsi_platform.infrastructure.files import json_bytes, write_bytes, write_json
from rsi_platform.infrastructure.artifacts import index_artifacts
from rsi_platform.infrastructure.trace_archive import TraceArchive
from rsi_platform.protocols.budget import TrialBudget
from rsi_platform.protocols.model import (
    BusinessResult,
    Candidate,
    InfrastructureError,
    canonical,
    digest,
)


_FINAL_STATES = {"accepted", "no_upgrade", "proposed", "no_change", "reloaded", "failed"}


def _verify_acceptance(db: sqlite3.Connection, report: dict, state: dict, *, legacy: bool) -> None:
    if any(report[key] != state[key] for key in ("run_id", "lock_digest", "candidate_id", "state")):
        raise ValueError("Validation report and run state disagree")
    # Check both sides of the comparison, including every repetition. A removed
    # trial must not silently disappear from the next index.
    # Early runs reused selected val scores. Their ledger also contains search
    # scores for candidates that never made it into the report.
    shared_val = legacy and "validation_runs" not in report and not db.execute(
        "SELECT 1 FROM trials WHERE phase='acceptance' LIMIT 1").fetchone()
    phase = "val" if shared_val else "acceptance"
    actual = {row[0]: row[1:] for row in db.execute(
        "SELECT request_id, candidate_id, case_id, trace_digest, score FROM trials "
        "WHERE phase=? AND state='graded'", (phase,))}
    for side in ("baseline", "candidate"):
        for case in report[side]:
            for trial in case.get("repetitions", [case]):
                expected = (report[f"{side}_id"], case["case_id"], trial["trace_digest"], trial["score"])
                if actual.pop(trial["request_id"], None) != expected:
                    raise ValueError("Validation report does not match the graded trials")
    if actual and not shared_val:
        raise ValueError("Validation report omits graded acceptance trials")


def _build_index(root: Path, state: dict) -> dict:
    uri = (root / "ledger.sqlite3").resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        if "execution_id" in state and db.execute("SELECT id, run_id FROM execution").fetchone() != (
                state["execution_id"], state["run_id"]):
            raise ValueError("Run state and ledger belong to different executions")
        # Legacy ledgers lack per-file digests. Trace and attachment hashes still come from the trials.
        has_records = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='records'").fetchone()
        expected = dict(db.execute("SELECT path, sha256 FROM records")) if has_records else {}
        report = root / "validation-report.json"
        if state["state"] == "accepted" and report.is_file():
            _verify_acceptance(db, json.loads(report.read_bytes()), state,
                               legacy=not has_records and "execution_id" not in state)
        rows = db.execute("SELECT request_id, candidate_id, phase, case_id, trace_digest FROM trials ORDER BY ordinal")
        index = index_artifacts(root, state["run_id"], state["lock_digest"], rows, expected)
        if "execution_id" in state:
            index["execution_id"] = state["execution_id"]
        index["candidates"] = [{"candidate_id": candidate_id, "git_commit": commit, "git_ref": ref, "bundle_digest": sha}
                               for candidate_id, commit, ref, sha in db.execute("SELECT * FROM candidate_commits ORDER BY rowid")]
        return index


def verify_archive(root: Path, lock_digest: str, delivery: dict, run_id: str) -> None:
    """Check the original ledger, the saved index and files before any release writes."""
    state = json.loads((root / "state.json").read_bytes())
    if (state.get("archive_state") != "complete" or state.get("state") != "accepted"
            or state.get("run_id") != run_id or not state.get("execution_id")
            or state.get("lock_digest") != lock_digest or state.get("candidate_id") != delivery["candidate_id"]):
        raise ValueError("Publishing requires an accepted run and completed archive. Check the run and use rsi reindex")
    try:
        saved = json.loads((root / "artifact-index.json").read_bytes())
    except (OSError, ValueError) as exc:
        raise ValueError("Missing or invalid archive index. Run rsi reindex on the finished run") from exc
    current = _build_index(root, state)
    if saved != current or delivery not in current["candidates"]:
        raise ValueError("Archive differs from the verified run. Check original files before running rsi reindex")


def rebuild_index(root: Path) -> dict:
    """Rebuild from a closed or terminal run. Never resume trials or change the verdict."""
    state_path = root / "state.json"
    state = json.loads(state_path.read_bytes())
    if state.get("state") not in _FINAL_STATES:
        raise ValueError("Index rebuilding requires a finished run. If still running, wait for completion. "
                         "After a forced stop, check remote jobs and restart with a new --run-id")
    if not state.get("lock_digest"):
        raise ValueError("Index rebuilding requires a recorded lock digest")
    # A legacy state file has no archive lifecycle. Reindex only its artifacts.
    tracks_archive = "archive_state" in state
    try:
        write_json(root / "artifact-index.json", _build_index(root, state))
    except Exception as exc:
        if not tracks_archive:
            raise
        try:
            write_json(state_path, {**state, "archive_state": "failed", "archive_error": type(exc).__name__})
        except OSError as state_error:
            exc.add_note(f"Could not record archive failure: {type(state_error).__name__}")
        raise
    state.pop("archive_error", None)
    state["archive_state"] = "complete"
    if tracks_archive:
        write_json(state_path, state)
    return state


class Ledger:
    def __init__(self, root: Path, run_id: str, max_trials: int, trace_archive: TraceArchive):
        root.mkdir(parents=True, exist_ok=False, mode=0o700)
        self.root, self.run_id, self.max_trials = root, run_id, max_trials
        self.lock_digest: str | None = None
        self.phase = "preparing"
        self.trace_archive = trace_archive
        self.budget: TrialBudget | None = None
        # Grader callbacks may write distinct files on worker threads. Only the event
        # loop persists their hashes, after all callbacks have drained.
        self._records: dict[str, str] = {}
        self.execution_id = uuid4().hex
        self.db = sqlite3.connect(root / "ledger.sqlite3")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript("""
            CREATE TABLE records(path TEXT PRIMARY KEY, sha256 TEXT NOT NULL);
            CREATE TABLE execution(id TEXT PRIMARY KEY, run_id TEXT NOT NULL);
            CREATE TABLE candidates(id TEXT PRIMARY KEY, record TEXT NOT NULL);
            CREATE TABLE candidate_commits(candidate_id TEXT PRIMARY KEY REFERENCES candidates(id),
                git_commit TEXT NOT NULL, git_ref TEXT NOT NULL, bundle_digest TEXT NOT NULL);
            CREATE TABLE trials (
                request_id TEXT PRIMARY KEY, ordinal INTEGER UNIQUE NOT NULL,
                candidate_id TEXT NOT NULL REFERENCES candidates(id),
                phase TEXT NOT NULL, case_id TEXT NOT NULL, input_digest TEXT NOT NULL,
                state TEXT NOT NULL, trace_digest TEXT, score REAL, error TEXT,
                allocation TEXT NOT NULL, retry_of TEXT UNIQUE REFERENCES trials(request_id)
            );
            CREATE INDEX trial_allocations ON trials(allocation);
            CREATE INDEX validation_scores ON trials(candidate_id, case_id, input_digest, ordinal DESC)
                WHERE phase='val' AND state='graded';
        """)

        with self.db:
            self.db.execute("INSERT INTO execution VALUES (?, ?)", (self.execution_id, run_id))

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.db.close()

    def write_report(self, relative: str, payload: dict) -> None:
        self.write_record(relative, json_bytes(payload))

    def write_record(self, relative: str, data: bytes) -> None:
        write_bytes(self.root / relative, data)
        self._records[relative] = hashlib.sha256(data).hexdigest()

    def candidate_commit(self, candidate_id: str, delivery: dict) -> None:
        row = (candidate_id, delivery["git_commit"], delivery["git_ref"], delivery["bundle_digest"])
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO candidate_commits VALUES (?,?,?,?)", row)
            current = self.db.execute("SELECT * FROM candidate_commits WHERE candidate_id=?", (candidate_id,)).fetchone()
            if current != row:
                raise InfrastructureError("Candidate Git identity changed during the experiment")

    def write_artifact_index(self) -> None:
        if self.lock_digest is not None:
            rebuild_index(self.root)

    def register(self, candidate: Candidate) -> None:
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO candidates VALUES (?,?)", (candidate.id, canonical(candidate.record()).decode()))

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
            self.db.execute("INSERT INTO trials VALUES (?,?,?,?,?,?, 'reserved', NULL, NULL, NULL, ?, ?)",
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

    def grade(self, request_id: str, score: float) -> None:
        with self.db:
            self.db.execute("UPDATE trials SET state='graded', score=? WHERE request_id=?", (score, request_id))
        progress("request=%.12s graded score=%g", request_id, score)

    def validation_results(self, candidate: Candidate, case_id: str, public: dict, limit: int) -> list[dict]:
        # Search-phase scores only. The first graded runs are kept, so an optimizer sees one
        # stable grade per candidate and case however often it asks.
        rows = self.db.execute("""
            SELECT request_id, score, trace_digest FROM trials
            WHERE candidate_id=? AND phase='val' AND case_id=? AND input_digest=? AND state='graded'
            ORDER BY ordinal ASC LIMIT ?
        """, (candidate.id, case_id, digest(public), limit))
        results = []
        for request_id, score, trace_digest in rows:
            feedback = json.loads((self.root / "grades" / request_id / "feedback.json").read_bytes())
            if (feedback["request_id"], feedback["case_id"], feedback["score"], feedback["trace_digest"]) != (
                    request_id, case_id, score, trace_digest):
                raise InfrastructureError("Stored validation feedback does not match the graded trial")
            results.append(feedback)
        return results

    def fail(self, request_id: str, code: str) -> None:
        with self.db:
            self.db.execute("UPDATE trials SET state='failed', error=? WHERE request_id=?", (code, request_id))
        progress("request=%.12s failed error=%s", request_id, code)

    def state(self, status: str, **details) -> None:
        self.phase = status
        progress("state=%s", status)
        if status in _FINAL_STATES:
            with self.db:
                self.db.executemany("INSERT OR REPLACE INTO records VALUES (?, ?)", self._records.items())
        lock = {"lock_digest": self.lock_digest} if self.lock_digest is not None else {}
        write_json(self.root / "state.json", {"run_id": self.run_id, "execution_id": self.execution_id, "state": status,
                                             "archive_state": "pending", **lock, **details})
