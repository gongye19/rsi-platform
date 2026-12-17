"""Build and verify artifact indexes from finished runs and their read-only ledgers."""
from __future__ import annotations

import hashlib
import json
import mimetypes
import re
import sqlite3
from collections import defaultdict
from collections.abc import Iterable
from contextlib import closing
from pathlib import Path

from rsi_platform.infrastructure.files import write_json

FINAL_STATES = {"accepted", "no_upgrade", "proposed", "no_change", "reloaded", "failed"}


def index_artifacts(root: Path, run_id: str, lock_digest: str, trials: Iterable[tuple],
                    expected: dict[str, str]) -> dict:
    references = defaultdict(list)
    for request_id, candidate_id, phase, case_id, trace_digest in trials:
        link = {"request_id": request_id, "candidate_id": candidate_id, "phase": phase, "case_id": case_id}
        references[f"grades/{request_id}"].append(link)
        if trace_digest is not None:
            if not re.fullmatch("[0-9a-f]{64}", trace_digest):
                raise ValueError("Invalid ledger trace digest")
            path = f"traces/{trace_digest}.json"
            expected[path] = trace_digest
            references[path].append(link)
            payload = (root / path).read_bytes()
            if hashlib.sha256(payload).hexdigest() != trace_digest:
                raise ValueError(f"Archived trace digest mismatch: {path}")
            trace = json.loads(payload)["trace"]
            for artifact in trace["attachments"]:
                expected[f"artifacts/{artifact['sha256']}"] = artifact["sha256"]
                references[f"artifacts/{artifact['sha256']}"].append({**link, "artifact_id": artifact["artifact_id"],
                                                                    "media_type": artifact["media_type"]})

    rows = []
    files = (*root.glob("*.json"), *root.glob("*.toml"), *(root / "traces").glob("*.json"),
             *(root / "evidence").glob("*.json"), *(root / "grades").rglob("*.json"), *(root / "artifacts").glob("*"), *(root / "optimizer").rglob("*"))
    kinds = {"traces": "business-trace", "grades": "assessment", "artifacts": "business-attachment",
             "optimizer": "optimizer-artifact", "evidence": "optimizer-input"}
    for path in sorted(set(files)):
        path_id = path.relative_to(root).as_posix()
        if path_id in {"state.json", "artifact-index.json"} or not path.is_file() or path.is_symlink():
            continue
        area = path_id.split("/")[0]
        parent = path.parent.relative_to(root).as_posix()
        links = references.get(path_id) or references.get(parent, [])
        media_type = links[0].get("media_type") if links else None
        with path.open("rb") as stream:
            sha = hashlib.file_digest(stream, "sha256").hexdigest()
        if path_id in expected and sha != expected.pop(path_id):
            raise ValueError(f"Archived file digest mismatch: {path_id}")
        rows.append({"artifact_id": path_id, "path": path_id, "kind": kinds.get(area, "run-record"),
                     "producer": "optimizer" if area == "optimizer" else "platform",
                     "media_type": media_type or mimetypes.guess_type(path.name)[0] or "application/octet-stream",
                     "sha256": sha, "size_bytes": path.stat().st_size, "references": links})
    if expected:
        raise ValueError(f"Missing required archive file: {min(expected)}")
    return {"schema": "rsi.run-artifacts.v1", "run_id": run_id, "lock_digest": lock_digest, "artifacts": rows}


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
    if state.get("state") not in FINAL_STATES:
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
