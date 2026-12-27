"""Read a versioned experiment and resolve the registrations it references."""
from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

from rsi_platform.application.setup.platform import (
    BUDGET_FIELDS,
    CAPTURE_FIELDS,
    VALIDATION_FIELDS,
    PlatformConfig,
    load_platform_config,
    reference,
    table,
)
from rsi_platform.integrations.benchmarks.registration import BENCHMARK_FIELDS
from rsi_platform.integrations.benchmarks.workflow import review_filter
from rsi_platform.integrations.harnesses.bundle import BUNDLE_OPERATION
from rsi_platform.integrations.harnesses.git_manifest import work_branch
from rsi_platform.integrations.harnesses.native_files import MAX_FILES
from rsi_platform.integrations.inputs import InputSnapshot, load_input_snapshot, restore_input_snapshot
from rsi_platform.integrations.optimizers.manifests import OptimizerManifest, resolve_optimizer
from rsi_platform.protocols.diagnostics import step
from rsi_platform.protocols.model import digest
from rsi_platform.protocols.validation import HEX, required_text

EXPERIMENT_SCHEMA = "rsi.experiment.v1"
EXPERIMENT_FIELDS = {"schema", "business", "benchmark", "optimizer", "worker", "slot", "components", "target", "targets", "parameters",
                     "skills", "skill_slots", "budget", "validation", "baseline", "baseline_digest", "expected_runtime",
                     "capture", "evidence", "source_version_id", "review_status", "reviewed_only", "case_revisions", "validation_case_ids"}
BUSINESS_FIELDS = {"agent_id", "deployment_revision", "benchmark", "default_slot", "connection", "slots"}
REFLECTION_FIELDS = {"mode", "url", "model", "model_version", "token_env", "timeout_seconds", "model_options", "proposal_file"}


@dataclass(frozen=True)
class EditTarget:
    operation: str
    resource: dict
    description: str | None = None

    def selection(self) -> dict:
        result = self.resource.copy()
        if self.operation in {"create_text_file", "create_native_file"}:
            result["create"] = True
        if self.operation == "delete_native_file":
            result["delete"] = True
        return result


@dataclass(frozen=True)
class ExperimentInput:
    path: Path
    original: str
    config_digest: str
    business: dict
    slot: str
    runtime_assertions: tuple[tuple[str, str], ...]
    source_trace_format: str | None
    runtime_id: str | None
    git: dict
    optimizer: OptimizerManifest
    benchmark: dict | None
    reflection_model: dict
    parameters: dict
    budget: dict
    capture: dict
    components: tuple[str, ...]
    skill_slots: int
    targets: tuple[EditTarget, ...]
    target: str | None
    baseline_digest: str | None
    registrations: dict
    platform: PlatformConfig
    inputs: tuple[InputSnapshot, ...]


def _select(data: dict, key: str, choices: dict, *, fallback: str | None = None) -> str:
    if key in data:
        return required_text(data, key)
    if fallback is not None:
        return fallback
    if not isinstance(choices, dict) or len(choices) != 1:
        raise ValueError(f"Specify {key} explicitly unless exactly one option is registered")
    return next(iter(choices))


def _select_benchmark(platform: PlatformConfig, data: dict, deployment: dict, optimizer: OptimizerManifest) -> str | None:
    if optimizer.benchmark_adapter is None:
        if "benchmark" in data:
            raise ValueError(f"{optimizer.name}@{optimizer.version} does not accept a Benchmark")
        return None
    source = data if "benchmark" in data else deployment
    if "benchmark" not in source:
        raise ValueError(f"{optimizer.name}@{optimizer.version} requires a Benchmark. "
                         "请在平台的业务登记或实验顶层设置 benchmark")
    return platform.resolve_ref("benchmarks", required_text(source, "benchmark"))


@step("读取配置", "检查实验和平台 TOML 路径、字段及登记名。默认读取 configs/experiment.toml 和 configs/platform.toml。")
def read_experiment(path: Path, *, platform_config: Path | None = None, recorded_platform: Path | None = None,
                    archived_inputs: tuple[Path, list[dict]] | None = None) -> ExperimentInput:
    path = path.resolve()
    if not path.exists() and path == Path("configs/experiment.toml").resolve():
        raise FileNotFoundError(f"缺少 {path}。请从 configs/experiments/ 按算法、算法版本和 Harness 版本选择模板，"
                                "复制为 configs/experiment.toml，或指定实验文件。")
    original = path.read_text(encoding="utf-8")
    try:
        data = tomllib.loads(original)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"{path}: {exc}") from exc
    if data.get("schema", EXPERIMENT_SCHEMA) != EXPERIMENT_SCHEMA:
        raise ValueError(f'{path}: an experiment requires schema = "{EXPERIMENT_SCHEMA}"')
    if unknown := data.keys() - EXPERIMENT_FIELDS:
        raise ValueError(f"{path}: unknown experiment fields: {', '.join(sorted(unknown))}")
    # Keep automatic all-resource selection for existing v1 files only.
    if "schema" not in data and not {"components", "skills", "skill_slots", "target", "targets"} & data.keys():
        raise ValueError('请指定优化范围，例如 components = ["system_prompt"] 或 skills = "existing"')
    platform = load_platform_config(platform_config, recorded=recorded_platform)
    if platform is None:
        raise ValueError("No platform configuration. 请复制 configs/platform.example.toml "
                         "为 configs/platform.toml 并填写，或设置 RSI_CONFIG")
    defaults = platform.defaults
    business_ref = platform.resolve_ref("businesses", _select(data, "business", platform.entries["businesses"]))
    deployment = platform.entry("businesses", business_ref, BUSINESS_FIELDS)
    worker = _select(data, "worker", platform.entries["workers"], fallback=defaults.get("worker"))
    reflection_ref = platform.resolve_ref("workers", worker)
    reflection_model = dict(platform.entry("workers", reflection_ref, REFLECTION_FIELDS))
    if "proposal_file" in reflection_model and "mode" not in reflection_model:
        raise ValueError("A worker with proposal_file requires an explicit fixture mode")
    reflection_model.setdefault("mode", "chat-completions")

    # The selected platform version of an optimizer pins its upstream commit.
    selected = required_text(data, "optimizer")
    name, optimizer_version = reference(selected) if "@" in selected else (selected, None)
    optimizer = resolve_optimizer(name, version=optimizer_version)
    optimizer_ref = f"{optimizer.name}@{optimizer.version}"
    benchmark_ref = _select_benchmark(platform, data, deployment, optimizer)
    benchmark = _benchmark_settings(platform, benchmark_ref)
    if benchmark and benchmark["version"] == "workflow":
        version_id = data.get("source_version_id")
        if type(version_id) is not int or not 0 < version_id < 2**63:
            raise ValueError("Set source_version_id to one positive integer for @workflow")
        if "grader" in benchmark:
            raise ValueError("@workflow uses the local frozen rubric. Remove the HTTP grader configuration")
        benchmark["source_version_id"] = version_id
        benchmark["review_status"] = review_filter(data)
        if "case_revisions" in data:
            if not isinstance(data["case_revisions"], dict) or not data["case_revisions"]:
                raise ValueError("case_revisions must be a nonempty table")
            benchmark["case_revisions"] = data["case_revisions"]
        if "validation_case_ids" in data:
            val = data["validation_case_ids"]
            if (not isinstance(val, list) or not val
                    or any(not isinstance(v, str) or not v.strip() for v in val) or len(set(val)) != len(val)):
                raise ValueError("validation_case_ids must contain distinct nonempty case IDs")
            benchmark["validation_case_ids"] = sorted(val)
    elif {"source_version_id", "review_status", "reviewed_only", "case_revisions", "validation_case_ids"} & data.keys():
        raise ValueError("source_version_id, review_status, case_revisions and validation_case_ids require an @workflow Benchmark")
    if archived_inputs is None:
        with step("读取实验输入", "检查 evidence 注册名、文件格式、路径和版本。"):
            inputs = _experiment_inputs(data.get("evidence", []), platform, optimizer, business_ref)
    else:
        directory, identities = archived_inputs
        inputs = tuple(restore_input_snapshot(identity, directory) for identity in identities)
    components, skill_slots = _edit_scope(data)
    target = required_text(data, "target") if "target" in data else None
    if target is not None and (optimizer.target_limit != 1 or "targets" in data):
        raise ValueError("Use target only for a single-target optimizer, without [[targets]]")

    baseline_digest = data.get("baseline_digest")
    if baseline_digest is not None and (not isinstance(baseline_digest, str) or not HEX.fullmatch(baseline_digest)
                                        or not (data.get("targets") or target or components or skill_slots)):
        raise ValueError("baseline_digest requires an explicit target and the SHA-256 from rsi discover")
    slots = deployment.get("slots", {})
    default_slot = required_text(deployment, "default_slot") if "default_slot" in deployment else None
    slot = _select(data, "slot", slots, fallback=default_slot)
    slot_data = slots.get(slot) if isinstance(slots, dict) else None
    if not isinstance(slot_data, dict):
        raise ValueError(f"{business_ref} has no Harness slot {slot}")
    business = _business_connection(deployment, slot_data, uses_benchmark=benchmark_ref is not None)
    git, repository_registration = _harness_repository(platform, slot_data, business["agent_id"], slot)
    runtime_assertions = tuple(reference(value) for value in
                               (slot_data.get("expected_runtime"), data.get("expected_runtime"))
                               if value is not None)
    _apply_baseline(data, git)
    recorded_reflection = {key: value for key, value in reflection_model.items() if key != "proposal_file"}
    if "proposal_file" in reflection_model:
        proposal = Path(required_text(reflection_model, "proposal_file")).expanduser()
        reflection_model["proposal_file"] = str((platform.path.parent / proposal).resolve())
    recorded_business = {"connection": business, "slot": slot, "harness_id": git["harness_id"],
                         **{key: slot_data[key] for key in ("expected_runtime", "source_trace_format", "runtime_id", "artifact_digest")
                            if key in slot_data}}
    registrations = {
        "business": {"ref": business_ref, "digest": digest(recorded_business)},
        "optimizer": {"ref": optimizer_ref},
        "worker": {"ref": reflection_ref, "digest": digest(recorded_reflection)},
        "harness_repository": repository_registration,
    }
    if benchmark is not None:
        grader = benchmark.get("grader")
        registrations["benchmark"] = {"ref": benchmark_ref, "digest": digest(grader) if grader else None}
    return ExperimentInput(
        path=path, original=original, config_digest=digest(data), business=business, slot=slot,
        runtime_assertions=runtime_assertions, source_trace_format=slot_data.get("source_trace_format"),
        runtime_id=required_text(slot_data, "runtime_id") if "runtime_id" in slot_data else None,
        git=git, optimizer=optimizer, benchmark=benchmark, reflection_model=reflection_model,
        parameters=_optimizer_parameters(data.get("parameters", {}), platform, optimizer_ref, optimizer),
        budget=_run_budget(defaults, data, uses_benchmark=benchmark is not None),
        capture=defaults.get("capture", {}) | table(data, "capture", CAPTURE_FIELDS),
        components=components, skill_slots=skill_slots,
        targets=_edit_targets(data.get("targets"), native=optimizer.operation == BUNDLE_OPERATION),
        target=target, baseline_digest=baseline_digest, registrations=registrations, platform=platform, inputs=inputs,
    )


def _business_connection(deployment: dict, slot: dict, *, uses_benchmark: bool) -> dict:
    business = table(deployment, "connection", {"adapter", "base_url", "token_env", "timeout_seconds", "poll_seconds",
                                                  "options"}).copy()
    business["adapter"] = business.get("adapter", "http@v1")
    reference(business["adapter"])
    if uses_benchmark or "base_url" in slot or "base_url" in business:
        business["url"] = required_text(slot if "base_url" in slot else business, "base_url")
    business.pop("base_url", None)
    business.update(agent_id=required_text(deployment, "agent_id"),
                    revision=required_text(deployment, "deployment_revision"))
    return business


def _apply_baseline(data: dict, git: dict) -> None:
    baseline = table(data, "baseline", {"commit", "tag"})
    if "commit" in baseline:
        git["baseline_commit"] = required_text(baseline, "commit")
    if "tag" in baseline:
        tag = required_text(baseline, "tag")
        git["baseline"] = tag if tag.startswith("refs/tags/") else f"refs/tags/{tag}"
    if "tag" in baseline and "commit" in baseline:
        raise ValueError("Select a baseline commit or tag")


def _optimizer_parameters(params, platform: PlatformConfig, optimizer_ref: str, optimizer: OptimizerManifest) -> dict:
    if not isinstance(params, dict):
        raise ValueError("parameters must be a table")
    if params.keys() & {"source_archive", "sandbox_image"}:
        raise ValueError("Register source_archive and sandbox_image in [[artifact]] in platform.toml")
    artifacts = platform.optimizer_artifacts(optimizer_ref)
    if optimizer.image is not None and "sandbox_image" in artifacts:
        raise ValueError(f"{optimizer_ref} pins its sandbox image in the optimizer release")
    return {**artifacts, **params}


def _benchmark_settings(platform: PlatformConfig, benchmark_ref: str | None) -> dict | None:
    if benchmark_ref is None:
        return None
    entry = platform.entry("benchmarks", benchmark_ref, BENCHMARK_FIELDS)
    benchmark_id, version = reference(benchmark_ref)
    settings: dict = {"benchmark_id": benchmark_id, "version": version}
    if "expected_package_digest" in entry:
        settings["package_digest"] = required_text(entry, "expected_package_digest")
    if "grader" in entry:
        remote = table(entry, "grader", {"adapter", "base_url", "token_env", "timeout_seconds", "poll_seconds"}).copy()
        if remote.pop("adapter", "http@v1") != "http@v1":
            raise ValueError("Unknown Benchmark grading adapter")
        remote["url"] = required_text(remote, "base_url")
        del remote["base_url"]
        settings["grader"] = remote
    return settings


def _edit_scope(data: dict) -> tuple[tuple[str, ...], int]:
    """Lower the three Skill modes to existing component selection and a creation limit."""
    if {"components", "skills", "skill_slots"} & data.keys() and {"targets", "target"} & data.keys():
        raise ValueError("Choose components and skills or explicit targets, not both")
    components = data.get("components", [])
    if "components" in data and (not isinstance(components, list) or not components
                                 or not all(isinstance(name, str) and name.strip() for name in components)
                                 or len(components) != len(set(components))):
        raise ValueError("components requires a nonempty list of unique names")
    mode = data.get("skills")
    if mode is not None:
        if mode not in ("existing", "new", "both"):
            raise ValueError('skills 请选择 "existing"、"new" 或 "both"')
        if "skills" in components:
            raise ValueError('请从 components 中移除 "skills"，由 skills 模式统一控制')
        if mode in ("existing", "both"):
            components = [*components, "skills"]
    slots = 0
    if mode in ("new", "both"):
        slots = data.get("skill_slots", 1)
        if type(slots) is not int or not 1 <= slots <= MAX_FILES:
            raise ValueError(f"skill_slots 必须是 1 到 {MAX_FILES} 之间的整数")
    elif "skill_slots" in data:
        raise ValueError('skill_slots 只适用于 skills = "new" 或 "both"')
    return tuple(components), slots


def _edit_targets(targets, *, native: bool) -> tuple[EditTarget, ...]:
    if targets is None:
        return ()
    if not isinstance(targets, list) or not targets:
        raise ValueError("targets must be a nonempty list. Omit it to allow automatic selection")
    selections = []
    target_fields = {"id", "path", "component", "projection", "writable"}
    if native:
        target_fields.add("choices")
    allowed = ({"replace_native_resource", "create_native_file", "delete_native_file"}
               if native else {"replace_text", "replace_skill_body", "create_text_file"})
    for row in targets:
        if not isinstance(row, dict):
            raise ValueError("Invalid experiment target")
        operation = required_text(row, "operation")
        if operation not in allowed:
            raise ValueError(f"Unknown target operation: {operation}")
        resource = row.copy()
        del resource["operation"]
        description = None
        if operation == "create_text_file" and row.get("component") == "skills":
            required_text(resource, "path")
            description = required_text(resource, "description").strip()
            del resource["description"]
            if resource.get("writable", True) is not True:
                raise ValueError("New Skill targets must be writable")
        if resource.keys() - target_fields:
            raise ValueError("Invalid experiment target")
        selections.append(EditTarget(operation, resource, description))
    return tuple(selections)


def _run_budget(defaults: dict, data: dict, *, uses_benchmark: bool) -> dict:
    budget = defaults.get("budget", {}) | table(data, "budget", BUDGET_FIELDS)
    if not uses_benchmark:
        if "validation" in data or data.get("budget", {}).keys() - {"max_proposals"}:
            raise ValueError("Archived evidence experiments use a proposal budget without trial or validation settings")
        budget = {key: value for key, value in budget.items() if key == "max_proposals"}
    else:
        validation = defaults.get("validation", {}) | table(data, "validation", VALIDATION_FIELDS)
        budget.update({f"validation_{key}": value for key, value in validation.items()})
    return budget


def _experiment_inputs(refs, platform, optimizer, business_ref):
    if not isinstance(refs, list) or not all(isinstance(item, str) for item in refs) or len(refs) != len(set(refs)):
        raise ValueError("Experiment evidence must be a list of unique id@version references")
    accepted = set(optimizer.required_inputs) | set(optimizer.optional_inputs)
    snapshots = []
    for ref in refs:
        entry = platform.entry("evidence", ref, {"kind", "source", "expected_digest", "business"})
        if "business" in entry and platform.resolve_ref("businesses", required_text(entry, "business")) != business_ref:
            raise ValueError(f"Evidence {ref} is registered for a different business")
        kind = required_text(entry, "kind")
        if kind not in accepted:
            raise ValueError(f"{optimizer.name}@{optimizer.version} does not accept {kind} evidence")
        snapshots.append(load_input_snapshot(ref, entry, platform.path.parent))
    if missing := set(optimizer.required_inputs) - {item.kind for item in snapshots}:
        raise ValueError(f"{optimizer.name}@{optimizer.version} is missing required evidence: {', '.join(sorted(missing))}")
    return tuple(snapshots)


def _harness_repository(platform: PlatformConfig, slot: dict, agent_id: str, slot_name: str) -> tuple[dict, dict]:
    fields = {"base_url", "branch", "harness_repository", "harness_id", "expected_runtime", "source_trace_format", "runtime_id",
              "artifact_digest"}
    if slot.keys() - fields:
        raise ValueError("Invalid platform business slot. Reference a harness_repository registration")
    identity = platform.resolve_ref("harness_repositories", required_text(slot, "harness_repository"))
    harness_id = required_text(slot, "harness_id") if "harness_id" in slot else slot_name
    entry = platform.entry("harness_repositories", identity, {"repository", "allowed_namespaces"})
    namespace = f"{agent_id}/{harness_id}"
    allowed = entry.get("allowed_namespaces")
    if not isinstance(allowed, list) or not all(isinstance(item, str) for item in allowed) or namespace not in allowed:
        raise ValueError(f"{identity} does not allow Harness namespace {namespace}")
    address = required_text(entry, "repository")
    config = {"harness_id": harness_id, "repository": address}
    if "branch" in slot:
        config["branch"] = work_branch(required_text(slot, "branch"))
    if "artifact_digest" in slot:
        artifact = required_text(slot, "artifact_digest")
        if not HEX.fullmatch(artifact):
            raise ValueError("Harness slot artifact_digest must be a lowercase SHA-256")
        config["artifact_digest"] = artifact
    return config, {
        "ref": identity, "digest": digest({"repository": address, "namespace": namespace, "branch": config.get("branch", "work")}),
    }
