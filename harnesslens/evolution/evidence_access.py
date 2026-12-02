"""Read-only TRAIN evidence manifests with lossless, bounded message pages."""
from __future__ import annotations

import json
import hashlib
from pathlib import Path
from harnesslens.core.artifacts import read_json, write_json, content_digest

PAGE_CHARS = 12000


def task_manifest_path(directory, task_id):
    """Keep the full task namespace, without interpreting it as a host path."""
    if not isinstance(task_id, str) or not task_id:
        raise ValueError("evidence requires a nonempty task identity")
    return Path(directory) / content_digest({"task_id": task_id}) / "manifest.json"


def _write_frozen(path, value):
    if Path(path).exists():
        if read_json(path) != value:
            raise ValueError("frozen evidence content or identity changed")
        return Path(path)
    return write_json(path, value)


def paged_bundle(source, *, destination, messages_by_ref):
    bundle = read_json(source)
    refs = [trial["evidence_id"] for trial in bundle.get("trials", [])]
    if len(refs) != len(set(refs)) or set(refs) != set(messages_by_ref):
        raise ValueError("message pages must match distinct source trial identities")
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
                _write_frozen(path, {"evidence_ref": ref, "sequence": sequence,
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
    return _write_frozen(destination, manifest)


def admission_evidence(run_root, index):
    """Every frozen TRAIN task is addressable, including independent controls."""
    run_root = Path(run_root)
    source_paths = index.get("task_bundle_paths", [])
    # Small synthetic/legacy runs can lack retained bundles; do not invent any evidence.
    paths = []
    seen_tasks = set()
    seen_refs = set()
    for source in source_paths:
        bundle = read_json(source)
        task_id = bundle["task_id"]
        if task_id in seen_tasks:
            raise ValueError("duplicate task identity in admission evidence")
        seen_tasks.add(task_id)
        by_ref = {}
        for trial in bundle.get("trials", []):
            # The original packet's tool interactions are already agent-visible; include them
            # as pages without ever opening a dataset reference or host grader.
            ref = trial["evidence_id"]
            if ref in seen_refs:
                raise ValueError("duplicate trial identity in admission evidence")
            seen_refs.add(ref)
            if index.get("evidence_by_task") is not None and ref not in index["evidence_by_task"].get(task_id, []):
                raise ValueError("admission evidence differs from its frozen TRAIN trial identity")
            trajectory = (index.get("trajectory_paths_by_evidence") or {}).get(ref)
            if trajectory:
                raw = read_json(trajectory)
                if raw.get("task_id") != bundle["task_id"] or raw.get("scope") != "TRAIN":
                    raise ValueError("admission evidence must match its frozen TRAIN task")
                by_ref[ref] = raw.get("messages", [])
            else:
                by_ref[ref] = [{"role": "evidence", "content": trial,
                               "limitation": "Legacy compact evidence only; unabridged messages unavailable"}]
        destination = task_manifest_path(run_root / "experience" / "admission_inputs", task_id)
        paths.append(str(paged_bundle(source, destination=destination, messages_by_ref=by_ref).resolve()))
    return paths
