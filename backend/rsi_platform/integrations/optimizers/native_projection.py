"""Project a bounded native file and field edit plan into the worktree an optimizer edits."""

from rsi_platform.integrations.harnesses.inventory import NativeResource
from rsi_platform.integrations.harnesses.runtimes import native_edits_for, text_edits_for
from rsi_platform.integrations.optimizers.compatibility import native_match
from rsi_platform.integrations.optimizers.manifests import CREATE_NATIVE, DELETE_NATIVE, REPLACE_NATIVE


class NativeProjection:
    def __init__(self, bundle, optimizer):
        self.bundle = bundle
        self.rules = native_edits_for(bundle.binding.family)
        self.matches = {}
        self.slots = {}
        self.targets = {}
        edits = text_edits_for(bundle.binding.family, bundle.binding.runtime_version)
        for grant, value in bundle.values(bundle.files):
            spec = bundle.mappings[grant.id]
            resource = NativeResource.resolve(spec, grant.path, grant.selector, value, edits.get(spec))
            if grant.writable:
                self.rules.validate_choices(grant)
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
        for grant in self.bundle.grants:
            value = files.get(grant.projection)
            previous = baseline.get(grant.projection)
            if value is not None and value != previous:
                self.rules.validate_edit(grant, value, previous)
        return candidate
