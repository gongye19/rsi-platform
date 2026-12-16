"""Project a bounded native file and field edit plan into the worktree an optimizer edits."""

import json
from pathlib import PurePosixPath

from rsi_platform.integrations.harnesses.inventory import NativeResource
from rsi_platform.integrations.harnesses.runtimes import text_edits_for
from rsi_platform.integrations.harnesses.documents import parse_document
from rsi_platform.integrations.optimizers.compatibility import native_match
from rsi_platform.integrations.optimizers.manifests import CREATE_NATIVE, DELETE_NATIVE, REPLACE_NATIVE


class NativeProjection:
    def __init__(self, bundle, optimizer):
        self.bundle = bundle
        self.matches = {}
        self.slots = {}
        self.targets = {}
        edits = text_edits_for(bundle.binding.family, bundle.binding.runtime_version)
        for grant in bundle.grants:
            spec = bundle.mappings[grant.id]
            value = bundle.value(bundle.files, grant)
            resource = NativeResource.resolve(spec, grant.path, grant.selector, value, edits.get(spec))
            if grant.writable:
                if grant.component == "execution_policy" and grant.choices and any(
                        type(choice) is not int or choice < 1 for choice in grant.choices):
                    raise ValueError(f"Step limit choices must be positive integers: {grant.path}")
                operation = CREATE_NATIVE if grant.create else DELETE_NATIVE if grant.delete else REPLACE_NATIVE
                match = native_match(optimizer, spec, resource, bundle.binding.family, bundle.binding.runtime_version,
                                     operation)
                if not match or match["status"] != "verified" or grant.label != resource.role:
                    raise ValueError(f"AUTHOR_TARGET_UNSUPPORTED: {grant.id} for {optimizer.id}")
                self.slots[grant.id] = grant.projection
                self.matches[grant.id] = {**match, "path": grant.path}
            self.targets[grant.projection] = {"path": grant.path, "selector": list(grant.selector),
                                             "component": grant.component, "role": grant.label,
                                             "type": type(value).__name__, "writable": grant.writable,
                                             "create": grant.create, "delete": grant.delete, "choices": grant.choices}
        if not self.slots:
            raise ValueError(f"{optimizer.id} requires at least one writable target")

    @property
    def seed(self):
        return self.bundle.projection.baseline.copy()

    def materialize(self, files):
        if not isinstance(files, dict) or not all(isinstance(value, str) for value in files.values()):
            raise ValueError("Optimizer must return projected UTF-8 text files")
        candidate = self.bundle.candidate_files(files)
        baseline = self.seed
        for name, target in self.targets.items():
            value = files.get(name)
            previous = baseline.get(name)
            if value is None or value == previous:
                continue
            if target["component"] == "execution_policy" and json.loads(value) < 1:
                raise ValueError(f"Step limit must be a positive integer: {target['path']}")
            if target["role"] == "skill":
                definition = parse_document(value, "markdown")["frontmatter"]
                if (definition.get("name") != PurePosixPath(target["path"]).parent.name
                        or not isinstance(definition.get("description"), str) or not definition["description"].strip()):
                    raise ValueError(f"Invalid Skill name or description: {target['path']}")
            if target["component"] == "agent_definitions" and not target["selector"]:
                definition = parse_document(value, "markdown")["frontmatter"]
                original = parse_document(previous, "markdown")["frontmatter"] if previous else {}
                editable = {"mode", "description"}
                frozen = {key: item for key, item in original.items() if key not in editable}
                candidate_settings = {key: item for key, item in definition.items() if key not in editable}
                mode = original.get("mode") if previous is not None else "subagent"
                description = definition.get("description")
                description_valid = isinstance(description, str) and bool(description.strip())
                if (definition.get("mode") != mode or candidate_settings != frozen
                        or (not description_valid and (previous is None or description != original.get("description")))):
                    raise ValueError(f"Agent edits must preserve settings; new Agents require subagent mode and a description: "
                                     f"{target['path']}")
        return candidate
