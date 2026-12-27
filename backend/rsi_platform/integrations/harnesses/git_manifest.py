"""Wire-safe Git Harness manifests, references, and upload verification."""
from __future__ import annotations

import re
from dataclasses import dataclass

from rsi_platform.integrations.harnesses.activation import restore_business_candidate
from rsi_platform.integrations.harnesses.bundle import NativeBundle
from rsi_platform.integrations.harnesses.inventory import discover_resources, indexed_resources
from rsi_platform.integrations.harnesses.native_files import checked_files, relative_path
from rsi_platform.integrations.harnesses.runtimes.releases import resolve
from rsi_platform.protocols.model import ActivationRejected, Binding, Candidate, digest
from rsi_platform.protocols.validation import HEX, IDENTIFIER

FULL_FORMAT = "rsi.git-harness.v2"
COMPACT_FORMAT = "rsi.git-harness.v3"
UPLOAD_FORMAT = "rsi.harness-upload.v2"
OBJECT_ID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
REF = re.compile(r"refs/(?:heads|tags)/[A-Za-z0-9_./-]+")


def _is_commit(value) -> bool:
    return isinstance(value, str) and OBJECT_ID.fullmatch(value) is not None


def segment(value: object, name: str) -> str:
    if (not isinstance(value, str) or not IDENTIFIER.fullmatch(value) or ".." in value
            or value.endswith((".lock", "."))):
        raise ValueError(f"Invalid Git harness {name}")
    return value


def work_branch(name: str) -> str:
    if segment(name, "work branch") == "main":
        raise ValueError("Use a work branch other than the main template")
    return name


def checked_ref(value: object) -> str:
    if isinstance(value, str) and OBJECT_ID.fullmatch(value):
        return value
    if not isinstance(value, str) or not REF.fullmatch(value):
        raise ValueError("Use a full Git commit, refs/heads/... or refs/tags/...")
    for item in value.split("/")[2:]:
        segment(item, "ref segment")
    return value


def compact_manifest(manifest: dict, *, include_experiment: bool = True, legacy: bool = False) -> dict:
    """Project the release receipt into the checkout. Older releases only have the header."""
    runtime = manifest["runtime"]
    header = {"format": COMPACT_FORMAT, "harness_id": manifest["harness_id"],
              "runtime": {"family": runtime["family"], "version": runtime["version"]}}
    if not include_experiment:
        return header
    origin = manifest["origin"]
    acceptance = origin["acceptance"]
    summary = header["experiment"] = {
        "run_id": origin["run_id"],
        "optimizer": origin.get("optimizer_registration", origin["algorithm"]),
        "benchmark": {"id": origin.get("benchmark_id"), "version": acceptance["benchmark_version"]},
        "baseline_commit": origin["baseline_commit"],
        **({"candidate_commit": origin["candidate_commit"]} if "candidate_commit" in origin
           else {"candidate_id": manifest["candidate"]["candidate_id"]}),
    }
    if "version_id" in origin:
        summary["version_id"] = origin["version_id"]
    elif "platform_version" in origin:
        summary["platform_version"] = origin["platform_version"]
    elif legacy:
        # Reconstruct old annotated tags for verification only.
        fields = ("component", "path", "selector", "writable", "create", "delete")
        summary.update(
            targets=[{key: grant[key] for key in fields} for grant in manifest["candidate"]["native"]["selection"]],
            baseline_mean=acceptance["baseline_mean"], candidate_mean=acceptance["candidate_mean"],
            state=acceptance["state"], lock_digest=origin.get("lock_digest"),
            report_digest=acceptance["report_digest"],
        )
    return header


def validate_compact_manifest(manifest: dict, business_id: str | None, harness_id: str) -> None:
    keys = {"format", "harness_id", "runtime"}
    if (not isinstance(manifest, dict) or manifest.keys() - {"business_id", "experiment"} != keys
            or not isinstance(manifest.get("experiment", {}), dict)
            or manifest["format"] != COMPACT_FORMAT or manifest.get("business_id", business_id) != business_id
            or manifest["harness_id"] != harness_id):
        raise ValueError("Compact Git harness manifest does not match the registered business and harness")
    runtime = manifest["runtime"]
    if (not isinstance(runtime, dict) or runtime.keys() != {"family", "version"}
            or not all(isinstance(value, str) for value in runtime.values())):
        raise ValueError("Compact Git harness runtime requires family and exact version")
    resolve(runtime["family"], runtime["version"])


def expand_baseline(manifest: dict, files: dict, artifact_digest: str | None, business_id: str) -> dict:
    """Build the full manifest of a business-written baseline: every file, and the resources found in them."""
    if not isinstance(artifact_digest, str) or not HEX.fullmatch(artifact_digest):
        raise ValueError("Compact baseline requires a runtime artifact_digest from business capabilities or the platform slot")
    runtime = manifest["runtime"]
    resources = discover_resources(runtime["family"], runtime["version"], files)
    # A business edit can retain the last publication's summary. It grants no rights to this baseline.
    return {"harness_id": manifest["harness_id"], "business_id": business_id, "format": FULL_FORMAT,
            "runtime": {**runtime, "artifact_digest": artifact_digest},
            "files": sorted(files), "origin": {"stage": "baseline"},
            "resources": [{"component": row.component, "path": row.path, "selector": list(row.selector)}
                          for row in resources.values()]}


@dataclass(frozen=True)
class GitDelivery:
    commit: str
    manifest_digest: str
    ref: str | None = None

    def __post_init__(self):
        if not OBJECT_ID.fullmatch(self.commit):
            raise ValueError("Git delivery requires a full lowercase commit ID")
        if not HEX.fullmatch(self.manifest_digest):
            raise ValueError("Git delivery requires a SHA-256 bundle digest")

    def reference(self, candidate_id: str) -> dict:
        body = {"git_commit": self.commit, "bundle_digest": self.manifest_digest, "candidate_id": candidate_id}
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
        return unpack_candidate(self.manifest, self.files)

    def delivery(self, ref: str) -> GitDelivery:
        return GitDelivery(self.commit, digest(self.manifest), ref)


def unpack_candidate(manifest: dict, files: dict) -> Candidate:
    packed = manifest.get("candidate")
    if not isinstance(packed, dict):
        raise ValueError("Missing candidate metadata")
    record = {**packed, "native": {**packed["native"], "files": files}}
    candidate = Candidate(Binding(**record["binding"]), record["base_digest"], record["native"])
    if candidate.record() != record:
        raise ActivationRejected("Harness files do not match the recorded candidate identity")
    return candidate

def validate_execution_ref(snapshot: GitSnapshot, ref: str) -> None:
    manifest = snapshot.manifest
    namespace = f"{manifest['business_id']}/{manifest['harness_id']}"
    origin = manifest["origin"]
    permitted = set()
    if origin["stage"] == "released":
        if "branch" in origin:
            permitted = {f"refs/tags/{origin['version']}", f"refs/heads/{origin['branch']}"}
        else:  # Legacy release commits carry their own manifest.
            permitted = {f"refs/tags/harness/{namespace}/{origin['version']}", f"refs/heads/releases/{namespace}"}
    if checked_ref(ref) not in permitted:
        raise ActivationRejected("Git ref is outside the candidate's experiment or release namespace")


def restore_execution_upload(upload: dict, identity: dict, stage: str, *, business_id: str,
                             harness_id: str) -> tuple[Candidate, NativeBundle]:
    """Validate an uploaded candidate without a Git client or a baseline checkout.

    `identity` is the business's own `runtime_identity(...)`, the same object its capabilities report.
    """
    try:
        if (not isinstance(upload, dict) or set(upload) != {"format", "manifest", "files", "baseline_delta"}
                or upload["format"] != UPLOAD_FORMAT):
            raise ValueError("Unsupported candidate upload")
        manifest, files = upload["manifest"], upload["files"]
        validate_manifest(manifest, files, business_id, harness_id)
        if manifest["runtime"] != {"family": identity["family"], "version": identity["runtime_version"],
                                   "artifact_digest": identity["artifact_digest"]}:
            raise ValueError("candidate upload has a different runtime")
        if manifest["origin"]["stage"] != "experiment":
            raise ValueError("Expected a trial candidate")
        candidate = unpack_candidate(manifest, files)
        delta = upload["baseline_delta"]
        if not isinstance(delta, dict) or len(delta) > 256:
            raise ValueError("Invalid candidate baseline delta")
        baseline = files.copy()
        for path, before in delta.items():
            relative_path(path)
            if before == files.get(path):
                raise ValueError("candidate baseline delta includes an unchanged path")
            if before is None:
                del baseline[path]
            else:
                baseline[path] = before
        return restore_business_candidate(candidate.record(), identity, baseline, stage)
    except (TypeError, ValueError, KeyError, AttributeError) as exc:
        raise ActivationRejected("Invalid candidate upload") from exc


def validate_manifest(manifest: dict, files: dict, business_id: str, harness_id: str) -> None:
    keys = {"format", "business_id", "harness_id", "runtime", "files", "resources", "origin"}
    if (not isinstance(manifest, dict) or set(manifest) not in (keys, keys | {"candidate"})
            or manifest["format"] != FULL_FORMAT or manifest["business_id"] != business_id or manifest["harness_id"] != harness_id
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
    if origin["stage"] != "baseline" and not _is_commit(origin.get("baseline_commit")):
        raise ValueError("Git harness candidate requires a baseline commit")
    if origin["stage"] != "baseline":
        checked_ref(origin.get("baseline_ref"))
        segment(origin.get("run_id"), "run ID")
        segment(origin.get("algorithm"), "algorithm")
    if origin["stage"] == "released":
        segment(origin.get("version"), "release version")
        if "branch" in origin:
            work_branch(origin["branch"])
        if "candidate_commit" in origin and not _is_commit(origin["candidate_commit"]):
            raise ValueError("Git harness release requires its candidate commit")
        acceptance = origin.get("acceptance")
        if not isinstance(acceptance, dict) or acceptance.get("state") != "accepted":
            raise ValueError("Git harness release requires its accepted validation record")
    indexed_resources(runtime["family"], runtime["version"], files, manifest["resources"])
