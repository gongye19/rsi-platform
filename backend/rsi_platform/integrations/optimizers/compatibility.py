"""Resolve declared optimizer edits against native resource coordinates."""

from rsi_platform.integrations.harnesses.capabilities import COMPONENT_GROUP
from rsi_platform.integrations.harnesses.inventory import NativeResource, compile_edit_plan, resource_id
from rsi_platform.integrations.harnesses.paths import relative_path
from rsi_platform.integrations.harnesses.runtimes import specs_for, text_edits_for
from rsi_platform.integrations.harnesses.selectors import declared_text_role, match_native_spec, matches_selector
from rsi_platform.integrations.optimizers.registry import REPLACE_SKILL_BODY, REPLACE_TEXT, CREATE_TEXT_FILE
from rsi_platform.protocols.model import Binding, digest


def edit_operation(role: str, *, create: bool = False) -> str:
    if create:
        return CREATE_TEXT_FILE
    return REPLACE_SKILL_BODY if role == "skill" else REPLACE_TEXT


def match_target(optimizer, spec, native_edit, *, family, version, path, selector, value_type, operation) -> dict | None:
    role = declared_text_role(native_edit, path, selector)
    if role is None or (operation == CREATE_TEXT_FILE and not native_edit.create):
        return None
    if not any(edit.allows(role, value_type, operation, spec.evidence) for edit in optimizer.edits):
        return None

    rules = [
        rule for rule in optimizer.runtime_rules
        if (rule.family == family and version in rule.versions and rule.component == spec.component
            and rule.location == spec.location and rule.operation == operation
            and matches_selector(rule.selector or (), selector))
    ]
    # A block takes precedence over historical evidence that a combination ran.
    policy = next((rule for rule in rules if rule.status == "blocked"), None) or next(iter(rules), None)
    if policy is None:
        return None
    return {"component": spec.component, "capability_group": COMPONENT_GROUP[spec.component],
            "location": spec.location, "selector": list(selector), "role": role,
            "value_type": value_type, "operation": operation, "evidence": spec.evidence,
            "status": policy.status, "reference": policy.reference}


def require_runtime_pair(optimizer, family: str, version: str) -> None:
    if not any(rule.status == "verified" and rule.family == family and version in rule.versions
               for rule in optimizer.runtime_rules):
        raise ValueError(f"AUTHOR_RUNTIME_PAIR_UNSUPPORTED: {optimizer.id}@{optimizer.commit} with {family} {version}")


def catalog_targets(specs, optimizer, *, family, version) -> list[dict]:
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
                match = match_target(optimizer, spec, edit, family=family, version=version, path=path, selector=selector,
                                     value_type="str", operation=operation)
                if match is not None:
                    targets.append(match)
    return targets


def automatic_edit_plan(binding: Binding, files: dict[str, str], resources: dict[str, NativeResource], optimizer,
                        *, target: str | None = None) -> list[dict]:
    """Authorize the verified native resources and let the optimizer choose what to change."""
    family, version = binding.family, binding.runtime_version
    specs, edits = specs_for(family, version), text_edits_for(family, version)
    choices = {}
    for resource in resources.values():
        spec = match_native_spec(resource.component, resource.path, resource.selector, specs)
        match = match_target(optimizer, spec, edits.get(spec), family=family, version=version, path=resource.path,
                             selector=resource.selector, value_type=resource.value_type, operation=edit_operation(resource.role))
        if match is not None and match["status"] == "verified" and match["role"] == resource.role:
            entry = {"id": resource.id}
            if resource.role == "skill":
                # Keep distinct native Skills distinct even if their directory names match.
                entry["projection"] = resource.path
            choices[resource.id] = entry

    # A create rule may reserve a concrete missing file. A template does not name a file to create.
    fixed_files = [spec for spec in specs if spec.kind == "file"]
    for match in catalog_targets(fixed_files, optimizer, family=family, version=version):
        if match["operation"] != CREATE_TEXT_FILE or match["status"] != "verified" or match["location"] in files:
            continue
        try:
            path = relative_path(match["location"])
        except ValueError:
            continue
        component = match["component"]
        choices[resource_id(component, path)] = {"path": path, "component": component, "create": True}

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
    selection = {"targets": [choices[key] for key in sorted(choices)], "baseline_digest": digest(files)}
    return compile_edit_plan(binding, files, selection, optimizer, resources=resources)


def group_coverage(targets: list[dict]) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for target in targets:
        if target["status"] != "blocked":
            components = result.setdefault(target["capability_group"], [])
            if target["component"] not in components:
                components.append(target["component"])
    return result
