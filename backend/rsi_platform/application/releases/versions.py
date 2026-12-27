"""A Git baseline and immutable native candidate directories."""
from __future__ import annotations

import json
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from rsi_platform.infrastructure.files import write_bytes, write_json
from rsi_platform.integrations.harnesses.checkout import MANIFEST_PATH, checkout_paths_for, read_checkout
from rsi_platform.integrations.harnesses.git_manifest import (
    FULL_FORMAT, UPLOAD_FORMAT, GitSnapshot, unpack_candidate, validate_manifest,
)
from rsi_platform.integrations.harnesses.repository import HarnessRepository
from rsi_platform.protocols.model import Candidate, digest


def write_directory(folder: Path, header: dict, files: dict[str, str]) -> None:
    folder.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder.parent) as temp:
        tree = Path(temp) / "tree"
        for key, relative in checkout_paths_for(files, header["runtime"]).items():
            write_bytes(tree / relative, files[key].encode())
        write_json(tree / MANIFEST_PATH, header)
        tree.rename(folder)


def read_directory(folder: Path) -> tuple[dict, dict]:
    path = folder / MANIFEST_PATH
    if folder.is_symlink() or path.is_symlink() or not path.is_file() or (folder / ".git").exists():
        raise ValueError("Expected a standalone harness directory with harness.json")
    header = json.loads(path.read_bytes())
    files = read_checkout(folder, header["runtime"])
    validate_manifest(header, files, header["business_id"], header["harness_id"])
    unpack_candidate(header, files)
    return header, files


def read_candidate(folder: Path) -> Candidate:
    header, files = read_directory(folder)
    candidate = unpack_candidate(header, files)
    if folder.name != candidate.id:
        raise ValueError("Candidate directory does not match its content")
    return candidate


@dataclass(frozen=True)
class GitHarness:
    repository: HarnessRepository
    baseline: GitSnapshot
    baseline_ref: str
    provenance: dict = field(default_factory=dict)

    @property
    def identity(self) -> dict:
        identity = {"business_id": self.repository.business_id, "harness_id": self.repository.harness_id,
                    "baseline_commit": self.baseline.commit, "baseline_manifest_digest": digest(self.baseline.manifest)}
        if self.baseline.compact_baseline:
            identity["artifact_digest"] = self.baseline.manifest["runtime"]["artifact_digest"]
        return identity

    def manifest(self, candidate: Candidate) -> dict:
        files = candidate.native["files"]
        index = [entry for entry in self.baseline.manifest["resources"] if entry["path"] in files]
        index.extend({field: item[field] for field in ("component", "path", "selector")}
                     for item in candidate.native["selection"] if item["create"] and item["path"] in files)
        record = candidate.record()
        record["native"] = {key: value for key, value in candidate.native.items() if key != "files"}
        return {**self.baseline.manifest, "format": FULL_FORMAT, "files": sorted(files), "resources": index,
                "candidate": record, "origin": {"stage": "experiment", "baseline_commit": self.baseline.commit,
                                               "baseline_ref": self.baseline_ref, **self.provenance}}

    def save(self, root: Path, candidate: Candidate, *, baseline: bool = False) -> None:
        folder = root / "candidates" / candidate.id
        if folder.exists():
            if read_candidate(folder) != candidate:
                raise ValueError("Refusing to overwrite a different candidate")
            return
        header = self.manifest(candidate)
        if baseline:
            # Preserve the original Git metadata once, without duplicating the native files.
            header["origin"]["source_manifest"] = self.baseline.manifest
        write_directory(folder, header, candidate.native["files"])

    def execution_upload(self, candidate: Candidate) -> dict:
        files, base = candidate.native["files"], self.baseline.files
        delta = {path: base.get(path) for path in sorted(base.keys() | files.keys())
                 if base.get(path) != files.get(path)}
        return {"format": UPLOAD_FORMAT, "manifest": self.manifest(candidate), "files": files,
                "baseline_delta": delta}
