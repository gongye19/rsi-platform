"""Verify accepted bundles and export native files for Git checkout."""
from __future__ import annotations

from pathlib import Path

from rsi_platform.application.releases.bundles import accepted_candidate
from rsi_platform.infrastructure.files import write_bytes, write_json
from rsi_platform.integrations.harnesses.bundle import runtime_lock
from rsi_platform.integrations.harnesses.native_files import check_distinct_paths, checked_files, relative_path
from rsi_platform.protocols.model import digest
from rsi_platform.protocols.validation import HEX


def export_git(bundle: dict, destination: Path) -> dict:
    """Materialize a reviewed bundle and raw loader inputs for a caller-owned Git checkout."""
    candidate = accepted_candidate(bundle)
    recorded = candidate.native["runtime_lock"]
    if recorded != runtime_lock(candidate.binding, recorded["artifact_digest"]):
        raise ValueError("Native bundle has the wrong runtime lock")
    family = candidate.binding.family
    files = {f"{family}/{path}": content.encode() for path, content in checked_files(candidate.native["files"]).items()}
    removed = {f"{family}/{relative_path(path)}": sha for path, sha in candidate.native["removed"].items()}
    check_distinct_paths([*files, *removed])
    if any(not HEX.fullmatch(sha) for sha in removed.values()):
        raise ValueError("Invalid native removal list")
    destination = destination.resolve()
    for relative in (*files, *removed, "harness-bundle.json"):
        path = destination / relative
        if any(node.is_symlink() for node in (path, *[p for p in path.parents if p.is_relative_to(destination)])):
            raise ValueError(f"Git export path must not traverse a symlink: {relative}")
    for relative, sha in removed.items():
        path = destination / relative
        if path.exists() and (not path.is_file() or digest(path.read_bytes().decode()) != sha):
            raise ValueError(f"Refusing to remove a file that differs from the native baseline: {relative}")
    for relative, data in files.items():
        write_bytes(destination / relative, data)
    for relative in removed:
        (destination / relative).unlink(missing_ok=True)
    write_json(destination / "harness-bundle.json", bundle)
    return {"state": "git_files_exported", "candidate_id": candidate.id, "bundle_digest": bundle["bundle_digest"],
            "output": str(destination), "files": ["harness-bundle.json", *files], "removed": list(removed)}
