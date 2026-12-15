"""Frozen projection metadata for replaying historical experiment bundles."""
from __future__ import annotations

from dataclasses import dataclass, replace

from rsi_platform.integrations.harnesses.registry import (
    BUNDLE_OPERATION,
    SKILL_OPERATION,
    Component,
)


@dataclass(frozen=True)
class AlgorithmProfile:
    id: str
    name: str
    operation: str
    label: str
    path: str
    edits_files: bool = False
    single_resource: bool = False

    def for_bundle(self) -> AlgorithmProfile:
        return replace(self, operation=BUNDLE_OPERATION)


def _prompt(name: str) -> AlgorithmProfile:
    return AlgorithmProfile(f"{name}.single-prompt.v1", name, "replace_text", "prompt",
                            "instruction.txt", single_resource=True)


def _project(name: str, label: str = "") -> AlgorithmProfile:
    return AlgorithmProfile(f"{name}.native-project.v1", name, BUNDLE_OPERATION, label, "", edits_files=True)


PROFILES = {
    "opro": _prompt("opro"),
    "gepa": _prompt("gepa"),
    "evoprompt": _prompt("evoprompt"),
    "ace": _prompt("ace"),
    "skilladam": AlgorithmProfile("skilladam.single-md.v1", "skilladam", SKILL_OPERATION, "skill", "SKILL.md",
                                  single_resource=True),
    "skillopt": AlgorithmProfile("skillopt.skill-library.v1", "skillopt", SKILL_OPERATION, "skill", "SKILL.md"),
    "evo_harness": _project("evo_harness", "skill"),
    **{name: _project(name) for name in ("ahe", "adas", "meta_harness", "modular_rsi", "darwinx", "rrsi", "arbor")},
}


def match(name: str, component: Component, worker: dict, parameters: dict) -> AlgorithmProfile:
    profile = PROFILES.get(name)
    if profile is None:
        raise ValueError(f"Unregistered algorithm: {name}")
    if component.operation == BUNDLE_OPERATION:
        profile = profile.for_bundle()
    elif profile.operation != component.operation:
        raise ValueError(f"NO_COMPATIBLE_SLOT: {profile.id} cannot edit {component.id}/{component.operation}")
    mode = worker.get("mode")
    if mode not in {"fixture", "scripted", "chat-completions"}:
        raise ValueError("WORKER_CAPABILITY_MISSING: expected a proposal Worker")
    if profile.edits_files and not (mode == "scripted" or (mode == "chat-completions" and worker.get("allow_edits") is True)):
        raise ValueError(f"WORKER_CAPABILITY_MISSING: {name} needs a scoped editing Worker")
    if name == "gepa" and parameters.get("use_merge"):
        raise ValueError("OPERATION_NOT_ALLOWED: this GEPA profile disables merge")
    return profile


def configured_parameters(name: str, parameters: dict, selection: list[dict]) -> dict:
    if name != "modular_rsi" or "modules" in parameters:
        return parameters
    modules: dict[str, list[str]] = {}
    for item in selection:
        if item["label"] in {"prompt", "skill", "hook", "tool"} and not item["create"]:
            modules.setdefault(item["label"], []).append(item["projection"])
    if not {"prompt", "skill", "hook"} <= modules.keys():
        raise ValueError("NO_COMPATIBLE_SLOT: ModularRSI needs selected prompt, skill and hook resources or explicit modules")
    return {**parameters, "modules": modules}
