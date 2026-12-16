"""Index retained run artifacts without scanning candidate Git storage."""
from __future__ import annotations

import hashlib
import json
import mimetypes
from collections import defaultdict
from pathlib import Path


def index_artifacts(root: Path, run_id: str, lock_digest: str, trials: list[tuple]) -> dict:
    references = defaultdict(list)
    for request_id, candidate_id, phase, case_id, trace_digest in trials:
        link = {"request_id": request_id, "candidate_id": candidate_id, "phase": phase, "case_id": case_id}
        references[f"grades/{request_id}"].append(link)
        if trace_digest is not None:
            path = f"traces/{trace_digest}.json"
            references[path].append(link)
            trace = json.loads((root / path).read_bytes())["trace"]
            for artifact in trace["attachments"]:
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
        rows.append({"artifact_id": path_id, "path": path_id, "kind": kinds.get(area, "run-record"),
                     "producer": "optimizer" if area == "optimizer" else "platform",
                     "media_type": media_type or mimetypes.guess_type(path.name)[0] or "application/octet-stream",
                     "sha256": sha, "size_bytes": path.stat().st_size, "references": links})
    return {"schema": "rsi.run-artifacts.v1", "run_id": run_id, "lock_digest": lock_digest, "artifacts": rows}
