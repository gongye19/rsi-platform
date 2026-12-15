"""Verify accepted bundles and export native files for Git checkout."""
from __future__ import annotations

import re
from pathlib import Path

from rsi_platform.infrastructure.files import write_bytes, write_json
from rsi_platform.integrations.harnesses.bundle import BUNDLE_PROTOCOLS, bundle_lock
from rsi_platform.integrations.harnesses.registry import (
    LOCKED_PROTOCOLS,
    require_locked_binding,
)
from rsi_platform.integrations.harnesses.legacy.runtime import DshTextRow, OpenCodeRules
from rsi_platform.integrations.harnesses.paths import check_distinct_paths, relative_path
from rsi_platform.integrations.harnesses.selectors import checked_files
from rsi_platform.application.releases.bundles import accepted_candidate
from rsi_platform.protocols.model import Candidate, canonical, digest


def export_git(bundle: dict, destination: Path) -> dict:
    """Materialize a reviewed bundle and raw loader inputs for a caller-owned Git checkout."""
    candidate = accepted_candidate(bundle)
    removed = {}
    if candidate.binding.protocol == DshTextRow.protocol:
        files = {"dsh/cordis.patch.yml": canonical([candidate.native["full_row"]]) + b"\n"}
    elif candidate.binding.protocol == OpenCodeRules.protocol:
        # Only the v1 OpenCode demo's approved project slot is exportable here.
        if set(candidate.native) != {"home", "project"} or candidate.native["home"] or set(candidate.native["project"]) != {"AGENTS.md"}:
            raise ValueError("Unsupported OpenCode Git export layout")
        files = {"opencode/project/AGENTS.md": candidate.native["project"]["AGENTS.md"].encode("utf-8")}
    elif candidate.binding.protocol in LOCKED_PROTOCOLS:
        relative = locked_git_path(candidate)
        files = {relative: candidate.native["content"].encode("utf-8")}
    elif candidate.binding.protocol in BUNDLE_PROTOCOLS:
        lock = candidate.native["runtime_lock"]
        if lock != bundle_lock(candidate.binding, lock["artifact_digest"]):
            raise ValueError("Native bundle has the wrong runtime lock")
        family = candidate.binding.family
        files = {f"{family}/{path}": content.encode() for path, content in checked_files(candidate.native["files"]).items()}
        removed = {f"{family}/{relative_path(path)}": sha for path, sha in candidate.native["removed"].items()}
        check_distinct_paths([*files, *removed])
        if any(not re.fullmatch(r"[0-9a-f]{64}", sha) for sha in removed.values()):
            raise ValueError("Invalid native removal list")
    else:
        raise ValueError("No Git export format registered for this component protocol")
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


def locked_git_path(candidate: Candidate) -> str:
    lock = candidate.native["runtime_lock"]
    expected, _ = require_locked_binding(candidate.binding, lock["artifact_digest"])
    if lock != expected or candidate.native["path"] != candidate.binding.slot:
        raise ValueError("Git bundle differs from its locked native slot")
    return f"{candidate.binding.family}/{candidate.binding.slot}"
