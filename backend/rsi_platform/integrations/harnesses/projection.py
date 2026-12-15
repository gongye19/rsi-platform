"""The file projection and authorized edits for a bound candidate."""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from rsi_platform.integrations.harnesses.paths import check_distinct_paths, relative_path

if TYPE_CHECKING:
    from rsi_platform.integrations.harnesses.legacy.profiles import AlgorithmProfile


@dataclass(frozen=True)
class Resource:
    path: str
    label: str
    baseline: str | None
    writable: bool
    create: bool = False
    delete: bool = False


class Projection:
    def __init__(self, resources: tuple[Resource, ...], profile: AlgorithmProfile | None, parameters: dict):
        self.resources = {relative_path(item.path): item for item in resources}
        if len(resources) != len(self.resources) or not resources:
            raise ValueError("Projection requires unique named files")
        check_distinct_paths([*self.resources, "components.yaml"])
        writable = [item for item in resources if item.writable]
        if not writable:
            raise ValueError("NO_COMPATIBLE_SLOT: projection needs a writable resource")
        if profile is not None:
            if profile.label and any(item.label != profile.label for item in writable):
                raise ValueError(f"NO_COMPATIBLE_SLOT: {profile.id} cannot edit these resource labels")
            if profile.single_resource and (len(writable) != 1 or writable[0].baseline is None or writable[0].delete):
                raise ValueError(f"NO_COMPATIBLE_SLOT: {profile.id} needs one existing writable file")
            if profile.label == "skill" and any(not item.path.lower().endswith(".md") for item in writable):
                raise ValueError("Skill algorithms require Markdown projections")
            if profile.name == "skilladam" and parameters.get("skill_path") not in {None, writable[0].path}:
                raise ValueError("OPERATION_NOT_ALLOWED: SkillAdam must target its single projected Markdown file")
            if profile.name == "evo_harness" and (
                    any(not item.path.endswith("/SKILL.md") for item in writable)
                    or not any(item.label == "config" and not item.writable for item in resources)):
                raise ValueError("EvoHarness requires native SKILL.md projections and a read-only config resource")
        self.baseline = {item.path: item.baseline for item in resources if item.baseline is not None}

    def check(self, files: dict[str, str]) -> None:
        if files.keys() - self.resources.keys():
            raise ValueError("Snapshot added files outside the approved projection")
        for item in self.resources.values():
            value = files.get(item.path)
            if value == item.baseline:
                continue
            if (not item.writable or (item.baseline is None and not item.create)
                    or (value is None and not item.delete)):
                raise ValueError(f"OPERATION_NOT_ALLOWED: {item.path}")
            if value is not None and (not isinstance(value, str) or "\0" in value or len(value.encode()) > 65_536):
                raise ValueError(f"Invalid projected UTF-8 asset: {item.path}")



def single_projection(baseline: str, profile: AlgorithmProfile, parameters: dict) -> Projection:
    return Projection((Resource(profile.path, profile.label, baseline, True),), profile, parameters)
