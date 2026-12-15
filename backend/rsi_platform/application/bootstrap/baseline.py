"""Resolve the registered business runtime and freeze a Git Harness baseline."""
from __future__ import annotations

from pathlib import Path

from rsi_platform.infrastructure.git import HarnessRepository
from rsi_platform.integrations.businesses.registry import business_endpoint
from rsi_platform.application.bootstrap.registrations import read_experiment
from rsi_platform.integrations.businesses.ports import BusinessEndpoint
from rsi_platform.integrations.harnesses.activation import runtime_identity
from rsi_platform.integrations.harnesses.bundle import BUNDLE_PROTOCOL, bundle_lock
from rsi_platform.integrations.harnesses.inventory import indexed_resources, inventory_record
from rsi_platform.integrations.harnesses.selectors import checked_files
from rsi_platform.integrations.harnesses.git_manifest import OBJECT_ID
from rsi_platform.application.releases.versions import GitHarness
from rsi_platform.protocols.model import Binding, digest
from rsi_platform.protocols.validation import check_fields, positive, required_text


def registration(data: dict) -> tuple[dict, dict, Binding]:
    business, runtime = data["business"], data["runtime"]
    binding = Binding(required_text(business, "agent_id"), required_text(business, "revision"),
                      required_text(runtime, "id"), required_text(runtime, "family"), required_text(runtime, "version"),
                      required_text(runtime, "protocol"), required_text(runtime, "catalog_revision"), required_text(runtime, "slot"))
    return business, runtime, binding


def native_snapshot(endpoint: BusinessEndpoint, binding: Binding, artifact: str, timeout: float, evidence_stage: str) -> dict:
    snapshot = endpoint.capabilities(timeout)
    if not isinstance(snapshot, dict) or snapshot.get("runtime") != runtime_identity(binding, artifact):
        raise ValueError("Business runtime facts differ from the platform registration")
    check_fields(snapshot, {"evidence_stage": evidence_stage})
    baseline = snapshot.get("baseline")
    if not isinstance(baseline, dict):
        raise ValueError("Business response must supply a native baseline")
    files = checked_files(baseline.get("files"))
    if baseline.get("digest") != digest(files):
        raise ValueError("Native baseline digest does not match its files")
    return files


def git_capabilities(endpoint: BusinessEndpoint, timeout: float, binding: Binding, artifact: str, evidence_stage: str,
                     harness_id: str, observed: dict | None = None) -> dict:
    facts = endpoint.capabilities(timeout) if observed is None else observed
    check_fields(facts, {"runtime": runtime_identity(binding, artifact), "evidence_stage": evidence_stage,
                         "git_harness": {"business_id": binding.agent_id, "harness_id": harness_id}})
    return facts


def git_harness(data: dict, binding: Binding, artifact: str, *, facts: dict | None = None,
                frozen: dict | None = None, local_root: Path | None = None) -> GitHarness | None:
    config = data.get("git")
    if config is None:
        return None
    if binding.protocol != BUNDLE_PROTOCOL or not isinstance(config, dict):
        raise ValueError(f"Git harness source requires a [git] table and {BUNDLE_PROTOCOL}")
    if frozen is not None and not isinstance(frozen, dict):
        raise ValueError("Invalid frozen Git harness baseline")
    repository = HarnessRepository(required_text(config, "repository"), binding.agent_id, required_text(config, "harness_id"))
    commit = config.get("baseline_commit")
    if commit is not None and (not isinstance(commit, str) or not OBJECT_ID.fullmatch(commit)):
        raise ValueError("Git baseline_commit must be a full commit ID")
    if "baseline" in config:
        ref = required_text(config, "baseline")
    elif commit is not None:
        ref = commit
    else:
        if frozen is not None:
            commit = frozen.get("baseline_commit")
        else:
            active = (facts or {}).get("active_harness")
            commit = active.get("git_commit") if isinstance(active, dict) else None
        if not isinstance(commit, str) or not OBJECT_ID.fullmatch(commit):
            raise ValueError("Expected a full Git commit in the frozen baseline" if frozen is not None else
                             "Business did not report active_harness.git_commit as a full Git commit. "
                             "Activate a harness or set [git].baseline explicitly.")
        ref = commit
    if ref.startswith("refs/heads/") and commit is None:
        raise ValueError("Pin baseline_commit when the Git baseline is a branch")
    if local_root is None:
        baseline = repository.load(ref, expected=commit, baseline=True)
        local = None
    else:
        if not (local_root / "HEAD").is_file() or frozen is None:
            raise ValueError("The original local experiment repository is required")
        local = HarnessRepository(str(local_root.resolve()), binding.agent_id, repository.harness_id)
        pinned = required_text(frozen, "baseline_commit")
        baseline = local.load(local.baseline_ref(pinned), expected=pinned, baseline=True)
    if (baseline.manifest["runtime"] != {"family": binding.family, "version": binding.runtime_version, "artifact_digest": artifact}
            or baseline.manifest["origin"]["stage"] not in {"baseline", "released"}):
        raise ValueError("Git baseline must be an initial or released harness for the locked runtime")
    source = GitHarness(repository, baseline, ref, transport=config.get("transport", "bundle"), local=local)
    if frozen is not None and source.identity != frozen:
        raise ValueError("Git harness does not match the experiment's frozen baseline")
    return source


def git_inventory(source: GitHarness, binding: Binding):
    return indexed_resources(binding.family, binding.runtime_version, source.baseline.files, source.baseline.manifest["resources"])


def discover(path: Path, *, platform_config: Path | None = None) -> dict:
    experiment = read_experiment(path, platform_config=platform_config)
    data = experiment.data
    business, runtime, binding = registration(data)
    if binding.protocol != BUNDLE_PROTOCOL:
        raise ValueError(f"Discovery requires {BUNDLE_PROTOCOL}")
    artifact = required_text(runtime, "artifact_digest")
    bundle_lock(binding, artifact)
    config = data.get("git")
    facts = None
    if isinstance(config, dict) and "baseline" not in config and "baseline_commit" not in config:
        facts = git_capabilities(business_endpoint(business), positive(business.get("timeout_seconds", 60), "timeout_seconds"),
                                 binding, artifact, business.get("evidence_stage", "native"),
                                 required_text(config, "harness_id"), experiment.facts)
    source = git_harness(data, binding, artifact, facts=facts)
    if source is not None:
        return {**inventory_record(binding, source.baseline.files, resources=git_inventory(source, binding)),
                "git_harness": source.identity}
    raise ValueError("Component inventory requires a registered Git baseline")
