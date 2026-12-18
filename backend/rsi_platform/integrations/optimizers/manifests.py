"""Versioned optimizer declarations: what each may edit, on which runtimes, and its pinned source."""

import hashlib
import re
import tomllib
from dataclasses import asdict, dataclass
from importlib import import_module
from importlib.resources import files
from importlib.resources.abc import Traversable
from pathlib import Path

from rsi_platform.integrations.harnesses.bundle import BUNDLE_OPERATION
from rsi_platform.integrations.harnesses.runtimes import native_edit_source, specs_for, text_edits_for
from rsi_platform.integrations.harnesses.selectors import matches_selector, whole_agent_file
from rsi_platform.integrations.optimizers.benchmark import BenchmarkAdapter
from rsi_platform.protocols.model import digest
from rsi_platform.protocols.validation import HEX, IDENTIFIER

REPLACE_TEXT = "replace_text"
CREATE_TEXT_FILE = "create_text_file"
REPLACE_SKILL_BODY = "replace_skill_body"
REPLACE_NATIVE = "replace_native_resource"
CREATE_NATIVE = "create_native_file"
DELETE_NATIVE = "delete_native_file"
NATIVE_OPERATIONS = {REPLACE_NATIVE, CREATE_NATIVE, DELETE_NATIVE}
# How an optimizer works on a candidate: named text components, or a native worktree.
TEXT_OPERATION = "replace_native_resources"
OPERATIONS = {TEXT_OPERATION, BUNDLE_OPERATION}
CONTENT_ADDRESSED_IMAGE = re.compile(r"(?:[A-Za-z0-9./:_-]+@)?sha256:[0-9a-f]{64}")
TEXT_ROLES = {
    "prompt": {REPLACE_TEXT, CREATE_TEXT_FILE},
    "skill": {REPLACE_SKILL_BODY, CREATE_TEXT_FILE},
}


@dataclass(frozen=True)
class EditCapability:
    role: str
    value_type: str
    operations: tuple[str, ...]
    evidence: tuple[str, ...]

    def allows(self, role: str, value_type: str, operation: str, evidence: str) -> bool:
        return (role == self.role and value_type == self.value_type and operation in self.operations
                and evidence in self.evidence)


@dataclass(frozen=True)
class RuntimeRule:
    family: str
    versions: tuple[str, ...]
    component: str
    location: str
    operation: str
    status: str
    reference: str
    selector: tuple[str, ...] | None = None


@dataclass(frozen=True)
class OptimizerManifest:
    name: str
    id: str
    repository: str
    commit: str
    archive_sha256: str
    image: str | None
    entrypoint: str
    strategy: str
    operation: str
    edits: tuple[EditCapability, ...]
    benchmark_adapter: BenchmarkAdapter | None
    target_limit: int | None
    runtime_rules: tuple[RuntimeRule, ...]
    upstream_version: str | None
    version: str
    trace_formats: tuple[str, ...]
    trace_events: tuple[str, ...]
    trace_adapter: str
    exports: tuple[dict, ...]
    manifest_digest: str
    required_inputs: tuple[str, ...]
    optional_inputs: tuple[str, ...]
    evaluation_splits: tuple[str, ...]
    target_token_usage: bool
    score_agent_failures: bool

    def verify_source(self, path: Path) -> None:
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != self.archive_sha256:
                raise ValueError("Optimizer archive SHA-256 differs from the platform pin")

    @property
    def url(self) -> str:
        return self.repository.replace("github.com", "codeload.github.com") + "/tar.gz/" + self.commit

    @property
    def identity(self) -> dict:
        """The fields recorded in experiment locks. A field enters a lock only by being listed here."""
        identity = {key: getattr(self, key) for key in (
            "name", "id", "repository", "commit", "archive_sha256", "image", "entrypoint", "strategy", "operation",
            "target_limit")}
        identity["edits"] = [asdict(edit) for edit in self.edits]
        if self.benchmark_adapter is not None:
            identity["benchmark_adapter"] = self.benchmark_adapter.identity
        if self.required_inputs or self.optional_inputs:
            identity["evidence_inputs"] = {"required": self.required_inputs, "optional": self.optional_inputs}
        if self.upstream_version is not None:
            identity["upstream_version"] = self.upstream_version
        return {**identity, "roles": tuple(edit.role for edit in self.edits),
                "evidence": tuple(dict.fromkeys(kind for edit in self.edits for kind in edit.evidence)),
                "archive_url": self.url, "execution": "offline-docker-stdio"}

    @property
    def package(self) -> str:
        return f"{__package__}.plugins.{self.name}"

    def require_benchmark_adapter(self) -> BenchmarkAdapter:
        if self.benchmark_adapter is None:
            raise ValueError(f"{self.id} does not support Benchmark evaluation")
        return self.benchmark_adapter

    def guest_files(self) -> dict[str, Traversable]:
        """The exact guest files hashed for a lock and mounted by the sandbox."""
        return {
            self.entrypoint: files(self.package).joinpath("guest.py"),
            "guest_wire.py": files(__package__).joinpath("guest_wire.py"),
        }

    def host_strategy(self):
        return import_module(f"{self.package}.host").STRATEGY

    def component_trace(self):
        if self.benchmark_adapter is not None and self.benchmark_adapter.train_component_trace:
            return import_module(f"{self.package}.trace").component_feedback
        return None

    @property
    def registration(self) -> dict:
        root = files(__package__)
        plugin = files(self.package)
        projection = "native_projection.py" if self.operation == BUNDLE_OPERATION else "text_projection.py"
        guest = self.guest_files()
        code = [root.joinpath("host.py"), root.joinpath("benchmark.py"), root.joinpath("compatibility.py"),
                guest["guest_wire.py"], root.joinpath(projection)]
        # Runtime checks are part of native materialization and must stay pinned in experiment locks.
        native_families = {rule.family for rule in self.runtime_rules
                           if self.operation == BUNDLE_OPERATION
                           or (rule.component == "skills" and rule.operation == CREATE_TEXT_FILE)}
        for family in sorted(native_families):
            code.append(native_edit_source(family))
        code.extend((plugin.joinpath("host.py"), guest[self.entrypoint]))
        if (trace := plugin.joinpath("trace.py")).is_file():
            code.append(trace)
        return {"ref": f"{self.name}@{self.version}", "manifest_digest": self.manifest_digest,
                "implementation_digest": digest([hashlib.sha256(path.read_bytes()).hexdigest()
                                                  for path in code]),
                "compatibility_digest": digest([asdict(rule) for rule in self.runtime_rules]),
                "trace": {"adapter": self.trace_adapter, "formats": self.trace_formats, "events": self.trace_events}}


def _strings(value) -> tuple[str, ...]:
    if not isinstance(value, list) or not value or not all(isinstance(item, str) and item for item in value):
        raise ValueError("Expected a nonempty list of strings in the optimizer manifest")
    if len(set(value)) != len(value):
        raise ValueError("Duplicate values in the optimizer manifest")
    return tuple(value)


def _edit(row: dict) -> EditCapability:
    if row.keys() != {"role", "value_type", "operations", "evidence"}:
        raise ValueError("Invalid optimizer edit declaration")
    role, value_type = row["role"], row["value_type"]
    operations = _strings(row["operations"])
    if (not set(operations) <= TEXT_ROLES.get(role, set()) | NATIVE_OPERATIONS
            or value_type not in {"str", "bool", "int", "list", "dict"}
            or (set(operations) - NATIVE_OPERATIONS and value_type != "str")):
        raise ValueError(f"No platform adapter for {role}, {value_type}, {operations}")
    return EditCapability(role, value_type, operations, _strings(row["evidence"]))


def _runtime_rule(row: dict, edits: tuple[EditCapability, ...]) -> RuntimeRule:
    fields = {"family", "component", "location", "operation", "status", "reference"}
    if (not fields | {"versions"} <= row.keys() <= fields | {"versions", "selector"}
            or not all(isinstance(row[key], str) and row[key] for key in fields)
            or row["status"] not in {"verified", "blocked"}):
        raise ValueError("Invalid optimizer runtime rule")
    selector = row.get("selector")
    if selector is not None and (not isinstance(selector, list)
                                 or any(not isinstance(part, str) or not part for part in selector)):
        raise ValueError("Invalid selector in optimizer runtime rule")
    rule = RuntimeRule(**{**row, "versions": _strings(row["versions"]),
                          "selector": tuple(selector) if selector is not None else None})
    for version in rule.versions:
        if rule.operation in NATIVE_OPERATIONS:
            if not any(spec.component == rule.component and spec.location == rule.location
                       and (any(matches_selector(pattern, rule.selector) for pattern in spec.selectors) if rule.selector
                            else not spec.selectors or whole_agent_file(spec))
                       and (rule.operation == REPLACE_NATIVE or not rule.selector)
                       and any(rule.operation in edit.operations and spec.evidence in edit.evidence for edit in edits)
                       for spec in specs_for(rule.family, version)):
                raise ValueError(f"Optimizer runtime rule references an unsupported native edit in {version}")
            continue
        native = text_edits_for(rule.family, version)
        if not any(spec.component == rule.component and spec.location == rule.location
                   and (rule.selector or ()) in target.selectors
                   and (rule.operation != CREATE_TEXT_FILE or target.create)
                   and (rule.operation != REPLACE_SKILL_BODY or target.role == "skill")
                   and (rule.operation != REPLACE_TEXT or target.role == "prompt")
                   and any(edit.allows(target.role, "str", rule.operation, spec.evidence) for edit in edits)
                   for spec, target in native.items()):
            raise ValueError(f"Optimizer runtime rule references an unsupported edit in {rule.family} {version}")
    return rule


def _compatibility(plugin, version: str, edits: tuple[EditCapability, ...]) -> tuple[RuntimeRule, ...]:
    root = plugin.joinpath("compatibility", version)
    if not root.is_dir():
        return ()
    rules = []
    for family in sorted((path for path in root.iterdir() if path.is_dir()), key=lambda item: item.name):
        for path in sorted(family.iterdir(), key=lambda item: item.name):
            if not path.name.endswith(".toml"):
                continue
            native_version = path.name.removesuffix(".toml")
            raw = tomllib.loads(path.read_text(encoding="utf-8"))
            if (set(raw) != {"schema", "optimizer", "runtime", "revision", "targets"}
                    or raw["schema"] != "rsi.optimizer-compatibility.v1"
                    or raw["optimizer"] != f"{plugin.name}@{version}"
                    or raw["runtime"] != f"{family.name}@{native_version}"
                    or type(raw["revision"]) is not int or raw["revision"] < 1
                    or not isinstance(raw["targets"], list)):
                raise ValueError(f"Invalid optimizer compatibility declaration: {path}")
            rules.extend(_runtime_rule({**item, "family": family.name, "versions": [native_version]}, edits)
                         for item in raw["targets"])
    return tuple(rules)


def _exports(data: dict) -> tuple[dict, ...]:
    if not data:
        return ()
    if not isinstance(data, dict) or set(data) != {"exports"} or not isinstance(data["exports"], list):
        raise ValueError("Invalid optimizer artifacts declaration")
    result = data["exports"]
    ids = set()
    for item in result:
        if (not isinstance(item, dict) or set(item) != {"id", "kind", "path", "media_type", "required"}
                or not all(isinstance(item[key], str) and item[key] for key in ("id", "kind", "path", "media_type"))
                or not IDENTIFIER.fullmatch(item["id"]) or not IDENTIFIER.fullmatch(item["path"])
                or item["id"] in ids or type(item["required"]) is not bool):
            raise ValueError("Invalid optimizer export")
        ids.add(item["id"])
    return tuple(result)


def _load_manifest(path, plugin) -> tuple[OptimizerManifest, bool]:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    required = {"schema", "name", "id", "repository", "commit", "archive_sha256", "entrypoint", "strategy",
                "operation", "edit", "default", "version", "trace"}
    fields = required - {"schema", "default", "edit", "trace"}
    if (not required <= data.keys() <= required | {"image", "target_limit", "upstream_version", "artifacts",
                                                  "benchmark_adapter", "evidence", "trial"}
            or not all(isinstance(data[key], str) and data[key] for key in fields)
            or data["schema"] != "rsi.author-optimizer.v1" or data["name"] != plugin.name
            or not IDENTIFIER.fullmatch(data["version"]) or path.name != data["version"] + ".toml"
            or not re.fullmatch(r"[0-9a-f]{40}", data["commit"])
            or not HEX.fullmatch(data["archive_sha256"])
            or not re.fullmatch(r"[A-Za-z0-9_]+\.py", data["entrypoint"]) or data["entrypoint"] == "guest_wire.py"
            or type(data["default"]) is not bool):
        raise ValueError(f"Invalid optimizer manifest: {path}")
    edits = tuple(_edit(row) for row in data["edit"])
    if not edits or len({edit.role for edit in edits}) != len(edits):
        raise ValueError(f"Empty or duplicate edits: {path}")
    image, limit = data.get("image"), data.get("target_limit")
    upstream_version = data.get("upstream_version")
    if (image is not None and not CONTENT_ADDRESSED_IMAGE.fullmatch(image)
            or limit is not None and (type(limit) is not int or limit <= 0)
            or upstream_version is not None and (not isinstance(upstream_version, str) or not upstream_version.strip())):
        raise ValueError(f"Invalid image, target limit or upstream version: {path}")
    trace = data["trace"]
    if (not isinstance(trace, dict) or set(trace) != {"adapter", "formats", "events"}
            or not isinstance(trace["adapter"], str) or not trace["adapter"]):
        raise ValueError(f"Invalid optimizer Trace declaration: {path}")
    rules = _compatibility(plugin, data["version"], edits)
    benchmark = BenchmarkAdapter.load(data["benchmark_adapter"]) if "benchmark_adapter" in data else None
    declared_inputs = data.get("evidence", {})
    if not isinstance(declared_inputs, dict) or declared_inputs.keys() - {"required", "optional"}:
        raise ValueError(f"Invalid optimizer evidence declaration: {path}")
    required_inputs = _strings(declared_inputs["required"]) if "required" in declared_inputs else ()
    optional_inputs = _strings(declared_inputs["optional"]) if "optional" in declared_inputs else ()
    if (set(required_inputs) & set(optional_inputs)
            or any(not IDENTIFIER.fullmatch(kind) for kind in (*required_inputs, *optional_inputs))
            or (benchmark is None and not required_inputs)):
        raise ValueError(f"An optimizer without a Benchmark adapter needs required evidence, and kinds cannot repeat: {path}")
    trial = data.get("trial", {})
    if (not isinstance(trial, dict) or trial.keys() - {"evaluation_splits", "target_token_usage", "score_agent_failures"}
            or any(type(trial[key]) is not bool for key in trial.keys() & {"target_token_usage", "score_agent_failures"})):
        raise ValueError(f"Invalid optimizer trial requirements: {path}")
    if trial and benchmark is None:
        raise ValueError(f"A [trial] table requires a [benchmark_adapter]: {path}")
    evaluation_splits = _strings(trial.get("evaluation_splits", ["train", "val"]))
    if not set(evaluation_splits) <= {"train", "val"}:
        raise ValueError(f"evaluation_splits accepts train and val: {path}")
    if data["operation"] not in OPERATIONS:
        raise ValueError(f"operation must be one of {', '.join(sorted(OPERATIONS))}: {path}")
    required_code = ("host.py", "guest.py", "trace.py") if benchmark and benchmark.train_component_trace else ("host.py", "guest.py")
    if not all(plugin.joinpath(name).is_file() for name in required_code):
        raise ValueError(f"Missing optimizer implementation files: {path}")
    return OptimizerManifest(**{key: data[key] for key in fields}, image=image, target_limit=limit,
                           edits=edits, runtime_rules=rules, upstream_version=upstream_version,
                           trace_formats=_strings(trace["formats"]), trace_events=_strings(trace["events"]),
                           trace_adapter=trace["adapter"], exports=_exports(data.get("artifacts", {})),
                           manifest_digest=digest(data),
                           benchmark_adapter=benchmark, required_inputs=required_inputs,
                           optional_inputs=optional_inputs, evaluation_splits=evaluation_splits,
                           target_token_usage=trial.get("target_token_usage", False),
                           score_agent_failures=trial.get("score_agent_failures", False)), data["default"]


def _load_optimizers() -> tuple[dict, dict]:
    defaults, versions = {}, {}
    benchmark_adapters = {}
    root = files(__package__).joinpath("plugins")
    for family in sorted(root.iterdir(), key=lambda path: path.name):
        releases = family.joinpath("releases")
        if not releases.is_dir():
            continue
        for path in sorted(releases.iterdir(), key=lambda path: path.name):
            if not path.name.endswith(".toml"):
                continue
            optimizer, default = _load_manifest(path, family)
            adapter = optimizer.benchmark_adapter
            if adapter is not None and benchmark_adapters.setdefault((adapter.id, adapter.version), adapter) != adapter:
                raise ValueError(f"Conflicting declarations for Benchmark adapter {adapter.id}@{adapter.version}")
            versions[optimizer.name, optimizer.version] = optimizer
            if default:
                if optimizer.name in defaults:
                    raise ValueError(f"More than one default optimizer revision for {optimizer.name}")
                defaults[optimizer.name] = optimizer
        if family.name not in defaults:
            raise ValueError(f"No default optimizer revision for {family.name}")
    return defaults, versions


OPTIMIZERS, _VERSIONS = _load_optimizers()


def optimizer_versions(name: str) -> tuple[OptimizerManifest, ...]:
    return tuple(optimizer for optimizer in _VERSIONS.values() if optimizer.name == name)


def resolve_optimizer(name: str, commit: str | None = None, *, version: str | None = None) -> OptimizerManifest:
    try:
        if version is not None:
            optimizer = _VERSIONS[name, version]
            if commit is not None and commit != optimizer.commit:
                raise ValueError(f"Optimizer {name}@{version} does not match the pinned upstream commit")
            return optimizer
        default = OPTIMIZERS[name]
        if commit is None or default.commit == commit:
            return default
        matches = [item for item in optimizer_versions(name) if item.commit == commit]
        if len(matches) == 1:
            return matches[0]
        if matches:
            raise ValueError(f"Multiple platform versions use the upstream commit {commit}; choose {name}@<version>")
        raise KeyError(commit)
    except KeyError:
        selection = name if commit is None and version is None else f"{name}@{version or commit}"
        raise ValueError(f"AUTHOR_OPTIMIZER_NOT_INTEGRATED: {selection}. Available: {', '.join(OPTIMIZERS)}") from None
