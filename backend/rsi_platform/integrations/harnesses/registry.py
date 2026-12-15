"""Exact runtime releases and the native component operations the platform can load."""
from __future__ import annotations

import re
import tomllib
from dataclasses import asdict, dataclass, replace
from importlib.resources import files

from rsi_platform.protocols.model import Binding, digest

SKILL_PROTOCOL = "rsi.local-skill-body.v1"
BUNDLE_OPERATION = "edit_native_resources"
SKILL_OPERATION = "replace_markdown_body"
SKILL_EVIDENCE = "skill_loaded_and_model_visible"
SKILL_SLOT = re.compile(r"skills/([a-z0-9]+(?:-[a-z0-9]+)*)/SKILL\.md")
RULES_PROTOCOL = "rsi.opencode-instructions.v1"
AGENT_PROMPT_PROTOCOL = "rsi.opencode-agent-prompt.v1"
PERSONA_PROTOCOL = "rsi.dsh-persona.v1"
PROMPT_EVIDENCE = "prompt_model_visible"
RULES_SLOT = "project/AGENTS.md"
AGENT_PROMPT_SLOT = re.compile(r"project/agents/([a-z0-9]+(?:-[a-z0-9]+)*)/opencode\.json")
PERSONA_SLOT = "cordis.patch.yml"
PROMPT_PROTOCOLS = frozenset({RULES_PROTOCOL, AGENT_PROMPT_PROTOCOL, PERSONA_PROTOCOL})
LOCKED_PROTOCOLS = PROMPT_PROTOCOLS | {SKILL_PROTOCOL}

def _load_releases() -> dict:
    root = files(__package__).joinpath("runtimes")
    releases = {}
    for family in sorted(root.iterdir(), key=lambda path: path.name):
        versions = family.joinpath("releases")
        if not versions.is_dir():
            continue
        family_id = family.name.replace("_", "-")
        for path in sorted(versions.iterdir(), key=lambda path: path.name):
            if not path.name.endswith(".toml"):
                continue
            data = tomllib.loads(path.read_text(encoding="utf-8"))
            version = path.name.removesuffix(".toml")
            if (data.get("schema") != "rsi.runtime-release.v1" or data.get("family") != family_id
                    or data.get("exact_version") != version or data.get("maintenance") not in {"active", "replay"}
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", data.get("mapping", ""))
                    or not re.fullmatch(r"[0-9a-f]{64}", data.get("catalog_revision", ""))
                    or not re.fullmatch(r"[0-9a-f]{40}", data.get("source", {}).get("commit", ""))):
                raise ValueError(f"Invalid runtime release manifest: {family.name}/{path.name}")
            releases[family_id, version] = data
    return releases


_TARGETS = _load_releases()
ACTIVE_RELEASES = frozenset(key for key, row in _TARGETS.items() if row["maintenance"] == "active")


def opencode_uses_v1_config(version: str) -> bool:
    resolve("opencode", version)
    return _TARGETS["opencode", version]["config_generation"] == "v1"


@dataclass(frozen=True)
class Component:
    id: str
    operation: str
    protocol: str
    loader: str
    evidence: str
    tool_argument: str | None = None


@dataclass(frozen=True)
class RuntimeRelease:
    family: str
    version: str
    profile: str
    source_commit: str
    components: tuple[Component, ...]

    @property
    def catalog_revision(self) -> str:
        return digest(asdict(self))

    def component(self, protocol: str) -> Component:
        for component in self.components:
            if component.protocol == protocol:
                return component
        raise ValueError("PROFILE_NOT_APPLICABLE: no component adapter for this version and protocol")

    def binding_revision(self, protocol: str) -> str:
        if protocol == SKILL_PROTOCOL:
            # The previous catalog contained only the skill and legacy protocols.
            # Keep that contract identity so existing skill bundles remain usable.
            previous = tuple(component for component in self.components if component.protocol not in PROMPT_PROTOCOLS)
            return replace(self, components=previous).catalog_revision
        return self.catalog_revision

    def lock(self, artifact_digest: str, *, binding_revision: str) -> dict:
        if not isinstance(artifact_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", artifact_digest):
            raise ValueError("Runtime artifact_digest must be lowercase SHA-256")
        return {"family": self.family, "version": self.version, "profile": self.profile,
                "source_commit": self.source_commit, "catalog_revision": binding_revision,
                "artifact_digest": artifact_digest}


def _registered(entry: dict) -> RuntimeRelease:
    family, version = entry["family"], entry["exact_version"]
    if family not in {"opencode", "dsh"}:
        # Only these two families have historical single-resource bindings.
        return RuntimeRelease(family, version, entry["reference_launch"], entry["source"]["commit"], ())
    legacy = ()
    if family == "opencode":
        v1 = entry["config_generation"] == "v1"
        loader = "opencode.skills.paths" if v1 else "opencode.skills.array"
        agent_loader = "opencode.agent.prompt" if v1 else "opencode.agents.system"
        prompts = (Component("instructions_rules", "replace_text", RULES_PROTOCOL, "opencode.instructions", PROMPT_EVIDENCE),
                   Component("system_prompt", "replace_text", AGENT_PROMPT_PROTOCOL, agent_loader, PROMPT_EVIDENCE))
        if version == "1.18.32":
            legacy = (Component("instructions_rules", "replace_text", "harnesslens.opencode-components.v1",
                                "opencode.instructions", "model_visible"),)
    else:
        loader = "dsh.skill-filesystem.customSkillDirs"
        prompts = (Component("system-prompt.personaPrefix", "replace_text", PERSONA_PROTOCOL,
                             "dsh.headless.patch.personaPrefix", PROMPT_EVIDENCE),)
        if version == "0.2.3-alpha.4":
            legacy = (Component("system-prompt.personaPrefix", "replace_text", "rsi.dsh-text-row.v1",
                                "dsh.headless.patch", "model_visible"),)
    argument = "id" if loader == "opencode.skills.array" else "name"
    skill = Component("skills", SKILL_OPERATION, SKILL_PROTOCOL, loader, SKILL_EVIDENCE, argument)
    return RuntimeRelease(family, version, entry["reference_launch"], entry["source"]["commit"], (skill, *legacy, *prompts))


_RELEASES = {key: _registered(row) for key, row in _TARGETS.items()}


def resolve(family: str, version: str) -> RuntimeRelease:
    try:
        return _RELEASES[family, version]
    except KeyError:
        raise ValueError(f"RUNTIME_VERSION_UNSUPPORTED: {family} {version}") from None


def runtime_mapping(family: str, version: str) -> tuple[str, str]:
    resolve(family, version)
    release = _TARGETS[family, version]
    return release["mapping"], release["catalog_revision"]


def catalog_records() -> list[dict]:
    return [{**asdict(release), "catalog_revision": release.catalog_revision,
             "maintenance": _TARGETS[key]["maintenance"],
             "native_mapping": _TARGETS[key]["mapping"],
             "component_catalog_status": _TARGETS[key]["component_catalog_status"],
             "components": [{**asdict(component), "binding_revision": release.binding_revision(component.protocol),
                             "legacy_protocol": component.protocol not in LOCKED_PROTOCOLS}
                            for component in release.components]} for key, release in _RELEASES.items()]


def require_locked_binding(binding: Binding, artifact_digest: str) -> tuple[dict, Component]:
    release = resolve(binding.family, binding.runtime_version)
    component = release.component(binding.protocol)
    slots = {SKILL_PROTOCOL: SKILL_SLOT.fullmatch(binding.slot), RULES_PROTOCOL: binding.slot == RULES_SLOT,
             AGENT_PROMPT_PROTOCOL: AGENT_PROMPT_SLOT.fullmatch(binding.slot), PERSONA_PROTOCOL: binding.slot == PERSONA_SLOT}
    if (not slots.get(binding.protocol)
            or binding.catalog_revision not in {release.binding_revision(binding.protocol), release.catalog_revision}):
        raise ValueError("Invalid native slot binding or runtime catalog revision")
    return release.lock(artifact_digest, binding_revision=binding.catalog_revision), component
