"""Native text-slot adapters for historical protocol compatibility."""
from __future__ import annotations

import json
import re
from copy import deepcopy
from typing import Protocol

import yaml

from rsi_platform.integrations.harnesses.registry import (
    AGENT_PROMPT_PROTOCOL,
    AGENT_PROMPT_SLOT,
    PERSONA_PROTOCOL,
    RULES_PROTOCOL,
    SKILL_PROTOCOL,
    SKILL_SLOT,
    require_locked_binding,
)
from rsi_platform.protocols.model import (
    ActivationRejected,
    Binding,
    Candidate,
    canonical,
    digest,
)
from rsi_platform.protocols.validation import require


def validate_text(text: str) -> str:
    if not isinstance(text, str) or not text.strip() or "\0" in text or len(text.encode()) > 16_384:
        raise ValueError("Optimization slot requires nonempty UTF-8 text of at most 16 KiB")
    return text


class RuntimeAdapter(Protocol):
    binding: Binding
    baseline: str

    def candidate(self, text: str) -> Candidate: ...

    def text(self, candidate: Candidate) -> str: ...


class OpenCodeRules:
    protocol = "harnesslens.opencode-components.v1"
    slot = "project/AGENTS.md"

    def __init__(self, binding: Binding, baseline: str):
        self.binding, self.baseline = binding, validate_text(baseline)

    def candidate(self, text: str) -> Candidate:
        native = {"home": {}, "project": {"AGENTS.md": validate_text(text)}}
        base = {"home": {}, "project": {"AGENTS.md": self.baseline}}
        return Candidate(self.binding, digest(base), native)

    def text(self, candidate: Candidate) -> str:
        try:
            text = candidate.native["project"]["AGENTS.md"]
            expected = self.candidate(text)
        except (KeyError, TypeError, ValueError) as exc:
            raise ActivationRejected("OpenCode bundle does not describe the authorized slot") from exc
        require(candidate == expected, "OpenCode binding, base, or native payload differs from the authorized slot")
        return text


class DshTextRow:
    """One text binding in a business-confirmed native config row."""

    protocol = "rsi.dsh-text-row.v1"

    def __init__(self, binding: Binding, profile: str, field: str, base_row: dict):
        if (not isinstance(profile, str) or not profile.strip() or not isinstance(field, str) or not field
                or not isinstance(base_row, dict) or not isinstance(base_row.get("id"), str)
                or not base_row["id"] or not isinstance(base_row.get("config"), dict)):
            raise ValueError("DSH needs a profile, allowed config field, and full base row with id and config")
        self.binding, self.profile, self.field = binding, profile, field
        self.base_row = deepcopy(base_row)
        self.baseline = validate_text(base_row["config"].get(field))

    def candidate(self, text: str) -> Candidate:
        row = deepcopy(self.base_row)
        row["config"][self.field] = validate_text(text)
        base = digest(self.base_row)
        native = {"profile": self.profile, "base_row_digest": base, "full_row": row}
        return Candidate(self.binding, base, native)

    def text(self, candidate: Candidate) -> str:
        try:
            text = candidate.native["full_row"]["config"][self.field]
            expected = self.candidate(text)
        except (KeyError, TypeError, ValueError) as exc:
            raise ActivationRejected("DSH bundle does not describe the authorized slot") from exc
        require(candidate == expected, "DSH candidate changed its binding, base or other native fields")
        return text


class LockedTextSlot:
    def __init__(self, binding: Binding, artifact_digest: str):
        self.binding = binding
        self.lock, self.component = require_locked_binding(binding, artifact_digest)

    def native_text(self, text: str) -> str:
        raise NotImplementedError

    def project(self, content: str) -> str:
        raise NotImplementedError

    @property
    def base_digest(self) -> str:
        return digest(self._native(self.baseline))

    def _native(self, text: str) -> dict:
        return {"runtime_lock": self.lock.copy(), "path": self.binding.slot, "content": self.native_text(text)}

    def candidate(self, text: str) -> Candidate:
        return Candidate(self.binding, self.base_digest, self._native(validate_text(text)))

    def text(self, candidate: Candidate) -> str:
        try:
            text = self.project(candidate.native["content"])
            expected = self.candidate(text)
        except (KeyError, TypeError, ValueError, IndexError) as exc:
            raise ActivationRejected("Invalid locked native candidate") from exc
        require(candidate == expected, "Candidate changed its binding, frozen fields, artifact or native path")
        return text


class LocalSkillBody(LockedTextSlot):
    def __init__(self, binding: Binding, artifact_digest: str, baseline: str):
        super().__init__(binding, artifact_digest)
        if binding.protocol != SKILL_PROTOCOL:
            raise ValueError("Expected a skill binding")
        header = re.match(r"\A---\r?\n.*?\r?\n---\r?\n", baseline, re.DOTALL)
        if header is None or len(header.group().encode()) > 4096:
            raise ValueError("Expected a native SKILL.md with YAML frontmatter")
        self.header = header.group()
        try:
            metadata = yaml.safe_load("\n".join(self.header.splitlines()[1:-1]))
        except yaml.YAMLError as exc:
            raise ValueError("Malformed skill frontmatter") from exc
        if (not isinstance(metadata, dict) or metadata.get("name") != SKILL_SLOT.fullmatch(binding.slot)[1]
                or not isinstance(metadata.get("description"), str) or not metadata["description"].strip()):
            raise ValueError("Skill frontmatter must declare the bound name and a description")
        self.baseline = validate_text(baseline[len(self.header):])

    def native_text(self, text: str) -> str:
        return self.header + text

    def project(self, content: str) -> str:
        if not isinstance(content, str) or not content.startswith(self.header):
            raise ValueError("Skill frontmatter changed")
        return content[len(self.header):]


class NativePrompt(LockedTextSlot):
    """Project one text field and rebuild its business-owned native file."""

    def __init__(self, binding: Binding, artifact_digest: str, baseline: str):
        super().__init__(binding, artifact_digest)
        self.agent = None
        if binding.protocol == RULES_PROTOCOL:
            self.document, self.selector = None, ()
        elif binding.protocol == AGENT_PROMPT_PROTOCOL:
            self.agent = AGENT_PROMPT_SLOT.fullmatch(binding.slot)[1]
            key, field = self.component.loader.split(".")[1:]
            self.document = json.loads(baseline)
            if (not isinstance(self.document, dict) or set(self.document) - {"$schema"} != {key}
                    or not isinstance(self.document[key], dict) or set(self.document[key]) != {self.agent}
                    or ("$schema" in self.document and not isinstance(self.document["$schema"], str))):
                raise ValueError("Agent config must describe only the bound Agent")
            if key == "agent":
                # OpenCode 1.x otherwise adds the schema by writing back to the
                # input file on first load, including during bare-commit replay.
                self.document.setdefault("$schema", "https://opencode.ai/config.json")
            self.selector = (key, self.agent, field)
        elif binding.protocol == PERSONA_PROTOCOL:
            try:
                self.document = yaml.safe_load(baseline)
            except yaml.YAMLError as exc:
                raise ValueError("Malformed Persona patch") from exc
            if (not isinstance(self.document, list) or len(self.document) != 1
                    or not isinstance(self.document[0], dict) or self.document[0].get("id") != "system-prompt"
                    or set(self.document[0]) != {"id", "config"}):
                raise ValueError("Persona patch must hold one complete system-prompt config row")
            self.selector = (0, "config", "personaPrefix")
        else:
            raise ValueError("Expected a native prompt binding")
        try:
            self.baseline = validate_text(self.project(baseline) if self.document is None else self._field(self.document))
            if self.document is not None:
                canonical(self.document)
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("Missing or invalid native prompt field") from exc

    def _field(self, document):
        for key in self.selector:
            document = document[key]
        return document

    def native_text(self, text: str) -> str:
        if self.document is None:
            return text
        document = deepcopy(self.document)
        parent = document
        for key in self.selector[:-1]:
            parent = parent[key]
        parent[self.selector[-1]] = text
        return canonical(document).decode() + "\n"

    def project(self, content: str) -> str:
        return content if self.document is None else self._field(json.loads(content))
