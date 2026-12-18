"""Resolve declared optimizer edits against native resource coordinates."""

from rsi_platform.integrations.harnesses.capabilities import COMPONENT_GROUP
from rsi_platform.integrations.harnesses.inventory import NativeResource, compile_edit_plan, resource_id
from rsi_platform.integrations.harnesses.native_files import relative_path
from rsi_platform.integrations.harnesses.selectors import (
    declared_text_role,
    match_native_spec,
    matches_selector,
    whole_agent_file,
)
from rsi_platform.integrations.harnesses.bundle import BUNDLE_OPERATION
from rsi_platform.integrations.harnesses.runtimes import native_edits_for, specs_for, text_edits_for
from rsi_platform.integrations.optimizers.manifests import (
    CREATE_NATIVE, CREATE_TEXT_FILE, DELETE_NATIVE, REPLACE_NATIVE, REPLACE_SKILL_BODY, REPLACE_TEXT,
)
from rsi_platform.protocols.model import Binding, digest


def edit_operation(role: str, *, create: bool = False) -> str:
    if create:
        return CREATE_TEXT_FILE
    return REPLACE_SKILL_BODY if role == "skill" else REPLACE_TEXT


def text_match(optimizer, spec, native_edit, *, family, version, path, selector, value_type, operation) -> dict | None:
    role = declared_text_role(native_edit, path, selector)
    if role is None or (operation == CREATE_TEXT_FILE and not native_edit.create):
        return None
    return _admitted(optimizer, spec, family, version, selector, role, value_type, operation)


def _admitted(optimizer, spec, family, version, selector, role, value_type, operation) -> dict | None:
    """Return the compatibility record when the optimizer declares and has a rule for this edit."""
    if not any(edit.allows(role, value_type, operation, spec.evidence) for edit in optimizer.edits):
        return None
    rules = [rule for rule in optimizer.runtime_rules
             if (rule.family == family and version in rule.versions and rule.component == spec.component
                 and rule.location == spec.location and rule.operation == operation
                 and matches_selector(rule.selector or (), selector))]
    # A block takes precedence over historical evidence that a combination ran.
    policy = next((rule for rule in rules if rule.status == "blocked"), None) or next(iter(rules), None)
    if policy is None:
        return None
    return {"component": spec.component, "capability_group": COMPONENT_GROUP[spec.component],
            "location": spec.location, "selector": list(selector), "role": role,
            "value_type": value_type, "operation": operation, "evidence": spec.evidence,
            "status": policy.status, "reference": policy.reference}


def native_match(optimizer, spec, resource, family, version, operation):
    if resource.role == "skill" and not resource.path.endswith("/SKILL.md"):
        return None
    if resource.role in {"tool", "hook"}:
        directory, _, filename = resource.path.rpartition("/")
        if directory != spec.location or not filename.endswith((".js", ".ts")):
            return None
    value_type = "str" if operation == CREATE_NATIVE else resource.value_type
    return _admitted(optimizer, spec, family, version, resource.selector, resource.role, value_type, operation)


def require_runtime_pair(optimizer, family: str, version: str) -> None:
    if not any(rule.status == "verified" and rule.family == family and version in rule.versions
               for rule in optimizer.runtime_rules):
        raise ValueError(f"AUTHOR_RUNTIME_PAIR_UNSUPPORTED: {optimizer.id}@{optimizer.commit} with {family} {version}")


def catalog_targets(specs, optimizer, *, family, version) -> list[dict]:
    if optimizer.operation == BUNDLE_OPERATION:
        targets = []
        edits = text_edits_for(family, version)
        samples = {"str": "", "int": 1, "bool": False, "list": [], "dict": {}}
        for spec in specs:
            path = spec.location
            if spec.kind == "directory":
                path += "/<id>/SKILL.md" if spec.component == "skills" else "/<id>.ts"
            for selector in (*spec.selectors, ()) if whole_agent_file(spec) else spec.selectors or ((),):
                for kind in sorted({edit.value_type for edit in optimizer.edits}):
                    resource = NativeResource.resolve(spec, path, selector, samples[kind], edits.get(spec))
                    for operation in (REPLACE_NATIVE, CREATE_NATIVE, DELETE_NATIVE) if not selector else (REPLACE_NATIVE,):
                        match = native_match(optimizer, spec, resource, family, version, operation)
                        if match is not None and match not in targets:
                            targets.append(match)
        return targets
    targets = []
    edits = text_edits_for(family, version)
    for spec in specs:
        edit = edits.get(spec)
        if edit is None:
            continue
        path = spec.location
        if edit.role == "skill" and spec.kind == "directory":
            path += "/<id>/SKILL.md"
        for selector in edit.selectors:
            operations = (edit_operation(edit.role), CREATE_TEXT_FILE) if edit.create else (edit_operation(edit.role),)
            for operation in operations:
                match = text_match(optimizer, spec, edit, family=family, version=version, path=path, selector=selector,
                                     value_type="str", operation=operation)
                if match is not None:
                    targets.append(match)
    return targets


def _distinct_native(choices: dict, resources: dict[str, NativeResource]) -> dict:
    """Collapse overlapping grants only after the operator has narrowed the scope."""
    whole_files = {resources[key].path for key in choices if not resources[key].selector}
    selected, seen = {}, set()
    for key, entry in choices.items():
        resource = resources[key]
        if resource.path in whole_files:
            if resource.selector or resource.path in seen:
                continue
            seen.add(resource.path)
        selected[key] = entry
    return selected


def editable_resources(binding: Binding, resources: dict[str, NativeResource], optimizer) -> dict:
    """Existing, indexed and verified edits, shared by discovery and component selection."""
    native = optimizer.operation == BUNDLE_OPERATION
    family, version = binding.family, binding.runtime_version
    specs = specs_for(family, version)
    edits = {} if native else text_edits_for(family, version)
    choices = {}
    for resource in resources.values():
        spec = match_native_spec(resource.component, resource.path, resource.selector, specs)
        if native:
            match = native_match(optimizer, spec, resource, family, version, REPLACE_NATIVE)
        else:
            match = text_match(optimizer, spec, edits.get(spec), family=family, version=version, path=resource.path,
                               selector=resource.selector, value_type=resource.value_type, operation=edit_operation(resource.role))
        if not match or match["status"] != "verified" or match["role"] != resource.role:
            continue
        entry = {"id": resource.id}
        if native:
            entry["projection"] = resource.path if not resource.selector else resource.project_as()
        elif resource.role == "skill":
            # Keep distinct native Skills distinct even if their directory names match.
            entry["projection"] = resource.path
        choices[resource.id] = entry
    return choices


def _add_missing_files(choices: dict, binding: Binding, files: dict, optimizer) -> None:
    # A create rule may reserve a concrete missing file. A template does not name a file to create.
    family, version = binding.family, binding.runtime_version
    fixed_files = [spec for spec in specs_for(family, version) if spec.kind == "file"]
    for match in catalog_targets(fixed_files, optimizer, family=family, version=version):
        if (match["operation"] != CREATE_TEXT_FILE or match["role"] == "skill"
                or match["status"] != "verified" or match["location"] in files):
            continue
        try:
            path = relative_path(match["location"])
        except ValueError:
            continue
        component = match["component"]
        choices[resource_id(component, path)] = {"path": path, "component": component, "create": True}


def automatic_edit_plan(binding: Binding, files: dict[str, str], resources: dict[str, NativeResource], optimizer,
                        *, target: str | None = None, components: tuple[str, ...] = (),
                        skill_slots: int = 0) -> list[dict]:
    """Authorize the verified native resources and let the optimizer choose what to change."""
    family, version = binding.family, binding.runtime_version
    native = optimizer.operation == BUNDLE_OPERATION
    choices = editable_resources(binding, resources, optimizer)
    if components or skill_slots:
        available = {resources[key].component for key in choices}
        missing = set(components) - available
        if skill_slots:
            # "both" can start from an empty Skill inventory using its reserved slots.
            missing.discard("skills")
        if missing:
            raise ValueError(f"Unavailable components for {optimizer.name} on {family}@{version}: {', '.join(sorted(missing))}. "
                             f"Editable: {', '.join(sorted(available)) or 'none'}. Check rsi discover")
        choices = {key: entry for key, entry in choices.items() if resources[key].component in components}
    elif not native:
        _add_missing_files(choices, binding, files, optimizer)
    if native:
        choices = _distinct_native(choices, resources)
    if skill_slots:
        for path in native_edits_for(family).reserve_skill_paths(files, skill_slots):
            choices[resource_id("skills", path)] = {"component": "skills", "path": path, "create": True}
    if not choices:
        raise ValueError(f"NO_COMPATIBLE_SLOT: {optimizer.id} has no verified editable target in {family}@{version}")
    if target is not None:
        if optimizer.target_limit != 1 or target not in choices:
            raise ValueError(f"AUTHOR_TARGET_UNSUPPORTED: {target!r} for {optimizer.id}; choices: {', '.join(sorted(choices))}")
        choices = {target: choices[target]}
    if optimizer.target_limit is not None and len(choices) != optimizer.target_limit:
        hint = (' Set target = "<resource-id>" in the experiment TOML.'
                if optimizer.target_limit == 1 and len(choices) > 1 else "")
        raise ValueError(f"{optimizer.id} requires exactly {optimizer.target_limit} writable target(s)."
                         f"{hint} Available: {', '.join(sorted(choices))}")
    keys = list(choices) if native else sorted(choices)
    selection = {"targets": [choices[key] for key in keys], "baseline_digest": digest(files)}
    return compile_edit_plan(binding, files, selection, native_paths=native, resources=resources)


def group_coverage(targets: list[dict]) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for target in targets:
        if target["status"] != "blocked":
            components = result.setdefault(target["capability_group"], [])
            if target["component"] not in components:
                components.append(target["component"])
    return result
