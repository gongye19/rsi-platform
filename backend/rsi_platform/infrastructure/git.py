"""Read and write native Harness trees via a scoped Git repository."""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from rsi_platform.integrations.harnesses.activation import restore_business_candidate
from rsi_platform.integrations.harnesses.bundle import NativeBundle
from rsi_platform.integrations.harnesses.paths import check_distinct_paths, relative_path
from rsi_platform.integrations.harnesses.git_manifest import (
    FORMAT,
    LEGACY_FORMAT,
    OBJECT_ID,
    GitDelivery,
    GitSnapshot,
    segment,
    source_ref,
    validate_execution_ref,
    validate_manifest,
)
from rsi_platform.protocols.model import (
    ActivationRejected,
    Candidate,
    InfrastructureError,
    canonical,
)


def _git(root: Path, *args: str, data: bytes | None = None) -> bytes:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR"):
        env.pop(key, None)
    try:
        output = subprocess.run(["git", "-C", str(root), "-c", "core.hooksPath=/dev/null", "-c", "protocol.ext.allow=never",
                                 *args], input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
                                timeout=60, env=env)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise InfrastructureError(f"Git {args[0]} failed for the configured harness repository") from exc
    return output.stdout


@dataclass(frozen=True)
class HarnessRepository:
    repository: str
    business_id: str
    harness_id: str

    def __post_init__(self) -> None:
        segment(self.business_id, "business ID")
        segment(self.harness_id, "harness ID")
        remote = self.repository
        if not isinstance(remote, str) or not remote or any(char in remote for char in "\r\n\0"):
            raise ValueError("Git harness repository is required")
        parsed = urlsplit(remote)
        if parsed.scheme in {"https", "http", "ssh", "file"} and (parsed.netloc or parsed.scheme == "file"):
            if parsed.password is not None or parsed.query or parsed.fragment or (parsed.scheme in {"https", "http"} and parsed.username):
                raise ValueError("Configure Git credentials outside the harness repository URL")
        elif remote.startswith("/") or re.fullmatch(r"[\w.-]+@[\w.-]+:[\w./-]+", remote):
            return
        else:
            raise ValueError("Use a Git URL or absolute local bare repository path")

    @property
    def scope(self) -> str:
        return f"businesses/{self.business_id}/{self.harness_id}"

    @property
    def experiment_prefix(self) -> str:
        return f"refs/heads/experiments/{self.business_id}/{self.harness_id}/"

    def experiment_ref(self, run_id: str) -> str:
        return f"{self.experiment_prefix}runs/{segment(run_id, 'run ID')}"

    def legacy_experiment_ref(self, algorithm: str, run_id: str, candidate_id: str) -> str:
        return f"{self.experiment_prefix}{segment(algorithm, 'algorithm')}/{segment(run_id, 'run ID')}/{candidate_id}"

    @property
    def release_branch(self) -> str:
        return f"refs/heads/releases/{self.business_id}/{self.harness_id}"

    def release_ref(self, version: str) -> str:
        return f"refs/tags/harness/{self.business_id}/{self.harness_id}/{segment(version, 'release version')}"

    def baseline_ref(self, commit: str) -> str:
        if not OBJECT_ID.fullmatch(commit):
            raise ValueError("Expected an exact Git baseline commit")
        return f"refs/tags/harness-baselines/{self.business_id}/{self.harness_id}/{commit}"

    def seed_local(self, root: Path, source_ref: str, baseline: GitSnapshot) -> HarnessRepository:
        root.mkdir(mode=0o700)
        object_format = "sha256" if len(baseline.commit) == 64 else "sha1"
        _git(root, "init", "--quiet", "--bare", f"--object-format={object_format}")
        commit = self.fetch_baseline(root, source_ref, expected=baseline.commit)
        if self.read(root, commit) != baseline:
            raise ActivationRejected("The local experiment baseline differs from the frozen Harness")
        _git(root, "update-ref", self.baseline_ref(commit), commit)
        return HarnessRepository(str(root.resolve()), self.business_id, self.harness_id)

    def is_ancestor(self, root: Path, commit: str, descendant: str) -> bool:
        try:
            _git(root, "merge-base", "--is-ancestor", commit, descendant)
        except InfrastructureError as exc:
            if isinstance(exc.__cause__, subprocess.CalledProcessError) and exc.__cause__.returncode == 1:
                return False
            raise
        return True

    def tip(self, root: Path, ref: str) -> str | None:
        source_ref(ref)
        output = _git(root, "ls-remote", "--refs", "--", self.repository, ref).decode().strip()
        if not output:
            return None
        commit, received = output.split("\t", 1)
        if received != ref or not OBJECT_ID.fullmatch(commit):
            raise InfrastructureError("Git server returned an unexpected ref")
        return commit

    def current(self, root: Path, ref: str) -> GitSnapshot | None:
        return self.read(root, self.fetch(root, ref)) if self.tip(root, ref) is not None else None

    def fetch(self, root: Path, ref: str, *, expected: str | None = None) -> str:
        ref = source_ref(ref)
        if not (root / ".git").exists() and not (root / "HEAD").is_file():
            options = ("--object-format=sha256",) if len(expected or ref) == 64 and OBJECT_ID.fullmatch(expected or ref) else ()
            _git(root, "init", "--quiet", *options)
        _git(root, "fetch", "--quiet", "--no-tags", "--", self.repository, ref)
        commit = _git(root, "rev-parse", "--verify", "FETCH_HEAD^{commit}").decode().strip()
        pinned = expected or (ref if OBJECT_ID.fullmatch(ref) else None)
        if pinned is not None and (not isinstance(pinned, str) or not OBJECT_ID.fullmatch(pinned) or pinned != commit):
            raise ActivationRejected("Git ref does not resolve to the requested exact commit")
        return commit

    def _read_blob(self, root: Path, object_id: str, limit: int) -> bytes:
        size = int(_git(root, "cat-file", "-s", object_id))
        if size > limit:
            raise ValueError("Git harness file exceeds its size limit")
        return _git(root, "cat-file", "blob", object_id)

    def fetch_baseline(self, root: Path, ref: str, *, expected: str | None = None) -> str:
        if ref.startswith("refs/heads/") and expected is not None:
            if not isinstance(expected, str) or not OBJECT_ID.fullmatch(expected):
                raise ValueError("Git baseline_commit must be a full commit ID")
            current = self.fetch(root, ref)
            if current != expected:
                try:
                    _git(root, "merge-base", "--is-ancestor", expected, current)
                except InfrastructureError as exc:
                    raise ActivationRejected("Pinned baseline commit is not in the configured branch history") from exc
            return expected
        return self.fetch(root, ref, expected=expected)

    def fetch_execution(self, root: Path, ref: str, *, expected: str | None = None) -> str:
        if not (ref.startswith(f"{self.experiment_prefix}runs/") or ref == self.release_branch):
            return self.fetch(root, ref, expected=expected)
        tip = self.fetch(root, ref)
        if expected is None or expected == tip:
            return tip
        if not isinstance(expected, str) or not OBJECT_ID.fullmatch(expected):
            raise ValueError("Expected a full Git commit for execution")
        try:
            _git(root, "merge-base", "--is-ancestor", expected, tip)
        except InfrastructureError as exc:
            raise ActivationRejected("Requested exact commit is not in the Git branch history") from exc
        return expected

    def candidate_commits(self, root: Path, baseline: str, tip: str, candidate_id: str) -> tuple[str, ...]:
        matches = _git(root, "log", "--first-parent", "--format=%H", "--fixed-strings",
                       "--grep", f"RSI-Candidate: {candidate_id}", f"{baseline}..{tip}")
        return tuple(matches.decode().splitlines())

    def read(self, root: Path, commit: str) -> GitSnapshot:
        if not OBJECT_ID.fullmatch(commit):
            raise ValueError("Expected an exact Git commit")
        tree = {}
        for row in _git(root, "ls-tree", "-rz", commit, "--", self.scope + "/").split(b"\0"):
            if row:
                header, path = row.decode().split("\t", 1)
                mode, kind, object_id = header.split()
                tree[path.removeprefix(self.scope + "/")] = (mode, kind, object_id)
        if "harness.json" not in tree or tree["harness.json"][:2] != ("100644", "blob"):
            raise ValueError(f"Missing regular Git harness manifest in {self.scope}")
        manifest = json.loads(self._read_blob(root, tree["harness.json"][2], 1_048_576))
        paths = manifest.get("files") if isinstance(manifest, dict) else None
        if not isinstance(paths, list) or not 1 <= len(paths) <= 128:
            raise ValueError("Git harness manifest requires 1–128 native files")
        check_distinct_paths(paths)
        expected_files = {f"files/{path}" for path in paths}
        actual_files = {path for path in tree if path == "files" or path.startswith("files/")}
        if expected_files != actual_files:
            raise ValueError("Git native tree differs from the explicit manifest file index")
        files = {}
        for path in paths:
            mode, kind, object_id = tree[f"files/{path}"]
            if mode != "100644" or kind != "blob":
                raise ValueError(f"Git native file must be regular UTF-8 text: {path}")
            files[path] = self._read_blob(root, object_id, 65_536).decode()
        validate_manifest(manifest, files, self.business_id, self.harness_id)
        return GitSnapshot(commit, manifest, files)

    def load(self, ref: str, *, expected: str | None = None, baseline: bool = False) -> GitSnapshot:
        with tempfile.TemporaryDirectory(prefix="rsi-git-read-") as directory:
            root = Path(directory)
            fetch = self.fetch_baseline if baseline else self.fetch
            return self.read(root, fetch(root, ref, expected=expected))

    def load_reference(self, ref: str, *, expected: str | None = None) -> GitSnapshot:
        with tempfile.TemporaryDirectory(prefix="rsi-git-reference-") as directory:
            root = Path(directory)
            snapshot = self.read(root, self.fetch_execution(root, ref, expected=expected))
            validate_execution_ref(snapshot, ref)
            return snapshot

    def load_execution(self, reference: dict, facts: dict, stage: str) -> tuple[Candidate, NativeBundle, GitDelivery]:
        ref = source_ref(reference["git_ref"])
        if not (ref == self.release_branch or ref.startswith((self.experiment_prefix,
                                                              f"refs/tags/harness/{self.business_id}/{self.harness_id}/"))):
            raise ActivationRejected("Git ref is outside the configured business and harness")
        with tempfile.TemporaryDirectory(prefix="rsi-git-business-") as directory:
            root = Path(directory)
            commit = self.fetch_execution(root, ref, expected=reference["git_commit"])
            snapshot = self.read(root, commit)
            validate_execution_ref(snapshot, ref)
            delivery = snapshot.delivery(ref)
            candidate = snapshot.candidate()
            if delivery.reference(candidate.id) != reference:
                raise ActivationRejected("Git manifest differs from the requested candidate reference")
            base = self.execution_base(root, snapshot, candidate)
            if snapshot.manifest["runtime"] != base.manifest["runtime"]:
                raise ActivationRejected("Git candidate changed the native runtime identity")
            verified, adapter = restore_business_candidate(candidate.record(), facts, base.files, stage)
            return verified, adapter, delivery

    def execution_base(self, root: Path, snapshot: GitSnapshot, candidate: Candidate) -> GitSnapshot:
        origin = snapshot.manifest["origin"]
        baseline = origin["baseline_commit"]
        parent = _git(root, "rev-parse", "--verify", snapshot.commit + "^1").decode().strip()
        if snapshot.manifest["format"] == LEGACY_FORMAT:
            expected = baseline if origin["stage"] == "experiment" else origin["candidate_commit"]
            if parent != expected:
                raise ActivationRejected("Legacy Git harness commit has unexpected lineage")
            if origin["stage"] == "released":
                staged = self.read(root, parent)
                if (staged.candidate() != candidate or staged.manifest["origin"]["stage"] != "experiment"
                        or staged.manifest["origin"]["baseline_commit"] != baseline
                        or origin["acceptance"]["state"] != "accepted"):
                    raise ActivationRejected("Git release did not preserve its accepted experiment candidate")
        elif origin["stage"] == "experiment" and parent != baseline:
            predecessor = self.read(root, parent)
            if (predecessor.manifest["format"] != FORMAT or predecessor.manifest["origin"] != origin
                    or predecessor.candidate().base_digest != candidate.base_digest):
                raise ActivationRejected("Experiment commit changed the run or its frozen baseline")
        elif origin["stage"] == "released":
            predecessor = self.read(root, parent)
            if (predecessor.manifest["origin"]["stage"] not in {"baseline", "released"}
                    or origin["acceptance"]["state"] != "accepted"):
                raise ActivationRejected("Released candidate does not belong to the release history")
            try:
                _git(root, "cat-file", "-e", baseline + "^{commit}")
            except InfrastructureError:
                self.fetch_baseline(root, origin["baseline_ref"], expected=baseline)
        return self.read(root, baseline)

    def create_commit(self, root: Path, parent: GitSnapshot, manifest: dict, files: dict) -> str:
        validate_manifest(manifest, files, self.business_id, self.harness_id)
        _git(root, "read-tree", parent.commit)
        for path in sorted(parent.files.keys() - files.keys()):
            _git(root, "update-index", "--force-remove", "--", f"{self.scope}/files/{path}")
        content = {f"files/{path}": text.encode() for path, text in files.items() if parent.files.get(path) != text}
        content["harness.json"] = canonical(manifest) + b"\n"
        for path, body in sorted(content.items()):
            object_id = _git(root, "hash-object", "-w", "--stdin", data=body).decode().strip()
            _git(root, "update-index", "--add", "--cacheinfo", f"100644,{object_id},{self.scope}/{path}")
        tree = _git(root, "write-tree").decode().strip()
        title = f"RSI {manifest['origin']['stage']} {self.business_id}/{self.harness_id}"
        trailer = f"RSI-Candidate: {manifest['candidate']['candidate_id']}"
        return _git(root, "-c", "user.name=RSI Platform", "-c", "user.email=rsi-platform@localhost", "commit-tree", tree,
                    "-p", parent.commit, "-m", title, "-m", trailer).decode().strip()

    def push(self, root: Path, commit: str, refs: dict[str, str | None]) -> None:
        self._push(root, {ref: commit for ref in refs}, refs)

    def push_release(self, root: Path, commit: str, refs: dict[str, str | None],
                     baseline_ref: str, baseline_commit: str) -> None:
        targets = dict.fromkeys(refs, commit)
        targets[baseline_ref] = baseline_commit
        self._push(root, targets, refs)

    def _push(self, root: Path, targets: dict[str, str], refs: dict[str, str | None]) -> None:
        options = [f"--force-with-lease={source_ref(ref)}:{previous or ''}" for ref, previous in refs.items()]
        refspecs = [f"{commit}:{ref}" for ref, commit in targets.items()]
        atomic = ["--atomic"] if len(refs) > 1 else []
        _git(root, "push", "--quiet", *atomic, *options, "--", self.repository, *refspecs)


def seed_harness(spec: dict, native: Path, checkout: Path) -> dict:
    if not isinstance(spec, dict) or set(spec) != {"business_id", "harness_id", "runtime", "files", "resources"}:
        raise ValueError("Seed spec requires business_id, harness_id, runtime, files and resources")
    business_id = segment(spec["business_id"], "business ID")
    harness_id = segment(spec["harness_id"], "harness ID")
    if not isinstance(spec["files"], list):
        raise ValueError("Seed spec requires an explicit files array")
    check_distinct_paths(spec["files"])
    files = {}
    native = native.resolve()
    for name in spec["files"]:
        target = native / relative_path(name)
        if any(path.is_symlink() for path in (target, *target.parents) if path.is_relative_to(native)) or not target.is_file():
            raise ValueError(f"Seed input must be a regular file: {name}")
        with target.open("rb") as stream:
            files[name] = stream.read(65_537).decode()
    manifest = {**spec, "format": FORMAT, "origin": {"stage": "baseline"}}
    validate_manifest(manifest, files, business_id, harness_id)
    checkout = checkout.resolve()
    target = checkout / "businesses" / business_id / harness_id
    if any(path.is_symlink() for path in target.parents if path.is_relative_to(checkout)):
        raise ValueError("Git seed must not pass through a symlink")
    target.mkdir(parents=True)
    for name, body in files.items():
        path = target / "files" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body.encode())
    (target / "harness.json").write_bytes(canonical(manifest) + b"\n")
    return {"state": "git_baseline_files_written", "path": str(target), "files": sorted(files)}
