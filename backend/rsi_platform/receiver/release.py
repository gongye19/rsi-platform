"""Validate and materialize a published release on the business host."""
from __future__ import annotations

import fcntl
import json
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from rsi_platform.infrastructure.files import write_json
from rsi_platform.integrations.harnesses.repository import HarnessRepository
from rsi_platform.integrations.harnesses.native_files import relative_path
from rsi_platform.integrations.harnesses.git_manifest import (
    OBJECT_ID,
    GitSnapshot,
    segment,
    validate_execution_ref,
    validate_manifest,
)
from rsi_platform.protocols.model import ActivationRejected, Candidate


@dataclass(frozen=True)
class StartupRelease:
    repository: str
    version: str

    @classmethod
    def from_environment(cls, environment: Mapping[str, str]) -> StartupRelease | None:
        repository = environment.get("BUSINESS_RSI_REPOSITORY")
        version = environment.get("BUSINESS_RSI_HARNESS_VERSION")
        if repository is None and version is None:
            return None
        if not repository or not version:
            raise ValueError("Set both BUSINESS_RSI_REPOSITORY and BUSINESS_RSI_HARNESS_VERSION")
        return cls(repository, segment(version, "release version"))


def _cached_files(version: Path, names) -> dict[str, str]:
    """A runtime may discover any file in this tree, including unlisted agents."""
    root = version / "files"
    expected = {relative_path(name) for name in names}
    pending = [root]
    files = {}
    while pending:
        directory = pending.pop()
        if directory.is_symlink() or not directory.is_dir():
            raise ActivationRejected("Invalid release cache directory")
        for path in directory.iterdir():
            name = path.relative_to(root).as_posix()
            if path.is_symlink():
                raise ActivationRejected("Symlink in release cache")
            if path.is_dir() and any(item.startswith(name + "/") for item in expected):
                pending.append(path)
            elif name in expected and path.is_file():
                files[name] = path.read_bytes().decode("utf-8")
            else:
                raise ActivationRejected("Unexpected entry in release cache")
    if files.keys() != expected:
        raise ActivationRejected("Missing file in release cache")
    return files


class ReleaseCache:
    def __init__(self, state: Path, business_id: str, harness_id: str, runtime: dict,
                 validate_candidate: Callable[[Candidate], None]):
        self.state = state.resolve()
        self.business_id = segment(business_id, "business ID")
        self.harness_id = segment(harness_id, "harness ID")
        self.runtime = runtime
        self.validate_candidate = validate_candidate

    def active(self) -> dict:
        return json.loads((self.state / "active.json").read_bytes())

    def load(self, reference: dict) -> tuple[Path, Candidate]:
        commit = reference["git_commit"]
        if not isinstance(commit, str) or not OBJECT_ID.fullmatch(commit):
            raise ValueError("Invalid local release commit")
        version = self.state / "versions" / commit
        manifest_path = version / "harness.json"
        if (version.parent.is_symlink() or version.is_symlink() or manifest_path.is_symlink()
                or not manifest_path.is_file()):
            raise ActivationRejected("Invalid release cache manifest")
        manifest = json.loads(manifest_path.read_bytes())
        files = _cached_files(version, manifest["files"])
        validate_manifest(manifest, files, self.business_id, self.harness_id)
        snapshot = GitSnapshot(commit, manifest, files)
        validate_execution_ref(snapshot, reference["git_ref"])
        candidate = self._accepted(snapshot)
        if snapshot.delivery(reference["git_ref"]).reference(candidate.id) != reference:
            raise ActivationRejected("Local harness does not match its activated release")
        return version / "files", candidate

    def sync(self, remote: str, version: str | None = None) -> dict:
        repository = HarnessRepository(remote, self.business_id, self.harness_id, self.runtime["artifact_digest"])
        versions = self.state / "versions"
        if versions.is_symlink():
            raise ActivationRejected("Invalid release cache root")
        versions.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (self.state / "sync.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            ref = repository.release_branch if version is None else repository.published_ref(self.state, version)
            snapshot = repository.load_reference(ref)
            candidate = self._accepted(snapshot)
            reference = snapshot.delivery(ref).reference(candidate.id)
            with tempfile.TemporaryDirectory(prefix="sync-", dir=self.state) as directory:
                staging = Path(directory)
                local = versions / snapshot.commit
                if not self._matches(local, snapshot):
                    pending = staging / "version"
                    for name, content in snapshot.files.items():
                        path = pending / "files" / relative_path(name)
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_bytes(content.encode())
                    write_json(pending / "harness.json", snapshot.manifest)
                    # Validate the replacement before moving a damaged directory aside.
                    if not self._matches(pending, snapshot):
                        raise ActivationRejected("Could not materialize the released files")
                    previous = staging / "previous"
                    if local.exists() or local.is_symlink():
                        local.rename(previous)
                    try:
                        pending.rename(local)
                    except OSError:
                        if previous.exists() or previous.is_symlink():
                            previous.rename(local)
                        raise
                self.load(reference)
                write_json(self.state / "active.json", reference)
            return reference

    @staticmethod
    def _matches(directory: Path, snapshot: GitSnapshot) -> bool:
        manifest = directory / "harness.json"
        try:
            return (not directory.is_symlink() and not manifest.is_symlink() and manifest.is_file()
                    and json.loads(manifest.read_bytes()) == snapshot.manifest
                    and _cached_files(directory, snapshot.files) == snapshot.files)
        except (ActivationRejected, OSError, ValueError):
            return False

    def _accepted(self, snapshot: GitSnapshot) -> Candidate:
        manifest = snapshot.manifest
        origin = manifest["origin"]
        if (manifest["runtime"] != self.runtime or manifest["business_id"] != self.business_id
                or manifest["harness_id"] != self.harness_id or origin["stage"] != "released"
                or origin.get("acceptance", {}).get("state") != "accepted"):
            raise ActivationRejected("Expected an accepted release for this business and runtime")
        candidate = snapshot.candidate()
        self.validate_candidate(candidate)
        return candidate
