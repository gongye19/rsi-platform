"""Validate, materialize, and observe a complete native Harness candidate."""
from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path

from rsi_platform.integrations.harnesses.documents import locate_value, parse_document, serialize_document
from rsi_platform.integrations.harnesses.native_files import check_distinct_paths, checked_files
from rsi_platform.integrations.harnesses.projection import Projection, Resource
from rsi_platform.integrations.harnesses.runtimes import catalog_revision, specs_for
from rsi_platform.integrations.harnesses.runtimes.releases import resolve
from rsi_platform.integrations.harnesses.selectors import Grant, match_grant
from rsi_platform.protocols.model import (
    ActivationRejected,
    Binding,
    Candidate,
    canonical,
    digest,
)

BUNDLE_PROTOCOL = "rsi.native-bundle.v2"
BUNDLE_OPERATION = "edit_native_resources"


@dataclass(frozen=True)
class Component:
    """How the business loads a candidate and which evidence kind its receipt must carry."""
    id: str
    operation: str
    protocol: str
    loader: str
    evidence: str


BUNDLE_COMPONENT = Component("native_bundle", BUNDLE_OPERATION, BUNDLE_PROTOCOL, "business_native_loader",
                             "native_resources_loaded")


def runtime_lock(binding: Binding, artifact: str) -> dict:
    release = resolve(binding.family, binding.runtime_version)
    revision = catalog_revision(binding.family, binding.runtime_version)
    if (binding.protocol != BUNDLE_PROTOCOL or binding.catalog_revision != revision
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", binding.slot)):
        raise ValueError("Invalid native bundle binding or catalog revision")
    return release.runtime_lock(artifact, catalog_revision=revision)


class NativeBundle:
    """Bind a platform edit plan to a frozen native baseline."""

    def __init__(self, binding: Binding, artifact: str, baseline: dict, grants: list, selected: list[str],
                 *, evidence_stage: str = "native", skill_descriptions: dict[str, str] | None = None):
        self.binding = binding
        # Authoring hints belong to the experiment, never to the business loader's grants or baseline.
        self.skill_descriptions = dict(skill_descriptions or {})
        self.component = BUNDLE_COMPONENT
        self.runtime_lock = runtime_lock(binding, artifact)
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
        for grant, value in self.values(self.files):
            if grant.selector and (grant.create or grant.delete):
                raise ValueError("Field grants may replace values; file grants govern create/delete")
            if grant.writable and grant.choices is None and grant.component in {"permissions", "tool_availability", "mcp_servers"}:
                raise ValueError(f"Business must enumerate the permitted values for {grant.component}")
            self.value_types[grant.id] = type(value)
            text = value if isinstance(value, str) or value is None and not grant.selector else canonical(value).decode()
            resources.append(Resource(grant.projection, grant.label, text, grant.writable, grant.create, grant.delete))
        self.projection = Projection(tuple(resources))
        self.base_digest = digest({"runtime_lock": self.runtime_lock, "files": self.files, "evidence_stage": evidence_stage,
                                   "grants": [asdict(grant) for grant in self.grants]})

    @property
    def selection(self) -> list[dict]:
        return json.loads(canonical([asdict(target) for target in self.grants]))

    def _check_overlap(self) -> None:
        # Lexical sorting places a selector immediately before its descendants.
        ordered = sorted(self.grants, key=lambda item: (item.path, item.selector))
        for first, second in zip(ordered, ordered[1:]):
            if first.path != second.path:
                continue
            if (self.mappings[first.id].kind != self.mappings[second.id].kind
                    or first.selector == second.selector[:len(first.selector)]):
                raise ValueError("NATIVE_SELECTOR_CONFLICT: overlapping native grants")

    def values(self, files: dict[str, str]) -> Iterator[tuple[Grant, object]]:
        """Resolve one snapshot at a time, without sharing mutable documents across candidates."""
        documents = {}
        for grant in self.grants:
            if not grant.selector:
                yield grant, files.get(grant.path)
                continue
            if grant.path not in files:
                raise ValueError(f"Selected resource {grant.id} names a file the baseline does not contain: {grant.path}")
            if grant.path not in documents:
                documents[grant.path] = parse_document(files[grant.path], self.mappings[grant.id].kind)
            yield grant, locate_value(documents[grant.path], grant.selector)[2]

    def _resource_digests(self, files: dict[str, str]) -> dict[str, str]:
        return {grant.id: digest({"path": grant.path, "selector": grant.selector, "value": value})
                for grant, value in self.values(files)}

    def baseline_candidate(self) -> Candidate:
        return self.candidate_files(self.projection.baseline)

    def candidate_files(self, values: dict[str, str]) -> Candidate:
        self.projection.check(values)
        files = self.files.copy()
        documents, edits = {}, {}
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
            parent, key, previous = locate_value(documents[grant.path][1], grant.selector)
            if value is None:
                raise ValueError("Native selector edits require a value")
            typed = value if type(previous) is str else json.loads(value)
            if type(typed) is not self.value_types[grant.id]:
                raise ValueError("Native value type differs from frozen selector")
            if grant.choices is not None and typed not in grant.choices:
                raise ValueError("OPERATION_NOT_ALLOWED: native value outside business choices")
            parent[key] = typed
            edits.setdefault(grant.path, []).append((grant.selector, typed))
        for path, (kind, document) in documents.items():
            files[path] = serialize_document(document, files[path], kind, edits[path])
        checked_files(files)
        receipts = self._resource_digests(files)
        native = {"runtime_lock": self.runtime_lock, "files": files, "resource_digests": receipts,
                  "removed": {p: digest(self.files[p]) for p in self.files.keys() - files.keys()},
                  "selection": self.selection}
        return Candidate(self.binding, self.base_digest, native)

    def observations(self, digests: dict[str, str]) -> dict:
        return {name: {"kind": self.mappings[name].evidence, "digest": value}
                for name, value in digests.items()}

    def verify(self, candidate: Candidate) -> None:
        try:
            files = checked_files(candidate.native["files"])
            values = {}
            for grant, value in self.values(files):
                if value is not None or grant.selector:
                    values[grant.projection] = value if isinstance(value, str) else canonical(value).decode()
            expected = self.candidate_files(values)
        except (KeyError, TypeError, ValueError) as error:
            raise ActivationRejected("Invalid native bundle candidate") from error
        if candidate != expected:
            raise ActivationRejected("Bundle changed data outside the selected native grants")

    def materialize(self, candidate: Candidate, destination: Path) -> None:
        """Write the candidate's files into a fresh directory in bundle layout (`project/...`, `skills/...`)."""
        self.verify(candidate)
        destination.mkdir(parents=True)
        for path, content in candidate.native["files"].items():
            target = destination / path
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as stream:
                stream.write(content.encode())

    def observe(self, root: Path) -> dict[str, str]:
        """Read the declared assets back from an isolated staging root."""
        files = {}
        for name in {grant.path for grant in self.grants}:
            path = self._observed_path(root, name)
            if path.is_file():
                files[name] = path.read_bytes().decode()
        try:
            return self._resource_digests(files)
        except (KeyError, ValueError) as exc:
            raise ActivationRejected("Loaded harness lacks the selected resource") from exc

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
