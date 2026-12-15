"""Resolve native components and fingerprints for invoice fixtures."""
from __future__ import annotations

import hashlib
from pathlib import Path

from rsi_platform.integrations.harnesses.registry import (
    AGENT_PROMPT_PROTOCOL,
    PERSONA_PROTOCOL,
    PERSONA_SLOT,
    RULES_PROTOCOL,
    RULES_SLOT,
    SKILL_PROTOCOL,
    resolve,
)
from rsi_platform.protocols.model import Binding, digest

from .runtimes import SKILL_NAME

SLOT = f"skills/{SKILL_NAME}/SKILL.md"
DEMO_AGENT = "invoice-auditor"
DEMO_COMPONENTS = {
    "skill": (SKILL_PROTOCOL, SLOT),
    "rules": (RULES_PROTOCOL, RULES_SLOT),
    "agent-prompt": (AGENT_PROMPT_PROTOCOL, f"project/agents/{DEMO_AGENT}/opencode.json"),
    "persona": (PERSONA_PROTOCOL, PERSONA_SLOT),
}


def make_binding(family: str, version: str, component: str = "skill") -> Binding:
    protocol, slot = DEMO_COMPONENTS[component]
    release = resolve(family, version)
    release.component(protocol)
    return Binding(f"invoice-{family}-{component}-demo", f"invoice-{component}-demo.v1",
                   f"invoice.{family}.{component}", family, version, protocol, release.binding_revision(protocol), slot)


def artifact_digest(binary: Path, node: Path | None = None) -> str:
    with binary.open("rb") as stream:
        identity = {"launcher": hashlib.file_digest(stream, "sha256").hexdigest()}
    if node is not None:
        with node.open("rb") as stream:
            identity["node"] = hashlib.file_digest(stream, "sha256").hexdigest()
        prefix = binary.resolve().parents[4]
        lock = next((prefix / name for name in ("package-lock.json", "bun.lock") if (prefix / name).is_file()), None)
        if lock is None:
            raise ValueError("DSH demo requires its installation lock")
        identity["dependencies"] = hashlib.sha256(lock.read_bytes()).hexdigest()
    return digest(identity)
