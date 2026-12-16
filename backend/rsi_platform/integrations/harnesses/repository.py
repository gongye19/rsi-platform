"""Read and write native Harness checkouts and their Git history."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from rsi_platform.integrations.harnesses.activation import restore_business_candidate
from rsi_platform.integrations.harnesses.bundle import NativeBundle
from rsi_platform.integrations.harnesses.runtimes import specs_for
from rsi_platform.integrations.harnesses.native_files import (
    check_distinct_paths,
    checked_files,
    decode_native_file,
    MAX_FILE_BYTES,
    MAX_FILES,
)
from rsi_platform.integrations.harnesses.git_manifest import (
    COMPACT_FORMAT,
    FULL_FORMAT,
    OBJECT_ID,
    GitDelivery,
    GitSnapshot,
    compact_manifest,
    expand_baseline,
    segment,
    checked_ref,
    validate_compact_manifest,
    validate_execution_ref,
    validate_manifest,
)
from rsi_platform.protocols.model import (
    ActivationRejected,
    Candidate,
    InfrastructureError,
    canonical,
)

MANIFEST_PATH = "harness.json"
RELEASE_RECORD = b"RSI-Release-Manifest: "
MANIFEST_LIMIT = 1_048_576


def _bundle_roots(runtime: dict) -> set[str]:
    """Top-level bundle directories the runtime reads besides the project itself, such as `skills`."""
    if not isinstance(runtime, dict) or not all(isinstance(runtime.get(key), str) for key in ("family", "version")):
        raise ValueError("Git harness runtime requires a family and an exact version")
    roots = {spec.location.split("/", 1)[0] for spec in specs_for(runtime["family"], runtime["version"])}
    return roots - {"project"}


def checkout_paths_for(bundle_paths: Iterable[str], runtime: dict) -> dict[str, str]:
    """Map bundle paths to a checkout whose root is the native project directory.

    `project/AGENTS.md` is stored as `AGENTS.md`; a runtime root such as `skills/x/SKILL.md` keeps its path.
    Paths that `bundle_paths_for` could not map back to themselves are refused.
    """
    roots = _bundle_roots(runtime)
    mapping = {}
    for path in bundle_paths:
        top, _, rest = path.partition("/")
        if top == "project" and rest.split("/", 1)[0] in roots:
            raise ValueError(f"{path} would be stored as {rest}, which the runtime reads as its own {rest.split('/', 1)[0]}/ directory")
        if top != "project" and top not in roots:
            raise ValueError(f"Harness file must be under project/ or one of {', '.join(sorted(roots))}/: {path}")
        mapping[path] = rest if top == "project" else path
    check_distinct_paths([MANIFEST_PATH, *mapping.values()])
    return mapping


def bundle_paths_for(checkout_paths: Iterable[str], runtime: dict) -> dict[str, str]:
    """The inverse of `checkout_paths_for`: bundle path for each file found in a checkout."""
    roots = _bundle_roots(runtime)
    return {path if path.split("/", 1)[0] in roots else f"project/{path}": path for path in sorted(checkout_paths)}


def _git(root: Path, *args: str, data: bytes | None = None) -> bytes:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR"):
        env.pop(key, None)
    try:
        output = subprocess.run(["git", "-C", str(root), "-c", "core.hooksPath=/dev/null", "-c", "protocol.ext.allow=never",
                                 *args], input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
                                timeout=60, env=env)
    except subprocess.TimeoutExpired as exc:
        raise InfrastructureError(f"Git {args[0]} timed out after {exc.timeout:.0f}s for the configured harness repository") from exc
    except subprocess.CalledProcessError as exc:
        lines = (exc.stderr or b"").decode(errors="replace").strip().splitlines()
        detail = f": {lines[-1][:300]}" if lines else ""
        raise InfrastructureError(f"Git {args[0]} failed for the configured harness repository{detail}") from exc
    return output.stdout


@dataclass(frozen=True)
class HarnessRepository:
    repository: str
    business_id: str
    harness_id: str
    artifact_digest: str | None = None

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
        elif not (remote.startswith("/") or re.fullmatch(r"[\w.-]+@[\w.-]+:[\w./-]+", remote)):
            raise ValueError("Use a Git URL or absolute local bare repository path")

    @property
    def experiment_prefix(self) -> str:
        return f"refs/heads/experiments/{self.business_id}/{self.harness_id}/"

    def experiment_ref(self, run_id: str) -> str:
        return f"{self.experiment_prefix}runs/{segment(run_id, 'run ID')}"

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
        artifact = baseline.manifest["runtime"]["artifact_digest"]
        if self.read(root, commit, artifact_digest=artifact) != baseline:
            raise ActivationRejected("The local experiment baseline differs from the frozen Harness")
        _git(root, "update-ref", self.baseline_ref(commit), commit)
        return HarnessRepository(str(root.resolve()), self.business_id, self.harness_id, artifact)

    def is_ancestor(self, root: Path, commit: str, descendant: str) -> bool:
        try:
            _git(root, "merge-base", "--is-ancestor", commit, descendant)
        except InfrastructureError as exc:
            if isinstance(exc.__cause__, subprocess.CalledProcessError) and exc.__cause__.returncode == 1:
                return False
            raise
        return True

    def tip(self, root: Path, ref: str) -> str | None:
        checked_ref(ref)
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
        ref = checked_ref(ref)
        fresh = not (root / ".git").exists() and not (root / "HEAD").is_file()
        if fresh:
            _git(root, "init", "--quiet")
        try:
            _git(root, "fetch", "--quiet", "--no-tags", "--", self.repository, ref)
        except InfrastructureError as exc:
            if not fresh or "mismatched algorithms" not in str(exc):
                raise
            # The remote stores SHA-256 objects. Start over with a repository of the same format.
            shutil.rmtree(root / ".git")
            _git(root, "init", "--quiet", "--object-format=sha256")
            _git(root, "fetch", "--quiet", "--no-tags", "--", self.repository, ref)
        commit = _git(root, "rev-parse", "--verify", "FETCH_HEAD^{commit}").decode().strip()
        pinned = expected or (ref if OBJECT_ID.fullmatch(ref) else None)
        if pinned is not None and (not isinstance(pinned, str) or not OBJECT_ID.fullmatch(pinned) or pinned != commit):
            raise ActivationRejected("Git ref does not resolve to the requested exact commit")
        return commit

    def _read_blob(self, root: Path, object_id: str, limit: int, name: str) -> bytes:
        size = int(_git(root, "cat-file", "-s", object_id))
        if size > limit:
            raise ValueError(f"Git harness file is {size} bytes, above the {limit}-byte limit: {name}")
        return _git(root, "cat-file", "blob", object_id)

    def _fetch_pinned(self, root: Path, branch: str, expected: str, outside: str) -> str:
        """Fetch a branch and return `expected` when it is the branch tip or part of its history."""
        if not isinstance(expected, str) or not OBJECT_ID.fullmatch(expected):
            raise ValueError("Expected a full Git commit ID")
        tip = self.fetch(root, branch)
        if tip != expected:
            try:
                _git(root, "cat-file", "-e", expected + "^{commit}")
            except InfrastructureError:
                raise ActivationRejected(outside) from None
            if not self.is_ancestor(root, expected, tip):
                raise ActivationRejected(outside)
        return expected

    def fetch_baseline(self, root: Path, ref: str, *, expected: str | None = None) -> str:
        if ref.startswith("refs/heads/") and expected is not None:
            return self._fetch_pinned(root, ref, expected, "Pinned baseline commit is not in the configured branch history")
        return self.fetch(root, ref, expected=expected)

    def fetch_execution(self, root: Path, ref: str, *, expected: str | None = None) -> str:
        if expected is not None and (ref.startswith(f"{self.experiment_prefix}runs/") or ref == self.release_branch):
            return self._fetch_pinned(root, ref, expected, "Requested exact commit is not in the Git branch history")
        return self.fetch(root, ref, expected=expected)

    def candidate_commits(self, root: Path, baseline: str, tip: str, candidate_id: str) -> tuple[str, ...]:
        matches = _git(root, "log", "--first-parent", "--format=%H", "--fixed-strings",
                       "--grep", f"RSI-Candidate: {candidate_id}", f"{baseline}..{tip}")
        return tuple(matches.decode().splitlines())

    def read(self, root: Path, commit: str, *, artifact_digest: str | None = None) -> GitSnapshot:
        if not OBJECT_ID.fullmatch(commit):
            raise ValueError("Expected an exact Git commit")
        tree = {}
        for row in _git(root, "ls-tree", "-rz", "--full-tree", commit).split(b"\0"):
            if row:
                header, path = row.decode().split("\t", 1)
                mode, kind, object_id = header.split()
                tree[path] = (mode, kind, object_id)
        flat = any(path == MANIFEST_PATH or path.startswith(f"{MANIFEST_PATH}/") for path in tree)
        if not flat:
            prefix = f"businesses/{self.business_id}/{self.harness_id}/"
            tree = {path.removeprefix(prefix): entry for path, entry in tree.items() if path.startswith(prefix)}
        manifest_entry = tree.get(MANIFEST_PATH)
        if manifest_entry is None or manifest_entry[:2] != ("100644", "blob"):
            raise ValueError(f"Missing regular Git harness manifest for {self.business_id}/{self.harness_id}")
        manifest = json.loads(self._read_blob(root, manifest_entry[2], MANIFEST_LIMIT, MANIFEST_PATH))
        if not (isinstance(manifest, dict) and manifest.get("format") == COMPACT_FORMAT):
            return self._full_snapshot(root, commit, tree, manifest, flat)
        if not flat:
            raise ValueError("Compact Git harness manifest must be at the checkout root")
        validate_compact_manifest(manifest, self.business_id, self.harness_id)
        record = self._release_record(root, commit, manifest)
        if record is not None:
            try:
                released = self._full_snapshot(root, commit, tree, record, flat)
                released.candidate()
                return released
            except (ValueError, ActivationRejected):
                # The files no longer match the release this commit message records: someone edited a
                # published commit and kept its message. Such a commit is a new baseline, not that release.
                pass
        return self._compact_baseline(root, commit, tree, manifest, artifact_digest or self.artifact_digest)

    def _files(self, root: Path, tree: dict, paths: dict[str, str]) -> dict[str, str]:
        """Read `paths` (bundle path to tree path) as regular UTF-8 text files."""
        files = {}
        for path, git_path in paths.items():
            mode, kind, object_id = tree[git_path]
            if mode != "100644" or kind != "blob":
                found = {"120000": "a symbolic link", "100755": "an executable file", "160000": "a submodule"}.get(mode, f"mode {mode}")
                raise ValueError(f"Git native file must be a regular non-executable text file, found {found}: {path}")
            files[path] = decode_native_file(path, self._read_blob(root, object_id, MAX_FILE_BYTES, path))
        return files

    def _full_snapshot(self, root: Path, commit: str, tree: dict, manifest: dict, flat: bool) -> GitSnapshot:
        """A commit whose manifest lists its files: a namespaced baseline, an experiment candidate or a release."""
        paths = manifest.get("files") if isinstance(manifest, dict) else None
        if not isinstance(paths, list) or not 1 <= len(paths) <= MAX_FILES:
            raise ValueError(f"Git harness manifest requires 1–{MAX_FILES} native files")
        check_distinct_paths(paths)
        if flat:
            indexed, present = checkout_paths_for(paths, manifest.get("runtime", {})), tree.keys() - {MANIFEST_PATH}
        else:
            indexed = {path: f"files/{path}" for path in paths}
            present = {path for path in tree if path == "files" or path.startswith("files/")}
        if set(indexed.values()) != present:
            raise ValueError("Git native tree differs from the explicit manifest file index")
        files = self._files(root, tree, indexed)
        validate_manifest(manifest, files, self.business_id, self.harness_id)
        return GitSnapshot(commit, manifest, files)

    def _compact_baseline(self, root: Path, commit: str, tree: dict, header: dict, artifact_digest: str | None) -> GitSnapshot:
        """A commit the business wrote: every file in the checkout belongs to the Harness."""
        present = tree.keys() - {MANIFEST_PATH}
        if not 1 <= len(present) <= MAX_FILES:
            raise ValueError(f"Compact Git harness requires 1–{MAX_FILES} native files")
        check_distinct_paths([MANIFEST_PATH, *present])
        files = self._files(root, tree, bundle_paths_for(present, header["runtime"]))
        manifest = expand_baseline(header, files, artifact_digest)
        validate_manifest(manifest, files, self.business_id, self.harness_id)
        return GitSnapshot(commit, manifest, files, compact_baseline=True)

    def _release_record(self, root: Path, commit: str, header: dict) -> dict | None:
        """The full release manifest recorded in the commit message, or None for a commit that has none."""
        message = _git(root, "show", "-s", "--format=%B", commit)
        records = [line.removeprefix(RELEASE_RECORD) for line in message.split(b"\n") if line.startswith(RELEASE_RECORD)]
        if not records:
            return None
        if len(records) != 1 or len(records[0]) > MANIFEST_LIMIT:
            raise ValueError("Invalid Git Harness release record")
        record = json.loads(records[0])
        if (not isinstance(record, dict) or record.get("format") != FULL_FORMAT
                or not isinstance(record.get("origin"), dict) or record["origin"].get("stage") != "released"
                or not isinstance(record.get("runtime"), dict) or not header.keys() <= record.keys()
                or not {"family", "version"} <= record["runtime"].keys()
                or compact_manifest(record) != header):
            raise ValueError("Git Harness release record does not match its checkout manifest")
        return record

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

    def load_execution(self, reference: dict, identity: dict, stage: str) -> tuple[Candidate, NativeBundle, GitDelivery]:
        ref = checked_ref(reference["git_ref"])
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
            verified, native_bundle = restore_business_candidate(candidate.record(), identity, base.files, stage)
            return verified, native_bundle, delivery

    def execution_base(self, root: Path, snapshot: GitSnapshot, candidate: Candidate) -> GitSnapshot:
        origin = snapshot.manifest["origin"]
        baseline = origin["baseline_commit"]
        artifact = snapshot.manifest["runtime"]["artifact_digest"]
        parent = _git(root, "rev-parse", "--verify", snapshot.commit + "^1").decode().strip()
        if origin["stage"] == "experiment" and parent != baseline:
            predecessor = self.read(root, parent, artifact_digest=artifact)
            if (predecessor.manifest["format"] != FULL_FORMAT or predecessor.manifest["origin"] != origin
                    or predecessor.candidate().base_digest != candidate.base_digest):
                raise ActivationRejected("Experiment commit changed the run or its frozen baseline")
        elif origin["stage"] == "released":
            predecessor = self.read(root, parent, artifact_digest=artifact)
            if predecessor.manifest["origin"]["stage"] not in {"baseline", "released"}:
                raise ActivationRejected("Released candidate does not belong to the release history")
            try:
                _git(root, "cat-file", "-e", baseline + "^{commit}")
            except InfrastructureError:
                self.fetch_baseline(root, origin["baseline_ref"], expected=baseline)
        return self.read(root, baseline, artifact_digest=artifact)

    def create_commit(self, root: Path, parent: GitSnapshot, manifest: dict, files: dict) -> str:
        validate_manifest(manifest, files, self.business_id, self.harness_id)
        released = manifest["format"] == FULL_FORMAT and manifest["origin"]["stage"] == "released"
        content = {git_path: files[path].encode() for path, git_path in checkout_paths_for(files, manifest["runtime"]).items()}
        content[MANIFEST_PATH] = canonical(compact_manifest(manifest) if released else manifest) + b"\n"
        _git(root, "read-tree", "--empty")
        entries = []
        for path, body in content.items():
            object_id = _git(root, "hash-object", "-w", "--stdin", data=body).decode().strip()
            entries.append(f"100644 {object_id}\t{path}\0")
        _git(root, "update-index", "-z", "--index-info", data="".join(entries).encode())
        tree = _git(root, "write-tree").decode().strip()
        title = f"RSI {manifest['origin']['stage']} {self.business_id}/{self.harness_id}"
        trailer = f"RSI-Candidate: {manifest['candidate']['candidate_id']}"
        message = f"{title}\n\n{trailer}\n".encode()
        if released:
            record = canonical(manifest)
            if len(record) > MANIFEST_LIMIT:
                raise ValueError("Git Harness release record exceeds its size limit")
            message += RELEASE_RECORD + record + b"\n"
        return _git(root, "-c", "user.name=RSI Platform", "-c", "user.email=rsi-platform@localhost", "commit-tree", tree,
                    "-p", parent.commit, data=message).decode().strip()

    def push(self, root: Path, commit: str, refs: dict[str, str | None]) -> None:
        self._push(root, {ref: commit for ref in refs}, refs)

    def push_release(self, root: Path, commit: str, refs: dict[str, str | None],
                     baseline_ref: str, baseline_commit: str) -> None:
        targets = dict.fromkeys(refs, commit)
        targets[baseline_ref] = baseline_commit
        self._push(root, targets, refs)

    def _push(self, root: Path, targets: dict[str, str], refs: dict[str, str | None]) -> None:
        options = [f"--force-with-lease={checked_ref(ref)}:{previous or ''}" for ref, previous in refs.items()]
        refspecs = [f"{commit}:{ref}" for ref, commit in targets.items()]
        atomic = ["--atomic"] if len(refs) > 1 else []
        _git(root, "push", "--quiet", *atomic, *options, "--", self.repository, *refspecs)


def _seed_file_paths(native: Path) -> dict[str, str]:
    if not native.is_dir():
        raise ValueError("Git seed requires a directory of native Harness files")
    paths = []
    for root, directories, names in os.walk(native):
        directory = Path(root)
        if directory == native and ".git" in directories:
            directories.remove(".git")
        for name in directories:
            if (directory / name).is_symlink():
                raise ValueError(f"Seed input must be a regular directory: {directory / name}")
        paths.extend((directory / name).relative_to(native).as_posix() for name in names)
    paths = sorted(set(paths) - {MANIFEST_PATH, ".git"})
    check_distinct_paths([MANIFEST_PATH, *paths])
    return {path: path for path in paths}


def _seed_files(native: Path, indexed_paths: dict[str, str]) -> dict[str, str]:
    files = {}
    for name, git_path in indexed_paths.items():
        target = native / git_path
        if any(path.is_symlink() for path in (target, *target.parents) if path.is_relative_to(native)) or not target.is_file():
            raise ValueError(f"Seed input must be a regular file: {name}")
        if (size := target.stat().st_size) > MAX_FILE_BYTES:
            raise ValueError(f"Native file is {size} bytes, above the {MAX_FILE_BYTES}-byte limit: {name}")
        files[name] = decode_native_file(name, target.read_bytes())
    return checked_files(files)


def seed_harness(spec: dict, native: Path, checkout: Path) -> dict:
    identity = {"business_id", "harness_id", "runtime"}
    if not isinstance(spec, dict) or spec.keys() not in (identity, identity | {"format"}, identity | {"files", "resources"}):
        raise ValueError("Seed spec requires business_id, harness_id and runtime")
    business_id = segment(spec["business_id"], "business ID")
    harness_id = segment(spec["harness_id"], "harness ID")
    native = native.resolve()
    if "files" in spec:
        if not isinstance(spec["files"], list):
            raise ValueError("Seed spec requires an explicit files array")
        indexed_paths = checkout_paths_for(spec["files"], spec["runtime"])
        files = _seed_files(native, indexed_paths)
        manifest = {**spec, "format": FULL_FORMAT, "origin": {"stage": "baseline"}}
        validate_manifest(manifest, files, business_id, harness_id)
    else:
        manifest = {"format": COMPACT_FORMAT, **spec}
        validate_compact_manifest(manifest, business_id, harness_id)
        indexed_paths = _seed_file_paths(native)
        files = _seed_files(native, indexed_paths)
    checkout = checkout.resolve()
    content = {checkout / git_path: files[name].encode() for name, git_path in indexed_paths.items()}
    content[checkout / MANIFEST_PATH] = canonical(manifest) + b"\n"
    for path in content:
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError(f"Git seed destination must be a regular file: {path}")
        for parent in path.parents:
            if parent.is_relative_to(checkout) and (parent.is_symlink() or (parent.exists() and not parent.is_dir())):
                raise ValueError(f"Git seed destination must be a regular directory: {parent}")
    for path, body in content.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
    return {"state": "git_baseline_files_written", "path": str(checkout), "files": sorted(indexed_paths.values())}
