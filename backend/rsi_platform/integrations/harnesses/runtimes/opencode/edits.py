"""OpenCode constraints for whole native edits, after bundle authorization."""
from __future__ import annotations

import json
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from rsi_platform.integrations.harnesses.documents import parse_document

if TYPE_CHECKING:
    from rsi_platform.integrations.harnesses.selectors import Grant


def validate_choices(grant: Grant) -> None:
    if grant.component == "execution_policy" and grant.choices and any(
            type(choice) is not int or choice < 1 for choice in grant.choices):
        raise ValueError(f"Step limit choices must be positive integers: {grant.path}")


def _has_description(definition: dict) -> bool:
    description = definition.get("description")
    return isinstance(description, str) and bool(description.strip())


def _fixed_settings(definition: dict) -> dict:
    return {key: item for key, item in definition.items() if key not in {"mode", "description"}}


def _validate_agent(path: str, value: str, previous: str | None) -> None:
    definition = parse_document(value, "markdown")["frontmatter"]
    original = parse_document(previous, "markdown")["frontmatter"] if previous else {}
    mode = original.get("mode") if previous is not None else "subagent"
    # An existing Agent may keep its original (even absent) description.
    unchanged = previous is not None and definition.get("description") == original.get("description")
    if (definition.get("mode") != mode or _fixed_settings(definition) != _fixed_settings(original)
            or not (unchanged or _has_description(definition))):
        raise ValueError(f"Agent edits must preserve settings; new Agents require subagent mode and a description: {path}")


def validate_edit(grant: Grant, value: str, previous: str | None) -> None:
    if grant.component == "execution_policy" and json.loads(value) < 1:
        raise ValueError(f"Step limit must be a positive integer: {grant.path}")
    if grant.label == "skill":
        definition = parse_document(value, "markdown")["frontmatter"]
        if definition.get("name") != PurePosixPath(grant.path).parent.name or not _has_description(definition):
            raise ValueError(f"Invalid Skill name or description: {grant.path}")
    if grant.component == "agent_definitions" and not grant.selector:
        _validate_agent(grant.path, value, previous)
