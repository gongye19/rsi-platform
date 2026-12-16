"""Resolve native resource coordinates from the exact runtime registry."""
from __future__ import annotations

from dataclasses import asdict
from functools import lru_cache
from importlib.resources import files
import tomllib
from types import MappingProxyType

from rsi_platform.integrations.harnesses.capabilities import COMPONENT_GROUP
from rsi_platform.integrations.harnesses.runtime_releases import runtime_mapping
from rsi_platform.integrations.harnesses.runtimes.spec import NativeSpec, NativeTextEdit
from rsi_platform.protocols.model import digest


@lru_cache
def _load_mapping(family: str, mapping: str) -> tuple[tuple[NativeSpec, ...], str, MappingProxyType]:
    name = "v1" if (family, mapping) == ("opencode", "opencode-v1") else mapping
    path = files(__package__).joinpath(family.replace("-", "_"), "mappings", name + ".toml")
    document = tomllib.loads(path.read_text(encoding="utf-8"))
    if (not {"schema", "resource"} <= document.keys() <= {"schema", "resource", "aliases"}
            or document["schema"] != "rsi.runtime-resources.v1"):
        raise ValueError(f"Invalid native resource manifest: {path.name}")
    aliases = document.get("aliases", {})
    if (not isinstance(aliases, dict) or any(
            not isinstance(names, list) or not names or len(set(names)) != len(names)
            or any(not isinstance(name, str) or not name or name == location for name in names)
            for location, names in aliases.items())):
        raise ValueError(f"Invalid native location aliases: {path.name}")
    specs = []
    edits = {}
    for entry in document["resource"]:
        fields = {"component", "location", "kind", "evidence"}
        selectors = entry.get("selectors", [])
        if (not fields <= entry.keys() <= fields | {"selectors", "text"}
                or not all(isinstance(entry[key], str) and entry[key] for key in fields)
                or entry["component"] not in COMPONENT_GROUP
                or entry["kind"] not in {"file", "directory", "json", "markdown", "cordis"}
                or not isinstance(selectors, list)
                or any(not isinstance(selector, list) or not selector or
                       any(not isinstance(part, str) or not part for part in selector) for selector in selectors)
                or bool(selectors) != (entry["kind"] not in {"file", "directory"})):
            raise ValueError(f"Invalid native resource in {path.name}: {entry}")
        if entry["location"] in aliases and entry["kind"] == "directory":
            raise ValueError(f"Aliases apply to files, not directories: {entry['location']} in {path.name}")
        spec = NativeSpec(**{key: entry[key] for key in fields}, selectors=tuple(tuple(item) for item in selectors),
                          aliases=tuple(aliases.get(entry["location"], ())))
        specs.append(spec)
        if "text" in entry:
            text = entry["text"]
            text_selectors = text.get("selectors", selectors or [[]])
            create = text.get("create", False)
            available = spec.selectors or ((),)
            if (not {"role"} <= text.keys() <= {"role", "selectors", "create"} or text["role"] not in {"prompt", "skill"}
                    or not isinstance(text_selectors, list) or not text_selectors
                    or any(not isinstance(item, list) or tuple(item) not in available for item in text_selectors)
                    or type(create) is not bool or (create and (text["role"] != "prompt" or spec.selectors))
                    or (text["role"] == "skill" and spec.selectors)):
                raise ValueError(f"Invalid native text edit for {spec.component} in {path.name}")
            edits[spec] = NativeTextEdit(text["role"], tuple(tuple(item) for item in text_selectors), create)
    if not specs or len(set(specs)) != len(specs):
        raise ValueError(f"Empty or duplicate native resources: {path.name}")
    if unused := aliases.keys() - {spec.location for spec in specs}:
        raise ValueError(f"Aliases name unknown locations in {path.name}: {', '.join(sorted(unused))}")
    # Published catalog revisions identify the native coordinates. Alternative file names for the
    # same coordinates stay outside that identity, so adding one does not invalidate recorded candidates.
    coordinates = [{key: value for key, value in asdict(spec).items() if key != "aliases"} for spec in specs]
    return tuple(specs), digest(coordinates), MappingProxyType(edits)


def _resolved_mapping(family: str, version: str) -> tuple[tuple[NativeSpec, ...], str, MappingProxyType]:
    mapping, revision = runtime_mapping(family, version)
    specs, actual, edits = _load_mapping(family, mapping)
    if actual != revision:
        raise ValueError(f"Native mapping changed for published catalog {family} {version}")
    return specs, revision, edits


def specs_for(family: str, version: str) -> tuple[NativeSpec, ...]:
    return _resolved_mapping(family, version)[0]


def catalog_revision(family: str, version: str) -> str:
    return _resolved_mapping(family, version)[1]


def text_edits_for(family: str, version: str) -> MappingProxyType:
    return _resolved_mapping(family, version)[2]
