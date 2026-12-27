"""Manual release from one portable directory and an explicit Git destination."""
import tempfile
from pathlib import Path

from rsi_platform.application.releases.export import read_harness
from rsi_platform.integrations.harnesses.git_manifest import GitDelivery, unpack_candidate
from rsi_platform.integrations.harnesses.repository import HarnessRepository
from rsi_platform.protocols.model import InfrastructureError, digest


def publish_directory(folder: Path, repo: str, version: str | None = None, *, branch: str = "work",
                      message: str | None = None) -> dict:
    manifest, files = read_harness(folder)
    candidate = unpack_candidate(manifest, files)
    repository = HarnessRepository(repo, manifest["business_id"], manifest["harness_id"],
                                   manifest["runtime"]["artifact_digest"], branch=branch)
    delivery = _publish(repository, manifest, files, version, message)
    return {"state": "released", "version": delivery.ref.split("/")[-1], **delivery.reference(candidate.id)}


def _publish(repository: HarnessRepository, manifest: dict, files: dict, version: str | None,
             message: str | None) -> GitDelivery:
    branch = repository.release_branch
    source = manifest["origin"]
    acceptance = source["acceptance"]
    with tempfile.TemporaryDirectory(prefix="rsi-git-release-") as directory:
        root = Path(directory)
        head = repository.fetch(root, branch)
        next_tag = repository.next_version(root)
        version = version or next_tag
        ref = repository.release_ref(version)

        def existing_release():
            existing = repository.current(root, ref)
            if existing is None:
                return None
            saved = existing.manifest["origin"]
            if (saved["stage"] != "released" or saved["version"] != version or saved["acceptance"] != acceptance
                    or saved.get("branch") != repository.branch
                    or existing.candidate() != unpack_candidate(manifest, files)):
                raise ValueError(f"Immutable Git harness ref already contains a different version: {ref}")
            repository.fetch_execution(root, branch, expected=existing.commit)
            return existing.delivery(ref)

        if existing := existing_release():
            return existing
        if head != source["baseline_commit"]:
            raise ValueError(f"{branch} differs from the experiment baseline. Review the changes and rerun before publishing.")
        if version != next_tag:
            raise ValueError(f"Use the next repository-wide release tag {next_tag}")
        baseline = repository.read(root, head)
        origin = {**source, "stage": "released", "version": version,
                  "baseline_ref": branch, "branch": repository.branch, "acceptance": acceptance}
        manifest = {**manifest, "origin": origin}
        released = repository.create_commit(root, baseline, manifest, files, title=message)
        try:
            repository.push_release(root, released, manifest)
        except InfrastructureError as error:
            if existing := existing_release():
                return existing
            if repository.tip(root, branch) != head:
                raise ValueError(f"{branch} advanced during publication. Review changes and rerun.") from error
            raise
        return GitDelivery(released, digest(manifest), ref)
