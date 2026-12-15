"""Read a versioned experiment and observe the registered business deployment."""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

from rsi_platform.application.bootstrap.platform import (
    BUDGET_FIELDS,
    CAPTURE_FIELDS,
    VALIDATION_FIELDS,
    PlatformConfig,
    load_platform_config,
    reference,
    table,
)
from rsi_platform.integrations.benchmarks.registration import BENCHMARK_FIELDS, BENCHMARK_REGISTRATION
from rsi_platform.integrations.businesses.registry import business_endpoint
from rsi_platform.integrations.harnesses.bundle import BUNDLE_PROTOCOL
from rsi_platform.integrations.harnesses.runtimes import catalog_revision
from rsi_platform.integrations.optimizers.registry import resolve_author
from rsi_platform.protocols.model import digest
from rsi_platform.protocols.validation import check_fields, positive, required_text

EXPERIMENT_SCHEMA = "rsi.experiment.v1"
BUSINESS_FIELDS = {"agent_id", "deployment_revision", "default_slot", "connection", "slots"}
WORKER_FIELDS = {"mode", "url", "model", "token_env", "timeout_seconds", "model_options", "proposal_file"}


@dataclass(frozen=True)
class ExperimentInput:
    path: Path
    original: str
    data: dict
    config_digest: str
    registrations: dict
    facts: dict | None = None
    platform: PlatformConfig | None = None
    target: str | None = None


def _registration(root: Path, kind: str, identity: str, schema: str, *, optional: bool = False) -> dict:
    name, version = reference(identity)
    path = root / kind / name / f"{version}.toml"
    if optional and not path.exists():
        return {}
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    if (data.get("schema"), data.get("id"), data.get("version")) != (schema, name, version):
        raise ValueError(f"Registration identity does not match {path}")
    return data


def read_experiment(path: Path, *, platform_config: Path | None = None, recorded_platform: Path | None = None,
                    legacy_registry: bool = False) -> ExperimentInput:
    path = path.resolve()
    original = path.read_text(encoding="utf-8")
    data = tomllib.loads(original)
    signature = digest(data)
    if "schema" not in data:
        return ExperimentInput(path, original, data, signature, {})
    if data.get("schema") != EXPERIMENT_SCHEMA or data.keys() - {
        "schema", "business", "benchmark", "optimizer", "worker", "slot", "target", "targets", "parameters", "budget",
        "validation", "baseline", "expected_runtime", "capture",
    }:
        raise ValueError(f"Unsupported experiment schema or fields: {path}")
    platform = None if legacy_registry and platform_config is None else load_platform_config(
        platform_config, recorded=recorded_platform)
    business_ref = required_text(data, "business")
    benchmark_ref = required_text(data, "benchmark")
    optimizer_ref = required_text(data, "optimizer")
    defaults = platform.defaults if platform else {}
    worker_ref = required_text(data if "worker" in data else defaults, "worker")
    if platform is None:
        root = Path(os.environ.get("RSI_CONFIG_ROOT", path.parent.parent)).expanduser().resolve()
        deployment = _registration(root, "businesses", business_ref, "rsi.business-registration.v1")
        worker = _registration(root, "workers", worker_ref, "rsi.worker-registration.v1")
        benchmark_entry = _registration(root, "benchmarks", benchmark_ref, BENCHMARK_REGISTRATION, optional=True)
        worker_directory = root / "workers" / reference(worker_ref)[0]
    else:
        deployment = platform.entry("businesses", business_ref, BUSINESS_FIELDS)
        worker = platform.entry("workers", worker_ref, WORKER_FIELDS)
        benchmark_entry = platform.entry("benchmarks", benchmark_ref, BENCHMARK_FIELDS)
        worker_directory = platform.path.parent
    benchmark_id, benchmark_version = reference(benchmark_ref)
    name, optimizer_version = reference(optimizer_ref)

    # A registration's selected platform adapter version pins the author commit.
    author = resolve_author(name, version=optimizer_version)
    target = required_text(data, "target") if "target" in data else None
    if target is not None and (author.target_limit != 1 or "targets" in data):
        raise ValueError("Use target only for a single-target optimizer, without [[targets]]")

    slot = required_text(data, "slot") if "slot" in data else required_text(deployment, "default_slot")
    slots = deployment.get("slots", {})
    slot_data = slots.get(slot) if isinstance(slots, dict) else None
    if not isinstance(slot_data, dict):
        raise ValueError(f"{business_ref} has no Harness slot {slot}")
    business = table(deployment, "connection", {"adapter", "base_url", "token_env", "timeout_seconds", "poll_seconds",
                                                  "options"}).copy()
    business["adapter"] = business.get("adapter", "http@v1")
    reference(business["adapter"])
    business["url"] = required_text(slot_data, "base_url") if "base_url" in slot_data else required_text(business, "base_url")
    business.pop("base_url", None)
    business.update(agent_id=required_text(deployment, "agent_id"),
                    revision=required_text(deployment, "deployment_revision"))
    if platform is None:
        git = {key: required_text(slot_data, key) for key in ("harness_id", "repository")}
        repository_registration = None
    else:
        git, repository_registration = _harness_repository(platform, slot_data, business["agent_id"])
    facts = business_endpoint(business).capabilities(positive(business.get("timeout_seconds", 60), "business.timeout_seconds"))
    observed = facts.get("runtime")
    if not isinstance(observed, dict):
        raise ValueError("Business capabilities must include a runtime object")
    check_fields(observed, {"agent_id": business["agent_id"], "business_revision": business["revision"]})
    family, version = (required_text(observed, key) for key in ("family", "runtime_version"))
    for assertion in (slot_data.get("expected_runtime"), data.get("expected_runtime")):
        if assertion is not None and reference(assertion) != (family, version):
            raise ValueError(f"Business Runtime is {family}@{version}; expected {assertion}")
    if "source_trace_format" in slot_data:
        check_fields(facts, {"trace_format": slot_data["source_trace_format"]})
    runtime = {"id": required_text(observed, "runtime_id"), "family": family, "version": version, "slot": slot,
               "artifact_digest": required_text(observed, "artifact_digest"), "protocol": BUNDLE_PROTOCOL,
               "catalog_revision": catalog_revision(family, version), "allowed_operations": ["edit_native_resources"]}
    baseline = table(data, "baseline", {"commit", "tag"})
    if "commit" in baseline:
        git["baseline_commit"] = required_text(baseline, "commit")
    if "tag" in baseline:
        tag = required_text(baseline, "tag")
        git["baseline"] = tag if tag.startswith("refs/tags/") else f"refs/tags/harness/{business['agent_id']}/{git['harness_id']}/{tag}"
    if "tag" in baseline and "commit" in baseline:
        raise ValueError("Select a baseline commit or tag")
    benchmark = {"benchmark_id": benchmark_id, "version": benchmark_version}
    if "expected_package_digest" in benchmark_entry:
        benchmark["package_digest"] = required_text(benchmark_entry, "expected_package_digest")
    if "grader" in benchmark_entry:
        remote = table(benchmark_entry, "grader", {"adapter", "base_url", "token_env", "timeout_seconds", "poll_seconds"}).copy()
        if remote.pop("adapter", "http@v1") != "http@v1":
            raise ValueError("Unknown Benchmark grading adapter")
        remote["url"] = required_text(remote, "base_url")
        del remote["base_url"]
        benchmark["grader"] = remote

    params = data.get("parameters", {})
    if not isinstance(params, dict):
        raise ValueError("parameters must be a table")
    if platform is None:
        params = {"source_archive": str(root / "optimizer-sources" / name / f"{optimizer_version}.tar.gz"), **params}
    else:
        if params.keys() & {"source_archive", "sandbox_image"}:
            raise ValueError("Register source_archive and sandbox_image in platform.toml optimizer_artifacts")
        artifacts = platform.optimizer_artifacts(optimizer_ref)
        if author.image is not None and "sandbox_image" in artifacts:
            raise ValueError(f"{optimizer_ref} pins its sandbox image in the optimizer release")
        params = {**artifacts, **params}
    selections = []
    for row in data.get("targets", []):
        if not isinstance(row, dict) or row.keys() - {"id", "path", "component", "operation", "projection", "writable"}:
            raise ValueError("Invalid experiment target")
        operation = required_text(row, "operation")
        if operation not in {"replace_text", "replace_skill_body", "create_text_file"}:
            raise ValueError(f"Unknown target operation: {operation}")
        # The native projection checks the resolved operation too.
        selections.append({key: value for key, value in row.items() if key != "operation"}
                          | ({"create": True} if operation == "create_text_file" else {}))
    budget = defaults.get("budget", {}) | table(data, "budget", BUDGET_FIELDS)
    validation = defaults.get("validation", {}) | table(data, "validation", VALIDATION_FIELDS)
    budget.update({f"validation_{key}": value for key, value in validation.items()})
    capture = defaults.get("capture", {}) | table(data, "capture", CAPTURE_FIELDS)
    worker_settings = {key: value for key, value in worker.items() if key not in {"schema", "id", "version"}}
    if "proposal_file" in worker_settings:
        proposal = Path(required_text(worker_settings, "proposal_file")).expanduser()
        worker_settings["proposal_file"] = str((worker_directory / proposal).resolve())
    business_config = deployment
    scoring_config = benchmark_entry
    worker_config = worker
    if platform is not None:
        business_config = {"connection": business, "slot": slot, "harness_id": git["harness_id"],
                           **{key: slot_data[key] for key in ("expected_runtime", "source_trace_format") if key in slot_data}}
        scoring_config = benchmark.get("grader")
        worker_config = {key: value for key, value in worker_settings.items() if key != "proposal_file"}
    registrations = {
        "business": {"ref": business_ref, "digest": digest(business_config), "capabilities_digest": digest(
            {key: value for key, value in facts.items() if key != "active_harness"})},
        "benchmark": {"ref": benchmark_ref, "digest": digest(scoring_config) if scoring_config else None},
        "optimizer": {"ref": optimizer_ref},
        "worker": {"ref": worker_ref, "digest": digest(worker_config)},
        "target_operations": [row["operation"] for row in data.get("targets", [])],
    }
    if repository_registration is not None:
        registrations["harness_repository"] = repository_registration
    legacy = {"business": business, "runtime": runtime, "git": git, "algorithm": {
        "name": name, "commit": author.commit, "version": author.version, "parameters": params},
        "benchmark": benchmark, "worker": worker_settings,
        "optimization": {"targets": selections}, "budget": budget, "capture": capture}
    return ExperimentInput(path, original, legacy, signature, registrations, facts, platform, target)


def _harness_repository(platform: PlatformConfig, slot: dict, agent_id: str) -> tuple[dict, dict]:
    fields = {"base_url", "harness_repository", "harness_id", "expected_runtime", "source_trace_format"}
    if slot.keys() - fields:
        raise ValueError("Invalid platform business slot. Reference a harness_repository registration")
    identity = required_text(slot, "harness_repository")
    harness_id = required_text(slot, "harness_id")
    entry = platform.entry("harness_repositories", identity, {"repository", "allowed_namespaces"})
    namespace = f"{agent_id}/{harness_id}"
    allowed = entry.get("allowed_namespaces")
    if not isinstance(allowed, list) or not all(isinstance(item, str) for item in allowed) or namespace not in allowed:
        raise ValueError(f"{identity} does not allow Harness namespace {namespace}")
    address = required_text(entry, "repository")
    return {"harness_id": harness_id, "repository": address}, {
        "ref": identity, "digest": digest({"repository": address, "namespace": namespace}),
    }
