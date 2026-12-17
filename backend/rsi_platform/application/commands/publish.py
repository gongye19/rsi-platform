"""Publish an accepted candidate from its run directory."""
from __future__ import annotations

import json
from pathlib import Path

from rsi_platform.application.experiments.lock import LOCK_FILE, VALIDATION_REPORT, load_lock, verify_bundle_lock
from rsi_platform.application.releases.bundles import accepted_candidate
from rsi_platform.application.releases.versions import GitHarness
from rsi_platform.application.setup.baseline import open_local_baseline
from rsi_platform.infrastructure.artifacts import verify_archive
from rsi_platform.integrations.harnesses.repository import HarnessRepository
from rsi_platform.protocols.diagnostics import step
from rsi_platform.protocols.model import digest
from rsi_platform.protocols.validation import required_text


def _verify_report(run: Path, bundle: dict, candidate_id: str) -> dict:
    report = json.loads((run / VALIDATION_REPORT).read_bytes())
    if (digest(report) != bundle["report_digest"] or report.get("state") != "accepted"
            or report.get("candidate_id") != candidate_id
            or report.get("lock_digest") != bundle.get("lock_digest")):
        raise ValueError("Publishing requires the original accepted validation report")
    return report


@step("校验发布记录", "确认实验已通过验收，原始锁、报告和归档完整。")
def publish_run(run: Path, version: str, message: str | None = None) -> dict:
    """Publish from the experiment lock, so a later registry change cannot redirect the release."""
    run = run.resolve()
    lock = load_lock(run / LOCK_FILE)
    if lock.get("workflow") == "evidence":
        raise ValueError("An evidence proposal requires Benchmark acceptance before formal publication")
    bundle = json.loads((run / "harness-bundle.json").read_bytes())
    candidate = accepted_candidate(bundle)
    verify_bundle_lock(bundle, lock)
    report = _verify_report(run, bundle, candidate.id)
    if lock.get("execution", {}).get("archive_required"):
        verify_archive(run, lock["lock_digest"], bundle["git_candidate"], report["run_id"])
    git = lock["harness"]["git"]
    commit = required_text(git, "baseline_commit")
    artifact = candidate.native["runtime_lock"]["artifact_digest"]
    remote = HarnessRepository(required_text(lock["harness"], "repository"), git["business_id"], git["harness_id"], artifact,
                               branch=lock["harness"].get("branch", "work"))
    local, baseline = open_local_baseline(run / "harness.git", remote, commit)
    source = GitHarness(remote, baseline, required_text(lock["harness"], "baseline_ref"), local=local)
    with step("发布 Harness", "检查远端分支是否已前移、tag 序号和仓库写权限。"):
        delivery = source.publish(bundle, version, message=message)
    return {"state": "released", "version": version, **source.identity, **delivery.reference(candidate.id)}
