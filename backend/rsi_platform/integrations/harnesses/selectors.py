"""Match native paths and field selectors against a runtime mapping, and describe one editable resource."""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import PurePosixPath

from rsi_platform.integrations.harnesses.native_files import relative_path
from rsi_platform.integrations.harnesses.runtimes.spec import NativeSpec, NativeTextEdit


def matches_part(template: str, part: str) -> bool:
    if template == "<index>":
        return bool(re.fullmatch(r"0|[1-9][0-9]*", part))
    return template == part or template in {"<id>", "<name>", "*"} or bool(re.fullmatch(
        re.escape(template).replace(re.escape("<id>"), r"[A-Za-z0-9_.-]+")
        .replace(re.escape("<name>"), r"[A-Za-z0-9_.-]+"), part))


def matches_path(template: str, path: str, *, directory: bool) -> bool:
    parts, actual = template.rstrip("/").split("/"), path.split("/")
    return ((len(actual) > len(parts) if directory else len(actual) == len(parts))
            and all(matches_part(pattern, value) for pattern, value in zip(parts, actual)))


def matches_spec(spec: NativeSpec, path: str) -> bool:
    """A resource lives at its mapped location or at one of the runtime's alternative locations for it."""
    directory = spec.kind == "directory"
    return any(matches_path(location, path, directory=directory) for location in (spec.location, *spec.aliases))


@dataclass(frozen=True)
class Grant:
    id: str
    component: str
    path: str
    projection: str
    label: str
    selector: tuple[str, ...]
    writable: bool
    create: bool
    delete: bool
    choices: tuple | None

    @classmethod
    def load(cls, raw: dict) -> Grant:
        required = {"id", "component", "path", "projection", "label", "writable"}
        if not isinstance(raw, dict) or not required <= raw.keys() or raw.keys() - required - {"selector", "create", "delete", "choices"}:
            raise ValueError("Invalid resource grant shape")
        for field in required - {"writable"}:
            if not isinstance(raw[field], str) or not raw[field]:
                raise ValueError(f"Invalid grant {field}")
        for flag in ("writable", "create", "delete"):
            if type(raw.get(flag, False)) is not bool:
                raise ValueError(f"Invalid grant {flag}")
        selector = raw.get("selector", [])
        choices = raw.get("choices")
        if (not isinstance(selector, list) or not all(isinstance(part, str) and part for part in selector)
                or (choices is not None and (not isinstance(choices, list) or not choices))):
            raise ValueError("Invalid field selector or allowed values")
        return cls(raw["id"], raw["component"], relative_path(raw["path"]), relative_path(raw["projection"]),
                   raw["label"], tuple(selector), raw["writable"], raw.get("create", False), raw.get("delete", False),
                   None if choices is None else tuple(choices))


def whole_agent_file(spec: NativeSpec) -> bool:
    return spec.component == "agent_definitions" and spec.kind == "markdown"


def match_grant(grant: Grant, specs: tuple[NativeSpec, ...]) -> NativeSpec:
    return match_native_spec(grant.component, grant.path, grant.selector, specs)


def match_native_spec(component: str, path: str, selector: tuple[str, ...], specs: tuple[NativeSpec, ...]) -> NativeSpec:
    for spec in specs:
        if spec.component != component or not matches_spec(spec, path):
            continue
        if not selector and (spec.kind in {"file", "directory"} or whole_agent_file(spec)):
            return spec
        if selector and any(matches_selector(pattern, selector) for pattern in spec.selectors):
            return spec
    raise ValueError(f"PROFILE_NOT_APPLICABLE: no native mapping for {component} {path} {selector}")


def matches_selector(pattern: tuple[str, ...], selector: tuple[str, ...]) -> bool:
    return len(pattern) == len(selector) and all(matches_part(part, value) for part, value in zip(pattern, selector))


def declared_text_role(edit: NativeTextEdit | None, path: str, selector: tuple[str, ...]) -> str | None:
    if edit is None or (edit.role == "skill" and PurePosixPath(path).name != "SKILL.md"):
        return None
    return edit.role if any(matches_selector(pattern, selector) for pattern in edit.selectors) else None
