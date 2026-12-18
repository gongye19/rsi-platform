"""Locate and read the operator's shared platform configuration."""
from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from rsi_platform.integrations.benchmarks.registration import source_adapter
from rsi_platform.protocols.validation import IDENTIFIER, required_text

PLATFORM_SCHEMA = "rsi.platform-config.v1"
_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
BUDGET_FIELDS = {"max_trials", "max_proposals", "max_parallel_trials"}
VALIDATION_FIELDS = {"repeats", "min_correct_delta", "trial_score_delta"}
CAPTURE_FIELDS = {"optimizer_debug", "optimizer_exports"}
# Public section name -> registry used by the application and legacy table names.
_SECTIONS = {"business": "businesses", "benchmark": "benchmarks", "repo": "harness_repositories",
             "worker": "workers", "artifact": "optimizer_artifacts", "evidence": "evidence"}
_PINNED = {"artifact", "evidence"}


def table(document: dict, key: str, allowed: set[str]) -> dict:
    data = document.get(key, {})
    if not isinstance(data, dict):
        raise ValueError(f"{key} must be a table")
    if unknown := data.keys() - allowed:
        raise ValueError(f"Unknown fields in {key}: {', '.join(sorted(unknown))}")
    return data


def reference(value: str) -> tuple[str, str]:
    if not isinstance(value, str):
        raise ValueError("Expected an id@version string")
    name, separator, version = value.partition("@")
    if not separator or not _NAME.fullmatch(name) or not IDENTIFIER.fullmatch(version):
        raise ValueError(f"Expected an id@version reference: {value}")
    return name, version


def _take(entry: dict, *fields: str) -> dict:
    return {field: entry.pop(field) for field in fields if field in entry}


def _pop_text(entry: dict, key: str) -> str:
    value = required_text(entry, key)
    del entry[key]
    return value


def _business_slots(entry: dict) -> dict:
    keys = ("slot", "repo", "runtime", "harness_id", "branch", "source_trace_format", "runtime_id", "artifact_digest")
    single = _take(entry, *keys)
    if single and "slots" in entry:
        raise ValueError("Choose slot or slots, not both")
    rows = entry.pop("slots", [single])
    if not isinstance(rows, list) or not rows or not all(isinstance(row, dict) for row in rows):
        raise ValueError("slots requires a nonempty list of slot registrations")
    slots = {}
    for row in rows:
        name = _pop_text(row, "slot")
        if name in slots or row.keys() - {*keys, "url"}:
            raise ValueError(f"Duplicate or invalid slot: {name}")
        row["harness_repository"] = _pop_text(row, "repo")
        if "runtime" in row:
            row["expected_runtime"] = row.pop("runtime")
        if "url" in row:
            row["base_url"] = row.pop("url")
        slots[name] = row
    return slots


def _flat_entry(section: str, entry: dict) -> dict:
    """Translate operator-facing fields once, before the usual registration checks."""
    if section == "business":
        if "connection" in entry:
            raise ValueError("Use url and token_env directly in [[business]]")
        connection = _take(entry, "adapter", "token_env", "timeout_seconds", "poll_seconds", "options")
        if "url" in entry:
            connection["base_url"] = entry.pop("url")
        entry["slots"] = _business_slots(entry)
        entry["connection"] = connection
    elif section == "repo":
        if "repository" in entry:
            raise ValueError("Use url for the Git address in [[repo]]")
        entry["repository"] = _pop_text(entry, "url")
    elif section == "benchmark":
        if "source" in entry or "grader" in entry:
            raise ValueError("Use path or url and optional grader_url in [[benchmark]]")
        source = _take(entry, "path", "adapter", "token_env")
        if "url" in entry:
            source["base_url"] = entry.pop("url")
        if source:
            entry["source"] = source
        grader = _take(entry, "grader_url", "grader_token_env", "grader_timeout_seconds", "grader_poll_seconds")
        if grader:
            entry["grader"] = {"base_url" if k == "grader_url" else k.removeprefix("grader_"): v for k, v in grader.items()}
    elif section == "evidence":
        if "source" in entry:
            raise ValueError("Use path directly in [[evidence]]")
        entry["source"] = _take(entry, "path", "adapter")
    return entry


def _registration_rows(document: dict, section: str, kind: str):
    """Accept legacy keyed tables at the file boundary only."""
    if section not in document or (section == kind and isinstance(document[section], dict)):
        legacy = document.get(kind, {})
        if not isinstance(legacy, dict):
            raise ValueError(f"Invalid {kind} table")
        yield from legacy.items()
        return
    if section != kind and kind in document:
        raise ValueError(f"Cannot mix [[{section}]] and [{kind}.*] in one platform configuration")
    rows = document[section]
    key = "ref" if section in _PINNED else "name"
    if not isinstance(rows, list):
        raise ValueError(f"Use [[{section}]] with {key} for each registration")
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError(f"Invalid [[{section}]] registration")
        name = _pop_text(row, key)
        if name in seen or (key == "name" and not _NAME.fullmatch(name)):
            raise ValueError(f"Invalid or duplicate {section} {key}: {name}")
        seen.add(name)
        yield name, _flat_entry(section, row)


def _registrations(document: dict, section: str, kind: str) -> tuple[dict, dict]:
    entries, names = {}, {}
    for key, entry in _registration_rows(document, section, kind):
        if not isinstance(entry, dict):
            raise ValueError(f"Invalid registration {kind}.{key}")
        identity = key
        if section not in _PINNED and _NAME.fullmatch(key):
            if section == "benchmark" and "ref" not in entry:
                raise ValueError(f'benchmark {key} requires ref = "id@version"')
            identity = entry.pop("ref", f"{key}@v1")
        base, _ = reference(identity)
        if identity in entries:
            raise ValueError(f"duplicate registration {kind}.{identity}")
        if section == "benchmark" and "source" in entry:
            source_adapter(entry["source"])
        entries[identity] = entry
        names.setdefault(base, set()).add(identity)
        if key != identity and key != base:
            names.setdefault(key, set()).add(identity)
    return entries, names


@dataclass(frozen=True)
class PlatformConfig:
    path: Path
    state_dir: Path
    defaults: dict
    entries: dict
    names: dict[str, dict[str, set[str]]]

    @property
    def benchmark_registry(self) -> Path:
        return self.state_dir / "benchmarks.sqlite3"

    def resolve_ref(self, kind: str, value: str) -> str:
        if "@" in value:
            reference(value)
            return value
        matches = self.names[kind].get(value)
        if not matches:
            raise ValueError(f"{self.path}: missing registration {kind}.{value}")
        if len(matches) > 1:
            raise ValueError(f"{self.path}: ambiguous {kind}.{value}, specify id@version")
        return next(iter(matches))

    def entry(self, kind: str, identity: str, allowed: set[str], *, optional: bool = False) -> dict:
        reference(identity)
        entries = self.entries.get(kind, {})
        if identity not in entries and not optional:
            raise ValueError(f"{self.path}: missing registration {kind}.{identity}")
        return table(entries, identity, allowed)

    def optimizer_artifacts(self, identity: str) -> dict:
        artifact = self.entry("optimizer_artifacts", identity, {"source_archive", "sandbox_image"}, optional=True)
        name, version = reference(identity)
        source = self.state_dir / "optimizer-sources" / name / f"{version}.tar.gz"
        if "source_archive" in artifact:
            source = self.path.parent / Path(required_text(artifact, "source_archive")).expanduser()
        return {**artifact, "source_archive": str(source.resolve())}


def load_platform_config(path: Path | None = None, *, recorded: Path | None = None) -> PlatformConfig | None:
    configured = os.environ.get("RSI_CONFIG")
    default = Path("configs/platform.toml")
    if path is None:
        if configured == "":
            raise ValueError("RSI_CONFIG is empty. Supply a platform TOML path or unset it")
        path = Path(configured) if configured else recorded
    if path is None:
        if not default.exists() and not default.is_symlink():
            return None
        path = default
    path = path.expanduser().resolve()
    try:
        document = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"{path}: {exc}") from exc
    if document.get("schema") != PLATFORM_SCHEMA:
        raise ValueError(f'{path}: a platform configuration requires schema = "{PLATFORM_SCHEMA}"')
    if unknown := document.keys() - {"schema", "storage", "defaults", *_SECTIONS, *_SECTIONS.values()}:
        raise ValueError(f"{path}: unknown platform tables: {', '.join(sorted(unknown))}")
    entries, names = {}, {}
    for section, kind in _SECTIONS.items():
        try:
            entries[kind], names[kind] = _registrations(document, section, kind)
        except ValueError as exc:
            raise ValueError(f"{path}: {section}: {exc}") from exc
    defaults = table(document, "defaults", {"worker", "budget", "validation", "capture"})
    for name, fields in (("budget", BUDGET_FIELDS), ("validation", VALIDATION_FIELDS), ("capture", CAPTURE_FIELDS)):
        table(defaults, name, fields)
    if "worker" in defaults:
        worker = required_text(defaults, "worker")
        if not _NAME.fullmatch(worker):
            reference(worker)
    storage = table(document, "storage", {"state_dir"})
    state_dir = Path(required_text(storage, "state_dir")).expanduser() if "state_dir" in storage else Path(".rsi")
    return PlatformConfig(path, (path.parent / state_dir).resolve(), defaults, entries, names)
