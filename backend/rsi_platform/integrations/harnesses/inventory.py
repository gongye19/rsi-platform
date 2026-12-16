"""Discover, index, and select native resources for a bound runtime."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import PurePosixPath
from urllib.parse import quote

from rsi_platform.integrations.harnesses.capabilities import COMPONENT_GROUP, group_catalog
from rsi_platform.integrations.harnesses.documents import locate_value, parse_document, uses_array_index
from rsi_platform.integrations.harnesses.native_files import checked_files, relative_path
from rsi_platform.integrations.harnesses.selectors import (
    declared_text_role,
    Grant,
    match_grant,
    matches_part,
    matches_spec,
    whole_agent_file,
)
from rsi_platform.integrations.harnesses.runtimes import specs_for, text_edits_for
from rsi_platform.protocols.model import Binding, digest


def resource_id(component: str, path: str, selector=()) -> str:
    suffix = "/".join(quote(key, safe="") for key in selector)
    return f"{component}:{path}" + (f"#{suffix}" if suffix else "")


def _role(component: str, path: str, selector: tuple[str, ...], value, edit) -> str:
    role = declared_text_role(edit, path, selector)
    if role and (isinstance(value, str) or value is None and not selector):
        return role
    if component == "plugin_tool_system" and not selector:
        return "hook"
    if component == "custom_tools" and not selector:
        return "tool"
    return "config" if selector or PurePosixPath(path).suffix in {".json", ".yml", ".yaml"} else "file"


@dataclass(frozen=True)
class NativeResource:
    id: str
    component: str
    path: str
    selector: tuple[str, ...]
    kind: str
    role: str
    value_type: str
    evidence: str

    @classmethod
    def resolve(cls, spec, path, selector, value, edit) -> NativeResource:
        return cls(resource_id(spec.component, path, selector), spec.component, path, selector,
                   spec.kind, _role(spec.component, path, selector, value, edit), type(value).__name__, spec.evidence)

    def project_as(self) -> str:
        if self.role == "skill":
            return f"skills/{PurePosixPath(self.path).parent.name}/SKILL.md"
        if not self.selector:
            return self.path
        return f"fields/{digest(self.id)[:20]}.txt"


def _fields(value, pattern, prefix=()):
    if not pattern:
        yield prefix, value
        return
    if isinstance(value, dict):
        entries = value.items()
    elif isinstance(value, list):
        entries = ((str(index), item) for index, item in enumerate(value))
    else:
        return
    for key, item in entries:
        if matches_part(pattern[0], key):
            yield from _fields(item, pattern[1:], (*prefix, key))


def _document(parsed: dict, files: dict, path: str, kind: str):
    key = path, kind
    if key not in parsed:
        try:
            parsed[key] = parse_document(files[path], kind)
        except ValueError as exc:
            raise ValueError(f"{path}: {exc}") from exc
    return parsed[key]


def discover_resources(family: str, version: str, files: dict) -> dict[str, NativeResource]:
    resources, parsed = {}, {}
    files = checked_files(files)
    edits = text_edits_for(family, version)
    for spec in specs_for(family, version):
        for path, text in files.items():
            if not matches_spec(spec, path):
                continue
            if not spec.selectors:
                fields = [((), text)]
            else:
                document = _document(parsed, files, path, spec.kind)
                fields = [match for pattern in spec.selectors for match in _fields(document, pattern)]
            for selector, value in fields:
                native = NativeResource.resolve(spec, path, selector, value, edits.get(spec))
                resources.setdefault(native.id, native)
    return dict(sorted(resources.items()))


def indexed_resources(family: str, version: str, files: dict, index: list) -> dict[str, NativeResource]:
    """Resolve exact coordinates from the Git manifest against the runtime catalog."""
    if not isinstance(index, list):
        raise ValueError("Git harness needs a resources array")
    specs = specs_for(family, version)
    edits = text_edits_for(family, version)
    resources, parsed = {}, {}
    for entry in index:
        if not isinstance(entry, dict) or set(entry) != {"component", "path", "selector"}:
            raise ValueError("Git resources require component, path, and selector")
        path, selector = entry["path"], entry["selector"]
        grant = Grant.load({**entry, "id": "indexed", "projection": path, "label": "config", "writable": False})
        if grant.path not in files:
            raise ValueError(f"Indexed harness resource is missing: {grant.path}")
        spec = match_grant(grant, specs)
        value = files[path] if not grant.selector else locate_value(
            _document(parsed, files, path, spec.kind), grant.selector)[2]
        resource = NativeResource.resolve(spec, path, tuple(selector), value, edits.get(spec))
        if resource.id in resources:
            raise ValueError(f"Duplicate Git harness resource: {resource.id}")
        resources[resource.id] = resource
    return dict(sorted(resources.items()))


def compile_edit_plan(binding: Binding, files: dict, selection: dict, *, native_paths: bool, resources=None) -> list[dict]:
    """Compile experiment selections locally. Provider metadata never enters this API.

    `native_paths` projects whole files at their native path, for optimizers that edit a native worktree.
    """
    if not isinstance(selection, dict) or selection.keys() - {"targets", "baseline_digest"}:
        raise ValueError("Expected [optimization] with [[optimization.targets]] entries")
    entries = selection.get("targets")
    if not isinstance(entries, list) or not entries:
        raise ValueError("Select at least one optimization target using the platform inventory")
    if resources is None:
        resources = discover_resources(binding.family, binding.runtime_version, files)
    baseline = selection.get("baseline_digest")
    if baseline is not None and baseline != digest(files):
        raise ValueError("NATIVE_BASELINE_DRIFT: refresh rsi discover before choosing targets again")
    specs = specs_for(binding.family, binding.runtime_version)
    edits = text_edits_for(binding.family, binding.runtime_version)
    parsed = {}
    plan = []
    for entry in entries:
        if not isinstance(entry, dict) or entry.keys() - {"id", "projection", "writable", "create", "delete", "choices",
                                                          "path", "component"}:
            raise ValueError("Invalid optimization target options")
        create = entry.get("create", False)
        if create is True:
            if "id" in entry or not isinstance(entry.get("path"), str) or not isinstance(entry.get("component"), str):
                raise ValueError("Specify component and native path for a new file")
            component, path = entry["component"], relative_path(entry["path"])
            if path in files:
                raise ValueError("An existing native file must be selected by inventory ID")
            spec = next((item for item in specs if item.component == component
                         and (not item.selectors or whole_agent_file(item))
                         and matches_spec(item, path)), None)
            if spec is None:
                raise ValueError(f"Runtime has no creation location for {component} at {path}")
            target = NativeResource.resolve(spec, path, (), None, edits.get(spec))
        else:
            selected = entry.get("id")
            if not isinstance(selected, str) or selected not in resources or {"path", "component"} & entry.keys():
                raise ValueError(f"Unknown native resource {selected!r}. Use rsi discover to list selections")
            target = resources[selected]
            if baseline is None and target.selector and uses_array_index(
                    _document(parsed, files, target.path, target.kind), target.selector):
                raise ValueError("Indexed selections require the baseline_digest from rsi discover")
        native_path = native_paths and not target.selector
        item = {"id": target.id, "component": target.component, "path": target.path, "selector": list(target.selector),
                "label": target.role, "projection": entry.get("projection", target.path if native_path else target.project_as()),
                "writable": entry.get("writable", True),
                "create": create, "delete": entry.get("delete", False)}
        if "choices" in entry:
            item["choices"] = entry["choices"]
        plan.append(item)
    projected: dict[str, str] = {}
    for item in plan:
        if (other := projected.setdefault(item["projection"], item["id"])) != item["id"]:
            raise ValueError(f"{other} and {item['id']} would both be shown to the optimizer as {item['projection']}. "
                             "Give one of them a projection in [[targets]]")
    return plan


def inventory_record(binding: Binding, files: dict, *, resources=None) -> dict:
    specs = specs_for(binding.family, binding.runtime_version)
    if resources is None:
        resources = discover_resources(binding.family, binding.runtime_version, files)
    groups = {spec.component: [] for spec in specs}
    for item in resources.values():
        groups[item.component].append({**asdict(item), "capability_group": COMPONENT_GROUP[item.component],
                                       "baseline_state": "explicit"})
    return {"family": binding.family, "version": binding.runtime_version, "catalog_revision": binding.catalog_revision,
            "baseline_digest": digest(files), "components": groups,
            "capability_groups": group_catalog(groups)}
