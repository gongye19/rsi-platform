"""Stage experiment commits, publish immutable versions, and resolve historical replay."""
from __future__ import annotations

import tempfile
import threading
from pathlib import Path

from rsi_platform.application.releases.bundles import accepted_candidate
from rsi_platform.integrations.harnesses.git_manifest import (
    FULL_FORMAT,
    OBJECT_ID,
    UPLOAD_FORMAT,
    GitDelivery,
    GitSnapshot,
    checked_ref,
)
from rsi_platform.integrations.harnesses.repository import HarnessRepository
from rsi_platform.protocols.model import (
    ActivationRejected,
    Candidate,
    InfrastructureError,
    digest,
)


class GitHarness:
    """Experiment handle pinned to one manifest and its exact source commit."""

    def __init__(self, repository: HarnessRepository, baseline: GitSnapshot, baseline_ref: str,
                 *, local: HarnessRepository | None = None, provenance: dict | None = None):
        self.repository, self.baseline = repository, baseline
        self.baseline_ref = baseline_ref
        self.local = local
        self.provenance = provenance or {}
        self._staged: dict[tuple[str, str, str], GitDelivery] = {}
        self._upload: tuple[GitDelivery, dict] | None = None
        self._mutex = threading.Lock()

    @property
    def identity(self) -> dict:
        identity = {"business_id": self.repository.business_id, "harness_id": self.repository.harness_id,
                    "baseline_commit": self.baseline.commit, "baseline_manifest_digest": digest(self.baseline.manifest)}
        if self.baseline.compact_baseline:
            identity["artifact_digest"] = self.baseline.manifest["runtime"]["artifact_digest"]
        return identity

    def start_local(self, root: Path, provenance: dict) -> GitHarness:
        local = self.repository.seed_local(root, self.baseline_ref, self.baseline)
        return GitHarness(self.repository, self.baseline, self.baseline_ref, local=local, provenance=provenance)

    def execution_upload(self, delivery: GitDelivery, candidate: Candidate) -> dict:
        with self._mutex:
            if self._upload is None or self._upload[0] != delivery:
                if delivery.ref is None:
                    raise ValueError("Git harness upload requires an experiment or release ref")
                scope = self._repository_for_ref(delivery.ref)
                snapshot = scope.load_reference(delivery.ref, expected=delivery.commit)
                if (snapshot.delivery(delivery.ref) != delivery or snapshot.candidate() != candidate
                        or snapshot.manifest["origin"]["baseline_commit"] != self.baseline.commit
                        or snapshot.manifest["runtime"] != self.baseline.manifest["runtime"]):
                    raise ActivationRejected("Fetched Git harness differs from the frozen candidate or baseline")
                base, files = self.baseline.files, snapshot.files
                delta = {path: base.get(path) for path in sorted(base.keys() | files.keys())
                         if base.get(path) != files.get(path)}
                upload = {"format": UPLOAD_FORMAT, "reference": delivery.reference(candidate.id),
                          "manifest": snapshot.manifest, "files": files, "baseline_delta": delta}
                self._upload = (delivery, upload)
            upload = self._upload[1]
            if upload["reference"]["candidate_id"] != candidate.id:
                raise ActivationRejected("Git harness upload belongs to a different candidate")
            return upload

    def _repository_for_ref(self, ref: str) -> HarnessRepository:
        if self.local is not None and ref.startswith("refs/heads/experiments/"):
            return self.local
        return self.repository

    def stage(self, candidate: Candidate, run_id: str, algorithm: str, profile: str, benchmark: str | None = None,
              *, algorithm_source: str) -> GitDelivery:
        key = (algorithm, run_id, candidate.id)
        with self._mutex:
            if key not in self._staged:
                files = candidate.native["files"]
                index = [entry for entry in self.baseline.manifest["resources"] if entry["path"] in files]
                index.extend({field: item[field] for field in ("component", "path", "selector")}
                             for item in candidate.native["selection"] if item["create"] and item["path"] in files)
                record = candidate.record()
                record["native"] = {key: value for key, value in candidate.native.items() if key != "files"}
                manifest = {**self.baseline.manifest, "format": FULL_FORMAT, "files": sorted(files), "resources": index, "candidate": record,
                            "origin": {"stage": "experiment", "baseline_commit": self.baseline.commit,
                                       "baseline_ref": self.baseline_ref, "run_id": run_id,
                                       "algorithm": algorithm, "algorithm_profile": profile, "algorithm_source": algorithm_source,
                                       **({"benchmark_version": benchmark} if benchmark is not None else {}), **self.provenance}}
                ref = self.repository.experiment_ref(run_id)
                with tempfile.TemporaryDirectory(prefix="rsi-git-stage-") as directory:
                    self._staged[key] = self._append_candidate(Path(directory), ref, candidate, manifest)
            return self._staged[key]

    def _append_candidate(self, root: Path, ref: str, candidate: Candidate, manifest: dict) -> GitDelivery:
        repository = self.local or self.repository
        baseline_ref = repository.baseline_ref(self.baseline.commit) if self.local else self.baseline_ref
        repository.fetch_baseline(root, baseline_ref, expected=self.baseline.commit)
        failure = None
        previous_tip = None
        for _ in range(3):
            head = repository.current(root, ref)
            tip = head.commit if head is not None else None
            if head is not None:
                if (head.manifest["origin"] != manifest["origin"]
                        or head.candidate().base_digest != candidate.base_digest):
                    raise ValueError("Experiment branch belongs to a different run or frozen baseline")
                for match in repository.candidate_commits(root, self.baseline.commit, head.commit, candidate.id):
                    existing = repository.read(root, match)
                    if existing.manifest != manifest or existing.candidate() != candidate:
                        raise ActivationRejected("Recorded experiment candidate differs from the requested snapshot")
                    return existing.delivery(ref)
            if failure is not None and tip == previous_tip:
                raise failure
            commit = repository.create_commit(root, head or self.baseline, manifest, candidate.native["files"])
            try:
                repository.push(root, commit, {ref: tip})
                return GitDelivery(commit, digest(manifest), ref)
            except InfrastructureError as error:
                failure, previous_tip = error, tip
        raise InfrastructureError("Experiment branch advanced repeatedly while saving the candidate") from failure

    def replay_delivery(self, bundle: dict, candidate: Candidate, ref: str | None = None) -> GitDelivery:
        record = bundle.get("git_candidate")
        if bundle["compatibility"].get("git_harness") != self.identity or not isinstance(record, dict):
            raise ValueError("Bundle does not match the frozen Git harness baseline")
        recorded_ref = checked_ref(record.get("git_ref"))
        ref = ref or recorded_ref
        expected = record["git_commit"] if ref == record["git_ref"] else None
        if OBJECT_ID.fullmatch(ref):
            expected = ref
            if ref == record["git_commit"]:
                ref = recorded_ref
            else:
                release = self.repository.load(ref)
                if release.manifest["origin"]["stage"] != "released":
                    raise ValueError("The supplied commit is not a published harness or the experiment candidate")
                origin = release.manifest["origin"]
                ref = (self.repository.release_ref if "branch" in origin else self.repository.legacy_ref)(origin["version"])
        snapshot = self._repository_for_ref(ref).load_reference(ref, expected=expected)
        delivery = snapshot.delivery(ref)
        if snapshot.candidate() != candidate or snapshot.manifest["origin"]["baseline_commit"] != self.baseline.commit:
            raise ValueError("Git replay ref differs from the accepted candidate or baseline")
        if "lock_digest" in bundle and snapshot.manifest["origin"].get("lock_digest") != bundle["lock_digest"]:
            raise ValueError("Git candidate does not belong to the accepted experiment lock")
        if snapshot.manifest["origin"]["stage"] == "released":
            if snapshot.manifest["origin"]["acceptance"]["bundle_digest"] != bundle["bundle_digest"]:
                raise ValueError("Release tag was published from another accepted bundle")
        elif delivery.reference(candidate.id) != record:
            raise ValueError("Experiment ref differs from the frozen candidate commit")
        return delivery

    def _existing_release(self, root: Path, ref: str, version: str, acceptance: dict,
                          staged: GitSnapshot, candidate: Candidate) -> GitDelivery | None:
        existing = self.repository.current(root, ref)
        if existing is None:
            return None
        saved = existing.manifest["origin"]
        if (saved["stage"] != "released" or saved["version"] != version or saved["acceptance"] != acceptance
                or saved.get("branch") != self.repository.branch
                or saved["candidate_commit"] != staged.commit or existing.candidate() != candidate):
            raise ValueError(f"Immutable Git harness ref already contains a different version: {ref}")
        self.repository.fetch_execution(root, self.repository.release_branch, expected=existing.commit)
        return existing.delivery(ref)

    def publish(self, bundle: dict, version: str, *, message: str | None = None) -> GitDelivery:
        candidate = accepted_candidate(bundle)
        repository = self.repository
        ref = repository.release_ref(version)
        branch = repository.release_branch
        source = self.replay_delivery(bundle, candidate)
        with tempfile.TemporaryDirectory(prefix="rsi-git-release-") as directory:
            root = Path(directory)
            assert source.ref is not None
            staged = self._repository_for_ref(source.ref).load_reference(source.ref, expected=source.commit)
            if staged.manifest["origin"].get("workflow") == "evidence":
                raise ValueError("An evidence proposal cannot be published as a Benchmark-accepted candidate")
            acceptance = {**bundle["validation"], "bundle_digest": bundle["bundle_digest"],
                          "report_digest": bundle["report_digest"]}
            if self.local is not None:
                baseline_ref = self.local.baseline_ref(self.baseline.commit)
                self.local.fetch_baseline(root, baseline_ref, expected=self.baseline.commit)
            else:
                repository.fetch_execution(root, source.ref, expected=source.commit)
            existing = self._existing_release(root, ref, version, acceptance, staged, candidate)
            if existing is not None:
                return existing
            if repository.tip(root, branch) != self.baseline.commit:
                raise ValueError(f"{branch} differs from the experiment baseline. Review the changes and rerun before publishing.")
            next_tag = repository.next_version(root)
            if version != next_tag:
                raise ValueError(f"Use the next repository-wide release tag {next_tag}")
            origin = {**staged.manifest["origin"], "stage": "released", "version": version,
                      "candidate_commit": staged.commit, "baseline_ref": branch, "branch": repository.branch,
                      "acceptance": acceptance}
            manifest = {**staged.manifest, "origin": origin}
            released = repository.create_commit(root, self.baseline, manifest, staged.files, title=message)
            try:
                repository.push_release(root, released, manifest)
            except InfrastructureError as error:
                # A transport error may follow a successful atomic update. Never rebase a stale tree.
                existing = self._existing_release(root, ref, version, acceptance, staged, candidate)
                if existing is not None:
                    return existing
                if repository.tip(root, branch) != self.baseline.commit:
                    raise ValueError(f"{branch} advanced during publication. Review changes and rerun.") from error
                raise
            return GitDelivery(released, digest(manifest), ref)
