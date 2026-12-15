"""Parse and resolve native files and selectors shared by inventory and materialization."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import PurePosixPath

import yaml

from rsi_platform.integrations.harnesses.paths import check_distinct_paths, relative_path
from rsi_platform.integrations.harnesses.runtimes.spec import NativeSpec, NativeTextEdit
from rsi_platform.protocols.model import canonical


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


def match_grant(grant: Grant, specs: tuple[NativeSpec, ...]) -> NativeSpec:
    return match_native_spec(grant.component, grant.path, grant.selector, specs)


def match_native_spec(component: str, path: str, selector: tuple[str, ...], specs: tuple[NativeSpec, ...]) -> NativeSpec:
    for spec in specs:
        if spec.component != component or not matches_path(spec.location, path, directory=spec.kind == "directory"):
            continue
        if spec.kind in {"file", "directory"} and not selector:
            return spec
        if selector and any(matches_selector(pattern, selector) for pattern in spec.selectors):
            return spec
    raise ValueError(f"PROFILE_NOT_APPLICABLE: no native mapping for {component} {path} {selector}")


def is_prompt(component: str, selector: tuple[str, ...]) -> bool:
    return (component in {"system_prompt", "system-prompt.personaPrefix", "tool_description", "tool_parameter_description"}
            or component == "instructions_rules" and not selector
            or component == "agent_definitions" and selector[-1:] == ("description",))


def text_role(component: str, path: str, selector: tuple[str, ...]) -> str | None:
    if component == "skills" and not selector and PurePosixPath(path).name == "SKILL.md":
        return "skill"
    return "prompt" if is_prompt(component, selector) else None


def matches_selector(pattern: tuple[str, ...], selector: tuple[str, ...]) -> bool:
    return len(pattern) == len(selector) and all(matches_part(part, value) for part, value in zip(pattern, selector))


def declared_text_role(edit: NativeTextEdit | None, path: str, selector: tuple[str, ...]) -> str | None:
    if edit is None or (edit.role == "skill" and PurePosixPath(path).name != "SKILL.md"):
        return None
    return edit.role if any(matches_selector(pattern, selector) for pattern in edit.selectors) else None


def parse_document(content: str, kind: str):
    try:
        if kind == "markdown":
            match = re.match(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|$)", content, re.DOTALL)
            if match is None:
                return {"frontmatter": {}, "body": content}
            fields = yaml.safe_load(match[1]) or {}
            if not isinstance(fields, dict):
                raise ValueError("Markdown frontmatter must be a mapping")
            return {"frontmatter": json.loads(canonical(fields)), "body": content[match.end():]}
        return json.loads(content) if kind == "json" else json.loads(canonical(yaml.safe_load(content)))
    except (ValueError, yaml.YAMLError) as exc:
        raise ValueError(f"Invalid native {kind} configuration") from exc


def serialize_document(document, original: str, kind: str) -> str:
    if kind != "markdown":
        return canonical(document).decode() + "\n"
    if parse_document(original, kind)["frontmatter"] == document["frontmatter"]:
        match = re.match(r"\A---\r?\n.*?\r?\n---(?:\r?\n|$)", original, re.DOTALL)
        header = match.group() if match is not None else ""
        return header + document["body"]
    return "---\n" + yaml.safe_dump(document["frontmatter"], sort_keys=True) + "---\n" + document["body"]


def locate_value(document, selector: tuple[str, ...], kind: str):
    if kind == "cordis":
        if not isinstance(document, list):
            raise ValueError("Cordis patch must be a list of rows")
        rows = [row for row in document if isinstance(row, dict) and row.get("id") == selector[0]]
        if len(rows) != 1 or len(selector) < 2:
            raise ValueError("Cordis selector requires one row ID and field")
        document, selector = rows[0], selector[1:]
    try:
        for part in selector[:-1]:
            document = document[_key(document, part)]
        key = _key(document, selector[-1])
        return document, key, document[key]
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise ValueError("Native selector does not resolve to an existing value") from exc


def _key(document, part: str):
    if isinstance(document, list):
        if not re.fullmatch(r"0|[1-9][0-9]*", part):
            raise ValueError("List selectors must use canonical nonnegative indices")
        return int(part)
    return part


def checked_files(files: dict) -> dict[str, str]:
    if not isinstance(files, dict) or not files or len(files) > 128:
        raise ValueError("Native bundle requires 1–128 UTF-8 files")
    check_distinct_paths(files)
    for path, value in files.items():
        if not isinstance(value, str) or "\0" in value or len(value.encode()) > 65_536:
            raise ValueError(f"Invalid native file: {path}")
    return files
