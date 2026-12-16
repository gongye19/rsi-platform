"""Wire-safe Git Harness manifests, references, and upload verification."""
from __future__ import annotations

import re
from dataclasses import dataclass

from rsi_platform.integrations.harnesses.activation import restore_business_candidate
from rsi_platform.integrations.harnesses.bundle import NativeBundle
from rsi_platform.integrations.harnesses.runtime_releases import resolve
from rsi_platform.integrations.harnesses.inventory import discover_resources, indexed_resources
from rsi_platform.integrations.harnesses.selectors import checked_files, relative_path
from rsi_platform.protocols.model import ActivationRejected, Binding, Candidate, digest
from rsi_platform.protocols.validation import HEX

LEGACY_FORMAT = "rsi.git-harness.v1"
FORMAT = "rsi.git-harness.v2"
COMPACT_FORMAT = "rsi.git-harness.v3"
UPLOAD_FORMAT = "rsi.git-harness-upload.v1"
OBJECT_ID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}")
REF = re.compile(r"refs/(?:heads|tags)/[A-Za-z0-9_./-]+")


def segment(value: str, name: str) -> str:
    if (not isinstance(value, str) or not SEGMENT.fullmatch(value) or ".." in value
            or value.endswith((".lock", "."))):
        raise ValueError(f"Invalid Git harness {name}")
    return value


def source_ref(value: str) -> str:
    if isinstance(value, str) and OBJECT_ID.fullmatch(value):
        return value
    if not isinstance(value, str) or not REF.fullmatch(value):
        raise ValueError("Use a full Git commit, refs/heads/... or refs/tags/...")
    for item in value.split("/")[2:]:
        segment(item, "ref segment")
    return value


def compact_manifest(manifest: dict) -> dict:
    """The business repository declares the Harness identity and compatible runtime."""
    runtime = manifest["runtime"]
    return {"format": COMPACT_FORMAT, "business_id": manifest["business_id"], "harness_id": manifest["harness_id"],
            "runtime": {"family": runtime["family"], "version": runtime["version"]}}


def validate_compact_manifest(manifest: dict, business_id: str, harness_id: str) -> None:
    if (not isinstance(manifest, dict) or manifest.keys() != {"format", "business_id", "harness_id", "runtime"}
            or manifest["format"] != COMPACT_FORMAT or manifest["business_id"] != business_id
            or manifest["harness_id"] != harness_id):
        raise ValueError("Compact Git harness manifest does not match the registered business and harness")
    runtime = manifest["runtime"]
    if (not isinstance(runtime, dict) or runtime.keys() != {"family", "version"}
            or not all(isinstance(value, str) for value in runtime.values())):
        raise ValueError("Compact Git harness runtime requires family and exact version")
    resolve(runtime["family"], runtime["version"])


def expand_baseline(manifest: dict, files: dict, artifact_digest: str | None) -> dict:
    """Build the internal manifest used by the existing candidate and upload protocols."""
    if not isinstance(artifact_digest, str) or not HEX.fullmatch(artifact_digest):
        raise ValueError("Compact baseline requires a runtime artifact_digest from business capabilities or the platform slot")
    runtime = manifest["runtime"]
    resources = discover_resources(runtime["family"], runtime["version"], files)
    return {**manifest, "format": FORMAT, "runtime": {**runtime, "artifact_digest": artifact_digest},
            "files": sorted(files), "origin": {"stage": "baseline"},
            "resources": [{"component": row.component, "path": row.path, "selector": list(row.selector)}
                          for row in resources.values()]}


@dataclass(frozen=True)
class GitDelivery:
    commit: str
    bundle_digest: str
    ref: str | None = None

    def __post_init__(self):
        if not OBJECT_ID.fullmatch(self.commit):
            raise ValueError("Git delivery requires a full lowercase commit ID")
        if not HEX.fullmatch(self.bundle_digest):
            raise ValueError("Git delivery requires a SHA-256 bundle digest")

    def reference(self, candidate_id: str) -> dict:
        body = {"git_commit": self.commit, "bundle_digest": self.bundle_digest, "candidate_id": candidate_id}
        if self.ref is not None:
            body["git_ref"] = self.ref
        return body


@dataclass(frozen=True)
class GitSnapshot:
    commit: str
    manifest: dict
    files: dict[str, str]
    compact_baseline: bool = False

    def candidate(self) -> Candidate:
        packed = self.manifest.get("candidate")
        if not isinstance(packed, dict):
            raise ValueError("Git ref does not contain an experiment or released candidate")
        record = {**packed, "native": {**packed["native"], "files": self.files}}
        candidate = Candidate(Binding(**record["binding"]), record["base_digest"], record["native"])
        if candidate.record() != record:
            raise ActivationRejected("Git harness files do not match the recorded candidate identity")
        return candidate

    def delivery(self, ref: str) -> GitDelivery:
        return GitDelivery(self.commit, digest(self.manifest), ref)


def validate_execution_ref(snapshot: GitSnapshot, ref: str) -> None:
    manifest = snapshot.manifest
    namespace = f"{manifest['business_id']}/{manifest['harness_id']}"
    origin = manifest["origin"]
    legacy = manifest["format"] == LEGACY_FORMAT
    stage = origin["stage"]
    permitted = set()
    if stage == "experiment":
        suffix = (f"{origin['algorithm']}/{origin['run_id']}/{manifest['candidate']['candidate_id']}"
                  if legacy else f"runs/{origin['run_id']}")
        permitted.add(f"refs/heads/experiments/{namespace}/{suffix}")
    elif stage == "released":
        permitted.add(f"refs/tags/harness/{namespace}/{origin['version']}")
        if not legacy:
            permitted.add(f"refs/heads/releases/{namespace}")
    if source_ref(ref) not in permitted:
        raise ActivationRejected("Git ref is outside the candidate's experiment or release namespace")


def restore_execution_upload(upload: dict, runtime: dict, stage: str, *, business_id: str,
                             harness_id: str) -> tuple[Candidate, NativeBundle, GitDelivery]:
    """Validate the uploaded native tree without a Git client or baseline checkout."""
    try:
        if (not isinstance(upload, dict) or set(upload) != {"format", "reference", "manifest", "files", "baseline_delta"}
                or upload["format"] != UPLOAD_FORMAT):
            raise ValueError("Unsupported Git harness upload")
        reference = upload["reference"]
        commit, ref = reference["git_commit"], reference["git_ref"]
        if not OBJECT_ID.fullmatch(commit):
            raise ValueError("Git harness upload requires an exact commit")
        manifest, files = upload["manifest"], upload["files"]
        validate_manifest(manifest, files, business_id, harness_id)
        if manifest["runtime"] != {"family": runtime["family"], "version": runtime["runtime_version"],
                                   "artifact_digest": runtime["artifact_digest"]}:
            raise ValueError("Git harness upload has a different runtime")
        snapshot = GitSnapshot(commit, manifest, files)
        validate_execution_ref(snapshot, ref)
        delivery = snapshot.delivery(ref)
        candidate = snapshot.candidate()
        if delivery.reference(candidate.id) != reference:
            raise ValueError("Git harness upload differs from the requested candidate reference")
        delta = upload["baseline_delta"]
        if not isinstance(delta, dict) or len(delta) > 256:
            raise ValueError("Invalid Git harness baseline delta")
        baseline = files.copy()
        for path, before in delta.items():
            relative_path(path)
            if before == files.get(path):
                raise ValueError("Git harness baseline delta includes an unchanged path")
            if before is None:
                del baseline[path]
            else:
                baseline[path] = before
        verified, native_bundle = restore_business_candidate(candidate.record(), runtime, baseline, stage)
        return verified, native_bundle, delivery
    except (TypeError, ValueError, KeyError, AttributeError) as exc:
        raise ActivationRejected("Invalid Git harness upload") from exc


def validate_manifest(manifest: dict, files: dict, business_id: str, harness_id: str) -> None:
    keys = {"format", "business_id", "harness_id", "runtime", "files", "resources", "origin"}
    if (not isinstance(manifest, dict) or set(manifest) not in (keys, keys | {"candidate"})
            or manifest["format"] not in {LEGACY_FORMAT, FORMAT} or manifest["business_id"] != business_id or manifest["harness_id"] != harness_id
            or not isinstance(manifest["files"], list) or sorted(manifest["files"]) != sorted(checked_files(files))):
        raise ValueError("Git harness manifest does not match the registered business and native files")
    runtime = manifest["runtime"]
    if (not isinstance(runtime, dict) or set(runtime) != {"family", "version", "artifact_digest"}
            or not isinstance(runtime["artifact_digest"], str) or not HEX.fullmatch(runtime["artifact_digest"])):
        raise ValueError("Git harness runtime requires exact family, version and artifact digest")
    resolve(runtime["family"], runtime["version"])
    origin = manifest["origin"]
    if not isinstance(origin, dict) or origin.get("stage") not in {"baseline", "experiment", "released"}:
        raise ValueError("Invalid Git harness origin")
    if (origin["stage"] == "baseline") != ("candidate" not in manifest):
        raise ValueError("Git harness candidate record does not match its origin")
    if origin["stage"] != "baseline" and not OBJECT_ID.fullmatch(origin.get("baseline_commit", "")):
        raise ValueError("Git harness candidate requires a baseline commit")
    if origin["stage"] != "baseline" and manifest["format"] == FORMAT:
        source_ref(origin.get("baseline_ref"))
        segment(origin.get("run_id"), "run ID")
        segment(origin.get("algorithm"), "algorithm")
    if origin["stage"] == "released":
        segment(origin.get("version"), "release version")
        if not OBJECT_ID.fullmatch(origin.get("candidate_commit", "")):
            raise ValueError("Git harness release requires its candidate commit")
    indexed_resources(runtime["family"], runtime["version"], files, manifest["resources"])
