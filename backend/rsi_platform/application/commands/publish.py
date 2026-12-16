"""Publish an accepted candidate from its run directory."""
from __future__ import annotations

import json
from pathlib import Path

from rsi_platform.application.commands.experiment import verify_bundle_lock
from rsi_platform.application.experiments.lock import LOCK_FILE, load_lock
from rsi_platform.application.releases.bundles import accepted_candidate
from rsi_platform.application.releases.versions import GitHarness
from rsi_platform.integrations.harnesses.repository import HarnessRepository
from rsi_platform.integrations.benchmarks.contracts import VALIDATION_REPORT
from rsi_platform.protocols.model import digest
from rsi_platform.protocols.validation import required_text


def _verify_report(run: Path, bundle: dict, candidate_id: str) -> None:
    report = json.loads((run / VALIDATION_REPORT).read_bytes())
    if (digest(report) != bundle["report_digest"] or report.get("state") != "accepted"
            or report.get("candidate_id") != candidate_id
            or report.get("lock_digest") != bundle.get("lock_digest")):
        raise ValueError("Publishing requires the original accepted validation report")


def publish_run(run: Path, version: str) -> dict:
    """Publish from the experiment lock, so a later registry change cannot redirect the release."""
    run = run.resolve()
    lock = load_lock(run / LOCK_FILE)
    if lock.get("workflow") == "evidence":
        raise ValueError("An evidence proposal requires Benchmark acceptance before formal publication")
    bundle = json.loads((run / "harness-bundle.json").read_bytes())
    candidate = accepted_candidate(bundle)
    verify_bundle_lock(bundle, lock)
    _verify_report(run, bundle, candidate.id)
    git = lock["harness"]["git"]
    commit = required_text(git, "baseline_commit")
    artifact = candidate.native["runtime_lock"]["artifact_digest"]
    remote = HarnessRepository(required_text(lock["harness"], "repository"), git["business_id"], git["harness_id"], artifact)
    local_root = run / "harness.git"
    if not (local_root / "HEAD").is_file():
        raise ValueError("The original local experiment repository is required")
    local = HarnessRepository(str(local_root), remote.business_id, remote.harness_id, artifact)
    baseline = local.load(local.baseline_ref(commit), expected=commit, baseline=True)
    source = GitHarness(remote, baseline, required_text(lock["harness"], "baseline_ref"), local=local)
    delivery = source.publish(bundle, version)
    return {"state": "released", "version": version, **source.identity, **delivery.reference(candidate.id)}
