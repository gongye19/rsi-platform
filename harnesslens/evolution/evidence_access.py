"""Read-only TRAIN evidence manifests with lossless, bounded message pages."""
from __future__ import annotations

import json
import hashlib
from pathlib import Path
from harnesslens.core.artifacts import read_json, write_json, content_digest

PAGE_CHARS = 12000


def paged_bundle(source, *, destination, messages_by_ref):
    bundle = read_json(source)
    trials = []
    for trial in bundle.get("trials", []):
        # Keep the actual scored agent output, score and execution facts in the index.
        trials.append({k: v for k, v in trial.items() if k not in {
            "tool_interactions", "assistant_observations", "user_messages", "unabridged_messages"}})
    pages = []
    for ref, messages in messages_by_ref.items():
        for sequence, message in enumerate(messages):
            text = json.dumps(message, ensure_ascii=False, sort_keys=True)
            fragments = [text[i:i + PAGE_CHARS] for i in range(0, len(text), PAGE_CHARS)]
            for part, fragment in enumerate(fragments):
                page_id = f"{content_digest(ref)[:12]}-m{sequence:04d}-p{part:03d}"
                path = Path(destination).parent / "pages" / (page_id + ".json")
                write_json(path, {"evidence_ref": ref, "sequence": sequence,
                                 "part": part, "parts": len(fragments),
                                 "message_json_fragments": [fragment[i:i+800] for i in range(0, len(fragment), 800)]})
                pages.append({"page_id": page_id, "evidence_ref": ref, "sequence": sequence,
                              "part": part, "parts": len(fragments), "role": message.get("role"),
                              "path": str(path.resolve()),
                              "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    manifest = {"task_id": bundle["task_id"], "query": bundle.get("query", ""),
                "trials": trials, "message_pages": pages,
                "evidence_access": "Index is not the full trajectory. Read pages around the decision/tool results you need; reconstruct multi-part messages in part order. State missing/unread required evidence rather than infer it. Only agent-visible messages are paged, never host reference answers."}
    # Small evidence retains full messages as before, large evidence uses the page index.
    if len(json.dumps(messages_by_ref, ensure_ascii=False).encode()) <= 24000:
        manifest["unabridged_messages"] = messages_by_ref
    return write_json(destination, manifest)


def admission_evidence(run_root, index):
    """Every frozen TRAIN task is addressable, including independent controls."""
    run_root = Path(run_root)
    source_paths = index.get("task_bundle_paths", [])
    # Small synthetic/legacy runs can lack retained bundles; do not invent any evidence.
    paths = []
    for source in source_paths:
        bundle = read_json(source)
        by_ref = {}
        for trial in bundle.get("trials", []):
            # The original packet's tool interactions are already agent-visible; include them
            # as pages without ever opening a dataset reference or host grader.
            ref = trial["evidence_id"]
            trajectory = (index.get("trajectory_paths_by_evidence") or {}).get(ref)
            if trajectory:
                raw = read_json(trajectory)
                if raw.get("task_id") != bundle["task_id"] or raw.get("scope") != "TRAIN":
                    raise ValueError("admission evidence must match its frozen TRAIN task")
                by_ref[ref] = raw.get("messages", [])
            else:
                by_ref[ref] = [{"role": "evidence", "content": trial,
                               "limitation": "Legacy compact evidence only; unabridged messages unavailable"}]
        destination = run_root / "experience" / "admission_inputs" / Path(source).name
        paths.append(str(paged_bundle(source, destination=destination, messages_by_ref=by_ref).resolve()))
    return paths
