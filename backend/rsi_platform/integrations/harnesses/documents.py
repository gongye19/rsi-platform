"""Parse native configuration documents and write edited values back into them."""
from __future__ import annotations

import json
import re

import yaml

from rsi_platform.protocols.model import canonical

_FRONTMATTER = re.compile(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|$)", re.DOTALL)


def split_frontmatter(content: str) -> tuple[str, str, str] | None:
    """Return (header including its fences, YAML source, body), or None when the text has no frontmatter."""
    match = _FRONTMATTER.match(content)
    return None if match is None else (match.group(), match[1], content[match.end():])


def parse_document(content: str, kind: str):
    """Parse a `json` document (JSONC accepted) or a `markdown` file into frontmatter and body."""
    try:
        if kind == "markdown":
            parts = split_frontmatter(content)
            if parts is None:
                return {"frontmatter": {}, "body": content}
            fields = yaml.safe_load(parts[1]) or {}
            if not isinstance(fields, dict):
                raise ValueError("Markdown frontmatter must be a mapping")
            return {"frontmatter": json.loads(canonical(fields)), "body": parts[2]}
        if kind == "json":
            strings = r'"(?:[^"\\]|\\.)*"'
            # Preserve string contents when stripping JSONC comments and trailing commas.
            clean = re.sub(strings + r"|//[^\r\n]*|/\*[\s\S]*?\*/",
                           lambda token: token[0] if token[0].startswith('"') else " ", content)
            clean = re.sub(strings + r"|,(?=\s*[}\]])",
                           lambda token: token[0] if token[0].startswith('"') else "", clean)
            return json.loads(clean)
        raise ValueError(f"No parser for {kind} resources")
    except (ValueError, TypeError, yaml.YAMLError) as exc:
        # TypeError: YAML values such as dates have no JSON form.
        raise ValueError(f"Invalid native {kind} configuration: {exc}") from exc


_JSON_SKIP = re.compile(r"(?:\s+|//[^\r\n]*|/\*[\s\S]*?\*/)*")
_JSON_STRING = re.compile(r'"(?:[^"\\]|\\.)*"')
_JSON_SCALAR = re.compile(r"[^\s,\]}/]+")


def _token(pattern: re.Pattern[str], text: str, index: int) -> re.Match[str]:
    match = pattern.match(text, index)
    if match is None:
        raise ValueError("Malformed JSONC token")
    return match


def _json_skip(text: str, index: int) -> int:
    return _token(_JSON_SKIP, text, index).end()


def _json_value_end(text: str, index: int) -> int:
    """Return the index just past the JSONC value that starts at `index`."""
    if text[index] == '"':
        return _token(_JSON_STRING, text, index).end()
    if text[index] in "{[":
        close = "}" if text[index] == "{" else "]"
        index = _json_skip(text, index + 1)
        while text[index] != close:
            index = _json_skip(text, _json_value_end(text, index))
            if text[index] == ":":
                index = _json_skip(text, _json_value_end(text, _json_skip(text, index + 1)))
            if text[index] == ",":
                index = _json_skip(text, index + 1)
        return index + 1
    return _token(_JSON_SCALAR, text, index).end()


def _json_value_span(text: str, index: int, selector: tuple[str, ...]) -> tuple[int, int]:
    index = _json_skip(text, index)
    if not selector:
        return index, _json_value_end(text, index)
    opening, position = text[index], 0
    if opening not in "{[":
        raise ValueError("JSONC selector passes through a scalar")
    index = _json_skip(text, index + 1)
    while text[index] not in "}]":
        if opening == "{":
            name = json.loads(_token(_JSON_STRING, text, index)[0])
            index = _json_skip(text, _json_value_end(text, index))
            if text[index] != ":":
                raise ValueError("Malformed JSONC object")
            index = _json_skip(text, index + 1)
        else:
            name = str(position)
        if name == selector[0]:
            return _json_value_span(text, index, selector[1:])
        index, position = _json_skip(text, _json_value_end(text, index)), position + 1
        if text[index] == ",":
            index = _json_skip(text, index + 1)
    raise ValueError("JSONC selector does not resolve")


def _patch_jsonc(original: str, document, edits) -> str | None:
    """Replace only the edited values, keeping the author's comments and layout. None when that is not safe."""
    try:
        spans = sorted(((*_json_value_span(original, 0, selector), value) for selector, value in edits), reverse=True)
        text = original
        for start, end, value in spans:
            text = text[:start] + json.dumps(value, ensure_ascii=False, allow_nan=False) + text[end:]
        return text if parse_document(text, "json") == document else None
    except (ValueError, TypeError, IndexError, AttributeError):
        return None


def _is_strict_json(text: str) -> bool:
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


def serialize_document(document, original: str, kind: str, edits) -> str:
    """Write an edited configuration back. `edits` lists the (selector, value) pairs that changed."""
    if kind == "json" and not _is_strict_json(original):
        # A JSONC file carries comments its owner wrote. Plain JSON keeps the canonical form that
        # recorded candidates were built with, so their content and identity do not change.
        preserved = _patch_jsonc(original, document, edits)
        if preserved is not None:
            return preserved
    if kind != "markdown":
        return canonical(document).decode() + "\n"
    if parse_document(original, kind)["frontmatter"] == document["frontmatter"]:
        parts = split_frontmatter(original)
        return (parts[0] if parts is not None else "") + document["body"]
    return "---\n" + yaml.safe_dump(document["frontmatter"], sort_keys=True) + "---\n" + document["body"]


def locate_value(document, selector: tuple[str, ...]):
    try:
        for part in selector[:-1]:
            document = document[_key(document, part)]
        key = _key(document, selector[-1])
        return document, key, document[key]
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise ValueError("Native selector does not resolve to an existing value") from exc


def uses_array_index(document, selector: tuple[str, ...]) -> bool:
    for part in selector:
        if isinstance(document, list):
            return True
        document = document[part]
    return False


def _key(document, part: str):
    if isinstance(document, list):
        if not re.fullmatch(r"0|[1-9][0-9]*", part):
            raise ValueError("List selectors must use canonical nonnegative indices")
        return int(part)
    return part


def split_skill_document(path: str, baseline: str) -> tuple[str, str]:
    """Return the unmodified frontmatter block and the skill body of a native SKILL.md."""
    parts = split_frontmatter(baseline)
    try:
        metadata = yaml.safe_load(parts[1]) if parts is not None else None
    except yaml.YAMLError:
        metadata = None
    if parts is None or not isinstance(metadata, dict) or not all(isinstance(metadata.get(key), str) and metadata[key].strip()
                                                 for key in ("name", "description")):
        raise ValueError(f"Skill body optimization requires valid native frontmatter: {path}")
    return parts[0], parts[2]
