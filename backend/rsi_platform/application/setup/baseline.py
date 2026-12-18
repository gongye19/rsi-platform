"""Resolve the registered business runtime and freeze a Git Harness baseline."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TypeGuard

from rsi_platform.application.releases.versions import GitHarness
from rsi_platform.application.setup.registrations import ExperimentInput, read_experiment
from rsi_platform.infrastructure.progress import progress
from rsi_platform.integrations.businesses.ports import business_endpoint, BusinessEndpoint
from rsi_platform.integrations.harnesses.activation import runtime_identity
from rsi_platform.integrations.harnesses.bundle import BUNDLE_PROTOCOL, runtime_lock
from rsi_platform.integrations.harnesses.git_manifest import OBJECT_ID, GitSnapshot
from rsi_platform.integrations.harnesses.inventory import indexed_resources, inventory_record
from rsi_platform.integrations.harnesses.repository import HarnessRepository
from rsi_platform.integrations.harnesses.runtimes import catalog_revision
from rsi_platform.integrations.optimizers.compatibility import editable_resources
from rsi_platform.protocols.diagnostics import step
from rsi_platform.protocols.model import Binding
from rsi_platform.protocols.validation import check_fields, positive, required_text


def _full_commit(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and OBJECT_ID.fullmatch(value) is not None


def check_capabilities(capabilities: dict, binding: Binding, artifact: str, evidence_stage: str, harness_id: str) -> None:
    check_fields(capabilities, {"runtime": runtime_identity(binding, artifact), "evidence_stage": evidence_stage,
                         "git_harness": {"business_id": binding.agent_id, "harness_id": harness_id}},
                 what="Business capabilities")
    if "business_versions" in capabilities:
        _validate_business_versions(capabilities["business_versions"])
    active = capabilities.get("active_harness")
    if active is not None and not (isinstance(active, dict) and _full_commit(active.get("git_commit"))):
        raise ValueError("active_harness.git_commit must be a full Git commit")
    if active is not None and not isinstance(active.get("dirty", False), bool):
        raise ValueError("active_harness.dirty must be a boolean")
    if active and active.get("dirty"):
        raise ValueError("The active Harness has uncommitted changes. Commit and push or discard them before running.")


def _validate_business_versions(versions: dict) -> None:
    if not isinstance(versions, dict) or versions.keys() != {"code_commit", "data_version", "model"}:
        raise ValueError("business_versions requires code_commit, data_version and model")
    if not _full_commit(versions["code_commit"]):
        raise ValueError("business_versions.code_commit must be a full Git commit")
    if versions["data_version"] is not None:
        required_text(versions, "data_version")
    model = versions["model"]
    if not isinstance(model, dict) or "id" not in model or model.keys() - {"id", "version"}:
        raise ValueError("business_versions.model requires id and may include version")
    required_text(model, "id")
    if "version" in model:
        required_text(model, "version")


def _baseline_ref(config: dict, capabilities: dict, frozen: dict | None) -> tuple[str, str | None]:
    """Choose the Git ref to load and the exact commit it must resolve to, when one is pinned."""
    commit = config.get("baseline_commit")
    if commit is not None and not _full_commit(commit):
        raise ValueError("Git baseline_commit must be a full commit ID")
    if "baseline" in config:
        return required_text(config, "baseline"), commit
    if commit is not None:
        return commit, commit
    if frozen is not None:
        commit = frozen.get("baseline_commit")
        if not _full_commit(commit):
            raise ValueError("Expected a full Git commit in the frozen baseline")
        return commit, commit
    active = capabilities.get("active_harness")
    commit = active.get("git_commit") if isinstance(active, dict) else None
    if not _full_commit(commit):
        raise ValueError("Business did not report active_harness.git_commit as a full Git commit. "
                         "Activate a harness or set [baseline] explicitly.")
    return commit, commit


def open_local_baseline(local_root: Path, remote: HarnessRepository, commit: str) -> tuple[HarnessRepository, GitSnapshot]:
    """Open the candidate repository a finished run left behind and read the baseline it was seeded with."""
    if not (local_root / "HEAD").is_file():
        raise ValueError("The original local experiment repository is required")
    local = HarnessRepository(str(local_root.resolve()), remote.business_id, remote.harness_id, remote.artifact_digest, remote.branch)
    return local, local.load(local.baseline_ref(commit), expected=commit, baseline=True)


@step("读取 Harness 基线", "检查仓库读权限、分支、已推送的完整 SHA 和 harness.json。")
def load_git_harness(config: dict, business_id: str, *, capabilities: dict | None = None, frozen: dict | None = None,
                     local_root: Path | None = None) -> GitHarness:
    if frozen is not None and not isinstance(frozen, dict):
        raise ValueError("Invalid frozen Git harness baseline")
    registered = config.get("artifact_digest")
    runtime = (capabilities or {}).get("runtime")
    observed = runtime.get("artifact_digest") if isinstance(runtime, dict) else None
    if registered is not None and observed is not None and registered != observed:
        raise ValueError("Business runtime artifact_digest differs from the registered Harness slot")
    artifact = observed or registered or (frozen or {}).get("artifact_digest")
    repository = HarnessRepository(required_text(config, "repository"), business_id, required_text(config, "harness_id"), artifact,
                                   branch=config.get("branch", "work"))
    ref, commit = _baseline_ref(config, capabilities or {}, frozen)
    if local_root is None:
        baseline = repository.load(ref, expected=commit, baseline=True)
        local = None
    else:
        if frozen is None:
            raise ValueError("The original local experiment repository requires its frozen baseline")
        local, baseline = open_local_baseline(local_root, repository, required_text(frozen, "baseline_commit"))
    if baseline.manifest["origin"]["stage"] not in {"baseline", "released"}:
        raise ValueError("Git baseline must be an initial or released harness")
    if artifact is not None and baseline.manifest["runtime"]["artifact_digest"] != artifact:
        raise ValueError("Git baseline must match the locked runtime artifact_digest")
    source = GitHarness(repository, baseline, ref, local=local)
    if frozen is not None and source.identity != frozen:
        raise ValueError("Git harness does not match the experiment's frozen baseline")
    return source


def git_inventory(source: GitHarness, binding: Binding):
    return indexed_resources(binding.family, binding.runtime_version, source.baseline.files, source.baseline.manifest["resources"])


@dataclass(frozen=True)
class HarnessBaseline:
    binding: Binding
    artifact: str
    source: GitHarness
    endpoint: BusinessEndpoint | None
    capabilities: dict
    evidence_stage: str


@step("核对业务版本", "检查业务声明、运行时版本及已加载的 Harness 提交。")
def registered_harness(experiment: ExperimentInput, *, frozen=None, local_root=None) -> HarnessBaseline:
    business = experiment.business
    agent_id, revision = business["agent_id"], business["revision"]
    if experiment.benchmark is None:
        if not experiment.git.keys() & {"baseline", "baseline_commit"}:
            raise ValueError("Experiments from archived evidence require an explicit Git baseline tag or commit")
        source = load_git_harness(experiment.git, agent_id, frozen=frozen, local_root=local_root)
        runtime = source.baseline.manifest["runtime"]
        family, version, artifact = runtime["family"], runtime["version"], runtime["artifact_digest"]
        runtime_id = _archived_runtime_id(experiment, source, family, version)
        endpoint, capabilities, evidence_stage = None, {}, "native"
    else:
        source = None
        progress("读取业务能力和当前 Harness 版本")
        with step("连接业务服务", "检查业务的 url、token_env 和 GET /v1/capabilities。"):
            endpoint = business_endpoint(business)
            capabilities = endpoint.capabilities(positive(business.get("timeout_seconds", 60), "business.timeout_seconds"))
        runtime = capabilities.get("runtime")
        if not isinstance(runtime, dict):
            raise ValueError("Business capabilities must include a runtime object")
        check_fields(runtime, {"agent_id": agent_id, "business_revision": revision}, what="Business runtime")
        family, version = (required_text(runtime, key) for key in ("family", "runtime_version"))
        runtime_id, artifact = (required_text(runtime, key) for key in ("runtime_id", "artifact_digest"))
        if experiment.source_trace_format is not None:
            check_fields(capabilities, {"trace_format": experiment.source_trace_format}, what="Business capabilities")
        evidence_stage = business.get("evidence_stage", "native")
    if experiment.runtime_id is not None and runtime_id != experiment.runtime_id:
        raise ValueError(f"Observed Runtime ID {runtime_id} differs from registered {experiment.runtime_id}")
    for assertion in experiment.runtime_assertions:
        if assertion != (family, version):
            raise ValueError(f"Runtime is {family}@{version}; expected {assertion[0]}@{assertion[1]}")
    binding = Binding(agent_id, revision, runtime_id, family, version, BUNDLE_PROTOCOL,
                      catalog_revision(family, version), experiment.slot)
    runtime_lock(binding, artifact)
    if source is None:
        check_capabilities(capabilities, binding, artifact, evidence_stage, required_text(experiment.git, "harness_id"))
        progress("读取 Harness Git 基线并核对运行时")
        source = load_git_harness(experiment.git, agent_id, capabilities=capabilities, frozen=frozen, local_root=local_root)
        if source.baseline.manifest["runtime"] != {"family": family, "version": version, "artifact_digest": artifact}:
            raise ValueError("Git baseline must match the locked runtime")
    return HarnessBaseline(binding, artifact, source, endpoint, capabilities, evidence_stage)


def _archived_runtime_id(experiment, source, family, version):
    if experiment.runtime_id is not None:
        return experiment.runtime_id
    expected = {"agent_id": experiment.business["agent_id"], "business_revision": experiment.business["revision"],
                "family": family, "runtime_version": version, "slot": experiment.slot}
    baseline_candidate = source.baseline.manifest.get("candidate", {})
    bindings = [baseline_candidate.get("binding", {})]
    for snapshot in experiment.inputs:
        if snapshot.kind == "trace":
            for index in range(len(snapshot)):
                receipt = snapshot.item(index).get("receipt") or {}
                bindings.append(receipt.get("binding", {}))
    observed = {binding.get("runtime_id") for binding in bindings
                if all(binding.get(key) == value for key, value in expected.items())}
    if len(observed) == 1 and (runtime_id := next(iter(observed))):
        return runtime_id
    raise ValueError("Archived evidence requires one matching Runtime ID or an explicit runtime_id on the slot")


def discover(path: Path, *, platform_config: Path | None = None) -> dict:
    experiment = read_experiment(path, platform_config=platform_config)
    resolved = registered_harness(experiment)
    source, binding = resolved.source, resolved.binding
    resources = git_inventory(source, binding)
    editable = editable_resources(binding, resources, experiment.optimizer)
    inventory = inventory_record(binding, source.baseline.files, resources=resources)
    for items in inventory["components"].values():
        for item in items:
            item["editable"] = item["id"] in editable
    return {"optimizer": experiment.registrations["optimizer"]["ref"],
            "editable_components": sorted({resources[key].component for key in editable}),
            **inventory, "git_harness": source.identity}
