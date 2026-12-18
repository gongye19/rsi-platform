"""OpenCode constraints for whole native edits, after bundle authorization."""
from __future__ import annotations

import json
import re
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from rsi_platform.integrations.harnesses.documents import parse_document
from rsi_platform.integrations.harnesses.native_files import MAX_FILES

if TYPE_CHECKING:
    from rsi_platform.integrations.harnesses.selectors import Grant


def reserve_skill_paths(files: dict[str, str], count: int) -> list[str]:
    """Allocate stable paths without creating placeholders in the baseline."""
    if len(files) + count > MAX_FILES:
        raise ValueError(f"skill_slots 超出 Harness 文件上限，本轮最多可新增 {MAX_FILES - len(files)} 个 Skill")
    occupied = set()
    for path in files:
        parts = path.casefold().removeprefix("project/.opencode/").split("/")
        if len(parts) >= 2 and parts[0] == "skills":
            occupied.add(parts[1])
        if len(parts) >= 2 and parts[-1] == "skill.md":
            occupied.add(parts[-2])
    paths = []
    index = 1
    while len(paths) < count:
        name = f"rsi-skill-{index}"
        if name not in occupied:
            paths.append(f"skills/{name}/SKILL.md")
        index += 1
    return paths


def new_skill_name(path: str, paths: set[str]) -> str:
    name = PurePosixPath(path).parent.name
    if (not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name) or len(name) > 64
            or path.removeprefix("project/.opencode/") != f"skills/{name}/SKILL.md"):
        raise ValueError(f"Invalid new Skill path: {path}")
    if any(other != path and other.casefold().endswith(f"/{name}/skill.md") for other in paths):
        raise ValueError(f"Duplicate Skill name: {name}")
    return name


def skill_header(name: str, description: str) -> str:
    if not description.strip() or len(description) > 1024:
        raise ValueError("New Skill description must contain 1 to 1024 characters")
    return f"---\nname: {json.dumps(name)}\ndescription: {json.dumps(description, ensure_ascii=False)}\n---\n"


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
