"""Validate, materialize, and observe a complete native Harness candidate."""
from __future__ import annotations

import json
import re
from dataclasses import asdict
from pathlib import Path

from rsi_platform.integrations.harnesses.registry import BUNDLE_OPERATION, Component, resolve
from rsi_platform.integrations.harnesses.paths import check_distinct_paths
from rsi_platform.integrations.harnesses.projection import Projection, Resource
from rsi_platform.integrations.harnesses.runtimes import catalog_revision, specs_for
from rsi_platform.integrations.harnesses.selectors import (
    Grant,
    checked_files,
    is_prompt,
    locate_value,
    match_grant,
    parse_document,
    serialize_document,
)
from rsi_platform.protocols.model import (
    ActivationRejected,
    Binding,
    Candidate,
    canonical,
    digest,
)

LEGACY_BUNDLE_PROTOCOL = "rsi.native-bundle.v1"
BUNDLE_PROTOCOL = "rsi.native-bundle.v2"
BUNDLE_PROTOCOLS = {LEGACY_BUNDLE_PROTOCOL, BUNDLE_PROTOCOL}
BUNDLE_COMPONENT = Component("native_bundle", BUNDLE_OPERATION, BUNDLE_PROTOCOL, "business_native_loader",
                             "native_resources_loaded")


def bundle_lock(binding: Binding, artifact: str) -> dict:
    release = resolve(binding.family, binding.runtime_version)
    revision = catalog_revision(binding.family, binding.runtime_version)
    if (binding.protocol not in BUNDLE_PROTOCOLS or binding.catalog_revision != revision
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", binding.slot)):
        raise ValueError("Invalid native bundle binding or catalog revision")
    return release.lock(artifact, binding_revision=revision)


class NativeBundle:
    """Bind a platform edit plan to a frozen native baseline."""

    def __init__(self, binding: Binding, artifact: str, baseline: dict, grants: list, selected: list[str], profile, parameters,
                 *, evidence_stage: str = "native"):
        self.binding = binding
        self.component = BUNDLE_COMPONENT
        self.lock = bundle_lock(binding, artifact)
        if evidence_stage not in {"native", "fixture"}:
            raise ValueError("Unknown native bundle evidence stage")
        self.evidence_stage = evidence_stage
        self.files = checked_files(baseline).copy()
        authorized = [Grant.load(raw) for raw in grants]
        grants_by_id = {grant.id: grant for grant in authorized}
        if (not selected or len(selected) != len(set(selected))
                or len(grants_by_id) != len(authorized) or set(selected) - grants_by_id.keys()):
            raise ValueError("NO_COMPATIBLE_SLOT: experiment must select unique resource IDs from its edit plan")
        self.grants = tuple(grants_by_id[name] for name in sorted(selected))
        check_distinct_paths(self.files.keys() | {grant.path for grant in self.grants})
        specs = specs_for(binding.family, binding.runtime_version)
        self.mappings = {grant.id: match_grant(grant, specs) for grant in self.grants}
        self._check_overlap()
        resources = []
        self.value_types = {}
        for grant in self.grants:
            value = self._value(self.files, grant)
            if grant.writable and profile is not None and profile.label == "skill" and (
                    grant.component != "skills" or not grant.path.endswith("/SKILL.md")):
                raise ValueError("NO_COMPATIBLE_SLOT: skill algorithms require native skill files")
            if grant.writable and profile is not None and profile.label == "prompt" and (
                    not isinstance(value, str) or not is_prompt(grant.component, grant.selector)):
                raise ValueError("NO_COMPATIBLE_SLOT: prompt algorithms require an editable instruction or description")
            if grant.selector and (grant.create or grant.delete):
                raise ValueError("Field grants may replace values; file grants govern create/delete")
            if (grant.writable and grant.choices is None and grant.component in
                    {"permissions", "tool_availability", "mcp_servers", "bundle_composition", "execution_environment",
                     "session_resume"}):
                raise ValueError(f"Business must enumerate the permitted values for {grant.component}")
            self.value_types[grant.id] = type(value)
            text = value if isinstance(value, str) or value is None and not grant.selector else canonical(value).decode()
            resources.append(Resource(grant.projection, grant.label, text, grant.writable, grant.create, grant.delete))
        self.projection = Projection(tuple(resources), profile, parameters)
        self.base_digest = digest({"runtime_lock": self.lock, "files": self.files, "evidence_stage": evidence_stage,
                                   "grants": [asdict(grant) for grant in self.grants]})

    @property
    def selection(self) -> list[dict]:
        return json.loads(canonical([asdict(target) for target in self.grants]))

    def _check_overlap(self) -> None:
        for index, grant in enumerate(self.grants):
            for other in self.grants[index + 1:]:
                if (grant.path == other.path
                        and (self.mappings[grant.id].kind != self.mappings[other.id].kind
                             or grant.selector == other.selector[:len(grant.selector)]
                             or other.selector == grant.selector[:len(other.selector)])):
                    raise ValueError("NATIVE_SELECTOR_CONFLICT: overlapping native grants")

    def _value(self, files: dict[str, str], grant: Grant):
        if not grant.selector:
            return files.get(grant.path)
        spec = self.mappings[grant.id]
        return locate_value(parse_document(files[grant.path], spec.kind), grant.selector, spec.kind)[2]

    def baseline_candidate(self) -> Candidate:
        return self.candidate_files(self.projection.baseline)

    def candidate_files(self, values: dict[str, str]) -> Candidate:
        self.projection.check(values)
        files = self.files.copy()
        documents = {}
        for grant in self.grants:
            value = values.get(grant.projection)
            if value == self.projection.baseline.get(grant.projection):
                continue
            if not grant.selector:
                if grant.choices is not None and value not in grant.choices:
                    raise ValueError("OPERATION_NOT_ALLOWED: native file outside business values")
                if value is None:
                    files.pop(grant.path)
                else:
                    files[grant.path] = value
                continue
            spec = self.mappings[grant.id]
            if grant.path not in documents:
                documents[grant.path] = (spec.kind, parse_document(files[grant.path], spec.kind))
            parent, key, previous = locate_value(documents[grant.path][1], grant.selector, spec.kind)
            typed = value if type(previous) is str else json.loads(value)
            if type(typed) is not self.value_types[grant.id]:
                raise ValueError("Native value type differs from frozen selector")
            if grant.choices is not None and typed not in grant.choices:
                raise ValueError("OPERATION_NOT_ALLOWED: native value outside business choices")
            parent[key] = typed
        for path, (kind, document) in documents.items():
            files[path] = serialize_document(document, files[path], kind)
        checked_files(files)
        receipts = {grant.id: digest({"path": grant.path, "selector": grant.selector, "value": self._value(files, grant)})
                    for grant in self.grants}
        native = {"runtime_lock": self.lock, "files": files, "resource_digests": receipts,
                  "removed": {p: digest(self.files[p]) for p in self.files.keys() - files.keys()}}
        if self.binding.protocol == BUNDLE_PROTOCOL:
            native["selection"] = self.selection
        return Candidate(self.binding, self.base_digest, native)

    def observations(self, digests: dict[str, str]) -> dict:
        return {name: {"kind": self.mappings[name].evidence, "digest": value}
                for name, value in digests.items()}

    def verify(self, candidate: Candidate) -> None:
        try:
            files = checked_files(candidate.native["files"])
            values = {}
            for grant in self.grants:
                value = self._value(files, grant)
                if value is not None or grant.selector:
                    values[grant.projection] = value if isinstance(value, str) else canonical(value).decode()
            expected = self.candidate_files(values)
        except (KeyError, TypeError, ValueError) as error:
            raise ActivationRejected("Invalid native bundle candidate") from error
        if candidate != expected:
            raise ActivationRejected("Bundle changed data outside the selected native grants")

    def materialize(self, candidate: Candidate, destination: Path) -> None:
        """Write exact native inputs into a fresh, business-owned checkout root."""
        self.verify(candidate)
        destination.mkdir(parents=True)
        for path, content in candidate.native["files"].items():
            target = destination / path
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as stream:
                stream.write(content.encode())

    def observe(self, root: Path) -> dict[str, str]:
        """Read the declared assets back from an isolated staging root."""
        result = {}
        for grant in self.grants:
            path = self._observed_path(root, grant.path)
            files = {grant.path: path.read_bytes().decode()} if path.is_file() else {}
            result[grant.id] = digest({"path": grant.path, "selector": grant.selector, "value": self._value(files, grant)})
        return result

    def observe_tree(self, root: Path, candidate: Candidate) -> str:
        """Hash the complete managed harness after loading, including frozen native files."""
        loaded = {name: self._observed_path(root, name).read_bytes().decode() for name in candidate.native["files"]}
        if any(self._observed_path(root, name).exists() for name in candidate.native["removed"]):
            raise ActivationRejected("A removed native file is present in the runtime checkout")
        return digest(loaded)

    @staticmethod
    def _observed_path(root: Path, relative: str) -> Path:
        path = root / relative
        if any(part.is_symlink() for part in (path, *path.parents) if part.is_relative_to(root)):
            raise ActivationRejected("Native observation walked through a symlink")
        return path
